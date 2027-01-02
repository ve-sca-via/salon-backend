"""
Integration tests for banner channels and service tiles against a real local
Supabase stack (migration 20270103000000_banner_channels_and_service_tiles).

The mocked suites fake the embedded business-type filter and the CHECK
constraints, so those are proven here.
"""
import uuid

import pytest

from app.core.config import settings

pytestmark = pytest.mark.integration

API = settings.API_PREFIX


@pytest.fixture()
def typed_salon(service_client, make_user, make_salon):
    """A public salon of the given business type, in a city of its own."""
    city = f"Itest{uuid.uuid4().hex[:8]}"
    request_ids = []

    def _make(business_type, **extra):
        rm = make_user(role="relationship_manager")
        service_client.table("rm_profiles").upsert({"id": rm["id"]}).execute()
        request = service_client.table("vendor_join_requests").insert({
            "rm_id": rm["id"], "business_name": "Itest", "business_type": business_type,
            "owner_name": "Itest Owner", "owner_email": "owner@example.com", "owner_phone": "9876543210",
            "business_address": "1 Test Street", "city": city, "state": "Test State", "pincode": "560001",
            "status": "approved",
        }).execute().data[0]
        request_ids.append(request["id"])
        return make_salon(city=city, join_request_id=request["id"], is_active=True, is_verified=True,
                          registration_fee_paid=True, **extra)

    _make.city = city
    yield _make
    for rid in request_ids:
        service_client.table("salons").delete().eq("join_request_id", rid).execute()
        service_client.table("vendor_join_requests").delete().eq("id", rid).execute()


def test_salon_listing_filters_by_business_type(integration_client, typed_salon):
    spa, unisex, clinic = typed_salon("spa"), typed_salon("unisex_salon"), typed_salon("clinic")

    def listed(**params):
        r = integration_client.get(f"{API}/salons/public", params={"city": typed_salon.city, **params})
        assert r.status_code == 200, r.text
        return {s["id"]: s["business_type"] for s in r.json()["salons"]}

    assert listed(business_type="spa") == {spa["id"]: "spa"}
    assert set(listed(business_type="spa,unisex_salon")) == {spa["id"], unisex["id"]}
    assert set(listed()) == {spa["id"], unisex["id"], clinic["id"]}
    # The filter runs in the database, so a page is full of matches.
    assert list(listed(business_type="clinic", limit=1)) == [clinic["id"]]


def test_service_tile_appears_with_its_first_salon(service_client, integration_client, typed_salon):
    name = f"itest {uuid.uuid4().hex[:6]}"
    service_client.table("service_tiles").insert({"name": name, "business_types": ["barber_shop"]}).execute()

    def tile():
        tiles = integration_client.get(f"{API}/service-tiles").json()["tiles"]
        return next((t for t in tiles if t["name"] == name), None)

    try:
        before = (tile() or {"salon_count": 0})["salon_count"]
        typed_salon("barber_shop")
        assert tile()["salon_count"] == before + 1
    finally:
        service_client.table("service_tiles").delete().eq("name", name).execute()


def test_banner_channels_are_stored_and_checked(service_client, integration_client):
    row = {"image_url": "https://x/a.jpg", "title": f"itest {uuid.uuid4().hex[:6]}", "placement": "vendor_home"}
    for bad in ([], ["tv"]):
        with pytest.raises(Exception, match="banners_channels_check"):
            service_client.table("banners").insert({**row, "channels": bad}).execute()

    banner = service_client.table("banners").insert({**row, "channels": ["partner-app"]}).execute().data[0]
    try:
        def titles(app):
            r = integration_client.get(f"{API}/banners", params={"placement": "vendor_home"},
                                       headers={"X-Client-App": app})
            return [b["title"] for b in r.json()["banners"]]

        assert row["title"] in titles("partner-app")
        assert row["title"] not in titles("web")
    finally:
        service_client.table("banners").delete().eq("id", banner["id"]).execute()
