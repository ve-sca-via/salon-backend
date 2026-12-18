"""
Stuck-payment sweep (audit F-01).

A customer's money can reach Razorpay without anything reaching us: the browser
closes before the checkout callback, and the `payment.captured` webhook is the
only other way in. On 11 Oct 2026 a real payment was taken that way and no
booking was ever made, and nothing noticed until a person checked.

This sweep runs in the background scheduler. It looks at every payment we
started but never finished -- cart checkouts (`payment_intents`), product orders
and vendor registration fees -- that is old enough for the browser and webhook to
have had their chance, and asks Razorpay what actually happened to the order:

  captured   -> complete it through RazorpayWebhookService._handle_payment_captured, the
                exact code the webhook runs (amount check, booking creation,
                order settlement, registration activation, all idempotent), and
                tell admin a webhook was missed
  authorized -> money is held but not captured. We never capture here: it means
                Razorpay's auto-capture is off (audit hypothesis H-4). Tell admin
  otherwise  -> abandoned or failed checkout; nothing to do

Admin gets one email per sweep that found something, and each order is reported
once per server process.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from starlette.concurrency import run_in_threadpool

from app.core.database import db_exec

logger = logging.getLogger(__name__)

# The browser callback and the webhook normally land within seconds; give them
# this long before the sweep second-guesses them.
MIN_AGE = timedelta(minutes=10)
# Older than this is an abandoned checkout, not a lost payment. Also bounds the
# Razorpay calls: each unfinished order is checked at most MAX_AGE / interval times.
MAX_AGE = timedelta(hours=6)

COMPLETED_ACTIONS = {"booking_completed", "order_paid", "registration_recorded", "already_settled"}

FLOW_LABELS = {
    "cart_checkout": "Booking",
    "product_order": "Product order",
    "vendor_registration": "Vendor registration",
}


class PaymentReconciler:
    def __init__(self, db, client_factory: Optional[Callable] = None):
        self.db = db
        self._client_factory = client_factory or self._razorpay_client
        # Order ids already reported to admin by this process.
        self._reported: set[str] = set()
        self._warned_no_client = False

    async def _razorpay_client(self):
        from app.services.config_service import ConfigService
        from app.services.payment import RazorpayService, resolve_razorpay_credentials

        key_id, key_secret = await resolve_razorpay_credentials(ConfigService(self.db))
        if not key_id or not key_secret:
            return None
        return RazorpayService(key_id, key_secret).client

    # ------------------------------------------------------------------ #
    # candidates
    # ------------------------------------------------------------------ #
    async def candidates(self, now: Optional[datetime] = None) -> List[Tuple[str, str]]:
        """(flow, razorpay_order_id) for every payment started but not finished."""
        now = now or datetime.now(timezone.utc)
        newest = (now - MIN_AGE).isoformat()
        oldest = (now - MAX_AGE).isoformat()
        found: List[Tuple[str, str]] = []

        # A failed intent stays a candidate: Razorpay lets the customer retry on
        # the same order, so a failed first attempt can be followed by a capture.
        intents = await db_exec(
            self.db.table("payment_intents").select("razorpay_order_id")
            .in_("status", ["created", "failed"])
            .gte("created_at", oldest).lte("created_at", newest)
        )
        found += [("cart_checkout", r["razorpay_order_id"]) for r in intents.data or []]

        orders = await db_exec(
            self.db.table("product_orders").select("razorpay_order_id")
            .eq("status", "pending").eq("payment_status", "pending")
            .gte("created_at", oldest).lte("created_at", newest)
        )
        found += [("product_order", r["razorpay_order_id"])
                  for r in orders.data or [] if r.get("razorpay_order_id")]

        regs = await db_exec(
            self.db.table("vendor_registration_payments").select("razorpay_order_id")
            .eq("status", "pending")
            .gte("created_at", oldest).lte("created_at", newest)
        )
        found += [("vendor_registration", r["razorpay_order_id"])
                  for r in regs.data or [] if r.get("razorpay_order_id")]
        return found

    # ------------------------------------------------------------------ #
    # sweep
    # ------------------------------------------------------------------ #
    async def sweep(self) -> Dict[str, List[Dict[str, Any]]]:
        """Check every candidate once. Returns what was recovered and what needs a person."""
        result: Dict[str, List[Dict[str, Any]]] = {"recovered": [], "attention": []}
        candidates = await self.candidates()
        if not candidates:
            return result

        client = await self._client_factory()
        if client is None:
            if not self._warned_no_client:
                logger.warning(
                    f"Payment sweep: {len(candidates)} unfinished payment(s) but no Razorpay "
                    "credentials to check them with"
                )
                self._warned_no_client = True
            return result

        for flow, order_id in candidates:
            try:
                outcome = await self._check(client, flow, order_id)
            except Exception as e:
                logger.error(f"Payment sweep: could not check order {order_id}: {e}")
                continue
            if outcome:
                result[outcome.pop("bucket")].append(outcome)

        await self._alert(result)
        return result

    async def _check(self, client, flow: str, order_id: str) -> Optional[Dict[str, Any]]:
        response = await run_in_threadpool(client.order.payments, order_id)
        payments = (response or {}).get("items") or []
        captured = [p for p in payments if p.get("status") == "captured"]
        authorized = [p for p in payments if p.get("status") == "authorized"]

        if captured:
            # The handler routes on order_id; Razorpay's payment entity carries it,
            # but the order we asked about is the one that counts.
            return await self._complete(flow, order_id, {**captured[0], "order_id": order_id})

        if authorized:
            payment = authorized[0]
            logger.error(
                f"Payment sweep: payment {payment.get('id')} on order {order_id} is "
                "authorized but not captured -- check Razorpay auto-capture"
            )
            return {
                "bucket": "attention", "flow": flow, "order_id": order_id,
                "payment_id": payment.get("id"), "amount": _rupees(payment),
                "problem": "Authorized but not captured. Check Razorpay auto-capture; "
                           "Razorpay refunds uncaptured payments after a few days.",
            }
        return None

    async def _complete(self, flow: str, order_id: str, payment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        from app.services.webhook_service import RazorpayWebhookService

        payment_id = payment.get("id")
        # The browser callback may have made the booking without marking the
        # intent completed. Then nothing was lost: finish the bookkeeping quietly.
        already_booked = flow == "cart_checkout" and await self._booking_exists(payment_id)

        outcome = await RazorpayWebhookService(self.db)._handle_payment_captured(payment, None)
        action = outcome.get("action")

        if action in COMPLETED_ACTIONS:
            if already_booked:
                logger.info(f"Payment sweep: intent {order_id} already had its booking; marked completed")
                return None
            logger.warning(
                f"Payment sweep: recovered captured payment {payment_id} on order {order_id} "
                f"({flow}) that no callback or webhook had completed"
            )
            return {
                "bucket": "recovered", "flow": flow, "order_id": order_id,
                "payment_id": payment_id, "amount": _rupees(payment),
                "result": outcome.get("booking_id") or outcome.get("order_number") or action,
            }

        logger.error(
            f"Payment sweep: captured payment {payment_id} on order {order_id} could not "
            f"be completed ({action}: {outcome.get('reason', '')})"
        )
        return {
            "bucket": "attention", "flow": flow, "order_id": order_id,
            "payment_id": payment_id, "amount": _rupees(payment),
            "problem": f"Money captured but not completed ({outcome.get('reason') or action}). "
                       "Complete or refund it by hand.",
        }

    async def _booking_exists(self, payment_id: Optional[str]) -> bool:
        if not payment_id:
            return False
        existing = await db_exec(
            self.db.table("bookings").select("id").eq("razorpay_payment_id", payment_id).limit(1)
        )
        return bool(existing.data)

    async def _alert(self, result: Dict[str, List[Dict[str, Any]]]) -> None:
        recovered = [r for r in result["recovered"] if r["order_id"] not in self._reported]
        attention = [r for r in result["attention"] if r["order_id"] not in self._reported]
        if not recovered and not attention:
            return

        from app.services.email import email_service

        sent = await email_service.send_payment_sweep_alert(recovered=recovered, attention=attention)
        if sent:
            self._reported.update(r["order_id"] for r in recovered + attention)


def _rupees(payment: Dict[str, Any]) -> str:
    try:
        return f"₹{int(payment.get('amount') or 0) / 100:,.2f}"
    except (TypeError, ValueError):
        return "unknown"
