import pytest
from sqlalchemy import update

from anymob.db import Session, uid
from anymob.models import Brand, Classified


async def phone_brand(market):
    async with Session.begin() as db:
        brand = Brand(id=uid(), name="Samsung", slug="samsung", category_ids=[market["category"]])
        db.add(brand)
    return brand.id


def ad_payload(market, brand_id, **extra):
    return {
        "title": "Samsung Galaxy A15 128GB",
        "slug": "samsung-galaxy-a15-" + uid()[:8],
        "categoryId": market["category"],
        "brandId": brand_id,
        "description": "Lightly used, box and charger included.",
        "price": 32000,
        "city": "Lahore",
        **extra,
    }


@pytest.mark.asyncio
async def test_ad_keeps_brand_model_pta_and_ram(client, market):
    brand_id = await phone_brand(market)
    headers = market["buyer"]["headers"]
    created = await client.post(
        "/api/v1/me/ads",
        headers=headers,
        json=ad_payload(market, brand_id, model="Galaxy A15", ptaStatus="patched", ram="6 GB"),
    )
    assert created.status_code == 201, created.text
    ad = created.json()
    assert (ad["brandId"], ad["model"], ad["ptaStatus"], ad["ram"]) == (
        brand_id,
        "Galaxy A15",
        "patched",
        "6GB",
    )

    # An edit replaces the device details and keeps them out of the column fields.
    edited = await client.put(
        f"/api/v1/me/ads/{ad['id']}",
        headers=headers,
        json=ad_payload(
            market, brand_id, slug=ad["slug"], model="Galaxy A15 5G", ptaStatus="approved", ram="8GB"
        ),
    )
    assert edited.status_code == 200, edited.text
    assert (edited.json()["model"], edited.json()["ptaStatus"], edited.json()["ram"]) == (
        "Galaxy A15 5G",
        "approved",
        "8GB",
    )
    mine = (await client.get("/api/v1/me/ads", headers=headers)).json()["items"]
    assert mine[0]["ptaStatus"] == "approved"


@pytest.mark.asyncio
async def test_ad_device_fields_are_validated(client, market):
    brand_id = await phone_brand(market)
    headers = market["buyer"]["headers"]
    for extra in ({"ptaStatus": "unknown"}, {"ram": "lots"}, {"model": "x" * 81}):
        response = await client.post(
            "/api/v1/me/ads", headers=headers, json=ad_payload(market, brand_id, **extra)
        )
        assert response.status_code == 422, extra
    # Older clients that send none of the new fields still work.
    plain = await client.post("/api/v1/me/ads", headers=headers, json=ad_payload(market, None))
    assert plain.status_code == 201
    assert plain.json()["ptaStatus"] == "not_applicable"


@pytest.mark.asyncio
async def test_public_ads_filter_by_brand(client, market):
    brand_id = await phone_brand(market)
    headers = market["buyer"]["headers"]
    branded = (await client.post("/api/v1/me/ads", headers=headers, json=ad_payload(market, brand_id))).json()
    other = (await client.post("/api/v1/me/ads", headers=headers, json=ad_payload(market, None))).json()
    async with Session.begin() as db:
        await db.execute(
            update(Classified).where(Classified.id.in_([branded["id"], other["id"]])).values(status="active")
        )
    everything = (await client.get("/api/v1/ads")).json()
    assert everything["total"] == 2
    filtered = (await client.get("/api/v1/ads", params={"brandId": brand_id})).json()
    assert [item["id"] for item in filtered["items"]] == [branded["id"]]


@pytest.mark.asyncio
async def test_public_ads_filter_by_featured(client, market):
    headers = market["buyer"]["headers"]
    ids = [
        (await client.post("/api/v1/me/ads", headers=headers, json=ad_payload(market, None))).json()["id"]
        for _ in range(3)
    ]
    async with Session.begin() as db:
        await db.execute(update(Classified).where(Classified.id.in_(ids)).values(status="active"))
        featured = await db.get(Classified, ids[0])
        featured.data = {**featured.data, "isFeatured": True}
    only_featured = (await client.get("/api/v1/ads", params={"featured": "true", "pageSize": 12})).json()
    assert [item["id"] for item in only_featured["items"]] == [ids[0]]
    regular = (await client.get("/api/v1/ads", params={"featured": "false", "pageSize": 12})).json()
    assert sorted(item["id"] for item in regular["items"]) == sorted(ids[1:])
