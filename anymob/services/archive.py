"""The admin Archive: soft-deleted users, stores, listings, reviews and messages.

Deleting something leaves it in place, marked deleted in its own way: a user's `deleted` status, a
store's `is_deleted`, a listing's `archived` status, a hidden review or message. `put` adds it to the
`trash_entries` registry with who deleted it and what restoring needs. Admins then `restore` it, or
`purge` it for good.

Purging keeps what orders, payments, payouts and audit logs rely on. Anything with that history is
anonymised ("Deleted user", "Deleted store"); anything without it is removed completely.
"""

import secrets

from sqlalchemy import delete, exists, func, select, update

from anymob.common import audit, client_ip, record
from anymob.db import now
from anymob.models import (
    Address,
    AnalyticsEvent,
    AuditLog,
    AuthSession,
    CartItem,
    Classified,
    InventoryMovement,
    LedgerEntry,
    Message,
    Notification,
    Order,
    OrderItem,
    Payout,
    Placement,
    Preference,
    Product,
    Question,
    Review,
    Shop,
    TrashEntry,
    User,
    Variant,
)

KINDS = ("user", "vendor", "product", "ad", "review", "message")
MODELS = {
    "user": User,
    "vendor": Shop,
    "product": Product,
    "ad": Classified,
    "review": Review,
    "message": Message,
}


def is_deleted(kind: str, row) -> bool:
    """Whether the row is still in the state its kind uses for "deleted"."""
    if kind == "user":
        return row.status == "deleted"
    if kind == "vendor":
        return bool(row.is_deleted)
    if kind in {"product", "ad"}:
        return row.status == "archived"
    return bool(row.hidden)


# Rows that still count as deleted, per kind, for clearing stale entries in one statement each.
STILL_DELETED = {
    "user": lambda: select(User.id).where(User.status == "deleted"),
    "vendor": lambda: select(Shop.id).where(Shop.is_deleted.is_(True)),
    "product": lambda: select(Product.id).where(Product.status == "archived"),
    "ad": lambda: select(Classified.id).where(Classified.status == "archived"),
    "review": lambda: select(Review.id).where(Review.hidden.is_(True)),
    "message": lambda: select(Message.id).where(Message.hidden.is_(True)),
}


async def heal(db) -> None:
    """Drops entries whose item came back some other way (a moderator, a status change) or is gone."""
    for kind, still in STILL_DELETED.items():
        await db.execute(
            delete(TrashEntry).where(TrashEntry.kind == kind, TrashEntry.target_id.not_in(still()))
        )


async def _snapshot(db, kind: str, row) -> dict:
    """What the Archive shows for an item, captured while it can still be read."""
    if kind == "user":
        label = {"vendor": "Vendor", "user": "Member"}.get(row.role, row.role.title())
        return {"title": row.full_name, "subtitle": f"{row.email} · {label}", "image": row.avatar or ""}
    if kind == "vendor":
        owner = await db.get(User, row.owner_id)
        return {
            "title": row.name,
            "subtitle": f"{owner.full_name if owner else 'Unknown owner'} · {row.city}",
            "image": (row.data or {}).get("logo", ""),
        }
    if kind == "product":
        shop = await db.get(Shop, row.shop_id)
        return {
            "title": row.name,
            "subtitle": f"{shop.name} · {shop.city}" if shop else "",
            "image": (row.images or [""])[0] if row.images else "",
        }
    if kind == "ad":
        seller = await db.get(User, row.seller_id)
        return {
            "title": row.title,
            "subtitle": f"{seller.full_name if seller else 'Unknown seller'} · {row.city}",
            "image": row.images[0] if row.images else "",
        }
    if kind == "review":
        author, shop = await db.get(User, row.author_id), await db.get(Shop, row.shop_id)
        return {
            "title": row.title or row.body,
            "subtitle": f"{author.full_name if author else 'Unknown'} · {row.rating}★ · {shop.name if shop else ''}",
            "image": "",
        }
    sender = await db.get(User, row.sender_id)
    return {"title": row.body, "subtitle": sender.full_name if sender else "Unknown sender", "image": ""}


def _previous(kind: str, row) -> dict:
    """The state restoring returns to. Users and listings keep their status; the rest only flip back."""
    if kind in {"user", "product", "ad"}:
        return {"status": row.status}
    return {}


async def put(
    db, kind: str, row, *, actor=None, by: str = "admin", reason: str = "", previous: dict | None = None
):
    """Adds an item to the Archive. Call it before marking the row deleted, or pass `previous`.

    Deleting something already in the Archive refreshes who and why, and keeps the state from before
    the first delete, so restoring never returns it to "deleted"."""
    snapshot = await _snapshot(db, kind, row)
    state = previous if previous is not None else _previous(kind, row)
    entry = await db.scalar(select(TrashEntry).where(TrashEntry.kind == kind, TrashEntry.target_id == row.id))
    if entry is None:
        entry = TrashEntry(kind=kind, target_id=row.id, previous=state)
        db.add(entry)
    elif not is_deleted(kind, row):
        entry.previous = state
    entry.title = (snapshot["title"] or "")[:240]
    entry.subtitle = (snapshot["subtitle"] or "")[:240]
    entry.image = snapshot["image"] or ""
    entry.deleted_by = actor.id if actor else None
    entry.deleted_by_role = by if actor or by == "system" else "system"
    entry.reason = (reason or "").strip()[:2000]
    entry.created_at = now()
    await db.flush()
    return entry


async def forget(db, kind: str, target_id: str) -> None:
    """Removes an item's entry when it comes back outside the Archive."""
    await db.execute(delete(TrashEntry).where(TrashEntry.kind == kind, TrashEntry.target_id == target_id))


async def _owner_id(db, kind: str, row) -> str | None:
    if kind == "vendor":
        return row.owner_id
    if kind == "product":
        return (await db.get(Shop, row.shop_id)).owner_id
    if kind == "ad":
        return row.seller_id
    return None


async def restore(db, entry: TrashEntry, actor, request) -> bool:
    """Returns an item to how it was before it was deleted. False when it no longer exists."""
    from anymob.services.commerce import notify

    row = await db.get(MODELS[entry.kind], entry.target_id, with_for_update=True)
    if row is None:
        await db.delete(entry)
        return False
    before = record(row)
    previous = entry.previous or {}
    if entry.kind == "user":
        row.status = (
            previous.get("status")
            if previous.get("status") in {"active", "suspended", "banned"}
            else "active"
        )
    elif entry.kind == "vendor":
        row.is_deleted = False
    elif entry.kind in {"product", "ad"}:
        status = previous.get("status")
        # Unknown (or "archived") goes back through review rather than straight onto the site.
        row.status = status if status and status != "archived" else "pending"
        if entry.kind == "ad" and row.status == "active" and row.expires_at and row.expires_at <= now():
            row.status = "expired"
    else:
        row.hidden = False
    await audit(
        db, actor, request, "archive.restored", row, before=before, note=f"{entry.kind}: {entry.title}"[:500]
    )
    owner_id = await _owner_id(db, entry.kind, row)
    if owner_id:
        what = "Your store" if entry.kind == "vendor" else f'"{entry.title}"'
        href = {"vendor": "/vendor/store-settings", "product": "/vendor/products", "ad": "/my-ads"}[
            entry.kind
        ]
        await notify(
            db, owner_id, f"{what} was restored"[:200], "An AnyMob admin restored it from the archive.", href
        )
    await db.delete(entry)
    return True


async def _has_history(db, product_id: str) -> bool:
    """Ordered, or promoted with a paid placement: records that must keep pointing at the product."""
    sold = await db.scalar(select(exists().where(OrderItem.product_id == product_id)))
    promoted = await db.scalar(select(exists().where(Placement.product_id == product_id)))
    return bool(sold or promoted)


async def _erase_product(db, product: Product) -> bool:
    """Removes a product, or scrubs it when records point at it. True when it was removed."""
    if await _has_history(db, product.id):
        # Order lines keep their own snapshot; the product keeps only its name for the vendor's records.
        product.images, product.description, product.attributes = [], "", {}
        product.data = {"erased": True}
        await db.execute(update(Variant).where(Variant.product_id == product.id).values(image=None))
        return False
    variant_ids = select(Variant.id).where(Variant.product_id == product.id)
    await db.execute(delete(InventoryMovement).where(InventoryMovement.variant_id.in_(variant_ids)))
    await db.execute(delete(CartItem).where(CartItem.variant_id.in_(variant_ids)))
    await db.execute(delete(Variant).where(Variant.product_id == product.id))
    await db.execute(delete(Question).where(Question.product_id == product.id))
    await db.execute(
        update(AnalyticsEvent).where(AnalyticsEvent.product_id == product.id).values(product_id=None)
    )
    await db.execute(delete(Preference).where(Preference.target_id == product.id))
    await db.execute(
        delete(TrashEntry).where(TrashEntry.kind == "product", TrashEntry.target_id == product.id)
    )
    await db.delete(product)
    return True


async def _erase_user(db, user: User) -> None:
    from anymob.security import hash_password

    compact = user.id.replace("-", "")
    user.full_name = "Deleted user"
    user.email = f"deleted-{user.id}@deleted.invalid"
    user.phone = f"del{compact[:17]}"
    user.password_hash = hash_password(secrets.token_urlsafe(32))
    user.city, user.avatar = "", ""
    user.mfa_secret, user.mfa_enabled = None, False
    user.status = "deleted"
    for model in (Address, AuthSession, Preference, CartItem, Notification):
        await db.execute(delete(model).where(model.user_id == user.id))
    ads = select(Classified.id).where(Classified.seller_id == user.id)
    await db.execute(delete(Preference).where(Preference.target_id.in_(ads)))
    await db.execute(delete(TrashEntry).where(TrashEntry.kind == "ad", TrashEntry.target_id.in_(ads)))
    await db.execute(delete(Classified).where(Classified.seller_id == user.id))


async def _erase_vendor(db, shop: Shop) -> None:
    shop.name = "Deleted store"
    shop.slug = f"deleted-{shop.id}"[:180]
    shop.is_featured = False
    shop.bank_account, shop.payout_account, shop.payout_mask = None, None, ""
    shop.data = {"erased": True}
    for product in (await db.scalars(select(Product).where(Product.shop_id == shop.id))).all():
        if not await _erase_product(db, product):
            # Kept for its order records, never shown again: not an Archive item of its own.
            product.status = "archived"
            await db.execute(
                delete(TrashEntry).where(TrashEntry.kind == "product", TrashEntry.target_id == product.id)
            )


def purge_audit(db, actor, request, kind: str, target_id: str, title: str) -> None:
    """Records an erasure without a copy of what was erased: the usual audit snapshot would keep the
    very personal details being removed. Listings keep their title; people and messages do not."""
    named = kind in {"product", "ad", "vendor"}
    db.add(
        AuditLog(
            admin_id=actor.id,
            action="archive.purged",
            target_type=MODELS[kind].__tablename__,
            target_id=target_id,
            details=(f"{kind} erased: {title}" if named else f"{kind} erased")[:500],
            ip=client_ip(request) if request else "",
        )
    )


async def purge(db, entry: TrashEntry, actor, request) -> None:
    """Deletes an item for good, keeping only what order, payment and audit records need."""
    row = await db.get(MODELS[entry.kind], entry.target_id, with_for_update=True)
    if row is not None:
        purge_audit(db, actor, request, entry.kind, entry.target_id, entry.title)
        if entry.kind == "ad":
            await db.execute(delete(Preference).where(Preference.target_id == row.id))
            await db.delete(row)
        elif entry.kind in {"review", "message"}:
            await db.delete(row)
        elif entry.kind == "product":
            await _erase_product(db, row)
        elif entry.kind == "user":
            await _erase_user(db, row)
        else:
            await _erase_vendor(db, row)
    await db.execute(delete(TrashEntry).where(TrashEntry.id == entry.id))


async def impact(db, entries: list[TrashEntry]) -> dict[str, dict]:
    """What purging each entry keeps, for the confirmation: e.g. a user's orders stay as "Deleted user"."""
    result: dict[str, dict] = {}
    ids = {kind: [e.target_id for e in entries if e.kind == kind] for kind in KINDS}
    if ids["user"]:
        orders = dict(
            (
                await db.execute(
                    select(Order.buyer_id, func.count())
                    .where(Order.buyer_id.in_(ids["user"]))
                    .group_by(Order.buyer_id)
                )
            ).all()
        )
        ads = dict(
            (
                await db.execute(
                    select(Classified.seller_id, func.count())
                    .where(Classified.seller_id.in_(ids["user"]))
                    .group_by(Classified.seller_id)
                )
            ).all()
        )
        for target in ids["user"]:
            result[target] = {"orders": orders.get(target, 0), "ads": ads.get(target, 0)}
    if ids["vendor"]:
        orders = dict(
            (
                await db.execute(
                    select(Order.shop_id, func.count())
                    .where(Order.shop_id.in_(ids["vendor"]))
                    .group_by(Order.shop_id)
                )
            ).all()
        )
        payouts = dict(
            (
                await db.execute(
                    select(Payout.shop_id, func.count())
                    .where(Payout.shop_id.in_(ids["vendor"]))
                    .group_by(Payout.shop_id)
                )
            ).all()
        )
        ledger = dict(
            (
                await db.execute(
                    select(LedgerEntry.shop_id, func.count())
                    .where(LedgerEntry.shop_id.in_(ids["vendor"]))
                    .group_by(LedgerEntry.shop_id)
                )
            ).all()
        )
        products = dict(
            (
                await db.execute(
                    select(Product.shop_id, func.count())
                    .where(Product.shop_id.in_(ids["vendor"]))
                    .group_by(Product.shop_id)
                )
            ).all()
        )
        for target in ids["vendor"]:
            result[target] = {
                "orders": orders.get(target, 0),
                "payouts": payouts.get(target, 0),
                "ledger": ledger.get(target, 0),
                "products": products.get(target, 0),
            }
    if ids["product"]:
        sold = dict(
            (
                await db.execute(
                    select(OrderItem.product_id, func.count())
                    .where(OrderItem.product_id.in_(ids["product"]))
                    .group_by(OrderItem.product_id)
                )
            ).all()
        )
        placed = dict(
            (
                await db.execute(
                    select(Placement.product_id, func.count())
                    .where(Placement.product_id.in_(ids["product"]))
                    .group_by(Placement.product_id)
                )
            ).all()
        )
        for target in ids["product"]:
            result[target] = {"orders": sold.get(target, 0), "placements": placed.get(target, 0)}
    return result
