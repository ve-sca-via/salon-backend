"""
Shop Service - the admin-managed merchandising around the product catalogue:
product categories, product collections (rows and flash deals) and the shop
home that the website and both apps load in one round trip.
"""
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status

from app.core.database import db_exec
from app.schemas.request.shop import check_collection_rules
from app.services.banner_service import BannerService, is_in_window
from app.services.coupon_service import CouponService
from app.services.product_service import ProductService, _apply_b2b_pricing, audience_for

logger = logging.getLogger(__name__)

# Optional columns an edit may clear by sending null.
CATEGORY_CLEARABLE = frozenset({"image_url"})
COLLECTION_CLEARABLE = frozenset({"subtitle", "image_url", "starts_at", "ends_at", "discount_percent"})


def _slugify(text: str) -> str:
    """ASCII slug matching the tables' CHECK (^[a-z0-9]+(-[a-z0-9]+)*$)."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "item"


def _serialize(data: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in data.items()}


def _partial(updates: Dict[str, Any], clearable: frozenset) -> Dict[str, Any]:
    return {k: v for k, v in updates.items() if v is not None or k in clearable}


class ShopService:
    def __init__(self, db_client):
        self.db = db_client

    # =====================================================
    # SHOP HOME (public)
    # =====================================================

    async def get_home(
        self, user_role: Optional[str], user_id: Optional[str], client_app: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Banners, advertised offers, categories and live collections for the
        caller's audience. Every block is already filtered (schedule window,
        audience, active, in stock), so an empty list means "don't show it".
        """
        audience = audience_for(user_role)
        product_service = ProductService(self.db)

        banners = await BannerService(self.db).list_banners(
            placement="shop", audience=audience, client_app=client_app
        )
        offers = await CouponService(self.db).list_available_product_coupons(user_id)
        categories = await product_service.get_categories()
        collections = await self._live_collections(audience)

        products_by_id: Dict[str, Dict[str, Any]] = {}
        items_by_collection: Dict[str, List[str]] = {}
        if collections:
            items = await db_exec(
                self.db.table("product_collection_items")
                .select("collection_id, product_id")
                .in_("collection_id", [c["id"] for c in collections])
                .order("sort_order")
            )
            for row in items.data or []:
                items_by_collection.setdefault(row["collection_id"], []).append(row["product_id"])

            product_ids = list({pid for ids in items_by_collection.values() for pid in ids})
            if product_ids:
                rows = await db_exec(
                    self.db.table("products").select("*")
                    .in_("id", product_ids)
                    .eq("is_active", True)
                    .gt("stock_quantity", 0)
                )
                for p in rows.data or []:
                    products_by_id[p["id"]] = _apply_b2b_pricing(p, user_role)
                await product_service.attach_best_offers(list(products_by_id.values()), user_role, user_id)

        live = []
        for c in collections:
            products = [products_by_id[pid] for pid in items_by_collection.get(c["id"], []) if pid in products_by_id]
            if products:
                live.append({**c, "products": products})

        return {
            "banners": banners,
            "offers": offers,
            "categories": categories,
            "collections": live,
        }

    async def _live_collections(self, audience: str) -> List[Dict[str, Any]]:
        rows = await db_exec(
            self.db.table("product_collections").select("*")
            .eq("is_active", True)
            .in_("audience", ["all", audience])
            .order("sort_order")
            .order("created_at", desc=True)
        )
        now = datetime.now(timezone.utc)
        return [c for c in rows.data or [] if is_in_window(c, now)]

    # =====================================================
    # CATEGORIES (admin)
    # =====================================================

    async def list_categories(self) -> List[Dict[str, Any]]:
        """Every category, in admin order, with its product count (active or not)."""
        rows = await db_exec(
            self.db.table("product_categories").select("*").order("sort_order").order("name")
        )
        products = await db_exec(self.db.table("products").select("category"))
        counts: Dict[str, int] = {}
        for p in products.data or []:
            counts[p["category"]] = counts.get(p["category"], 0) + 1
        return [{**c, "product_count": counts.get(c["name"], 0)} for c in rows.data or []]

    async def get_category(self, category_id: str) -> Dict[str, Any]:
        resp = await db_exec(self.db.table("product_categories").select("*").eq("id", category_id))
        if not resp.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found")
        category = resp.data[0]
        count = await db_exec(
            self.db.table("products").select("id", count="exact").eq("category", category["name"])
        )
        return {**category, "product_count": count.count or 0}

    async def create_category(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """New categories go to the end of the admin order."""
        if await self._category_by_name(data["name"]):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A category with this name already exists")
        last = await db_exec(
            self.db.table("product_categories").select("sort_order").order("sort_order", desc=True).limit(1)
        )
        payload = {
            **data,
            "slug": await self._unique_slug("product_categories", _slugify(data["name"])),
            "sort_order": (last.data[0]["sort_order"] + 1) if last.data else 0,
        }
        resp = await db_exec(self.db.table("product_categories").insert(payload))
        logger.info(f"Product category created: {data['name']}")
        return {**resp.data[0], "product_count": 0}

    async def ensure_category(self, name: str) -> None:
        """Create the category a product names if it doesn't exist yet (products.category references it)."""
        if not await self._category_by_name(name):
            await self.create_category({"name": name})

    async def update_category(self, category_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        """A new name renames the category on its products too (FK ON UPDATE CASCADE)."""
        current = await self.get_category(category_id)
        payload = _partial(updates, CATEGORY_CLEARABLE)
        if not payload:
            return current
        new_name = payload.get("name")
        if new_name and new_name != current["name"]:
            other = await self._category_by_name(new_name)
            if other and other["id"] != category_id:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A category with this name already exists")
        await db_exec(self.db.table("product_categories").update(payload).eq("id", category_id))
        logger.info(f"Product category updated: {category_id} (fields: {list(payload)})")
        return await self.get_category(category_id)

    async def delete_category(self, category_id: str) -> None:
        category = await self.get_category(category_id)
        if category["product_count"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"\"{category['name']}\" still has {category['product_count']} product(s). "
                       "Move them to another category first.",
            )
        await db_exec(self.db.table("product_categories").delete().eq("id", category_id))
        logger.info(f"Product category deleted: {category['name']}")

    async def reorder(self, table: str, orders: List[Dict[str, Any]]) -> None:
        """Bulk sort_order update for product_categories or product_collections. Unknown ids are skipped."""
        for item in orders:
            await db_exec(self.db.table(table).update({"sort_order": item["sort_order"]}).eq("id", item["id"]))

    async def _category_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        resp = await db_exec(self.db.table("product_categories").select("id, name").eq("name", name))
        return resp.data[0] if resp.data else None

    async def _unique_slug(self, table: str, base: str) -> str:
        resp = await db_exec(self.db.table(table).select("slug").like("slug", f"{base}%"))
        taken = {row["slug"] for row in resp.data or []}
        slug, n = base, 1
        while slug in taken:
            n += 1
            slug = f"{base}-{n}"
        return slug

    # =====================================================
    # COLLECTIONS (admin)
    # =====================================================

    async def list_collections(self) -> List[Dict[str, Any]]:
        rows = await db_exec(
            self.db.table("product_collections").select("*").order("sort_order").order("created_at", desc=True)
        )
        collections = rows.data or []
        items = await self._items_for([c["id"] for c in collections])
        return [{**c, "items": items.get(c["id"], [])} for c in collections]

    async def get_collection(self, collection_id: str) -> Dict[str, Any]:
        resp = await db_exec(self.db.table("product_collections").select("*").eq("id", collection_id))
        if not resp.data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
        items = await self._items_for([collection_id])
        return {**resp.data[0], "items": items.get(collection_id, [])}

    async def create_collection(self, data: Dict[str, Any]) -> Dict[str, Any]:
        last = await db_exec(
            self.db.table("product_collections").select("sort_order").order("sort_order", desc=True).limit(1)
        )
        payload = _serialize({
            **data,
            "slug": await self._unique_slug("product_collections", _slugify(data["title"])),
            "sort_order": (last.data[0]["sort_order"] + 1) if last.data else 0,
        })
        resp = await db_exec(self.db.table("product_collections").insert(payload))
        logger.info(f"Product collection created: {resp.data[0]['id']}")
        return {**resp.data[0], "items": []}

    async def update_collection(self, collection_id: str, updates: Dict[str, Any]) -> Dict[str, Any]:
        current = await self.get_collection(collection_id)
        payload = _partial(updates, COLLECTION_CLEARABLE)
        if not payload:
            return current
        merged = {**current, **payload}
        try:
            check_collection_rules(
                merged.get("kind"),
                _as_datetime(merged.get("starts_at")),
                _as_datetime(merged.get("ends_at")),
                merged.get("discount_percent"),
            )
        except ValueError as e:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
        await db_exec(self.db.table("product_collections").update(_serialize(payload)).eq("id", collection_id))
        logger.info(f"Product collection updated: {collection_id} (fields: {list(payload)})")
        return await self.get_collection(collection_id)

    async def set_collection_items(self, collection_id: str, product_ids: List[str]) -> Dict[str, Any]:
        """Replace the collection's products with `product_ids`, in that order."""
        await self.get_collection(collection_id)
        if product_ids:
            found = await db_exec(self.db.table("products").select("id").in_("id", product_ids))
            missing = set(product_ids) - {row["id"] for row in found.data or []}
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Unknown product id(s): {', '.join(sorted(missing))}",
                )
        await db_exec(self.db.table("product_collection_items").delete().eq("collection_id", collection_id))
        if product_ids:
            await db_exec(self.db.table("product_collection_items").insert([
                {"collection_id": collection_id, "product_id": pid, "sort_order": i}
                for i, pid in enumerate(product_ids)
            ]))
        logger.info(f"Product collection {collection_id} now has {len(product_ids)} product(s)")
        return await self.get_collection(collection_id)

    async def delete_collection(self, collection_id: str) -> None:
        await self.get_collection(collection_id)
        await db_exec(self.db.table("product_collections").delete().eq("id", collection_id))
        logger.info(f"Product collection deleted: {collection_id}")

    async def _items_for(self, collection_ids: List[str]) -> Dict[str, List[Dict[str, Any]]]:
        """Collection id -> its items with the product fields the admin list shows."""
        if not collection_ids:
            return {}
        items = await db_exec(
            self.db.table("product_collection_items")
            .select("collection_id, product_id, sort_order")
            .in_("collection_id", collection_ids)
            .order("sort_order")
        )
        rows = items.data or []
        if not rows:
            return {}
        products = await db_exec(
            self.db.table("products")
            .select("id, name, image_urls, is_active, stock_quantity")
            .in_("id", list({r["product_id"] for r in rows}))
        )
        by_id = {p["id"]: p for p in products.data or []}
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            p = by_id.get(r["product_id"])
            if not p:
                continue
            grouped.setdefault(r["collection_id"], []).append({
                "product_id": r["product_id"],
                "sort_order": r["sort_order"],
                "name": p["name"],
                "image_url": (p.get("image_urls") or [None])[0],
                "is_active": p["is_active"],
                "stock_quantity": p["stock_quantity"],
            })
        return grouped


def _as_datetime(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
