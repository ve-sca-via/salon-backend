"""Request Pydantic schemas for the home page's service tiles."""
from typing import Annotated, List, Optional

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from app.schemas.domain import BusinessType
from .base import PartialUpdateModel

TileName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]
# Stored as plain strings; repeated types are dropped.
TileBusinessTypes = Annotated[
    List[BusinessType],
    Field(min_length=1, description="The tile opens salons of these types"),
    AfterValidator(lambda types: list(dict.fromkeys(t.value for t in types))),
]


class ServiceTileCreate(BaseModel):
    name: TileName
    business_types: TileBusinessTypes
    image_url: Optional[str] = Field(None, max_length=1000, description="From an /upload endpoint")
    is_active: bool = True


class ServiceTileUpdate(PartialUpdateModel):
    name: Optional[TileName] = None
    business_types: Optional[TileBusinessTypes] = None
    image_url: Optional[str] = Field(None, max_length=1000)
    is_active: Optional[bool] = None
