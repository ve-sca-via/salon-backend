"""Response Pydantic schemas for the home page's service tiles."""
from typing import List, Optional

from pydantic import BaseModel


class ServiceTile(BaseModel):
    id: str
    name: str
    image_url: Optional[str] = None
    business_types: List[str]
    salon_count: int


class ServiceTileListResponse(BaseModel):
    success: bool = True
    tiles: List[ServiceTile]


class AdminServiceTile(ServiceTile):
    sort_order: int
    is_active: bool


class AdminServiceTileListResponse(BaseModel):
    success: bool = True
    tiles: List[AdminServiceTile]


class AdminServiceTileResponse(BaseModel):
    success: bool = True
    tile: AdminServiceTile


class ServiceTileDeleteResponse(BaseModel):
    success: bool = True
    message: str
