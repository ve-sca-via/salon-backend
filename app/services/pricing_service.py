"""
Pricing Service - Single source of truth for booking checkout math.

Used by both PaymentService (to size the Razorpay convenience-fee order) and
BookingService / CustomerService (to persist the booking) so the amount charged
and the amount recorded always agree.

Responsibilities:
- Sum original vs sale (discounted_price) service totals.
- Compute the convenience fee on the ORIGINAL service price (unchanged behaviour).
- Resolve an optional coupon via CouponService and apply it with **best-of**
  semantics against any active salon sale (no stacking) for service coupons;
  convenience-fee coupons are applied orthogonally.

Centralising this also fixes the historical gap where salon-promo min/max limits
were never enforced at checkout — coupon limits and caps now live in one place.
"""
from typing import Dict, Any, List, Optional, Tuple
import logging

from decimal import Decimal

from app.core.money import dec, quantize, money
from app.services.coupon_service import CouponService

logger = logging.getLogger(__name__)


class LineItem:
    """Normalized cart/booking line used for pricing (built by each caller)."""

    __slots__ = ("original_unit_price", "effective_unit_price", "quantity")

    def __init__(self, original_unit_price: float, effective_unit_price: float, quantity: int):
        self.original_unit_price = float(original_unit_price)
        # Effective = sale/discounted price when present, else original
        self.effective_unit_price = float(effective_unit_price)
        self.quantity = int(quantity)


def effective_service_price(service_details: Dict[str, Any]) -> float:
    """Effective price for a service: discounted_price when present, else base price."""
    discounted_price = service_details.get("discounted_price")
    if discounted_price is not None:
        return float(discounted_price)
    return float(service_details.get("price", 0.0))


def _discount(base: Any, discount_type: str, value: Any, cap: Any) -> Decimal:
    """
    Compute a discount on `base`, never exceeding the base, honoring an optional
    cap. Exact Decimal math, rounded half-up to the paisa.
    """
    base = dec(base)
    if base <= 0:
        return Decimal("0.00")
    if discount_type == "percentage":
        amount = base * dec(value) / 100
    else:  # flat_amount
        amount = dec(value)
    amount = min(amount, base)
    if cap is not None:
        amount = min(amount, dec(cap))
    return quantize(max(amount, Decimal("0")))


def best_product_offer(unit_price: Any, coupons: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    The advertised coupon that takes the most off one unit, as
    {code, final_price}, or None.

    `final_price` is what compute_product_order_pricing() and create_order()
    would charge for a one-unit cart at this price with that code, so the
    "Get it for ₹X" shown on a product is never a number checkout won't honour.
    A coupon whose min_order_amount one unit doesn't reach is skipped.
    """
    subtotal = quantize(unit_price)
    best: Optional[Tuple[Decimal, str]] = None
    for coupon in coupons:
        min_order = coupon.get("min_order_amount")
        if min_order is not None and subtotal < dec(min_order):
            continue
        off = _discount(subtotal, coupon["discount_type"], coupon["discount_value"], coupon.get("max_discount_cap"))
        if off > 0 and (best is None or off > best[0]):
            best = (off, coupon["code"])
    if best is None:
        return None
    # create_order() raises a total under ₹1 to ₹1, Razorpay's minimum.
    final_price = max(quantize(subtotal - best[0]), Decimal("1.00"))
    return {"code": best[1], "final_price": money(final_price)}


class PricingService:
    def __init__(self, db_client):
        self.db = db_client
        self.coupon_service = CouponService(db_client)

    async def compute_booking_pricing(
        self,
        line_items: List[LineItem],
        convenience_fee_percentage: float,
        salon_id: str,
        customer_id: str,
        coupon_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Return the full pricing breakdown for a cart/booking.

        Keys:
          original_service_price, subtotal_service_price, discount_amount,
          service_total_due, convenience_fee_base, convenience_fee_discount,
          convenience_fee_due, total_amount, pay_now, pay_at_salon,
          coupon_id, coupon_code, discount_source, coupon_reason
        """
        # All math below is Decimal (exact, half-up to the paisa); the result
        # dict converts back to floats for the API.
        original_service_price = quantize(
            sum((dec(li.original_unit_price) * li.quantity for li in line_items), Decimal("0"))
        )
        subtotal_service_price = quantize(
            sum((dec(li.effective_unit_price) * li.quantity for li in line_items), Decimal("0"))
        )
        sale_discount = quantize(max(original_service_price - subtotal_service_price, Decimal("0")))

        convenience_fee_base = quantize(
            original_service_price * dec(convenience_fee_percentage) / 100
        )

        # Defaults: no coupon applied
        service_total_due = subtotal_service_price
        discount_amount = Decimal("0.00")
        convenience_fee_discount = Decimal("0.00")
        convenience_fee_due = convenience_fee_base
        coupon_id: Optional[str] = None
        applied_code: Optional[str] = None
        discount_source: Optional[str] = "sale" if sale_discount > 0 else None
        coupon_reason: Optional[str] = None
        # Gross coupon discount: the full value of the coupon, independent of any
        # salon sale. Used for settlement/reporting (coupon_redemptions.gross_discount);
        # `discount_amount` stays the net delta recorded against the booking.
        coupon_gross_discount = Decimal("0.00")

        if coupon_code:
            coupon, reason = await self.coupon_service.get_valid_coupon(
                code=coupon_code,
                salon_id=salon_id,
                customer_id=customer_id,
                service_subtotal=float(subtotal_service_price),
            )
            if not coupon:
                coupon_reason = reason
            elif coupon["applies_to"] == "service":
                # Best-of against the active salon sale (no stacking)
                coupon_discount = _discount(
                    original_service_price,
                    coupon["discount_type"],
                    coupon["discount_value"],
                    coupon.get("max_discount_cap"),
                )
                if coupon_discount > sale_discount:
                    service_total_due = quantize(original_service_price - coupon_discount)
                    discount_amount = quantize(subtotal_service_price - service_total_due)
                    discount_source = "coupon"
                    coupon_id = coupon["id"]
                    applied_code = coupon["code"]
                    coupon_gross_discount = coupon_discount
                else:
                    coupon_reason = "A better discount is already applied at this salon."
            elif coupon["applies_to"] == "convenience_fee":
                fee_discount = _discount(
                    convenience_fee_base,
                    coupon["discount_type"],
                    coupon["discount_value"],
                    coupon.get("max_discount_cap"),
                )
                if fee_discount > 0:
                    convenience_fee_discount = fee_discount
                    convenience_fee_due = quantize(convenience_fee_base - fee_discount)
                    coupon_id = coupon["id"]
                    applied_code = coupon["code"]
                    coupon_gross_discount = fee_discount

        total_amount = quantize(service_total_due + convenience_fee_due)

        return {
            "original_service_price": money(original_service_price),
            "subtotal_service_price": money(subtotal_service_price),
            "discount_amount": money(discount_amount),
            "service_total_due": money(service_total_due),
            "convenience_fee_base": money(convenience_fee_base),
            "convenience_fee_discount": money(convenience_fee_discount),
            "convenience_fee_due": money(convenience_fee_due),
            "total_amount": money(total_amount),
            "pay_now": money(convenience_fee_due),
            "pay_at_salon": money(service_total_due),
            "coupon_id": coupon_id,
            "coupon_code": applied_code,
            "coupon_gross_discount": money(coupon_gross_discount),
            "discount_source": discount_source,
            "coupon_reason": coupon_reason,
        }

    async def compute_product_order_pricing(
        self,
        subtotal: float,
        customer_id: str,
        coupon_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Pricing breakdown for a product order: subtotal, optional platform
        coupon discount, total. There is no convenience fee and no "salon sale"
        to compete against for products, so — unlike compute_booking_pricing —
        a valid coupon simply applies; there's nothing to be "best-of" against.

        Keys: subtotal, discount_amount, total_amount, coupon_id, coupon_code,
        coupon_reason.
        """
        subtotal = quantize(subtotal)
        discount_amount = Decimal("0.00")
        coupon_id: Optional[str] = None
        applied_code: Optional[str] = None
        coupon_reason: Optional[str] = None

        if coupon_code:
            coupon, reason = await self.coupon_service.get_valid_product_coupon(
                code=coupon_code,
                customer_id=customer_id,
                order_subtotal=float(subtotal),
            )
            if not coupon:
                coupon_reason = reason
            else:
                discount_amount = _discount(
                    subtotal,
                    coupon["discount_type"],
                    coupon["discount_value"],
                    coupon.get("max_discount_cap"),
                )
                coupon_id = coupon["id"]
                applied_code = coupon["code"]

        total_amount = quantize(subtotal - discount_amount)

        return {
            "subtotal": money(subtotal),
            "discount_amount": money(discount_amount),
            "total_amount": money(total_amount),
            "coupon_id": coupon_id,
            "coupon_code": applied_code,
            "coupon_reason": coupon_reason,
        }
