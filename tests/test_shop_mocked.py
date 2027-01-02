"""
Mocked tests for the shop: best offers (app/services/pricing_service.py),
GET /shop/home window/audience/stock filtering, best offers on product
responses, and the collection and coupon rules the admin panel relies on.

Reuses the in-memory FakeSupabase from test_product_mocked. The listing,
facets and category-cascade SQL run against a real database in
test_integration_shop.py.

No marker -> runs in the fast (no-stack) job.
"""
from datetime import datetime, timedelta, timezone

import pytest

from app.core.config import settings
from app.schemas.request.coupon import AdminCouponCreate
from app.services.pricing_service import best_product_offer
from tests.test_product_coupon_pricing import _product_coupon, _pricing_with
from tests.test_product_mocked import pr  # noqa: F401  (fixture)

API = settings.API_PREFIX
SHOP_HOME = f"{API}/shop/home"
PRODUCTS = f"{API}/products"
COLLECTIONS = f"{API}/shop/admin/collections"


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


NOW = datetime.now(timezone.utc)


def _seed_coupon(pr, **fields):
    row = _product_coupon(id=f"c-{fields.get('code', 'SAVE')}", show_in_shop=True,
                          title="Shop offer", created_at=_iso(NOW))
    row.update(fields)
    pr.db.table("coupons").rows.append(row)
    return row


def _seed_collection(pr, product_ids, **fields):
    cid = fields.pop("id", f"col-{len(pr.db.table('product_collections').rows)}")
    row = {
        "id": cid, "title": "Picks", "subtitle": None, "slug": cid, "kind": "row",
        "image_url": None, "audience": "all", "sort_order": 0, "is_active": True,
        "starts_at": None, "ends_at": None, "created_at": _iso(NOW),
    }
    row.update(fields)
    pr.db.table("product_collections").rows.append(row)
    for i, pid in enumerate(product_ids):
        pr.db.table("product_collection_items").rows.append(
            {"collection_id": cid, "product_id": pid, "sort_order": i}
        )
    return row


# =====================================================================
# best_product_offer: the "Get it for ₹X" number equals checkout's total
# =====================================================================
@pytest.mark.parametrize("unit_price, coupon", [
    (900, _product_coupon(discount_type="percentage", discount_value=20)),
    (900, _product_coupon(discount_type="percentage", discount_value=20, max_discount_cap=100)),
    (899.99, _product_coupon(discount_type="flat_amount", discount_value=150)),
    (333.33, _product_coupon(discount_type="percentage", discount_value=15)),
    (50, _product_coupon(discount_type="flat_amount", discount_value=100)),  # floors at ₹1
])
async def test_best_offer_matches_checkout_total(unit_price, coupon):
    offer = best_product_offer(unit_price, [coupon])
    checkout = await _pricing_with(coupon).compute_product_order_pricing(
        subtotal=unit_price, customer_id="u1", coupon_code=coupon["code"]
    )
    # create_order() raises anything under ₹1 to ₹1 (Razorpay's minimum).
    assert offer == {"code": coupon["code"], "final_price": max(checkout["total_amount"], 1.0)}


def test_best_offer_picks_the_biggest_saving():
    coupons = [
        _product_coupon(code="TEN", discount_type="percentage", discount_value=10),
        _product_coupon(code="FLAT150", discount_type="flat_amount", discount_value=150),
        _product_coupon(code="CAPPED", discount_type="percentage", discount_value=50, max_discount_cap=120),
    ]
    assert best_product_offer(1000, coupons) == {"code": "FLAT150", "final_price": 850.0}


def test_best_offer_skips_coupons_one_unit_does_not_qualify_for():
    coupon = _product_coupon(min_order_amount=999)
    assert best_product_offer(998.99, [coupon]) is None
    assert best_product_offer(999, [coupon]) == {"code": "SAVE", "final_price": 799.2}


def test_best_offer_none_without_coupons():
    assert best_product_offer(500, []) is None


# =====================================================================
# Best offers on product responses: computed at the caller's price
# =====================================================================
def _seed_b2b_product(pr, **fields):
    return pr.seed_product(name="Oil", slug="oil", price=1000.0, discount_price=900.0,
                           discount_percentage=10.0, b2b_discount_price=600.0,
                           b2b_discount_percentage=40.0, **fields)


def test_best_offer_retail_vs_b2b(pr):
    _seed_b2b_product(pr)
    _seed_coupon(pr, code="SHOP20", discount_value=20)

    anon = pr.client.get(f"{PRODUCTS}/slug/oil").json()["product"]
    assert anon["best_offer"] == {"code": "SHOP20", "final_price": 720.0}

    pr.as_optional_user("regular_buyer")
    b2b = pr.client.get(f"{PRODUCTS}/slug/oil").json()["product"]
    assert b2b["discount_price"] == 600.0
    assert b2b["best_offer"] == {"code": "SHOP20", "final_price": 480.0}


def test_b2b_price_below_min_order_gets_no_offer(pr):
    _seed_b2b_product(pr)
    _seed_coupon(pr, code="BIG", discount_value=20, min_order_amount=800)

    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"]["code"] == "BIG"
    pr.as_optional_user("vendor")
    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"] is None


def test_hidden_coupon_is_never_advertised(pr):
    _seed_b2b_product(pr)
    _seed_coupon(pr, code="SECRET", show_in_shop=False)
    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"] is None


def test_logged_in_shopper_does_not_see_a_coupon_they_used_up(pr):
    _seed_b2b_product(pr)
    coupon = _seed_coupon(pr, code="ONCE", usage_limit_per_user=1)
    pr.db.table("coupon_redemptions").rows.append({"coupon_id": coupon["id"], "user_id": "customer-1"})

    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"]["code"] == "ONCE"
    pr.as_optional_user("customer")
    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"] is None


def test_first_time_coupon_follows_the_shoppers_order_history(pr):
    _seed_b2b_product(pr)
    _seed_coupon(pr, code="FIRST", first_time_scope="platform")
    pr.as_optional_user("customer")
    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"]["code"] == "FIRST"

    pr.db.table("product_orders").rows.append({"id": "o1", "user_id": "customer-1", "status": "paid"})
    assert pr.client.get(PRODUCTS).json()["products"][0]["best_offer"] is None


def test_wholesale_price_stays_hidden_from_visitors_with_offers(pr):
    _seed_b2b_product(pr)
    _seed_coupon(pr, code="SHOP20")
    prod = pr.client.get(f"{PRODUCTS}/slug/oil").json()["product"]
    assert "b2b_discount_price" not in prod
    assert 600.0 not in prod.values()


# =====================================================================
# GET /shop/home
# =====================================================================
def test_shop_home_empty_shop(pr):
    r = pr.client.get(SHOP_HOME)
    assert r.status_code == 200, r.text
    assert r.json() == {"success": True, "banners": [], "offers": [], "categories": [], "collections": []}


def test_shop_home_filters_collections_by_window_and_state(pr):
    p = pr.seed_product(name="Serum")
    _seed_collection(pr, [p["id"]], id="live", title="Live")
    _seed_collection(pr, [p["id"]], id="future", starts_at=_iso(NOW + timedelta(days=1)))
    _seed_collection(pr, [p["id"]], id="ended", ends_at=_iso(NOW - timedelta(minutes=1)))
    _seed_collection(pr, [p["id"]], id="hidden", is_active=False)
    _seed_collection(pr, [], id="empty")

    collections = pr.client.get(SHOP_HOME).json()["collections"]
    assert [c["id"] for c in collections] == ["live"]
    assert collections[0]["products"][0]["name"] == "Serum"


@pytest.mark.parametrize("role, expected", [
    (None, ["all", "retail"]),
    ("customer", ["all", "retail"]),
    ("regular_buyer", ["all", "b2b"]),
    ("vendor", ["all", "b2b"]),
])
def test_shop_home_filters_by_audience(pr, role, expected):
    p = pr.seed_product(name="Serum")
    for i, audience in enumerate(["all", "retail", "b2b"]):
        _seed_collection(pr, [p["id"]], id=audience, audience=audience, sort_order=i)
        pr.db.table("banners").rows.append({
            "id": f"b-{audience}", "title": audience, "image_url": "https://x/b.jpg", "link_url": None,
            "placement": "shop", "audience": audience, "channels": ["web"], "is_active": True, "sort_order": i,
            "starts_at": None, "ends_at": None, "created_at": _iso(NOW),
        })
    if role:
        pr.as_optional_user(role)

    body = pr.client.get(SHOP_HOME).json()
    assert [c["id"] for c in body["collections"]] == expected
    assert [b["title"] for b in body["banners"]] == expected


def test_shop_home_ignores_home_placement_banners(pr):
    pr.db.table("banners").rows.append({
        "id": "b1", "title": "Home only", "image_url": "https://x/b.jpg", "placement": "home",
        "audience": "all", "is_active": True, "sort_order": 0, "created_at": _iso(NOW),
    })
    assert pr.client.get(SHOP_HOME).json()["banners"] == []


def test_shop_home_drops_unavailable_products_and_keeps_admin_order(pr):
    a = pr.seed_product(name="A")
    b = pr.seed_product(name="B")
    sold_out = pr.seed_product(name="Sold out", stock_quantity=0)
    inactive = pr.seed_product(name="Off", is_active=False)
    _seed_collection(pr, [b["id"], sold_out["id"], inactive["id"], a["id"]], id="mix")
    _seed_collection(pr, [sold_out["id"]], id="only-sold-out")

    collections = pr.client.get(SHOP_HOME).json()["collections"]
    assert [c["id"] for c in collections] == ["mix"]
    assert [p["name"] for p in collections[0]["products"]] == ["B", "A"]


def test_shop_home_prices_collections_for_the_caller(pr):
    p = _seed_b2b_product(pr)
    _seed_collection(pr, [p["id"]], id="deal", kind="flash_deal", ends_at=_iso(NOW + timedelta(hours=3)),
                     discount_percent=10)
    _seed_coupon(pr, code="SHOP20")

    anon = pr.client.get(SHOP_HOME).json()
    product = anon["collections"][0]["products"][0]
    assert product["best_offer"] == {"code": "SHOP20", "final_price": 648.0}  # 900 - 10% flash, then the coupon
    assert "b2b_discount_price" not in product
    assert anon["collections"][0]["ends_at"]
    assert [o["code"] for o in anon["offers"]] == ["SHOP20"]
    assert anon["offers"][0]["summary"] == "20% OFF"

    pr.as_optional_user("vendor")
    product = pr.client.get(SHOP_HOME).json()["collections"][0]["products"][0]
    assert product["discount_price"] == 540.0
    assert product["best_offer"]["final_price"] == 432.0


@pytest.mark.parametrize("fields, price", [
    ({}, 720.0),                                                          # 900 - 20%
    ({"ends_at": _iso(NOW - timedelta(minutes=1))}, 900.0),               # over: price is back up
    ({"starts_at": _iso(NOW + timedelta(hours=1))}, 900.0),               # not started
    ({"is_active": False}, 900.0),
    ({"audience": "b2b"}, 900.0),                                         # not for this caller
    ({"kind": "row"}, 900.0),                                             # rows never change prices
])
def test_flash_price_applies_only_while_the_deal_is_live_for_the_caller(pr, fields, price):
    p = _seed_b2b_product(pr)
    _seed_collection(pr, [p["id"]], **{
        "kind": "flash_deal", "ends_at": _iso(NOW + timedelta(hours=3)), "discount_percent": 20, **fields,
    })
    product = pr.client.get(f"{PRODUCTS}/{p['id']}").json()["product"]
    assert product["discount_price"] == price
    assert bool(product.get("flash_ends_at")) == (price == 720.0)


def test_the_biggest_live_flash_deal_wins(pr):
    p = _seed_b2b_product(pr)
    for percent in (10, 30, 20):
        _seed_collection(pr, [p["id"]], kind="flash_deal", ends_at=_iso(NOW + timedelta(hours=3)),
                         discount_percent=percent)
    assert pr.client.get(f"{PRODUCTS}/{p['id']}").json()["product"]["discount_price"] == 630.0


def test_shop_home_offers_skip_expired_and_hidden_coupons(pr):
    _seed_coupon(pr, code="LIVE", valid_until=_iso(NOW + timedelta(hours=5)))
    _seed_coupon(pr, code="OLD", valid_until=_iso(NOW - timedelta(hours=1)))
    _seed_coupon(pr, code="HIDDEN", show_in_shop=False)
    assert [o["code"] for o in pr.client.get(SHOP_HOME).json()["offers"]] == ["LIVE"]


# =====================================================================
# Collections admin: flash-deal rule
# =====================================================================
def test_flash_deal_without_end_is_rejected(pr):
    pr.login_admin()
    r = pr.client.post(COLLECTIONS, json={"title": "Midnight sale", "kind": "flash_deal"})
    assert r.status_code == 422
    assert "flash deal" in r.text.lower()

    r = pr.client.post(COLLECTIONS, json={
        "title": "Midnight sale", "kind": "flash_deal", "ends_at": _iso(NOW + timedelta(hours=6)), "discount_percent": 15,
    })
    assert r.status_code == 200, r.text
    assert r.json()["collection"]["slug"] == "midnight-sale"


def test_flash_deal_without_a_discount_is_rejected(pr):
    pr.login_admin()
    r = pr.client.post(COLLECTIONS, json={
        "title": "Midnight sale", "kind": "flash_deal", "ends_at": _iso(NOW + timedelta(hours=6)),
    })
    assert r.status_code == 422
    assert "discount" in r.text.lower()


def test_flash_deal_cannot_lose_its_end_or_discount_on_edit(pr):
    pr.login_admin()
    deal = pr.client.post(COLLECTIONS, json={
        "title": "Deal", "kind": "flash_deal", "ends_at": _iso(NOW + timedelta(hours=6)), "discount_percent": 15,
    }).json()["collection"]
    r = pr.client.put(f"{COLLECTIONS}/{deal['id']}", json={"ends_at": None})
    assert r.status_code == 422
    assert "flash deal" in r.text.lower()

    url = f"{COLLECTIONS}/{deal['id']}"
    assert pr.client.put(url, json={"discount_percent": None}).status_code == 422
    assert pr.client.put(url, json={"discount_percent": 95}).status_code == 422
    assert pr.client.put(url, json={"discount_percent": 25}).json()["collection"]["discount_percent"] == 25

    row = pr.client.post(COLLECTIONS, json={"title": "Row"}).json()["collection"]["id"]
    assert pr.client.put(f"{COLLECTIONS}/{row}", json={"kind": "flash_deal"}).status_code == 422


def test_collection_items_replace_in_order(pr):
    pr.login_admin()
    a = pr.seed_product(id="11111111-1111-1111-1111-111111111111", name="A")
    b = pr.seed_product(id="22222222-2222-2222-2222-222222222222", name="B")
    col = pr.client.post(COLLECTIONS, json={"title": "Picks"}).json()["collection"]

    r = pr.client.put(f"{COLLECTIONS}/{col['id']}/items", json={"product_ids": [b["id"], a["id"]]})
    assert r.status_code == 200, r.text
    assert [i["name"] for i in r.json()["collection"]["items"]] == ["B", "A"]

    r = pr.client.put(f"{COLLECTIONS}/{col['id']}/items", json={"product_ids": [a["id"]]})
    assert [i["name"] for i in r.json()["collection"]["items"]] == ["A"]

    unknown = "33333333-3333-3333-3333-333333333333"
    assert pr.client.put(f"{COLLECTIONS}/{col['id']}/items", json={"product_ids": [unknown]}).status_code == 422


# =====================================================================
# Coupons: only product coupons can be advertised
# =====================================================================
def test_show_in_shop_only_for_product_coupons():
    base = {"code": "FEE", "title": "Fee waiver", "discount_type": "percentage", "discount_value": 10}
    with pytest.raises(ValueError):
        AdminCouponCreate(**base, applies_to="convenience_fee", show_in_shop=True)
    assert AdminCouponCreate(**base, applies_to="product", show_in_shop=True).show_in_shop is True
