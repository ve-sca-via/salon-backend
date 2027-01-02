"""
Shop API Endpoints

Public:
    GET  /shop/home                                — Banners, offers, categories and collections for the caller

Admin (require_admin):
    GET    /shop/admin/categories                  — All categories with product counts
    POST   /shop/admin/categories                  — Create a category
    PUT    /shop/admin/categories/reorder          — Bulk-update sort order
    PUT    /shop/admin/categories/{id}             — Update (a new name renames it on its products)
    DELETE /shop/admin/categories/{id}             — Delete; refused while products use it
    GET    /shop/admin/collections                 — All collections with their products
    POST   /shop/admin/collections                 — Create a row or flash deal
    PUT    /shop/admin/collections/reorder         — Bulk-update sort order
    PUT    /shop/admin/collections/{id}            — Update
    PUT    /shop/admin/collections/{id}/items      — Replace its products, in order
    DELETE /shop/admin/collections/{id}            — Delete

Category and collection images come from the existing /upload endpoints.
Static segments (/reorder) are declared before /{id}.
"""
from typing import Optional

from fastapi import APIRouter, Depends, Request
from supabase import Client

from app.core.auth import TokenData, get_optional_user, require_admin
from app.core.client_app import client_app_from_request
from app.core.database import get_db_client
from app.core.validators import UUIDPath
from app.schemas.request.shop import (
    CollectionItemsUpdate,
    ProductCategoryCreate,
    ProductCategoryUpdate,
    ProductCollectionCreate,
    ProductCollectionUpdate,
    ReorderRequest,
)
from app.schemas.response.shop import (
    AdminProductCategoryListResponse,
    AdminProductCategoryResponse,
    AdminProductCollectionListResponse,
    AdminProductCollectionResponse,
    ShopDeleteResponse,
    ShopHomeResponse,
)
from app.api.products import hide_wholesale_from_visitors
from app.services.shop_service import ShopService

router = APIRouter(prefix="/shop", tags=["shop"])


def get_shop_service(db: Client = Depends(get_db_client)) -> ShopService:
    return ShopService(db_client=db)


@router.get("/home", response_model=ShopHomeResponse, response_model_exclude_unset=True)
async def get_shop_home(
    request: Request,
    current_user: Optional[TokenData] = Depends(get_optional_user),
    shop_service: ShopService = Depends(get_shop_service),
):
    """
    Everything the shop's landing page shows, in one round trip: shop banners,
    advertised product offers, categories and live collections with their
    products at the caller's price.

    **Public endpoint**, optional auth. Schedule windows, audience (retail or
    B2B), active flags and stock are already applied; an empty list means the
    block should not be shown. Collections with no visible products are left out.
    """
    home = await shop_service.get_home(
        current_user.user_role if current_user else None,
        current_user.user_id if current_user else None,
        client_app_from_request(request),
    )
    for collection in home["collections"]:
        for product in collection["products"]:
            hide_wholesale_from_visitors(product, current_user)
    return {"success": True, **home}


# ========================================
# CATEGORIES (admin)
# ========================================

@router.get("/admin/categories", response_model=AdminProductCategoryListResponse)
async def admin_list_categories(
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    return {"success": True, "categories": await shop_service.list_categories()}


@router.post("/admin/categories", response_model=AdminProductCategoryResponse)
async def admin_create_category(
    payload: ProductCategoryCreate,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """New categories are added at the end of the order."""
    return {"success": True, "category": await shop_service.create_category(payload.model_dump(exclude_none=True))}


@router.put("/admin/categories/reorder", response_model=AdminProductCategoryListResponse)
async def admin_reorder_categories(
    payload: ReorderRequest,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """Send the full ordered set as `{orders: [{id, sort_order}]}`."""
    await shop_service.reorder("product_categories", [o.model_dump() for o in payload.orders])
    return {"success": True, "categories": await shop_service.list_categories()}


@router.put("/admin/categories/{category_id}", response_model=AdminProductCategoryResponse)
async def admin_update_category(
    category_id: UUIDPath,
    payload: ProductCategoryUpdate,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """
    Partial update. A new `name` renames the category on every product that
    uses it. `image_url: null` removes the image.
    """
    category = await shop_service.update_category(category_id, payload.model_dump(exclude_unset=True))
    return {"success": True, "category": category}


@router.delete("/admin/categories/{category_id}", response_model=ShopDeleteResponse)
async def admin_delete_category(
    category_id: UUIDPath,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """409 while any product, active or not, is in the category."""
    await shop_service.delete_category(category_id)
    return {"success": True, "message": "Category deleted"}


# ========================================
# COLLECTIONS (admin)
# ========================================

@router.get("/admin/collections", response_model=AdminProductCollectionListResponse)
async def admin_list_collections(
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    return {"success": True, "collections": await shop_service.list_collections()}


@router.post("/admin/collections", response_model=AdminProductCollectionResponse)
async def admin_create_collection(
    payload: ProductCollectionCreate,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """A flash deal needs `ends_at` and `discount_percent`. Add products with PUT .../{id}/items."""
    collection = await shop_service.create_collection(payload.model_dump(exclude_none=True))
    return {"success": True, "collection": collection}


@router.put("/admin/collections/reorder", response_model=AdminProductCollectionListResponse)
async def admin_reorder_collections(
    payload: ReorderRequest,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """Send the full ordered set as `{orders: [{id, sort_order}]}`."""
    await shop_service.reorder("product_collections", [o.model_dump() for o in payload.orders])
    return {"success": True, "collections": await shop_service.list_collections()}


@router.put("/admin/collections/{collection_id}", response_model=AdminProductCollectionResponse)
async def admin_update_collection(
    collection_id: UUIDPath,
    payload: ProductCollectionUpdate,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """
    Partial update. `null` clears subtitle, image_url, starts_at, ends_at
    or discount_percent, except that a flash deal must keep an end and a discount.
    """
    collection = await shop_service.update_collection(collection_id, payload.model_dump(exclude_unset=True))
    return {"success": True, "collection": collection}


@router.put("/admin/collections/{collection_id}/items", response_model=AdminProductCollectionResponse)
async def admin_set_collection_items(
    collection_id: UUIDPath,
    payload: CollectionItemsUpdate,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    """Replaces the collection's products with `product_ids`, in that order (add, remove and reorder)."""
    collection = await shop_service.set_collection_items(collection_id, payload.product_ids)
    return {"success": True, "collection": collection}


@router.delete("/admin/collections/{collection_id}", response_model=ShopDeleteResponse)
async def admin_delete_collection(
    collection_id: UUIDPath,
    current_user: TokenData = Depends(require_admin),
    shop_service: ShopService = Depends(get_shop_service),
):
    await shop_service.delete_collection(collection_id)
    return {"success": True, "message": "Collection deleted"}
