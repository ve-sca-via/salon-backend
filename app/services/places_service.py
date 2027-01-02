"""
Place search for the location picker, on Google Places API (New).

Proxied through the backend so the API key never ships in an app or a web page.
Nominatim (geocoding.py) can't do this job: its usage policy forbids autocomplete.

Billing: suggestions are free when they share a session token with the Place
Details call that ends the search, so both calls take the client's token. The
details field mask stays on `location` and `formattedAddress`; adding
`displayName` would move the call to a more expensive SKU.
"""
import logging
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

BASE_URL = "https://places.googleapis.com/v1"
REQUEST_TIMEOUT_SECONDS = 5.0
#: The widest bias Google accepts. A bias only ranks; far places still match.
BIAS_RADIUS_METERS = 50000.0


class PlacesUnavailable(Exception):
    """Google could not be asked: no key, no connection, or it refused the call."""


class PlacesService:
    async def autocomplete(
        self,
        query: str,
        session_token: str,
        lat: Optional[float] = None,
        lon: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Places in India matching what the user has typed so far."""
        body: Dict[str, Any] = {
            "input": query,
            "sessionToken": session_token,
            "includedRegionCodes": ["in"],
            "languageCode": "en",
        }
        if lat is not None and lon is not None:
            body["locationBias"] = {
                "circle": {
                    "center": {"latitude": lat, "longitude": lon},
                    "radius": BIAS_RADIUS_METERS,
                }
            }

        response = await self._request("POST", "/places:autocomplete", json=body)
        self._raise_for_failure(response)

        places = []
        for suggestion in response.json().get("suggestions", []):
            prediction = suggestion["placePrediction"]
            text = prediction["structuredFormat"]
            places.append({
                "place_id": prediction["placeId"],
                "name": text["mainText"]["text"],
                "area": text.get("secondaryText", {}).get("text"),
            })
        return places

    async def details(self, place_id: str, session_token: str) -> Optional[Dict[str, Any]]:
        """Coordinates of a chosen place, or None if Google doesn't know the id."""
        response = await self._request(
            "GET",
            f"/places/{place_id}",
            params={"sessionToken": session_token, "languageCode": "en"},
            headers={"X-Goog-FieldMask": "location,formattedAddress"},
        )
        if response.status_code == 404:
            return None
        self._raise_for_failure(response)

        place = response.json()
        return {
            "place_id": place_id,
            "address": place.get("formattedAddress"),
            "latitude": place["location"]["latitude"],
            "longitude": place["location"]["longitude"],
        }

    async def _request(self, method: str, path: str, headers=None, **kwargs) -> httpx.Response:
        if not settings.GOOGLE_MAPS_API_KEY:
            logger.error("Place search called but GOOGLE_MAPS_API_KEY is not set")
            raise PlacesUnavailable()
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
                return await client.request(
                    method,
                    f"{BASE_URL}{path}",
                    headers={"X-Goog-Api-Key": settings.GOOGLE_MAPS_API_KEY, **(headers or {})},
                    **kwargs,
                )
        except httpx.HTTPError as e:
            logger.error(f"Google Places unreachable: {type(e).__name__}: {e}")
            raise PlacesUnavailable() from e

    @staticmethod
    def _raise_for_failure(response: httpx.Response) -> None:
        if response.status_code != 200:
            logger.error(f"Google Places returned HTTP {response.status_code}: {response.text[:300]}")
            raise PlacesUnavailable()


places_service = PlacesService()
