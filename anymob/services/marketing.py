"""Marketers, their referral tree and the vendors credited to them.

Super Admin builds the tree: every marketer is created by an admin and placed under an upline, or at
the top. A vendor who signs up through a marketer's link (`/r/{code}`) is credited to that marketer
alone; the marketers above them see it in their team's numbers. Nothing here moves money. The
`upline` kept on each referral is there so a commission scheme can later pay the right people.
"""

import re
import secrets
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, literal, select, update
from sqlalchemy.types import Text

from anymob.common import digest, fail, json_value
from anymob.config import settings
from anymob.db import now, uid
from anymob.models import (
    AuditLog,
    AuthSession,
    Challenge,
    Marketer,
    MarketerDailyStat,
    Outbox,
    Product,
    Shop,
    User,
    VendorReferral,
)
from anymob.services.commerce import notify

PKT = ZoneInfo("Asia/Karachi")
MAX_DEPTH = 5
WELCOME_HOURS = 72
SPARK_DAYS = 14
# Serializes every change to the tree, so two moves can never build a loop between them.
TREE_LOCK = "marketer-tree"
# No 0/O or 1/I/L: codes are read aloud and copied from printed cards.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE = re.compile(r"[A-Z0-9][A-Z0-9-]{1,14}[A-Z0-9]")
STAGES = ["signed_up", "email_verified", "submitted", "rejected", "approved", "selling"]


# --- Codes, links and names ---------------------------------------------------------------------


def normalize_code(value: str | None) -> str | None:
    """The canonical (upper-case) code, or None when it is not a well-formed one."""
    code = (value or "").strip().upper()
    return code if CODE.fullmatch(code) else None


async def claim_code(db, requested: str | None, *, exclude: str | None = None) -> str:
    """A custom code when one is asked for and free, otherwise a new random one."""
    if requested:
        code = normalize_code(requested)
        if not code:
            fail(422, "Codes are 3–16 letters, digits or dashes, and start and end with a letter or digit.")
        query = select(Marketer.id).where(Marketer.code == code)
        if exclude:
            query = query.where(Marketer.id != exclude)
        if await db.scalar(query):
            fail(409, f"The code {code} is already in use.")
        return code
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not await db.scalar(select(Marketer.id).where(Marketer.code == code)):
            return code


def referral_link(code: str) -> str:
    return f"{settings().frontend_url.rstrip('/')}/r/{code}"


def short_name(full_name: str) -> str:
    """ "Ali Raza" → "Ali R.": enough for a vendor to recognise who invited them."""
    parts = full_name.split()
    if not parts:
        return ""
    return parts[0] if len(parts) == 1 else f"{parts[0]} {parts[-1][0]}."


# --- The tree -----------------------------------------------------------------------------------


def path_ids(marketer: Marketer) -> list[str]:
    """Ids from the top of the tree down to and including this marketer."""
    return marketer.path.strip("/").split("/")


def ancestor_ids(marketer: Marketer) -> list[str]:
    """The marketer's upline, nearest first."""
    return path_ids(marketer)[:-1][::-1]


async def parent_for(db, parent_id: str | None) -> Marketer | None:
    if not parent_id:
        return None
    parent = await db.get(Marketer, parent_id)
    if not parent:
        fail(422, "That upline marketer no longer exists.")
    return parent


def place_new(marketer: Marketer, parent: Marketer | None) -> None:
    """Sets the path and depth of a marketer being created under `parent` (None: the top)."""
    if parent and parent.depth >= MAX_DEPTH:
        fail(422, f"The upline is already at level {MAX_DEPTH}, the deepest the team goes.")
    marketer.parent_id = parent.id if parent else None
    marketer.path = (parent.path if parent else "/") + marketer.id + "/"
    marketer.depth = parent.depth + 1 if parent else 1


async def move(db, marketer: Marketer, parent: Marketer | None) -> int:
    """Moves a marketer, and everyone in their team with them, under `parent`. Returns how many
    sub-marketers moved along. The caller holds `TREE_LOCK`."""
    if parent and parent.path.startswith(marketer.path):
        fail(422, "A marketer can't be placed under themselves or someone in their own team.")
    old_path = marketer.path
    new_path = (parent.path if parent else "/") + marketer.id + "/"
    if new_path == old_path:
        return 0
    in_team = Marketer.path.startswith(old_path, autoescape=True)
    delta = (parent.depth + 1 if parent else 1) - marketer.depth
    deepest = await db.scalar(select(func.max(Marketer.depth)).where(in_team))
    if deepest + delta > MAX_DEPTH:
        fail(422, f"That would put part of their team below level {MAX_DEPTH}, the deepest the team goes.")
    result = await db.execute(
        update(Marketer)
        .where(in_team)
        .values(
            path=literal(new_path, Text) + func.substr(Marketer.path, len(old_path) + 1),
            depth=Marketer.depth + delta,
            updated_at=now(),
        )
        .execution_options(synchronize_session=False)
    )
    marketer.path, marketer.depth = new_path, marketer.depth + delta
    marketer.parent_id = parent.id if parent else None
    return result.rowcount - 1


# --- Referrals ----------------------------------------------------------------------------------


def stage(is_verified: bool, verification_status: str, selling: bool) -> str:
    """How far a referred vendor has got, from signing up to selling."""
    if verification_status == "verified":
        return "selling" if selling else "approved"
    if verification_status == "rejected":
        return "rejected"
    if verification_status == "pending":
        return "submitted"
    return "email_verified" if is_verified else "signed_up"


def _selling():
    return select(Product.id).where(Product.shop_id == Shop.id, Product.status == "active").exists()


async def creditable(db, code: str | None) -> tuple[Marketer, User] | None:
    """The marketer a code credits right now: their link is on and their account active."""
    code = normalize_code(code)
    if not code:
        return None
    row = (
        await db.execute(
            select(Marketer, User)
            .join(User, User.id == Marketer.user_id)
            .where(
                Marketer.code == code,
                Marketer.is_active.is_(True),
                User.role == "marketer",
                User.status == "active",
            )
        )
    ).first()
    return (row[0], row[1]) if row else None


async def credit_signup(db, vendor: User, shop: Shop, code: str | None) -> None:
    """Credits a new vendor to the marketer whose code they signed up with. A code that credits no
    one is ignored, so a stale or mistyped link never stops a sign-up."""
    found = await creditable(db, code)
    if not found:
        return
    marketer, user = found
    db.add(
        VendorReferral(
            vendor_id=vendor.id,
            shop_id=shop.id,
            marketer_id=marketer.id,
            upline=ancestor_ids(marketer),
            code=marketer.code,
            source="link",
        )
    )
    await notify(
        db,
        user.id,
        "New vendor signed up",
        f"{shop.name} in {shop.city} joined with your link.",
        "/marketer#vendors",
    )


async def credit_approval(db, shop: Shop) -> None:
    """An admin approved the store: the referral, if any, has converted."""
    referral = await db.scalar(
        select(VendorReferral).where(VendorReferral.shop_id == shop.id).with_for_update()
    )
    if not referral or referral.converted_at:
        return
    referral.converted_at = now()
    marketer = await db.get(Marketer, referral.marketer_id)
    await notify(
        db,
        marketer.user_id,
        "Store approved",
        f"{shop.name} was approved and can start selling.",
        "/marketer#vendors",
    )


async def approved_at(db, shop: Shop) -> datetime | None:
    """When an already verified store was approved, for crediting it after the fact."""
    if shop.verification_status != "verified":
        return None
    when = await db.scalar(
        select(AuditLog.created_at)
        .where(AuditLog.action == "store.approve", AuditLog.target_id == shop.id)
        .order_by(AuditLog.created_at.desc())
        .limit(1)
    )
    return when or shop.created_at


async def referral_rows(db, *, marketer_id: str, private: bool) -> list[dict]:
    """The vendors credited to one marketer, newest first. `private` adds what only admins see."""
    rows = (
        await db.execute(
            select(VendorReferral, User, Shop, _selling())
            .join(User, User.id == VendorReferral.vendor_id)
            .join(Shop, Shop.id == VendorReferral.shop_id)
            .where(VendorReferral.marketer_id == marketer_id)
            .order_by(VendorReferral.created_at.desc())
        )
    ).all()
    items = []
    for referral, user, shop, selling in rows:
        item = {
            "id": referral.id,
            "shopId": shop.id,
            "shopName": shop.name,
            "shopSlug": shop.slug,
            "ownerName": user.full_name,
            "phone": user.phone,
            "city": shop.city,
            "stage": stage(user.is_verified, shop.verification_status, selling),
            "storeSuspended": shop.is_suspended or shop.is_deleted,
            "source": referral.source,
            "createdAt": json_value(referral.created_at),
            "convertedAt": json_value(referral.converted_at),
        }
        if private:
            item.update(vendorId=user.id, email=user.email)
        items.append(item)
    return items


# --- Figures ------------------------------------------------------------------------------------


def _pkt_day(value: datetime) -> date:
    return value.astimezone(PKT).date()


def _summaries(marketer_ids: list[str], referrals, visits: dict[str, tuple[int, int]]) -> dict[str, dict]:
    """Each marketer's own figures from their referrals and visit counts."""
    today = now().astimezone(PKT).date()
    since30, spark_start = today - timedelta(days=29), today - timedelta(days=SPARK_DAYS - 1)
    month = today.replace(day=1)
    out = {}
    grouped = defaultdict(list)
    for row in referrals:
        grouped[row.marketer_id].append(row)
    for id in marketer_ids:
        stages, spark = Counter(), [0] * SPARK_DAYS
        signups30 = signups_month = approved30 = approved_month = 0
        last = None
        for row in grouped[id]:
            stages[stage(row.is_verified, row.verification_status, row.selling)] += 1
            joined = _pkt_day(row.created_at)
            signups30 += joined >= since30
            signups_month += joined >= month
            if joined >= spark_start:
                spark[(joined - spark_start).days] += 1
            last = max(last, row.created_at) if last else row.created_at
            if row.converted_at:
                converted = _pkt_day(row.converted_at)
                approved30 += converted >= since30
                approved_month += converted >= month
        total_visits, visits30 = visits.get(id, (0, 0))
        out[id] = {
            "visits": total_visits,
            "visits30": visits30,
            "signups": sum(stages.values()),
            "signups30": signups30,
            "signupsThisMonth": signups_month,
            "approved": stages["approved"] + stages["selling"],
            "approved30": approved30,
            "approvedThisMonth": approved_month,
            "stages": {name: stages[name] for name in STAGES},
            "spark": spark,
            "lastSignupAt": json_value(last),
        }
    return out


async def _figures(db, marketer_ids: list[str]) -> dict[str, dict]:
    if not marketer_ids:
        return {}
    referrals = (
        await db.execute(
            select(
                VendorReferral.marketer_id,
                VendorReferral.created_at,
                VendorReferral.converted_at,
                User.is_verified,
                Shop.verification_status,
                _selling().label("selling"),
            )
            .join(User, User.id == VendorReferral.vendor_id)
            .join(Shop, Shop.id == VendorReferral.shop_id)
            .where(VendorReferral.marketer_id.in_(marketer_ids))
        )
    ).all()
    since30 = now().astimezone(PKT).date() - timedelta(days=29)
    visits = {
        id: (int(total), int(recent))
        for id, total, recent in (
            await db.execute(
                select(
                    MarketerDailyStat.marketer_id,
                    func.sum(MarketerDailyStat.visits),
                    func.coalesce(
                        func.sum(MarketerDailyStat.visits).filter(MarketerDailyStat.day >= since30), 0
                    ),
                )
                .where(MarketerDailyStat.marketer_id.in_(marketer_ids))
                .group_by(MarketerDailyStat.marketer_id)
            )
        ).all()
    }
    return _summaries(marketer_ids, referrals, visits)


def _team(marketers: list[Marketer], figures: dict[str, dict]) -> dict[str, dict]:
    """What each marketer's team (everyone below them, not themselves) has brought in."""
    team = {m.id: Counter() for m in marketers}
    for m in marketers:
        own = figures[m.id]
        for ancestor in ancestor_ids(m):
            if ancestor in team:
                totals = team[ancestor]
                totals["size"] += 1
                for key in (
                    "signups",
                    "signups30",
                    "signupsThisMonth",
                    "approved",
                    "approved30",
                    "approvedThisMonth",
                ):
                    totals[key] += own[key]
    keys = ("size", "signups", "signups30", "signupsThisMonth", "approved", "approved30", "approvedThisMonth")
    return {id: {key: totals[key] for key in keys} for id, totals in team.items()}


def status(marketer: Marketer, user: User, signed_in: bool) -> str:
    if user.status != "active":
        return "suspended"
    if not marketer.is_active:
        return "paused"
    return "active" if signed_in else "invited"


async def tree_views(db, *, root: Marketer | None = None, private: bool = True) -> list[dict]:
    """Every marketer (or `root` and their team) with figures, oldest first. `private` adds contact
    details and the admin's notes."""
    query = select(Marketer, User).join(User, User.id == Marketer.user_id).order_by(Marketer.created_at)
    if root:
        query = query.where(Marketer.path.startswith(root.path, autoescape=True))
    rows = (await db.execute(query)).all()
    marketers = [m for m, _ in rows]
    ids = [m.id for m in marketers]
    figures = await _figures(db, ids)
    team = _team(marketers, figures)
    signed_in = set(
        (
            await db.scalars(
                select(AuthSession.user_id).where(AuthSession.user_id.in_([u.id for _, u in rows]))
            )
        ).all()
    )
    names = {m.id: u.full_name for m, u in rows}
    views = []
    for m, user in rows:
        view = {
            "id": m.id,
            "name": user.full_name,
            "city": user.city,
            "code": m.code,
            "link": referral_link(m.code),
            "parentId": m.parent_id,
            "parentName": names.get(m.parent_id) if m.parent_id else None,
            "path": path_ids(m),
            "depth": m.depth,
            "isActive": m.is_active,
            "status": status(m, user, user.id in signed_in),
            "monthlyTarget": m.monthly_target,
            "createdAt": json_value(m.created_at),
            "stats": figures[m.id],
            "team": team[m.id],
        }
        if private:
            view.update(userId=user.id, email=user.email, phone=user.phone, notes=m.notes)
        views.append(view)
    return views


async def view(db, marketer_id: str) -> dict:
    """One marketer as the admin list shows them."""
    marketer = await db.get(Marketer, marketer_id)
    views = await tree_views(db, root=marketer)
    own = next(item for item in views if item["id"] == marketer_id)
    if own["parentId"]:
        parent = await db.get(Marketer, own["parentId"])
        own["parentName"] = (await db.get(User, parent.user_id)).full_name
    return own


def totals(views: list[dict]) -> dict:
    states = Counter(item["status"] for item in views)
    result = {
        "marketers": len(views),
        **{name: states[name] for name in ("active", "invited", "paused", "suspended")},
    }
    for key in (
        "visits",
        "visits30",
        "signups",
        "signups30",
        "signupsThisMonth",
        "approved",
        "approved30",
        "approvedThisMonth",
    ):
        result[key] = sum(item["stats"][key] for item in views)
    return result


async def daily(db, marketer: Marketer, days: int) -> dict:
    """Visits, sign-ups and approvals per Pakistan day for one marketer's own link."""
    today = now().astimezone(PKT).date()
    start = today - timedelta(days=days - 1)
    visits = {
        day: int(count)
        for day, count in (
            await db.execute(
                select(MarketerDailyStat.day, MarketerDailyStat.visits).where(
                    MarketerDailyStat.marketer_id == marketer.id, MarketerDailyStat.day >= start
                )
            )
        ).all()
    }
    signups, approvals = Counter(), Counter()
    referrals = (
        await db.execute(
            select(VendorReferral.created_at, VendorReferral.converted_at).where(
                VendorReferral.marketer_id == marketer.id
            )
        )
    ).all()
    for created, converted in referrals:
        signups[_pkt_day(created)] += 1
        if converted:
            approvals[_pkt_day(converted)] += 1
    series = []
    for offset in range(days):
        day = start + timedelta(days=offset)
        series.append(
            {
                "day": day.isoformat(),
                "visits": visits.get(day, 0),
                "signups": signups[day],
                "approvals": approvals[day],
            }
        )
    all_visits = await db.scalar(
        select(func.coalesce(func.sum(MarketerDailyStat.visits), 0)).where(
            MarketerDailyStat.marketer_id == marketer.id
        )
    )
    return {
        "timezone": "Asia/Karachi",
        "days": series,
        "totals": {
            "visits": int(all_visits),
            "signups": len(referrals),
            "approved": sum(1 for _, converted in referrals if converted),
        },
    }


# --- Messages and counting ----------------------------------------------------------------------


async def send_welcome(db, user: User, marketer: Marketer) -> None:
    """Emails the marketer their link and a code to set their first password with. It is the
    password reset code, so `/auth/challenge/verify` signs them straight in once it is set."""
    code = str(secrets.randbelow(1000000)).zfill(6)
    await db.execute(
        update(Challenge)
        .where(
            Challenge.identifier == user.email, Challenge.purpose == "reset", Challenge.consumed.is_(False)
        )
        .values(consumed=True)
    )
    db.add(
        Challenge(
            identifier=user.email,
            purpose="reset",
            token_hash=digest(code + settings().secret_key),
            expires_at=now() + timedelta(hours=WELCOME_HOURS),
        )
    )
    first = user.full_name.split()[0] if user.full_name.split() else "there"
    set_password = (
        f"{settings().frontend_url.rstrip('/')}/forgot-password?welcome=1&email={quote(user.email)}"
    )
    db.add(
        Outbox(
            kind="email",
            payload={
                "to": user.email,
                "subject": "Welcome to the AnyMob marketer team",
                "body": (
                    f"Hello {first},\n\n"
                    "AnyMob has added you as a marketer. Vendors who sign up through your link are credited "
                    f"to you:\n{referral_link(marketer.code)}\n\n"
                    f"To sign in, set your password at {set_password} with this code: {code}\n"
                    f"The code expires in {WELCOME_HOURS} hours.\n\n"
                    "If you were not expecting this email, you can ignore it."
                ),
            },
            event_key="marketer-welcome:" + uid(),
            available_at=now(),
        )
    )


async def first_visit_today(key: str) -> bool:
    """True the first time a visitor opens a link on a given day. Without Redis nothing is counted,
    rather than counting every reload."""
    client = Redis.from_url(settings().redis_url)
    try:
        return bool(await client.set("referral-visit:" + digest(key), 1, nx=True, ex=26 * 3600))
    except (RedisError, OSError):
        return False
    finally:
        await client.aclose()
