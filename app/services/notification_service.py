"""
Notification Service - campaigns (admin) and the in-app inbox (customer).

Send flow for a campaign (docs/NOTIFICATIONS_FEATURE_PLAN.md):
  1. claim     draft/scheduled -> sending in ONE conditional UPDATE, so a
               double-click or two server instances can't send it twice
  2. enqueue   SQL writes one personalised inbox row per audience member
  3. push      page through recipients with a customer-app phone (opt-outs and
               the daily marketing cap are filtered in SQL), push via Expo,
               stamp pushed_at on the inbox rows Expo accepted
  4. finish    status sent (or failed + last_error), counts recorded

The inbox row is written even when no push goes out, so a user with push off
still sees the notification in the app.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import status as http_status

from app.core.config import settings
from app.core.database import db_exec
from app.core.exceptions import AppException, BusinessRuleError, NotFoundError
from app.services.push_service import PushService, build_message

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))
CUSTOMER_APP = "customer-app"
MARKETING_CHANNEL = "offers"          # Android channel the customer app creates
TRANSACTIONAL_CHANNEL = "bookings"
PUSH_PAGE_SIZE = 300                  # inbox rows per page (x phones stays under PostgREST's 1000)
EDITABLE = ("draft", "scheduled")


class CampaignStateError(AppException):
    """The campaign is in a status that doesn't allow this action."""
    def __init__(self, detail: str):
        super().__init__(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=detail,
            error_code="CAMPAIGN_STATE",
        )


def in_quiet_hours(moment: datetime) -> bool:
    """Whether `moment` falls in the IST marketing quiet hours (default 22:00-08:00)."""
    hour = moment.astimezone(IST).hour
    start, end = settings.NOTIFICATION_QUIET_HOURS_START, settings.NOTIFICATION_QUIET_HOURS_END
    if start == end:
        return False
    if start > end:                       # window crosses midnight
        return hour >= start or hour < end
    return start <= hour < end


def _quiet_hours_message() -> str:
    return (
        f"Marketing notifications can't go out between "
        f"{settings.NOTIFICATION_QUIET_HOURS_START:02d}:00 and "
        f"{settings.NOTIFICATION_QUIET_HOURS_END:02d}:00 IST. Schedule it for later."
    )


def render_text(text: str, full_name: Optional[str], city: Optional[str]) -> str:
    """Python twin of SQL render_notification_text (used for test sends)."""
    first = ((full_name or "").strip().split(" ") or [""])[0] or "there"
    place = (city or "").strip() or "your city"
    return text.replace("{first_name}", first).replace("{city}", place)


def _push_data(inbox_id: Optional[str], campaign_id: Optional[str], action: Dict[str, Any], type_: str) -> Dict[str, Any]:
    """The `data` payload the app reads on tap."""
    return {"type": type_, "inbox_id": inbox_id, "campaign_id": campaign_id, "action": action}


class NotificationService:
    def __init__(self, db_client):
        self.db = db_client
        self.push = PushService(db_client)

    # =====================================================
    # Campaigns: read
    # =====================================================

    async def list_campaigns(self, page: int, page_size: int, status: Optional[str] = None) -> Tuple[List[dict], int]:
        start = (page - 1) * page_size
        query = self.db.table("notification_campaigns").select("*", count="exact")
        if status:
            query = query.eq("status", status)
        response = await db_exec(
            # postgrest-py 0.13 sends Range: start-(end-1), so `end` is exclusive here;
            # `start + page_size - 1` returned one campaign short per page.
            query.order("created_at", desc=True).range(start, start + page_size)
        )
        return response.data or [], response.count or 0

    async def get_campaign(self, campaign_id: str) -> dict:
        response = await db_exec(
            self.db.table("notification_campaigns").select("*").eq("id", campaign_id).limit(1)
        )
        if not response.data:
            raise NotFoundError("Notification campaign", campaign_id)
        return response.data[0]

    async def audience_stats(self, filters: Dict[str, Any]) -> Dict[str, int]:
        response = await db_exec(self.db.rpc("notification_audience_stats", {"p_filters": filters}))
        data = response.data or {}
        if isinstance(data, list):           # PostgREST may wrap a scalar jsonb
            data = data[0] if data else {}
        return {"matched": int(data.get("matched") or 0), "reachable": int(data.get("reachable") or 0)}

    # =====================================================
    # Campaigns: write
    # =====================================================

    async def create_campaign(self, payload: Dict[str, Any], created_by: str) -> dict:
        row = {**payload, "status": "draft", "created_by": created_by}
        response = await db_exec(self.db.table("notification_campaigns").insert(row))
        return response.data[0]

    async def _conditional_update(self, campaign_id: str, changes: Dict[str, Any], allowed: Tuple[str, ...], verb: str) -> dict:
        """UPDATE ... WHERE status IN allowed. Raises 404 / 409 when nothing matched."""
        response = await db_exec(
            self.db.table("notification_campaigns")
            .update(changes)
            .eq("id", campaign_id)
            .in_("status", list(allowed))
        )
        if response.data:
            return response.data[0]
        current = await self.get_campaign(campaign_id)   # raises 404 if missing
        raise CampaignStateError(f"Can't {verb} a campaign that is '{current['status']}'")

    async def update_campaign(self, campaign_id: str, changes: Dict[str, Any]) -> dict:
        if not changes:
            return await self.get_campaign(campaign_id)
        return await self._conditional_update(campaign_id, changes, EDITABLE, "edit")

    async def delete_campaign(self, campaign_id: str) -> None:
        response = await db_exec(
            self.db.table("notification_campaigns")
            .delete()
            .eq("id", campaign_id)
            .eq("status", "draft")
        )
        if response.data:
            return
        current = await self.get_campaign(campaign_id)
        raise CampaignStateError(
            f"Only drafts can be deleted; this campaign is '{current['status']}'"
            + (" (unschedule it first)" if current["status"] == "scheduled" else "")
        )

    async def schedule_campaign(self, campaign_id: str, scheduled_at: datetime) -> dict:
        now = datetime.now(timezone.utc)
        if scheduled_at <= now + timedelta(minutes=1):
            raise BusinessRuleError("scheduled_at must be at least a minute in the future")
        if scheduled_at > now + timedelta(days=90):
            raise BusinessRuleError("scheduled_at can be at most 90 days ahead")
        if in_quiet_hours(scheduled_at):
            raise BusinessRuleError(_quiet_hours_message())
        return await self._conditional_update(
            campaign_id,
            {"status": "scheduled", "scheduled_at": scheduled_at.astimezone(timezone.utc).isoformat()},
            EDITABLE,
            "schedule",
        )

    async def unschedule_campaign(self, campaign_id: str) -> dict:
        return await self._conditional_update(
            campaign_id, {"status": "draft", "scheduled_at": None}, ("scheduled",), "unschedule"
        )

    # =====================================================
    # Sending
    # =====================================================

    async def claim_for_send(self, campaign_id: str) -> dict:
        """Send-now step 1: atomically move draft/scheduled -> sending."""
        if in_quiet_hours(datetime.now(timezone.utc)):
            raise BusinessRuleError(_quiet_hours_message())
        return await self._conditional_update(
            campaign_id,
            {"status": "sending", "sending_started_at": datetime.now(timezone.utc).isoformat(), "last_error": None},
            EDITABLE,
            "send",
        )

    async def claim_due_campaigns(self) -> List[dict]:
        """Scheduler step 1: claim every scheduled campaign whose time has come."""
        now = datetime.now(timezone.utc).isoformat()
        response = await db_exec(
            self.db.table("notification_campaigns")
            .update({"status": "sending", "sending_started_at": now, "last_error": None})
            .eq("status", "scheduled")
            .lte("scheduled_at", now)
        )
        return response.data or []

    async def run_send(self, campaign: dict) -> dict:
        """
        Steps 2-4 for a claimed campaign. Never raises: a failure is recorded on
        the campaign as status 'failed' + last_error. Returns the final counts.
        """
        campaign_id = campaign["id"]
        pushed = failed = targeted = 0
        try:
            enqueue = await db_exec(self.db.rpc("enqueue_notification_campaign", {"p_campaign_id": campaign_id}))
            targeted = int(enqueue.data or 0)

            action = campaign.get("action") or {"type": "home"}
            after: Optional[str] = None
            while True:
                page = await db_exec(self.db.rpc("notification_campaign_push_targets", {
                    "p_campaign_id": campaign_id,
                    "p_after": after,
                    "p_limit": PUSH_PAGE_SIZE,
                    "p_daily_cap": settings.NOTIFICATION_DAILY_MARKETING_CAP,
                }))
                rows = page.data or []
                if not rows:
                    break
                after = max(row["inbox_id"] for row in rows)

                with_token = [r for r in rows if r.get("expo_push_token")]
                if not with_token:
                    continue
                messages = [
                    build_message(
                        r["expo_push_token"], r["title"], r["body"],
                        _push_data(r["inbox_id"], campaign_id, action, "campaign"),
                        MARKETING_CHANNEL,
                        campaign.get("image_url"),
                    )
                    for r in with_token
                ]
                results = await self.push.send_messages(messages)
                accepted_ids = sorted({r["inbox_id"] for r, ok in zip(with_token, results) if ok})
                failed += sum(1 for ok in results if not ok)
                if accepted_ids:
                    await db_exec(
                        self.db.table("notification_inbox")
                        .update({"pushed_at": datetime.now(timezone.utc).isoformat()})
                        .in_("id", accepted_ids)
                    )
                    pushed += len(accepted_ids)

            final = {"status": "sent", "sent_at": datetime.now(timezone.utc).isoformat()}
        except Exception as error:
            logger.error(f"Campaign {campaign_id} send failed: {error}", exc_info=True)
            final = {"status": "failed", "last_error": str(error)[:500]}

        final.update({"pushed_count": pushed, "failed_count": failed})
        try:
            await db_exec(self.db.table("notification_campaigns").update(final).eq("id", campaign_id))
        except Exception as error:
            logger.error(f"Could not record result for campaign {campaign_id}: {error}")
        logger.info(
            f"Campaign {campaign_id} {final['status']}: targeted={targeted} pushed={pushed} failed={failed}"
        )
        return {"status": final["status"], "targeted": targeted, "pushed": pushed, "failed": failed}

    async def _customer_app_tokens(self, user_id: str) -> List[str]:
        response = await db_exec(
            self.db.table("device_tokens")
            .select("expo_push_token")
            .eq("user_id", user_id)
            .eq("is_active", True)
            .eq("app", CUSTOMER_APP)
        )
        return [row["expo_push_token"] for row in (response.data or [])]

    async def test_send(self, campaign_id: str, email: str) -> int:
        """Push a campaign, personalised for `email`'s account, to that account's phones only."""
        campaign = await self.get_campaign(campaign_id)
        profile = await db_exec(
            self.db.table("profiles").select("id, full_name, city").ilike("email", email).limit(1)
        )
        if not profile.data:
            raise NotFoundError("Account", email)
        user = profile.data[0]
        tokens = await self._customer_app_tokens(user["id"])
        if not tokens:
            raise BusinessRuleError(
                f"{email} has no phone registered in the customer app. Sign in to the app with it first."
            )
        title = render_text(campaign["title"], user.get("full_name"), user.get("city"))
        body = render_text(campaign["body"], user.get("full_name"), user.get("city"))
        data = _push_data(None, campaign_id, campaign.get("action") or {"type": "home"}, "campaign_test")
        results = await self.push.send_messages(
            [build_message(t, title, body, data, MARKETING_CHANNEL, campaign.get("image_url")) for t in tokens]
        )
        return sum(1 for ok in results if ok)

    # =====================================================
    # Transactional (booking/order events) - inbox row + push, never raises
    # =====================================================

    async def notify_user(
        self,
        user_id: Optional[str],
        type_: str,
        title: str,
        body: str,
        action: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """
        Record a transactional notification in the user's inbox and push it to
        their customer-app phones (ignores the marketing opt-out). Returns the
        inbox id, or None on failure. Never raises.
        """
        if not user_id:
            return None
        action = action or {"type": "home"}
        try:
            inserted = await db_exec(self.db.table("notification_inbox").insert({
                "user_id": user_id, "kind": "transactional", "type": type_,
                "title": title, "body": body, "action": action,
            }))
            inbox_id = inserted.data[0]["id"]
            tokens = await self._customer_app_tokens(user_id)
            if tokens:
                data = _push_data(inbox_id, None, action, type_)
                results = await self.push.send_messages(
                    [build_message(t, title, body, data, TRANSACTIONAL_CHANNEL) for t in tokens]
                )
                if any(results):
                    await db_exec(
                        self.db.table("notification_inbox")
                        .update({"pushed_at": datetime.now(timezone.utc).isoformat()})
                        .eq("id", inbox_id)
                    )
            return inbox_id
        except Exception as error:
            logger.warning(f"Transactional notification '{type_}' to {user_id} failed: {error}")
            return None

    # =====================================================
    # Inbox (customer)
    # =====================================================

    async def list_inbox(self, user_id: str, limit: int, before: Optional[str]) -> Tuple[List[dict], Optional[str]]:
        query = (
            self.db.table("notification_inbox")
            .select("id, kind, type, title, body, image_url, action, read_at, opened_at, created_at")
            .eq("user_id", user_id)
        )
        if before:
            query = query.lt("created_at", before)
        response = await db_exec(query.order("created_at", desc=True).limit(limit + 1))
        rows = response.data or []
        next_before = rows[limit - 1]["created_at"] if len(rows) > limit else None
        return rows[:limit], next_before

    async def unread_count(self, user_id: str) -> int:
        response = await db_exec(
            self.db.table("notification_inbox")
            .select("id", count="exact")
            .eq("user_id", user_id)
            .is_("read_at", "null")
            .limit(1)
        )
        return response.count or 0

    async def mark_read(self, user_id: str, inbox_id: str) -> int:
        response = await db_exec(
            self.db.table("notification_inbox")
            .update({"read_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", inbox_id)
            .eq("user_id", user_id)
            .is_("read_at", "null")
        )
        return len(response.data or [])

    async def mark_all_read(self, user_id: str) -> int:
        response = await db_exec(
            self.db.table("notification_inbox")
            .update({"read_at": datetime.now(timezone.utc).isoformat()})
            .eq("user_id", user_id)
            .is_("read_at", "null")
        )
        return len(response.data or [])

    async def mark_opened(self, user_id: str, inbox_id: str) -> int:
        response = await db_exec(
            self.db.rpc("mark_notification_opened", {"p_inbox_id": inbox_id, "p_user_id": user_id})
        )
        return 1 if response.data else 0

    # =====================================================
    # Preferences (customer)
    # =====================================================

    async def get_marketing_opt_in(self, user_id: str) -> bool:
        response = await db_exec(
            self.db.table("profiles").select("marketing_push_opt_in").eq("id", user_id).limit(1)
        )
        if not response.data:
            raise NotFoundError("Profile", user_id)
        return bool(response.data[0].get("marketing_push_opt_in", True))

    async def set_marketing_opt_in(self, user_id: str, opt_in: bool) -> bool:
        await db_exec(
            self.db.table("profiles").update({"marketing_push_opt_in": opt_in}).eq("id", user_id)
        )
        return opt_in
