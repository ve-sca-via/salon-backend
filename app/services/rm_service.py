"""
Relationship Manager (RM) Service - Business Logic Layer
Handles RM profile management, scoring, and vendor request tracking
"""
import logging
from typing import Dict, Any, Optional, List
from dataclasses import dataclass
from fastapi import HTTPException, status

from datetime import datetime

from app.schemas import VendorJoinRequestCreate
from app.schemas.request.rm import RMProfileUpdate
from app.core.auth import verify_phone_verification_token
from app.services.activity_log_service import ActivityLogService
from app.services.cloudinary_service import CloudinaryService
from app.services.email import email_service
from app.services.owner_identity import find_owner_conflicts
from app.utils.location_text import normalize_city_name
from app.utils.phone import normalize_phone

logger = logging.getLogger(__name__)


@dataclass
class RMScoreUpdate:
    """RM score update result"""
    success: bool
    new_total_score: int
    score_change: int
    error: Optional[str] = None


@dataclass
class VendorRequestStats:
    """Statistics for vendor requests by RM"""
    total_requests: int
    pending_requests: int
    approved_requests: int
    rejected_requests: int
    total_score: int


class RMService:
    """
    Service class for Relationship Manager operations.
    Handles RM profiles, scoring, and vendor request tracking.
    """
    
    def __init__(self, db_client):
        """Initialize service with database client"""
        self.db = db_client
    
    async def get_rm_profile(self, rm_id: str) -> Dict[str, Any]:
        """
        Get RM profile with associated user profile.
        
        Args:
            rm_id: RM profile ID
            
        Returns:
            RM profile data with user details joined from profiles table
        """
        # Join with profiles table to get user data (name, email, phone, etc)
        response = self.db.table("rm_profiles").select(
            "*, profiles(id, full_name, email, phone, is_active, avatar_url, user_role, created_at, updated_at, phone_verified)"
        ).eq("id", rm_id).execute()
        
        if not response.data or len(response.data) == 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"RM profile {rm_id} not found"
            )
        
        return response.data[0]
    
    async def get_rm_stats(self, rm_id: str) -> VendorRequestStats:
        """
        Get comprehensive stats for RM's vendor requests using efficient database aggregations.
        Uses COUNT queries with indexes instead of loading all records into memory.
        
        Args:
            rm_id: RM profile ID
            
        Returns:
            VendorRequestStats with all metrics
        """
        # Get counts directly from database using Supabase aggregation
        # These queries use indexes (idx_vendor_join_requests_rm_status) for O(1) performance
        total_response = self.db.table("vendor_join_requests").select(
            "id", count="exact"
        ).eq("rm_id", rm_id).execute()
        
        pending_response = self.db.table("vendor_join_requests").select(
            "id", count="exact"
        ).eq("rm_id", rm_id).eq("status", "pending").execute()
        
        approved_response = self.db.table("vendor_join_requests").select(
            "id", count="exact"
        ).eq("rm_id", rm_id).eq("status", "approved").execute()
        
        rejected_response = self.db.table("vendor_join_requests").select(
            "id", count="exact"
        ).eq("rm_id", rm_id).eq("status", "rejected").execute()
        
        # Get performance score from rm_profiles
        rm_profile_response = self.db.table("rm_profiles").select(
            "performance_score"
        ).eq("id", rm_id).execute()
        
        performance_score = 0
        if rm_profile_response.data and len(rm_profile_response.data) > 0:
            performance_score = rm_profile_response.data[0].get("performance_score", 0)
        
        return VendorRequestStats(
            total_requests=total_response.count or 0,
            pending_requests=pending_response.count or 0,
            approved_requests=approved_response.count or 0,
            rejected_requests=rejected_response.count or 0,
            total_score=performance_score
        )
    
    async def list_rm_profiles(
        self,
        limit: int = 50,
        offset: int = 0,
        order_by: str = "performance_score",
        order_desc: bool = True,
        is_active: Optional[bool] = None
    ) -> List[Dict[str, Any]]:
        """
        List all RM profiles with pagination and sorting.

        Args:
            limit: Max results to return
            offset: Number of results to skip
            order_by: Field to sort by (performance_score, full_name, email)
            order_desc: Sort descending if True
            is_active: Optional filter on rm_profiles.is_active (applied before
                       pagination so page sizes and totals stay correct)

        Returns:
            List of RM profiles with user details
        """
        query = self.db.table("rm_profiles").select(
            "*, profiles(id, full_name, email, phone, is_active, avatar_url, user_role, created_at, updated_at, phone_verified)"
        )

        # Filter at the DB level (indexed) before pagination
        if is_active is not None:
            query = query.eq("is_active", is_active)

        # Apply ordering
        if order_desc:
            query = query.order(order_by, desc=True)
        else:
            query = query.order(order_by, desc=False)
        
        # Apply pagination
        query = query.range(offset, offset + limit)
        
        response = query.execute()
        
        return response.data or []
    
    async def update_rm_score(
        self,
        rm_id: str,
        score_change: int,
        reason: str,
        salon_id: Optional[str] = None,
        admin_id: Optional[str] = None
    ) -> RMScoreUpdate:
        """
        Update RM score with history tracking.
        
        Args:
            rm_id: RM profile ID
            score_change: Points to add (positive) or subtract (negative)
            reason: Explanation for score change
            salon_id: Optional related salon ID
            admin_id: Optional admin who made the change
            
        Returns:
            RMScoreUpdate with new total and change
        """
        try:
            # Get current score
            rm_response = self.db.table("rm_profiles").select(
                "performance_score"
            ).eq("id", rm_id).single().execute()
            
            if not rm_response.data:
                return RMScoreUpdate(
                    success=False,
                    new_total_score=0,
                    score_change=0,
                    error="RM profile not found"
                )
            
            current_score = rm_response.data.get("performance_score", 0)
            new_score = current_score + score_change
            
            # Ensure score doesn't go negative
            if new_score < 0:
                new_score = 0
                score_change = -current_score
            
            # Update score
            self.db.table("rm_profiles").update({
                "performance_score": new_score
            }).eq("id", rm_id).execute()
            
            # Add history entry (match actual schema: action, points, description)
            history_data = {
                "rm_id": rm_id,
                "action": reason[:100] if reason else "score_update",
                "points": score_change,
                "description": reason
            }
            
            self.db.table("rm_score_history").insert(history_data).execute()
            
            logger.info(f"RM {rm_id} score updated: {current_score} -> {new_score} ({score_change:+d})")
            
            return RMScoreUpdate(
                success=True,
                new_total_score=new_score,
                score_change=score_change
            )
            
        except Exception as e:
            logger.error(f"Failed to update RM score: {str(e)}")
            return RMScoreUpdate(
                success=False,
                new_total_score=0,
                score_change=0,
                error=str(e)
            )
    
    async def get_rm_score_history(
        self,
        rm_id: str,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """
        Get RM's score change history.
        
        Args:
            rm_id: RM profile ID
            limit: Max entries to return
            
        Returns:
            List of score history entries
        """
        response = self.db.table("rm_score_history").select(
            "*"
        ).eq("rm_id", rm_id).order("created_at", desc=True).limit(limit).execute()
        
        return response.data or []
    
    async def get_rm_vendor_requests(
        self,
        rm_id: str,
        status: Optional[str] = None,
        limit: int = 50,
        offset: int = 0
    ) -> List[Dict[str, Any]]:
        """
        Get vendor join requests submitted by RM.
        
        Args:
            rm_id: RM profile ID (user_id)
            status: Filter by status (pending, approved, rejected)
            limit: Max results
            offset: Pagination offset
            
        Returns:
            List of vendor requests
        """
        query = self.db.table("vendor_join_requests").select("*").eq("rm_id", rm_id)
        
        if status:
            query = query.eq("status", status)
        
        query = query.order("created_at", desc=True).range(offset, offset + limit)
        
        response = query.execute()
        
        return response.data or []
    
    async def get_rm_salons(
        self,
        rm_id: str,
        include_inactive: bool = False,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """
        Get all salons associated with this RM.
        
        Args:
            rm_id: RM profile ID
            include_inactive: If True, include inactive salons
            limit: Max results
            
        Returns:
            List of salons
        """
        query = self.db.table("salons").select("*").eq("assigned_rm", rm_id)
        
        if not include_inactive:
            query = query.eq("is_active", True)
        
        query = query.order("created_at", desc=True).limit(limit)
        
        response = query.execute()
        
        return response.data or []
    
    async def get_admin_overview(self, rm_id: str) -> Dict[str, Any]:
        """
        Everything the admin RM page shows: profile, salons assigned now, every
        request they submitted (with the salon it became once approved, even if
        that salon has since moved to another RM) and score history.
        """
        profile = await self.get_rm_profile(rm_id)
        salons = await self.get_rm_salons(rm_id, include_inactive=True, limit=500)
        requests = [
            r for r in await self.get_rm_vendor_requests(rm_id, limit=500)
            if r["status"] != "draft"
        ]

        salon_by_request = {s["join_request_id"]: s["id"] for s in salons if s.get("join_request_id")}
        moved = [r["id"] for r in requests if r["status"] == "approved" and r["id"] not in salon_by_request]
        if moved:
            response = self.db.table("salons").select("id, join_request_id").in_("join_request_id", moved).execute()
            salon_by_request.update({s["join_request_id"]: s["id"] for s in response.data or []})

        salon_fields = (
            "id", "business_name", "city", "state", "salon_type", "is_active",
            "is_verified", "registration_fee_paid", "created_at",
        )
        request_fields = (
            "id", "business_name", "request_type", "city", "status",
            "created_at", "submitted_at", "reviewed_at", "rejection_reason",
        )
        return {
            "rm": profile,
            "salons": [{k: s.get(k) for k in salon_fields} for s in salons],
            "requests": [
                {**{k: r.get(k) for k in request_fields}, "salon_id": salon_by_request.get(r["id"])}
                for r in requests
            ],
            "score_history": await self.get_rm_score_history(rm_id, limit=50),
        }

    async def reassign_salons(self, from_rm_id: str, to_rm_id: str) -> int:
        """
        Move every salon assigned to one RM over to another (audit F-24), e.g.
        when the first RM leaves. Only `salons.assigned_rm` moves: the RM's
        vendor requests, counters and score history stay with them, because
        they record who did that work.

        Raises:
            ValueError: same RM twice, or the target is not an active RM
                (message names which).

        Returns:
            Number of salons moved.
        """
        if str(from_rm_id) == str(to_rm_id):
            raise ValueError("Choose a different RM to move the salons to")

        target = self.db.table("rm_profiles").select("id, is_active").eq("id", to_rm_id).execute()
        if not target.data:
            raise ValueError("Target RM not found")
        if not target.data[0].get("is_active"):
            raise ValueError("Target RM is deactivated; choose an active RM")

        moved = self.db.table("salons").update(
            {"assigned_rm": to_rm_id}
        ).eq("assigned_rm", from_rm_id).execute()
        count = len(moved.data or [])
        logger.info(f"Reassigned {count} salon(s) from RM {from_rm_id} to RM {to_rm_id}")
        return count

    async def update_rm_profile(
        self,
        rm_id: str,
        updates: "RMProfileUpdate"
    ) -> Dict[str, Any]:
        """
        Update RM profile fields. User data (name, phone, email) goes to profiles table,
        RM-specific data goes to rm_profiles table.
        
        Args:
            rm_id: RM profile ID
            updates: Fields to update
            
        Returns:
            Updated RM profile with user data
        """
        # Protected fields that cannot be updated directly
        protected_fields = {
            "id", "performance_score", "created_at", "employee_id"
        }
        
        # Fields that belong to profiles table
        profile_fields = {"full_name", "phone", "email", "is_active"}
        
        # Convert Pydantic model to dict and filter out protected fields
        try:
            update_payload = updates.model_dump(exclude_unset=True)
        except Exception:
            # Fall back to expecting a plain dict
            update_payload = dict(updates) if updates else {}

        # Separate updates for profiles and rm_profiles tables
        profile_updates = {k: v for k, v in update_payload.items() if k in profile_fields}
        rm_updates = {k: v for k, v in update_payload.items() 
                     if k not in profile_fields and k not in protected_fields}
        # rm_profiles.is_active mirrors profiles.is_active (the list filter reads it)
        if "is_active" in profile_updates:
            rm_updates["is_active"] = profile_updates["is_active"]
        
        # Update profiles table if there are profile fields to update
        if profile_updates:
            profile_response = self.db.table("profiles").update(
                profile_updates
            ).eq("id", rm_id).execute()
            
            if not profile_response.data:
                raise ValueError("Profile not found or update failed")
            
            logger.info(f"Profile {rm_id} updated: {list(profile_updates.keys())}")
        
        # Update rm_profiles table if there are RM-specific fields to update
        if rm_updates:
            rm_response = self.db.table("rm_profiles").update(
                rm_updates
            ).eq("id", rm_id).execute()
            
            if not rm_response.data:
                raise ValueError("RM profile not found or update failed")
            
            logger.info(f"RM profile {rm_id} updated: {list(rm_updates.keys())}")
        
        if not profile_updates and not rm_updates:
            raise ValueError("No valid fields to update")
        
        # Return combined data
        return await self.get_rm_profile(rm_id)
    
    async def get_leaderboard(
        self,
        limit: int = 10,
        period: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get RM leaderboard by total score.
        
        Args:
            limit: Number of top RMs to return
            period: Optional time period filter (not implemented yet)
            
        Returns:
            List of top RMs with rankings
        """
        # Public endpoint: expose name only, never email (PII)
        response = self.db.table("rm_profiles").select(
            "*, profiles(full_name)"
        ).order("performance_score", desc=True).limit(limit).execute()
        
        rms = response.data or []
        
        # Add rankings
        for idx, rm in enumerate(rms, start=1):
            rm["rank"] = idx
        
        return rms
    
    # =====================================================
    # VENDOR REQUEST CRUD
    # =====================================================

    def _apply_regular_buyer_phone_verification(
        self,
        request_data: VendorJoinRequestCreate,
        db_data: Dict[str, Any]
    ) -> None:
        """
        For a regular_buyer submission, prove `owner_phone` was actually OTP-verified
        (by the RM, at intake) before letting the request reach an admin for approval
        - account creation now happens at approval time with no buyer-facing step left,
        so this is the only checkpoint left to catch a wrong/unverified number.

        Mutates `db_data` in place: drops the one-time token (never persisted) and,
        once validated, stamps the verified-phone columns (same naming convention as
        `profiles.phone_verified`/`phone_verified_at`/`phone_verification_method`).

        Raises:
            HTTPException: 400 if the token is missing, expired, or doesn't match
                owner_phone.
        """
        token = db_data.pop("owner_phone_verification_token", None)
        if request_data.request_type != "regular_buyer":
            return

        verified_phone = verify_phone_verification_token(token)
        submitted_phone = normalize_phone(request_data.owner_phone)
        if not submitted_phone or normalize_phone(verified_phone) != submitted_phone:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Phone verification does not match the owner phone number. Please re-verify."
            )

        db_data["owner_phone_verified"] = True
        db_data["owner_phone_verified_at"] = datetime.utcnow().isoformat()
        db_data["owner_phone_verification_method"] = "otp"

    def _reject_duplicate_owner(
        self,
        request_data: VendorJoinRequestCreate,
        exclude_request_id: Optional[str] = None
    ) -> None:
        """
        Refuse a submission whose owner email (or phone) is already taken.

        Raises:
            HTTPException: 409 listing every conflict, so the RM can fix the form
                in one pass instead of one field per attempt.
        """
        conflicts = find_owner_conflicts(
            self.db,
            getattr(request_data, "owner_email", None),
            getattr(request_data, "owner_phone", None),
            exclude_request_id=exclude_request_id,
            request_type=getattr(request_data, "request_type", None),
        )

        if not conflicts:
            return

        logger.info(
            f"Rejected vendor request for {getattr(request_data, 'owner_email', None)}: "
            f"{[c.field for c in conflicts]}"
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=" ".join(conflict.message for conflict in conflicts)
        )

    async def create_vendor_request(
        self,
        rm_id: str,
        request_data: VendorJoinRequestCreate,
        is_draft: bool = False
    ) -> Dict[str, Any]:
        """
        Create new vendor join request.
        
        Args:
            rm_id: RM profile ID
            request_data: Vendor request data
            is_draft: If True, save as draft; if False, submit for approval
            
        Returns:
            Created vendor request
            
        Raises:
            HTTPException: If RM is inactive or creation fails
        """
        try:
            # Verify RM exists and is active (check profiles table for is_active)
            rm_response = self.db.table("rm_profiles").select("id, profiles(is_active, full_name)").eq("id", rm_id).execute()

            if not rm_response.data or len(rm_response.data) == 0:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"RM profile not found for user {rm_id}. Please contact admin to create your RM profile."
                )
            
            # Check is_active from nested profiles object
            if not rm_response.data[0].get("profiles", {}).get("is_active"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="RM account is inactive"
                )
            
            # One owner email = one salon. Checked here so the RM finds out while
            # the form is still in front of them, rather than the owner hitting a
            # dead registration link weeks later.
            self._reject_duplicate_owner(request_data)

            # Prepare request data (mode='json' converts time objects to strings)
            db_data = request_data.model_dump(mode='json')
            self._apply_regular_buyer_phone_verification(request_data, db_data)
            db_data["rm_id"] = rm_id
            db_data["status"] = "draft" if is_draft else "pending"
            if db_data.get("city"):
                db_data["city"] = normalize_city_name(db_data["city"])

            # Create request
            response = self.db.table("vendor_join_requests").insert(db_data).execute()
            
            if not response.data:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to create vendor request"
                )
            
            status_label = "draft" if is_draft else "for approval"
            logger.info(f"RM {rm_id} submitted vendor request {status_label} for {request_data.business_name}")
            
            # Log activity
            try:
                action_text = "vendor_request_draft_saved" if is_draft else "vendor_request_submitted"
                await ActivityLogService.log(
                    user_id=rm_id,
                    action=action_text,
                    entity_type="vendor_request",
                    entity_id=response.data[0]["id"],
                    details={
                        "business_name": request_data.business_name,
                        "business_type": request_data.business_type,
                        "city": request_data.city,
                        "state": request_data.state,
                        "owner_name": request_data.owner_name,
                        "is_draft": is_draft,
                        "status": "draft" if is_draft else "pending"
                    }
                )
            except Exception as log_error:
                logger.error(f"Failed to log activity: {log_error}")

            # Alert admin that a request is waiting for approval. Drafts aren't
            # submitted yet, so they don't notify. Best-effort: a failed email
            # must never fail the submission itself.
            if not is_draft:
                try:
                    rm_name = (rm_response.data[0].get("profiles") or {}).get("full_name") or "An RM"
                    await email_service.send_new_vendor_request_notification_to_admin(
                        business_name=request_data.business_name,
                        business_type=str(request_data.business_type),
                        owner_name=request_data.owner_name,
                        owner_email=request_data.owner_email,
                        owner_phone=request_data.owner_phone,
                        city=request_data.city,
                        rm_name=rm_name,
                        request_id=response.data[0]["id"],
                    )
                except Exception as email_error:
                    logger.error(f"Failed to notify admin of vendor request: {email_error}")

            return response.data[0]

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to create vendor request: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to create vendor request"
            )
    
    async def update_vendor_request(
        self,
        request_id: str,
        rm_id: str,
        request_data: VendorJoinRequestCreate,
        submit_for_approval: bool = False
    ) -> Dict[str, Any]:
        """
        Update a draft vendor request or submit it for approval.
        
        Args:
            request_id: Vendor request ID
            rm_id: RM profile ID
            request_data: Updated request data
            submit_for_approval: If True, change status from draft to pending
            
        Returns:
            Updated vendor request
            
        Raises:
            HTTPException: If not found, not owned, or not a draft
        """
        try:
            # Verify ownership and draft status
            existing = self.db.table("vendor_join_requests").select("*").eq(
                "id", request_id
            ).eq("rm_id", rm_id).execute()
            
            if not existing.data or len(existing.data) == 0:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Vendor request not found or access denied"
                )
            
            current_status = existing.data[0].get("status")
            
            # Allow updates for draft and rejected submissions
            if current_status not in ["draft", "rejected"]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only draft or rejected requests can be updated"
                )
            
            # Same duplicate rule as creation, excluding this request so an RM can
            # keep editing (and resubmitting) their own draft.
            self._reject_duplicate_owner(request_data, exclude_request_id=request_id)

            # Prepare update data (mode='json' converts time objects to strings)
            update_data = request_data.model_dump(mode='json')
            self._apply_regular_buyer_phone_verification(request_data, update_data)
            if update_data.get("city"):
                update_data["city"] = normalize_city_name(update_data["city"])

            # Change status if submitting for approval
            if submit_for_approval:
                update_data["status"] = "pending"
                # Clear review fields to give fresh start for resubmission
                if current_status == "rejected":
                    update_data["admin_notes"] = None
                    update_data["reviewed_at"] = None
                    update_data["reviewed_by"] = None
            
            # Update request
            response = self.db.table("vendor_join_requests").update(
                update_data
            ).eq("id", request_id).execute()
            
            if not response.data:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Vendor request not found"
                )
            
            status_message = "Vendor request submitted for approval successfully" if submit_for_approval else "Draft updated successfully"
            logger.info(f"RM {rm_id} updated vendor request {request_id}")
            
            # Log activity
            try:
                action_text = "vendor_request_submitted_for_approval" if submit_for_approval else "vendor_request_draft_updated"
                await ActivityLogService.log(
                    user_id=rm_id,
                    action=action_text,
                    entity_type="vendor_request",
                    entity_id=request_id,
                    details={
                        "business_name": request_data.business_name,
                        "business_type": request_data.business_type,
                        "city": request_data.city,
                        "state": request_data.state,
                        "owner_name": request_data.owner_name,
                        "submitted_for_approval": submit_for_approval,
                        "new_status": "pending" if submit_for_approval else "draft"
                    }
                )
            except Exception as log_error:
                logger.error(f"Failed to log activity: {log_error}")
            
            return {
                "success": True,
                "message": status_message,
                "data": response.data[0]
            }
        
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to update vendor request: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to update vendor request"
            )
    
    async def delete_vendor_request(
        self,
        request_id: str,
        rm_id: str
    ) -> Dict[str, Any]:
        """
        Delete a draft vendor request with image cleanup.
        
        Args:
            request_id: Vendor request ID
            rm_id: RM profile ID
            
        Returns:
            Success response
            
        Raises:
            HTTPException: If not found, not owned, or not a draft
        """
        try:
            # Verify ownership and draft status
            existing_response = self.db.table("vendor_join_requests").select("*").eq(
                "id", request_id
            ).eq("rm_id", rm_id).execute()
            
            if not existing_response.data or len(existing_response.data) == 0:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Vendor request not found or access denied"
                )
            
            existing_request = existing_response.data[0]
            
            # Only allow deletion of drafts
            if existing_request.get("status") != "draft":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Only draft requests can be deleted"
                )
            
            # Delete associated images from storage
            await self._cleanup_vendor_request_images(existing_request)
            
            # Delete the request
            self.db.table("vendor_join_requests").delete().eq(
                "id", request_id
            ).execute()
            
            logger.info(f"Successfully deleted draft request {request_id}")
            
            return {
                "success": True,
                "message": "Draft deleted successfully"
            }
        
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to delete vendor request: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to delete vendor request"
            )
    
    async def get_vendor_request(
        self,
        request_id: str,
        rm_id: str
    ) -> Dict[str, Any]:
        """
        Get single vendor request by ID.
        
        Args:
            request_id: Vendor request ID
            rm_id: RM profile ID
            
        Returns:
            Vendor request data
            
        Raises:
            HTTPException: If not found or access denied
        """
        try:
            response = self.db.table("vendor_join_requests").select("*").eq(
                "id", request_id
            ).eq("rm_id", rm_id).execute()
            
            if not response.data or len(response.data) == 0:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Vendor request not found or access denied"
                )
            
            return response.data[0]
        
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to fetch vendor request: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch vendor request"
            )

    async def get_rm_dashboard(self, rm_id: str) -> Dict[str, Any]:
        """
        Get comprehensive dashboard statistics for RM.
        
        Args:
            rm_id: RM profile ID
            
        Returns:
            Dashboard data with profile, stats, and recent scores
            
        Raises:
            HTTPException: If RM profile not found
        """
        try:
            # Get RM profile
            profile = await self.get_rm_profile(rm_id)
            
            # Get stats
            stats = await self.get_rm_stats(rm_id)
            
            # Get active salons count
            salons = await self.get_rm_salons(rm_id, include_inactive=False)
            
            # Get recent score changes
            recent_scores = await self.get_rm_score_history(rm_id, limit=5)
            
            return {
                "profile": profile,
                "statistics": {
                    "total_score": stats.total_score,
                    "total_salons_added": stats.total_requests,
                    "total_approved_salons": stats.approved_requests,
                    "pending_requests": stats.pending_requests,
                    "approved_requests": stats.approved_requests,
                    "rejected_requests": stats.rejected_requests,
                    "active_salons": len(salons)
                },
                "recent_scores": recent_scores
            }
        
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e)
            )
        except Exception as e:
            logger.error(f"Failed to fetch RM dashboard: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch RM dashboard"
            )
    
    # =====================================================
    # HELPER METHODS
    # =====================================================
    
    async def _cleanup_vendor_request_images(self, request: Dict[str, Any]) -> None:
        """Delete vendor request images from storage."""
        try:
            images_to_delete = []
            # Collect from top-level columns
            if request.get("cover_image_url"):
                images_to_delete.append(request["cover_image_url"])
            
            if request.get("gallery_images"):
                gallery = request["gallery_images"]
                if isinstance(gallery, list):
                    images_to_delete.extend(gallery)
                elif isinstance(gallery, str):
                    images_to_delete.append(gallery)
            
            if request.get("registration_certificate"):
                images_to_delete.append(request["registration_certificate"])

            if request.get("business_license"):
                images_to_delete.append(request["business_license"])

            # Check documents JSON for legacy/extra fields
            documents = request.get("documents", {})
            if isinstance(documents, dict):
                if documents.get("cover_image"):
                    images_to_delete.append(documents["cover_image"])
                
                if documents.get("images") and isinstance(documents["images"], list):
                    images_to_delete.extend(documents["images"])
                
                if documents.get("business_license"):
                    images_to_delete.append(documents["business_license"])
                
                if documents.get("business_registration"):
                    images_to_delete.append(documents["business_registration"])
            
            # Delete images from Cloudinary (salon images no longer live in Supabase Storage)
            if images_to_delete:
                cloudinary_service = CloudinaryService()
                deleted = sum(1 for url in images_to_delete if cloudinary_service.delete_file(url))
                logger.info(f"Deleted {deleted}/{len(images_to_delete)} images from Cloudinary")
        
        except Exception as e:
            logger.warning(f"Failed to delete some images: {str(e)}")
            # Don't raise - continue with deletion even if image cleanup fails
