"""
Relationship-manager push notifications (Lubist Partner app) - one place for
the wording and the triggers.

| status   | sent when                                                          |
|----------|--------------------------------------------------------------------|
| approved | an admin approves one of the RM's requests (background task)       |
| rejected | an admin rejects one of the RM's requests                          |
| live     | the salon/buyer account from that request becomes publicly live:   |
|          | active + verified (owner registered) + registration fee paid       |

Every push carries `data = {"type": "vendor_request", "request_id", "status"}`
so the app can open that submission when tapped, on the `submissions` Android
channel the Partner app creates for RMs.

Push only, no inbox row: the RM's submissions list already is the history, and
the approval/rejection emails still go out as before. Every method never
raises: a notification must never fail the approval or payment behind it.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.core.database import db_exec
from app.services.push_service import PushService

logger = logging.getLogger(__name__)

# Must match the Android channel the Partner app creates (pushService.ts).
SUBMISSIONS_CHANNEL = "submissions"
PUSH_TYPE = "vendor_request"
REASON_PREVIEW = 140


def _is_buyer(request_type: Optional[str]) -> bool:
    return request_type == "regular_buyer"


def _preview(text: Optional[str]) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= REASON_PREVIEW else text[: REASON_PREVIEW - 1].rstrip() + "…"


def approved_copy(business_name: str, request_type: Optional[str], points: Optional[int]) -> Dict[str, str]:
    earned = f"+{points} points. " if points else ""
    next_step = (
        "They can now sign in to Lubist Partner with their phone."
        if _is_buyer(request_type)
        else "The owner has been emailed a link to finish registration."
    )
    return {"title": f"Approved: {business_name}", "body": f"{earned}{next_step}"}


def rejected_copy(business_name: str, reason: Optional[str]) -> Dict[str, str]:
    reason = _preview(reason)
    body = f"{reason} Fix it and resubmit." if reason else "Open it to see the admin's note, then resubmit."
    return {"title": f"Sent back: {business_name}", "body": body}


def live_copy(business_name: str, salon_type: Optional[str]) -> Dict[str, str]:
    if _is_buyer(salon_type):
        return {
            "title": f"{business_name} is active",
            "body": "Their registration is paid and they can now shop wholesale on Lubist.",
        }
    return {
        "title": f"{business_name} is live on Lubist",
        "body": "The owner finished registration and paid the fee. Customers can now book them.",
    }


class RMNotifications:
    def __init__(self, db_client):
        self.db = db_client
        self.push = PushService(db_client)

    async def _send(self, rm_id: Optional[str], copy: Dict[str, str], request_id: str, status: str) -> int:
        return await self.push.send_to_user(
            rm_id,
            title=copy["title"],
            body=copy["body"],
            data={"type": PUSH_TYPE, "request_id": request_id, "status": status},
            channel_id=SUBMISSIONS_CHANNEL,
        )

    async def request_approved(
        self,
        rm_id: Optional[str],
        request_id: str,
        business_name: str,
        request_type: Optional[str],
        points: Optional[int],
    ) -> int:
        try:
            return await self._send(rm_id, approved_copy(business_name, request_type, points), request_id, "approved")
        except Exception as error:
            logger.warning(f"RM approved push for request {request_id} failed: {error}")
            return 0

    async def request_rejected(
        self,
        rm_id: Optional[str],
        request_id: str,
        business_name: str,
        reason: Optional[str],
    ) -> int:
        try:
            return await self._send(rm_id, rejected_copy(business_name, reason), request_id, "rejected")
        except Exception as error:
            logger.warning(f"RM rejected push for request {request_id} failed: {error}")
            return 0

    async def salon_live_if_ready(self, salon_id: Optional[str]) -> bool:
        """
        Tell the RM their salon went live, the first time it is active, verified
        and fee-paid. Call after anything that changes one of those flags; it is a
        no-op (one UPDATE matching nothing) unless this call is the one that
        completes the set. Returns whether a push was attempted.
        """
        if not salon_id:
            return False
        try:
            claimed = await db_exec(
                self.db.table("salons")
                .update({"rm_live_notified_at": datetime.now(timezone.utc).isoformat()})
                .eq("id", salon_id)
                .eq("is_active", True)
                .eq("is_verified", True)
                .eq("registration_fee_paid", True)
                .is_("rm_live_notified_at", "null")
            )
            rows = claimed.data or []
            if not rows:
                return False
            salon: Dict[str, Any] = rows[0]
            request_id = salon.get("join_request_id")
            if not request_id:
                return False  # created outside the RM flow: no RM to tell

            request = await db_exec(
                self.db.table("vendor_join_requests").select("rm_id").eq("id", request_id).limit(1)
            )
            rm_id = (request.data or [{}])[0].get("rm_id")
            if not rm_id:
                return False

            copy = live_copy(salon.get("business_name") or "Your salon", salon.get("salon_type"))
            await self._send(rm_id, copy, request_id, "live")
            return True
        except Exception as error:
            logger.warning(f"RM live push for salon {salon_id} failed: {error}")
            return False
