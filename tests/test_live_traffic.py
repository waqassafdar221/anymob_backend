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
    active, pages = presence_keys()
    for visitor in await redis.zrange(active, 0, -1):
        await redis.zadd(active, {visitor: now().timestamp() - 121})
    await redis.aclose()
    data = await report(client, market)
    assert data["onlineVisitors"] == 0
    assert data["activePages"] == []
    assert data["today"]["pageViews"] == 1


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
        {"startDate": "2024-02-01"}, {"endDate": "2099-01-01"},
        {"endDate": "2025-01-01"}, {"startDate": "invalid"}, {"groupBy": "year"},
        {"startDate": "2000-01-01", "groupBy": "month"},
    ]:
        response = await client.get(endpoint, params={**params, **changes}, headers=market["admin"]["headers"])
        assert response.status_code == 422


async def test_history_pakistan_days_months_and_archive(client, market):
    async with Session.begin() as db:
        db.add(TrafficDailyTotal(day=date(2024, 1, 30), page_views=5, unique_visitors=2))
        for stamp in [
            datetime(2024, 1, 31, 18, 59, tzinfo=UTC),  # Jan 31 in Pakistan
            datetime(2024, 1, 31, 19, 0, tzinfo=UTC),   # Feb 1
            datetime(2024, 2, 1, 18, 59, tzinfo=UTC),   # Same browser, same day
            datetime(2024, 2, 1, 19, 0, tzinfo=UTC),   # Feb 2, outside range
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
    response = await client.get(endpoint, params={**params, "groupBy": "month"}, headers=market["admin"]["headers"])
    assert response.status_code == 200
    assert response.json()["periods"] == [
        {"period": "2024-01", "pageViews": 6, "dailyVisitors": 3},
        {"period": "2024-02", "pageViews": 2, "dailyVisitors": 1},
    ]
    response = await client.get(endpoint, params={"startDate": "2024-02-29", "endDate": "2024-03-01"}, headers=market["admin"]["headers"])
    assert [row["period"] for row in response.json()["periods"]] == ["2024-02-29", "2024-03-01"]
    assert response.json()["totals"] == {"pageViews": 0, "dailyVisitors": 0}


async def test_archive_preserves_totals_atomically_and_on_retry(client, market):
    async with Session.begin() as db:
        for minute in [58, 59]:
            db.add(TrafficPageView(visitor_hash="a" * 64, path="/shops", created_at=datetime(2024, 3, 1, 18, minute, tzinfo=UTC)))
        db.add(TrafficPageView(visitor_hash="b" * 64, path="/shops", created_at=datetime(2024, 3, 1, 19, 0, tzinfo=UTC)))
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
