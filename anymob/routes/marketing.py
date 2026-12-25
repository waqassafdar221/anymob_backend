"""Marketers and vendor referrals: the admin's tree, each marketer's own dashboard, and the public link.

Admin routes need the `manage_marketers` permission. Changing who is in the tree or where (creating,
editing, moving, deleting) and changing who a vendor is credited to also need Super Admin.
"""

import secrets
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import EmailStr, Field, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from anymob.common import BOTS, DB, advisory_lock, audit, client_ip, fail, get, record
from anymob.db import now, uid
from anymob.models import AuthSession, Marketer, MarketerDailyStat, Shop, User, VendorReferral
from anymob.routes.admin import contact_taken, super_admin
from anymob.schemas import Input, Name, phone_number
from anymob.security import Actor, check_origin, hash_password, permission, throttle
from anymob.services import marketing as svc

router = APIRouter(tags=["Marketing"])
MarketersAdmin = Annotated[User, Depends(permission("manage_marketers"))]
Days = Annotated[int, Query(ge=1, le=366)]


# --- Admin: marketers ---------------------------------------------------------------------------


class MarketerInput(Input):
    full_name: Name
    email: EmailStr
    phone: str
    city: Name = "Lahore"
    parent_id: str | None = None
    # Blank: a random code on create, the current one on edit.
    code: str | None = Field(default=None, max_length=16)
    monthly_target: int | None = Field(default=None, ge=0, le=100_000)
    notes: str = Field(default="", max_length=2000)
    _phone = field_validator("phone")(phone_number)


class LinkInput(Input):
    active: bool


async def signed_in(db, user_id: str) -> bool:
    return bool(await db.scalar(select(AuthSession.id).where(AuthSession.user_id == user_id).limit(1)))


@router.get("/admin/marketers")
async def admin_list(actor: MarketersAdmin, db: DB):
    items = await svc.tree_views(db)
    unassigned = await db.scalar(
        select(func.count())
        .select_from(Shop)
        .join(User, User.id == Shop.owner_id)
        .where(
            User.role == "vendor",
            Shop.is_deleted.is_(False),
            ~select(VendorReferral.id).where(VendorReferral.shop_id == Shop.id).exists(),
        )
    )
    return {
        "items": items,
        "totals": svc.totals(items),
        "unassignedVendors": unassigned,
        "maxDepth": svc.MAX_DEPTH,
        "linkBase": svc.referral_link(""),
    }


@router.get("/admin/marketers/code-check")
async def code_check(actor: MarketersAdmin, db: DB, code: str = "", exclude: str | None = None):
    """Whether a custom code is well formed and free, for the editor's live check."""
    normalized = svc.normalize_code(code)
    if not normalized:
        return {"code": code.strip().upper(), "valid": False, "available": False}
    query = select(Marketer.id).where(Marketer.code == normalized)
    if exclude:
        query = query.where(Marketer.id != exclude)
    return {"code": normalized, "valid": True, "available": not await db.scalar(query)}


@router.post("/admin/marketers", status_code=201)
async def create_marketer(data: MarketerInput, actor: MarketersAdmin, request: Request, db: DB):
    super_admin(actor)
    await advisory_lock(db, svc.TREE_LOCK)
    email = data.email.lower()
    if await contact_taken(db, email, data.phone):
        fail(409, "That email or phone already belongs to another account.")
    code = await svc.claim_code(db, data.code)
    parent = await svc.parent_for(db, data.parent_id)
    user = User(
        id=uid(),
        full_name=data.full_name,
        email=email,
        phone=data.phone,
        city=data.city,
        role="marketer",
        # Unusable until the marketer sets their own with the code in the welcome email.
        password_hash=hash_password(secrets.token_urlsafe(32)),
    )
    db.add(user)
    await db.flush()
    marketer = Marketer(
        id=uid(),
        user_id=user.id,
        code=code,
        monthly_target=data.monthly_target,
        notes=data.notes,
        created_by=actor.id,
        updated_at=now(),
    )
    svc.place_new(marketer, parent)
    db.add(marketer)
    await db.flush()
    await svc.send_welcome(db, user, marketer)
    await audit(db, actor, request, "marketer.created", marketer, note=f"Added marketer {user.full_name}")
    return await svc.view(db, marketer.id)


@router.put("/admin/marketers/{id}")
async def update_marketer(id: str, data: MarketerInput, actor: MarketersAdmin, request: Request, db: DB):
    super_admin(actor)
    await advisory_lock(db, svc.TREE_LOCK)
    marketer = await get(db, Marketer, id, lock=True)
    user = await get(db, User, marketer.user_id, lock=True)
    email = data.email.lower()
    if await contact_taken(db, email, data.phone, exclude=user.id):
        fail(409, "That email or phone already belongs to another account.")
    before = {**record(marketer), "user": record(user)}
    email_changed = email != user.email
    if email_changed or data.phone != user.phone:
        user.is_verified = False
    user.full_name, user.email, user.phone, user.city = data.full_name, email, data.phone, data.city
    if data.code and svc.normalize_code(data.code) != marketer.code:
        marketer.code = await svc.claim_code(db, data.code, exclude=marketer.id)
    moved = 0
    if (data.parent_id or None) != marketer.parent_id:
        moved = await svc.move(db, marketer, await svc.parent_for(db, data.parent_id))
    marketer.monthly_target, marketer.notes, marketer.updated_at = data.monthly_target, data.notes, now()
    # Someone who never signed in needs the welcome email at their new address.
    if email_changed and not await signed_in(db, user.id):
        await svc.send_welcome(db, user, marketer)
    note = f"Moved with {moved} sub-marketers" if moved else ""
    await audit(db, actor, request, "marketer.updated", marketer, before=before, note=note)
    return await svc.view(db, marketer.id)


@router.post("/admin/marketers/{id}/link")
async def set_link(id: str, data: LinkInput, actor: MarketersAdmin, request: Request, db: DB):
    marketer = await get(db, Marketer, id, lock=True)
    before = record(marketer)
    marketer.is_active, marketer.updated_at = data.active, now()
    await audit(
        db,
        actor,
        request,
        "marketer.link_on" if data.active else "marketer.link_off",
        marketer,
        before=before,
    )
    return await svc.view(db, marketer.id)


@router.post("/admin/marketers/{id}/resend-welcome")
async def resend_welcome(id: str, actor: MarketersAdmin, request: Request, db: DB):
    marketer = await get(db, Marketer, id)
    await throttle("marketer-welcome:" + id, 3, 3600)
    user = await get(db, User, marketer.user_id)
    if user.status != "active":
        fail(409, "This account is suspended. Reactivate it under Users first.")
    await svc.send_welcome(db, user, marketer)
    await audit(db, actor, request, "marketer.welcome_sent", marketer, note=f"Sent to {user.email}")
    return {"sent": True, "to": user.email}


@router.delete("/admin/marketers/{id}", status_code=204)
async def delete_marketer(id: str, actor: MarketersAdmin, request: Request, db: DB):
    """Only for a marketer with no credited vendors and no team, e.g. one added by mistake. Anyone
    else keeps their history: pause their link or suspend their account instead."""
    super_admin(actor)
    await advisory_lock(db, svc.TREE_LOCK)
    marketer = await get(db, Marketer, id, lock=True)
    if await db.scalar(select(VendorReferral.id).where(VendorReferral.marketer_id == id).limit(1)):
        fail(409, "This marketer has credited vendors. Pause their link instead, or move the vendors first.")
    if await db.scalar(select(Marketer.id).where(Marketer.parent_id == id).limit(1)):
        fail(409, "Move this marketer's team to another upline first.")
    user = await get(db, User, marketer.user_id, lock=True)
    await audit(
        db, actor, request, "marketer.deleted", marketer, before=record(marketer), note=user.full_name
    )
    # Daily visit counts go with it (ON DELETE CASCADE).
    await db.delete(marketer)
    await db.flush()
    if await signed_in(db, user.id):
        # They have used the account, so it stays as a plain member account, signed out everywhere.
        user.role = "user"
        await db.execute(update(AuthSession).where(AuthSession.user_id == user.id).values(revoked_at=now()))
    else:
        await db.delete(user)
    return Response(status_code=204)


@router.get("/admin/marketers/{id}/stats")
async def admin_stats(id: str, actor: MarketersAdmin, db: DB, days: Days = 30):
    return await svc.daily(db, await get(db, Marketer, id), days)


@router.get("/admin/marketers/{id}/referrals")
async def admin_referrals(id: str, actor: MarketersAdmin, db: DB):
    await get(db, Marketer, id)
    return {"items": await svc.referral_rows(db, marketer_id=id, private=True)}


# --- Admin: crediting vendors -------------------------------------------------------------------


class ReferralInput(Input):
    vendor_id: str
    marketer_id: str


class ReassignInput(Input):
    marketer_id: str


@router.get("/admin/referrals/unassigned")
async def unassigned_vendors(actor: MarketersAdmin, db: DB, search: str = ""):
    """Vendors credited to no marketer, newest first, e.g. ones signed up in person before the link."""
    query = (
        select(User, Shop)
        .join(Shop, Shop.owner_id == User.id)
        .where(
            User.role == "vendor",
            Shop.is_deleted.is_(False),
            ~select(VendorReferral.id).where(VendorReferral.shop_id == Shop.id).exists(),
        )
    )
    if search.strip():
        needle = f"%{search.strip()[:120]}%"
        query = query.where(
            or_(
                Shop.name.ilike(needle),
                User.full_name.ilike(needle),
                User.email.ilike(needle),
                User.phone.ilike(needle),
            )
        )
    rows = (await db.execute(query.order_by(Shop.created_at.desc()).limit(20))).all()
    return {
        "items": [
            {
                "vendorId": user.id,
                "shopId": shop.id,
                "shopName": shop.name,
                "ownerName": user.full_name,
                "email": user.email,
                "phone": user.phone,
                "city": shop.city,
                "verificationStatus": shop.verification_status,
            }
            for user, shop in rows
        ]
    }


@router.post("/admin/referrals", status_code=201)
async def credit_vendor(data: ReferralInput, actor: MarketersAdmin, request: Request, db: DB):
    super_admin(actor)
    vendor = await get(db, User, data.vendor_id)
    shop = await db.scalar(select(Shop).where(Shop.owner_id == vendor.id))
    if vendor.role != "vendor" or not shop:
        fail(422, "Only a vendor with a store can be credited.")
    marketer = await get(db, Marketer, data.marketer_id)
    if await db.scalar(select(VendorReferral.id).where(VendorReferral.vendor_id == vendor.id)):
        fail(409, "This vendor is already credited to a marketer. Reassign them from that marketer instead.")
    referral = VendorReferral(
        vendor_id=vendor.id,
        shop_id=shop.id,
        marketer_id=marketer.id,
        upline=svc.ancestor_ids(marketer),
        code=marketer.code,
        source="admin",
        converted_at=await svc.approved_at(db, shop),
        attributed_by=actor.id,
    )
    db.add(referral)
    await db.flush()
    await audit(db, actor, request, "referral.credited", referral, note=f"{shop.name} credited by an admin")
    return record(referral)


@router.put("/admin/referrals/{id}")
async def reassign_vendor(id: str, data: ReassignInput, actor: MarketersAdmin, request: Request, db: DB):
    super_admin(actor)
    referral = await get(db, VendorReferral, id, lock=True)
    marketer = await get(db, Marketer, data.marketer_id)
    before = record(referral)
    # The upline becomes the new marketer's: this corrects who brought the vendor in.
    referral.marketer_id, referral.upline, referral.code = (
        marketer.id,
        svc.ancestor_ids(marketer),
        marketer.code,
    )
    referral.attributed_by = actor.id
    await audit(db, actor, request, "referral.reassigned", referral, before=before)
    return record(referral)


@router.delete("/admin/referrals/{id}", status_code=204)
async def detach_vendor(id: str, actor: MarketersAdmin, request: Request, db: DB):
    super_admin(actor)
    referral = await get(db, VendorReferral, id, lock=True)
    await audit(db, actor, request, "referral.removed", referral, before=record(referral))
    await db.delete(referral)
    return Response(status_code=204)


# --- The marketer's own dashboard ---------------------------------------------------------------


async def marketer_session(actor: Actor, db: DB) -> Marketer:
    if actor.role != "marketer":
        fail(403, "Marketer access required")
    marketer = await db.scalar(select(Marketer).where(Marketer.user_id == actor.id))
    if not marketer:
        fail(403, "This account is not set up as a marketer")
    return marketer


Me = Annotated[Marketer, Depends(marketer_session)]


@router.get("/marketer/me")
async def my_profile(marketer: Me, db: DB):
    views = await svc.tree_views(db, root=marketer, private=False)
    own = next(item for item in views if item["id"] == marketer.id)
    upline = []
    for ancestor_id in svc.ancestor_ids(marketer):
        ancestor = await db.get(Marketer, ancestor_id)
        upline.append({"name": (await db.get(User, ancestor.user_id)).full_name, "depth": ancestor.depth})
    return {**own, "upline": upline}


@router.get("/marketer/stats")
async def my_stats(marketer: Me, db: DB, days: Days = 30):
    return await svc.daily(db, marketer, days)


@router.get("/marketer/referrals")
async def my_referrals(marketer: Me, db: DB):
    return {"items": await svc.referral_rows(db, marketer_id=marketer.id, private=False)}


@router.get("/marketer/team")
async def my_team(marketer: Me, db: DB):
    """The marketer and everyone below them; no contact details or vendors of others."""
    items = await svc.tree_views(db, root=marketer, private=False)
    for item in items:
        if item["id"] == marketer.id:
            item["parentId"] = item["parentName"] = None
    return {"items": items}


# --- Public: the referral link ------------------------------------------------------------------


@router.get("/referrals/{code}")
async def referral_card(code: str, request: Request, db: DB):
    """Who a link credits, for the sign-up page to show. Only a short name is shared."""
    await throttle("referral-card:" + client_ip(request), 60, 60)
    found = await svc.creditable(db, code)
    if not found:
        return {"valid": False}
    marketer, user = found
    return {"valid": True, "code": marketer.code, "marketerName": svc.short_name(user.full_name)}


@router.post("/referrals/{code}/visit", status_code=202)
async def referral_visit(code: str, request: Request, db: DB):
    """Counts one visit per visitor per link per Pakistan day. Crawlers are left out."""
    check_origin(request)
    agent = request.headers.get("user-agent", "")
    if BOTS.search(agent):
        return {"ok": True}
    ip = client_ip(request)
    await throttle("referral-visit:" + ip, 30, 60)
    found = await svc.creditable(db, code)
    if not found:
        return {"ok": True}
    marketer, _ = found
    day = now().astimezone(svc.PKT).date()
    if not await svc.first_visit_today(f"{marketer.id}:{ip}:{agent}:{day}"):
        return {"ok": True}
    statement = insert(MarketerDailyStat).values(marketer_id=marketer.id, day=day, visits=1)
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["marketer_id", "day"], set_={"visits": MarketerDailyStat.visits + 1}
        )
    )
    return {"ok": True}
