from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from anymob.config import settings
from anymob.db import Session, now
from anymob.models import TrafficPageView
from anymob.routes.traffic import presence_keys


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
