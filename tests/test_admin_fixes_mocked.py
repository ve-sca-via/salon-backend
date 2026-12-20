"""
Mocked tests for admin endpoints that used to misreport what happened:
deleting a service category, the dashboard's "today", and the activity feed.

No marker -> these run in the fast (no-stack) job.
"""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.auth import TokenData, require_admin
from app.core.config import settings
from app.core.database import get_db_client
from app.services import admin_service, activity_log_service

API = settings.API_PREFIX
CATEGORY_IDS = [f"00000000-0000-4000-8000-00000000000{n}" for n in range(3)]


class _Resp:
    def __init__(self, data):
        self.data = data
        self.count = len(data) if isinstance(data, list) else None


class _Query:
    """The few supabase-py operations these routes use."""

    def __init__(self, db, name):
        self.db, self.name = db, name
        self.op, self.values, self.filters, self.one = "select", None, [], False

    def select(self, *_args, **_kwargs):
        return self

    def update(self, values):
        self.op, self.values = "update", values
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, col, val):
        self.filters.append(lambda r: r.get(col) == val)
        return self

    def gt(self, col, val):
        self.filters.append(lambda r: r.get(col) > val)
        return self

    def gte(self, col, val):
        self.filters.append(lambda r: r.get(col) >= val)
        return self

    def lte(self, col, val):
        self.filters.append(lambda r: r.get(col) <= val)
        return self

    def single(self):
        self.one = True
        return self

    def execute(self):
        if (self.name, self.op) in self.db.broken:
            raise RuntimeError("database unavailable")
        rows = self.db.rows.setdefault(self.name, [])
        hit = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "delete":
            self.db.rows[self.name] = [r for r in rows if r not in hit]
        elif self.op == "update":
            for r in hit:
                r.update(self.values)
        data = [dict(r) for r in hit]
        return _Resp((data[0] if data else None) if self.one else data)


class FakeDB:
    """Like the real client, it has no `func`."""

    def __init__(self):
        self.rows, self.broken = {}, set()

    def table(self, name):
        return _Query(self, name)


@pytest.fixture()
def admin(app, monkeypatch):
    db = FakeDB()
    app.dependency_overrides[get_db_client] = lambda: db
    app.dependency_overrides[require_admin] = lambda: TokenData(
        user_id="admin-1", email="admin@example.com", user_role="admin",
        jti="jti", exp=datetime.utcnow() + timedelta(hours=1),
    )
    monkeypatch.setattr(activity_log_service, "get_db", lambda: db)
    client = TestClient(app, raise_server_exceptions=False)
    client.db = db
    yield client
    app.dependency_overrides.pop(get_db_client, None)
    app.dependency_overrides.pop(require_admin, None)


def _seed_categories(db):
    db.rows["service_categories"] = [
        {"id": cid, "name": f"Category {n}", "display_order": n}
        for n, cid in enumerate(CATEGORY_IDS)
    ]


def test_deleting_a_category_succeeds_and_closes_the_gap(admin):
    _seed_categories(admin.db)

    r = admin.delete(f"{API}/admin/service-categories/{CATEGORY_IDS[0]}")

    assert r.status_code == 200, r.text
    left = {c["id"]: c["display_order"] for c in admin.db.rows["service_categories"]}
    assert left == {CATEGORY_IDS[1]: 0, CATEGORY_IDS[2]: 1}


def test_a_renumbering_failure_does_not_report_the_delete_as_failed(admin):
    _seed_categories(admin.db)
    admin.db.broken.add(("service_categories", "update"))

    r = admin.delete(f"{API}/admin/service-categories/{CATEGORY_IDS[0]}")

    assert r.status_code == 200, r.text
    assert len(admin.db.rows["service_categories"]) == 2


def test_todays_bookings_uses_the_indian_date(admin, monkeypatch):
    # 00:30 in India on the 2nd is still the 1st in UTC.
    monkeypatch.setattr(admin_service, "now_ist", lambda: datetime(2000, 1, 2, 0, 30))
    admin.db.rows["bookings"] = [
        {"id": "b1", "booking_date": "2000-01-01"},
        {"id": "b2", "booking_date": "2000-01-02"},
        {"id": "b3", "booking_date": "2000-01-02"},
    ]

    r = admin.get(f"{API}/admin/stats")

    assert r.status_code == 200, r.text
    assert r.json()["today_bookings"] == 2


def test_recent_activity_failure_is_an_error_not_an_empty_list(admin):
    class Broken:
        def table(self, _name):
            raise RuntimeError("database unavailable")

    activity_log_service.get_db = lambda: Broken()  # restored by the fixture's monkeypatch

    r = admin.get(f"{API}/admin/recent-activity")

    assert r.status_code == 500
