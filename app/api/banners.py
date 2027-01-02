"""
Banner API Endpoints

Public endpoints:
    GET  /banners               — Active, in-window banners for one placement (home by default)

Admin endpoints (require_admin):
    GET    /banners/admin/all   — List all banners (including inactive)
    POST   /banners             — Create banner
    PUT    /banners/reorder     — Bulk-update sort order
    PUT    /banners/{banner_id} — Update banner
    DELETE /banners/{banner_id} — Soft-delete banner (hard=true to purge)

IMPORTANT: Static path segments (/admin, /reorder) MUST be defined before the
catch-all /{banner_id} routes to avoid incorrect route matching.
"""
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from supabase import Client

from app.core.client_app import client_app_from_request
from app.core.database import get_db_client
from app.core.validators import UUIDPath, BannerPlacement, BannerPlacementFilter
from app.core.auth import require_admin, get_optional_user, TokenData
from app.services.banner_service import BannerService
from app.services.product_service import audience_for
from app.schemas.request.banner import BannerCreate, BannerUpdate, BannerReorder
from app.schemas.response.banner import (
    BannerListResponse,
    BannerOperationResponse,
    BannerDeleteResponse,
)

router = APIRouter(prefix="/banners", tags=["banners"])


# ========================================
# DEPENDENCY INJECTION
# ========================================

def get_banner_service(db: Client = Depends(get_db_client)) -> BannerService:
    """Dependency injection for BannerService."""
    return BannerService(db_client=db)


# ========================================
# PUBLIC ENDPOINTS
# ========================================

@router.get("", response_model=BannerListResponse)
async def list_banners(
    request: Request,
    placement: BannerPlacement = Query("home", description="The screen: home, shop, vendor_home or buyer_home"),
    current_user: Optional[TokenData] = Depends(get_optional_user),
    banner_service: BannerService = Depends(get_banner_service),
):
    """
    List active carousel banners for one placement.

    **Public endpoint** — no auth required (the home screen loads this for
    anonymous users). Returns only active banners currently within their
    schedule window and meant for the caller: their audience (everyone, retail
    or B2B) and their client (the `X-Client-App` header). Ordered by
    `sort_order` ascending. The native apps get a banner's phone image as its
    `image_url`; the website gets both.
    """
    banners = await banner_service.list_banners(
        placement=placement,
        audience=audience_for(current_user.user_role if current_user else None),
        client_app=client_app_from_request(request),
    )
    return {"success": True, "banners": banners, "count": len(banners)}


# ========================================
# ADMIN ENDPOINTS (static paths before catch-all)
# ========================================

@router.get("/admin/all", response_model=BannerListResponse)
async def admin_list_all_banners(
    placement: BannerPlacementFilter = Query(None, description="Only banners for this placement"),
    current_user: TokenData = Depends(require_admin),
    banner_service: BannerService = Depends(get_banner_service),
):
    """
    List ALL banners including inactive ones.

    **Admin only** — for the banner management panel.
    """
    banners = await banner_service.list_banners(include_inactive=True, placement=placement)
    return {"success": True, "banners": banners, "count": len(banners)}


@router.post("", response_model=BannerOperationResponse)
async def create_banner(
    payload: BannerCreate,
    current_user: TokenData = Depends(require_admin),
    banner_service: BannerService = Depends(get_banner_service),
):
    """
    Create a new carousel banner.

    **Admin only.** `image_url` should come from the
    `/upload/cloudinary-banner-image` endpoint.
    """
    banner = await banner_service.create_banner(payload.model_dump(exclude_none=True))
    return {"success": True, "message": "Banner created successfully", "banner": banner}


@router.put("/reorder", response_model=BannerListResponse)
async def reorder_banners(
    payload: BannerReorder,
    current_user: TokenData = Depends(require_admin),
    banner_service: BannerService = Depends(get_banner_service),
):
    """
    Bulk-update the display order of banners.

    **Admin only.** Send the full ordered set as `{ orders: [{id, sort_order}] }`.
    """
    banners = await banner_service.reorder_banners(
        [item.model_dump() for item in payload.orders]
    )
    return {"success": True, "banners": banners, "count": len(banners)}


# ========================================
# CATCH-ALL PARAMETRIC ROUTES (must be last)
# ========================================

@router.put("/{banner_id}", response_model=BannerOperationResponse)
async def update_banner(
    banner_id: UUIDPath,
    payload: BannerUpdate,
    current_user: TokenData = Depends(require_admin),
    banner_service: BannerService = Depends(get_banner_service),
):
    """
    Update an existing banner.

    **Admin only.** Only the fields present in the body are updated; a field
    sent as `null` is cleared, and one sent as `""` is treated as untouched.
    """
    banner = await banner_service.update_banner(
        banner_id, payload.model_dump(exclude_unset=True)
    )
    return {"success": True, "message": "Banner updated successfully", "banner": banner}


@router.delete("/{banner_id}", response_model=BannerDeleteResponse)
async def delete_banner(
    banner_id: UUIDPath,
    hard: bool = Query(False, description="If true, permanently delete instead of soft-delete"),
    current_user: TokenData = Depends(require_admin),
    banner_service: BannerService = Depends(get_banner_service),
):
    """
    Delete a banner.

    **Admin only.** Default is a soft-delete (`is_active = false`); `hard=true`
    removes the row permanently.
    """
    result = await banner_service.delete_banner(banner_id, hard_delete=hard)
    return {"success": True, "message": result["message"], "banner_id": result["banner_id"]}
