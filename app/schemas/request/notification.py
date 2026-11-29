"""Request schemas for push notifications: device registration, campaigns, inbox."""
import re
from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.core.validators import UUIDStr
from app.schemas.request.base import PartialUpdateModel
from app.services.push_service import is_valid_expo_token


class DeviceRegister(BaseModel):
    """A phone's Expo push token, sent by the mobile app after sign-in."""
    expo_push_token: str = Field(..., max_length=200, description="ExponentPushToken[...] from expo-notifications")
    platform: Literal["android", "ios"]
    app: Literal["partner-app", "customer-app"]
    device_id: Optional[str] = Field(None, max_length=200)

    @field_validator("expo_push_token")
    @classmethod
    def _valid_token(cls, value: str) -> str:
        if not is_valid_expo_token(value):
            raise ValueError("expo_push_token must look like ExponentPushToken[...]")
        return value


class DeviceUnregister(BaseModel):
    expo_push_token: str = Field(..., max_length=200)


# =====================================================
# Campaigns (admin)
# =====================================================

# Every type here must be routable by the customer app (src/services/notifications/
# notificationActions.ts). An app build ignores types it doesn't know (opens the inbox).
ActionType = Literal["home", "offers", "salon", "product", "booking", "order", "search", "url"]
_NEEDS_ID = {"salon", "product", "booking", "order"}
_INDIAN_MOBILE = re.compile(r"^[6-9]\d{9}$")


class NotificationAction(BaseModel):
    """Where a tap on the notification takes the user in the customer app."""
    type: ActionType = "home"
    id: Optional[UUIDStr] = Field(None, description="Target id for salon/product/booking/order")
    url: Optional[str] = Field(None, max_length=500, description="https URL, only for type=url")
    query: Optional[str] = Field(None, max_length=100, description="Search text, only for type=search")

    @model_validator(mode="after")
    def _shape(self):
        if self.type in _NEEDS_ID and not self.id:
            raise ValueError(f"action.id is required when action.type is '{self.type}'")
        if self.type == "url":
            if not self.url or not self.url.startswith("https://"):
                raise ValueError("action.url must be an https:// URL when action.type is 'url'")
        else:
            self.url = None
        if self.type == "search":
            self.query = (self.query or "").strip()
            if not self.query:
                raise ValueError("action.query is required when action.type is 'search'")
        else:
            self.query = None
        if self.type not in _NEEDS_ID:
            self.id = None
        return self


class AudienceFilters(BaseModel):
    """
    Who receives a campaign. Every field is optional and all set fields are
    ANDed; an empty filter means every active customer. Mirrors the keys read
    by the `notification_audience` SQL function.
    """
    cities: Optional[List[str]] = Field(None, max_length=50)
    genders: Optional[List[Literal["male", "female", "other"]]] = None
    age_min: Optional[int] = Field(None, ge=13, le=120)
    age_max: Optional[int] = Field(None, ge=13, le=120)
    signed_up_after: Optional[date] = None
    signed_up_before: Optional[date] = None
    booking_activity: Optional[Literal["any", "never_booked", "has_booked"]] = None
    inactive_days: Optional[int] = Field(
        None, ge=1, le=3650,
        description="Last booking older than N days (customers who never booked don't match)",
    )
    booked_salon_ids: Optional[List[UUIDStr]] = Field(None, max_length=200)
    booked_category_ids: Optional[List[UUIDStr]] = Field(None, max_length=200)
    favorited_salon_ids: Optional[List[UUIDStr]] = Field(None, max_length=200)
    has_cart_items: Optional[bool] = None
    has_product_orders: Optional[bool] = None
    user_ids: Optional[List[UUIDStr]] = Field(None, max_length=1000)
    emails: Optional[List[EmailStr]] = Field(None, max_length=1000)
    phones: Optional[List[str]] = Field(None, max_length=1000, description="10-digit Indian mobiles or +91...")

    @field_validator(
        "cities", "genders", "booked_salon_ids", "booked_category_ids",
        "favorited_salon_ids", "user_ids", "emails", "phones",
        mode="after",
    )
    @classmethod
    def _empty_list_is_no_filter(cls, value):
        if value is None:
            return None
        cleaned = [v.strip() if isinstance(v, str) else v for v in value]
        cleaned = [v for v in cleaned if v != ""]
        return cleaned or None

    @field_validator("phones", mode="after")
    @classmethod
    def _normalise_phones(cls, value):
        if not value:
            return value
        out = []
        for raw in value:
            digits = re.sub(r"[\s\-()]", "", raw)
            if digits.startswith("+91"):
                digits = digits[3:]
            elif digits.startswith("91") and len(digits) == 12:
                digits = digits[2:]
            elif digits.startswith("0") and len(digits) == 11:
                digits = digits[1:]
            if not _INDIAN_MOBILE.match(digits):
                raise ValueError(f"'{raw}' is not a valid Indian mobile number")
            out.append(f"+91{digits}")
        return out

    @field_validator("has_cart_items", "has_product_orders", mode="after")
    @classmethod
    def _false_is_no_filter(cls, value):
        # "false" can't mean "has none" in SQL (it means "don't filter"), so
        # drop it rather than store a misleading key.
        return True if value else None

    @model_validator(mode="after")
    def _ranges(self):
        if self.age_min is not None and self.age_max is not None and self.age_min > self.age_max:
            raise ValueError("age_min must be <= age_max")
        if (self.signed_up_after and self.signed_up_before
                and self.signed_up_after > self.signed_up_before):
            raise ValueError("signed_up_after must be on or before signed_up_before")
        if self.booking_activity == "never_booked" and (
            self.inactive_days or self.booked_salon_ids or self.booked_category_ids
        ):
            raise ValueError("never_booked can't be combined with booking-based filters")
        if self.booking_activity == "any":
            self.booking_activity = None
        return self

    def to_sql(self) -> Dict[str, Any]:
        """The jsonb stored on the campaign: only set keys, JSON-native values."""
        return self.model_dump(mode="json", exclude_none=True)


def _check_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


def _check_image(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not value.startswith("https://"):
        raise ValueError("image_url must be an https:// URL")
    return value


class CampaignCreate(BaseModel):
    """A new draft campaign. `{first_name}` and `{city}` are personalised per user."""
    title: str = Field(..., min_length=1, max_length=65)
    body: str = Field(..., min_length=1, max_length=240)
    image_url: Optional[str] = Field(None, max_length=500)
    action: NotificationAction = Field(default_factory=NotificationAction)
    filters: AudienceFilters = Field(default_factory=AudienceFilters)

    @field_validator("title", "body")
    @classmethod
    def _text(cls, value: str) -> str:
        return _check_text(value)

    @field_validator("image_url", mode="before")
    @classmethod
    def _blank_image(cls, value):
        return None if isinstance(value, str) and value.strip() == "" else value

    @field_validator("image_url")
    @classmethod
    def _image(cls, value: Optional[str]) -> Optional[str]:
        return _check_image(value)


class CampaignUpdate(PartialUpdateModel):
    """
    Edit a draft or scheduled campaign (docs/PARTIAL_UPDATES.md).
    Omitted or blank = untouched; `image_url: null` removes the image.
    title/body/action/filters can't be cleared, so a null there is ignored.
    """
    title: Optional[str] = Field(None, min_length=1, max_length=65)
    body: Optional[str] = Field(None, min_length=1, max_length=240)
    image_url: Optional[str] = Field(None, max_length=500, description="null removes the image; blank leaves it")
    action: Optional[NotificationAction] = None
    filters: Optional[AudienceFilters] = None

    @field_validator("title", "body")
    @classmethod
    def _text(cls, value: Optional[str]) -> Optional[str]:
        return _check_text(value)

    @field_validator("image_url")
    @classmethod
    def _image(cls, value: Optional[str]) -> Optional[str]:
        return _check_image(value)

    def changes(self) -> Dict[str, Any]:
        """Columns to write: only keys the caller sent (blanks were dropped before validation)."""
        out: Dict[str, Any] = {}
        for name, value in self.model_dump(exclude_unset=True).items():
            if name == "image_url":
                out[name] = value                       # null clears
            elif value is None:
                continue                                # NOT NULL columns: null = untouched
            elif name == "action":
                out[name] = self.action.model_dump(mode="json")
            elif name == "filters":
                out[name] = self.filters.to_sql()
            else:
                out[name] = value
        return out


class CampaignSchedule(BaseModel):
    scheduled_at: datetime = Field(..., description="Timezone-aware; must be in the future and outside quiet hours")

    @field_validator("scheduled_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("scheduled_at must include a timezone offset (e.g. +05:30)")
        return value


class AudiencePreview(BaseModel):
    filters: AudienceFilters = Field(default_factory=AudienceFilters)


class CampaignTestSend(BaseModel):
    """Push the campaign (personalised for this account) to one account's phones. No inbox row."""
    email: EmailStr


# =====================================================
# Inbox / preferences (customer)
# =====================================================

class NotificationPreferencesUpdate(BaseModel):
    marketing_push_opt_in: bool
