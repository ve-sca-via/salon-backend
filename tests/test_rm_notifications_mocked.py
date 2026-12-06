"""
Relationship-manager pushes (app/services/rm_notifications.py): wording, the
data the Partner app routes on, and that "salon is live" fires exactly once,
only when the last of active / verified / fee-paid flips.

Reuses the in-memory Supabase / Expo fakes from the campaign tests.
"""
import asyncio

from app.services.rm_notifications import (
    RMNotifications,
    SUBMISSIONS_CHANNEL,
    approved_copy,
    live_copy,
    rejected_copy,
)
from app.services.salon_service import SalonService
from tests.test_notification_campaigns_mocked import db, fake_expo  # noqa: F401  (fixtures)

RM = "rm-1"
RM_TOKEN = "ExponentPushToken[rm1]"


def run(coro):
    return asyncio.run(coro)


def _messages(fake_expo):
    return [m for call in fake_expo.calls for m in call]


def _with_rm(db, *, salon=None, request_type="salon"):
    db.tables["device_tokens"].append(
        {"user_id": RM, "expo_push_token": RM_TOKEN, "is_active": True, "app": "partner-app"}
    )
    db.tables["vendor_join_requests"] = [{"id": "req-1", "rm_id": RM, "request_type": request_type}]
    row = {
        "id": "s1", "business_name": "Glow Studio", "join_request_id": "req-1", "salon_type": request_type,
        "is_active": False, "is_verified": False, "registration_fee_paid": False, "rm_live_notified_at": None,
        **(salon or {}),
    }
    db.tables["salons"] = [row]
    return row


# ---------------- wording ----------------

def test_approved_copy_names_the_next_step_per_request_type():
    salon = approved_copy("Glow Studio", "salon", 10)
    assert salon == {
        "title": "Approved: Glow Studio",
        "body": "+10 points. The owner has been emailed a link to finish registration.",
    }
    buyer = approved_copy("Sharma Traders", "regular_buyer", None)
    assert buyer["body"] == "They can now sign in to Lubist Partner with their phone."


def test_rejected_copy_trims_a_long_reason_and_handles_none():
    long_reason = "Photos   are blurry. " * 20
    body = rejected_copy("Glow Studio", long_reason)["body"]
    assert body.endswith("… Fix it and resubmit.")
    assert "  " not in body
    assert rejected_copy("Glow Studio", None)["body"] == "Open it to see the admin's note, then resubmit."


def test_live_copy_differs_for_buyers():
    assert live_copy("Glow Studio", "salon")["title"] == "Glow Studio is live on Lubist"
    assert live_copy("Sharma Traders", "regular_buyer")["title"] == "Sharma Traders is active"


# ---------------- approved / rejected ----------------

def test_request_approved_pushes_to_the_rm_on_the_submissions_channel(db, fake_expo):
    _with_rm(db)
    sent = run(RMNotifications(db).request_approved(RM, "req-1", "Glow Studio", "salon", 10))
    assert sent == 1
    (msg,) = _messages(fake_expo)
    assert msg["to"] == RM_TOKEN
    assert msg["channelId"] == SUBMISSIONS_CHANNEL
    assert msg["data"] == {"type": "vendor_request", "request_id": "req-1", "status": "approved"}


def test_request_rejected_carries_the_reason(db, fake_expo):
    _with_rm(db)
    run(RMNotifications(db).request_rejected(RM, "req-1", "Glow Studio", "Cover photo is a stock image."))
    (msg,) = _messages(fake_expo)
    assert msg["title"] == "Sent back: Glow Studio"
    assert msg["body"] == "Cover photo is a stock image. Fix it and resubmit."
    assert msg["data"]["status"] == "rejected"


def test_an_rm_without_a_phone_is_a_quiet_no_op(db, fake_expo):
    assert run(RMNotifications(db).request_approved(None, "req-1", "Glow Studio", "salon", 10)) == 0
    assert run(RMNotifications(db).request_rejected("nobody", "req-1", "Glow Studio", "x")) == 0
    assert _messages(fake_expo) == []


# ---------------- salon live ----------------

def test_live_waits_for_all_three_flags(db, fake_expo):
    salon = _with_rm(db, salon={"is_active": True, "registration_fee_paid": True})
    assert run(RMNotifications(db).salon_live_if_ready("s1")) is False      # not verified yet
    assert _messages(fake_expo) == []
    assert salon["rm_live_notified_at"] is None

    salon["is_verified"] = True
    assert run(RMNotifications(db).salon_live_if_ready("s1")) is True
    (msg,) = _messages(fake_expo)
    assert msg["title"] == "Glow Studio is live on Lubist"
    assert msg["data"] == {"type": "vendor_request", "request_id": "req-1", "status": "live"}
    assert salon["rm_live_notified_at"] is not None


def test_live_fires_once_even_when_called_again(db, fake_expo):
    _with_rm(db, salon={"is_active": True, "is_verified": True, "registration_fee_paid": True})
    service = RMNotifications(db)
    assert run(service.salon_live_if_ready("s1")) is True
    # The Razorpay webhook after the verify call, or an admin toggling the salon.
    assert run(service.salon_live_if_ready("s1")) is False
    assert len(_messages(fake_expo)) == 1


def test_live_skips_salons_created_outside_the_rm_flow(db, fake_expo):
    _with_rm(db, salon={"is_active": True, "is_verified": True, "registration_fee_paid": True,
                        "join_request_id": None})
    assert run(RMNotifications(db).salon_live_if_ready("s1")) is False
    assert _messages(fake_expo) == []


def test_admin_activating_the_last_flag_triggers_live(db, fake_expo):
    _with_rm(db, salon={"is_verified": True, "registration_fee_paid": True})
    run(SalonService(db_client=db).update_salon("s1", {"is_active": True}))
    (msg,) = _messages(fake_expo)
    assert msg["data"]["status"] == "live"


def test_unrelated_admin_edits_do_not_check_live(db, fake_expo):
    _with_rm(db, salon={"is_active": True, "is_verified": True, "registration_fee_paid": True})
    db.log.clear()
    run(SalonService(db_client=db).update_salon("s1", {"description": "New description"}))
    assert _messages(fake_expo) == []
    assert db.log == [("update", "salons")]          # no claim attempt
