"""
Product API Endpoints

Public endpoints:
    GET  /products              — List/search products (paginated, filterable, sortable)
    GET  /products/facets       — Brand/category counts and price range for the same filters
    GET  /products/categories   — Active categories in admin order
    GET  /products/slug/{slug}  — Get product by URL slug
    GET  /products/{product_id} — Get product by UUID

Admin endpoints (require_admin):
    GET    /products/admin/all         — List all products (including inactive)
    POST   /products                   — Create product
    PUT    /products/{product_id}      — Update product
    DELETE /products/{product_id}      — Soft-delete product

IMPORTANT: Static path segments (/categories, /slug, /admin) MUST be defined
before the catch-all /{product_id} to avoid incorrect route matching.
"""

from fastapi import APIRouter, Depends, Query, HTTPException, status
from typing import List, Optional
from supabase import Client

from app.core.database import get_db_client
from app.core.validators import UUIDPath, ProductSort
from app.core.auth import require_admin, get_optional_user, TokenData
from app.services.product_service import ProductService
from app.schemas.request.product import ProductCreate, ProductUpdate
from app.schemas.response.product import (
    ProductResponse,
    ProductListResponse,
    ProductOperationResponse,
    ProductDeleteResponse,
    ProductCategoriesResponse,
    ProductFacetsResponse,
)

router = APIRouter(prefix="/products", tags=["products"])


# ========================================
# DEPENDENCY INJECTION
# ========================================

def get_product_service(db: Client = Depends(get_db_client)) -> ProductService:
    """Dependency injection for ProductService."""
    return ProductService(db_client=db)


#: Raw wholesale (B2B) price columns. Logged-in users may see them; anonymous
#: visitors may not (client decision, 2026-11-12). B2B roles already get these
#: values swapped into discount_price by the service. Public routes set
#: response_model_exclude_unset so the popped fields stay absent, not null.
WHOLESALE_PRICE_FIELDS = ("b2b_discount_price", "b2b_discount_percentage")


def hide_wholesale_from_visitors(product: dict, current_user: Optional[TokenData]) -> dict:
    """Drop the wholesale price columns from a product when the caller is anonymous."""
    if current_user is None:
        for field in WHOLESALE_PRICE_FIELDS:
            product.pop(field, None)
    return product


async def _for_caller(
    products: List[dict], current_user: Optional[TokenData], product_service: ProductService
) -> List[dict]:
    """Attach best offers at the caller's price, then hide wholesale prices from visitors."""
    await product_service.attach_best_offers(
        products,
        current_user.user_role if current_user else None,
        current_user.user_id if current_user else None,
    )
    for product in products:
        hide_wholesale_from_visitors(product, current_user)
    return products


def product_filters(
    category: Optional[str] = Query(None, description="Filter by category name"),
    brand: Optional[List[str]] = Query(None, description="Filter by brand; repeat for several"),
    min_price: Optional[float] = Query(None, ge=0, description="Lowest price the caller pays"),
    max_price: Optional[float] = Query(None, ge=0, description="Highest price the caller pays"),
    in_stock: bool = Query(False, description="Only products with stock"),
    is_featured: Optional[bool] = Query(None, description="Filter by featured flag"),
    search: Optional[str] = Query(None, description="Search in product name"),
) -> dict:
    """The listing filters shared by GET /products and GET /products/facets."""
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="min_price cannot be more than max_price",
        )
    return {
        "category": category,
        "brand": brand,
        "min_price": min_price,
        "max_price": max_price,
        "in_stock": in_stock,
        "is_featured": is_featured,
        "search": search,
    }


# ========================================
# PUBLIC ENDPOINTS (static paths first)
# ========================================

@router.get("", response_model=ProductListResponse, response_model_exclude_unset=True)
async def list_products(
    filters: dict = Depends(product_filters),
    sort: ProductSort = Query("relevance", description="relevance (featured, then newest) | newest | price_asc | price_desc | discount"),
    limit: int = Query(50, ge=1, le=100, description="Maximum results per page"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    current_user: Optional[TokenData] = Depends(get_optional_user),
    product_service: ProductService = Depends(get_product_service),
):
    """
    List active products with filters, sorting and pagination.

    **Public endpoint.** Prices, price filters and price sorting use the price
    the caller pays (wholesale for vendors and regular buyers). Each product
    carries `best_offer` when an advertised coupon takes something off one unit.

    **Returns:**
    - products: Array of product objects
    - count: Number of results in current page
    - total: Total matching products (for pagination UI)
    """
    result = await product_service.search_products(
        filters, sort, limit, offset,
        user_role=current_user.user_role if current_user else None,
    )
    await _for_caller(result["products"], current_user, product_service)
    return {"success": True, **result}


@router.get("/facets", response_model=ProductFacetsResponse)
async def get_product_facets(
    filters: dict = Depends(product_filters),
    current_user: Optional[TokenData] = Depends(get_optional_user),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Brands and categories with product counts, and the price range, for the
    same filters as GET /products. Each facet ignores its own filter, so the
    counts show what ticking another brand or category would add.

    **Public endpoint.**
    """
    facets = await product_service.get_facets(
        filters, user_role=current_user.user_role if current_user else None
    )
    return {"success": True, **facets}


@router.get("/categories", response_model=ProductCategoriesResponse)
async def get_product_categories(
    product_service: ProductService = Depends(get_product_service),
):
    """
    Active categories that have active products, in the order set in the
    admin panel.

    **Public endpoint.** `items` carries the slug, image and product count;
    `categories` repeats just the names for clients that read a string list.
    """
    items = await product_service.get_categories()
    return {"success": True, "categories": [c["name"] for c in items], "items": items}


@router.get("/slug/{slug}", response_model=ProductResponse, response_model_exclude_unset=True)
async def get_product_by_slug(
    slug: str,
    current_user: Optional[TokenData] = Depends(get_optional_user),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Get a single product by its URL-friendly slug.

    **Public endpoint** — only returns active products.

    **Use Cases:**
    - Product detail page (SEO-friendly URL)
    - e.g. /products/slug/hair-serum-250ml
    """
    product = await product_service.get_product_by_slug(
        slug,
        user_role=current_user.user_role if current_user else None
    )
    await _for_caller([product], current_user, product_service)
    return {"success": True, "product": product}


# ========================================
# ADMIN ENDPOINTS (static paths before catch-all)
# ========================================

@router.get("/admin/all", response_model=ProductListResponse)
async def admin_list_all_products(
    category: Optional[str] = Query(None, description="Filter by category"),
    is_featured: Optional[bool] = Query(None, description="Filter by featured flag"),
    search: Optional[str] = Query(None, description="Search in product name"),
    limit: int = Query(50, ge=1, le=100, description="Maximum results per page"),
    offset: int = Query(0, ge=0, description="Pagination offset"),
    current_user: TokenData = Depends(require_admin),
    product_service: ProductService = Depends(get_product_service),
):
    """
    List ALL products including inactive ones.

    **Admin only** — for product management panel.
    """
    result = await product_service.list_products(
        category=category,
        is_featured=is_featured,
        search=search,
        limit=limit,
        offset=offset,
        include_inactive=True,
    )

    return {
        "success": True,
        "products": result["products"],
        "count": result["count"],
        "offset": result["offset"],
        "limit": result["limit"],
        "total": result["total"],
    }


@router.post("", response_model=ProductOperationResponse)
async def create_product(
    payload: ProductCreate,
    current_user: TokenData = Depends(require_admin),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Create a new product.

    **Admin only** — requires admin authentication.

    **Features:**
    - Auto-generates slug from name if not provided
    - Ensures slug uniqueness (appends suffix if needed)
    - Auto-calculates discount_percentage from price/discount_price
    """
    product_data = payload.model_dump(exclude_none=True)
    product = await product_service.create_product(product_data, actor_id=current_user.user_id)

    return {
        "success": True,
        "message": f"Product '{product['name']}' created successfully",
        "product": product,
    }


# ========================================
# CATCH-ALL PARAMETRIC ROUTES (must be last)
# ========================================

@router.get("/{product_id}/related", response_model=ProductListResponse, response_model_exclude_unset=True)
async def get_related_products(
    product_id: UUIDPath,
    limit: int = Query(10, ge=1, le=20, description="Maximum number of related products"),
    current_user: Optional[TokenData] = Depends(get_optional_user),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Get products related to the given product, for the "Related Products"
    section shown at the bottom of the product detail page.

    Relevance is tiered (same category → same brand → any active product),
    featured first then newest, and always excludes the source product. Only
    active products are returned. B2B pricing is applied for B2B roles.

    **Returns:**
    - products: Array of related product objects
    - count: Number of results returned
    """
    products = await product_service.get_related_products(
        product_id,
        limit=limit,
        user_role=current_user.user_role if current_user else None,
    )
    await _for_caller(products, current_user, product_service)

    return {
        "success": True,
        "products": products,
        "count": len(products),
        "offset": 0,
        "limit": limit,
        "total": len(products),
    }


@router.get("/{product_id}", response_model=ProductResponse, response_model_exclude_unset=True)
async def get_product_by_id(
    product_id: UUIDPath,
    current_user: Optional[TokenData] = Depends(get_optional_user),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Get a single product by UUID.

    **Public endpoint** — anonymous/non-admin callers only see active products.
    Admins may fetch inactive products by ID (e.g. to manage soft-deleted items).
    """
    product = await product_service.get_product_by_id(
        product_id,
        user_role=current_user.user_role if current_user else None
    )

    # Hide inactive (soft-deleted) products from non-admin callers
    is_admin = current_user is not None and current_user.user_role == "admin"
    if not product.get("is_active", True) and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product not found: {product_id}",
        )

    await _for_caller([product], current_user, product_service)
    return {"success": True, "product": product}


@router.put("/{product_id}", response_model=ProductOperationResponse)
async def update_product(
    product_id: UUIDPath,
    payload: ProductUpdate,
    current_user: TokenData = Depends(require_admin),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Update an existing product.

    **Admin only** — requires admin authentication.

    Only the fields present in the body are updated; a field sent as `null` is
    cleared, and one sent as `""` is treated as untouched.
    Auto-recalculates discount_percentage when price or discount_price changes.

    `stock_quantity` here means "set the count to N": the difference is written
    to the stock ledger as an `adjustment`. Prefer
    `POST /admin/inventory/{product_id}/adjust` (restock / damaged with a note).
    """
    update_data = payload.model_dump(exclude_unset=True)
    product = await product_service.update_product(
        product_id, update_data, actor_id=current_user.user_id
    )

    return {
        "success": True,
        "message": f"Product '{product['name']}' updated successfully",
        "product": product,
    }


@router.delete("/{product_id}", response_model=ProductDeleteResponse)
async def delete_product(
    product_id: UUIDPath,
    hard: bool = Query(False, description="If true, permanently delete instead of soft-delete"),
    current_user: TokenData = Depends(require_admin),
    product_service: ProductService = Depends(get_product_service),
):
    """
    Delete a product.

    **Admin only** — requires admin authentication.

    **Behavior:**
    - Default: Soft-delete (sets is_active = false, product still exists in DB)
    - hard=true: Permanently removes from database (irreversible)
    """
    result = await product_service.delete_product(product_id, hard_delete=hard)

    return {
        "success": True,
        "message": result["message"],
        "product_id": result["product_id"],
    }
