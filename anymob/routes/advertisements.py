"""Banner advertisements: admin management, the live set the site renders, and anonymous counts.

Each banner fills one of a fixed set of slots (`SLOTS`). Pages render every live banner of a slot at the
exact shape of its image, so the space is reserved before the image loads; several live banners in one slot
take turns, one per page view. Counts are per banner per day and identify no one.
"""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import gcd
from typing import Annotated, Literal, get_args
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AwareDatetime, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from anymob.common import DB, audit, client_ip, fail, get, record
from anymob.config import settings
from anymob.db import now
from anymob.models import Advertisement, AdvertisementDailyStat, Upload
from anymob.schemas import Input
from anymob.security import check_origin, permission, throttle
from anymob.services.catalog import validate_media

router = APIRouter(tags=["Advertisements"])
# Banners share the homepage with the slider and popups, which this permission already governs.
AdsAdmin = Annotated[object, Depends(permission("edit_settings"))]
PKT = ZoneInfo("Asia/Karachi")
MEDIA_URL = re.compile(r"/api/v1/media/[a-zA-Z0-9-]+")
UNSAFE_LINK = re.compile(r"[\\\s\x00-\x1f\x7f]")
BOTS = re.compile(r"bot|crawler|spider|headless", re.I)

# How far an image's shape may stray from its slot's. Pages show each banner at its own shape, uncropped.
RATIO_TOLERANCE = 0.2
# Live banners sent per slot; the site picks one of them for each page view.
MAX_LIVE_PER_SLOT = 10


@dataclass(frozen=True)
class Slot:
    label: str
    placement: str
    desktop: tuple[int, int]
    # A separate phone image, where the desktop shape would be too thin on a narrow screen. None: one
    # image for every screen.
    mobile: tuple[int, int] | None


SlotKey = Literal["home_hero", "home_mid_feed", "listing_top", "listing_sidebar", "footer_banner"]
SLOTS: dict[str, Slot] = {
    "home_hero": Slot(
        "Homepage · top banner",
        "Homepage, directly under the hero slider and search bar",
        (1200, 300),
        (800, 400),
    ),
    "home_mid_feed": Slot(
        "Homepage · mid-page banner",
        "Homepage, between Featured Ads and the product sections",
        (1200, 200),
        (900, 300),
    ),
    "listing_top": Slot(
        "Listing pages · top banner",
        "Featured Phones, Top Deals, Classified Ads, category and brand pages, above the results",
        (1200, 150),
        (900, 300),
    ),
    "listing_sidebar": Slot(
        "Sidebar",
        "Under the filters on category and brand pages (desktop only), and under the seller card on "
        "classified ad pages",
        (600, 500),
        None,
    ),
    "footer_banner": Slot(
        "Site-wide · above the footer",
        "Every public page except sign-in, checkout and account forms, just above the footer",
        (1200, 150),
        (900, 300),
    ),
}
assert set(SLOTS) == set(get_args(SlotKey)), "SlotKey and SLOTS must list the same slots"


def ratio(width: int, height: int) -> str:
    divisor = gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def slot_view(key: str, slot: Slot) -> dict:
    def size(dims):
        return {"width": dims[0], "height": dims[1], "ratio": ratio(*dims)} if dims else None

    return {
        "key": key,
        "label": slot.label,
        "placement": slot.placement,
        "desktop": size(slot.desktop),
        "mobile": size(slot.mobile),
    }


def site_hosts() -> set[str]:
    cfg = settings()
    return {
        host for host in (urlsplit(url).hostname for url in [cfg.frontend_url, *cfg.cors_origins]) if host
    }


def destination(href: str) -> str:
    """A page path on this site, or an http(s) address elsewhere. A full address on this site becomes its
    path, so it opens in the same tab and is not marked as a sponsored outbound link."""
    if UNSAFE_LINK.search(href):
        fail(422, "The link cannot contain spaces, backslashes or control characters")
    if href.startswith("/") and not href.startswith("//"):
        return href
    try:
        parts = urlsplit(href)
        host = parts.hostname
    except ValueError:
        host = None
    if not host or parts.scheme not in {"http", "https"} or "@" in parts.netloc:
        fail(422, "Use a full address starting with https:// or a page on this site such as /deals")
    if host in site_hosts():
        return urlunsplit(("", "", parts.path or "/", parts.query, parts.fragment))
    return href


def status(row: Advertisement, at: datetime) -> str:
    if not row.is_active:
        return "paused"
    if row.starts_at and row.starts_at > at:
        return "scheduled"
    if row.ends_at and row.ends_at <= at:
        return "ended"
    return "live"


def live_now(at: datetime):
    return and_(
        Advertisement.is_active.is_(True),
        or_(Advertisement.starts_at.is_(None), Advertisement.starts_at <= at),
        or_(Advertisement.ends_at.is_(None), Advertisement.ends_at > at),
    )


def admin_view(row: Advertisement, totals=(0, 0), at: datetime | None = None) -> dict:
    impressions, clicks = totals
    return {
        **record(row),
        "status": status(row, at or now()),
        "impressions": int(impressions),
        "clicks": int(clicks),
    }


def public_view(row: Advertisement) -> dict:
    return {
        "id": row.id,
        "slot": row.slot,
        "href": row.href,
        "alt": row.alt,
        "external": not row.href.startswith("/"),
        "image": {"url": row.image, "width": row.image_width, "height": row.image_height},
        "mobileImage": (
            {"url": row.mobile_image, "width": row.mobile_width, "height": row.mobile_height}
            if row.mobile_image
            else None
        ),
        # Lets a long-open tab stop showing a banner whose run has ended.
        "endsAt": row.ends_at.isoformat() if row.ends_at else None,
    }


class AdvertisementInput(Input):
    name: str = Field(min_length=1, max_length=120)
    slot: SlotKey
    image: str = Field(min_length=1, max_length=200)
    mobile_image: str = Field(default="", max_length=200)
    href: str = Field(min_length=1, max_length=1000)
    alt: str = Field(default="", max_length=200)
    is_active: bool = True
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None


async def banner_size(db, actor, url: str, kept: set[str], target: tuple[int, int], label: str):
    """The processed image's size, checked against the slot. Only images new to this banner must be the
    admin's own uploads; another admin may edit a banner without uploading its images again."""
    if not MEDIA_URL.fullmatch(url):
        fail(422, f"Upload the {label} image through the media library")
    if url not in kept:
        await validate_media(db, actor.id, {url})
    upload = await db.get(Upload, url.rsplit("/", 1)[1])
    if not upload or upload.status != "ready":
        fail(422, f"The {label} image is no longer available; upload it again")
    width, height = (upload.data or {}).get("width"), (upload.data or {}).get("height")
    if not width or not height:
        fail(422, f"Upload the {label} image again so its size can be checked")
    target_width, target_height = target
    if abs((width / height) / (target_width / target_height) - 1) > RATIO_TOLERANCE:
        fail(
            422,
            f"The {label} image is {width} × {height} px, but this slot needs a {target_width} × "
            f"{target_height} px banner ({ratio(*target)}). Crop it to about that shape and upload it again.",
        )
    if width < target_width // 2:
        fail(
            422,
            f"The {label} image is only {width} px wide. Use one at least {target_width // 2} px wide "
            f"({target_width} px recommended) so it stays sharp.",
        )
    return width, height


async def write(db, actor, request: Request, data: AdvertisementInput, row: Advertisement | None = None):
    slot = SLOTS[data.slot]
    if data.mobile_image and not slot.mobile:
        fail(422, "This slot shows the same image on every screen; remove the mobile image")
    if data.starts_at and data.ends_at and data.ends_at <= data.starts_at:
        fail(422, "The banner must end after it starts")
    href = destination(data.href)
    kept = {row.image, row.mobile_image} - {""} if row else set()
    width, height = await banner_size(db, actor, data.image, kept, slot.desktop, "desktop")
    mobile_width = mobile_height = None
    if data.mobile_image:
        mobile_width, mobile_height = await banner_size(
            db, actor, data.mobile_image, kept, slot.mobile, "mobile"
        )
    before = record(row) if row else None
    row = row or Advertisement()
    row.name, row.slot, row.href, row.alt = data.name, data.slot, href, data.alt
    row.image, row.image_width, row.image_height = data.image, width, height
    row.mobile_image, row.mobile_width, row.mobile_height = data.mobile_image, mobile_width, mobile_height
    row.is_active, row.starts_at, row.ends_at = data.is_active, data.starts_at, data.ends_at
    row.updated_at = now()
    db.add(row)
    await db.flush()
    await audit(
        db, actor, request, "advertisement.updated" if before else "advertisement.created", row, before=before
    )
    return admin_view(row, (await totals(db, [row.id])).get(row.id, (0, 0)))


async def totals(db, ids: list[str] | None = None) -> dict[str, tuple[int, int]]:
    """All-time (impressions, clicks) per banner; banners never seen are missing."""
    query = select(
        AdvertisementDailyStat.advertisement_id,
        func.sum(AdvertisementDailyStat.impressions),
        func.sum(AdvertisementDailyStat.clicks),
    ).group_by(AdvertisementDailyStat.advertisement_id)
    if ids is not None:
        query = query.where(AdvertisementDailyStat.advertisement_id.in_(ids))
    return {
        id: (int(impressions), int(clicks)) for id, impressions, clicks in (await db.execute(query)).all()
    }


@router.get("/admin/advertisements")
async def admin_list(actor: AdsAdmin, db: DB):
    at = now()
    counts = await totals(db)
    rows = (await db.scalars(select(Advertisement).order_by(Advertisement.created_at.desc()))).all()
    return {
        "slots": [slot_view(key, slot) for key, slot in SLOTS.items()],
        "items": [admin_view(row, counts.get(row.id, (0, 0)), at) for row in rows],
    }


@router.post("/admin/advertisements", status_code=201)
async def create(data: AdvertisementInput, actor: AdsAdmin, request: Request, db: DB):
    return await write(db, actor, request, data)


@router.put("/admin/advertisements/{id}")
async def update(id: str, data: AdvertisementInput, actor: AdsAdmin, request: Request, db: DB):
    return await write(db, actor, request, data, await get(db, Advertisement, id, lock=True))


@router.delete("/admin/advertisements/{id}", status_code=204)
async def delete(id: str, actor: AdsAdmin, request: Request, db: DB):
    row = await get(db, Advertisement, id, lock=True)
    impressions, clicks = (await totals(db, [id])).get(id, (0, 0))
    await audit(
        db,
        actor,
        request,
        "advertisement.deleted",
        row,
        before=record(row),
        note=f"Deleted after {impressions} impressions and {clicks} clicks",
    )
    # Its daily counts go with it (ON DELETE CASCADE).
    await db.delete(row)
    return Response(status_code=204)


@router.get("/admin/advertisements/{id}/stats")
async def stats(id: str, actor: AdsAdmin, db: DB, days: Annotated[int, Query(ge=1, le=366)] = 30):
    await get(db, Advertisement, id)
    today = now().astimezone(PKT).date()
    start = today - timedelta(days=days - 1)
    counts = {
        day: (impressions, clicks)
        for day, impressions, clicks in (
            await db.execute(
                select(
                    AdvertisementDailyStat.day,
                    AdvertisementDailyStat.impressions,
                    AdvertisementDailyStat.clicks,
                ).where(AdvertisementDailyStat.advertisement_id == id, AdvertisementDailyStat.day >= start)
            )
        ).all()
    }
    series = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        day_impressions, day_clicks = counts.get(day, (0, 0))
        series.append(
            {"day": day.isoformat(), "impressions": int(day_impressions), "clicks": int(day_clicks)}
        )
    impressions, clicks = (await totals(db, [id])).get(id, (0, 0))
    return {
        "timezone": "Asia/Karachi",
        "days": series,
        "totals": {"impressions": impressions, "clicks": clicks},
    }


@router.get("/advertisements")
async def live(db: DB):
    rows = (
        await db.scalars(
            select(Advertisement)
            .where(live_now(now()))
            .order_by(Advertisement.slot, Advertisement.created_at)
        )
    ).all()
    per_slot = Counter()
    items = []
    for row in rows:
        per_slot[row.slot] += 1
        if per_slot[row.slot] <= MAX_LIVE_PER_SLOT:
            items.append(public_view(row))
    return {"items": items}


class EventsInput(Input):
    impressions: list[UUID] = Field(default_factory=list, max_length=20)
    clicks: list[UUID] = Field(default_factory=list, max_length=5)


@router.post("/advertisements/events", status_code=202)
async def track(data: EventsInput, request: Request, db: DB):
    check_origin(request)
    if BOTS.search(request.headers.get("user-agent", "")):
        return {"ok": True}
    await throttle("advertisements:" + client_ip(request), 120, 60)
    impressions = Counter(str(id) for id in data.impressions)
    clicks = Counter(str(id) for id in data.clicks)
    ids = set(impressions) | set(clicks)
    if not ids:
        return {"ok": True}
    # Only banners that are live count; a stale page cannot add to a paused or ended one.
    counted = (
        await db.scalars(select(Advertisement.id).where(Advertisement.id.in_(ids), live_now(now())))
    ).all()
    if not counted:
        return {"ok": True}
    day = now().astimezone(PKT).date()
    statement = insert(AdvertisementDailyStat).values(
        [
            {"advertisement_id": id, "day": day, "impressions": impressions[id], "clicks": clicks[id]}
            # Sorted, so concurrent requests lock the rows in the same order and never deadlock.
            for id in sorted(counted)
        ]
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["advertisement_id", "day"],
            set_={
                "impressions": AdvertisementDailyStat.impressions + statement.excluded.impressions,
                "clicks": AdvertisementDailyStat.clicks + statement.excluded.clicks,
            },
        )
    )
    return {"ok": True}
