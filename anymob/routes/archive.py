"""Admin → Archive: soft-deleted items to restore or erase, and expired ads to renew or clear.

Viewing and restoring need the `manage_archive` permission; erasing for good also needs Super Admin.
"""

from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import delete, func, or_, select

from anymob.common import DB, Page, audit, fail, paginated, record
from anymob.db import now
from anymob.models import Classified, Preference, TrashEntry, User
from anymob.routes.admin import super_admin
from anymob.schemas import Input
from anymob.security import permission
from anymob.services import archive as svc

router = APIRouter(tags=["Archive"])
ArchiveAdmin = Annotated[User, Depends(permission("manage_archive"))]
Kind = Literal["user", "vendor", "product", "ad", "review", "message"]


class Ids(Input):
    ids: list[str] = Field(min_length=1, max_length=100)


class TrashInput(Ids):
    reason: str = Field(default="", max_length=2000)


class RenewInput(Ids):
    days: Literal[7, 30, 60] = 30


@router.get("/admin/archive/summary")
async def summary(actor: ArchiveAdmin, db: DB):
    await svc.heal(db)
    week_ago = now() - timedelta(days=7)
    rows = (
        await db.execute(
            select(
                TrashEntry.kind,
                func.count(),
                func.max(TrashEntry.created_at),
                func.min(TrashEntry.created_at),
                func.count().filter(TrashEntry.created_at >= week_ago),
            ).group_by(TrashEntry.kind)
        )
    ).all()
    by_kind = {kind: (count, latest, oldest, recent) for kind, count, latest, oldest, recent in rows}
    roles = dict(
        (
            await db.execute(
                select(TrashEntry.deleted_by_role, func.count()).group_by(TrashEntry.deleted_by_role)
            )
        ).all()
    )
    expired, expired_recent = (
        await db.execute(
            select(func.count(), func.count().filter(Classified.expires_at >= week_ago)).where(
                Classified.status == "expired"
            )
        )
    ).one()
    oldest = min((row[2] for row in by_kind.values()), default=None)
    return {
        "deleted": {kind: by_kind.get(kind, (0,))[0] for kind in svc.KINDS},
        "deletedTotal": sum(row[0] for row in by_kind.values()),
        # The newest entry of each kind, for "latest 2 days ago"; null when there is none.
        "latest": {kind: by_kind[kind][1].isoformat() if kind in by_kind else None for kind in svc.KINDS},
        "deletedThisWeek": sum(row[3] for row in by_kind.values()),
        "byRole": {role: roles.get(role, 0) for role in ("admin", "owner", "system")},
        "oldest": oldest.isoformat() if oldest else None,
        "expiredAds": expired or 0,
        "expiredThisWeek": expired_recent or 0,
        "canPurge": actor.admin_role == "super_admin",
    }


@router.get("/admin/archive/items")
async def items(actor: ArchiveAdmin, db: DB, page: Page, kind: Kind | None = None, search: str = ""):
    await svc.heal(db)
    query = select(TrashEntry)
    if kind:
        query = query.where(TrashEntry.kind == kind)
    if search.strip():
        needle = f"%{search.strip()[:160]}%"
        query = query.where(
            or_(
                TrashEntry.title.ilike(needle),
                TrashEntry.subtitle.ilike(needle),
                TrashEntry.reason.ilike(needle),
            )
        )
    result = await paginated(db, query.order_by(TrashEntry.created_at.desc()), page, lambda row: row)
    entries: list[TrashEntry] = result["items"]
    deleters = {
        user.id: user.full_name
        for user in (
            await db.scalars(select(User).where(User.id.in_({e.deleted_by for e in entries if e.deleted_by})))
        ).all()
    }
    keeps = await svc.impact(db, entries)
    result["items"] = [
        {
            **record(entry, exclude={"previous"}),
            "deletedByName": deleters.get(entry.deleted_by or "", ""),
            "previousStatus": (entry.previous or {}).get("status"),
            "keeps": keeps.get(entry.target_id, {}),
        }
        for entry in entries
    ]
    return result


async def _entries(db, kind: str, ids: list[str]) -> list[TrashEntry]:
    rows = (
        await db.scalars(
            select(TrashEntry).where(TrashEntry.kind == kind, TrashEntry.id.in_(ids)).with_for_update()
        )
    ).all()
    if len(rows) != len(set(ids)):
        fail(404, "Some of these items are no longer in the archive. Reload and try again.")
    return list(rows)


@router.post("/admin/archive/items/{kind}/restore")
async def restore(kind: Kind, data: Ids, actor: ArchiveAdmin, request: Request, db: DB):
    restored = 0
    for entry in await _entries(db, kind, data.ids):
        restored += int(await svc.restore(db, entry, actor, request))
    return {"restored": restored}


@router.post("/admin/archive/targets/{kind}/{target_id}/restore")
async def restore_target(kind: Kind, target_id: str, actor: ArchiveAdmin, request: Request, db: DB):
    await svc.heal(db)
    entry = await db.scalar(
        select(TrashEntry).where(TrashEntry.kind == kind, TrashEntry.target_id == target_id).with_for_update()
    )
    if entry is None:
        fail(404, "This item is not in the archive.")
    await svc.restore(db, entry, actor, request)
    return {"restored": 1}


@router.post("/admin/archive/items/{kind}/purge")
async def purge(kind: Kind, data: Ids, actor: ArchiveAdmin, request: Request, db: DB):
    super_admin(actor)
    entries = await _entries(db, kind, data.ids)
    for entry in entries:
        await svc.purge(db, entry, actor, request)
    return {"purged": len(entries)}


# --- Expired ads ---------------------------------------------------------------------------------


@router.get("/admin/archive/expired-ads")
async def expired_ads(actor: ArchiveAdmin, db: DB, page: Page, search: str = ""):
    query = (
        select(Classified, User)
        .join(User, User.id == Classified.seller_id)
        .where(Classified.status == "expired")
    )
    if search.strip():
        needle = f"%{search.strip()[:160]}%"
        query = query.where(
            or_(Classified.title.ilike(needle), User.full_name.ilike(needle), Classified.city.ilike(needle))
        )
    total = await db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    rows = (
        await db.execute(
            query.order_by(Classified.expires_at.desc()).offset((page.page - 1) * page.size).limit(page.size)
        )
    ).all()
    return {
        "items": [
            {
                "id": ad.id,
                "title": ad.title,
                "slug": ad.slug,
                "image": ad.images[0] if ad.images else "",
                "price": float(ad.price),
                "city": ad.city,
                "sellerId": seller.id,
                "sellerName": seller.full_name,
                "views": int((ad.data or {}).get("views", 0)),
                "expiresAt": ad.expires_at.isoformat() if ad.expires_at else None,
                "createdAt": ad.created_at.isoformat(),
            }
            for ad, seller in rows
        ],
        "total": total,
        "page": page.page,
        "pageSize": page.size,
        "pageCount": max(1, ((total or 0) + page.size - 1) // page.size),
        "hasMore": page.page * page.size < (total or 0),
    }


async def _expired(db, ids: list[str]) -> list[Classified]:
    rows = (
        await db.scalars(
            select(Classified).where(Classified.id.in_(ids), Classified.status == "expired").with_for_update()
        )
    ).all()
    if len(rows) != len(set(ids)):
        fail(409, "Some of these ads are no longer expired. Reload and try again.")
    return list(rows)


@router.post("/admin/archive/expired-ads/renew")
async def renew(data: RenewInput, actor: ArchiveAdmin, request: Request, db: DB):
    from anymob.services.commerce import notify

    until = now() + timedelta(days=data.days)
    for ad in await _expired(db, data.ids):
        before = record(ad)
        ad.status, ad.expires_at = "active", until
        await audit(db, actor, request, "ad.renewed", ad, before=before, note=f"Renewed for {data.days} days")
        await notify(
            db,
            ad.seller_id,
            f'"{ad.title}" is live again'[:200],
            f"An AnyMob admin renewed your ad. It stays live until {until.strftime('%d %b %Y')}.",
            "/my-ads",
        )
    return {"renewed": len(data.ids), "expiresAt": until.isoformat()}


@router.post("/admin/archive/expired-ads/trash")
async def trash(data: TrashInput, actor: ArchiveAdmin, request: Request, db: DB):
    from anymob.services.catalog import end_featuring

    for ad in await _expired(db, data.ids):
        before = record(ad)
        await svc.put(db, "ad", ad, actor=actor, by="admin", reason=data.reason or "Expired ad cleared")
        ad.status = "archived"
        await end_featuring(db, ad)
        await audit(
            db,
            actor,
            request,
            "catalog.moderated",
            ad,
            before=before,
            note=data.reason or "Expired ad cleared",
        )
    return {"trashed": len(data.ids)}


@router.post("/admin/archive/expired-ads/purge")
async def purge_expired(data: Ids, actor: ArchiveAdmin, request: Request, db: DB):
    super_admin(actor)
    for ad in await _expired(db, data.ids):
        svc.purge_audit(db, actor, request, "ad", ad.id, ad.title)
        await db.execute(delete(Preference).where(Preference.target_id == ad.id))
        await db.delete(ad)
    return {"purged": len(data.ids)}
