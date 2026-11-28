"""
Push notification endpoints.

Devices (any signed-in user):
    POST   /notifications/devices                 register this phone's Expo push token
    DELETE /notifications/devices                 remove it (on sign-out)

Inbox + preferences (signed-in user, own rows only):
    GET    /notifications/inbox                   newest first, ?before= cursor
    GET    /notifications/inbox/unread-count
    POST   /notifications/inbox/read-all
    POST   /notifications/inbox/{inbox_id}/read
    POST   /notifications/inbox/{inbox_id}/opened tapped (push or list); counts once
    GET    /notifications/preferences
    PUT    /notifications/preferences             marketing_push_opt_in

Campaigns (admin + `push_notifications` feature flag, else 404):
    POST   /notifications/admin/audience/preview  matched / reachable counts for filters
    GET    /notifications/admin/campaigns         paginated, newest first
    POST   /notifications/admin/campaigns         create draft
    GET    /notifications/admin/campaigns/{id}
    PUT    /notifications/admin/campaigns/{id}    edit draft/scheduled
    DELETE /notifications/admin/campaigns/{id}    drafts only
    POST   /notifications/admin/campaigns/{id}/send        send now (push runs after the response)
    POST   /notifications/admin/campaigns/{id}/schedule
    POST   /notifications/admin/campaigns/{id}/unschedule  back to draft
    POST   /notifications/admin/campaigns/{id}/test        push to one account's phones

Static segments (unread-count, read-all, admin/...) are declared before the
/{id} routes. See docs/NOTIFICATIONS_FEATURE_PLAN.md.
"""
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from supabase import Client

from app.core.auth import RequireFeature, TokenData, get_current_user
from app.core.database import get_db_client
from app.core.validators import UUIDPath
from app.schemas.request.notification import (
    AudiencePreview,
    CampaignCreate,
    CampaignSchedule,
    CampaignTestSend,
    CampaignUpdate,
    DeviceRegister,
    DeviceUnregister,
    NotificationPreferencesUpdate,
)
from app.schemas.response.notification import (
    AudienceStatsResponse,
    CampaignDeleteResponse,
    CampaignListResponse,
    CampaignResponse,
    CampaignTestSendResponse,
    InboxAckResponse,
    InboxListResponse,
    NotificationPreferencesResponse,
    UnreadCountResponse,
)
from app.services.notification_service import NotificationService
from app.services.push_service import PushService

router = APIRouter(prefix="/notifications", tags=["notifications"])

# Campaign management is a gated feature (docs/FEATURE_FLAGS.md): admin role AND the
# push_notifications entitlement, else 404. Customer-facing routes are not gated.
require_push = RequireFeature("push_notifications")

CampaignStatus = Literal["draft", "scheduled", "sending", "sent", "failed"]


def get_push_service(db: Client = Depends(get_db_client)) -> PushService:
    return PushService(db_client=db)


def get_notification_service(db: Client = Depends(get_db_client)) -> NotificationService:
    return NotificationService(db_client=db)


# ========================================
# DEVICES
# ========================================

@router.post("/devices")
async def register_device(
    body: DeviceRegister,
    current_user: TokenData = Depends(get_current_user),
    push_service: PushService = Depends(get_push_service),
):
    """Register (or move to the signed-in user) a phone's push token."""
    await push_service.register_device(
        user_id=current_user.user_id,
        expo_push_token=body.expo_push_token,
        platform=body.platform,
        app=body.app,
        device_id=body.device_id,
    )
    return {"success": True, "message": "Device registered"}


@router.delete("/devices")
async def unregister_device(
    body: DeviceUnregister,
    current_user: TokenData = Depends(get_current_user),
    push_service: PushService = Depends(get_push_service),
):
    """Remove a push token for the signed-in user (call before signing out)."""
    await push_service.unregister_device(current_user.user_id, body.expo_push_token)
    return {"success": True, "message": "Device removed"}


# ========================================
# INBOX
# ========================================

@router.get("/inbox", response_model=InboxListResponse)
async def list_inbox(
    limit: int = Query(20, ge=1, le=50),
    before: Optional[datetime] = Query(None, description="next_before from the previous page"),
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    """The signed-in user's notifications, newest first, with the unread count."""
    items, next_before = await service.list_inbox(
        current_user.user_id, limit, before.isoformat() if before else None
    )
    unread = await service.unread_count(current_user.user_id)
    return {"success": True, "items": items, "unread_count": unread, "next_before": next_before}


@router.get("/inbox/unread-count", response_model=UnreadCountResponse)
async def unread_count(
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    """For the bell badge."""
    return {"success": True, "unread_count": await service.unread_count(current_user.user_id)}


@router.post("/inbox/read-all", response_model=InboxAckResponse)
async def mark_all_read(
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    return {"success": True, "updated": await service.mark_all_read(current_user.user_id)}


@router.post("/inbox/{inbox_id}/read", response_model=InboxAckResponse)
async def mark_read(
    inbox_id: UUIDPath,
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    """Idempotent; `updated` is 0 if it was already read or isn't yours."""
    return {"success": True, "updated": await service.mark_read(current_user.user_id, inbox_id)}


@router.post("/inbox/{inbox_id}/opened", response_model=InboxAckResponse)
async def mark_opened(
    inbox_id: UUIDPath,
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    """Call when the user taps the push or the inbox row. Also marks it read; counts once."""
    return {"success": True, "updated": await service.mark_opened(current_user.user_id, inbox_id)}


# ========================================
# PREFERENCES
# ========================================

@router.get("/preferences", response_model=NotificationPreferencesResponse)
async def get_preferences(
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    opt_in = await service.get_marketing_opt_in(current_user.user_id)
    return {"success": True, "marketing_push_opt_in": opt_in}


@router.put("/preferences", response_model=NotificationPreferencesResponse)
async def update_preferences(
    body: NotificationPreferencesUpdate,
    current_user: TokenData = Depends(get_current_user),
    service: NotificationService = Depends(get_notification_service),
):
    """The "Offers & promotions" switch. Booking/order notifications are unaffected."""
    opt_in = await service.set_marketing_opt_in(current_user.user_id, body.marketing_push_opt_in)
    return {"success": True, "marketing_push_opt_in": opt_in}


# ========================================
# ADMIN: CAMPAIGNS
# ========================================

@router.post("/admin/audience/preview", response_model=AudienceStatsResponse)
async def preview_audience(
    body: AudiencePreview,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    """How many customers match these filters, and how many of them a push would reach."""
    stats = await service.audience_stats(body.filters.to_sql())
    return {"success": True, **stats}


@router.get("/admin/campaigns", response_model=CampaignListResponse)
async def list_campaigns(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: Optional[CampaignStatus] = Query(None),
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    campaigns, total = await service.list_campaigns(page, page_size, status)
    return {"success": True, "campaigns": campaigns, "total": total, "page": page, "page_size": page_size}


@router.post("/admin/campaigns", response_model=CampaignResponse, status_code=201)
async def create_campaign(
    body: CampaignCreate,
    admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    payload = {
        "title": body.title,
        "body": body.body,
        "image_url": body.image_url,
        "action": body.action.model_dump(mode="json"),
        "filters": body.filters.to_sql(),
    }
    campaign = await service.create_campaign(payload, admin.user_id)
    return {"success": True, "message": "Draft created", "campaign": campaign}


@router.get("/admin/campaigns/{campaign_id}", response_model=CampaignResponse)
async def get_campaign(
    campaign_id: UUIDPath,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    return {"success": True, "campaign": await service.get_campaign(campaign_id)}


@router.put("/admin/campaigns/{campaign_id}", response_model=CampaignResponse)
async def update_campaign(
    campaign_id: UUIDPath,
    body: CampaignUpdate,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    campaign = await service.update_campaign(campaign_id, body.changes())
    return {"success": True, "message": "Campaign updated", "campaign": campaign}


@router.delete("/admin/campaigns/{campaign_id}", response_model=CampaignDeleteResponse)
async def delete_campaign(
    campaign_id: UUIDPath,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    await service.delete_campaign(campaign_id)
    return {"success": True, "message": "Draft deleted", "campaign_id": campaign_id}


@router.post("/admin/campaigns/{campaign_id}/send", response_model=CampaignResponse, status_code=202)
async def send_campaign(
    campaign_id: UUIDPath,
    background_tasks: BackgroundTasks,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    """
    Send now. Returns 202 with status 'sending' once the campaign is claimed;
    the inbox rows and pushes are written after the response. Poll the
    campaign for 'sent' / 'failed' and the counts.
    """
    campaign = await service.claim_for_send(campaign_id)
    background_tasks.add_task(service.run_send, campaign)
    return {"success": True, "message": "Sending", "campaign": campaign}


@router.post("/admin/campaigns/{campaign_id}/schedule", response_model=CampaignResponse)
async def schedule_campaign(
    campaign_id: UUIDPath,
    body: CampaignSchedule,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    campaign = await service.schedule_campaign(campaign_id, body.scheduled_at)
    return {"success": True, "message": "Campaign scheduled", "campaign": campaign}


@router.post("/admin/campaigns/{campaign_id}/unschedule", response_model=CampaignResponse)
async def unschedule_campaign(
    campaign_id: UUIDPath,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    campaign = await service.unschedule_campaign(campaign_id)
    return {"success": True, "message": "Campaign moved back to draft", "campaign": campaign}


@router.post("/admin/campaigns/{campaign_id}/test", response_model=CampaignTestSendResponse)
async def test_send_campaign(
    campaign_id: UUIDPath,
    body: CampaignTestSend,
    _admin: TokenData = Depends(require_push),
    service: NotificationService = Depends(get_notification_service),
):
    """Push this campaign to one account's customer-app phones. Writes no inbox row."""
    devices = await service.test_send(campaign_id, body.email)
    return {"success": True, "message": f"Test sent to {devices} device(s)", "devices": devices}
