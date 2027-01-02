"""
Service tile endpoints: the home page's "Our services" tiles.

Public:
    GET    /service-tiles               — Tiles to show, in order

Admin (require_admin):
    GET    /service-tiles/admin         — Every tile, hidden ones included
    POST   /service-tiles/admin         — Create a tile
    PUT    /service-tiles/admin/reorder — Bulk-update sort order
    PUT    /service-tiles/admin/{id}    — Update a tile
    DELETE /service-tiles/admin/{id}    — Delete a tile

/reorder is declared before /{id}.
"""
from fastapi import APIRouter, Depends
from supabase import Client

from app.core.auth import TokenData, require_admin
from app.core.database import get_db_client
from app.core.validators import UUIDPath
from app.schemas.request.service_tile import ServiceTileCreate, ServiceTileUpdate
from app.schemas.request.shop import ReorderRequest
from app.schemas.response.service_tile import (
    AdminServiceTileListResponse,
    AdminServiceTileResponse,
    ServiceTileDeleteResponse,
    ServiceTileListResponse,
)
from app.services.service_tile_service import ServiceTileService

router = APIRouter(prefix="/service-tiles", tags=["service-tiles"])


def get_service_tile_service(db: Client = Depends(get_db_client)) -> ServiceTileService:
    return ServiceTileService(db_client=db)


@router.get("", response_model=ServiceTileListResponse)
async def list_service_tiles(service: ServiceTileService = Depends(get_service_tile_service)):
    """
    The tiles to show, in order. **Public endpoint.**

    A tile opens `GET /salons/public?business_type=<its business_types, comma separated>`.
    Tiles without a public salon are left out. `image_url` can be null: show a
    built-in photo then.
    """
    return {"success": True, "tiles": await service.list_tiles()}


@router.get("/admin", response_model=AdminServiceTileListResponse)
async def admin_list_service_tiles(
    current_user: TokenData = Depends(require_admin),
    service: ServiceTileService = Depends(get_service_tile_service),
):
    return {"success": True, "tiles": await service.list_tiles(include_hidden=True)}


@router.post("/admin", response_model=AdminServiceTileResponse)
async def admin_create_service_tile(
    payload: ServiceTileCreate,
    current_user: TokenData = Depends(require_admin),
    service: ServiceTileService = Depends(get_service_tile_service),
):
    """New tiles are added at the end of the order."""
    return {"success": True, "tile": await service.create_tile(payload.model_dump(exclude_none=True))}


@router.put("/admin/reorder", response_model=AdminServiceTileListResponse)
async def admin_reorder_service_tiles(
    payload: ReorderRequest,
    current_user: TokenData = Depends(require_admin),
    service: ServiceTileService = Depends(get_service_tile_service),
):
    """Send the full ordered set as `{orders: [{id, sort_order}]}`."""
    await service.reorder([o.model_dump() for o in payload.orders])
    return {"success": True, "tiles": await service.list_tiles(include_hidden=True)}


@router.put("/admin/{tile_id}", response_model=AdminServiceTileResponse)
async def admin_update_service_tile(
    tile_id: UUIDPath,
    payload: ServiceTileUpdate,
    current_user: TokenData = Depends(require_admin),
    service: ServiceTileService = Depends(get_service_tile_service),
):
    """Partial update. `image_url: null` removes the photo."""
    return {"success": True, "tile": await service.update_tile(tile_id, payload.model_dump(exclude_unset=True))}


@router.delete("/admin/{tile_id}", response_model=ServiceTileDeleteResponse)
async def admin_delete_service_tile(
    tile_id: UUIDPath,
    current_user: TokenData = Depends(require_admin),
    service: ServiceTileService = Depends(get_service_tile_service),
):
    await service.delete_tile(tile_id)
    return {"success": True, "message": "Service tile deleted"}
