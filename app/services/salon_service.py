"""
Salon Service - Business Logic Layer
Handles salon CRUD operations, activation, verification, and queries
"""
import logging
from typing import Dict, Any, Optional, List, Union
from fastapi import HTTPException, status
from app.schemas.request.vendor import SalonUpdate
from dataclasses import dataclass
from app.utils.location_text import normalize_city_name
from app.core.database import db_exec
from app.services.rm_notifications import RMNotifications
from app.services.activity_log_service import ActivityLogService

# The three flags that together make a salon publicly listed (see get_public_salons).
LIVE_FLAGS = {"is_active", "is_verified", "registration_fee_paid"}

logger = logging.getLogger(__name__)


@dataclass
class SalonSearchParams:
    """Parameters for salon search/filter"""
    city: Optional[str] = None
    state: Optional[str] = None
    business_type: Optional[str] = None
    is_active: Optional[bool] = None
    is_verified: Optional[bool] = None
    registration_fee_paid: Optional[bool] = None
    search_term: Optional[str] = None  # Search in name, address
    limit: int = 50
    offset: int = 0


@dataclass
class NearbySearchParams:
    """Parameters for location-based search"""
    latitude: float
    longitude: float
    radius_km: float = 10.0
    max_results: int = 50
    filters: Optional[SalonSearchParams] = None


class SalonService:
    """
    Service class for salon operations.
    Handles CRUD, activation, verification, and queries.
    """
    
    def __init__(self, db_client):
        """Initialize service with database client"""
        self.db = db_client

    def _apply_city_filter(self, query, city: Optional[str]):
        """Apply case-insensitive exact city filter."""
        if not city:
            return query

        normalized_city = normalize_city_name(city)
        if not normalized_city:
            return query

        return query.ilike("city", normalized_city)

    def _normalize_salon_cities(self, salons: List[Dict[str, Any]]) -> None:
        """Ensure salon city values use consistent Title Case in API responses."""
        for salon in salons:
            if salon.get("city"):
                salon["city"] = normalize_city_name(salon["city"])

    @staticmethod
    def flatten_business_type(salons: List[Dict[str, Any]]) -> None:
        """
        Move the joined `vendor_join_requests(business_type)` embed onto the
        salon row itself, so every listing exposes a flat `business_type`.

        business_type is the kind of establishment (spa / barber_shop /
        unisex_salon / …) and lives on the vendor's join request — the salons
        table has no such column. Do NOT substitute `salons.salon_type`: that is
        the account kind ('salon' vs 'regular_buyer'), a different field that
        would label every spa and barber shop as "salon".

        The embed comes back as a dict (salons.join_request_id is a to-one FK);
        a list is tolerated in case postgrest reports the relationship the other
        way round.
        """
        for salon in salons:
            vjr = salon.pop("vendor_join_requests", None)
            if isinstance(vjr, list):
                vjr = vjr[0] if vjr else None
            if isinstance(vjr, dict):
                salon["business_type"] = vjr.get("business_type")

    async def _attach_discount_flags(self, salons: List[Dict[str, Any]]) -> None:
        """
        Enrich salons with `has_discounted_services` and `max_discount_percentage`.

        `has_discounted_services` is true when at least one active service for the
        salon has either discounted_price set or discount_percentage > 0.
        `max_discount_percentage` is the largest service discount % for the salon
        (drives the "UPTO X% OFF" card badge); derived from discount_percentage,
        or from price vs discounted_price when only the absolute price is set.
        """
        if not salons:
            return

        salon_ids = [s.get("id") for s in salons if s.get("id")]
        if not salon_ids:
            return

        discounted_response = await db_exec(self.db.table("services").select(
            "salon_id, price, discounted_price, discount_percentage"
        ).in_("salon_id", salon_ids).eq("is_active", True))

        discounted_salon_ids = set()
        max_pct_by_salon: Dict[str, float] = {}
        for service in (discounted_response.data or []):
            sid = service.get("salon_id")
            pct = float(service.get("discount_percentage") or 0)
            # Fall back to deriving a % from an absolute discounted_price.
            if pct <= 0 and service.get("discounted_price") is not None:
                price = float(service.get("price") or 0)
                discounted = float(service.get("discounted_price") or 0)
                if price > 0 and 0 <= discounted < price:
                    pct = (price - discounted) / price * 100
            if pct > 0 or service.get("discounted_price") is not None:
                discounted_salon_ids.add(sid)
            if pct > max_pct_by_salon.get(sid, 0):
                max_pct_by_salon[sid] = pct

        for salon in salons:
            sid = salon.get("id")
            salon["has_discounted_services"] = sid in discounted_salon_ids
            max_pct = max_pct_by_salon.get(sid, 0)
            salon["max_discount_percentage"] = round(max_pct) if max_pct > 0 else None

    async def _attach_vendor_coupons(self, salons: List[Dict[str, Any]]) -> None:
        """
        Attach each salon's active, in-window vendor coupons as `coupons`
        (public display projection). Powers the coupon carousel on salon cards.
        """
        if not salons:
            return
        salon_ids = [s.get("id") for s in salons if s.get("id")]
        if not salon_ids:
            return
        from app.services.coupon_service import CouponService
        grouped = await CouponService(self.db).public_vendor_coupons_by_salon(salon_ids)
        for salon in salons:
            salon["coupons"] = grouped.get(salon.get("id"), [])

    async def enrich_salon_detail(self, salon: Dict[str, Any]) -> None:
        """
        Attach discount + coupon display data to a single salon for the public
        detail page: `has_discounted_services`, `max_discount_percentage`,
        `coupons` (this salon's vendor coupons) and `platform_coupons`
        (platform-wide coupons). Public/unfiltered. Mutates `salon` in place.
        """
        if not salon:
            return
        await self._attach_discount_flags([salon])
        await self._attach_vendor_coupons([salon])
        from app.services.coupon_service import CouponService
        salon["platform_coupons"] = await CouponService(self.db).public_platform_coupons()

    @staticmethod
    def is_publicly_visible(salon: Dict[str, Any]) -> bool:
        """
        The gates a salon must pass to be shown publicly: active,
        admin-verified, registration fee paid, and a real salon — regular_buyer
        accounts are product-only and never public (detail, services and
        available-slots all 404 for them, matching the list query's
        `.neq("salon_type", "regular_buyer")`).
        """
        return bool(
            salon.get("is_active")
            and salon.get("is_verified")
            and salon.get("registration_fee_paid")
            and salon.get("salon_type") != "regular_buyer"
        )

    def _public_salons_query(self, select: str = "*, vendor_join_requests(business_type)"):
        """
        Base query for public salon listings: active + verified + paid, and
        excluding regular_buyer (product-only) accounts that don't offer services.
        """
        return (
            self.db.table("salons")
            .select(select)
            .eq("is_active", True)
            .eq("is_verified", True)
            .eq("registration_fee_paid", True)
            .neq("salon_type", "regular_buyer")
        )

    async def _finalize_public_salons(self, salons: List[Dict[str, Any]]) -> None:
        """
        Shared post-processing for public salon lists: flatten the joined
        business_type, normalize city casing, and attach discount flags.
        """
        self.flatten_business_type(salons)
        self._normalize_salon_cities(salons)
        await self._attach_discount_flags(salons)
        await self._attach_vendor_coupons(salons)

    async def get_salon(
        self,
        salon_id: str,
        include_services: bool = False
    ) -> Dict[str, Any]:
        """
        Get salon by ID with optional related data.
        
        Args:
            salon_id: Salon ID
            include_services: Include salon services
            
        Returns:
            Salon data with optional relations
        """
        # Build select query. business_type lives on the vendor_join_request, not
        # the salons table, so join + flatten it (same pattern as the public list)
        # to keep the detail response consistent with the listing cards.
        select_parts = ["*", "vendor_join_requests(business_type)"]

        if include_services:
            select_parts.append("services(*)")

        select_query = ", ".join(select_parts)

        try:
            response = await db_exec(self.db.table("salons").select(select_query).eq("id", salon_id))

            # Check if we got results
            if not response.data or len(response.data) == 0:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Salon {salon_id} not found"
                )

            salon = response.data[0]
            self.flatten_business_type([salon])
            return salon
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error fetching salon {salon_id}: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to fetch salon details"
            )
    
    async def list_salons(self, params: SalonSearchParams) -> List[Dict[str, Any]]:
        """
        List salons with filtering and pagination.
        
        Args:
            params: Search/filter parameters
            
        Returns:
            List of salons matching criteria
        """
        # Select salon data with related RM and vendor profiles
        # Using simpler approach - fetch profiles separately if needed
        query = self.db.table("salons").select("*")
        
        # Apply filters
        if params.city:
            query = self._apply_city_filter(query, params.city)
        
        if params.state:
            query = query.eq("state", params.state)

        if params.is_active is not None:
            query = query.eq("is_active", params.is_active)
        
        if params.is_verified is not None:
            query = query.eq("is_verified", params.is_verified)
        
        if params.registration_fee_paid is not None:
            query = query.eq("registration_fee_paid", params.registration_fee_paid)
        
        # Text search (simple ILIKE for now)
        if params.search_term:
            # Note: Supabase doesn't support OR directly, need to filter client-side
            # or use RPC function. For now, search in business_name only
            query = query.ilike("business_name", f"%{params.search_term}%")
        
        # Pagination (postgrest's .range(start, end) treats `end` as exclusive)
        query = query.range(params.offset, params.offset + params.limit)
        
        # Default ordering
        query = query.order("created_at", desc=True)
        
        response = await db_exec(query)
        salons = response.data or []

        # Enrich salons with vendor and RM profile data
        await self._enrich_salon_profiles(salons)
        
        return salons
    
    async def _enrich_salon_profiles(self, salons: List[Dict[str, Any]]) -> None:
        """
        Enrich salons with vendor and RM profile information.
        Modifies salons list in-place.
        """
        if not salons:
            return
        
        # Collect unique vendor and RM IDs
        vendor_ids = [s.get("vendor_id") for s in salons if s.get("vendor_id")]
        rm_ids = [s.get("assigned_rm") for s in salons if s.get("assigned_rm")]
        
        # Fetch vendor profiles
        vendor_profiles = {}
        if vendor_ids:
            vendor_response = await db_exec(self.db.table("profiles").select("id, full_name").in_("id", vendor_ids))
            vendor_profiles = {p["id"]: p for p in (vendor_response.data or [])}

        # Fetch RM profiles with user data in single query
        rm_profiles = {}
        if rm_ids:
            rm_response = await db_exec(self.db.table("rm_profiles").select(
                "id, employee_id, profiles(id, full_name, email)"
            ).in_("id", rm_ids))
            
            # Map RM ID to profile data
            for rm in (rm_response.data or []):
                rm_profiles[rm["id"]] = rm
        
        # Enrich each salon
        for salon in salons:
            if salon.get("vendor_id") and salon["vendor_id"] in vendor_profiles:
                salon["profiles"] = vendor_profiles[salon["vendor_id"]]
            
            if salon.get("assigned_rm") in rm_profiles:
                salon["rm_profiles"] = rm_profiles[salon["assigned_rm"]]

    async def get_admin_overview(self, salon_id: str) -> Dict[str, Any]:
        """
        Everything the admin salon page shows: the salon with its owner and RM,
        the request it was approved from (and the RM who submitted it, who may
        differ from the RM assigned now), bookings, the owner's product orders
        and activity.
        """
        salon = await self.get_salon(salon_id)
        await self._enrich_salon_profiles([salon])

        onboarding = None
        if salon.get("join_request_id"):
            request_response = await db_exec(self.db.table("vendor_join_requests").select(
                "id, rm_id, status, request_type, business_type, owner_name, owner_email, owner_phone, "
                "documents, business_license, created_at, submitted_at, reviewed_at"
            ).eq("id", salon["join_request_id"]))
            if request_response.data:
                onboarding = request_response.data[0]
                rm_response = await db_exec(self.db.table("rm_profiles").select(
                    "id, employee_id, profiles(id, full_name, email)"
                ).eq("id", onboarding["rm_id"]))
                onboarding["rm"] = (rm_response.data or [None])[0]

        bookings_response = await db_exec(self.db.table("bookings").select(
            "id, booking_number, customer_id, booking_date, status, total_amount, created_at"
        ).eq("salon_id", salon_id).order("created_at", desc=True))
        bookings = bookings_response.data or []
        recent_bookings = bookings[:20]
        customer_ids = list({b["customer_id"] for b in recent_bookings})
        if customer_ids:
            customers_response = await db_exec(
                self.db.table("profiles").select("id, full_name").in_("id", customer_ids)
            )
            names = {p["id"]: p.get("full_name") for p in customers_response.data or []}
            for booking in recent_bookings:
                booking["customer_name"] = names.get(booking["customer_id"])

        orders = []
        if salon.get("vendor_id"):
            orders_response = await db_exec(self.db.table("product_orders").select(
                "id, order_number, status, payment_status, total_amount, created_at, product_order_items(product_name, quantity)"
            ).eq("user_id", salon["vendor_id"]).order("created_at", desc=True))
            orders = orders_response.data or []

        activity = await ActivityLogService.get_by_entity("salon", salon_id, limit=30)
        if onboarding:
            activity += await ActivityLogService.get_by_entity("vendor_request", onboarding["id"], limit=30)
        activity.sort(key=lambda log: log.get("created_at") or "", reverse=True)

        booked = [b for b in bookings if b["status"] in ("confirmed", "completed")]
        paid_orders = [o for o in orders if o.get("payment_status") == "completed"]
        return {
            "salon": salon,
            "onboarding": onboarding,
            "stats": {
                "total_bookings": len(bookings),
                "completed_bookings": sum(b["status"] == "completed" for b in bookings),
                "cancelled_bookings": sum(b["status"] == "cancelled" for b in bookings),
                "booking_value": sum(float(b.get("total_amount") or 0) for b in booked),
                "product_orders": len(paid_orders),
                "product_spend": sum(float(o.get("total_amount") or 0) for o in paid_orders),
            },
            "bookings": recent_bookings,
            "product_orders": orders,
            "activity": activity[:30],
        }
    
    async def get_nearby_salons(self, params: NearbySearchParams) -> List[Dict[str, Any]]:
        """
        Get salons near a location using PostGIS function.
        
        Args:
            params: Location and search parameters
            
        Returns:
            List of nearby salons with distance
        """
        # Call PostGIS function
        response = await db_exec(self.db.rpc("get_nearby_salons", {
            "user_lat": params.latitude,
            "user_lon": params.longitude,
            "radius_km": params.radius_km,
            "max_results": params.max_results
        }))
        
        salons = response.data or []
        
        # The RPC function returns neither salon_type nor the joined business_type,
        # so one secondary lookup covers both: excluding regular_buyer salons (they
        # can only buy products, not offer services) and giving the nearby cards the
        # same business_type badge as every other listing.
        if salons:
            salon_ids = [s["id"] for s in salons if s.get("id")]
            if salon_ids:
                type_response = await db_exec(
                    self.db.table("salons")
                    .select("id, salon_type, vendor_join_requests(business_type)")
                    .in_("id", salon_ids)
                )
                type_rows = type_response.data or []
                self.flatten_business_type(type_rows)

                regular_buyer_ids = {
                    row["id"] for row in type_rows
                    if row.get("salon_type") == "regular_buyer"
                }
                business_types = {row["id"]: row.get("business_type") for row in type_rows}

                salons = [s for s in salons if s["id"] not in regular_buyer_ids]
                for salon in salons:
                    salon["business_type"] = business_types.get(salon["id"])

        # Apply additional filters if provided
        if params.filters:
            if params.filters.is_active is not None:
                salons = [s for s in salons if s["is_active"] == params.filters.is_active]
            
            if params.filters.is_verified is not None:
                salons = [s for s in salons if s["is_verified"] == params.filters.is_verified]
            
            # Note: business_type column doesn't exist in salons table
            # Removed filter for business_type
        
        await self._attach_discount_flags(salons)
        return salons
    
    async def update_salon(
        self,
        salon_id: str,
        updates: Union[Dict[str, Any], SalonUpdate],
        admin_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Update salon fields (excluding protected fields).
        
        Args:
            salon_id: Salon ID
            updates: Fields to update
            admin_id: Optional admin making the update
            
        Returns:
            Updated salon data
        """
        # Protected fields
        protected_fields = {
            "id", "rm_id", "join_request_id", "created_at",
            "approved_at", "payment_verified_at"
        }
        
        # Normalize updates: accept Pydantic model or raw dict
        if isinstance(updates, SalonUpdate):
            updates_dict = updates.model_dump(exclude_unset=True)
        else:
            updates_dict = dict(updates)

        # Filter out protected fields
        safe_updates = {
            k: v for k, v in updates_dict.items()
            if k not in protected_fields
        }
        
        if not safe_updates:
            raise ValueError("No valid fields to update")

        if "city" in safe_updates:
            safe_updates["city"] = normalize_city_name(safe_updates["city"])
        
        response = await db_exec(self.db.table("salons").update(
            safe_updates
        ).eq("id", salon_id))
        
        if not response.data:
            raise ValueError("Salon not found or update failed")
        
        logger.info(f"Salon {salon_id} updated: {list(safe_updates.keys())}")

        if LIVE_FLAGS & safe_updates.keys():
            await RMNotifications(self.db).salon_live_if_ready(salon_id)
        
        return response.data[0]
    
    async def deactivate_salon(self, salon_id: str, reason: Optional[str] = None) -> Dict[str, Any]:
        """
        Deactivate salon (set is_active = False).
        
        Args:
            salon_id: Salon ID
            reason: Optional deactivation reason
            
        Returns:
            Updated salon
        """
        updates = {"is_active": False}
        
        if reason:
            updates["deactivation_reason"] = reason
        
        response = await db_exec(self.db.table("salons").update(updates).eq("id", salon_id))
        
        if not response.data:
            raise ValueError("Salon not found")
        
        logger.info(f"Salon {salon_id} deactivated")
        
        return response.data[0]
    
    async def delete_salon(self, salon_id: str, hard_delete: bool = False) -> Dict[str, Any]:
        """
        Delete salon (soft delete by default, hard delete if specified).
        
        Args:
            salon_id: Salon ID
            hard_delete: If True, permanently delete from database
            
        Returns:
            Success message or deleted salon data
        """
        if hard_delete:
            # Hard delete - remove from database
            await db_exec(self.db.table("salons").delete().eq("id", salon_id))
            
            logger.warning(f"Salon {salon_id} permanently deleted")
            
            return {"message": "Salon permanently deleted", "salon_id": salon_id}
        
        else:
            # Soft delete - deactivate
            return await self.deactivate_salon(salon_id, reason="Deleted by admin")
    
    async def get_public_salons(
        self,
        limit: int = 50,
        offset: int = 0,
        city: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """
        Get all public salons (active, verified, and payment completed).
        
        This is the main endpoint for public salon listing - shows only salons that are:
        - is_active = true (salon is operational)
        - is_verified = true (admin approved)
        - registration_fee_paid = true (payment completed)
        
        Args:
            limit: Maximum number of results (1-100)
            offset: Pagination offset
            city: Optional city filter
            
        Returns:
            List of public salons with basic info
        """
        query = self._public_salons_query()
        query = self._apply_city_filter(query, city)

        # Pagination and ordering (postgrest's .range(start, end) treats `end` as exclusive)
        query = (
            query
            .order("created_at", desc=True)
            .range(offset, offset + limit)
        )

        response = await db_exec(query)
        salons = response.data or []

        await self._finalize_public_salons(salons)

        logger.info(f" Retrieved {len(salons)} public salons (offset={offset}, limit={limit}, city={city})")

        return salons
    
    async def search_salons_by_query(
        self,
        query_text: Optional[str] = None,
        city: Optional[str] = None,
        state: Optional[str] = None,
        service_type: Optional[str] = None,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """
        Search salons by text query and filters.
        
        Only searches within public salons (active, verified, paid).
        
        Args:
            query_text: Search term for salon name
            city: Filter by city
            state: Filter by state
            service_type: Filter by business type
            limit: Maximum results
            
        Returns:
            List of matching salons
        """
        # Build a fresh filtered base query. Callers get their own instance each
        # time so the name/city text variants below don't share mutable state.
        def base_query():
            q = self._public_salons_query()
            q = self._apply_city_filter(q, city)
            if state:
                q = q.eq("state", state)
            # business_type is NOT a salons column (it lives on the joined
            # vendor_join_request), so it can't be filtered here — it's applied
            # in Python after the embed is flattened, below.
            return q.order("created_at", desc=True).limit(limit)

        term = (query_text or "").strip()
        if term:
            # A single search box has to serve both "find a salon by name" and
            # "show salons in <city>", so match either. postgrest 0.13.x has no
            # cross-column OR helper, so run each side and merge (dedupe by id,
            # preserve created_at desc order). Lists are small, so this is cheap.
            name_rows = (await db_exec(base_query().ilike("business_name", f"%{term}%"))).data or []
            city_rows = (await db_exec(base_query().ilike("city", f"%{term}%"))).data or []

            merged: Dict[str, Any] = {}
            for row in [*name_rows, *city_rows]:
                rid = row.get("id")
                if rid and rid not in merged:
                    merged[rid] = row
            salons = sorted(
                merged.values(),
                key=lambda s: s.get("created_at") or "",
                reverse=True,
            )[:limit]
        else:
            salons = (await db_exec(base_query())).data or []

        await self._finalize_public_salons(salons)

        if service_type:
            salons = [s for s in salons if s.get("business_type") == service_type]

        logger.info(f"Search returned {len(salons)} salons (query='{query_text}', city={city})")

        return salons
    
    async def get_related_salons(self, salon_id: str, limit: int = 10) -> List[Dict[str, Any]]:
        """
        Get salons related to the given salon, for the "Related Salons" section
        on the salon detail page.

        Relevance is tiered so the section is always populated when possible:
          1. Same city (most relevant), ordered by rating.
          2. Same state, ordered by rating (backfill).
          3. Any other public salon, ordered by rating (final backfill).

        The source salon itself is always excluded. Only public-visible salons
        (active + verified + paid, non regular_buyer) are returned.

        Args:
            salon_id: The salon being viewed.
            limit: Maximum number of related salons to return.

        Returns:
            List of public salon dicts (same shape as get_public_salons).
        """
        # Fetch just the fields needed to drive relevance.
        base = await self.get_salon(salon_id)
        city = base.get("city")
        state = base.get("state")

        collected: List[Dict[str, Any]] = []
        seen_ids = {salon_id}

        def _take(salons: List[Dict[str, Any]]) -> None:
            for salon in salons:
                if salon.get("id") in seen_ids:
                    continue
                seen_ids.add(salon["id"])
                collected.append(salon)

        async def _fetch_tier(apply_filter) -> List[Dict[str, Any]]:
            remaining = limit - len(collected)
            if remaining <= 0:
                return []
            query = self._public_salons_query()
            query = apply_filter(query)
            query = query.not_.in_("id", list(seen_ids))
            # Highest-rated first; over-fetch a little so excluded ids don't
            # leave the section short.
            query = query.order("average_rating", desc=True).limit(remaining)
            response = await db_exec(query)
            return response.data or []

        # Tier 1: same city.
        if city:
            _take(await _fetch_tier(lambda q: self._apply_city_filter(q, city)))

        # Tier 2: same state.
        if state and len(collected) < limit:
            _take(await _fetch_tier(lambda q: q.eq("state", state)))

        # Tier 3: any other public salon.
        if len(collected) < limit:
            _take(await _fetch_tier(lambda q: q))

        await self._finalize_public_salons(collected)

        logger.info(f"Retrieved {len(collected)} related salons for {salon_id} (city={city})")

        return collected

    async def get_salon_services(self, salon_id: str) -> List[Dict[str, Any]]:
        """
        Get all active services for a salon with category information.
        
        Args:
            salon_id: Salon ID
            
        Returns:
            List of services with category data
            
        Raises:
            ValueError: If salon not found or not public
        """
        # First verify salon exists and is public
        salon = await self.get_salon(salon_id)

        if not self.is_publicly_visible(salon):
            # HTTPException, not ValueError: nothing maps ValueError to a
            # status, so a hidden salon's /services used to answer 500.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Salon not available",
            )
        
        # Get services from database with category and subcategory join.
        # service_subcategories is the DEEPEST taxonomy node the service points at
        # (a level-2 subcategory or a level-3 sub-subcategory).
        response = await db_exec(self.db.table("services").select(
            "*, service_categories(id, name, icon_url), "
            "service_subcategories(id, name, icon_url, parent_category_id, parent_subcategory_id)"
        ).eq("salon_id", salon_id).eq("is_active", True).order("category_id"))

        services = response.data or []

        await self._attach_taxonomy_path(services)

        logger.info(f"Retrieved {len(services)} services for salon {salon_id}")

        return services

    async def _attach_taxonomy_path(self, services: List[Dict[str, Any]]) -> None:
        """
        Add a normalized 3-slot ``taxonomy`` to each service so clients can group
        uniformly regardless of depth:

            {"category": {...}|None,
             "subcategory": {...}|None,        # the level-2 node
             "sub_subcategory": {...}|None}    # the level-3 node, if any

        The embedded ``service_subcategories`` is the deepest node; when it is a
        level-3 node we resolve its level-2 parent so the middle slot is populated.
        """
        if not services:
            return

        def _slim(node):
            if not node:
                return None
            return {
                "id": node.get("id"),
                "name": node.get("name"),
                "icon_url": node.get("icon_url"),
            }

        # Collect level-2 parents we need to resolve for level-3 leaves.
        parent_ids = {
            leaf["parent_subcategory_id"]
            for s in services
            if (leaf := s.get("service_subcategories")) and leaf.get("parent_subcategory_id")
        }
        parents_by_id = {}
        if parent_ids:
            parents = await db_exec(self.db.table("service_subcategories").select(
                "id, name, icon_url"
            ).in_("id", list(parent_ids)))
            parents_by_id = {p["id"]: p for p in (parents.data or [])}

        for s in services:
            leaf = s.get("service_subcategories")
            if leaf and leaf.get("parent_subcategory_id"):
                # Leaf is a level-3 sub-subcategory.
                s["taxonomy"] = {
                    "category": _slim(s.get("service_categories")),
                    "subcategory": _slim(parents_by_id.get(leaf["parent_subcategory_id"])),
                    "sub_subcategory": _slim(leaf),
                }
            else:
                # Leaf is a level-2 subcategory (or absent).
                s["taxonomy"] = {
                    "category": _slim(s.get("service_categories")),
                    "subcategory": _slim(leaf),
                    "sub_subcategory": None,
                }
