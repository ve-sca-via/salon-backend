from typing import Optional

from fastapi import APIRouter, HTTPException, Path, Query, Depends, Request
from supabase import Client

from app.core.database import get_db_client
from app.core.rate_limit import limiter, RateLimits
from app.services.geocoding import geocoding_service
from app.services.pincode_service import pincode_service
from app.services.places_service import PlacesUnavailable, places_service
from app.services.salon_service import SalonService, NearbySearchParams
from app.schemas import (
    NearbySalonsResponse,
    PlaceDetailsResponse,
    PlaceSearchResponse,
)


router = APIRouter(prefix="/location", tags=["location"])


def get_salon_service(db: Client = Depends(get_db_client)) -> SalonService:
    """Dependency injection for SalonService"""
    return SalonService(db_client=db)


@router.get("/reverse-geocode")
async def reverse_geocode(
    lat: float = Query(..., description="Latitude"),
    lon: float = Query(..., description="Longitude")
):
    """
    Convert coordinates to address
    """
    address = await geocoding_service.reverse_geocode(lat, lon)

    if not address:
        raise HTTPException(status_code=404, detail="Location not found")

    return {"address": address, "latitude": lat, "longitude": lon}


@router.get("/pincode/{pincode}")
async def verify_pincode(pincode: str):
    """
    Resolve an Indian PIN to its district and state (via India Post).

    Public and unauthenticated, like the other lookups here: the RM salon form
    calls it while the owner is still typing, to fill in City/State and to warn
    when the entered city doesn't match the PIN.

    Always 200 except for a malformed PIN. `valid` is the answer:
    `true` (known), `false` (no such PIN), or `null` when India Post could not be
    reached - in which case the form carries on rather than blocking a submission
    on a third party's uptime.
    """
    result = await pincode_service.lookup(pincode)

    if result.valid is False and result.error:
        # Malformed rather than unknown - that's a client mistake, not a fact.
        raise HTTPException(status_code=422, detail=result.error)

    return {
        "pincode": result.pincode,
        "valid": result.valid,
        "city": result.city,
        "state": result.state,
        "district": result.district,
        "localities": result.localities,
    }


# Google's limits: URL-safe, at most 36 characters. A UUID fits.
SESSION_TOKEN = Query(
    ...,
    pattern=r"^[A-Za-z0-9_-]{1,36}$",
    description="UUID made by the client: one per search, from the first letter typed to the place picked",
)
PLACE_SEARCH_DOWN = "Place search is unavailable right now. Please try again."


@router.get("/places", response_model=PlaceSearchResponse)
@limiter.limit(RateLimits.PLACE_SEARCH)
async def search_places(
    request: Request,
    q: str = Query(..., min_length=2, max_length=100, description="What the user has typed"),
    session: str = SESSION_TOKEN,
    lat: Optional[float] = Query(None, ge=-90, le=90, description="Rank places near here first"),
    lon: Optional[float] = Query(None, ge=-180, le=180),
):
    """
    Suggest places in India for the location picker.

    Google requires the text "Google Maps" next to the suggestions, and does not
    allow storing the list.
    """
    try:
        return {"places": await places_service.autocomplete(q, session, lat, lon)}
    except PlacesUnavailable:
        raise HTTPException(status_code=503, detail=PLACE_SEARCH_DOWN)


@router.get("/places/{place_id}", response_model=PlaceDetailsResponse)
@limiter.limit(RateLimits.PLACE_DETAILS)
async def get_place(
    request: Request,
    place_id: str = Path(..., pattern=r"^[A-Za-z0-9_-]{1,500}$"),
    session: str = SESSION_TOKEN,
):
    """
    Coordinates of the place the user picked. Ends the search session, so the
    client needs a new session token for its next search.

    Google allows keeping the coordinates for up to 30 days.
    """
    try:
        place = await places_service.details(place_id, session)
    except PlacesUnavailable:
        raise HTTPException(status_code=503, detail=PLACE_SEARCH_DOWN)
    if not place:
        raise HTTPException(status_code=404, detail="Place not found")
    return place


@router.get("/salons/nearby", response_model=NearbySalonsResponse)
async def get_salons_nearby(
    lat: float = Query(..., description="User latitude"),
    lon: float = Query(..., description="User longitude"),
    radius: float = Query(10.0, description="Search radius in kilometers", ge=0.5, le=50),
    limit: int = Query(50, description="Maximum results", ge=1, le=100),
    salon_service: SalonService = Depends(get_salon_service)
):
    """
    Get salons near the specified location (canonical nearby-salons endpoint).

    Delegates to SalonService.get_nearby_salons, which uses the PostGIS
    `get_nearby_salons` function and returns the same card data as the
    public listing, nearest first.
    """
    salons = await salon_service.get_nearby_salons(
        NearbySearchParams(
            latitude=lat,
            longitude=lon,
            radius_km=radius,
            max_results=limit,
        )
    )

    return {
        "salons": salons,
        "count": len(salons),
        "query": {
            "latitude": lat,
            "longitude": lon,
            "radius_km": radius
        }
    }
