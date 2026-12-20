from datetime import timedelta

from sqlalchemy import func, select

from anymob.db import Session, now, uid
from anymob.models import Advertisement, AdvertisementDailyStat, AuditLog, Upload

ADMIN_URL = "/api/v1/admin/advertisements"


async def uploaded(owner_id, width, height, status="ready"):
    """A processed upload, as the media pipeline leaves it."""
    id = uid()
    async with Session.begin() as db:
        db.add(
            Upload(
                id=id,
                owner_id=owner_id,
                object_key=f"processed/catalog/{id}.webp",
                purpose="catalog",
                content_type="image/webp",
                size=1000,
                status=status,
                data={"width": width, "height": height},
            )
        )
    return "/api/v1/media/" + id


def banner(image, **extra):
    return {
        "name": "Galaxy launch",
        "slot": "home_hero",
        "image": image,
        "href": "https://www.samsung.com/pk/",
        "alt": "Galaxy S25 now in Pakistan",
        **extra,
    }


async def create(client, market, body, who="admin"):
    return await client.post(ADMIN_URL, headers=market[who]["headers"], json=body)


async def public(client):
    return (await client.get("/api/v1/advertisements")).json()["items"]


async def test_admin_creates_a_banner_the_site_then_serves(client, market):
    admin = market["admin"]["id"]
    image, mobile = await uploaded(admin, 1200, 300), await uploaded(admin, 800, 400)
    response = await create(client, market, banner(image, mobileImage=mobile))
    assert response.status_code == 201, response.text
    saved = response.json()
    assert saved["status"] == "live"
    assert (saved["imageWidth"], saved["imageHeight"], saved["mobileWidth"]) == (1200, 300, 800)
    assert (saved["impressions"], saved["clicks"]) == (0, 0)

    listing = (await client.get(ADMIN_URL, headers=market["admin"]["headers"])).json()
    assert [item["id"] for item in listing["items"]] == [saved["id"]]
    slots = {slot["key"]: slot for slot in listing["slots"]}
    assert set(slots) == {"home_hero", "home_mid_feed", "listing_top", "listing_sidebar", "footer_banner"}
    assert slots["home_hero"]["desktop"] == {"width": 1200, "height": 300, "ratio": "4:1"}
    assert slots["listing_sidebar"]["mobile"] is None

    [item] = await public(client)
    assert item == {
        "id": saved["id"],
        "slot": "home_hero",
        "href": "https://www.samsung.com/pk/",
        "alt": "Galaxy S25 now in Pakistan",
        "external": True,
        "image": {"url": image, "width": 1200, "height": 300},
        "mobileImage": {"url": mobile, "width": 800, "height": 400},
        "endsAt": None,
    }


async def test_banners_are_validated(client, market):
    admin, vendor = market["admin"]["id"], market["vendor"]["id"]
    image = await uploaded(admin, 1200, 300)
    square = await uploaded(admin, 1000, 1000)
    tiny = await uploaded(admin, 400, 100)
    pending = await uploaded(admin, 1200, 300, status="pending")
    someone_elses = await uploaded(vendor, 1200, 300)
    start = now() + timedelta(days=2)
    cases = [
        (banner(image, href="javascript:alert(1)"), "https://"),
        (banner(image, href="//evil.example/path"), "https://"),
        (banner(image, href="https://www.anymob.pk@evil.example/"), "https://"),
        (banner(image, href="data:text/html,hi"), "https://"),
        (banner(image, href="/deals page"), "spaces"),
        (banner("https://example.com/banner.png"), "media library"),
        (banner(someone_elses), "another account"),
        (banner(pending), "unavailable"),
        (banner(square), "1200 × 300"),
        (banner(tiny), "at least 600 px"),
        (banner(image, slot="listing_sidebar", mobileImage=image), "same image on every screen"),
        (banner(image, startsAt=start.isoformat(), endsAt=start.isoformat()), "end after it starts"),
    ]
    for body, message in cases:
        response = await create(client, market, body)
        assert response.status_code == 422, body
        assert message in response.json()["error"]["message"], response.text
    for body in (
        banner(image, slot="header"),
        banner(image, href=""),
        banner(image, startsAt="2026-12-20T10:00"),
    ):
        assert (await create(client, market, body)).status_code == 422, body
    assert await public(client) == []


async def test_links_to_this_site_become_page_paths(client, market):
    image = await uploaded(market["admin"]["id"], 1200, 300)
    response = await create(client, market, banner(image, href="http://localhost:3000/deals?brand=apple#top"))
    assert response.status_code == 201, response.text
    assert response.json()["href"] == "/deals?brand=apple#top"
    [item] = await public(client)
    assert item["external"] is False


async def test_only_live_banners_reach_the_site(client, market):
    image = await uploaded(market["admin"]["id"], 1200, 300)
    hour = timedelta(hours=1)
    variants = {
        "live": {},
        "paused": {"isActive": False},
        "scheduled": {"startsAt": (now() + hour).isoformat()},
        "ended": {"startsAt": (now() - 2 * hour).isoformat(), "endsAt": (now() - hour).isoformat()},
        "running": {"startsAt": (now() - hour).isoformat(), "endsAt": (now() + hour).isoformat()},
    }
    ids = {}
    for name, extra in variants.items():
        response = await create(client, market, banner(image, name=name, **extra))
        assert response.status_code == 201, response.text
        assert response.json()["status"] == ("live" if name == "running" else name)
        ids[name] = response.json()["id"]
    assert [item["id"] for item in await public(client)] == [ids["live"], ids["running"]]


async def test_impressions_and_clicks_are_counted(client, market):
    image = await uploaded(market["admin"]["id"], 1200, 300)
    live = (await create(client, market, banner(image))).json()["id"]
    paused = (await create(client, market, banner(image, isActive=False))).json()["id"]
    events = {"impressions": [live, live, paused, uid()], "clicks": [live]}
    for _ in range(2):
        assert (await client.post("/api/v1/advertisements/events", json=events)).status_code == 202
    # Crawlers and requests from other sites are not counted.
    bot = await client.post(
        "/api/v1/advertisements/events", json=events, headers={"User-Agent": "Googlebot/2.1"}
    )
    assert bot.status_code == 202
    foreign = await client.post(
        "/api/v1/advertisements/events", json=events, headers={"Origin": "https://evil.example"}
    )
    assert foreign.status_code == 403

    stats = (await client.get(f"{ADMIN_URL}/{live}/stats?days=7", headers=market["admin"]["headers"])).json()
    assert stats["totals"] == {"impressions": 4, "clicks": 2}
    assert len(stats["days"]) == 7
    assert stats["days"][-1]["impressions"] == 4 and sum(day["clicks"] for day in stats["days"]) == 2
    listing = {
        item["id"]: item
        for item in (await client.get(ADMIN_URL, headers=market["admin"]["headers"])).json()["items"]
    }
    assert (listing[live]["impressions"], listing[live]["clicks"]) == (4, 2)
    assert (listing[paused]["impressions"], listing[paused]["clicks"]) == (0, 0)


async def test_another_admin_can_edit_without_uploading_again(client, market):
    # The banner's image was uploaded by someone else, e.g. an admin who has since left.
    original = await uploaded(market["vendor"]["id"], 1200, 300)
    async with Session.begin() as db:
        row = Advertisement(
            name="Old",
            slot="home_hero",
            image=original,
            image_width=1200,
            image_height=300,
            href="/deals",
            updated_at=now(),
        )
        db.add(row)
        await db.flush()
        id = row.id
    headers = market["admin"]["headers"]
    edited = await client.put(f"{ADMIN_URL}/{id}", headers=headers, json=banner(original, name="Renamed"))
    assert edited.status_code == 200, edited.text
    assert edited.json()["name"] == "Renamed"
    # A newly chosen image must still be the editing admin's own upload.
    other = await uploaded(market["vendor"]["id"], 1200, 300)
    assert (await client.put(f"{ADMIN_URL}/{id}", headers=headers, json=banner(other))).status_code == 422


async def test_deleting_a_banner_removes_its_counts(client, market):
    image = await uploaded(market["admin"]["id"], 1200, 300)
    id = (await create(client, market, banner(image))).json()["id"]
    await client.post("/api/v1/advertisements/events", json={"impressions": [id]})
    response = await client.delete(f"{ADMIN_URL}/{id}", headers=market["admin"]["headers"])
    assert response.status_code == 204
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(AdvertisementDailyStat)) == 0
        actions = (await db.scalars(select(AuditLog.action).where(AuditLog.target_id == id))).all()
    assert sorted(actions) == ["advertisement.created", "advertisement.deleted"]
    assert await public(client) == []


async def test_advertisements_need_settings_permission(client, market):
    image = await uploaded(market["moderator"]["id"], 1200, 300)
    assert (await client.get(ADMIN_URL, headers=market["moderator"]["headers"])).status_code == 403
    assert (await create(client, market, banner(image), who="moderator")).status_code == 403
    assert (await client.get(ADMIN_URL)).status_code == 401
