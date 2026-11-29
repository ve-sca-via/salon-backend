"""
Mocked tests for notification campaigns + inbox (app/api/notifications.py,
app/services/notification_service.py, app/schemas/request/notification.py).

Supabase is an in-memory multi-table fake; the SQL functions are stood in for
by small Python versions (their real behaviour is covered by running the
migration against Postgres - see the plan doc). Expo is replaced, so nothing
leaves the process. No marker -> runs in the fast job.
"""
import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.auth import TokenData, get_current_user
from app.core.config import settings
from app.core.database import get_db_client
from app.core.features import invalidate_feature_cache
from app.schemas.request.notification import (
    AudienceFilters,
    CampaignCreate,
    CampaignUpdate,
    NotificationAction,
)
from app.services import notification_service as ns_module
from app.services import push_service as push_module
from app.services.notification_service import NotificationService, in_quiet_hours, render_text

BASE = f"{settings.API_PREFIX}/notifications"
ADMIN = f"{BASE}/admin/campaigns"
IST = timezone(timedelta(hours=5, minutes=30))


# =====================================================
# In-memory Supabase fake
# =====================================================

class _Resp:
    def __init__(self, data, count=None):
        self.data = data
        self.count = count


class _Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.rows = db.tables.setdefault(table, [])
        self._op, self._payload = "select", None
        self._filters = []
        self._order = None
        self._range = None
        self._limit = None
        self._count = False

    # builders
    def select(self, *_a, count=None, **_k):
        self._count = count == "exact"
        return self

    def insert(self, payload):
        self._op, self._payload = "insert", payload
        return self

    def update(self, payload):
        self._op, self._payload = "update", payload
        return self

    def delete(self):
        self._op = "delete"
        return self

    def upsert(self, payload, on_conflict=None):
        self._op, self._payload = "upsert", (payload, on_conflict)
        return self

    def eq(self, c, v):
        self._filters.append(lambda r: r.get(c) == v)
        return self

    def in_(self, c, vs):
        self._filters.append(lambda r: r.get(c) in vs)
        return self

    def lte(self, c, v):
        self._filters.append(lambda r: r.get(c) is not None and r.get(c) <= v)
        return self

    def lt(self, c, v):
        self._filters.append(lambda r: r.get(c) is not None and r.get(c) < v)
        return self

    def is_(self, c, v):
        assert v == "null"
        self._filters.append(lambda r: r.get(c) is None)
        return self

    def ilike(self, c, v):
        self._filters.append(lambda r: str(r.get(c, "")).lower() == v.lower())
        return self

    def order(self, c, desc=False):
        self._order = (c, desc)
        return self

    def range(self, a, b):
        self._range = (a, b)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def _hits(self):
        return [r for r in self.rows if all(f(r) for f in self._filters)]

    def execute(self):
        self.db.log.append((self._op, self.table))
        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            out = []
            for item in items:
                row = {"id": str(uuid.uuid4()), "created_at": self.db.now(), **item}
                self.rows.append(row)
                out.append(dict(row))
            return _Resp(out)
        if self._op == "update":
            hits = self._hits()
            for r in hits:
                r.update(self._payload)
            return _Resp([dict(r) for r in hits])
        if self._op == "delete":
            hits = self._hits()
            self.rows[:] = [r for r in self.rows if r not in hits]
            return _Resp(hits)
        hits = [dict(r) for r in self._hits()]
        if self._order:
            col, desc = self._order
            hits.sort(key=lambda r: r.get(col) or "", reverse=desc)
        total = len(hits)
        if self._range:
            hits = hits[self._range[0]:self._range[1] + 1]
        if self._limit is not None:
            hits = hits[:self._limit]
        return _Resp(hits, total if self._count else None)


class _Rpc:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return _Resp(self.fn())


class FakeDB:
    def __init__(self):
        self.tables = {}
        self.log = []
        self._tick = 0
        self.rpc_calls = []

    def now(self):
        # strictly increasing ISO timestamps so ordering is deterministic
        self._tick += 1
        return (datetime(2026, 11, 28, tzinfo=timezone.utc) + timedelta(seconds=self._tick)).isoformat()

    def table(self, name):
        return _Query(self, name)

    # Python stand-ins for the migration's SQL functions
    def rpc(self, name, params):
        self.rpc_calls.append((name, params))
        return _Rpc(lambda: getattr(self, f"_rpc_{name}")(**params))

    def _customers(self):
        return [p for p in self.tables.get("profiles", []) if p.get("user_role") == "customer"]

    def _rpc_notification_audience_stats(self, p_filters):
        tokens = {d["user_id"] for d in self.tables.get("device_tokens", [])
                  if d["is_active"] and d["app"] == "customer-app"}
        users = self._customers()
        return {"matched": len(users),
                "reachable": sum(1 for u in users if u.get("marketing_push_opt_in", True) and u["id"] in tokens)}

    def _rpc_enqueue_notification_campaign(self, p_campaign_id):
        campaign = next(c for c in self.tables["notification_campaigns"] if c["id"] == p_campaign_id)
        inbox = self.tables.setdefault("notification_inbox", [])
        have = {r["user_id"] for r in inbox if r.get("campaign_id") == p_campaign_id}
        for p in self._customers():
            if p["id"] in have:
                continue
            inbox.append({
                "id": str(uuid.uuid4()), "user_id": p["id"], "campaign_id": p_campaign_id,
                "kind": "marketing", "type": "campaign",
                "title": render_text(campaign["title"], p.get("full_name"), p.get("city")),
                "body": render_text(campaign["body"], p.get("full_name"), p.get("city")),
                "action": campaign.get("action"), "pushed_at": None, "read_at": None,
                "created_at": self.now(),
            })
        return sum(1 for r in inbox if r.get("campaign_id") == p_campaign_id)

    def _rpc_notification_campaign_push_targets(self, p_campaign_id, p_after, p_limit, p_daily_cap):
        profiles = {p["id"]: p for p in self.tables.get("profiles", [])}
        page = sorted(
            (r for r in self.tables.get("notification_inbox", [])
             if r.get("campaign_id") == p_campaign_id and r.get("pushed_at") is None
             and (p_after is None or r["id"] > p_after)
             and profiles[r["user_id"]].get("marketing_push_opt_in", True)),
            key=lambda r: r["id"],
        )[:p_limit]
        out = []
        for r in page:
            toks = [d["expo_push_token"] for d in self.tables.get("device_tokens", [])
                    if d["user_id"] == r["user_id"] and d["is_active"] and d["app"] == "customer-app"]
            for t in toks or [None]:
                out.append({"inbox_id": r["id"], "expo_push_token": t, "title": r["title"], "body": r["body"]})
        return out

    def _rpc_mark_notification_opened(self, p_inbox_id, p_user_id):
        for r in self.tables.get("notification_inbox", []):
            if r["id"] == p_inbox_id and r["user_id"] == p_user_id and r.get("opened_at") is None:
                r["opened_at"] = self.now()
                return True
        return False


class FakeExpo:
    calls = []
    replies = {}
    status = 200

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None, headers=None):
        FakeExpo.calls.append(json)
        tickets = [FakeExpo.replies.get(m["to"], {"status": "ok", "id": "x"}) for m in json]

        class R:
            status_code = FakeExpo.status
            text = "err"

            def json(self_inner):
                return {"data": tickets}

        return R()


# =====================================================
# Fixtures
# =====================================================

def _user(role, user_id, is_internal=False):
    return TokenData(user_id=user_id, email=f"{user_id}@example.com", user_role=role,
                     jti="j", exp=datetime.utcnow() + timedelta(hours=1), is_internal=is_internal)


@pytest.fixture(autouse=True)
def _fresh_flag_cache():
    invalidate_feature_cache()
    yield
    invalidate_feature_cache()


@pytest.fixture()
def fake_expo(monkeypatch):
    FakeExpo.calls, FakeExpo.replies, FakeExpo.status = [], {}, 200
    monkeypatch.setattr(push_module.httpx, "AsyncClient", FakeExpo)
    return FakeExpo


@pytest.fixture()
def no_quiet_hours(monkeypatch):
    monkeypatch.setattr(settings, "NOTIFICATION_QUIET_HOURS_START", 0)
    monkeypatch.setattr(settings, "NOTIFICATION_QUIET_HOURS_END", 0)


@pytest.fixture()
def db():
    d = FakeDB()
    # Gate open by default; the gate itself is tested at the bottom of this file.
    d.tables["feature_flags"] = [{"key": "push_notifications", "status": "enabled"}]
    d.tables["profiles"] = [
        {"id": "c1", "full_name": "Asha Verma", "email": "asha@example.com", "city": "Lucknow",
         "user_role": "customer", "marketing_push_opt_in": True},
        {"id": "c2", "full_name": "Ravi", "email": "ravi@example.com", "city": None,
         "user_role": "customer", "marketing_push_opt_in": False},
        {"id": "c3", "full_name": "Neha", "email": "neha@example.com", "city": "Delhi",
         "user_role": "customer", "marketing_push_opt_in": True},
        {"id": "admin-1", "full_name": "Admin", "email": "admin-1@example.com",
         "user_role": "admin", "marketing_push_opt_in": True},
    ]
    d.tables["device_tokens"] = [
        {"user_id": "c1", "expo_push_token": "ExponentPushToken[c1a]", "is_active": True, "app": "customer-app"},
        {"user_id": "c1", "expo_push_token": "ExponentPushToken[c1b]", "is_active": True, "app": "customer-app"},
        {"user_id": "c1", "expo_push_token": "ExponentPushToken[c1p]", "is_active": True, "app": "partner-app"},
        {"user_id": "c2", "expo_push_token": "ExponentPushToken[c2]", "is_active": True, "app": "customer-app"},
        # c3 has no phone: inbox only
    ]
    return d


@pytest.fixture()
def client_as(app, db):
    def _make(role="admin", user_id="admin-1", is_internal=False):
        app.dependency_overrides[get_db_client] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: _user(role, user_id, is_internal)
        return TestClient(app)
    yield _make
    app.dependency_overrides.pop(get_db_client, None)
    app.dependency_overrides.pop(get_current_user, None)


def _draft(client, **over):
    body = {"title": "Hi {first_name}", "body": "New offers in {city}", "action": {"type": "offers"}, **over}
    r = client.post(ADMIN, json=body)
    assert r.status_code == 201, r.text
    return r.json()["campaign"]


# =====================================================
# Schemas
# =====================================================

def test_filters_drop_empty_and_false_values():
    f = AudienceFilters(cities=["  ", ""], genders=[], has_cart_items=False, booking_activity="any",
                        has_product_orders=True, inactive_days=30)
    assert f.to_sql() == {"has_product_orders": True, "inactive_days": 30}
    assert AudienceFilters().to_sql() == {}


def test_filters_normalise_indian_phones():
    f = AudienceFilters(phones=["98765 43210", "+919876543211", "09876543212", "919876543213"])
    assert f.phones == ["+919876543210", "+919876543211", "+919876543212", "+919876543213"]
    with pytest.raises(ValidationError):
        AudienceFilters(phones=["12345"])


def test_filters_reject_contradictions():
    with pytest.raises(ValidationError):
        AudienceFilters(age_min=40, age_max=20)
    with pytest.raises(ValidationError):
        AudienceFilters(booking_activity="never_booked", inactive_days=30)


def test_action_shapes():
    assert NotificationAction(type="salon", id=str(uuid.uuid4())).id
    with pytest.raises(ValidationError):
        NotificationAction(type="salon")
    with pytest.raises(ValidationError):
        NotificationAction(type="url", url="http://insecure.example.com")
    # stray id/url on a type that doesn't use them is dropped
    a = NotificationAction(type="offers", id=str(uuid.uuid4()), url="https://x.com", query="x")
    assert a.id is None and a.url is None and a.query is None
    assert NotificationAction(type="search", query="  facial ").query == "facial"
    with pytest.raises(ValidationError):
        NotificationAction(type="search", query=" ")
    with pytest.raises(ValidationError):
        NotificationAction(type="service", id=str(uuid.uuid4()))


def test_campaign_update_follows_partial_update_contract():
    u = CampaignUpdate(title="  ", body="New body", image_url="")
    assert u.changes() == {"body": "New body"}           # blank = untouched
    assert CampaignUpdate(image_url=None).changes() == {"image_url": None}   # null = clear
    assert CampaignUpdate().changes() == {}
    with pytest.raises(ValidationError):
        CampaignCreate(title="t", body="b", image_url="http://x.com/a.png")


def test_render_text_and_quiet_hours():
    assert render_text("Hi {first_name} in {city}", "Asha Verma", "Lucknow") == "Hi Asha in Lucknow"
    assert render_text("Hi {first_name} in {city}", None, "  ") == "Hi there in your city"
    assert in_quiet_hours(datetime(2026, 11, 28, 23, 0, tzinfo=IST))
    assert in_quiet_hours(datetime(2026, 11, 28, 7, 59, tzinfo=IST))
    assert not in_quiet_hours(datetime(2026, 11, 28, 8, 0, tzinfo=IST))
    assert not in_quiet_hours(datetime(2026, 11, 28, 21, 59, tzinfo=IST))


# =====================================================
# Admin endpoints
# =====================================================

def test_admin_endpoints_reject_non_admins(client_as):
    client = client_as(role="customer", user_id="c1")
    assert client.get(ADMIN).status_code == 403
    assert client.post(f"{BASE}/admin/audience/preview", json={}).status_code == 403


def test_create_list_get_update_delete_draft(client_as, db):
    client = client_as()
    c = _draft(client, filters={"cities": ["Lucknow"], "genders": []})
    assert c["status"] == "draft" and c["created_by"] == "admin-1"
    assert c["filters"] == {"cities": ["Lucknow"]}

    listed = client.get(ADMIN).json()
    assert listed["total"] == 1 and listed["campaigns"][0]["id"] == c["id"]
    assert client.get(f"{ADMIN}/{c['id']}").json()["campaign"]["title"] == "Hi {first_name}"

    r = client.put(f"{ADMIN}/{c['id']}", json={"title": "Changed", "body": ""})
    assert r.status_code == 200
    assert r.json()["campaign"]["title"] == "Changed"
    assert r.json()["campaign"]["body"] == "New offers in {city}"

    assert client.delete(f"{ADMIN}/{c['id']}").status_code == 200
    assert client.get(f"{ADMIN}/{c['id']}").status_code == 404


def test_audience_preview(client_as):
    r = client_as().post(f"{BASE}/admin/audience/preview", json={"filters": {}})
    assert r.status_code == 200
    assert r.json()["matched"] == 3 and r.json()["reachable"] == 1   # c2 opted out, c3 no phone


def test_send_now_writes_inbox_and_pushes(client_as, db, fake_expo, no_quiet_hours):
    client = client_as()
    c = _draft(client)
    r = client.post(f"{ADMIN}/{c['id']}/send")
    assert r.status_code == 202 and r.json()["campaign"]["status"] == "sending"

    # background task already ran inside TestClient
    final = client.get(f"{ADMIN}/{c['id']}").json()["campaign"]
    assert final["status"] == "sent" and final["sent_at"]
    assert final["pushed_count"] == 1 and final["failed_count"] == 0

    inbox = db.tables["notification_inbox"]
    assert {r["user_id"] for r in inbox} == {"c1", "c2", "c3"}      # everyone gets the inbox row
    pushed = [r for r in inbox if r["pushed_at"]]
    assert [r["user_id"] for r in pushed] == ["c1"]                 # opted-out and phoneless don't

    messages = [m for call in fake_expo.calls for m in call]
    assert {m["to"] for m in messages} == {"ExponentPushToken[c1a]", "ExponentPushToken[c1b]"}  # not partner-app
    assert messages[0]["title"] == "Hi Asha" and messages[0]["body"] == "New offers in Lucknow"
    assert messages[0]["channelId"] == "offers"
    assert messages[0]["data"]["action"] == {"type": "offers", "id": None, "url": None, "query": None}
    assert messages[0]["data"]["inbox_id"] == pushed[0]["id"]
    assert "richContent" not in messages[0]                          # no image, no richContent


def test_campaign_image_goes_into_the_push(client_as, fake_expo, no_quiet_hours):
    client = client_as()
    image = "https://res.cloudinary.com/demo/image/upload/offer.png"
    c = _draft(client, image_url=image)
    client.post(f"{ADMIN}/{c['id']}/send")
    sent = [m for call in fake_expo.calls for m in call]
    assert sent and all(m["richContent"] == {"image": image} for m in sent)

    fake_expo.calls.clear()
    client.post(f"{ADMIN}/{c['id']}/test", json={"email": "asha@example.com"})
    assert fake_expo.calls[-1][0]["richContent"] == {"image": image}


def test_send_twice_is_rejected(client_as, fake_expo, no_quiet_hours):
    client = client_as()
    c = _draft(client)
    assert client.post(f"{ADMIN}/{c['id']}/send").status_code == 202
    r = client.post(f"{ADMIN}/{c['id']}/send")
    assert r.status_code == 409 and "sent" in r.json()["message"]
    assert client.put(f"{ADMIN}/{c['id']}", json={"title": "x"}).status_code == 409
    assert client.delete(f"{ADMIN}/{c['id']}").status_code == 409


def test_send_blocked_in_quiet_hours(client_as, monkeypatch):
    monkeypatch.setattr(ns_module, "in_quiet_hours", lambda _moment: True)
    client = client_as()
    c = _draft(client)
    r = client.post(f"{ADMIN}/{c['id']}/send")
    assert r.status_code == 400 and "IST" in r.json()["message"]
    assert client.get(f"{ADMIN}/{c['id']}").json()["campaign"]["status"] == "draft"


def test_schedule_validation_and_unschedule(client_as, no_quiet_hours):
    client = client_as()
    c = _draft(client)
    url = f"{ADMIN}/{c['id']}"
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    assert client.post(f"{url}/schedule", json={"scheduled_at": past}).status_code == 400
    assert client.post(f"{url}/schedule", json={"scheduled_at": "2030-01-01T10:00:00"}).status_code == 422  # naive

    later = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    r = client.post(f"{url}/schedule", json={"scheduled_at": later})
    assert r.status_code == 200 and r.json()["campaign"]["status"] == "scheduled"
    assert client.delete(url).status_code == 409                      # unschedule first

    r = client.post(f"{url}/unschedule")
    assert r.status_code == 200
    assert r.json()["campaign"]["status"] == "draft" and r.json()["campaign"]["scheduled_at"] is None
    assert client.post(f"{url}/unschedule").status_code == 409


def test_scheduler_claims_only_due_campaigns(db, fake_expo):
    now = datetime.now(timezone.utc)
    db.tables["notification_campaigns"] = [
        {"id": "due", "title": "Due", "body": "b", "action": {"type": "home"}, "status": "scheduled",
         "scheduled_at": (now - timedelta(minutes=1)).isoformat()},
        {"id": "later", "title": "Later", "body": "b", "action": {"type": "home"}, "status": "scheduled",
         "scheduled_at": (now + timedelta(hours=1)).isoformat()},
        {"id": "draft", "title": "Draft", "body": "b", "action": {"type": "home"}, "status": "draft",
         "scheduled_at": None},
    ]
    service = NotificationService(db)
    claimed = asyncio.run(service.claim_due_campaigns())
    assert [c["id"] for c in claimed] == ["due"]
    assert asyncio.run(service.claim_due_campaigns()) == []           # second instance gets nothing
    result = asyncio.run(service.run_send(claimed[0]))
    assert result["status"] == "sent" and result["targeted"] == 3
    statuses = {c["id"]: c["status"] for c in db.tables["notification_campaigns"]}
    assert statuses == {"due": "sent", "later": "scheduled", "draft": "draft"}


def test_run_send_records_failure_instead_of_raising(db, monkeypatch):
    db.tables["notification_campaigns"] = [{"id": "c", "title": "t", "body": "b", "status": "sending"}]

    def boom(**_):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "_rpc_enqueue_notification_campaign", boom)
    result = asyncio.run(NotificationService(db).run_send({"id": "c"}))
    assert result["status"] == "failed"
    row = db.tables["notification_campaigns"][0]
    assert row["status"] == "failed" and "db down" in row["last_error"]


def test_run_send_pages_through_recipients(db, fake_expo, monkeypatch):
    monkeypatch.setattr(ns_module, "PUSH_PAGE_SIZE", 1)
    for i in range(4):
        db.tables["profiles"].append({"id": f"x{i}", "full_name": f"X{i}", "city": None,
                                      "user_role": "customer", "marketing_push_opt_in": True})
        db.tables["device_tokens"].append({"user_id": f"x{i}", "expo_push_token": f"ExponentPushToken[x{i}]",
                                           "is_active": True, "app": "customer-app"})
    db.tables["notification_campaigns"] = [{"id": "c", "title": "t", "body": "b", "status": "sending"}]
    result = asyncio.run(NotificationService(db).run_send({"id": "c"}))
    assert result["targeted"] == 7 and result["pushed"] == 5          # c1 + x0..x3


def test_dead_token_counts_as_failed(db, fake_expo, no_quiet_hours):
    fake_expo.replies["ExponentPushToken[c1a]"] = {"status": "error", "details": {"error": "DeviceNotRegistered"}}
    db.tables["notification_campaigns"] = [{"id": "c", "title": "t", "body": "b", "status": "sending"}]
    result = asyncio.run(NotificationService(db).run_send({"id": "c"}))
    assert result["pushed"] == 1 and result["failed"] == 1             # c1b still delivered
    dead = next(d for d in db.tables["device_tokens"] if d["expo_push_token"] == "ExponentPushToken[c1a]")
    assert dead["is_active"] is False


def test_test_send_targets_one_account(client_as, db, fake_expo):
    client = client_as()
    c = _draft(client)
    r = client.post(f"{ADMIN}/{c['id']}/test", json={"email": "ASHA@example.com"})
    assert r.status_code == 200 and r.json()["devices"] == 2
    messages = fake_expo.calls[0]
    assert messages[0]["title"] == "Hi Asha" and messages[0]["data"]["type"] == "campaign_test"
    assert not db.tables.get("notification_inbox")                   # a test writes no inbox row
    assert client.get(f"{ADMIN}/{c['id']}").json()["campaign"]["status"] == "draft"

    r = client.post(f"{ADMIN}/{c['id']}/test", json={"email": "neha@example.com"})
    assert r.status_code == 400 and "no phone" in r.json()["message"]
    assert client.post(f"{ADMIN}/{c['id']}/test", json={"email": "nobody@example.com"}).status_code == 404


# =====================================================
# Inbox + preferences
# =====================================================

def _seed_inbox(db, user_id, n):
    rows = db.tables.setdefault("notification_inbox", [])
    for i in range(n):
        rows.append({"id": str(uuid.uuid4()), "user_id": user_id, "campaign_id": None, "kind": "transactional",
                     "type": "booking_confirmed", "title": f"T{i}", "body": "b", "image_url": None,
                     "action": {"type": "home"}, "read_at": None, "opened_at": None, "created_at": db.now()})
    return rows


def test_inbox_pages_newest_first(client_as, db):
    _seed_inbox(db, "c1", 5)
    _seed_inbox(db, "c3", 2)
    client = client_as(role="customer", user_id="c1")
    first = client.get(f"{BASE}/inbox", params={"limit": 3}).json()
    assert [i["title"] for i in first["items"]] == ["T4", "T3", "T2"]
    assert first["unread_count"] == 5 and first["next_before"]
    second = client.get(f"{BASE}/inbox", params={"limit": 3, "before": first["next_before"]}).json()
    assert [i["title"] for i in second["items"]] == ["T1", "T0"]
    assert second["next_before"] is None


def test_read_and_opened_are_scoped_to_owner(client_as, db):
    rows = _seed_inbox(db, "c1", 2)
    other = _seed_inbox(db, "c3", 1)[-1]
    client = client_as(role="customer", user_id="c1")
    assert client.post(f"{BASE}/inbox/{other['id']}/read").json()["updated"] == 0
    assert client.post(f"{BASE}/inbox/{rows[0]['id']}/read").json()["updated"] == 1
    assert client.post(f"{BASE}/inbox/{rows[0]['id']}/read").json()["updated"] == 0
    assert client.get(f"{BASE}/inbox/unread-count").json()["unread_count"] == 1
    assert client.post(f"{BASE}/inbox/{rows[1]['id']}/opened").json()["updated"] == 1
    assert client.post(f"{BASE}/inbox/{rows[1]['id']}/opened").json()["updated"] == 0
    assert client.post(f"{BASE}/inbox/read-all").json()["updated"] == 1
    assert client.post(f"{BASE}/inbox/not-a-uuid/read").status_code == 422


def test_preferences_round_trip(client_as, db):
    client = client_as(role="customer", user_id="c1")
    assert client.get(f"{BASE}/preferences").json()["marketing_push_opt_in"] is True
    r = client.put(f"{BASE}/preferences", json={"marketing_push_opt_in": False})
    assert r.json()["marketing_push_opt_in"] is False
    assert db.tables["profiles"][0]["marketing_push_opt_in"] is False


# =====================================================
# Transactional helper
# =====================================================

def test_notify_user_writes_inbox_and_pushes_even_when_opted_out(db, fake_expo):
    service = NotificationService(db)
    inbox_id = asyncio.run(service.notify_user("c2", "booking_confirmed", "Booked", "See you",
                                               {"type": "booking", "id": str(uuid.uuid4())}))
    row = next(r for r in db.tables["notification_inbox"] if r["id"] == inbox_id)
    assert row["kind"] == "transactional" and row["pushed_at"]
    msg = fake_expo.calls[0][0]
    assert msg["to"] == "ExponentPushToken[c2]" and msg["channelId"] == "bookings"
    assert msg["data"]["inbox_id"] == inbox_id


def test_notify_user_never_raises(db, monkeypatch):
    def broken(_name):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "table", broken)
    assert asyncio.run(NotificationService(db).notify_user("c1", "x", "t", "b")) is None
    assert asyncio.run(NotificationService(db).notify_user(None, "x", "t", "b")) is None


# =====================================================
# Feature gate (docs/FEATURE_FLAGS.md)
# =====================================================

@pytest.mark.parametrize("method,path", [
    ("get", ADMIN),
    ("post", ADMIN),
    ("post", f"{BASE}/admin/audience/preview"),
    ("post", f"{ADMIN}/{uuid.uuid4()}/send"),
    ("post", f"{ADMIN}/{uuid.uuid4()}/test"),
    ("delete", f"{ADMIN}/{uuid.uuid4()}"),
])
def test_client_admin_gets_404_while_feature_is_internal(client_as, db, method, path):
    db.tables["feature_flags"] = [{"key": "push_notifications", "status": "internal"}]
    r = getattr(client_as(), method)(path, json={}) if method != "get" and method != "delete"         else getattr(client_as(), method)(path)
    assert r.status_code == 404


def test_notification_image_upload_is_gated(client_as, db):
    db.tables["feature_flags"] = [{"key": "push_notifications", "status": "internal"}]
    files = {"file": ("a.png", b"fake-png-bytes", "image/png")}
    r = client_as().post(f"{settings.API_PREFIX}/upload/cloudinary-notification-image", files=files)
    assert r.status_code == 404


def test_internal_staff_reach_campaigns_while_feature_is_internal(client_as, db):
    db.tables["feature_flags"] = [{"key": "push_notifications", "status": "internal"}]
    assert client_as(is_internal=True).get(ADMIN).status_code == 200


def test_disabled_feature_blocks_staff_too(client_as, db):
    db.tables["feature_flags"] = [{"key": "push_notifications", "status": "disabled"}]
    assert client_as(is_internal=True).get(ADMIN).status_code == 404


def test_customer_routes_are_not_gated(client_as, db):
    db.tables["feature_flags"] = [{"key": "push_notifications", "status": "disabled"}]
    client = client_as(role="customer", user_id="c1")
    assert client.get(f"{BASE}/inbox").status_code == 200
    assert client.get(f"{BASE}/preferences").status_code == 200
