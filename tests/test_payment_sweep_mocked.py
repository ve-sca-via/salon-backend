"""
Stuck-payment sweep (audit F-01): app/services/payment_reconciliation.py.

The completion itself is RazorpayWebhookService._handle_payment_captured, covered by
test_webhook_mocked.py / test_customer_mocked.py; here it is stubbed so these
tests pin only the sweep's decisions: what it looks at, what it asks Razorpay,
when it completes, when it alerts, and that it never captures money itself.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.services import payment_reconciliation as pr
from app.services.payment_reconciliation import PaymentReconciler

NOW = datetime.now(timezone.utc)


def ago(minutes):
    return (NOW - timedelta(minutes=minutes)).isoformat()


# ---------------------------------------------------------------- fakes
class _Resp:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, rows):
        self._rows = rows
        self._preds = []
        self._limit = None

    def select(self, *_a, **_k):
        return self

    def eq(self, c, v):
        self._preds.append(lambda r: r.get(c) == v)
        return self

    def in_(self, c, vals):
        self._preds.append(lambda r: r.get(c) in vals)
        return self

    def gte(self, c, v):
        self._preds.append(lambda r: r.get(c) is not None and r[c] >= v)
        return self

    def lte(self, c, v):
        self._preds.append(lambda r: r.get(c) is not None and r[c] <= v)
        return self

    def limit(self, n):
        self._limit = n
        return self

    def execute(self):
        out = [dict(r) for r in self._rows if all(p(r) for p in self._preds)]
        return _Resp(out[: self._limit] if self._limit else out)


class FakeDB:
    def __init__(self):
        self.tables = {"payment_intents": [], "product_orders": [],
                       "vendor_registration_payments": [], "bookings": []}

    def table(self, name):
        return _Query(self.tables[name])


class FakeRazorpay:
    """client.order.payments(order_id) -> {'items': [...]}; records calls."""

    def __init__(self, by_order=None, fail=()):
        self.by_order = by_order or {}
        self.fail = set(fail)
        self.calls = []
        outer = self

        class _Order:
            def payments(self, order_id):
                outer.calls.append(order_id)
                if order_id in outer.fail:
                    raise RuntimeError("razorpay down")
                return {"items": outer.by_order.get(order_id, [])}

        self.order = _Order()


def pay(pid, status, amount=5000):
    return {"id": pid, "status": status, "amount": amount, "order_id": None}


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()
    handled, emails = [], []
    handler_result = {"value": {"action": "booking_completed", "booking_id": "bk-1"}}

    async def fake_handle(self, payment, background_tasks):
        assert payment.get("order_id"), "the handler routes on order_id"
        handled.append(payment["id"])
        return dict(handler_result["value"])

    async def fake_alert(*, recovered, attention):
        emails.append({"recovered": recovered, "attention": attention})
        return True

    from app.services.webhook_service import RazorpayWebhookService
    from app.services.email import email_service
    monkeypatch.setattr(RazorpayWebhookService, "_handle_payment_captured", fake_handle)
    monkeypatch.setattr(email_service, "send_payment_sweep_alert", fake_alert)

    class Env:
        pass
    e = Env()
    e.db, e.handled, e.emails, e.handler_result = db, handled, emails, handler_result

    def reconciler(client):
        async def factory():
            return client
        return PaymentReconciler(db, client_factory=factory)
    e.reconciler = reconciler
    return e


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- candidates
def test_candidates_cover_all_three_flows_inside_the_age_window(env):
    env.db.tables["payment_intents"] += [
        {"razorpay_order_id": "o_new", "status": "created", "created_at": ago(3)},      # too new
        {"razorpay_order_id": "o_due", "status": "created", "created_at": ago(30)},
        {"razorpay_order_id": "o_failed", "status": "failed", "created_at": ago(30)},   # retry may have paid
        {"razorpay_order_id": "o_done", "status": "completed", "created_at": ago(30)},
        {"razorpay_order_id": "o_old", "status": "created", "created_at": ago(60 * 7)},  # abandoned
    ]
    env.db.tables["product_orders"] += [
        {"razorpay_order_id": "o_prod", "status": "pending", "payment_status": "pending", "created_at": ago(30)},
        {"razorpay_order_id": "o_paid", "status": "paid", "payment_status": "completed", "created_at": ago(30)},
        {"razorpay_order_id": None, "status": "pending", "payment_status": "pending", "created_at": ago(30)},
    ]
    env.db.tables["vendor_registration_payments"] += [
        {"razorpay_order_id": "o_reg", "status": "pending", "created_at": ago(30)},
    ]
    found = run(env.reconciler(FakeRazorpay()).candidates(NOW))
    assert sorted(found) == sorted([
        ("cart_checkout", "o_due"), ("cart_checkout", "o_failed"),
        ("product_order", "o_prod"), ("vendor_registration", "o_reg"),
    ])


# ---------------------------------------------------------------- sweep
def _intent(order_id="o1"):
    return {"razorpay_order_id": order_id, "status": "created", "created_at": ago(30)}


def test_captured_payment_is_completed_through_the_webhook_handler_and_reported(env):
    env.db.tables["payment_intents"].append(_intent())
    client = FakeRazorpay({"o1": [pay("pay_f", "failed"), pay("pay_c", "captured")]})
    rec = env.reconciler(client)

    out = run(rec.sweep())

    assert env.handled == ["pay_c"]
    assert [r["payment_id"] for r in out["recovered"]] == ["pay_c"]
    assert out["recovered"][0]["amount"] == "₹50.00"
    assert len(env.emails) == 1 and env.emails[0]["recovered"][0]["order_id"] == "o1"


def test_each_order_is_reported_once_per_process(env):
    env.db.tables["payment_intents"].append(_intent())
    env.handler_result["value"] = {"action": "unresolved"}
    rec = env.reconciler(FakeRazorpay({"o1": [pay("pay_c", "captured")]}))

    run(rec.sweep())
    run(rec.sweep())

    assert len(env.emails) == 1


def test_booking_made_by_the_browser_is_finished_quietly(env):
    env.db.tables["payment_intents"].append(_intent())
    env.db.tables["bookings"].append({"id": "bk-9", "razorpay_payment_id": "pay_c"})
    out = run(env.reconciler(FakeRazorpay({"o1": [pay("pay_c", "captured")]})).sweep())

    assert env.handled == ["pay_c"]  # still marks the intent completed
    assert out == {"recovered": [], "attention": []}
    assert env.emails == []


def test_authorized_payment_is_reported_never_captured(env):
    env.db.tables["payment_intents"].append(_intent())
    out = run(env.reconciler(FakeRazorpay({"o1": [pay("pay_a", "authorized")]})).sweep())

    assert env.handled == []
    assert out["attention"][0]["payment_id"] == "pay_a"
    assert "auto-capture" in out["attention"][0]["problem"]
    assert len(env.emails) == 1


def test_capture_the_handler_cannot_complete_needs_attention(env):
    env.db.tables["payment_intents"].append(_intent())
    env.handler_result["value"] = {"action": "skipped", "reason": "amount_mismatch"}
    out = run(env.reconciler(FakeRazorpay({"o1": [pay("pay_c", "captured")]})).sweep())

    assert out["recovered"] == []
    assert "amount_mismatch" in out["attention"][0]["problem"]


def test_abandoned_checkout_is_left_alone(env):
    env.db.tables["payment_intents"].append(_intent())
    out = run(env.reconciler(FakeRazorpay({"o1": [pay("pay_f", "failed")]})).sweep())
    assert out == {"recovered": [], "attention": []}
    assert env.handled == [] and env.emails == []


def test_one_failing_lookup_does_not_stop_the_rest(env):
    env.db.tables["payment_intents"] += [_intent("o_bad"), _intent("o_ok")]
    client = FakeRazorpay({"o_ok": [pay("pay_c", "captured")]}, fail={"o_bad"})
    out = run(env.reconciler(client).sweep())
    assert sorted(client.calls) == ["o_bad", "o_ok"]
    assert [r["order_id"] for r in out["recovered"]] == ["o_ok"]


def test_no_credentials_means_no_calls(env):
    env.db.tables["payment_intents"].append(_intent())
    out = run(env.reconciler(None).sweep())
    assert out == {"recovered": [], "attention": []}
    assert env.handled == []


def test_nothing_unfinished_means_no_razorpay_client_at_all(env):
    built = []

    async def factory():
        built.append(1)
        return FakeRazorpay()
    out = run(PaymentReconciler(env.db, client_factory=factory).sweep())
    assert out == {"recovered": [], "attention": []} and built == []


def test_window_constants():
    assert pr.MIN_AGE == timedelta(minutes=10)
    assert pr.MAX_AGE == timedelta(hours=6)


def test_alert_email_lists_each_payment(monkeypatch):
    from app.services.email import email_service
    sent = {}

    async def fake_send(to, subject, html, **kw):
        sent.update(to=to, subject=subject, html=html, type=kw.get("email_type"))
        return True
    monkeypatch.setattr(email_service, "_send_email", fake_send)

    ok = run(email_service.send_payment_sweep_alert(
        recovered=[{"flow": "cart_checkout", "order_id": "order_R1", "payment_id": "pay_R1",
                    "amount": "₹50.00", "result": "bk-1"}],
        attention=[{"flow": "product_order", "order_id": "order_A1", "payment_id": "pay_A1",
                    "amount": "₹900.00", "problem": "Authorized but not captured."}],
    ))
    assert ok
    assert sent["subject"] == "Payment alert: 1 payment(s) need action"
    assert sent["type"] == "payment_sweep_admin"
    for text in ("order_R1", "pay_R1", "order_A1", "Authorized but not captured", "NEEDS ACTION"):
        assert text in sent["html"]
