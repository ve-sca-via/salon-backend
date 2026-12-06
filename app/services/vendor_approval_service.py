"""
Vendor Approval Service - Business Logic Layer
Handles vendor join request approval workflow
"""
import logging
from datetime import datetime
from typing import Dict, Any, Optional, List
from dataclasses import dataclass
from app.services.geocoding import geocoding_service
from app.services.email import email_service
from app.services.owner_identity import find_owner_conflicts
from app.services.rm_notifications import RMNotifications
from app.services.config_service import ConfigService
from app.core.auth import create_registration_token
from app.schemas.response.vendor import VendorJoinRequestResponse
from app.utils.location_text import normalize_city_name

logger = logging.getLogger(__name__)


@dataclass
class ApprovalResult:
    """Result of vendor approval operation"""
    success: bool
    salon_id: Optional[str] = None
    salon_name: Optional[str] = None
    rm_score_awarded: Optional[int] = None
    rm_new_score: Optional[int] = None
    error: Optional[str] = None
    # Machine-readable reason so the API can map to 404/409 instead of a blanket 500
    error_code: Optional[str] = None
    warnings: List[str] = None

    def __post_init__(self):
        if self.warnings is None:
            self.warnings = []


class RequestNotFoundError(ValueError):
    """Vendor join request does not exist"""


class RequestAlreadyReviewedError(ValueError):
    """Vendor join request has already been approved or rejected"""


class VendorApprovalService:
    """
    Service class handling vendor join request approval workflow.
    Follows Single Responsibility Principle.
    """
    
    def __init__(self, db_client):
        """Initialize service - uses centralized db client"""
        self.db = db_client

    @staticmethod
    def _ensure_request_pending(request_data: Dict[str, Any]) -> None:
        """Raise ValueError if the vendor request is not in 'pending' state."""
        current_status = request_data.get("status")
        if current_status != "pending":
            raise RequestAlreadyReviewedError(f"Request already {current_status}")

    async def approve_vendor_request(
        self,
        request_id: str,
        admin_notes: Optional[str] = None,
        admin_id: Optional[str] = None,
        custom_registration_fee_amount: Optional[float] = None
    ) -> ApprovalResult:
        """
        Approve vendor join request - claims the request, creates the salon and
        updates the RM score.

        Emails are NOT sent here: notification delivery is slow and unreliable
        compared to the database work, and used to keep the admin's HTTP request
        open long enough to time out (leaving the UI showing a failure for an
        approval that had actually succeeded). Callers should schedule
        ``send_approval_notifications`` as a background task afterwards.

        Args:
            request_id: Vendor join request ID
            admin_notes: Optional notes from admin
            admin_id: ID of the admin who approved the request
            custom_registration_fee_amount: Optional one-off registration fee for
                this account, overriding the salon_type's global default (0 is a
                valid value, for a waived fee). Stored on the salon so it keeps
                applying to every later read/charge, not just this approval email.

        Returns:
            ApprovalResult with success status and salon details
        """
        logger.info(f"Starting approval for request: {request_id}")

        # Step 1: Get and validate request
        try:
            request_data = await self._get_vendor_request(request_id)
        except RequestNotFoundError as e:
            return ApprovalResult(success=False, error=str(e), error_code="not_found")
        except RequestAlreadyReviewedError as e:
            return ApprovalResult(success=False, error=str(e), error_code="already_reviewed")

        # Step 2: Refuse an owner who already has an account or another live
        # request. Submission checks this too, but a request made before that
        # check existed would otherwise still get approved into a salon whose
        # owner can never finish registering - which is exactly how salons ended
        # up stranded under an RM's own email.
        conflicts = find_owner_conflicts(
            self.db,
            request_data.owner_email,
            getattr(request_data, "owner_phone", None),
            exclude_request_id=request_id,
            request_type=getattr(request_data, "request_type", None),
        )
        if conflicts:
            logger.warning(
                f"Refusing to approve {request_id}: {[c.field for c in conflicts]}"
            )
            return ApprovalResult(
                success=False,
                error=" ".join(conflict.message for conflict in conflicts),
                error_code="duplicate_owner",
            )

        # Step 2.5: A regular_buyer's account is created right here, at approval
        # time, with no buyer-facing step afterwards - so the RM's intake-time
        # phone verification (see rm_service.py's
        # _apply_regular_buyer_phone_verification) is the only proof left that
        # the phone on file is real. Refuse to approve without it rather than
        # creating an account nobody can get into.
        if request_data.request_type == "regular_buyer" and not getattr(request_data, "owner_phone_verified", False):
            return ApprovalResult(
                success=False,
                error="Owner phone was not verified at intake. Ask the RM to resubmit after verifying the phone number.",
                error_code="phone_not_verified",
            )

        # Step 3: Get system config (RM score, registration fee)
        config = await self._get_approval_config(
            request_type=request_data.request_type,
            custom_registration_fee_amount=custom_registration_fee_amount,
        )

        warnings = []

        # Step 4: Claim the request (atomic pending -> approved). Doing this first
        # means a double-clicked Approve button can't create two salons; the second
        # call finds no pending row and stops here.
        try:
            claimed = await self._claim_request(request_id, admin_notes, admin_id)
        except Exception as e:
            return ApprovalResult(success=False, error=f"Failed to update request: {str(e)}")

        if not claimed:
            return ApprovalResult(
                success=False,
                error="Request has already been reviewed",
                error_code="already_reviewed"
            )

        # Step 5: Geocode address if needed
        coordinates = await self._geocode_salon_address(request_data)
        if coordinates['latitude'] == 0.0:
            warnings.append("Geocoding failed - coordinates set to 0.0")

        # Step 6: Create salon. If this fails the request must go back to pending,
        # otherwise it is stuck as "approved" with no salon and no way to retry.
        try:
            salon_id = await self._create_salon(
                request_id, request_data, coordinates, config,
                custom_registration_fee_amount=custom_registration_fee_amount,
            )
        except Exception as e:
            logger.error(f"Failed to create salon: {str(e)}")
            await self._release_request(request_id)
            return ApprovalResult(success=False, error=str(e))

        # Services are no longer created at approval time — vendors add their own
        # services (category / subcategory / sub-subcategory) after onboarding.

        # Step 6.5: Activate the regular_buyer's account immediately - there is no
        # self-service activation step for this role anymore. The salon itself is
        # kept either way: a failure here is a warning, not a rollback, since
        # geocoding/approval already did real work and the admin can retry
        # activation separately rather than losing the whole approval.
        if request_data.request_type == "regular_buyer":
            try:
                await self._activate_regular_buyer(request_id, request_data, salon_id)
            except Exception as e:
                logger.error(f"Failed to activate regular_buyer account for {request_id}: {str(e)}")
                warnings.append(f"Account creation failed: {str(e)}")

        # Step 7: Update RM score and get new total
        rm_new_score = None
        try:
            rm_new_score = await self._update_rm_score(request_data.rm_id, config['rm_score'], salon_id, request_data.business_name)
        except Exception as e:
            warnings.append(f"Failed to update RM score: {str(e)}")

        logger.info(f"Vendor request {request_id} approved. Salon: {salon_id}")

        return ApprovalResult(
            success=True,
            salon_id=salon_id,
            salon_name=request_data.business_name,
            rm_score_awarded=config['rm_score'],
            rm_new_score=rm_new_score,
            warnings=warnings if warnings else None
        )

    async def send_approval_notifications(
        self,
        request_id: str,
        salon_id: str,
        rm_new_score: Optional[int] = None,
        vendor_only: bool = False,
        force_vendor_email: bool = False
    ) -> Dict[str, Any]:
        """
        Send the vendor registration email and the RM notification for an already
        approved request.

        Re-reads the request so it is safe to run detached from the approval call
        (background task) and safe to re-run from the admin "resend" action.

        Args:
            request_id: Vendor join request ID
            salon_id: Salon created for this request
            rm_new_score: RM total after approval (falls back to their current score)
            vendor_only: Skip the RM notification (used by the admin resend action)
            force_vendor_email: Send to the owner even when they are also the RM

        Returns:
            Dict with per-recipient delivery status and any errors.
        """
        result: Dict[str, Any] = {
            "vendor_email_sent": False,
            "rm_email_sent": False,
            "errors": []
        }

        try:
            request_data = await self._get_vendor_request(request_id, require_pending=False)
            config = await self._get_approval_config()
        except Exception as e:
            logger.error(f"Cannot send approval notifications for {request_id}: {e}")
            result["errors"].append(str(e))
            return result

        # RM details are needed both for the RM email and for the "owner is the RM"
        # check below, but a missing RM profile must not block the vendor email.
        rm_email = None
        rm_name = None
        try:
            rm_details = await self._get_rm_details(request_data.rm_id)
            rm_email = rm_details.get("email")
            rm_name = rm_details.get("name", "RM")
            if rm_new_score is None:
                rm_new_score = rm_details.get("performance_score")
        except Exception as e:
            result["errors"].append(f"Failed to get RM details: {str(e)}")

        try:
            result["vendor_email_sent"] = await self._send_approval_email(
                request_id, salon_id, request_data, config,
                rm_email=None if force_vendor_email else rm_email
            )
        except Exception as e:
            logger.error(f"Failed to send vendor approval email for {request_id}: {e}", exc_info=True)
            result["errors"].append(f"Failed to send vendor email: {str(e)}")

        if vendor_only:
            return result

        await RMNotifications(self.db).request_approved(
            rm_id=request_data.rm_id,
            request_id=request_id,
            business_name=request_data.business_name,
            request_type=getattr(request_data, "request_type", None),
            points=config.get("rm_score"),
        )

        try:
            if rm_email and rm_name:
                result["rm_email_sent"] = await self._send_rm_notification_email(
                    rm_email,
                    rm_name,
                    request_data.business_name,
                    request_data.owner_name,
                    request_data.owner_email,
                    config['rm_score'],
                    rm_new_score,
                    config['registration_fee'],
                    salon_id
                )
            else:
                result["errors"].append("Could not send RM notification - RM details not found")
        except Exception as e:
            logger.error(f"Failed to send RM notification for {request_id}: {e}", exc_info=True)
            result["errors"].append(f"Failed to send RM notification: {str(e)}")

        return result

    async def _get_vendor_request(
        self,
        request_id: str,
        require_pending: bool = True
    ) -> VendorJoinRequestResponse:
        """Get vendor request and return a typed response model"""
        response = self.db.table("vendor_join_requests").select("*").eq("id", request_id).maybe_single().execute()

        if not response or not response.data:
            raise RequestNotFoundError(f"Request {request_id} not found")

        request_data = response.data

        if require_pending:
            self._ensure_request_pending(request_data)

        # Convert to response model for typed access, allow extra DB fields
        try:
            model = VendorJoinRequestResponse(**request_data)
        except Exception:
            # Fallback: create a minimal model using only known fields
            model = VendorJoinRequestResponse.parse_obj(request_data)

        return model

    async def _get_approval_config(
        self,
        request_type: str = "salon",
        custom_registration_fee_amount: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Get RM score, penalty, and registration fee from system config.

        The registration fee is the amount this specific account will actually
        be charged: the admin's custom override if given, otherwise the global
        default for `request_type` (regular_buyer has its own key - see
        ConfigService.REGISTRATION_FEE_CONFIG_KEYS).
        """
        # Get RM score for approval (with fallback)
        try:
            rm_score_response = self.db.table("system_config").select("config_value").eq(
                "config_key", "rm_score_per_approval"
            ).eq("is_active", True).maybe_single().execute()

            rm_score = int(rm_score_response.data.get("config_value", 10)) if rm_score_response.data else 10
        except Exception:
            rm_score = 10  # Default fallback

        # Get RM penalty for rejection (with fallback)
        try:
            penalty_response = self.db.table("system_config").select("config_value").eq(
                "config_key", "rm_rejection_penalty"
            ).eq("is_active", True).maybe_single().execute()

            rm_penalty = abs(int(penalty_response.data.get("config_value", 5))) if penalty_response.data else 5
        except Exception:
            rm_penalty = 5  # Default fallback

        if custom_registration_fee_amount is not None:
            registration_fee = float(custom_registration_fee_amount)
        else:
            # No fallback - must exist in database
            config_service = ConfigService(db_client=self.db)
            try:
                registration_fee = await config_service.get_registration_fee_for_salon(
                    {"salon_type": request_type}
                )
            except Exception as e:
                logger.error(f"Failed to fetch registration fee config: {e}")
                raise

        return {
            "rm_score": rm_score,
            "rm_rejection_penalty": rm_penalty,
            "registration_fee": registration_fee
        }
    
    async def _claim_request(
        self,
        request_id: str,
        admin_notes: Optional[str],
        admin_id: Optional[str] = None
    ) -> bool:
        """
        Flip the request from 'pending' to 'approved', but only if it is still
        pending. The extra ``status = pending`` filter makes this a compare-and-swap:
        two concurrent approvals (double-clicked button, retried request) race on
        the database, and only one of them gets rows back.

        Returns:
            True if this call claimed the request, False if someone else already did.
        """
        update_data = {
            "status": "approved",
            "admin_notes": admin_notes,
            "reviewed_at": datetime.utcnow().isoformat()
        }

        if admin_id:
            update_data["reviewed_by"] = admin_id

        response = self.db.table("vendor_join_requests").update(update_data).eq(
            "id", request_id
        ).eq("status", "pending").execute()

        return bool(response.data)

    async def _release_request(self, request_id: str) -> None:
        """
        Put a claimed request back to 'pending' after a failed approval, so the
        admin can simply press Approve again instead of being told it was
        'already approved' for a salon that was never created.
        """
        try:
            self.db.table("vendor_join_requests").update({
                "status": "pending",
                "reviewed_at": None,
                "reviewed_by": None
            }).eq("id", request_id).eq("status", "approved").execute()
            logger.info(f"Rolled request {request_id} back to pending after failed approval")
        except Exception as e:
            logger.error(f"Failed to roll back request {request_id} to pending: {e}")


    async def _geocode_salon_address(self, request_data: VendorJoinRequestResponse) -> Dict[str, float]:
        """
        Geocode salon address using geocoding service.
        Returns coordinates with fallback to 0.0 if failed.
        """
        latitude = getattr(request_data, "latitude", None)
        longitude = getattr(request_data, "longitude", None)
        
        # If coordinates already provided and valid, use them
        if latitude and longitude and latitude != 0.0 and longitude != 0.0:
            logger.info(f"Using provided coordinates: {latitude}, {longitude}")
            return {"latitude": latitude, "longitude": longitude}
        
        # Try geocoding full address
        logger.info(f"Geocoding address for {request_data.business_name}...")
        full_address = f"{request_data.business_address}, {request_data.city}, {request_data.state}, {request_data.pincode}"
        
        try:
            coords = await geocoding_service.geocode_address(full_address)
            
            if coords:
                # geocode_address returns tuple (latitude, longitude)
                latitude, longitude = coords
                logger.info(f"Geocoded to: {latitude}, {longitude}")
                return {"latitude": latitude, "longitude": longitude}
            
            # Fallback to city-level geocoding
            logger.warning("Full address geocoding failed, trying city...")
            city_coords = await geocoding_service.geocode_address(
                f"{request_data.city}, {request_data.state}"
            )
            
            if city_coords:
                # geocode_address returns tuple (latitude, longitude)
                latitude, longitude = city_coords
                logger.info(f"City geocoded to: {latitude}, {longitude}")
                return {"latitude": latitude, "longitude": longitude}
            
            # Final fallback
            logger.error("All geocoding failed")
            return {"latitude": 0.0, "longitude": 0.0}
            
        except Exception as e:
            logger.error(f"Geocoding error: {str(e)}")
            return {"latitude": 0.0, "longitude": 0.0}
    
    async def _create_salon(
        self,
        request_id: str,
        request_data: VendorJoinRequestResponse,
        coordinates: Dict[str, float],
        config: Dict[str, Any],
        custom_registration_fee_amount: Optional[float] = None
    ) -> str:
        """Create salon entry in database"""
        fee_waived = config.get("registration_fee") == 0

        # Extract documents JSON
        documents = request_data.documents or {}
        if isinstance(documents, str):
            import json
            documents = json.loads(documents)
        
        # Extract cover_image_url from direct column (primary source)
        # Fallback to documents.cover_image for backward compatibility
        cover_image_url = getattr(request_data, "cover_image_url", None) or documents.get("cover_image")
        
        # Extract gallery_images from direct column (primary source)
        # Fallback to documents.cover_images for backward compatibility
        gallery_images_data = getattr(request_data, "gallery_images", None) or documents.get("cover_images", [])
        if isinstance(gallery_images_data, str):
            gallery_images = [gallery_images_data] if gallery_images_data else []
        else:
            gallery_images = gallery_images_data if isinstance(gallery_images_data, list) else []
        
        # Combine cover + gallery into cover_images array for database
        # Database uses cover_images (JSONB array) not cover_image_url
        cover_images_array = []
        if cover_image_url:
            cover_images_array.append(cover_image_url)
        cover_images_array.extend(gallery_images)
        
        # Extract logo from documents
        logo_url = documents.get("logo")
        
        # Extract business hours from documents (primary source now)
        # Format in documents.business_hours: {"monday": "9:00 AM - 6:00 PM", ...}
        business_hours = documents.get("business_hours", {})
        opening_time = None
        closing_time = None
        working_days = []
        
        if business_hours and isinstance(business_hours, dict):
            opening_times = []
            closing_times = []
            
            # Map day names to ensure consistent order if needed, but here we just need all times
            for day, hours_str in business_hours.items():
                if hours_str and hours_str != 'Closed' and ' - ' in hours_str:
                    try:
                        working_days.append(day.capitalize())
                        open_str, close_str = hours_str.split(' - ')
                        
                        # Parse "9:00 AM" to time object
                        open_dt = datetime.strptime(open_str.strip(), '%I:%M %p')
                        close_dt = datetime.strptime(close_str.strip(), '%I:%M %p')
                        
                        opening_times.append(open_dt.time())
                        closing_times.append(close_dt.time())
                    except (ValueError, AttributeError) as e:
                        logger.warning(f"Failed to parse hours for {day}: {hours_str}. Error: {e}")
            
            if opening_times:
                opening_time = min(opening_times).strftime('%H:%M:%S')
            if closing_times:
                closing_time = max(closing_times).strftime('%H:%M:%S')
        
        # Fallback to direct columns if documents parsing failed or returned nothing
        if not opening_time:
            opening_time = getattr(request_data, "opening_time", None)
            if opening_time and hasattr(opening_time, 'strftime'):
                opening_time = opening_time.strftime('%H:%M:%S')
                
        if not closing_time:
            closing_time = getattr(request_data, "closing_time", None)
            if closing_time and hasattr(closing_time, 'strftime'):
                closing_time = closing_time.strftime('%H:%M:%S')
                
        if not working_days:
            working_days = getattr(request_data, "working_days", [])
        
        # Note: vendor_id will be set when vendor completes registration
        # assigned_rm should be the RM user_id from request (not rm_id column)
        salon_data = {
            "vendor_id": getattr(request_data, "user_id", None),  # Will be set after vendor registers
            "assigned_rm": request_data.rm_id,  # RM who submitted this
            "join_request_id": request_id,  # Link salon to original vendor request
            "business_name": request_data.business_name,
            "description": documents.get("description"),
            "outlet": getattr(request_data, "outlet", None) or documents.get("outlet", None),
            "phone": request_data.owner_phone,
            "email": request_data.owner_email,
            "address": request_data.business_address,
            "city": normalize_city_name(request_data.city),
            "state": request_data.state,
            "pincode": request_data.pincode,
            "latitude": coordinates["latitude"],
            "longitude": coordinates["longitude"],
            "gst_number": getattr(request_data, "gst_number", None),
            "is_gst": getattr(request_data, "is_gst", False) or documents.get("is_gst", False),
            "pan_number": getattr(request_data, "pan_number", None),
            "logo_url": logo_url,
            "cover_images": cover_images_array if cover_images_array else [],
            "agreement_document_url": getattr(request_data, "registration_certificate", None),  # Agreement document
            "opening_time": opening_time,
            "closing_time": closing_time,
            "working_days": working_days if isinstance(working_days, list) else [],
            "business_hours": business_hours,
            "facilities": getattr(request_data, "facilities", None) or documents.get("facilities", None),
            "salon_type": getattr(request_data, "request_type", "salon"),
            "custom_registration_fee_amount": custom_registration_fee_amount,
            # A 0 registration fee is a waived fee, not a fee to collect via
            # Razorpay - there's nothing to pay, so skip the payment gate
            # entirely instead of sending the vendor to a ₹0 checkout.
            "registration_fee_paid": fee_waived,
            "is_active": fee_waived,
            "is_verified": False
        }
        
        response = self.db.table("salons").insert(salon_data).execute()
        
        if not response.data:
            raise Exception("Failed to create salon - no data returned")
        
        salon_id = response.data[0]["id"]
        logger.info(f"Salon created: {salon_id}")
        if fee_waived:
            logger.info(f"Registration fee waived for salon {salon_id} - activated without payment")

        return salon_id

    async def _find_orphaned_buyer_auth_user(self, local_phone: str, synthetic_email: str) -> Optional[str]:
        """
        Look up the Supabase auth user blocking `_activate_regular_buyer`'s
        create_user call, and return its id only if it has no matching
        `profiles` row (i.e. a leftover from a previous failed attempt, safe to
        delete and retry). Returns None - and `create_user`'s original error
        should stand - for a real account, or if the lookup itself fails.
        """
        import httpx
        from app.core.config import settings

        url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/admin/users"
        headers = {
            "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(url, headers=headers, params={"filter": local_phone})
            if response.status_code != 200:
                logger.warning(f"Orphaned-auth-user lookup failed: {response.status_code} {response.text}")
                return None

            users = response.json().get("users", [])
        except Exception as exc:
            logger.warning(f"Orphaned-auth-user lookup errored: {exc}")
            return None

        candidate = next(
            (u for u in users if u.get("email") == synthetic_email or local_phone in str(u.get("phone") or "")),
            None,
        )
        if not candidate:
            return None

        user_id = candidate.get("id")
        if not user_id:
            return None

        profile_response = self.db.table("profiles").select("id").eq("id", user_id).maybe_single().execute()
        if profile_response and profile_response.data:
            # A profile exists - this is a live account, not an orphan.
            return None

        return user_id

    async def _activate_regular_buyer(
        self,
        request_id: str,
        request_data: VendorJoinRequestResponse,
        salon_id: str,
    ) -> str:
        """
        Create the buyer's Supabase auth user + profile and claim the salon,
        right at approval - regular_buyer has no self-service activation step
        anymore (the RM already verified the phone at intake; see
        VendorJoinRequestBase.owner_phone_verification_token). Mirrors
        VendorService.complete_registration's auth-user -> profile -> salon-link
        sequence and cleanup order, minus the OTP check (already done at intake)
        and minus issuing JWT tokens (nobody is waiting in a browser for them -
        the admin triggered this, not the buyer).

        Raises on any failure; the caller treats that as a warning, not a
        rollback of the salon that was just created.
        """
        from app.services.vendor_service import VendorService, _is_duplicate_email_error
        from app.utils.phone import normalize_phone, split_e164, mask_phone
        import secrets

        normalized_phone = normalize_phone(request_data.owner_phone)
        if not normalized_phone:
            raise Exception(f"Invalid owner phone on request {request_id}")
        _, local_phone = split_e164(normalized_phone)
        synthetic_email = f"buyer.{local_phone}@phone.lubist.internal"
        random_password = secrets.token_urlsafe(24)

        vendor_service = VendorService(db_client=self.db)

        auth_user_created = False
        try:
            auth_response = self.db.auth.admin.create_user({
                "phone": normalized_phone,
                "phone_confirm": True,
                "email": synthetic_email,
                "email_confirm": True,
                "password": random_password,
                "user_metadata": {"role": "regular_buyer", "full_name": request_data.owner_name},
            })
            auth_user_created = True
        except Exception as auth_error:
            if not _is_duplicate_email_error(auth_error):
                raise

            # "Duplicate" here almost always means a PREVIOUS activation attempt
            # for this same phone created the auth user, then failed one step
            # later (profile insert / salon link) and its own cleanup never ran
            # (process crash, transient DB error) - leaving an orphan with no
            # profile that permanently blocks every future attempt for this
            # phone. Reclaim it (delete + recreate) rather than leaving the
            # phone stuck forever. A real duplicate (the phone/synthetic email
            # already belongs to a *live* account with a profile) still raises.
            orphan_id = await self._find_orphaned_buyer_auth_user(local_phone, synthetic_email)
            if not orphan_id:
                raise Exception("An account already exists for this phone number") from auth_error

            logger.warning(
                f"Reclaiming orphaned auth user {orphan_id} for phone "
                f"{mask_phone(normalized_phone)} (no profile row) before retrying activation "
                f"for request {request_id}"
            )
            self.db.auth.admin.delete_user(orphan_id)

            try:
                auth_response = self.db.auth.admin.create_user({
                    "phone": normalized_phone,
                    "phone_confirm": True,
                    "email": synthetic_email,
                    "email_confirm": True,
                    "password": random_password,
                    "user_metadata": {"role": "regular_buyer", "full_name": request_data.owner_name},
                })
                auth_user_created = True
            except Exception as retry_error:
                raise Exception("An account already exists for this phone number") from retry_error

        if hasattr(auth_response, "user") and auth_response.user:
            user_id = auth_response.user.id
        elif isinstance(auth_response, dict) and "user" in auth_response:
            user_id = auth_response["user"]["id"]
        else:
            raise Exception("Auth user creation returned no user id")

        try:
            await vendor_service.create_vendor_profile(
                user_id=user_id,
                email=synthetic_email,
                full_name=request_data.owner_name,
                age=request_data.owner_age,
                gender=request_data.owner_gender,
                user_role="regular_buyer",
                phone=normalized_phone,
                phone_verified=True,
            )
        except Exception:
            if auth_user_created:
                try:
                    self.db.auth.admin.delete_user(user_id)
                except Exception as cleanup_error:
                    logger.error(f"Failed to cleanup auth user {user_id}: {cleanup_error}")
            raise

        try:
            await vendor_service.link_vendor_to_salon(user_id=user_id, salon_id=salon_id)
        except Exception:
            try:
                self.db.auth.admin.delete_user(user_id)
            except Exception as cleanup_error:
                logger.error(f"Failed to cleanup auth user {user_id}: {cleanup_error}")
            try:
                self.db.table("profiles").delete().eq("id", user_id).execute()
            except Exception as cleanup_error:
                logger.error(f"Failed to cleanup profile {user_id}: {cleanup_error}")
            raise

        logger.info(f"regular_buyer account {user_id} activated and linked to salon {salon_id}")

        try:
            from app.services.activity_log_service import ActivityLogService
            await ActivityLogService.log(
                user_id=user_id,
                action="regular_buyer_account_activated",
                entity_type="vendor",
                entity_id=user_id,
                details={
                    "phone": mask_phone(normalized_phone),
                    "salon_id": salon_id,
                    "request_id": request_id,
                },
            )
        except Exception as log_error:
            logger.warning(f"Failed to log buyer activation activity: {log_error}")

        return user_id

    async def _send_approval_email(
        self,
        request_id: str,
        salon_id: str,
        request_data: VendorJoinRequestResponse,
        config: Dict[str, Any],
        rm_email: Optional[str] = None
    ) -> bool:
        """Send approval email to vendor with registration link"""
        is_regular_buyer = getattr(request_data, "request_type", "salon") == "regular_buyer"

        if not request_data.owner_email:
            # regular_buyer owners generally have no email on file at all (the
            # account is already active via phone - see _activate_regular_buyer).
            # That's expected, not an error.
            if is_regular_buyer:
                logger.info(f"Request {request_id} (regular_buyer) has no owner email - nothing to send")
            else:
                logger.error(f"Request {request_id} has no owner email - cannot send approval email")
            return False

        # Skip if owner email is same as RM email (testing scenario). NOTE: the RM
        # notification does not carry the registration link, so an RM who submits a
        # salon under their own email gets no registration link at all - use the
        # resend-approval-email admin action for that case.
        if rm_email and request_data.owner_email.lower() == rm_email.lower():
            logger.info(f"Skipping vendor email - owner is the RM ({request_data.owner_email})")
            return True

        # regular_buyer has no self-service registration step left to link to -
        # the account was already created at approval time. Send a plain
        # "you're in, log in with your phone" notice instead.
        if is_regular_buyer:
            email_sent = await email_service.send_buyer_account_activated_email(
                to_email=request_data.owner_email,
                owner_name=request_data.owner_name,
                salon_name=request_data.business_name,
                registration_fee=config["registration_fee"],
                salon_id=salon_id
            )

            if email_sent:
                logger.info(f"Account-activated email sent to {request_data.owner_email}")
            else:
                logger.error(
                    f"Failed to send account-activated email to {request_data.owner_email} "
                    f"(request {request_id}, salon {salon_id})"
                )

            return email_sent

        # Generate registration token
        registration_token = create_registration_token(
            request_id=request_id,
            salon_id=salon_id,
            owner_email=request_data.owner_email,
            request_type=getattr(request_data, "request_type", "salon")
        )
        
        logger.info(f"Registration token generated for {request_data.owner_email}")
        
        # Send email
        email_sent = await email_service.send_vendor_approval_email(
            to_email=request_data.owner_email,
            owner_name=request_data.owner_name,
            salon_name=request_data.business_name,
            registration_token=registration_token,
            registration_fee=config["registration_fee"],
            salon_id=salon_id
        )
        
        if email_sent:
            logger.info(f"Approval email sent to {request_data.owner_email}")
        else:
            logger.error(
                f"Failed to send approval email to {request_data.owner_email} "
                f"(request {request_id}, salon {salon_id}) - vendor has no registration link"
            )

        return email_sent


    async def _send_rm_notification_email(
        self,
        rm_email: str,
        rm_name: str,
        salon_name: str,
        owner_name: str,
        owner_email: str,
        points_awarded: int,
        new_total_score: Optional[int],
        registration_fee: float,
        salon_id: Optional[str] = None
    ) -> bool:
        """Send notification email to RM about salon approval"""
        try:
            # Send RM notification email
            email_sent = await email_service.send_rm_salon_approved_email(
                to_email=rm_email,
                rm_name=rm_name,
                salon_name=salon_name,
                owner_name=owner_name,
                owner_email=owner_email,
                points_awarded=points_awarded,
                new_total_score=new_total_score or 0,
                registration_fee=registration_fee,
                salon_id=salon_id
            )
            
            if email_sent:
                logger.info(f"RM notification sent to {rm_email}")
            else:
                logger.warning(f"Failed to send RM notification to {rm_email}")

            return email_sent

        except Exception as e:
            logger.error(f"Error sending RM notification: {str(e)}")
            raise
    
    async def _get_rm_details(self, rm_id: str) -> Dict[str, Any]:
        """Get RM email, name and current score from database"""
        from fastapi import HTTPException, status

        rm_response = self.db.table("rm_profiles").select(
            "performance_score, profiles(email, full_name)"
        ).eq("id", rm_id).execute()

        if not rm_response.data or len(rm_response.data) == 0 or not rm_response.data[0].get("profiles"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"RM profile not found for {rm_id}"
            )

        row = rm_response.data[0]

        return {
            "email": row["profiles"]["email"],
            "name": row["profiles"]["full_name"] or "RM",
            "performance_score": row.get("performance_score")
        }
    
    async def _update_rm_score(
        self, 
        rm_id: str, 
        score_points: int, 
        salon_id: str, 
        salon_name: str
    ) -> Optional[int]:
        """
        Update RM's performance score after successful salon approval.
        Uses RMService's update_rm_score method for consistency.
        Returns the new total score.
        """
        from app.services.rm_service import RMService
        
        rm_service = RMService(db_client=self.db)
        
        result = await rm_service.update_rm_score(
            rm_id=rm_id,
            score_change=score_points,
            reason=f"Salon '{salon_name}' approved and created",
            salon_id=salon_id,
            admin_id=None  # System-generated, not admin action
        )
        
        if result.success:
            logger.info(f"RM {rm_id} awarded {score_points} points (new total: {result.new_total_score})")
            return result.new_total_score
        else:
            logger.error(f"Failed to update RM score: {result.error}")
            raise Exception(result.error or "Failed to update RM score")
    
    async def reject_vendor_request(
        self,
        request_id: str,
        admin_notes: str,
        admin_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Reject vendor join request and notify RM.
        
        Returns:
            Dict with success status and message
        """
        # Get request
        request_response = self.db.table("vendor_join_requests").select("*").eq("id", request_id).maybe_single().execute()

        if not request_response or not request_response.data:
            raise RequestNotFoundError(f"Request {request_id} not found")

        request_data = request_response.data

        self._ensure_request_pending(request_data)

        # Update status
        update_data = {
            "status": "rejected",
            "admin_notes": admin_notes,
            "reviewed_at": datetime.utcnow().isoformat()
        }
        
        if admin_id:
            update_data["reviewed_by"] = admin_id
            
        self.db.table("vendor_join_requests").update(update_data).eq("id", request_id).execute()
        
        # Penalize RM score for rejection
        try:
            config = await self._get_approval_config()
            score_penalty = config.get("rm_rejection_penalty", 5)  # Default 5 points penalty
            await self._penalize_rm_score(
                rm_id=request_data["rm_id"],
                score_penalty=score_penalty,
                request_id=request_id,
                salon_name=request_data["business_name"]
            )
        except Exception as e:
            logger.error(f"Failed to penalize RM score: {str(e)}", exc_info=True)
        
        # Get RM details and send rejection email (reuse shared fetch helper).
        # A missing RM profile is non-fatal: the request is still rejected and we
        # simply skip the notification email (preserves prior behavior).
        try:
            rm_details = await self._get_rm_details(request_data["rm_id"])
            rm_email = rm_details["email"]
            rm_name = rm_details["name"]

            email_sent = await email_service.send_vendor_rejection_email(
                to_email=rm_email,
                rm_name=rm_name,
                salon_name=request_data["business_name"],
                owner_name=request_data["owner_name"],
                rejection_reason=admin_notes,
                request_id=request_id
            )

            if not email_sent:
                logger.warning(f"Failed to send rejection email to {rm_email}")
        except Exception as e:
            logger.warning(f"Could not send RM rejection notification: {str(e)}")

        await RMNotifications(self.db).request_rejected(
            rm_id=request_data.get("rm_id"),
            request_id=request_id,
            business_name=request_data.get("business_name") or "Your submission",
            reason=admin_notes,
        )
        
        logger.info(f"Vendor request {request_id} rejected")
        
        return {
            "success": True,
            "message": "Vendor request rejected",
            "salon_id": request_id,
            "salon_name": request_data.get("business_name", "Unknown")
        }
    
    async def _penalize_rm_score(
        self,
        rm_id: str,
        score_penalty: int,
        request_id: str,
        salon_name: str
    ) -> None:
        """Penalize RM score for rejected request"""
        from app.services.rm_service import RMService
        
        rm_service = RMService(db_client=self.db)
        
        reason = f"Salon '{salon_name}' rejected"
        
        await rm_service.update_rm_score(
            rm_id=rm_id,
            score_change=-score_penalty,  # Negative for penalty
            reason=reason,
            salon_id=None
        )
        
        logger.info(f"RM {rm_id} penalized {score_penalty} points for rejection")
