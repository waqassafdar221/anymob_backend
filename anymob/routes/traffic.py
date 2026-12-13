"""Anonymous public-site traffic. Presence expires after two minutes."""

import re
from collections import Counter
from datetime import datetime, time, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from pydantic import field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from anymob.common import DB, client_ip, digest
from anymob.config import settings
from anymob.db import now
from anymob.models import TrafficPageView
from anymob.schemas import Input
from anymob.security import check_origin, permission, throttle

router = APIRouter(tags=["Traffic"])
Admin = Annotated[object, Depends(permission())]
PKT = ZoneInfo("Asia/Karachi")
PUBLIC_PAGES = {
    "/",
    "/shops",
    "/phones",
    "/ads",
    "/categories",
    "/brands",
    "/deals",
    "/about",
    "/contact",
    "/help",
}


def presence_keys():
    prefix = "traffic:{" + digest(settings().frontend_url + settings().environment)[:16] + "}"
    return prefix + ":active", prefix + ":pages"


class TrafficInput(Input):
    visitor_id: UUID
    event_id: UUID
    path: str
    kind: Literal["page_view", "heartbeat"]

    @field_validator("path")
    @classmethod
    def public_path(cls, value):
        path = value.split("?", 1)[0].split("#", 1)[0].rstrip("/") or "/"
        if len(path) > 500 or not (
            path in PUBLIC_PAGES
            or re.fullmatch(
                r"/(?:shop/[a-z0-9-]+(?:/p/[a-z0-9-]+)?|(?:ads|category|brands)/[a-z0-9-]+)", path
            )
        ):
            raise ValueError("Only public catalog pages may be tracked")
        return path


# Atomic pruning prevents stale presence and hash fields from accumulating.
PRUNE = """
local stale = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
for _, id in ipairs(stale) do redis.call('HDEL', KEYS[2], id) end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
"""
UPDATE_PRESENCE = (
    PRUNE
    + """
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
redis.call('HSET', KEYS[2], ARGV[3], ARGV[4])
redis.call('EXPIRE', KEYS[1], 180)
redis.call('EXPIRE', KEYS[2], 180)
return 1
"""
)
READ_PRESENCE = PRUNE + "return redis.call('HVALS', KEYS[2])"


@router.post("/traffic/events", status_code=202)
async def track(data: TrafficInput, request: Request, db: DB):
    check_origin(request)
    if request.headers.get("dnt") == "1" or request.headers.get("sec-gpc") == "1":
        return {"ok": True}
    if re.search(r"bot|crawler|spider|headless", request.headers.get("user-agent", ""), re.I):
        return {"ok": True}
    await throttle("traffic:" + client_ip(request), 240, 60)
    stamp = now()
    visitor = digest(
        settings().secret_key + ":traffic:" + str(data.visitor_id) + stamp.astimezone(PKT).date().isoformat()
    )
    presence_visitor = digest(settings().secret_key + ":presence:" + str(data.visitor_id))
    if data.kind == "page_view":
        await db.execute(
            insert(TrafficPageView)
            .values(
                id=str(data.event_id),
                visitor_hash=visitor,
                path=data.path,
                created_at=stamp,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
    client = Redis.from_url(settings().redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
    try:
        await client.eval(
            UPDATE_PRESENCE,
            2,
            *presence_keys(),
            stamp.timestamp() - 120,
            stamp.timestamp(),
            presence_visitor,
            data.path,
        )
    except (RedisError, OSError):
        # Historical page views still commit if the presence service is unavailable.
        pass
    finally:
        await client.aclose()
    return {"ok": True}


@router.get("/admin/traffic")
async def report(actor: Admin, db: DB):
    stamp = now()
    start = datetime.combine(stamp.astimezone(PKT).date(), time.min, PKT)
    views, visitors = (
        await db.execute(
            select(func.count(), func.count(func.distinct(TrafficPageView.visitor_hash))).where(
                TrafficPageView.created_at >= start
            )
        )
    ).one()
    first_minute = stamp.replace(second=0, microsecond=0) - timedelta(minutes=29)
    minute = func.date_trunc("minute", TrafficPageView.created_at)
    counts = dict(
        (
            await db.execute(
                select(minute, func.count())
                .where(TrafficPageView.created_at >= first_minute)
                .group_by(minute)
            )
        ).all()
    )
    recent = (
        await db.execute(
            select(TrafficPageView.path, TrafficPageView.created_at)
            .order_by(TrafficPageView.created_at.desc())
            .limit(20)
        )
    ).all()
    client = Redis.from_url(settings().redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
    available, pages = True, []
    try:
        pages = await client.eval(READ_PRESENCE, 2, *presence_keys(), stamp.timestamp() - 120)
    except (RedisError, OSError):
        available = False
    finally:
        await client.aclose()
    return {
        "generatedAt": stamp.isoformat(),
        "timezone": "Asia/Karachi",
        "activeWindowSeconds": 120,
        "realtimeAvailable": available,
        "onlineVisitors": len(pages) if available else None,
        "today": {"pageViews": views, "uniqueVisitors": visitors},
        "activePages": [{"path": path, "visitors": count} for path, count in Counter(pages).most_common(30)],
        "minutes": [
            {
                "time": (first_minute + timedelta(minutes=i)).isoformat(),
                "pageViews": counts.get(first_minute + timedelta(minutes=i), 0),
            }
            for i in range(30)
        ],
        "recent": [{"path": path, "time": timestamp.isoformat()} for path, timestamp in recent],
    }
