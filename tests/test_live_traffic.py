from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select

from anymob.config import settings
from anymob.db import Session, now
from anymob.models import TrafficDailyTotal, TrafficPageView
from anymob.routes.traffic import presence_keys
from anymob.services.traffic import archive_traffic


@pytest_asyncio.fixture(autouse=True)
async def traffic_presence():
    client = Redis.from_url(settings().redis_url)
    await client.delete(*presence_keys())
    yield
    await client.delete(*presence_keys())
    await client.aclose()


def event(**values):
    return {
        "visitorId": str(uuid4()),
        "eventId": str(uuid4()),
        "path": "/shops",
        "kind": "page_view",
        **values,
    }


async def report(client, market):
    response = await client.get("/api/v1/admin/traffic", headers=market["admin"]["headers"])
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def test_traffic_admin_only(client, market):
    assert (await client.get("/api/v1/admin/traffic")).status_code == 401
    assert (await client.get("/api/v1/admin/traffic", headers=market["vendor"]["headers"])).status_code == 403
    assert (await report(client, market))["today"] == {"pageViews": 0, "uniqueVisitors": 0}


async def test_views_deduplicate_heartbeats_and_strip_queries(client, market):
    first = event(path="/shop/vendor?email=private@example.com#secret")
    for _ in range(2):
        assert (await client.post("/api/v1/traffic/events", json=first)).status_code == 202
    assert (
        await client.post("/api/v1/traffic/events", json={**first, "kind": "heartbeat", "path": "/phones"})
    ).status_code == 202
    data = await report(client, market)
    assert data["today"] == {"pageViews": 1, "uniqueVisitors": 1}
    assert data["onlineVisitors"] == 1
    assert data["activePages"] == [{"path": "/phones", "visitors": 1}]
    assert data["recent"][0]["path"] == "/shop/vendor"
    assert len(data["minutes"]) == 30
    assert sum(point["pageViews"] for point in data["minutes"]) == 1
    async with Session() as db:
        row = await db.scalar(select(TrafficPageView))
        assert row.visitor_hash != first["visitorId"]
        assert "private" not in row.path
    await client.post("/api/v1/traffic/events", json=event())
    assert (await report(client, market))["today"] == {"pageViews": 2, "uniqueVisitors": 2}


async def test_presence_expires_without_losing_today_totals(client, market):
    await client.post("/api/v1/traffic/events", json=event())
    redis = Redis.from_url(settings().redis_url)
    active, _, _ = presence_keys()
    for visitor in await redis.zrange(active, 0, -1):
        await redis.zadd(active, {visitor: now().timestamp() - 121})
    await redis.aclose()
    data = await report(client, market)
    assert data["onlineVisitors"] == 0
    assert data["activePages"] == []
    assert data["live"]["visitors"] == []
    assert data["today"]["pageViews"] == 1
    # Expired visitors leave nothing behind in any of the presence structures.
    redis = Redis.from_url(settings().redis_url)
    _, pages, visits = presence_keys()
    assert await redis.hlen(pages) == 0
    assert await redis.hlen(visits) == 0
    await redis.aclose()


@pytest.mark.parametrize(
    "path",
    [
        "/admin",
        "/vendor/products",
        "/login",
        "/checkout",
        "/messages",
        "/account",
        "https://other.example/shops",
    ],
)
async def test_sensitive_paths_rejected(client, path):
    assert (await client.post("/api/v1/traffic/events", json=event(path=path))).status_code == 422


@pytest.mark.parametrize("headers", [{"DNT": "1"}, {"Sec-GPC": "1"}, {"User-Agent": "ExampleBot/1.0"}])
async def test_privacy_signals_and_bots_not_counted(client, market, headers):
    assert (await client.post("/api/v1/traffic/events", json=event(), headers=headers)).status_code == 202
    data = await report(client, market)
    assert data["today"]["pageViews"] == 0
    assert data["onlineVisitors"] == 0


async def test_origin_required(client):
    assert (
        await client.post("/api/v1/traffic/events", json=event(), headers={"Origin": "https://other.example"})
    ).status_code == 403


async def test_redis_failure_is_not_reported_as_zero_visitors(client, market):
    unavailable = AsyncMock()
    unavailable.eval.side_effect = RedisError("Unavailable")
    with patch("anymob.routes.traffic.Redis.from_url", return_value=unavailable):
        data = await report(client, market)
    assert data["realtimeAvailable"] is False
    assert data["onlineVisitors"] is None
    unavailable.aclose.assert_awaited_once()


async def test_today_uses_pakistan_midnight(client, market):
    stamp = datetime(2026, 12, 14, 19, 5, tzinfo=UTC)
    async with Session.begin() as db:
        db.add(
            TrafficPageView(
                id=str(uuid4()),
                visitor_hash="a" * 64,
                path="/shops",
                created_at=stamp.replace(hour=18, minute=59),
            )
        )
        db.add(
            TrafficPageView(
                id=str(uuid4()),
                visitor_hash="b" * 64,
                path="/phones",
                created_at=stamp.replace(hour=19, minute=0),
            )
        )
    with patch("anymob.routes.traffic.now", return_value=stamp):
        data = await report(client, market)
    assert data["today"] == {"pageViews": 1, "uniqueVisitors": 1}
    assert sum(point["pageViews"] for point in data["minutes"]) == 2


async def test_presence_not_double_counted_at_midnight(client, market):
    first = event()
    midnight = datetime(2026, 12, 14, 19, 0, tzinfo=UTC)
    with patch("anymob.routes.traffic.now", return_value=midnight - timedelta(seconds=30)):
        await client.post("/api/v1/traffic/events", json=first)
    with patch("anymob.routes.traffic.now", return_value=midnight + timedelta(seconds=10)):
        await client.post("/api/v1/traffic/events", json={**first, "eventId": str(uuid4())})
        data = await report(client, market)
    assert data["onlineVisitors"] == 1
    assert data["today"] == {"pageViews": 1, "uniqueVisitors": 1}


async def test_history_requires_admin_and_valid_dates(client, market):
    params = {"startDate": "2024-01-01", "endDate": "2024-01-31", "groupBy": "day"}
    endpoint = "/api/v1/admin/traffic/history"
    assert (await client.get(endpoint, params=params)).status_code == 401
    assert (await client.get(endpoint, params=params, headers=market["vendor"]["headers"])).status_code == 403
    for changes in [
        {"startDate": "2024-02-01"},
        {"endDate": "2099-01-01"},
        {"endDate": "2025-01-01"},
        {"startDate": "invalid"},
        {"groupBy": "year"},
        {"startDate": "2000-01-01", "groupBy": "month"},
    ]:
        response = await client.get(
            endpoint, params={**params, **changes}, headers=market["admin"]["headers"]
        )
        assert response.status_code == 422


async def test_history_pakistan_days_months_and_archive(client, market):
    async with Session.begin() as db:
        db.add(TrafficDailyTotal(day=date(2024, 1, 30), page_views=5, unique_visitors=2))
        for stamp in [
            datetime(2024, 1, 31, 18, 59, tzinfo=UTC),  # Jan 31 in Pakistan
            datetime(2024, 1, 31, 19, 0, tzinfo=UTC),  # Feb 1
            datetime(2024, 2, 1, 18, 59, tzinfo=UTC),  # Same browser, same day
            datetime(2024, 2, 1, 19, 0, tzinfo=UTC),  # Feb 2, outside range
        ]:
            db.add(TrafficPageView(visitor_hash="a" * 64, path="/shops", created_at=stamp))
    params = {"startDate": "2024-01-29", "endDate": "2024-02-01"}
    endpoint = "/api/v1/admin/traffic/history"
    response = await client.get(endpoint, params=params, headers=market["admin"]["headers"])
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["totals"] == {"pageViews": 8, "dailyVisitors": 4}
    assert data["periods"] == [
        {"period": "2024-01-29", "pageViews": 0, "dailyVisitors": 0},
        {"period": "2024-01-30", "pageViews": 5, "dailyVisitors": 2},
        {"period": "2024-01-31", "pageViews": 1, "dailyVisitors": 1},
        {"period": "2024-02-01", "pageViews": 2, "dailyVisitors": 1},
    ]
    response = await client.get(
        endpoint, params={**params, "groupBy": "month"}, headers=market["admin"]["headers"]
    )
    assert response.status_code == 200
    assert response.json()["periods"] == [
        {"period": "2024-01", "pageViews": 6, "dailyVisitors": 3},
        {"period": "2024-02", "pageViews": 2, "dailyVisitors": 1},
    ]
    response = await client.get(
        endpoint,
        params={"startDate": "2024-02-29", "endDate": "2024-03-01"},
        headers=market["admin"]["headers"],
    )
    assert [row["period"] for row in response.json()["periods"]] == ["2024-02-29", "2024-03-01"]
    assert response.json()["totals"] == {"pageViews": 0, "dailyVisitors": 0}


async def test_archive_preserves_totals_atomically_and_on_retry(client, market):
    async with Session.begin() as db:
        for minute in [58, 59]:
            db.add(
                TrafficPageView(
                    visitor_hash="a" * 64,
                    path="/shops",
                    created_at=datetime(2024, 3, 1, 18, minute, tzinfo=UTC),
                )
            )
        db.add(
            TrafficPageView(
                visitor_hash="b" * 64, path="/shops", created_at=datetime(2024, 3, 1, 19, 0, tzinfo=UTC)
            )
        )
    params = {"startDate": "2024-03-01", "endDate": "2024-03-02"}
    endpoint = "/api/v1/admin/traffic/history"
    before = (await client.get(endpoint, params=params, headers=market["admin"]["headers"])).json()
    with patch("anymob.services.traffic.now", return_value=datetime(2024, 4, 1, tzinfo=UTC)):
        # Simulate failure after archiving but before the lifecycle transaction commits.
        async with Session() as db:
            await archive_traffic(db)
            await db.rollback()
        async with Session() as db:
            assert await db.scalar(select(func.count()).select_from(TrafficPageView)) == 3
            assert await db.scalar(select(func.count()).select_from(TrafficDailyTotal)) == 0
        for _ in range(2):
            async with Session.begin() as db:
                await archive_traffic(db)
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(TrafficPageView)) == 1
        total = await db.scalar(select(TrafficDailyTotal))
        assert (total.day, total.page_views, total.unique_visitors) == (date(2024, 3, 1), 2, 1)
    after = (await client.get(endpoint, params=params, headers=market["admin"]["headers"])).json()
    assert after == before


LAHORE = {
    "x-anymob-geo-country": "PK",
    "x-anymob-geo-region": "PB",
    "x-anymob-geo-city": "Lahore",
    "x-anymob-geo-latitude": "31.5497",
    "x-anymob-geo-longitude": "74.3436",
}
ANDROID = (
    "Mozilla/5.0 (Linux; Android 13; SM-A515F) AppleWebKit/537.36 (KHTML, like Gecko) "
    "SamsungBrowser/23.0 Chrome/115.0.0.0 Mobile Safari/537.36"
)
DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.setattr(settings(), "proxy_secret", "frontend-proxy-secret")
    return {"x-anymob-proxy-key": "frontend-proxy-secret", "x-anymob-client-ip": "203.0.113.7"}


async def test_location_device_and_source_recorded_without_the_ip(client, market, proxy):
    first = event(source="l.facebook.com", returning=False)
    headers = {**proxy, **LAHORE, "User-Agent": ANDROID}
    assert (await client.post("/api/v1/traffic/events", json=first, headers=headers)).status_code == 202
    second = {**first, "eventId": str(uuid4()), "path": "/phones", "source": "evil.example"}
    assert (await client.post("/api/v1/traffic/events", json=second, headers=headers)).status_code == 202
    async with Session() as db:
        rows = (await db.scalars(select(TrafficPageView).order_by(TrafficPageView.created_at))).all()
    assert [(row.country, row.region, row.city, row.latitude, row.longitude) for row in rows] == [
        ("PK", "PB", "Lahore", 31.55, 74.34)
    ] * 2
    assert [(row.device, row.browser, row.os) for row in rows] == [
        ("mobile", "Samsung Internet", "Android")
    ] * 2
    assert [row.source for row in rows] == ["facebook.com", "evil.example"]
    assert rows[0].returning is False
    assert not any("203.0.113.7" in str(value) for row in rows for value in vars(row).values())

    data = await report(client, market)
    [visitor] = data["live"]["visitors"]
    assert visitor["city"] == "Lahore" and visitor["country"] == "PK" and visitor["device"] == "mobile"
    assert visitor["path"] == "/phones" and visitor["entryPath"] == "/shops"
    # The visit keeps the source it arrived with.
    assert (visitor["sourceLabel"], visitor["channel"]) == ("Facebook", "social")
    assert visitor["pageViews"] == 2
    assert len(visitor["id"]) == 12 and visitor["id"] not in first["visitorId"]
    assert data["live"]["locations"] == [
        {
            "country": "PK",
            "region": "PB",
            "city": "Lahore",
            "latitude": 31.55,
            "longitude": 74.34,
            "visitors": 1,
        }
    ]
    assert data["live"]["devices"] == [{"key": "mobile", "visitors": 1}]
    assert data["recent"][0]["city"] == "Lahore"
    assert data["recent"][1]["sourceLabel"] == "Facebook"


async def test_location_headers_ignored_without_the_proxy_key(client, market, proxy):
    forged = {**LAHORE, "x-anymob-proxy-key": "wrong", "User-Agent": DESKTOP}
    assert (await client.post("/api/v1/traffic/events", json=event(), headers=forged)).status_code == 202
    async with Session() as db:
        row = await db.scalar(select(TrafficPageView))
    assert (row.country, row.city, row.latitude) == (None, None, None)
    assert (row.device, row.browser, row.os) == ("desktop", "Chrome", "Windows")
    data = await report(client, market)
    assert data["live"]["locations"] == []
    assert data["live"]["unlocated"] == 1


async def test_malformed_location_and_source_are_dropped(client, proxy):
    headers = {
        **proxy,
        "x-anymob-geo-country": "Pakistan",
        "x-anymob-geo-city": "Lahore",
        "x-anymob-geo-latitude": "999",
        "x-anymob-geo-longitude": "74",
    }
    payload = event(source="<script>alert(1)</script>")
    assert (await client.post("/api/v1/traffic/events", json=payload, headers=headers)).status_code == 202
    async with Session() as db:
        row = await db.scalar(select(TrafficPageView))
    assert (row.country, row.city, row.latitude, row.source) == (None, None, None, None)
    too_long = event(source="a" * 201)
    assert (await client.post("/api/v1/traffic/events", json=too_long)).status_code == 422


async def test_report_compares_with_yesterday_at_the_same_time(client, market):
    stamp = datetime(2026, 12, 14, 7, 0, tzinfo=UTC)  # 12:00 in Pakistan
    async with Session.begin() as db:
        for minutes_ago, visitor in [(10, "a"), (60 * 24 + 10, "b"), (60 * 24 + 20, "b"), (60 * 20, "c")]:
            db.add(
                TrafficPageView(
                    visitor_hash=visitor * 64,
                    path="/shops",
                    created_at=stamp - timedelta(minutes=minutes_ago),
                )
            )
    with patch("anymob.routes.traffic.now", return_value=stamp):
        data = await report(client, market)
    assert data["today"] == {"pageViews": 1, "uniqueVisitors": 1}
    # 20 hours ago is yesterday afternoon, after this time of day: not counted.
    assert data["yesterday"] == {"pageViews": 2, "uniqueVisitors": 1}
    assert data["minutes"][-11] == {"time": data["minutes"][-11]["time"], "pageViews": 1, "visitors": 1}


async def test_insights_requires_admin_and_a_known_range(client, market):
    endpoint = "/api/v1/admin/traffic/insights"
    assert (await client.get(endpoint)).status_code == 401
    assert (await client.get(endpoint, headers=market["vendor"]["headers"])).status_code == 403
    response = await client.get(endpoint, params={"range": "90d"}, headers=market["admin"]["headers"])
    assert response.status_code == 422


async def test_insights_breakdowns(client, market):
    stamp = datetime(2026, 12, 14, 7, 0, tzinfo=UTC)  # Monday 12:00 in Pakistan
    rows = [
        # visitor, minutes ago, city, device, browser, source, returning
        ("a", 5, ("PK", "PB", "Lahore", 31.55, 74.34), "mobile", "Chrome", "google.com.pk", False),
        ("a", 4, ("PK", "PB", "Lahore", 31.55, 74.34), "mobile", "Chrome", None, False),
        ("b", 3, ("PK", "SD", "Karachi", 24.86, 67.0), "desktop", "Edge", "google.com", True),
        ("c", 2, ("AE", "DU", "Dubai", 25.2, 55.27), "mobile", "Safari", "direct", True),
        ("d", 1, (None, None, None, None, None), "tablet", "Chrome", "l.facebook.com", None),
        # Two days earlier: inside "7d", outside "today".
        ("e", 60 * 48, ("PK", "PB", "Lahore", 31.55, 74.34), "desktop", "Firefox", "utm:spring_sale", False),
    ]
    async with Session.begin() as db:
        for visitor, ago, (country, region, city, lat, lon), kind, browser, source, returning in rows:
            db.add(
                TrafficPageView(
                    visitor_hash=visitor * 64,
                    path="/phones" if visitor == "a" and ago == 4 else "/shops",
                    created_at=stamp - timedelta(minutes=ago),
                    country=country,
                    region=region,
                    city=city,
                    latitude=lat,
                    longitude=lon,
                    device=kind,
                    browser=browser,
                    os="Android",
                    source=source,
                    returning=returning,
                )
            )
    endpoint = "/api/v1/admin/traffic/insights"
    with patch("anymob.routes.traffic.now", return_value=stamp):
        response = await client.get(endpoint, headers=market["admin"]["headers"])
        week = (await client.get(endpoint, params={"range": "7d"}, headers=market["admin"]["headers"])).json()
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert (data["range"], data["startDate"], data["endDate"]) == ("today", "2026-12-14", "2026-12-14")
    assert data["totals"] == {
        "pageViews": 5,
        "visitors": 4,
        "returningVisitors": 2,
        "newVisitors": 1,
        "visits": 4,
    }
    assert data["locations"][0] == {
        "country": "PK",
        "region": "PB",
        "city": "Lahore",
        "latitude": 31.55,
        "longitude": 74.34,
        "pageViews": 2,
        "visitors": 1,
    }
    assert {row["city"] for row in data["locations"]} == {"Lahore", "Karachi", "Dubai"}
    assert data["unlocated"] == {"pageViews": 1, "visitors": 1}
    assert data["countries"] == [
        {"country": "PK", "pageViews": 3, "visitors": 2},
        {"country": "AE", "pageViews": 1, "visitors": 1},
    ]
    assert data["devices"][0] == {"device": "mobile", "pageViews": 3, "visitors": 2}
    assert data["pages"][0] == {"path": "/shops", "pageViews": 4, "visitors": 4}
    # Google's country domains are one source; channels add up visits by kind.
    assert data["sources"][0] == {"label": "Google", "channel": "search", "visits": 2}
    assert {row["channel"]: row["visits"] for row in data["channels"]} == {
        "search": 2,
        "direct": 1,
        "social": 1,
    }
    assert data["heatmap"] == [{"dayOfWeek": 1, "hour": 11, "pageViews": 5}]
    assert week["totals"]["pageViews"] == 6
    assert week["startDate"] == "2026-12-08"
    assert {"label": "Spring sale", "channel": "campaign", "visits": 1} in week["sources"]
    assert week["locations"][0]["city"] == "Lahore" and week["locations"][0]["visitors"] == 2


async def test_presence_written_before_details_still_reads(client, market):
    redis = Redis.from_url(settings().redis_url, decode_responses=True)
    active, pages, _ = presence_keys()
    await redis.zadd(active, {"old-visitor": now().timestamp()})
    await redis.hset(pages, "old-visitor", "/deals")
    await redis.aclose()
    data = await report(client, market)
    assert data["onlineVisitors"] == 1
    assert data["activePages"] == [{"path": "/deals", "visitors": 1}]
    assert data["live"]["visitors"][0]["path"] == "/deals"
    assert data["live"]["visitors"][0]["country"] is None
