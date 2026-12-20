"""Featured rails show only what an admin featured, and pins never outlive featuring."""

import pytest
from sqlalchemy import update

from anymob.db import Session
from anymob.models import Classified, Product

pytestmark = pytest.mark.asyncio


async def homepage_ids(client):
    body = (await client.get("/api/v1/homepage")).json()
    return [s["id"] for s in body["shops"]], [p["id"] for p in body["products"]], body


async def feature_store(client, market, shop_id, action="feature"):
    response = await client.post(
        f"/api/v1/admin/vendors/{shop_id}/action",
        headers=market["admin"]["headers"],
        json={"action": action, "note": "Homepage curation"},
    )
    assert response.status_code == 200, response.text


async def feature_listing(client, market, kind, id, featured=True):
    response = await client.post(
        f"/api/v1/admin/catalog/{kind}/{id}/feature",
        headers=market["admin"]["headers"],
        json={"featured": featured},
    )
    assert response.status_code == 200, response.text


async def homepage_settings(client, market):
    body = (await client.get("/api/v1/admin/settings", headers=market["admin"]["headers"])).json()
    return body["homepage"]["value"], body["homepage"]["version"]


async def save_pins(client, market, stores=(), products=()):
    value, version = await homepage_settings(client, market)
    return await client.put(
        "/api/v1/admin/settings/homepage",
        headers=market["admin"]["headers"],
        json={
            "version": version,
            "value": {**value, "pinnedStoreIds": list(stores), "pinnedProductIds": list(products)},
        },
    )


async def test_rails_hold_only_admin_featured_stores_and_products(client, market):
    vendor, other = market["vendor"], market["vendor2"]
    # Public, but nothing featured yet: the rails are empty rather than filled with whatever is live.
    assert (await homepage_ids(client))[:2] == ([], [])

    await feature_store(client, market, vendor["shop"])
    await feature_listing(client, market, "products", vendor["product"])
    shops, products, body = await homepage_ids(client)
    assert shops == [vendor["shop"]]
    assert products == [vendor["product"]]
    assert other["shop"] not in shops and other["product"] not in products
    assert "moderationFlags" not in body["products"][0]

    await feature_store(client, market, vendor["shop"], "unfeature")
    await feature_listing(client, market, "products", vendor["product"], featured=False)
    assert (await homepage_ids(client))[:2] == ([], [])


async def test_pins_must_be_featured(client, market):
    vendor, other = market["vendor"], market["vendor2"]
    await feature_store(client, market, vendor["shop"])
    await feature_listing(client, market, "products", vendor["product"])

    store_pin = await save_pins(client, market, stores=[other["shop"]])
    assert store_pin.status_code == 422
    assert "featured" in store_pin.text
    product_pin = await save_pins(client, market, products=[other["product"]])
    assert product_pin.status_code == 422

    saved = await save_pins(client, market, stores=[vendor["shop"]], products=[vendor["product"]])
    assert saved.status_code == 200, saved.text


async def test_unfeaturing_or_removing_drops_the_pin(client, market):
    vendor = market["vendor"]
    await feature_store(client, market, vendor["shop"])
    await feature_listing(client, market, "products", vendor["product"])
    assert (
        await save_pins(client, market, stores=[vendor["shop"]], products=[vendor["product"]])
    ).status_code == 200
    _, version = await homepage_settings(client, market)

    await feature_store(client, market, vendor["shop"], "unfeature")
    value, unpinned_version = await homepage_settings(client, market)
    assert value["pinnedStoreIds"] == []
    assert value["pinnedProductIds"] == [vendor["product"]]
    # An admin with the settings page open must reload rather than save the stale pin back.
    assert unpinned_version == version + 1

    removed = await client.post(
        f"/api/v1/admin/catalog/products/{vendor['product']}",
        headers=market["admin"]["headers"],
        json={"status": "archived", "note": "Removed by a moderator."},
    )
    assert removed.status_code == 200, removed.text
    value, _ = await homepage_settings(client, market)
    assert value["pinnedProductIds"] == []
    async with Session() as db:
        assert (await db.get(Product, vendor["product"])).data["isFeatured"] is False

    # Restoring the store's featuring does not bring the old pin back.
    await feature_store(client, market, vendor["shop"])
    assert (await homepage_settings(client, market))[0]["pinnedStoreIds"] == []


async def test_rejecting_a_featured_ad_takes_it_off_the_featured_rail(client, market):
    created = await client.post(
        "/api/v1/me/ads",
        headers=market["buyer"]["headers"],
        json={
            "title": "Samsung Galaxy A15 128GB",
            "slug": "featured-then-rejected",
            "categoryId": market["category"],
            "description": "Lightly used, box and charger included.",
            "price": 32000,
            "city": "Lahore",
        },
    )
    ad_id = created.json()["id"]
    async with Session.begin() as db:
        await db.execute(update(Classified).where(Classified.id == ad_id).values(status="active"))
    await feature_listing(client, market, "ads", ad_id)
    featured = (await client.get("/api/v1/ads", params={"featured": "true"})).json()["items"]
    assert [ad["id"] for ad in featured] == [ad_id]

    rejected = await client.post(
        f"/api/v1/admin/catalog/ads/{ad_id}",
        headers=market["admin"]["headers"],
        json={"status": "rejected", "note": "Misleading price"},
    )
    assert rejected.status_code == 200, rejected.text
    async with Session() as db:
        assert (await db.get(Classified, ad_id)).data["isFeatured"] is False
    assert (await client.get("/api/v1/ads", params={"featured": "true"})).json()["items"] == []
