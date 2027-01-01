"""
Product Service - Business Logic Layer
Handles product CRUD operations and queries for the e-commerce catalog.

Follows the same service-layer pattern used by SalonService, CustomerService, etc.
"""
import logging
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, Any, Optional, List
from fastapi import HTTPException, status

from app.core.database import db_exec
from app.core.money import dec, quantize
from app.services.banner_service import is_in_window
from app.services.coupon_service import CouponService
from app.services.inventory_service import InventoryService
from app.services.pricing_service import best_product_offer

logger = logging.getLogger(__name__)


def _generate_slug(name: str) -> str:
    """
    Generate a URL-friendly slug from product name.

    Args:
        name: Product name

    Returns:
        Lowercase hyphenated slug (e.g. "Hair Serum 250ml" -> "hair-serum-250ml")
    """
    slug = name.lower().strip()
    slug = re.sub(r"[^\w\s-]", "", slug)       # Remove non-alphanumeric chars (keep spaces and hyphens)
    slug = re.sub(r"[\s_]+", "-", slug)         # Replace spaces/underscores with hyphens
    slug = re.sub(r"-+", "-", slug)             # Collapse multiple hyphens
    slug = slug.strip("-")                      # Remove leading/trailing hyphens
    return slug


# Optional columns an edit may clear by sending null. A null for any other
# column (name, price, ...) is ignored, since those must always have a value.
CLEARABLE_FIELDS = frozenset({
    "description", "short_description", "sku", "brand", "weight", "tags",
    "discount_price", "discount_percentage",
    "b2b_discount_price", "b2b_discount_percentage", "badge_label",
})


def _compute_discount_pct(price: Optional[float], sale_price: Optional[float]) -> Optional[float]:
    """
    Compute a discount percentage from a base price and a sale price.

    Returns None when it can't be computed (no sale price, or non-positive price)
    so callers can leave the existing percentage untouched.
    """
    if sale_price is None or not price or price <= 0:
        return None
    return round(((price - sale_price) / price) * 100, 2)


def is_b2b_role(user_role: Optional[str]) -> bool:
    """Roles that receive wholesale (B2B) pricing. Shared across product modules."""
    return user_role in ("vendor", "regular_buyer")


def audience_for(user_role: Optional[str]) -> str:
    """The merchandising audience ("retail" or "b2b") an admin-managed block targets."""
    return "b2b" if is_b2b_role(user_role) else "retail"


def effective_unit_price(product: Dict[str, Any], user_role: Optional[str]) -> float:
    """
    The unit price actually charged for a product, given the buyer's role.

    Prefers the standard discount_price, then the base price; B2B roles with a
    b2b_discount_price set get that instead. A flash price set by
    apply_flash_deals() beats both. Shared by the cart and order modules
    so the price a buyer sees in the cart matches what they're charged at checkout.
    """
    if product.get("flash_price") is not None:
        return product["flash_price"]
    price = product.get("discount_price") or product.get("price") or 0.0
    if is_b2b_role(user_role) and product.get("b2b_discount_price") is not None:
        price = product["b2b_discount_price"]
    return price


def _apply_b2b_pricing(product: Dict[str, Any], user_role: Optional[str]) -> Dict[str, Any]:
    """
    Swap standard discount pricing for B2B pricing on a product dict, in place.

    For B2B roles (vendor, regular_buyer) with a b2b_discount_price set, the
    standard discount_price is preserved under `original_discount_price` and the
    B2B values take its place. Always sets the `is_b2b_price` flag.
    """
    if is_b2b_role(user_role) and product.get("b2b_discount_price") is not None:
        product["original_discount_price"] = product.get("discount_price")
        product["discount_price"] = product["b2b_discount_price"]
        product["discount_percentage"] = product.get("b2b_discount_percentage")
        product["is_b2b_price"] = True
    else:
        product["is_b2b_price"] = False
    return product


async def apply_flash_deals(db, products: List[Dict[str, Any]], user_role: Optional[str]) -> None:
    """
    Lower the price of products in a flash deal that is live for this caller,
    in place. The deal's percentage comes off the price the caller already pays;
    with several deals the biggest wins. Everything that shows or charges a
    product price must call this first. Sets `flash_price`, `flash_ends_at` and
    the discount fields clients display.
    """
    if not products:
        return
    rows = await db_exec(
        db.table("product_collections").select("*")
        .eq("kind", "flash_deal")
        .eq("is_active", True)
        .in_("audience", ["all", audience_for(user_role)])
    )
    now = datetime.now(timezone.utc)
    deals = {d["id"]: d for d in rows.data or [] if is_in_window(d, now)}
    if not deals:
        return
    items = await db_exec(
        db.table("product_collection_items").select("collection_id, product_id")
        .in_("collection_id", list(deals))
    )
    best: Dict[str, Dict[str, Any]] = {}
    for item in items.data or []:
        deal = deals[item["collection_id"]]
        current = best.get(item["product_id"])
        if current is None or deal["discount_percent"] > current["discount_percent"]:
            best[item["product_id"]] = deal

    for p in products:
        deal = best.get(p.get("id"))
        if not deal:
            continue
        base = effective_unit_price(p, user_role)
        p["flash_price"] = float(quantize(dec(base) * (Decimal(100) - dec(deal["discount_percent"])) / 100))
        p["flash_ends_at"] = deal["ends_at"]
        p["discount_price"] = p["flash_price"]
        p["discount_percentage"] = _compute_discount_pct(p.get("price"), p["flash_price"])


class ProductService:
    """
    Service class for product operations.
    Handles CRUD, listing, filtering, and slug management.
    """

    def __init__(self, db_client):
        """Initialize service with database client."""
        self.db = db_client

    # =====================================================
    # READ OPERATIONS (Public)
    # =====================================================

    async def list_products(
        self,
        category: Optional[str] = None,
        is_featured: Optional[bool] = None,
        search: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        include_inactive: bool = False,
        user_role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        List products with filtering and pagination.

        Args:
            category: Filter by category
            is_featured: Filter by featured flag
            search: Search in product name (ILIKE)
            limit: Max results per page
            offset: Pagination offset
            include_inactive: If True, include inactive products (admin use)

        Returns:
            Dict with products list, count, offset, limit, and total
        """
        try:
            # Build query
            query = self.db.table("products").select("*", count="exact")

            # Active filter (public endpoints only show active)
            if not include_inactive:
                query = query.eq("is_active", True)

            # Category filter
            if category:
                query = query.eq("category", category)

            # Featured filter
            if is_featured is not None:
                query = query.eq("is_featured", is_featured)

            # Search by name
            if search:
                query = query.ilike("name", f"%{search}%")

            # Ordering and pagination
            query = query.order("created_at", desc=True)
            query = query.range(offset, offset + limit)

            response = await db_exec(query)
            products = response.data or []
            
            # Apply B2B pricing if applicable
            for p in products:
                _apply_b2b_pricing(p, user_role)

            total = response.count if response.count is not None else len(products)

            logger.info(
                f"Listed {len(products)} products "
                f"(category={category}, featured={is_featured}, search={search}, offset={offset})"
            )

            return {
                "products": products,
                "count": len(products),
                "offset": offset,
                "limit": limit,
                "total": total,
            }

        except Exception as e:
            logger.error(f"Error listing products: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch products",
            )

    async def search_products(
        self, filters: Dict[str, Any], sort: str, limit: int, offset: int, user_role: Optional[str]
    ) -> Dict[str, Any]:
        """
        Public listing: active products matching `filters`, sorted and priced
        for the caller (B2B callers sort and filter by their wholesale price).

        `filters` holds the keys of product_filters() in app/api/products.py.
        """
        response = await db_exec(self.db.rpc("search_products", {
            **self._rpc_filters(filters, user_role),
            "p_sort": sort,
            "p_limit": limit,
            "p_offset": offset,
        }))
        result = response.data or {}
        products = result.get("products") or []
        for p in products:
            _apply_b2b_pricing(p, user_role)
        return {
            "products": products,
            "count": len(products),
            "offset": offset,
            "limit": limit,
            "total": result.get("total", len(products)),
        }

    async def get_facets(self, filters: Dict[str, Any], user_role: Optional[str]) -> Dict[str, Any]:
        """Brands, categories (with counts) and price range for the current filters."""
        response = await db_exec(self.db.rpc("product_facets", self._rpc_filters(filters, user_role)))
        return response.data or {}

    @staticmethod
    def _rpc_filters(filters: Dict[str, Any], user_role: Optional[str]) -> Dict[str, Any]:
        return {
            "p_b2b": is_b2b_role(user_role),
            "p_category": filters.get("category"),
            "p_brands": filters.get("brand") or None,
            "p_min_price": filters.get("min_price"),
            "p_max_price": filters.get("max_price"),
            "p_in_stock": bool(filters.get("in_stock")),
            "p_featured": filters.get("is_featured"),
            "p_search": filters.get("search") or None,
        }

    async def attach_best_offers(
        self, products: List[Dict[str, Any]], user_role: Optional[str], user_id: Optional[str]
    ) -> List[Dict[str, Any]]:
        """
        Apply live flash deals, then set `best_offer` on each product: the
        advertised coupon that takes the most off one unit at the caller's
        price. Call after B2B pricing is applied and before wholesale fields
        are hidden from visitors.
        """
        if not products:
            return products
        await apply_flash_deals(self.db, products, user_role)
        coupons = await CouponService(self.db).list_available_product_coupons(user_id)
        for p in products:
            p["best_offer"] = best_product_offer(effective_unit_price(p, user_role), coupons) if coupons else None
        return products

    async def get_product_by_id(self, product_id: str, user_role: Optional[str] = None) -> Dict[str, Any]:
        """
        Get a single product by UUID.

        Args:
            product_id: Product UUID

        Returns:
            Product dict

        Raises:
            HTTPException 404 if not found
        """
        try:
            response = await db_exec(
                self.db.table("products")
                .select("*")
                .eq("id", product_id)
                .maybe_single()
            )

            if not response or not response.data:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Product not found: {product_id}",
                )

            product = response.data

            # Apply B2B pricing if applicable
            _apply_b2b_pricing(product, user_role)

            return product

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error fetching product {product_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch product",
            )

    async def get_product_by_slug(self, slug: str, user_role: Optional[str] = None) -> Dict[str, Any]:
        """
        Get a single product by slug.

        Args:
            slug: URL-friendly product slug

        Returns:
            Product dict

        Raises:
            HTTPException 404 if not found
        """
        try:
            response = await db_exec(
                self.db.table("products")
                .select("*")
                .eq("slug", slug)
                .eq("is_active", True)
                .maybe_single()
            )

            if not response or not response.data:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Product not found: {slug}",
                )

            product = response.data

            # Apply B2B pricing if applicable
            _apply_b2b_pricing(product, user_role)

            return product

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error fetching product by slug '{slug}': {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch product",
            )

    async def get_related_products(
        self, product_id: str, limit: int = 10, user_role: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get products related to the given product, for the "Related Products"
        section on the product detail page.

        Relevance is tiered so the section is always populated when possible:
          1. Same category (most relevant), featured first then newest.
          2. Same brand, featured first then newest (backfill).
          3. Any other active product, featured first then newest (final backfill).

        The source product itself is always excluded. Only active products are
        returned. B2B pricing is applied for B2B roles, matching list_products.

        Args:
            product_id: The product being viewed.
            limit: Maximum number of related products to return.
            user_role: Caller role, for B2B pricing.

        Returns:
            List of product dicts (same shape as list_products).
        """
        try:
            base = await self.get_product_by_id(product_id)
            category = base.get("category")
            brand = base.get("brand")

            collected: List[Dict[str, Any]] = []
            seen_ids = {product_id}

            def _take(products: List[Dict[str, Any]]) -> None:
                for product in products:
                    if product.get("id") in seen_ids:
                        continue
                    seen_ids.add(product["id"])
                    _apply_b2b_pricing(product, user_role)
                    collected.append(product)

            async def _fetch_tier(apply_filter) -> List[Dict[str, Any]]:
                remaining = limit - len(collected)
                if remaining <= 0:
                    return []
                query = self.db.table("products").select("*").eq("is_active", True)
                query = apply_filter(query)
                query = query.not_.in_("id", list(seen_ids))
                query = (
                    query.order("is_featured", desc=True)
                    .order("created_at", desc=True)
                    .limit(remaining)
                )
                response = await db_exec(query)
                return response.data or []

            # Tier 1: same category.
            if category:
                _take(await _fetch_tier(lambda q: q.eq("category", category)))

            # Tier 2: same brand.
            if brand and len(collected) < limit:
                _take(await _fetch_tier(lambda q: q.eq("brand", brand)))

            # Tier 3: any other active product.
            if len(collected) < limit:
                _take(await _fetch_tier(lambda q: q))

            logger.info(
                f"Retrieved {len(collected)} related products for {product_id} (category={category})"
            )

            return collected

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error fetching related products for {product_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch related products",
            )

    async def get_categories(self) -> List[Dict[str, Any]]:
        """
        Active categories that have at least one active product, in admin order,
        each with its active product count.
        """
        try:
            categories = await db_exec(
                self.db.table("product_categories")
                .select("name, slug, image_url")
                .eq("is_active", True)
                .order("sort_order")
                .order("name")
            )
            products = await db_exec(
                self.db.table("products").select("category").eq("is_active", True)
            )
            counts: Dict[str, int] = {}
            for row in products.data or []:
                counts[row["category"]] = counts.get(row["category"], 0) + 1
            return [
                {**c, "product_count": counts[c["name"]]}
                for c in (categories.data or [])
                if counts.get(c["name"])
            ]

        except Exception as e:
            logger.error(f"Error fetching product categories: {e}")
            return []

    # =====================================================
    # WRITE OPERATIONS (Admin)
    # =====================================================

    async def create_product(
        self, product_data: Dict[str, Any], actor_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Create a new product.

        Auto-generates slug if not provided and ensures uniqueness.

        Args:
            product_data: Product fields from ProductCreate schema

        Returns:
            Created product dict

        Raises:
            HTTPException 400 if slug already exists
            HTTPException 500 on database error
        """
        try:
            # Generate slug if not provided
            if not product_data.get("slug"):
                product_data["slug"] = _generate_slug(product_data["name"])

            # Ensure slug uniqueness by appending a suffix if needed
            base_slug = product_data["slug"]
            product_data["slug"] = await self._ensure_unique_slug(base_slug)
            await self._ensure_category(product_data["category"])

            # Auto-calculate discount_percentage if discount_price is set but percentage is not
            if (
                product_data.get("discount_price") is not None
                and product_data.get("discount_percentage") is None
            ):
                pct = _compute_discount_pct(product_data.get("price"), product_data["discount_price"])
                if pct is not None:
                    product_data["discount_percentage"] = pct

            # Auto-calculate b2b_discount_percentage
            if (
                product_data.get("b2b_discount_price") is not None
                and product_data.get("b2b_discount_percentage") is None
            ):
                pct = _compute_discount_pct(product_data.get("price"), product_data["b2b_discount_price"])
                if pct is not None:
                    product_data["b2b_discount_percentage"] = pct

            response = await db_exec(self.db.table("products").insert(product_data))

            if not response.data:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to create product",
                )

            created = response.data[0]
            logger.info(f"Product created: {created['id']} ({created['name']})")
            await InventoryService(self.db).record_initial_stock(
                created["id"], created.get("stock_quantity") or 0, actor_id
            )
            return created

        except HTTPException:
            raise
        except Exception as e:
            error_msg = str(e)
            # Handle unique constraint violations
            if "duplicate key" in error_msg.lower() or "unique" in error_msg.lower():
                if "slug" in error_msg.lower():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"A product with slug '{product_data.get('slug')}' already exists",
                    )
                if "sku" in error_msg.lower():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"A product with SKU '{product_data.get('sku')}' already exists",
                    )
            logger.error(f"Error creating product: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create product",
            )

    async def update_product(
        self, product_id: str, updates: Dict[str, Any], actor_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Update an existing product.

        Args:
            product_id: Product UUID
            updates: Fields to update. None clears an optional field
                (CLEARABLE_FIELDS) and is ignored for any other.

        Returns:
            Updated product dict

        Raises:
            HTTPException 404 if not found
            HTTPException 400 on validation errors
        """
        try:
            safe_updates = {
                k: v for k, v in updates.items()
                if v is not None or k in CLEARABLE_FIELDS
            }
            if "tags" in safe_updates and safe_updates["tags"] is None:
                safe_updates["tags"] = []

            if not safe_updates:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No fields provided for update",
                )

            # Protect immutable fields
            safe_updates.pop("id", None)
            safe_updates.pop("created_at", None)

            # Stock never goes through a plain UPDATE: the ledger RPC computes
            # the difference under a row lock and records it as an adjustment.
            new_stock = safe_updates.pop("stock_quantity", None)
            if new_stock is not None:
                await InventoryService(self.db).set_stock(
                    product_id, new_stock, "adjustment", "Set on product edit form", actor_id
                )
                if not safe_updates:
                    return await self.get_product_by_id(product_id)

            if "category" in safe_updates:
                await self._ensure_category(safe_updates["category"])

            # If slug is being updated, ensure uniqueness
            if "slug" in safe_updates:
                existing = await self._get_product_by_slug_raw(safe_updates["slug"])
                if existing and existing["id"] != product_id:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Slug '{safe_updates['slug']}' is already in use",
                    )

            # Auto-recalculate discount percentages if price or any sale price changed.
            # Fetch current product once for context (used by both calculations below).
            if {"discount_price", "b2b_discount_price", "price"} & safe_updates.keys():
                current = await self.get_product_by_id(product_id)
                price = safe_updates.get("price", current.get("price"))

                if "discount_price" in safe_updates or "price" in safe_updates:
                    discount_price = safe_updates.get("discount_price", current.get("discount_price"))
                    pct = _compute_discount_pct(price, discount_price)
                    # No sale price means no percentage either, even if one was sent.
                    if pct is not None or "discount_price" in safe_updates:
                        safe_updates["discount_percentage"] = pct

                if "b2b_discount_price" in safe_updates or "price" in safe_updates:
                    b2b_price = safe_updates.get("b2b_discount_price", current.get("b2b_discount_price"))
                    pct = _compute_discount_pct(price, b2b_price)
                    if pct is not None or "b2b_discount_price" in safe_updates:
                        safe_updates["b2b_discount_percentage"] = pct

            response = await db_exec(
                self.db.table("products")
                .update(safe_updates)
                .eq("id", product_id)
            )

            if not response.data:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Product not found: {product_id}",
                )

            updated = response.data[0]
            logger.info(f"Product updated: {product_id} (fields: {list(safe_updates.keys())})")
            return updated

        except HTTPException:
            raise
        except Exception as e:
            error_msg = str(e)
            if "duplicate key" in error_msg.lower() or "unique" in error_msg.lower():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="A product with this slug or SKU already exists",
                )
            logger.error(f"Error updating product {product_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to update product",
            )

    async def delete_product(self, product_id: str, hard_delete: bool = False) -> Dict[str, Any]:
        """
        Delete a product (soft delete by default).

        Args:
            product_id: Product UUID
            hard_delete: If True, permanently remove from database

        Returns:
            Success message dict

        Raises:
            HTTPException 404 if not found
        """
        try:
            if hard_delete:
                # Verify product exists first
                await self.get_product_by_id(product_id)
                await db_exec(self.db.table("products").delete().eq("id", product_id))
                logger.warning(f"Product permanently deleted: {product_id}")
                return {"message": "Product permanently deleted", "product_id": product_id}
            else:
                # Soft delete — set is_active = false
                response = await db_exec(
                    self.db.table("products")
                    .update({"is_active": False})
                    .eq("id", product_id)
                )

                if not response.data:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Product not found: {product_id}",
                    )

                logger.info(f"Product soft-deleted: {product_id}")
                return {"message": "Product deactivated", "product_id": product_id}

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting product {product_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to delete product",
            )

    # =====================================================
    # HELPER METHODS
    # =====================================================

    async def _ensure_unique_slug(self, base_slug: str) -> str:
        """
        Ensure slug uniqueness by appending a numeric suffix if needed.

        Args:
            base_slug: Desired slug

        Returns:
            Unique slug string (e.g. "hair-serum", "hair-serum-2", "hair-serum-3")
        """
        slug = base_slug
        suffix = 1

        while True:
            existing = await self._get_product_by_slug_raw(slug)
            if not existing:
                return slug
            suffix += 1
            slug = f"{base_slug}-{suffix}"

            # Safety limit to prevent infinite loops
            if suffix > 100:
                logger.error(f"Slug uniqueness limit reached for base slug: {base_slug}")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Unable to generate unique slug",
                )

    async def _ensure_category(self, name: str) -> None:
        """
        products.category references product_categories(name). A name typed on
        the product form that isn't a category yet becomes one, so the product
        form keeps working without a trip to the Categories page first.
        """
        from app.services.shop_service import ShopService  # shop_service imports this module

        await ShopService(self.db).ensure_category(name)

    async def _get_product_by_slug_raw(self, slug: str) -> Optional[Dict[str, Any]]:
        """
        Internal helper to check if a slug exists (returns None if not found).
        Does NOT raise HTTPException — used for existence checks.
        """
        try:
            response = await db_exec(
                self.db.table("products")
                .select("id, slug")
                .eq("slug", slug)
            )
            return response.data[0] if response.data else None
        except Exception:
            return None
