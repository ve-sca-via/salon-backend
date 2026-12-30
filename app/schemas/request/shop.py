"""
Request Pydantic schemas for the admin-managed shop: product categories and
product collections (rows and flash deals).
"""
from datetime import datetime, timezone
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.validators import Audience, UUIDStr
from .base import PartialUpdateModel

CollectionKind = Literal["row", "flash_deal"]


class ProductCategoryCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    image_url: Optional[str] = Field(None, max_length=1000, description="From an /upload endpoint")
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Name cannot be blank")
        return v.strip()


class ProductCategoryUpdate(PartialUpdateModel):
    """A new `name` renames the category on every product that uses it."""
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    image_url: Optional[str] = Field(None, max_length=1000)
    is_active: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: Optional[str]) -> Optional[str]:
        return v.strip() if v else v


class SortOrderItem(BaseModel):
    id: UUIDStr
    sort_order: int = Field(..., ge=0)


class ReorderRequest(BaseModel):
    """The full ordered set from the admin UI."""
    orders: List[SortOrderItem] = Field(..., min_length=1)

    @field_validator("orders")
    @classmethod
    def _unique_ids(cls, v):
        if len({item.id for item in v}) != len(v):
            raise ValueError("Duplicate ids in reorder payload")
        return v


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    # A form may send a naive time; stored values are aware. Comparing the two raises.
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def check_collection_rules(
    kind: Optional[str],
    starts_at: Optional[datetime],
    ends_at: Optional[datetime],
    discount_percent: Optional[float],
) -> None:
    """Also run by ShopService on the merged row, so an edit can't break the rules either."""
    if kind == "flash_deal" and ends_at is None:
        raise ValueError("A flash deal needs an end date and time (ends_at): it drives the countdown")
    if kind == "flash_deal" and discount_percent is None:
        raise ValueError("A flash deal needs a discount (discount_percent): it lowers the price while it runs")
    if starts_at and ends_at and _utc(ends_at) <= _utc(starts_at):
        raise ValueError("ends_at must be after starts_at")


class ProductCollectionCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=80)
    subtitle: Optional[str] = Field(None, max_length=160)
    kind: CollectionKind = "row"
    image_url: Optional[str] = Field(None, max_length=1000, description="Optional tile art")
    audience: Audience = "all"
    is_active: bool = True
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = Field(None, description="Required for a flash deal")
    discount_percent: Optional[float] = Field(
        None, ge=1, le=90,
        description="Required for a flash deal: % off the price the caller already pays while it runs",
    )

    @model_validator(mode="after")
    def _validate(self):
        check_collection_rules(self.kind, self.starts_at, self.ends_at, self.discount_percent)
        return self


class ProductCollectionUpdate(PartialUpdateModel):
    """Checked against the stored row as well: a flash deal can't lose its end or discount."""
    title: Optional[str] = Field(None, min_length=1, max_length=80)
    subtitle: Optional[str] = Field(None, max_length=160)
    kind: Optional[CollectionKind] = None
    image_url: Optional[str] = Field(None, max_length=1000)
    audience: Optional[Audience] = None
    is_active: Optional[bool] = None
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    discount_percent: Optional[float] = Field(None, ge=1, le=90)


class CollectionItemsUpdate(BaseModel):
    """The collection's products, in display order. Replaces the current list."""
    product_ids: List[UUIDStr] = Field(..., max_length=100)

    @field_validator("product_ids")
    @classmethod
    def _unique(cls, v):
        if len(set(v)) != len(v):
            raise ValueError("A product can only appear once in a collection")
        return v
