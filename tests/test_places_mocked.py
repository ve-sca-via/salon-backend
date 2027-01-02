"""
Tests for the location picker's place search (Google Places behind our API).

No marker -> runs in the fast (no-stack) job. Google is never called: httpx gets
a mock transport, so the real request we would send is what gets checked.
"""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.services import places_service as module

PLACES = f"{settings.API_PREFIX}/location/places"
SESSION = "3f2b8c1e-0c56-4c8e-9a51-0d5f0c1f7a11"

LALPUR = {
    "suggestions": [
        {"placePrediction": {
            "placeId": "ChIJlalpur",
            "structuredFormat": {
                "mainText": {"text": "Lalpur"},
                "secondaryText": {"text": "Ranchi, Jharkhand"},
            },
        }},
        {"placePrediction": {
            "placeId": "ChIJindia",
            "structuredFormat": {"mainText": {"text": "Somewhere"}},
        }},
    ]
}


@pytest.fixture()
def api(app):
    return TestClient(app)


@pytest.fixture()
def google(monkeypatch):
    """Answers in place of Google, and records the requests it was sent."""
    handle = type("Google", (), {"requests": [], "answer": httpx.Response(200, json={})})()

    def respond(request):
        handle.requests.append(request)
        if isinstance(handle.answer, Exception):
            raise handle.answer
        return handle.answer

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        module.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )
    monkeypatch.setattr(settings, "GOOGLE_MAPS_API_KEY", "test-key")
    return handle


def test_search_returns_suggestions(api, google):
    google.answer = httpx.Response(200, json=LALPUR)

    r = api.get(PLACES, params={"q": "lalp", "session": SESSION, "lat": 23.35, "lon": 85.32})

    assert r.status_code == 200, r.text
    assert r.json()["places"] == [
        {"place_id": "ChIJlalpur", "name": "Lalpur", "area": "Ranchi, Jharkhand"},
        {"place_id": "ChIJindia", "name": "Somewhere", "area": None},
    ]
    sent = google.requests[0]
    assert str(sent.url) == "https://places.googleapis.com/v1/places:autocomplete"
    assert sent.headers["X-Goog-Api-Key"] == "test-key"
    body = json.loads(sent.content)
    assert body["sessionToken"] == SESSION
    assert body["includedRegionCodes"] == ["in"]
    assert body["locationBias"]["circle"]["center"] == {"latitude": 23.35, "longitude": 85.32}


def test_search_without_matches_or_position(api, google):
    r = api.get(PLACES, params={"q": "zzzz", "session": SESSION})

    assert r.status_code == 200, r.text
    assert r.json()["places"] == []
    assert "locationBias" not in json.loads(google.requests[0].content)


def test_details_returns_coordinates(api, google):
    google.answer = httpx.Response(200, json={
        "formattedAddress": "Lalpur, Ranchi, Jharkhand, India",
        "location": {"latitude": 23.37, "longitude": 85.33},
    })

    r = api.get(f"{PLACES}/ChIJlalpur", params={"session": SESSION})

    assert r.status_code == 200, r.text
    assert (r.json()["latitude"], r.json()["longitude"]) == (23.37, 85.33)
    sent = google.requests[0]
    assert sent.url.path == "/v1/places/ChIJlalpur"
    assert sent.url.params["sessionToken"] == SESSION
    # displayName here would move every pick to a more expensive SKU.
    assert sent.headers["X-Goog-FieldMask"] == "location,formattedAddress"


def test_details_unknown_place_is_404(api, google):
    google.answer = httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
    assert api.get(f"{PLACES}/ChIJgone", params={"session": SESSION}).status_code == 404


@pytest.mark.parametrize("answer", [
    httpx.Response(403, json={"error": {"message": "API key not valid"}}),
    httpx.ConnectTimeout("slow"),
])
@pytest.mark.parametrize("path, params", [("", {"q": "lalpur"}), ("/ChIJlalpur", {})])
def test_google_failure_is_503_without_details(api, google, answer, path, params):
    google.answer = answer
    r = api.get(f"{PLACES}{path}", params={**params, "session": SESSION})
    assert r.status_code == 503, r.text
    assert "key" not in r.text


def test_missing_key_is_503(api, google, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_MAPS_API_KEY", "")
    assert api.get(PLACES, params={"q": "lalpur", "session": SESSION}).status_code == 503
    assert google.requests == []


@pytest.mark.parametrize("path, params", [
    ("", {"q": "l", "session": SESSION}),
    ("", {"q": "lalpur"}),
    ("", {"q": "lalpur", "session": "not a token!"}),
    ("/bad.id", {"session": SESSION}),
])
def test_bad_input_never_reaches_google(api, google, path, params):
    assert api.get(f"{PLACES}{path}", params=params).status_code == 422
    assert google.requests == []
