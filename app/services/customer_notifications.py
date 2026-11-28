"""
Customer transactional notifications - one place for the wording and the
triggers (docs/NOTIFICATIONS_FEATURE_PLAN.md, phase 4).

Every method writes an inbox row and pushes to the customer's customer-app
phones through `NotificationService.notify_user` (bookings channel, ignores the
marketing opt-out). The event methods never raise: a notification failure must
never fail the booking / order change that triggered it, so callers just await
them. `send_due_reminders` is the exception - the scheduler loop catches it.

| type                | sent when                                                  |
|---------------------|------------------------------------------------------------|
| booking_confirmed   | a paid booking is created, or a vendor confirms a pending one |
| booking_cancelled   | someone other than the customer (admin) cancels it         |
| booking_reminder    | BOOKING_REMINDER_LEAD_MINUTES before the earliest slot     |
| order_shipped       | order moves to shipped (admin or courier webhook)          |
| order_delivered     | order moves to delivered                                   |
| order_cancelled     | a PAID order is cancelled (refund follows)                 |
| order_refunded      | admin marks a cancelled order refunded                     |
"""
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.core.database import db_exec
from app.services.notification_service import IST, NotificationService
from app.utils.scheduling import parse_slot_time

logger = logging.getLogger(__name__)

BOOKING_FIELDS = "id, customer_id, booking_date, time_slots, status, created_at, salons(business_name)"
REMINDER_BATCH = 200


def _date_label(value: Any) -> str:
    """'2026-11-29' -> 'Sun, 29 Nov'. Falls back to the raw value."""
    try:
        day = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
        return day.strftime("%a, %d %b").replace(" 0", " ")
    except (TypeError, ValueError):
        return str(value or "")


def _time_label(slot: Optional[str]) -> str:
    """'14:30:00' or '02:30 PM' -> '2:30 PM'. Falls back to the raw value."""
    parsed = parse_slot_time(slot) if slot else None
    if not parsed:
        return slot or ""
    return parsed.strftime("%I:%M %p").lstrip("0")


def earliest_start(booking: Dict[str, Any]) -> Optional[datetime]:
    """The booking's earliest slot as an IST datetime, or None if unparsable."""
    try:
        day = date.fromisoformat(str(booking.get("booking_date"))[:10])
    except (TypeError, ValueError):
        return None
    times = [t for t in (parse_slot_time(s) for s in (booking.get("time_slots") or []) if s) if t]
    if not times:
        return None
    return datetime.combine(day, min(times), tzinfo=IST)


def _first_slot(booking: Dict[str, Any]) -> Optional[str]:
    slots = booking.get("time_slots") or []
    start = earliest_start(booking)
    if start:
        return start.strftime("%H:%M:%S")
    return slots[0] if slots else None


def _salon_name(booking: Dict[str, Any]) -> str:
    salon = booking.get("salons") or {}
    return salon.get("business_name") or "the salon"


def _rupees(amount: Any) -> str:
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return ""
    return f"₹{value:,.0f}" if value == int(value) else f"₹{value:,.2f}"


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class CustomerNotifications:
    def __init__(self, db_client):
        self.db = db_client
        self.notifier = NotificationService(db_client)

    # ---------------- bookings ----------------

    async def _load_booking(self, booking_id: str) -> Optional[Dict[str, Any]]:
        try:
            response = await db_exec(
                self.db.table("bookings").select(BOOKING_FIELDS).eq("id", booking_id).limit(1)
            )
            return (response.data or [None])[0]
        except Exception as error:
            logger.warning(f"Could not load booking {booking_id} for a notification: {error}")
            return None

    @staticmethod
    def _booking_action(booking: Dict[str, Any]) -> Dict[str, Any]:
        return {"type": "booking", "id": str(booking["id"])}

    async def booking_confirmed(self, booking_id: str, booking: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Pass `booking` (row + salons.business_name) when the caller has it, to skip the read."""
        booking = booking or await self._load_booking(booking_id)
        if not booking or booking.get("status") != "confirmed":
            return None
        when = f"{_date_label(booking.get('booking_date'))} at {_time_label(_first_slot(booking))}"
        return await self.notifier.notify_user(
            booking.get("customer_id"),
            "booking_confirmed",
            "Booking confirmed",
            f"{_salon_name(booking)} · {when}. See you there!",
            self._booking_action(booking),
        )

    async def booking_cancelled(self, booking_id: str, reason: Optional[str] = None) -> Optional[str]:
        booking = await self._load_booking(booking_id)
        if not booking:
            return None
        when = f"{_date_label(booking.get('booking_date'))} at {_time_label(_first_slot(booking))}"
        body = f"Your booking at {_salon_name(booking)} on {when} was cancelled."
        if reason and reason.strip():
            body += f" Reason: {reason.strip()[:120]}"
        return await self.notifier.notify_user(
            booking.get("customer_id"),
            "booking_cancelled",
            "Booking cancelled",
            body,
            self._booking_action(booking),
        )

    async def send_due_reminders(self, now: Optional[datetime] = None) -> int:
        """
        Remind customers of confirmed bookings starting within the lead time.

        Each booking is claimed with one conditional UPDATE on
        `reminder_sent_at IS NULL`, so two server instances can't both remind.
        A booking made inside the lead window gets no reminder: its
        confirmation arrived moments ago. Returns how many reminders went out.
        """
        now = (now or datetime.now(timezone.utc)).astimezone(IST)
        lead = timedelta(minutes=settings.BOOKING_REMINDER_LEAD_MINUTES)
        today = now.date()
        response = await db_exec(
            self.db.table("bookings")
            .select(BOOKING_FIELDS)
            .eq("status", "confirmed")
            .is_("reminder_sent_at", "null")
            .in_("booking_date", [today.isoformat(), (today + timedelta(days=1)).isoformat()])
            .limit(REMINDER_BATCH)
        )
        sent = 0
        for booking in response.data or []:
            start = earliest_start(booking)
            if not start or not (start - lead <= now < start):
                continue
            created = _parse_ts(booking.get("created_at"))
            if created and created > start - lead:
                continue
            claimed = await db_exec(
                self.db.table("bookings")
                .update({"reminder_sent_at": now.astimezone(timezone.utc).isoformat()})
                .eq("id", booking["id"])
                .is_("reminder_sent_at", "null")
            )
            if not claimed.data:
                continue
            day = "today" if start.date() == today else "tomorrow"
            inbox_id = await self.notifier.notify_user(
                booking.get("customer_id"),
                "booking_reminder",
                "Appointment coming up",
                f"{_salon_name(booking)} {day} at {_time_label(start.strftime('%H:%M:%S'))}. See you soon!",
                self._booking_action(booking),
            )
            if inbox_id:
                sent += 1
        return sent

    # ---------------- product orders ----------------

    @staticmethod
    def _order_action(order: Dict[str, Any]) -> Dict[str, Any]:
        return {"type": "order", "id": str(order["id"])}

    async def order_status_changed(self, order: Dict[str, Any], previous: Dict[str, Any]) -> Optional[str]:
        """
        `order` is the updated row, `previous` the row before the change. Only
        shipped, delivered and a paid order's cancellation notify.
        """
        status = order.get("status")
        number = order.get("order_number") or "your order"
        if status == "shipped":
            courier = order.get("courier_name")
            title = "Your order is on its way"
            body = f"Order {number} has shipped{f' with {courier}' if courier else ''}. Tap to track it."
        elif status == "delivered":
            title = "Order delivered"
            body = f"Order {number} was delivered. Enjoy!"
        elif status == "cancelled" and previous.get("payment_status") == "completed":
            title = "Order cancelled"
            amount = _rupees(order.get("total_amount"))
            body = (
                f"Order {number} was cancelled. Your refund{f' of {amount}' if amount else ''} "
                "will be sent to your original payment method."
            )
        else:
            return None
        return await self.notifier.notify_user(
            order.get("user_id"), f"order_{status}", title, body, self._order_action(order)
        )

    async def order_refunded(self, order: Dict[str, Any]) -> Optional[str]:
        number = order.get("order_number") or "your order"
        amount = _rupees(order.get("total_amount"))
        return await self.notifier.notify_user(
            order.get("user_id"),
            "order_refunded",
            "Refund processed",
            f"{amount + ' for ' if amount else 'The payment for '}order {number} was refunded to your "
            "original payment method. It can take 5-7 working days to show up.",
            self._order_action(order),
        )

