"""
Integration tests for the shop against a real local Supabase stack
(migration 20261225000000_add_shop_merchandising).

The mocked suite fakes search_products() and the foreign key, so what only a
real database proves lives here: the category rename cascade, facet counts,
sort orders and price filters at the caller's price, and the CHECK
constraints the admin panel relies on.

Requires a running local Supabase stack (`supabase start`); skipped otherwise.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.services.product_order_service import ProductOrderService
from app.services.product_service import ProductService
from app.services.shop_service import ShopService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Every row this module creates carries this prefix so cleanup finds it even
# when an assertion fails part-way through.
PREFIX = "itest-shop"


@pytest.fixture()
def shop(service_client):
    run = uuid.uuid4().hex[:6]
    category = f"{PREFIX} {run}"
    service_client.table("product_categories").insert(
        {"name": category, "slug": f"{PREFIX}-{run}", "sort_order": 9999}
    ).execute()

    def product(name, **fields):
        row = {
            "name": f"{PREFIX} {name}",
            "slug": f"{PREFIX}-{run}-{name.lower().replace(' ', '-')}",
            "price": 1000,
            "category": category,
            "stock_quantity": 5,
            **fields,
        }
        return service_client.table("products").insert(row).execute().data[0]

    ctx = type("Ctx", (), {})()
    ctx.category = category
    ctx.product = product
    ctx.products = ProductService(service_client)
    ctx.shop = ShopService(service_client)
    yield ctx

    service_client.table("products").delete().like("slug", f"{PREFIX}%").execute()
    service_client.table("product_categories").delete().like("slug", f"{PREFIX}%").execute()
    service_client.table("product_collections").delete().like("slug", f"{PREFIX}%").execute()
    service_client.table("coupons").delete().like("code", "ITEST%").execute()


async def _names(shop, sort, role=None, **filters):
    result = await shop.products.search_products(
        {"category": shop.category, **filters}, sort, 50, 0, user_role=role
    )
    return [p["name"].removeprefix(f"{PREFIX} ") for p in result["products"]]


# =====================================================================
# Category rename cascade and delete guard
# =====================================================================
async def test_renaming_a_category_renames_it_on_its_products(shop, service_client):
    p = shop.product("Oil")
    cat = (await shop.shop.list_categories())
    cat = next(c for c in cat if c["name"] == shop.category)
    assert cat["product_count"] == 1

    renamed = f"{shop.category} renamed"
    updated = await shop.shop.update_category(cat["id"], {"name": renamed})
    assert updated["name"] == renamed
    assert updated["slug"] == cat["slug"]           # slug stays stable on rename
    row = service_client.table("products").select("category").eq("id", p["id"]).execute().data[0]
    assert row["category"] == renamed
    shop.category = renamed


async def test_category_with_products_cannot_be_deleted(shop, service_client):
    shop.product("Oil")
    cat = next(c for c in await shop.shop.list_categories() if c["name"] == shop.category)
    with pytest.raises(HTTPException) as e:
        await shop.shop.delete_category(cat["id"])
    assert e.value.status_code == 409
    # The foreign key holds even without the service check.
    with pytest.raises(Exception):
        service_client.table("product_categories").delete().eq("id", cat["id"]).execute()


async def test_a_new_category_name_on_a_product_creates_the_category(shop):
    name = f"{PREFIX} brand-new {uuid.uuid4().hex[:4]}"
    created = await shop.products.create_product({
        "name": f"{PREFIX} Fresh", "slug": f"{PREFIX}-fresh-{uuid.uuid4().hex[:4]}",
        "price": 100, "category": name,
    })
    assert created["category"] == name
    cat = next(c for c in await shop.shop.list_categories() if c["name"] == name)
    assert cat["slug"].startswith("itest-shop-brand-new")


# =====================================================================
# Sorting and price filters at the caller's price
# =====================================================================
async def test_sort_orders(shop):
    now = datetime.now(timezone.utc)
    shop.product("Cheap", price=300, created_at=(now - timedelta(days=3)).isoformat())
    # No discount_percentage: the sort must work from prices alone.
    shop.product("Big sale", price=1000, discount_price=500,
                 created_at=(now - timedelta(days=2)).isoformat())
    shop.product("Pricey", price=900, is_featured=True, created_at=(now - timedelta(days=1)).isoformat())
    shop.product("Newest", price=700, created_at=now.isoformat())

    assert await _names(shop, "price_asc") == ["Cheap", "Big sale", "Newest", "Pricey"]
    assert await _names(shop, "price_desc") == ["Pricey", "Newest", "Big sale", "Cheap"]
    assert (await _names(shop, "discount"))[0] == "Big sale"
    assert await _names(shop, "newest") == ["Newest", "Pricey", "Big sale", "Cheap"]
    assert await _names(shop, "relevance") == ["Pricey", "Newest", "Big sale", "Cheap"]


async def test_b2b_callers_sort_and_filter_by_their_price(shop):
    shop.product("A", price=1000, discount_price=800)                           # b2b pays 800
    shop.product("B", price=1000, discount_price=900, b2b_discount_price=400)   # b2b pays 400

    assert await _names(shop, "price_asc") == ["A", "B"]
    assert await _names(shop, "price_asc", role="regular_buyer") == ["B", "A"]
    assert await _names(shop, "price_asc", role="vendor", max_price=500) == ["B"]
    assert await _names(shop, "price_asc", max_price=500) == []


async def test_filters_and_pagination(shop):
    shop.product("In", brand="Lubist")
    shop.product("Out", brand="Lubist", stock_quantity=0)
    shop.product("Other", brand="Acme")
    shop.product("Hidden", brand="Lubist", is_active=False)

    assert sorted(await _names(shop, "newest", brand=["Lubist"])) == ["In", "Out"]
    assert await _names(shop, "newest", brand=["Lubist"], in_stock=True) == ["In"]
    assert await _names(shop, "newest", search="OTH") == ["Other"]

    page = await shop.products.search_products({"category": shop.category}, "newest", 2, 2, None)
    assert page["total"] == 3 and page["count"] == 1    # exactly `limit` per page, no overlap


# =====================================================================
# Facets
# =====================================================================
async def test_facet_counts_ignore_their_own_filter(shop):
    shop.product("A1", brand="Acme", price=200)
    shop.product("A2", brand="Acme", price=600)
    shop.product("L1", brand="Lubist", price=400)
    shop.product("N1", brand=None, price=900)
    shop.product("Off", brand="Acme", is_active=False)

    facets = await shop.products.get_facets({"category": shop.category, "brand": ["Lubist"]}, None)
    assert facets["brands"] == [{"name": "Acme", "count": 2}, {"name": "Lubist", "count": 1}]
    ours = [c for c in facets["categories"] if c["name"] == shop.category]
    assert ours and ours[0]["count"] == 1                   # category counts honour the brand filter
    assert (facets["price_min"], facets["price_max"]) == (400, 400)

    facets = await shop.products.get_facets({"category": shop.category, "max_price": 500}, None)
    assert facets["brands"] == [{"name": "Acme", "count": 1}, {"name": "Lubist", "count": 1}]
    assert (facets["price_min"], facets["price_max"]) == (200, 900)   # price ignores its own filter


# =====================================================================
# Constraints the admin panel relies on
# =====================================================================
async def test_flash_deal_needs_an_end_in_the_database_too(service_client):
    with pytest.raises(Exception) as e:
        service_client.table("product_collections").insert(
            {"title": "Deal", "slug": f"{PREFIX}-deal-{uuid.uuid4().hex[:4]}", "kind": "flash_deal",
             "discount_percent": 10}
        ).execute()
    assert "product_collections_flash_deal_needs_end" in str(e.value)


async def test_flash_deal_needs_a_discount_in_the_database_too(service_client):
    with pytest.raises(Exception) as e:
        service_client.table("product_collections").insert({
            "title": "Deal", "slug": f"{PREFIX}-deal-{uuid.uuid4().hex[:4]}", "kind": "flash_deal",
            "ends_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }).execute()
    assert "product_collections_discount_percent" in str(e.value)


@pytest.mark.parametrize("role, audience, expected", [
    (None, "all", 291.66), ("vendor", "all", 243.05),          # 12.5% off 333.33 / 277.77
    (None, "b2b", 333.33), ("vendor", "retail", 277.77),       # deal is for the other audience
])
async def test_listing_and_checkout_agree_on_the_flash_price(shop, service_client, role, audience, expected):
    """The price is written twice, in SQL (sort, filter) and Python (charged). Keep them equal."""
    p = shop.product("Odd", price=999.99, discount_price=333.33, b2b_discount_price=277.77)
    shop.product("Plain", price=500)
    deal = await shop.shop.create_collection({
        "title": f"{PREFIX} deal", "kind": "flash_deal", "audience": audience, "discount_percent": 12.5,
        "ends_at": datetime.now(timezone.utc) + timedelta(hours=2),
    })
    await shop.shop.set_collection_items(deal["id"], [p["id"]])

    _, charged = await ProductOrderService(service_client)._price_items(role, [{"product_id": p["id"]}])
    assert charged == expected
    facets = await shop.products.get_facets({"category": shop.category}, role)
    assert facets["price_min"] == expected
    assert await _names(shop, "price_asc", role=role, max_price=expected) == ["Odd"]


async def test_only_product_coupons_can_be_shown_in_the_shop(service_client):
    base = {"title": "x", "scope": "platform", "funded_by": "platform",
            "discount_type": "percentage", "discount_value": 10}
    with pytest.raises(Exception) as e:
        service_client.table("coupons").insert(
            {**base, "code": f"ITEST{uuid.uuid4().hex[:6].upper()}", "applies_to": "service", "show_in_shop": True}
        ).execute()
    assert "coupons_show_in_shop_product_only" in str(e.value)


async def test_badge_label_is_limited_to_20_characters(shop):
    with pytest.raises(Exception) as e:
        shop.product("Badge", badge_label="x" * 21)
    assert "products_badge_label_check" in str(e.value)


@pytest.mark.parametrize("path", [
    "/products?sort=price_asc&in_stock=true&brand=Acme&brand=Lubist",
    "/products/facets?min_price=10",
    "/products/categories",
    "/shop/home",
    "/banners?placement=shop",
])
def test_public_routes_validate_real_rows(shop, integration_client, path):
    """The typed response models must accept what Postgres actually returns."""
    shop.product("Http", brand="Acme", badge_label="New", discount_price=500)
    r = integration_client.get(f"{settings.API_PREFIX}{path}")
    assert r.status_code == 200, r.text


async def test_shop_home_end_to_end(shop, service_client):
    p = shop.product("Star", discount_price=800)
    deal = await shop.shop.create_collection({
        "title": f"{PREFIX} deal", "kind": "flash_deal",
        "ends_at": datetime.now(timezone.utc) + timedelta(hours=2), "discount_percent": 25,
    })
    await shop.shop.set_collection_items(deal["id"], [p["id"]])
    service_client.table("coupons").insert({
        "code": f"ITEST{uuid.uuid4().hex[:6].upper()}", "title": "Shop 10", "scope": "platform",
        "funded_by": "platform", "applies_to": "product", "discount_type": "percentage",
        "discount_value": 10, "show_in_shop": True,
    }).execute()

    home = await shop.shop.get_home(None, None)
    ours = next(c for c in home["collections"] if c["id"] == deal["id"])
    product = ours["products"][0]
    assert product["id"] == p["id"]
    assert product["best_offer"]["final_price"] <= 540.0   # 800 - 25% flash, then 10% off, or a better live coupon
    assert any(o["title"] == "Shop 10" for o in home["offers"])
