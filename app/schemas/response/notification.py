"""Response schemas for notification campaigns (admin) and the in-app inbox (customer)."""
from typing import Any, Dict, List, Optional

from pydantic import BaseModel


# ---------- customer inbox ----------

class InboxItem(BaseModel):
    id: str
    kind: str                     # 'marketing' | 'transactional'
    type: str                     # 'campaign', 'booking_confirmed', ...
    title: str
    body: str
    image_url: Optional[str] = None
    action: Dict[str, Any]        # {type, id?, url?} - where a tap goes
    read_at: Optional[str] = None
    opened_at: Optional[str] = None
    created_at: str


class InboxListResponse(BaseModel):
    success: bool = True
    items: List[InboxItem]
    unread_count: int
    next_before: Optional[str] = None   # pass as ?before= for the next page; null = no more


class UnreadCountResponse(BaseModel):
    success: bool = True
    unread_count: int


class InboxAckResponse(BaseModel):
    success: bool = True
    updated: int


class NotificationPreferencesResponse(BaseModel):
    success: bool = True
    marketing_push_opt_in: bool


# ---------- admin campaigns ----------

class AudienceStatsResponse(BaseModel):
    success: bool = True
    matched: int      # inbox rows a send would write
    reachable: int    # of those, with a customer-app phone and not opted out


class CampaignResponse(BaseModel):
    success: bool = True
    message: Optional[str] = None
    campaign: dict


class CampaignListResponse(BaseModel):
    success: bool = True
    campaigns: List[dict]
    total: int
    page: int
    page_size: int


class CampaignDeleteResponse(BaseModel):
    success: bool = True
    message: str
    campaign_id: str


class CampaignTestSendResponse(BaseModel):
    success: bool = True
    message: str
    devices: int      # phones Expo accepted the test push for
