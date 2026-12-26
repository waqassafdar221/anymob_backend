from sqlalchemy import select

from anymob.db import Session
from anymob.models import Shop


async def admin_action(client, market, action, note):
    response = await client.post(
        "/api/v1/admin/vendors/" + market["vendor"]["shop"] + "/action",
        headers=market["admin"]["headers"],
        json={"action": action, "note": note},
    )
    assert response.status_code == 200, response.text


async def test_suspended_store_keeps_read_only_dashboard_with_reason(client, market):
    vendor = market["vendor"]["headers"]
    await admin_action(client, market, "suspend", "Counterfeit listings reported by buyers")

    # The owner still gets their store, flagged, with the reason the admin gave.
    mine = await client.get("/api/v1/vendor/shop", headers=vendor)
    assert mine.status_code == 200, mine.text
    body = mine.json()
    assert body["shop"]["isSuspended"] is True
    assert body["suspension"]["reason"] == "Counterfeit listings reported by buyers"
    assert body["suspension"]["since"]
    assert "suspension" not in body["shop"]

    # Every dashboard read keeps working.
    for path in [
        "/api/v1/vendor/products",
        "/api/v1/vendor/products/" + market["vendor"]["product"],
        "/api/v1/vendor/orders",
        "/api/v1/vendor/returns",
        "/api/v1/vendor/questions",
        "/api/v1/vendor/earnings",
        "/api/v1/vendor/subscription",
        "/api/v1/vendor/purchases",
        "/api/v1/vendor/analytics",
        "/api/v1/vendor/analytics/traffic",
        "/api/v1/vendor/catalog-export",
    ]:
        response = await client.get(path, headers=vendor)
        assert response.status_code == 200, (path, response.text)

    # Changes are still refused.
    deleted = await client.delete("/api/v1/vendor/products/" + market["vendor"]["product"], headers=vendor)
    assert deleted.status_code == 403
    assert "suspended" in deleted.text
    payout = await client.post("/api/v1/vendor/payouts", headers=vendor)
    assert payout.status_code == 403

    # Buyers still cannot find the store.
    assert (await client.get("/api/v1/shops/vendor")).status_code == 404
    directory = (await client.get("/api/v1/shops")).json()["items"]
    assert market["vendor"]["shop"] not in {row["id"] for row in directory}

    await admin_action(client, market, "reactivate", "Listings reviewed and cleared")
    mine = (await client.get("/api/v1/vendor/shop", headers=vendor)).json()
    assert mine["shop"]["isSuspended"] is False
    assert mine["suspension"] is None
    async with Session() as db:
        shop = await db.scalar(select(Shop).where(Shop.id == market["vendor"]["shop"]))
        assert "suspension" not in shop.data
    public = await client.get("/api/v1/shops/vendor")
    assert public.status_code == 200
    assert "suspension" not in public.json()


async def test_set_suspension_trims_reason(client, market):
    async with Session.begin() as db:
        shop = await db.scalar(select(Shop).where(Shop.id == market["vendor"]["shop"]))
        from anymob.common import set_suspension

        set_suspension(shop, True, "  Repeated policy violations  ")
    mine = (await client.get("/api/v1/vendor/shop", headers=market["vendor"]["headers"])).json()
    assert mine["suspension"]["reason"] == "Repeated policy violations"
