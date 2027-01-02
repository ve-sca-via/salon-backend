"""
Request Pydantic schemas for Banner endpoints.
Validation for the admin-managed home-screen carousel banners.
"""
from datetime import datetime
from typing import Annotated, List, Optional

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from app.core.validators import Audience, BannerChannel, BannerPlacement, UUIDStr
from .base import PartialUpdateModel
from .shop import _utc


# The clients that have each placement on a screen.
PLACEMENT_CHANNELS = {
    "home": ["web", "customer-app"],
    "shop": ["web", "customer-app", "partner-app"],
    "vendor_home": ["web", "partner-app"],
    "buyer_home": ["partner-app"],
}
# Used when a new banner names no channels. Shop banners reach the Partner app only when asked to.
DEFAULT_CHANNELS = {**PLACEMENT_CHANNELS, "shop": ["web", "customer-app"]}


def check_banner_rules(
    placement: str,
    channels: List[str],
    starts_at: Optional[datetime],
    ends_at: Optional[datetime],
) -> None:
    """Also run by BannerService on the merged row, so an edit can't break the rules either."""
    unsupported = [c for c in channels if c not in PLACEMENT_CHANNELS[placement]]
    if unsupported:
        raise ValueError(f"A {placement} banner can't show on: {', '.join(unsupported)}")
    if starts_at and ends_at and _utc(ends_at) <= _utc(starts_at):
        raise ValueError("ends_at must be after starts_at")


BannerChannels = Annotated[
    List[BannerChannel],
    Field(min_length=1, description="Which clients show it"),
    AfterValidator(lambda channels: list(dict.fromkeys(channels))),
]


class BannerCreate(BaseModel):
    """Schema for creating a new carousel banner."""
    title: Optional[str] = Field(None, max_length=200, description="Optional caption / alt text / admin label")
    image_url: str = Field(..., min_length=1, max_length=1000, description="Banner image URL (from the upload endpoint)")
    mobile_image_url: Optional[str] = Field(None, max_length=1000, description="Optional image for phones; image_url is used when missing")
    link_url: Optional[str] = Field(None, max_length=1000, description="Optional tap target (deep link or external URL)")
    sort_order: int = Field(default=0, ge=0, description="Ascending display order in the carousel")
    is_active: bool = Field(default=True, description="Whether the banner is shown in the app")
    starts_at: Optional[datetime] = Field(None, description="Optional schedule window start (UTC)")
    ends_at: Optional[datetime] = Field(None, description="Optional schedule window end (UTC)")
    placement: BannerPlacement = Field(default="home", description="The screen it shows on")
    channels: Optional[BannerChannels] = Field(None, description="Defaults by placement, without the Partner app for shop banners")
    audience: Audience = Field(default="all", description="Who sees it: everyone, retail customers or B2B buyers")

    @model_validator(mode="after")
    def validate_rules(self):
        if self.channels is None:
            self.channels = list(DEFAULT_CHANNELS[self.placement])
        check_banner_rules(self.placement, self.channels, self.starts_at, self.ends_at)
        return self


class BannerUpdate(PartialUpdateModel):
    """All fields optional. The rules are checked by BannerService against the stored row."""
    title: Optional[str] = Field(None, max_length=200)
    image_url: Optional[str] = Field(None, min_length=1, max_length=1000)
    mobile_image_url: Optional[str] = Field(None, max_length=1000)
    link_url: Optional[str] = Field(None, max_length=1000)
    sort_order: Optional[int] = Field(None, ge=0)
    is_active: Optional[bool] = None
    starts_at: Optional[datetime] = None
    ends_at: Optional[datetime] = None
    placement: Optional[BannerPlacement] = None
    channels: Optional[BannerChannels] = None
    audience: Optional[Audience] = None


class BannerOrderItem(BaseModel):
    """A single (id, sort_order) pair used by the bulk reorder endpoint."""
    id: UUIDStr = Field(..., description="Banner UUID")
    sort_order: int = Field(..., ge=0, description="New ascending position")


class BannerReorder(BaseModel):
    """Bulk reorder payload — the full ordered set of banners from the admin UI."""
    orders: List[BannerOrderItem] = Field(..., min_length=1, description="Banner id -> sort_order mapping")

    @field_validator("orders")
    @classmethod
    def validate_unique_ids(cls, v):
        ids = [item.id for item in v]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate banner ids in reorder payload")
        return v
