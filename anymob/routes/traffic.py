"""Anonymous public-site traffic. Presence expires after two minutes."""

import json
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request
from pydantic import Field, field_validator
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import extract, func, select, union_all
from sqlalchemy.dialects.postgresql import insert

from anymob.common import DB, client_ip, digest, fail, from_proxy
from anymob.config import settings
from anymob.db import now
from anymob.models import TrafficDailyTotal, TrafficPageView
from anymob.schemas import Input
from anymob.security import check_origin, permission, throttle
from anymob.services.traffic import clean_source, describe_source, device, location, traffic_day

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
    """Last-seen times, each visitor's latest page and details, and when their visit began."""
    prefix = "traffic:{" + digest(settings().frontend_url + settings().environment)[:16] + "}"
    return prefix + ":active", prefix + ":pages", prefix + ":visits"


class TrafficInput(Input):
    visitor_id: UUID
    event_id: UUID
    path: str
    kind: Literal["page_view", "heartbeat"]
    # Sent with the first page of a visit: "direct", the referring site's host, or "utm:<campaign>".
    source: str | None = Field(None, max_length=200)
    # Whether this browser visited before today.
    returning: bool | None = None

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
for _, id in ipairs(stale) do
  redis.call('HDEL', KEYS[2], id)
  redis.call('HDEL', KEYS[3], id .. ':since', id .. ':views', id .. ':entry', id .. ':source')
end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
"""
# A visit begins when a browser appears with no presence; it ends after two quiet minutes.
UPDATE_PRESENCE = (
    PRUNE
    + """
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
redis.call('HSET', KEYS[2], ARGV[3], ARGV[4])
redis.call('HSETNX', KEYS[3], ARGV[3] .. ':since', ARGV[2])
redis.call('HSETNX', KEYS[3], ARGV[3] .. ':entry', ARGV[5])
if ARGV[6] == '1' then redis.call('HINCRBY', KEYS[3], ARGV[3] .. ':views', 1) end
if ARGV[7] ~= '' then redis.call('HSETNX', KEYS[3], ARGV[3] .. ':source', ARGV[7]) end
for i = 1, 3 do redis.call('EXPIRE', KEYS[i], 180) end
return 1
"""
)
READ_PRESENCE = (
    PRUNE
    + """
return {
  redis.call('ZRANGE', KEYS[1], 0, -1, 'WITHSCORES'),
  redis.call('HGETALL', KEYS[2]),
  redis.call('HGETALL', KEYS[3]),
}
"""
)
LIVE_VISITOR_LIMIT = 100


def pairs(values):
    return dict(zip(values[::2], values[1::2], strict=False))


def presence(raw, stamp):
    """Active visitors, most recently active first, from the three presence structures."""
    seen, details, visits = pairs(raw[0]), pairs(raw[1]), pairs(raw[2])
    visitors = []
    for visitor, last in seen.items():
        value = details.get(visitor)
        if value is None:
            continue
        try:
            detail = json.loads(value)
        except ValueError:
            # Presence written before details were recorded held only the path.
            detail = {"path": value}
        if not isinstance(detail, dict):
            detail = {"path": str(detail)}
        since = float(visits.get(visitor + ":since") or last)
        source = describe_source(visits.get(visitor + ":source"))
        visitors.append(
            {
                "id": digest("live:" + visitor)[:12],
                "path": detail.get("path"),
                "entryPath": visits.get(visitor + ":entry") or detail.get("path"),
                "country": detail.get("country"),
                "region": detail.get("region"),
                "city": detail.get("city"),
                "latitude": detail.get("latitude"),
                "longitude": detail.get("longitude"),
                "device": detail.get("device"),
                "browser": detail.get("browser"),
                "os": detail.get("os"),
                "returning": detail.get("returning"),
                "source": source["source"],
                "sourceLabel": source["label"],
                "channel": source["channel"],
                "pageViews": max(1, int(visits.get(visitor + ":views") or 0)),
                "startedAt": datetime.fromtimestamp(since, stamp.tzinfo).isoformat(),
                "lastSeenAt": datetime.fromtimestamp(float(last), stamp.tzinfo).isoformat(),
            }
        )
    visitors.sort(key=lambda row: row["lastSeenAt"], reverse=True)
    return visitors


def live_summary(visitors):
    """Counts over every active visitor; the visitor list itself is capped."""
    places = {}
    for row in visitors:
        if not row["country"]:
            continue
        key = (row["country"], row["region"], row["city"])
        place = places.setdefault(
            key,
            {
                "country": row["country"],
                "region": row["region"],
                "city": row["city"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "visitors": 0,
            },
        )
        place["visitors"] += 1
        if place["latitude"] is None and row["latitude"] is not None:
            place["latitude"], place["longitude"] = row["latitude"], row["longitude"]
    counted = lambda field: [  # noqa: E731
        {"key": key, "visitors": count}
        for key, count in Counter(row[field] or "unknown" for row in visitors).most_common()
    ]
    return {
        "locations": sorted(places.values(), key=lambda place: (-place["visitors"], place["city"] or "")),
        "unlocated": sum(1 for row in visitors if not row["country"]),
        "devices": counted("device"),
        "channels": counted("channel"),
        "countries": [
            {"country": key, "visitors": count}
            for key, count in Counter(row["country"] for row in visitors if row["country"]).most_common()
        ],
    }


@router.get("/admin/traffic/history")
async def history(
    actor: Admin,
    db: DB,
    start_date: Annotated[date, Query(alias="startDate")],
    end_date: Annotated[date, Query(alias="endDate")],
    group_by: Annotated[Literal["day", "month"], Query(alias="groupBy")] = "day",
):
    today = now().astimezone(PKT).date()
    limit = 366 if group_by == "day" else 3660
    if end_date < start_date or (end_date - start_date).days >= limit:
        fail(422, f"Choose an ordered date range of at most {limit} days")
    if end_date > today:
        fail(422, "The end date cannot be in the future")
    start = datetime.combine(start_date, time.min, PKT)
    end = datetime.combine(end_date + timedelta(days=1), time.min, PKT)
    day = traffic_day()
    # A single statement sees either the archived or raw rows during cron's
    # atomic move, so reports cannot lose or double-count a day's traffic.
    daily = union_all(
        select(
            day.label("day"),
            func.count().label("page_views"),
            func.count(func.distinct(TrafficPageView.visitor_hash)).label("unique_visitors"),
        )
        .where(TrafficPageView.created_at >= start, TrafficPageView.created_at < end)
        .group_by(day),
        select(TrafficDailyTotal.day, TrafficDailyTotal.page_views, TrafficDailyTotal.unique_visitors).where(
            TrafficDailyTotal.day >= start_date, TrafficDailyTotal.day <= end_date
        ),
    ).subquery()
    rows = (
        await db.execute(
            select(
                daily.c.day,
                func.sum(daily.c.page_views),
                func.sum(daily.c.unique_visitors),
            ).group_by(daily.c.day)
        )
    ).all()
    buckets = {}
    cursor = start_date
    while cursor <= end_date:
        key = cursor.isoformat() if group_by == "day" else cursor.strftime("%Y-%m")
        buckets.setdefault(key, {"period": key, "pageViews": 0, "dailyVisitors": 0})
        cursor += timedelta(days=1)
    for day_value, views, visitors in rows:
        key = day_value.isoformat() if group_by == "day" else day_value.strftime("%Y-%m")
        buckets[key]["pageViews"] += int(views)
        buckets[key]["dailyVisitors"] += int(visitors)
    periods = list(buckets.values())
    return {
        "timezone": "Asia/Karachi",
        "startDate": start_date.isoformat(),
        "endDate": end_date.isoformat(),
        "groupBy": group_by,
        "totals": {
            "pageViews": sum(row["pageViews"] for row in periods),
            "dailyVisitors": sum(row["dailyVisitors"] for row in periods),
        },
        "periods": periods,
    }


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
    # Only the site's proxy may say where a visitor is; the IP address itself is never stored.
    place = location(request.headers if from_proxy(request) else {})
    software = device(request.headers.get("user-agent", ""))
    source = clean_source(data.source) if data.kind == "page_view" else None
    if data.kind == "page_view":
        await db.execute(
            insert(TrafficPageView)
            .values(
                id=str(data.event_id),
                visitor_hash=visitor,
                path=data.path,
                created_at=stamp,
                source=source,
                returning=data.returning,
                **place,
                **software,
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
    detail = json.dumps(
        {"path": data.path, "returning": data.returning, **place, **software}, separators=(",", ":")
    )
    client = Redis.from_url(
        settings().redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
    )
    try:
        await client.eval(
            UPDATE_PRESENCE,
            3,
            *presence_keys(),
            stamp.timestamp() - 120,
            stamp.timestamp(),
            presence_visitor,
            detail,
            data.path,
            "1" if data.kind == "page_view" else "0",
            source or "",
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
    visitors_count = func.count(func.distinct(TrafficPageView.visitor_hash))
    views, visitors = (
        await db.execute(select(func.count(), visitors_count).where(TrafficPageView.created_at >= start))
    ).one()
    # Yesterday up to the same time of day, so a morning is never compared with a whole day.
    earlier_views, earlier_visitors = (
        await db.execute(
            select(func.count(), visitors_count).where(
                TrafficPageView.created_at >= start - timedelta(days=1),
                TrafficPageView.created_at < stamp - timedelta(days=1),
            )
        )
    ).one()
    first_minute = stamp.replace(second=0, microsecond=0) - timedelta(minutes=29)
    minute = func.date_trunc("minute", TrafficPageView.created_at)
    counts = {
        moment: (page_views, unique)
        for moment, page_views, unique in (
            await db.execute(
                select(minute, func.count(), visitors_count)
                .where(TrafficPageView.created_at >= first_minute)
                .group_by(minute)
            )
        ).all()
    }
    recent = (
        (await db.execute(select(TrafficPageView).order_by(TrafficPageView.created_at.desc()).limit(25)))
        .scalars()
        .all()
    )
    client = Redis.from_url(
        settings().redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2
    )
    available, live = True, []
    try:
        live = presence(await client.eval(READ_PRESENCE, 3, *presence_keys(), stamp.timestamp() - 120), stamp)
    except (RedisError, OSError):
        available = False
    finally:
        await client.aclose()
    return {
        "generatedAt": stamp.isoformat(),
        "timezone": "Asia/Karachi",
        "activeWindowSeconds": 120,
        "realtimeAvailable": available,
        "onlineVisitors": len(live) if available else None,
        "today": {"pageViews": views, "uniqueVisitors": visitors},
        "yesterday": {"pageViews": earlier_views, "uniqueVisitors": earlier_visitors},
        "activePages": [
            {"path": path, "visitors": count}
            for path, count in Counter(row["path"] for row in live).most_common(30)
        ],
        "live": {"visitors": live[:LIVE_VISITOR_LIMIT], **live_summary(live)},
        "minutes": [
            {
                "time": (first_minute + timedelta(minutes=i)).isoformat(),
                "pageViews": counts.get(first_minute + timedelta(minutes=i), (0, 0))[0],
                "visitors": counts.get(first_minute + timedelta(minutes=i), (0, 0))[1],
            }
            for i in range(30)
        ],
        "recent": [recent_view(row) for row in recent],
    }


def recent_view(row: TrafficPageView):
    source = describe_source(row.source)
    return {
        "path": row.path,
        "time": row.created_at.isoformat(),
        "country": row.country,
        "region": row.region,
        "city": row.city,
        "device": row.device,
        "browser": row.browser,
        "os": row.os,
        "returning": row.returning,
        "source": source["source"],
        "sourceLabel": source["label"],
        "channel": source["channel"],
    }


INSIGHT_DAYS = {"today": 1, "7d": 7, "30d": 30}


@router.get("/admin/traffic/insights")
async def insights(
    actor: Admin,
    db: DB,
    period: Annotated[Literal["today", "7d", "30d"], Query(alias="range")] = "today",
):
    """Where visitors came from and what they used, over detailed page views (kept for 30 days)."""
    stamp = now()
    today = stamp.astimezone(PKT).date()
    start_day = today - timedelta(days=INSIGHT_DAYS[period] - 1)
    start = datetime.combine(start_day, time.min, PKT)
    view = TrafficPageView
    in_range = view.created_at >= start
    views = func.count()
    # The visitor hash changes daily, so over several days this is the sum of daily visitors.
    visitors = func.count(func.distinct(view.visitor_hash))

    async def rows(*columns, where=(), order=None, limit=None):
        statement = select(*columns, views, visitors).where(in_range, *where).group_by(*columns)
        statement = statement.order_by(*(order if order is not None else (visitors.desc(), views.desc())))
        if limit:
            statement = statement.limit(limit)
        return (await db.execute(statement)).all()

    total_views, total_visitors, returning, new, entries = (
        await db.execute(
            select(
                views,
                visitors,
                func.count(func.distinct(view.visitor_hash)).filter(view.returning.is_(True)),
                func.count(func.distinct(view.visitor_hash)).filter(view.returning.is_(False)),
                func.count().filter(view.source.is_not(None)),
            ).where(in_range)
        )
    ).one()
    places = await rows(view.country, view.region, view.city, where=[view.country.is_not(None)], limit=60)
    coordinates = {
        (country, region, city): (latitude, longitude)
        for country, region, city, latitude, longitude in (
            await db.execute(
                select(
                    view.country, view.region, view.city, func.avg(view.latitude), func.avg(view.longitude)
                )
                .where(in_range, view.country.is_not(None), view.latitude.is_not(None))
                .group_by(view.country, view.region, view.city)
            )
        ).all()
    }
    unlocated = (await db.execute(select(views, visitors).where(in_range, view.country.is_(None)))).one()
    sources = {}
    channels = Counter()
    for source, count, _ in await rows(
        view.source, where=[view.source.is_not(None)], order=[views.desc()], limit=200
    ):
        described = describe_source(source)
        entry = sources.setdefault(
            described["label"], {"label": described["label"], "channel": described["channel"], "visits": 0}
        )
        entry["visits"] += count
        channels[described["channel"]] += count
    day_of_week = extract("isodow", func.timezone("Asia/Karachi", view.created_at))
    hour = extract("hour", func.timezone("Asia/Karachi", view.created_at))
    heatmap = (
        await db.execute(select(day_of_week, hour, views).where(in_range).group_by(day_of_week, hour))
    ).all()

    def breakdown(results, *names):
        return [
            {
                **dict(zip(names, values[: len(names)], strict=True)),
                "pageViews": values[-2],
                "visitors": values[-1],
            }
            for values in results
        ]

    return {
        "range": period,
        "startDate": start_day.isoformat(),
        "endDate": today.isoformat(),
        "timezone": "Asia/Karachi",
        "totals": {
            "pageViews": total_views,
            "visitors": total_visitors,
            "returningVisitors": returning,
            "newVisitors": new,
            "visits": entries,
        },
        "locations": [
            {
                **place,
                "latitude": coordinates.get((place["country"], place["region"], place["city"]), (None, None))[
                    0
                ],
                "longitude": coordinates.get(
                    (place["country"], place["region"], place["city"]), (None, None)
                )[1],
            }
            for place in breakdown(places, "country", "region", "city")
        ],
        "unlocated": {"pageViews": unlocated[0], "visitors": unlocated[1]},
        "countries": breakdown(
            await rows(view.country, where=[view.country.is_not(None)], limit=12), "country"
        ),
        "regions": breakdown(
            await rows(view.country, view.region, where=[view.region.is_not(None)], limit=12),
            "country",
            "region",
        ),
        "devices": breakdown(await rows(view.device, where=[view.device.is_not(None)]), "device"),
        "browsers": breakdown(
            await rows(view.browser, where=[view.browser.is_not(None)], limit=8), "browser"
        ),
        "systems": breakdown(await rows(view.os, where=[view.os.is_not(None)], limit=8), "os"),
        "pages": breakdown(await rows(view.path, order=[views.desc()], limit=10), "path"),
        "sources": sorted(sources.values(), key=lambda row: -row["visits"])[:10],
        "channels": [{"channel": key, "visits": count} for key, count in channels.most_common()],
        "heatmap": [
            {"dayOfWeek": int(day), "hour": int(hour_value), "pageViews": count}
            for day, hour_value, count in heatmap
        ],
    }
