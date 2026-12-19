"""
Money math: rupees to paise without truncation, half-up rounding (audit F-21).

The bug this guards: the Razorpay order was sized with int(amount * 100), which
truncates. For a fee like 5.10 that sent 509 paise while the payment intent
pinned 510, so the webhook saw "captured less than pinned" and refused to
record a paid booking. Roughly 1 in 20 service prices hit it.

No marker -> runs in the fast (no-stack) job.
"""
from unittest.mock import MagicMock

import pytest

from app.core.money import money, to_paise
from app.services.payment import RazorpayService
from app.services.pricing_service import PricingService, LineItem
from app.services.webhook_service import RazorpayWebhookService


def test_to_paise_never_drops_a_paisa():
    # Every amount from Rs 0.01 to Rs 10,000.00, as the float the API carries.
    for paise in range(1, 1_000_001):
        assert to_paise(paise / 100) == paise


def test_to_paise_examples_that_int_truncated():
    assert int(5.10 * 100) == 509  # the old behaviour, for the record
    assert to_paise(5.10) == 510
    assert to_paise(4.35) == 435
    assert to_paise(0.29) == 29
    assert to_paise("12.48") == 1248
    assert to_paise(None) == 0


def test_money_rounds_half_up():
    assert money(12.475) == 12.48  # round(12.475, 2) gives 12.47
    assert money(2.675) == 2.68    # round(2.675, 2) gives 2.67
    assert money(2.665) == 2.67
    assert money(10) == 10.0


async def test_create_order_sends_exact_paise_to_razorpay():
    svc = RazorpayService(razorpay_key_id="k", razorpay_key_secret="s")
    svc.client = MagicMock()
    svc.client.order.create.return_value = {
        "id": "order_1", "currency": "INR", "status": "created", "created_at": 0,
    }

    result = await svc.create_order(amount=5.10)

    sent = svc.client.order.create.call_args.kwargs["data"]
    assert sent["amount"] == 510
    assert result["amount_paise"] == 510


async def test_fee_on_a_price_that_used_to_truncate():
    # 5% of Rs 102 is Rs 5.10: the case that left bookings unrecorded.
    ps = PricingService(db_client=None)
    r = await ps.compute_booking_pricing(
        line_items=[LineItem(102, 102, 1)],
        convenience_fee_percentage=5,
        salon_id="s1", customer_id="u1", coupon_code=None,
    )
    assert r["convenience_fee_due"] == 5.10
    assert to_paise(r["convenience_fee_due"]) == 510


async def test_fee_rounds_half_up():
    # 2.5% of Rs 499 is Rs 12.475 exactly; a bill rounds that to 12.48.
    ps = PricingService(db_client=None)
    r = await ps.compute_booking_pricing(
        line_items=[LineItem(499, 499, 1)],
        convenience_fee_percentage=2.5,
        salon_id="s1", customer_id="u1", coupon_code=None,
    )
    assert r["convenience_fee_base"] == 12.48
    assert r["total_amount"] == 511.48


@pytest.mark.parametrize("pinned", [5.10, 4.35, 12.48, 1.0, 99.99])
def test_webhook_accepts_a_capture_of_exactly_the_pinned_amount(pinned):
    captured = {"amount": to_paise(pinned)}
    assert RazorpayWebhookService._captured_amount_covers(captured, pinned, "pay_1")


def test_webhook_still_refuses_a_short_capture():
    assert not RazorpayWebhookService._captured_amount_covers({"amount": 509}, 5.10, "pay_1")
