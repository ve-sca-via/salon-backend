"""
Demo shop data for trying the Nykaa-style shop: 28 real products in 6
categories, shop banners, shop coupons and product collections (one flash deal,
one B2B-only row). Data lives in scripts/seed_data/shop_demo.json.

The products are real retail products with photos from Open Beauty Facts
(CC BY-SA, each description names its source product). Prices are demo prices,
not the brands' own. Images are hosted in Cloudinary under lubist-demo/shop/.

Re-runnable: rows are matched by category name, product slug, coupon code and
collection slug and updated in place; demo shop banners are replaced. Coupon and
flash-deal windows restart from now on every run, so countdowns stay live.

Local or staging only: refuses any other SUPABASE_URL, so it can never reach prod.

Usage (venv active):
    python scripts/seed_shop_demo.py
Staging: run it with SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY taken from the
Railway "Lubist Staging" variables.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import settings  # noqa: E402
from supabase import create_client  # noqa: E402

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_data", "shop_demo.json")
DEMO_IMAGES = "%/lubist-demo/shop/%"
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "uqcckstwaddrnxxwgtov.supabase.co")  # local, staging


def slugify(text: str) -> str:
    return "-".join("".join(c if c.isalnum() else " " for c in text.lower()).split())


def main() -> None:
    if not any(host in settings.SUPABASE_URL for host in ALLOWED_HOSTS):
        sys.exit(f"refusing to seed demo shop data into {settings.SUPABASE_URL} (not local or staging)")

    db = create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY)
    with open(DATA, encoding="utf-8") as f:
        data = json.load(f)
    now = datetime.now(timezone.utc)

    db.table("product_categories").upsert(
        [
            {"name": c["name"], "slug": slugify(c["name"]), "image_url": c["image_url"], "sort_order": i, "is_active": True}
            for i, c in enumerate(data["categories"])
        ],
        on_conflict="name",
    ).execute()
    print(f"categories: {len(data['categories'])}")

    products = [{k: v for k, v in p.items() if k != "source"} | {"is_active": True} for p in data["products"]]
    db.table("products").upsert(products, on_conflict="slug").execute()
    print(f"products: {len(products)}")

    db.table("banners").delete().eq("placement", "shop").like("image_url", DEMO_IMAGES).execute()
    db.table("banners").insert(
        [
            {
                "title": b["title"], "image_url": b["image"], "link_url": b["link_url"],
                "placement": "shop", "audience": b["audience"], "sort_order": i, "is_active": True,
                "channels": ["web", "customer-app", "partner-app"],
            }
            for i, b in enumerate(data["banners"])
        ]
    ).execute()
    print(f"shop banners: {len(data['banners'])}")

    for c in data["coupons"]:
        window = timedelta(days=c.get("valid_days", 0), hours=c.get("valid_hours", 0))
        row = {
            "code": c["code"], "title": c["title"], "scope": "platform", "funded_by": "platform",
            "applies_to": "product", "discount_type": c["discount_type"], "discount_value": c["discount_value"],
            "max_discount_cap": c.get("max_discount_cap"), "min_order_amount": c.get("min_order_amount"),
            "first_time_scope": c.get("first_time_scope"),
            "usage_limit_per_user": 1 if c.get("first_time_scope") else None,
            "show_in_shop": c["show_in_shop"], "is_active": True,
            "valid_from": now.isoformat(), "valid_until": (now + window).isoformat(),
        }
        found = db.table("coupons").select("id").ilike("code", c["code"]).eq("is_active", True).execute().data
        if found:
            db.table("coupons").update(row).eq("id", found[0]["id"]).execute()
        else:
            db.table("coupons").insert(row).execute()
    print(f"coupons: {len(data['coupons'])}")

    ids = {
        p["slug"]: p["id"]
        for p in db.table("products").select("id, slug").in_("slug", [p["slug"] for p in products]).execute().data
    }
    for i, c in enumerate(data["collections"]):
        ends = c.get("ends_in_hours")
        row = {
            "slug": c["slug"], "title": c["title"], "subtitle": c["subtitle"], "kind": c["kind"],
            "audience": c["audience"], "sort_order": i, "is_active": True,
            "starts_at": now.isoformat() if ends else None,
            "ends_at": (now + timedelta(hours=ends)).isoformat() if ends else None,
            "discount_percent": c.get("discount_percent"),
        }
        saved = db.table("product_collections").upsert(row, on_conflict="slug").execute().data[0]
        db.table("product_collection_items").delete().eq("collection_id", saved["id"]).execute()
        db.table("product_collection_items").insert(
            [{"collection_id": saved["id"], "product_id": ids[s], "sort_order": n} for n, s in enumerate(c["items"])]
        ).execute()
    print(f"collections: {len(data['collections'])}")


if __name__ == "__main__":
    main()
