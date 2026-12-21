"""
Mocked route tests for the rm_service module (app/api/rm.py + app/api/admin/rms.py
+ app/services/rm_service.py).

These run WITHOUT a real Supabase stack. The DB client is an in-memory fake that
honors PostgREST-style embedded selects (`profiles(...)`), projecting only the
requested columns — so the leaderboard's no-email guarantee is actually testable.
ActivityLogService is stubbed. They exercise the full HTTP path:

    HTTP -> FastAPI (require_rm/require_admin overridden, limiter off) -> route ->
    RMService -> FakeSupabase.

Scope: RM-facing endpoints (vendor-request CRUD, profile, score history, salons,
dashboard, public leaderboard) and admin endpoints (list + update), plus the
cleanup applied this module — leaderboard drops email, admin is_active filters at
the DB level, employee_id is no longer updatable, ValueErrors map to 404/400, and
the orphaned GET endpoints are gone.

No marker -> these run in the fast (no-stack) job alongside the smoke suite.
"""
import re
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.database import get_db_client
from app.core.auth import require_rm, require_admin, TokenData
from app.services.activity_log_service import ActivityLogService
from app.services.cloudinary_service import CloudinaryService

API = settings.API_PREFIX
RM = f"{API}/rm"
ADMIN_RMS = f"{API}/admin/rms"


# =====================================================================
# In-memory fake Supabase client (with embedded-resource projection)
# =====================================================================
class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    def __init__(self, table):
        self._table = table
        self._db = table.db
        self._cols = "*"
        self._filters = []
        self._op = ("select", "*")
        self._count = None
        self._single = False
        self._order = []
        self._range = None
        self._limit = None

    def select(self, cols="*", count=None):
        self._op = ("select", cols)
        self._cols = cols
        self._count = count
        return self

    def insert(self, payload):
        self._op = ("insert", payload)
        return self

    def update(self, payload):
        self._op = ("update", payload)
        return self

    def delete(self):
        self._op = ("delete", None)
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def neq(self, col, val):
        self._filters.append(("neq", col, val))
        return self

    def in_(self, col, vals):
        self._filters.append(("in", col, list(vals)))
        return self

    def is_(self, col, val):
        # Only `.is_(col, "null")` is used (live-profile phone check).
        self._filters.append(("isnull", col, None))
        return self

    def ilike(self, col, pattern):
        # The duplicate-owner check matches emails case-insensitively, escaping
        # ILIKE's own wildcards; no test needs wildcard matching, so unescape and
        # compare case-folded.
        self._filters.append(("ilike", col, pattern))
        return self

    def order(self, col, desc=False):
        self._order.append((col, desc))
        return self

    def range(self, start, end):
        self._range = (start, end)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def single(self):
        self._single = True
        return self

    def _match(self, row):
        for op, col, val in self._filters:
            actual = row.get(col)
            if op == "eq" and actual != val:
                return False
            if op == "neq" and actual == val:
                return False
            if op == "in" and actual not in val:
                return False
            if op == "isnull" and actual is not None:
                return False
            if op == "ilike":
                literal = val.replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")
                if str(actual or "").lower() != literal.lower():
                    return False
        return True

    def _embed(self, row):
        """Attach embedded profiles(...) with only the requested columns."""
        m = re.search(r"profiles\(([^)]*)\)", self._cols)
        if not m:
            return dict(row)
        cols = [c.strip() for c in m.group(1).split(",") if c.strip()]
        prof = next((p for p in self._db.table("profiles").rows if p.get("id") == row.get("id")), None)
        out = dict(row)
        if prof is None:
            out["profiles"] = None
        elif cols and cols != ["*"]:
            out["profiles"] = {c: prof.get(c) for c in cols}
        else:
            out["profiles"] = dict(prof)
        return out

    def execute(self):
        op, payload = self._op
        rows = self._table.rows

        if op == "select":
            matched = [r for r in rows if self._match(r)]
            total = len(matched)
            for col, desc in reversed(self._order):
                matched.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=desc)
            if self._range is not None:
                s, e = self._range
                matched = matched[s:e]
            if self._limit is not None:
                matched = matched[:self._limit]
            if "profiles(" in self._cols:
                matched = [self._embed(r) for r in matched]
            else:
                matched = [dict(r) for r in matched]
            if self._single:
                if len(matched) != 1:
                    raise Exception("PGRST116: 0 or multiple rows")
                return _Resp(matched[0])
            count = total if self._count == "exact" else None
            return _Resp(matched, count=count)

        if op == "insert":
            new_rows = payload if isinstance(payload, list) else [payload]
            added = []
            for nr in new_rows:
                row = dict(nr)
                row.setdefault("id", str(uuid.uuid4()))
                row.setdefault("created_at", datetime.utcnow().isoformat())
                row.setdefault("updated_at", datetime.utcnow().isoformat())
                rows.append(row)
                added.append(dict(row))
            return _Resp(added)

        if op == "update":
            updated = []
            for r in rows:
                if self._match(r):
                    r.update(payload)
                    updated.append(dict(r))
            return _Resp(updated)

        if op == "delete":
            removed = [dict(r) for r in rows if self._match(r)]
            rows[:] = [r for r in rows if not self._match(r)]
            return _Resp(removed)

        return _Resp(None)


class _Table:
    def __init__(self, db):
        self.db = db
        self.rows = []

    def select(self, cols="*", count=None):
        return _Query(self).select(cols, count=count)

    def insert(self, payload):
        return _Query(self).insert(payload)

    def update(self, payload):
        return _Query(self).update(payload)

    def delete(self):
        return _Query(self).delete()


class FakeSupabase:
    def __init__(self):
        self._tables = {}

    def table(self, name):
        return self._tables.setdefault(name, _Table(self))


# =====================================================================
# Test handle + fixture
# =====================================================================
class Handle:
    def __init__(self, db, app):
        self.db = db
        self.app = app
        self.client = TestClient(app)

    def seed_rm(self, rm_id=None, is_active=True, performance_score=0, **prof):
        rm_id = rm_id or str(uuid.uuid4())
        self.db.table("profiles").rows.append({
            "id": rm_id,
            "full_name": prof.get("full_name", "RM Person"),
            "email": prof.get("email", f"rm+{rm_id[:8]}@example.com"),
            "phone": prof.get("phone", "9000000001"),
            "is_active": is_active,
            "user_role": "relationship_manager",
            "avatar_url": None,
            "phone_verified": False,
            "created_at": datetime.utcnow().isoformat(),
            "updated_at": datetime.utcnow().isoformat(),
        })
        self.db.table("rm_profiles").rows.append({
            "id": rm_id,
            "employee_id": prof.get("employee_id", "RM0001"),
            "performance_score": performance_score,
            "is_active": is_active,
            "assigned_territories": [],
            "manager_notes": None,
            "created_at": datetime.utcnow().isoformat(),
            "updated_at": datetime.utcnow().isoformat(),
        })
        return rm_id

    def seed_vendor_request(self, rm_id, status="draft", **fields):
        row = {
            "id": fields.pop("id", str(uuid.uuid4())),
            "rm_id": rm_id,
            "status": status,
            "business_name": fields.pop("business_name", "Biz"),
            "created_at": datetime.utcnow().isoformat(),
        }
        row.update(fields)
        self.db.table("vendor_join_requests").rows.append(row)
        return row

    def seed_salon(self, rm_id, is_active=True):
        row = {"id": str(uuid.uuid4()), "assigned_rm": rm_id, "is_active": is_active,
               "created_at": datetime.utcnow().isoformat()}
        self.db.table("salons").rows.append(row)
        return row

    def seed_score(self, rm_id, points=10):
        self.db.table("rm_score_history").rows.append({
            "id": str(uuid.uuid4()), "rm_id": rm_id, "action": "x",
            "points": points, "description": "x", "created_at": datetime.utcnow().isoformat(),
        })

    def login_rm(self, rm_id):
        td = TokenData(user_id=rm_id, email="rm@example.com", user_role="relationship_manager",
                       jti="jti", exp=datetime.utcnow() + timedelta(hours=1))
        self.app.dependency_overrides[require_rm] = lambda: td
        return td

    def login_admin(self):
        td = TokenData(user_id="admin-1", email="admin@example.com", user_role="admin",
                       jti="jti", exp=datetime.utcnow() + timedelta(hours=1))
        self.app.dependency_overrides[require_admin] = lambda: td
        return td

    def logout(self):
        self.app.dependency_overrides.pop(require_rm, None)
        self.app.dependency_overrides.pop(require_admin, None)


@pytest.fixture()
def rm(app, monkeypatch):
    db = FakeSupabase()
    handle = Handle(db=db, app=app)
    app.dependency_overrides[get_db_client] = lambda: db

    async def _noop(*args, **kwargs):
        return True
    monkeypatch.setattr(ActivityLogService, "log", staticmethod(_noop))

    yield handle

    handle.logout()
    app.dependency_overrides.pop(get_db_client, None)


def _vr_payload(**over):
    body = {
        "business_name": "Test Salon",
        "business_type": "salon",
        "owner_name": "Owner Name",
        "owner_email": "owner@example.com",
        "owner_phone": "9876543210",
        "business_address": "123 Test Street, Test City",
        "city": "Testville",
        "state": "Test State",
        "pincode": "560001",
    }
    body.update(over)
    return body


# =====================================================================
# POST /rm/vendor-requests
# =====================================================================
def test_create_vendor_request_pending(rm):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload())
    assert r.status_code == 200, r.text
    rows = rm.db.table("vendor_join_requests").rows
    assert len(rows) == 1 and rows[0]["status"] == "pending"


def test_create_vendor_request_draft(rm):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests?is_draft=true", json=_vr_payload())
    assert r.status_code == 200, r.text
    assert rm.db.table("vendor_join_requests").rows[0]["status"] == "draft"


def test_create_vendor_request_inactive_rm_403(rm):
    rm_id = rm.seed_rm(is_active=False)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload())
    assert r.status_code == 403, r.text


def _regular_buyer_payload(**over):
    """regular_buyer owners generally have no email - the RM instead verifies
    their phone via OTP at intake (see rm_service.py's
    _apply_regular_buyer_phone_verification) and collects age/gender, since
    there's no buyer-facing step left to ask for them later."""
    defaults = {
        "request_type": "regular_buyer",
        "owner_email": None,
        "owner_age": 30,
        "owner_gender": "male",
        "owner_phone_verification_token": "good-token",
    }
    defaults.update(over)
    return _vr_payload(**defaults)


def test_create_regular_buyer_request_verified_succeeds(rm, monkeypatch):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    monkeypatch.setattr(
        "app.services.rm_service.verify_phone_verification_token",
        lambda token: "+919876543210" if token == "good-token" else None,
    )

    r = rm.client.post(f"{RM}/vendor-requests", json=_regular_buyer_payload())
    assert r.status_code == 200, r.text
    row = rm.db.table("vendor_join_requests").rows[0]
    assert row["owner_email"] is None
    assert row["owner_age"] == 30
    assert row["owner_gender"] == "male"
    assert row["owner_phone_verified"] is True
    assert row["owner_phone_verified_at"] is not None
    assert "owner_phone_verification_token" not in row


def test_create_regular_buyer_request_token_phone_mismatch_is_400(rm, monkeypatch):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    monkeypatch.setattr(
        "app.services.rm_service.verify_phone_verification_token",
        lambda token: "+911111111111",  # does not match owner_phone below
    )

    r = rm.client.post(f"{RM}/vendor-requests", json=_regular_buyer_payload())
    assert r.status_code == 400, r.text


@pytest.mark.parametrize("missing_field", ["owner_age", "owner_gender", "owner_phone_verification_token"])
def test_create_regular_buyer_request_missing_intake_field_is_422(rm, missing_field):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_regular_buyer_payload(**{missing_field: None}))
    assert r.status_code == 422, r.text


def test_create_salon_request_without_owner_email_is_422(rm):
    """Only regular_buyer gets to skip owner_email - normal salon/vendor
    requests still need it for the emailed registration link."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(
        f"{RM}/vendor-requests",
        json=_vr_payload(request_type="salon", owner_email=None),
    )
    assert r.status_code == 422, r.text


def test_create_vendor_request_no_rm_profile_404(rm):
    rm.login_rm(str(uuid.uuid4()))  # logged in but no rm_profiles row
    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload())
    assert r.status_code == 404, r.text


def test_create_vendor_request_requires_auth(rm):
    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload())
    assert r.status_code in (401, 403), r.text


# =====================================================================
# PUT /rm/vendor-requests/{id}
# =====================================================================
def test_update_draft_happy(rm):
    rm_id = rm.seed_rm()
    req = rm.seed_vendor_request(rm_id, status="draft")
    rm.login_rm(rm_id)

    r = rm.client.put(f"{RM}/vendor-requests/{req['id']}", json=_vr_payload(business_name="Updated"))
    assert r.status_code == 200, r.text
    assert r.json()["message"] == "Draft updated successfully"


def test_update_submit_for_approval(rm):
    rm_id = rm.seed_rm()
    req = rm.seed_vendor_request(rm_id, status="draft")
    rm.login_rm(rm_id)

    r = rm.client.put(f"{RM}/vendor-requests/{req['id']}?submit_for_approval=true", json=_vr_payload())
    assert r.status_code == 200, r.text
    assert rm.db.table("vendor_join_requests").rows[0]["status"] == "pending"


def test_update_non_draft_rejected_400(rm):
    rm_id = rm.seed_rm()
    req = rm.seed_vendor_request(rm_id, status="approved")
    rm.login_rm(rm_id)

    r = rm.client.put(f"{RM}/vendor-requests/{req['id']}", json=_vr_payload())
    assert r.status_code == 400, r.text


def test_update_not_owned_404(rm):
    rm_id = rm.seed_rm()
    other = rm.seed_vendor_request(str(uuid.uuid4()), status="draft")
    rm.login_rm(rm_id)

    r = rm.client.put(f"{RM}/vendor-requests/{other['id']}", json=_vr_payload())
    assert r.status_code == 404, r.text


# =====================================================================
# DELETE /rm/vendor-requests/{id}
# =====================================================================
def test_delete_draft_happy(rm):
    rm_id = rm.seed_rm()
    req = rm.seed_vendor_request(rm_id, status="draft")
    rm.login_rm(rm_id)

    r = rm.client.delete(f"{RM}/vendor-requests/{req['id']}")
    assert r.status_code == 200, r.text
    assert rm.db.table("vendor_join_requests").rows == []


def test_delete_non_draft_400(rm):
    rm_id = rm.seed_rm()
    req = rm.seed_vendor_request(rm_id, status="pending")
    rm.login_rm(rm_id)

    r = rm.client.delete(f"{RM}/vendor-requests/{req['id']}")
    assert r.status_code == 400, r.text


def test_delete_not_found_404(rm):
    rm_id = rm.seed_rm()
    rm.login_rm(rm_id)
    r = rm.client.delete(f"{RM}/vendor-requests/{uuid.uuid4()}")
    assert r.status_code == 404, r.text


def test_delete_draft_cleans_up_cloudinary_images(rm, monkeypatch):
    # Regression: cleanup used to call Supabase Storage on a Cloudinary URL
    # (silent no-op, false "Deleted N images" log) instead of Cloudinary itself.
    rm_id = rm.seed_rm()
    req = rm.seed_vendor_request(
        rm_id, status="draft",
        cover_image_url="https://res.cloudinary.com/demo/image/upload/salon-images/vendor/cover.jpg",
        gallery_images=["https://res.cloudinary.com/demo/image/upload/salon-images/vendor/g1.jpg"],
    )
    rm.login_rm(rm_id)

    deleted_urls = []
    monkeypatch.setattr(
        CloudinaryService, "delete_file",
        lambda self, url: deleted_urls.append(url) or True,
    )

    r = rm.client.delete(f"{RM}/vendor-requests/{req['id']}")
    assert r.status_code == 200, r.text
    assert set(deleted_urls) == {req["cover_image_url"], *req["gallery_images"]}


# =====================================================================
# GET /rm/vendor-requests (+ {id})
# =====================================================================
def test_list_own_requests_with_status_filter(rm):
    rm_id = rm.seed_rm()
    rm.seed_vendor_request(rm_id, status="draft")
    rm.seed_vendor_request(rm_id, status="pending")
    rm.login_rm(rm_id)

    r = rm.client.get(f"{RM}/vendor-requests", params={"status_filter": "pending"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1
    assert body["data"][0]["status"] == "pending"


def test_get_request_by_id_not_found_404(rm):
    rm_id = rm.seed_rm()
    rm.login_rm(rm_id)
    r = rm.client.get(f"{RM}/vendor-requests/{uuid.uuid4()}")
    assert r.status_code == 404, r.text


# =====================================================================
# GET /rm/salons
# =====================================================================
def test_get_rm_salons(rm):
    rm_id = rm.seed_rm()
    rm.seed_salon(rm_id, is_active=True)
    rm.seed_salon(rm_id, is_active=False)  # excluded by default
    rm.login_rm(rm_id)

    r = rm.client.get(f"{RM}/salons")
    assert r.status_code == 200, r.text
    assert r.json()["count"] == 1


# =====================================================================
# PUT /rm/profile
# =====================================================================
def test_update_own_profile_happy(rm):
    rm_id = rm.seed_rm(full_name="Old")
    rm.login_rm(rm_id)

    r = rm.client.put(f"{RM}/profile", json={"full_name": "New Name"})
    assert r.status_code == 200, r.text
    assert rm.db.table("profiles").rows[0]["full_name"] == "New Name"


def test_update_own_profile_no_valid_fields_400(rm):
    rm_id = rm.seed_rm()
    rm.login_rm(rm_id)
    # address is no longer an allowed self-update field -> filtered out -> 400
    r = rm.client.put(f"{RM}/profile", json={"address": "1 St"})
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------
# Reported bug: RM edits their name, leaves phone blank, save fails with
# nothing to explain why. See docs/PARTIAL_UPDATES.md.
#
# `profiles.phone` carries CHECK valid_phone_format:
#     phone IS NULL OR phone ~ '^\+?[1-9]\d{1,14}$'
# An empty string satisfies neither, so writing `phone: ""` was a Postgres
# 23514 that nothing on this route caught -- a bare 500.
#
# `_reject_blank_phone` below is that constraint. It is what makes these tests
# a reproduction rather than an assertion about payload shape: if a blank ever
# reaches the write again, the test fails the same way production did.
# ---------------------------------------------------------------------
def _reject_blank_phone(table):
    """Make the fake `profiles` table enforce the real CHECK constraint."""
    from postgrest.exceptions import APIError

    original = table.update

    def guarded(payload):
        phone = payload.get("phone")
        if phone is not None and not str(phone).strip():
            raise APIError({
                "code": "23514",
                "message": 'new row for relation "profiles" violates check '
                           'constraint "valid_phone_format"',
            })
        return original(payload)

    table.update = guarded


def test_update_own_profile_with_blank_phone_saves_the_name(rm):
    """
    The exact reported flow: change the name, leave the phone input empty.

    The blank is dropped as "untouched" before validation, so the write never
    contains `phone` and the stored number is left as it was.
    """
    rm_id = rm.seed_rm(full_name="Old Name", phone="9876543210")
    rm.login_rm(rm_id)
    _reject_blank_phone(rm.db.table("profiles"))

    r = rm.client.put(f"{RM}/profile", json={"full_name": "New Name", "phone": ""})

    assert r.status_code == 200, r.text
    row = rm.db.table("profiles").rows[0]
    assert row["full_name"] == "New Name"
    assert row["phone"] == "9876543210", "an untouched blank must not overwrite the number"


def test_update_own_profile_can_still_change_the_phone(rm):
    """Dropping blanks must not stop a real phone edit from going through."""
    rm_id = rm.seed_rm(phone="9876543210")
    rm.login_rm(rm_id)
    _reject_blank_phone(rm.db.table("profiles"))

    r = rm.client.put(f"{RM}/profile", json={"phone": "9000000001"})

    assert r.status_code == 200, r.text
    # Stored in E.164, the same shape signup produces, so `profiles.phone` no
    # longer holds two spellings of the same number.
    assert rm.db.table("profiles").rows[0]["phone"] == "+919000000001"


def test_update_own_profile_all_blank_is_a_400_not_a_500(rm):
    """
    A form submitted with nothing changed now says so, rather than writing
    blanks and failing at the constraint.
    """
    rm_id = rm.seed_rm()
    rm.login_rm(rm_id)
    _reject_blank_phone(rm.db.table("profiles"))

    r = rm.client.put(f"{RM}/profile", json={"full_name": "", "phone": ""})

    assert r.status_code == 400, r.text
    assert "No valid fields to update" in r.text


# =====================================================================
# GET /rm/score-history & /rm/dashboard
# =====================================================================
def test_score_history(rm):
    rm_id = rm.seed_rm()
    rm.seed_score(rm_id, points=10)
    rm.seed_score(rm_id, points=5)
    rm.login_rm(rm_id)

    r = rm.client.get(f"{RM}/score-history")
    assert r.status_code == 200, r.text
    assert len(r.json()) == 2


def test_dashboard(rm):
    rm_id = rm.seed_rm(performance_score=42)
    rm.seed_vendor_request(rm_id, status="pending")
    rm.seed_vendor_request(rm_id, status="approved")
    rm.seed_vendor_request(rm_id, status="rejected")
    rm.seed_salon(rm_id, is_active=True)
    rm.seed_score(rm_id)
    rm.login_rm(rm_id)

    r = rm.client.get(f"{RM}/dashboard")
    assert r.status_code == 200, r.text
    stats = r.json()["statistics"]
    assert stats["total_score"] == 42
    assert stats["pending_requests"] == 1
    assert stats["approved_requests"] == 1
    assert stats["rejected_requests"] == 1
    assert stats["active_salons"] == 1
    assert stats["total_salons_added"] == 3   # total requests


# =====================================================================
# GET /rm/leaderboard  (public, NO email)
# =====================================================================
def test_leaderboard_public_no_email(rm):
    a = rm.seed_rm(performance_score=100, full_name="Top RM", email="top@example.com")
    rm.seed_rm(performance_score=50, full_name="Second RM")
    # no login -> public endpoint

    r = rm.client.get(f"{RM}/leaderboard")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    top = body["data"][0]
    assert top["rank"] == 1
    assert top["profiles"]["full_name"] == "Top RM"
    assert "email" not in top["profiles"]   # PII dropped


# =====================================================================
# Regression: orphan GET /rm/profile removed (PUT still exists -> 405)
# =====================================================================
def test_removed_rm_profile_get_is_405(rm):
    rm_id = rm.seed_rm()
    rm.login_rm(rm_id)
    r = rm.client.get(f"{RM}/profile")
    assert r.status_code == 405, r.text


# =====================================================================
# GET /admin/rms
# =====================================================================
def test_admin_list_rms(rm):
    rm.seed_rm()
    rm.seed_rm()
    rm.login_admin()

    r = rm.client.get(ADMIN_RMS)
    assert r.status_code == 200, r.text
    assert len(r.json()) == 2


def test_admin_list_rms_is_active_filter(rm):
    rm.seed_rm(is_active=True)
    rm.seed_rm(is_active=False)
    rm.login_admin()

    r = rm.client.get(ADMIN_RMS, params={"is_active": True})
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data) == 1   # filtered at DB level before pagination


def test_admin_list_requires_admin(rm):
    r = rm.client.get(ADMIN_RMS)
    assert r.status_code in (401, 403), r.text


# =====================================================================
# PUT /admin/rms/{id}
# =====================================================================
def test_admin_update_rm_happy(rm):
    rm_id = rm.seed_rm(full_name="Old")
    rm.login_admin()

    r = rm.client.put(f"{ADMIN_RMS}/{rm_id}", json={"full_name": "New", "manager_notes": "note"})
    assert r.status_code == 200, r.text
    assert rm.db.table("profiles").rows[0]["full_name"] == "New"
    assert rm.db.table("rm_profiles").rows[0]["manager_notes"] == "note"


def test_admin_update_rm_is_active_syncs_rm_profile(rm):
    rm_id = rm.seed_rm(is_active=False)
    rm.login_admin()

    r = rm.client.put(f"{ADMIN_RMS}/{rm_id}", json={"is_active": True})
    assert r.status_code == 200, r.text
    assert rm.db.table("profiles").rows[0]["is_active"] is True
    assert rm.db.table("rm_profiles").rows[0]["is_active"] is True


def test_admin_update_rm_employee_id_ignored(rm):
    rm_id = rm.seed_rm(employee_id="RM0001")
    rm.login_admin()

    r = rm.client.put(f"{ADMIN_RMS}/{rm_id}", json={"full_name": "New Name", "employee_id": "RM9999"})
    assert r.status_code == 200, r.text
    assert rm.db.table("rm_profiles").rows[0]["employee_id"] == "RM0001"   # unchanged


def test_admin_update_rm_not_found_404(rm):
    rm.login_admin()
    r = rm.client.put(f"{ADMIN_RMS}/{uuid.uuid4()}", json={"full_name": "New Name"})
    assert r.status_code == 404, r.text


def test_admin_update_rm_no_valid_fields_400(rm):
    rm_id = rm.seed_rm()
    rm.login_admin()
    r = rm.client.put(f"{ADMIN_RMS}/{rm_id}", json={})
    assert r.status_code == 400, r.text


def test_admin_update_rm_requires_admin(rm):
    r = rm.client.put(f"{ADMIN_RMS}/{uuid.uuid4()}", json={"full_name": "X"})
    assert r.status_code in (401, 403), r.text


# =====================================================================
# Regression: orphan admin GETs removed
# =====================================================================
def test_removed_admin_score_history_is_404(rm):
    rm.login_admin()
    r = rm.client.get(f"{ADMIN_RMS}/{uuid.uuid4()}/score-history")
    assert r.status_code == 404, r.text


# =====================================================================
# One owner, one salon (tester bugs #4, #5, #6)
# =====================================================================
# Nothing used to stop an RM submitting the same owner twice, or submitting a
# salon under their own login's email. Both were approvable, and the collision
# only surfaced as a 500 on the owner's registration page, because
# complete_registration creates a fresh Supabase user from owner_email.

def test_submission_rejects_an_email_that_already_has_an_account(rm):
    """Tester bug #4: a salon under the RM's own email."""
    rm_id = rm.seed_rm(is_active=True, email="rm.person@example.com")
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_email="rm.person@example.com"))

    assert r.status_code == 409, r.text
    assert "relationship manager account" in r.text
    assert rm.db.table("vendor_join_requests").rows == []


def test_submission_rejects_an_account_email_whatever_the_case(rm):
    rm_id = rm.seed_rm(is_active=True, email="Owner.Person@Example.com")
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_email="owner.person@example.com"))
    assert r.status_code == 409, r.text


def test_submission_rejects_a_second_salon_on_one_email(rm):
    """Tester bugs #5 and #6: the same owner email twice."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    rm.seed_vendor_request(rm_id, status="pending", business_name="First Salon",
                           owner_email="owner@example.com", owner_phone="9111111111")

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_email="owner@example.com"))

    assert r.status_code == 409, r.text
    assert "First Salon" in r.text, "the RM needs to know which submission it clashes with"
    assert len(rm.db.table("vendor_join_requests").rows) == 1


def test_submission_rejects_a_second_salon_on_one_phone(rm):
    """Tester bug #6: a different email but the same owner phone."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    rm.seed_vendor_request(rm_id, status="approved", business_name="First Salon",
                           owner_email="first@example.com", owner_phone="9876543210")

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_email="second@example.com"))

    assert r.status_code == 409, r.text
    assert "9876543210" in r.text


def test_submission_matches_a_legacy_e164_phone(rm):
    """Older rows stored the owner phone as +91..., which is the same number."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    rm.seed_vendor_request(rm_id, status="pending", owner_email="first@example.com",
                           owner_phone="+919876543210")

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_email="second@example.com"))
    assert r.status_code == 409, r.text


def test_submission_allows_an_owner_whose_earlier_request_was_rejected(rm):
    """A rejection is history: the RM must be able to resubmit the same owner."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    rm.seed_vendor_request(rm_id, status="rejected", owner_email="owner@example.com",
                           owner_phone="9876543210")

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload())
    assert r.status_code == 200, r.text


def test_editing_a_draft_does_not_clash_with_itself(rm):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    draft = rm.seed_vendor_request(rm_id, status="draft", owner_email="owner@example.com",
                                   owner_phone="9876543210")

    r = rm.client.put(f"{RM}/vendor-requests/{draft['id']}", json=_vr_payload(business_name="Renamed"))
    assert r.status_code == 200, r.text


def test_submitting_a_draft_still_clashes_with_a_different_request(rm):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    draft = rm.seed_vendor_request(rm_id, status="draft", owner_email="owner@example.com")
    rm.seed_vendor_request(rm_id, status="pending", business_name="Other Salon",
                           owner_email="owner@example.com")

    r = rm.client.put(f"{RM}/vendor-requests/{draft['id']}", json=_vr_payload())
    assert r.status_code == 409, r.text
    assert "Other Salon" in r.text


def _allow_buyer_token(monkeypatch):
    monkeypatch.setattr(
        "app.services.rm_service.verify_phone_verification_token",
        lambda token: "+919876543210" if token == "good-token" else None,
    )


def _seed_account(rm, phone, user_role="customer", deleted_at=None):
    rm.db.table("profiles").rows.append({
        "id": str(uuid.uuid4()), "full_name": "Someone", "email": f"{uuid.uuid4().hex[:8]}@example.com",
        "phone": phone, "user_role": user_role, "is_active": True, "deleted_at": deleted_at,
    })


@pytest.mark.parametrize("stored", ["+919876543210", "9876543210"])
def test_regular_buyer_submission_rejects_a_phone_already_on_an_account(rm, monkeypatch, stored):
    """A buyer logs in by phone and is created with it at approval, so a number
    that is already a customer account would make approval fail silently."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    _allow_buyer_token(monkeypatch)
    _seed_account(rm, stored)

    r = rm.client.post(f"{RM}/vendor-requests", json=_regular_buyer_payload())

    assert r.status_code == 409, r.text
    assert "customer account" in r.text
    assert rm.db.table("vendor_join_requests").rows == []


def test_regular_buyer_submission_ignores_a_deleted_account_on_the_phone(rm, monkeypatch):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    _allow_buyer_token(monkeypatch)
    _seed_account(rm, "+919876543210", deleted_at=datetime.utcnow().isoformat())

    r = rm.client.post(f"{RM}/vendor-requests", json=_regular_buyer_payload())
    assert r.status_code == 200, r.text


def test_salon_submission_still_allows_a_phone_on_a_customer_account(rm):
    """Unchanged for salons: the owner's number may be their own customer login."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)
    _seed_account(rm, "+919876543210")

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload())
    assert r.status_code == 200, r.text


# =====================================================================
# Pincode and phone rules on the RM salon form (tester bugs #1 and #3)
# =====================================================================
@pytest.mark.parametrize("pincode", ["1234567890", "12345", "abcdef", "56000"])
def test_submission_rejects_a_pincode_that_is_not_six_digits(rm, pincode):
    """The 10-digit form was an accident of the old varchar(6)/varchar(10) bug."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(pincode=pincode))
    assert r.status_code == 422, r.text


@pytest.mark.parametrize("phone", ["98765432101", "12345", "1234567890"])
def test_submission_rejects_an_owner_phone_that_is_not_a_mobile(rm, phone):
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_phone=phone))
    assert r.status_code == 422, r.text


def test_submission_keeps_the_owner_phone_as_ten_digits(rm):
    """Salon numbers are shown publicly and sent to WhatsApp, so they are not
    rewritten into E.164 the way profile numbers are - only validated."""
    rm_id = rm.seed_rm(is_active=True)
    rm.login_rm(rm_id)

    r = rm.client.post(f"{RM}/vendor-requests", json=_vr_payload(owner_phone="+91 98765 43210"))
    assert r.status_code == 200, r.text
    assert rm.db.table("vendor_join_requests").rows[0]["owner_phone"] == "9876543210"


# =====================================================================
# POST /admin/rms/{id}/reassign-salons  (audit F-24)
# =====================================================================
def test_admin_reassign_salons_moves_only_that_rms_salons(rm):
    leaver = rm.seed_rm(is_active=False)
    taker = rm.seed_rm(is_active=True)
    bystander = rm.seed_rm(is_active=True)
    rm.seed_salon(leaver, is_active=True)
    rm.seed_salon(leaver, is_active=False)
    rm.seed_salon(bystander, is_active=True)
    rm.login_admin()

    r = rm.client.post(f"{ADMIN_RMS}/{leaver}/reassign-salons", json={"to_rm_id": taker})
    assert r.status_code == 200, r.text
    assert r.json()["salons_moved"] == 2
    owners = sorted(s["assigned_rm"] for s in rm.db.table("salons").rows)
    assert owners == sorted([taker, taker, bystander])


def test_admin_reassign_salons_refuses_a_deactivated_target(rm):
    leaver = rm.seed_rm(is_active=False)
    other_leaver = rm.seed_rm(is_active=False)
    rm.seed_salon(leaver, is_active=True)
    rm.login_admin()

    r = rm.client.post(f"{ADMIN_RMS}/{leaver}/reassign-salons", json={"to_rm_id": other_leaver})
    assert r.status_code == 400, r.text
    assert rm.db.table("salons").rows[0]["assigned_rm"] == leaver


def test_admin_reassign_salons_to_same_rm_is_400(rm):
    rm_id = rm.seed_rm()
    rm.login_admin()
    r = rm.client.post(f"{ADMIN_RMS}/{rm_id}/reassign-salons", json={"to_rm_id": rm_id})
    assert r.status_code == 400, r.text


def test_admin_reassign_salons_requires_admin(rm):
    rm_id = rm.seed_rm()
    other = rm.seed_rm()
    r = rm.client.post(f"{ADMIN_RMS}/{rm_id}/reassign-salons", json={"to_rm_id": other})
    assert r.status_code in (401, 403), r.text


# =====================================================================
# GET /admin/rms/{id}  (admin RM page)
# =====================================================================
def test_admin_rm_overview_links_requests_to_salons(rm):
    rm_id = rm.seed_rm(full_name="Asha")
    other = rm.seed_rm()
    approved = rm.seed_vendor_request(rm_id, status="approved", business_name="Kept")
    moved_away = rm.seed_vendor_request(rm_id, status="approved", business_name="Moved")
    rm.seed_vendor_request(rm_id, status="pending")
    rm.seed_vendor_request(rm_id, status="draft")
    kept = rm.seed_salon(rm_id)
    kept["join_request_id"] = approved["id"]
    moved = rm.seed_salon(other)
    moved["join_request_id"] = moved_away["id"]
    rm.seed_score(rm_id, points=10)
    rm.login_admin()

    r = rm.client.get(f"{ADMIN_RMS}/{rm_id}")
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["rm"]["profiles"]["full_name"] == "Asha"
    assert [s["id"] for s in data["salons"]] == [kept["id"]]
    by_name = {req["business_name"]: req for req in data["requests"]}
    assert by_name["Kept"]["salon_id"] == kept["id"]
    assert by_name["Moved"]["salon_id"] == moved["id"]
    assert by_name["Biz"]["salon_id"] is None
    assert len(data["requests"]) == 3          # the draft is not shown
    assert len(data["score_history"]) == 1


def test_admin_rm_overview_missing_404(rm):
    rm.login_admin()
    r = rm.client.get(f"{ADMIN_RMS}/{uuid.uuid4()}")
    assert r.status_code == 404, r.text


def test_admin_rm_overview_requires_admin(rm):
    rm_id = rm.seed_rm()
    r = rm.client.get(f"{ADMIN_RMS}/{rm_id}")
    assert r.status_code in (401, 403), r.text
