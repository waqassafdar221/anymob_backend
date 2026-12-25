"""Maintenance mode: the API serves admins only, with a few endpoints left open."""

from anymob.config import settings
from anymob.db import Session
from anymob.models import Setting

MESSAGE = "Upgrading the marketplace. Back by 6 pm."


async def switch(client, market, enabled: bool, message: str = MESSAGE):
    async with Session() as db:
        row = await db.get(Setting, "maintenance")
        version = row.version if row else 0
    response = await client.put(
        "/api/v1/admin/settings/maintenance",
        headers=market["admin"]["headers"],
        json={"version": version, "value": {"enabled": enabled, "message": message if enabled else ""}},
    )
    assert response.status_code == 200, response.text


def assert_refused(response):
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["maintenance"] is True
    assert error["message"] == MESSAGE
    assert response.headers["retry-after"]


async def test_off_by_default_and_status_endpoint(client, market):
    assert (await client.get("/api/v1/ads")).status_code == 200
    status = (await client.get("/api/v1/maintenance")).json()
    assert status["enabled"] is False
    assert status["siteName"]


async def test_on_refuses_everyone_but_admins(client, market):
    await switch(client, market, True)
    assert_refused(await client.get("/api/v1/ads"))
    assert_refused(await client.get("/api/v1/shops/vendor"))
    assert_refused(await client.get("/api/v1/orders/", headers=market["buyer"]["headers"]))
    assert_refused(await client.get("/api/v1/vendor/shop", headers=market["vendor"]["headers"]))
    assert_refused(await client.post("/api/v1/cart/items", headers=market["buyer"]["headers"], json={}))
    # Admins keep the whole API, storefront included, so they can check the site.
    assert (await client.get("/api/v1/ads", headers=market["admin"]["headers"])).status_code == 200
    assert (await client.get("/api/v1/admin/users", headers=market["admin"]["headers"])).status_code == 200
    status = (await client.get("/api/v1/maintenance")).json()
    assert status["enabled"] is True and status["message"] == MESSAGE


async def test_open_paths_stay_open(client, market):
    await switch(client, market, True)
    assert (await client.get("/api/v1/settings/public")).status_code == 200
    assert (await client.get("/health/live")).status_code == 200
    # Payment webhooks for orders already placed, and the daily cron, still reach their handlers.
    webhook = await client.post(
        "/api/v1/payments/webhooks/sandbox", json={}, headers={"X-Signature": "x", "X-Timestamp": "1"}
    )
    assert webhook.status_code == 401
    assert (await client.get("/api/v1/internal/cron/daily")).status_code != 503
    # A signed-in buyer can still see who they are (the storefront needs it), but nothing else.
    assert (await client.get("/api/v1/auth/me", headers=market["buyer"]["headers"])).status_code == 200


async def test_only_admins_can_sign_in_and_no_one_can_register(client, market):
    await switch(client, market, True)
    buyer = await client.post(
        "/api/v1/auth/login", json={"identifier": "buyer@example.com", "password": "Secure-pass-123"}
    )
    assert_refused(buyer)
    vendor = await client.post(
        "/api/v1/auth/login", json={"identifier": "vendor@example.com", "password": "Secure-pass-123"}
    )
    assert_refused(vendor)
    admin = await client.post(
        "/api/v1/auth/login", json={"identifier": "admin@example.com", "password": "Secure-pass-123"}
    )
    assert admin.status_code == 200, admin.text
    register = await client.post(
        "/api/v1/auth/register",
        json={
            "fullName": "New Buyer",
            "email": "new@example.com",
            "phone": "03001112233",
            "password": "Secure-pass-123",
            "accountType": "buyer",
        },
    )
    assert_refused(register)


async def test_storefront_server_renders_read_only(client, market, monkeypatch):
    monkeypatch.setattr(settings(), "proxy_secret", "render-secret")
    await switch(client, market, True)
    render = {"x-anymob-render-key": "render-secret"}
    assert (await client.get("/api/v1/ads", headers=render)).status_code == 200
    assert_refused(await client.get("/api/v1/ads", headers={"x-anymob-render-key": "guess"}))
    assert_refused(
        await client.post("/api/v1/cart/items", headers={**render, **market["buyer"]["headers"]}, json={})
    )


async def test_turning_it_off_applies_at_once(client, market):
    await switch(client, market, True)
    assert_refused(await client.get("/api/v1/ads"))
    await switch(client, market, False)
    assert (await client.get("/api/v1/ads")).status_code == 200
    login = await client.post(
        "/api/v1/auth/login", json={"identifier": "buyer@example.com", "password": "Secure-pass-123"}
    )
    assert login.status_code == 200


async def test_stale_session_gets_401_so_the_browser_refreshes_it(client, market):
    await switch(client, market, True)
    stale = await client.get("/api/v1/ads", headers={"Authorization": "Bearer not-a-valid-token"})
    assert stale.status_code == 401
    # No token at all is a visitor: the maintenance answer.
    assert_refused(await client.get("/api/v1/ads"))
