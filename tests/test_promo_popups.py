from datetime import timedelta
from zoneinfo import ZoneInfo

from anymob.db import Session, now, uid
from anymob.models import Coupon


def popup(**extra):
    return {
        "id": uid(),
        "enabled": True,
        "title": "Get 20% off your first order",
        "message": "Use the code at checkout.",
        **extra,
    }


async def save(client, market, items, version=1):
    return await client.put(
        "/api/v1/admin/settings/popups",
        headers=market["admin"]["headers"],
        json={"version": version, "value": {"items": items}},
    )


async def add_coupon(code, **extra):
    async with Session.begin() as db:
        db.add(
            Coupon(
                id=uid(),
                code=code,
                kind="percent",
                value=20,
                valid_from=now() - timedelta(days=1),
                valid_to=now() + timedelta(days=30),
                **extra,
            )
        )


async def public_titles(client):
    return [p["title"] for p in (await client.get("/api/v1/settings/public")).json()["popups"]["items"]]


async def test_popup_settings_are_validated(client, market):
    await add_coupon("WELCOME20")
    for bad in (
        popup(title=""),  # enabled without a title
        popup(buttonLabel="Shop deals", buttonHref="javascript:alert(1)"),  # not a web address
        popup(buttonLabel="Shop deals"),  # label without a link
        popup(couponCode="NOSUCHCODE"),  # coupon that does not exist
        popup(startDate="2026-12-20", endDate="2026-12-10"),  # ends before it starts
        popup(image="https://example.com/banner.png"),  # not an upload
    ):
        response = await save(client, market, [bad])
        assert response.status_code == 422, bad
    ok = await save(
        client, market, [popup(couponCode="welcome20", buttonLabel="Shop deals", buttonHref="/deals")]
    )
    assert ok.status_code == 200, ok.text
    # Codes are stored upper-case, as coupons are.
    assert ok.json()["value"]["items"][0]["couponCode"] == "WELCOME20"


async def test_popup_buttons_link_on_or_off_site(client, market):
    version = 1
    for href in ("/deals", "/phones?brand=apple#top", "https://example.com", "http://example.com/offer?a=1"):
        response = await save(client, market, [popup(buttonLabel="Go", buttonHref=href)], version)
        assert response.status_code == 200, (href, response.text)
        assert response.json()["value"]["items"][0]["buttonHref"] == href
        version = response.json()["version"]
    for href in (
        "//example.com",  # protocol-relative
        "javascript:alert(1)",
        "data:text/html,hi",
        "ftp://example.com",
        "https://",  # no host
        "https://user:pass@example.com",  # credentials
        "https://example.com/a b",  # space
        "www.example.com",  # no scheme
        "deals",  # not a path
    ):
        response = await save(client, market, [popup(buttonLabel="Go", buttonHref=href)], version)
        assert response.status_code == 422, href


async def test_popup_save_errors_are_readable(client, market):
    response = await save(
        client,
        market,
        [popup(), popup(title="Spring sale", buttonLabel="Go", buttonHref="javascript:alert(1)")],
    )
    assert response.status_code == 422
    message = response.json()["error"]["message"]
    assert message.startswith('"Spring sale": The button link must be')
    # Pydantic's dump (and the input it echoes) stays out of the message.
    assert "validation error" not in message and "javascript" not in message and "\n" not in message


async def test_public_settings_send_only_live_popups(client, market):
    today = now().astimezone(ZoneInfo("Asia/Karachi")).date()
    await add_coupon("LIVE10")
    await add_coupon("EXPIRED10", is_active=False)
    items = [
        popup(title="Live"),
        popup(title="Draft", enabled=False),
        popup(title="Upcoming", startDate=(today + timedelta(days=2)).isoformat()),
        popup(title="Finished", endDate=(today - timedelta(days=1)).isoformat()),
        popup(title="Ends today", endDate=today.isoformat()),
        popup(title="Live coupon", couponCode="LIVE10"),
        popup(title="Dead coupon", couponCode="EXPIRED10"),
    ]
    assert (await save(client, market, items)).status_code == 200
    assert await public_titles(client) == ["Live", "Ends today", "Live coupon"]


async def test_popups_need_settings_permission(client, market):
    response = await client.put(
        "/api/v1/admin/settings/popups",
        headers=market["moderator"]["headers"],
        json={"version": 1, "value": {"items": [popup()]}},
    )
    assert response.status_code == 403
    assert await public_titles(client) == []
