"""
Customer transactional notifications (app/services/customer_notifications.py):
wording, the booking reminder window, and that each event fires once.

Reuses the in-memory Supabase / Expo fakes from the campaign tests.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.services.customer_notifications import CustomerNotifications, _time_label, earliest_start
from app.services.notification_service import IST
from tests.test_notification_campaigns_mocked import db, fake_expo  # noqa: F401  (fixtures)

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=IST)   # Sunday 10:00 IST


def _booking(db, id_, slots, *, day=NOW.date(), status="confirmed", created=NOW - timedelta(days=1), **extra):
    row = {
        "id": id_, "customer_id": "c1", "booking_date": day.isoformat(), "time_slots": slots,
        "status": status, "created_at": created.astimezone(timezone.utc).isoformat(),
        "reminder_sent_at": None, "salons": {"business_name": "Glow Studio"}, **extra,
    }
    db.tables.setdefault("bookings", []).append(row)
    return row


def _inbox(db, type_=None):
    return [r for r in db.tables.get("notification_inbox", []) if type_ is None or r["type"] == type_]


def run(coro):
    return asyncio.run(coro)


# ---------------- formatting ----------------

def test_time_label_accepts_db_and_display_forms():
    assert _time_label("14:30:00") == "2:30 PM"
    assert _time_label("02:30 PM") == "2:30 PM"
    assert _time_label("garbage") == "garbage"


def test_earliest_start_uses_the_earliest_slot():
    start = earliest_start({"booking_date": "2026-11-29", "time_slots": ["04:00 PM", "11:30:00"]})
    assert start == datetime(2026, 11, 29, 11, 30, tzinfo=IST)
    assert earliest_start({"booking_date": "2026-11-29", "time_slots": []}) is None


# ---------------- bookings ----------------

def test_booking_confirmed_uses_the_handed_row_and_pushes(db, fake_expo):
    row = {"id": "b1", "customer_id": "c1", "booking_date": "2026-11-29", "time_slots": ["15:00:00"],
           "status": "confirmed", "salons": {"business_name": "Glow Studio"}}
    db.log.clear()
    inbox_id = run(CustomerNotifications(db).booking_confirmed("b1", row))
    (item,) = _inbox(db)
    assert item["id"] == inbox_id and item["type"] == "booking_confirmed"
    assert item["body"] == "Glow Studio · Sun, 29 Nov at 3:00 PM. See you there!"
    assert item["action"] == {"type": "booking", "id": "b1"}
    assert ("select", "bookings") not in db.log            # no re-read
    assert fake_expo.calls[0][0]["channelId"] == "bookings"


def test_booking_confirmed_skips_a_booking_that_is_not_confirmed(db, fake_expo):
    _booking(db, "b1", ["15:00:00"], status="pending")
    assert run(CustomerNotifications(db).booking_confirmed("b1")) is None
    assert _inbox(db) == []


def test_booking_cancelled_includes_the_reason(db, fake_expo):
    _booking(db, "b1", ["15:00:00"])
    run(CustomerNotifications(db).booking_cancelled("b1", "  Salon closed for a family event  "))
    (item,) = _inbox(db)
    assert item["body"] == (
        "Your booking at Glow Studio on Sun, 29 Nov at 3:00 PM was cancelled. "
        "Reason: Salon closed for a family event"
    )


def test_booking_cancelled_for_a_missing_booking_is_silent(db, fake_expo):
    assert run(CustomerNotifications(db).booking_cancelled("nope")) is None


# ---------------- reminders ----------------

@pytest.fixture()
def two_hours(monkeypatch):
    monkeypatch.setattr(settings, "BOOKING_REMINDER_LEAD_MINUTES", 120)


def test_reminder_window(db, fake_expo, two_hours):
    _booking(db, "due", ["11:30:00"])                                  # starts in 90 min
    _booking(db, "edge", ["12:00:00"])                                 # exactly 2 h: due
    _booking(db, "early", ["12:01:00"])                                # just outside the window
    _booking(db, "started", ["09:59:00"])                              # already started
    _booking(db, "fresh", ["11:00:00"], created=NOW - timedelta(minutes=10))  # booked inside the window
    _booking(db, "cancelled", ["11:30:00"], status="cancelled")
    _booking(db, "tomorrow", ["11:30:00"], day=NOW.date() + timedelta(days=1))

    sent = run(CustomerNotifications(db).send_due_reminders(NOW))

    assert sent == 2
    reminded = {r["id"] for r in db.tables["bookings"] if r["reminder_sent_at"]}
    assert reminded == {"due", "edge"}
    bodies = sorted(r["body"] for r in _inbox(db, "booking_reminder"))
    assert bodies == ["Glow Studio today at 11:30 AM. See you soon!",
                      "Glow Studio today at 12:00 PM. See you soon!"]


def test_reminder_is_sent_once(db, fake_expo, two_hours):
    _booking(db, "due", ["11:30:00"])
    service = CustomerNotifications(db)
    assert run(service.send_due_reminders(NOW)) == 1
    assert run(service.send_due_reminders(NOW + timedelta(minutes=1))) == 0
    assert len(_inbox(db, "booking_reminder")) == 1


def test_reminder_just_after_midnight_says_tomorrow(db, fake_expo, two_hours):
    late = datetime(2026, 11, 29, 23, 0, tzinfo=IST)
    _booking(db, "b1", ["00:30:00"], day=late.date() + timedelta(days=1))
    assert run(CustomerNotifications(db).send_due_reminders(late)) == 1
    assert _inbox(db)[0]["body"] == "Glow Studio tomorrow at 12:30 AM. See you soon!"


def test_reminder_uses_earliest_of_several_slots(db, fake_expo, two_hours):
    _booking(db, "b1", ["04:00 PM", "11:00 AM"])
    assert run(CustomerNotifications(db).send_due_reminders(NOW)) == 1


# ---------------- orders ----------------

ORDER = {"id": "o1", "user_id": "c1", "order_number": "ORD-1", "total_amount": 499.5}


@pytest.mark.parametrize("status,previous_payment,type_,snippet", [
    ("shipped", "completed", "order_shipped", "has shipped with Delhivery"),
    ("delivered", "completed", "order_delivered", "was delivered"),
    ("cancelled", "completed", "order_cancelled", "refund of ₹499.50"),
])
def test_order_status_messages(db, fake_expo, status, previous_payment, type_, snippet):
    order = {**ORDER, "status": status, "courier_name": "Delhivery"}
    run(CustomerNotifications(db).order_status_changed(order, {"payment_status": previous_payment}))
    (item,) = _inbox(db)
    assert item["type"] == type_ and snippet in item["body"]
    assert item["action"] == {"type": "order", "id": "o1"}


@pytest.mark.parametrize("status,previous_payment", [("cancelled", "pending"), ("paid", "completed")])
def test_order_status_changes_that_stay_quiet(db, fake_expo, status, previous_payment):
    order = {**ORDER, "status": status}
    assert run(CustomerNotifications(db).order_status_changed(order, {"payment_status": previous_payment})) is None
    assert _inbox(db) == []


def test_order_refunded(db, fake_expo):
    run(CustomerNotifications(db).order_refunded({**ORDER, "total_amount": 2000}))
    (item,) = _inbox(db)
    assert item["title"] == "Refund processed"
    assert item["body"].startswith("₹2,000 for order ORD-1 was refunded")
