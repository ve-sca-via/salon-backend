"""
Mocked tests for the home page's service tiles (GET /service-tiles and the
admin CRUD) and the salon listing's business_type parameter. The embedded
filter itself runs against a real database in test_integration_appearance.py.

No marker -> runs in the fast (no-stack) job.
"""
import uuid

import pytest

from app.core.config import settings
from tests.test_product_mocked import pr  # noqa: F401  (fixture)

TILES = f"{settings.API_PREFIX}/service-tiles"
ADMIN = f"{TILES}/admin"


def _tile(pr, name, types, **fields):
    row = {"id": str(uuid.uuid4()), "name": name, "image_url": None, "business_types": types,
           "sort_order": len(pr.db.table("service_tiles").rows), "is_active": True, **fields}
    pr.db.table("service_tiles").rows.append(row)
    return row


def _salon(pr, business_type, **fields):
    pr.db.table("salons").rows.append({
        "id": str(uuid.uuid4()), "is_active": True, "is_verified": True, "registration_fee_paid": True,
        "salon_type": "salon", "vendor_join_requests": {"business_type": business_type}, **fields,
    })


def test_public_tiles_count_public_salons_and_skip_empty_or_hidden(pr):
    _salon(pr, "spa")
    _salon(pr, "salon")
    _salon(pr, "unisex_salon")
    _salon(pr, "clinic", is_verified=False)
    _tile(pr, "Salons", ["salon", "unisex_salon"])
    _tile(pr, "Spa", ["spa"])
    _tile(pr, "Clinics", ["clinic"])
    _tile(pr, "Hidden spa", ["spa"], is_active=False)

    tiles = pr.client.get(TILES).json()["tiles"]
    assert [(t["name"], t["salon_count"]) for t in tiles] == [("Salons", 2), ("Spa", 1)]


def test_admin_sees_every_tile(pr):
    pr.login_admin()
    _tile(pr, "Clinics", ["clinic"])
    _tile(pr, "Hidden", ["spa"], is_active=False)
    assert [t["name"] for t in pr.client.get(ADMIN).json()["tiles"]] == ["Clinics", "Hidden"]


def test_admin_creates_edits_reorders_and_deletes(pr):
    pr.login_admin()
    first = _tile(pr, "Spa", ["spa"], image_url="https://x/spa.jpg")

    r = pr.client.post(ADMIN, json={"name": " Barbers ", "business_types": ["barber_shop", "barber_shop"]})
    assert r.status_code == 200, r.text
    tile = r.json()["tile"]
    assert (tile["name"], tile["business_types"], tile["sort_order"]) == ("Barbers", ["barber_shop"], 1)

    r = pr.client.put(f"{ADMIN}/{first['id']}", json={"image_url": None, "name": ""})
    assert (r.json()["tile"]["image_url"], r.json()["tile"]["name"]) == (None, "Spa")

    r = pr.client.put(f"{ADMIN}/reorder", json={"orders": [
        {"id": tile["id"], "sort_order": 0}, {"id": first["id"], "sort_order": 1}]})
    assert [t["name"] for t in r.json()["tiles"]] == ["Barbers", "Spa"]

    assert pr.client.delete(f"{ADMIN}/{tile['id']}").status_code == 200
    assert pr.client.delete(f"{ADMIN}/{tile['id']}").status_code == 404


def test_tile_names_are_unique(pr):
    pr.login_admin()
    spa, salons = _tile(pr, "Spa", ["spa"]), _tile(pr, "Salons", ["salon"])
    assert pr.client.post(ADMIN, json={"name": "Spa", "business_types": ["spa"]}).status_code == 409
    assert pr.client.put(f"{ADMIN}/{salons['id']}", json={"name": "Spa"}).status_code == 409
    assert pr.client.put(f"{ADMIN}/{spa['id']}", json={"name": "Spa"}).status_code == 200


@pytest.mark.parametrize("body", [
    {"name": "Spa", "business_types": []},
    {"name": "Spa", "business_types": ["skin_care"]},
    {"name": "  ", "business_types": ["spa"]},
])
def test_create_rejects_bad_tiles(pr, body):
    pr.login_admin()
    assert pr.client.post(ADMIN, json=body).status_code == 422


def test_admin_endpoints_need_a_login(pr):
    assert pr.client.get(ADMIN).status_code in (401, 403)
    assert pr.client.post(ADMIN, json={"name": "Spa", "business_types": ["spa"]}).status_code in (401, 403)


def test_salon_listing_rejects_unknown_business_type(pr):
    url = f"{settings.API_PREFIX}/salons/public"
    assert pr.client.get(url, params={"business_type": "spa,nails"}).status_code == 422
