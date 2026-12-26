"""Admin Archive: soft-deleted items to restore or erase for good, and expired ads."""

from datetime import timedelta

from conftest import checkout_payload
from sqlalchemy import func, select, update

from anymob.db import Session, now, uid
from anymob.models import (
    AuditLog,
    Classified,
    Order,
    OrderItem,
    Product,
    Review,
    Setting,
    Shop,
    TrashEntry,
    User,
)


async def live_ad(client, market, title="Tecno Spark 6 Go"):
    created = await client.post(
        "/api/v1/me/ads",
        headers=market["buyer"]["headers"],
        json={
            "title": title,
            "slug": "ad-" + uid()[:8],
            "categoryId": market["category"],
            "description": "Used phone in good condition, box included.",
            "price": 15500,
            "city": "Lahore",
        },
    )
    assert created.status_code == 201, created.text
    async with Session.begin() as db:
        await db.execute(
            update(Classified).where(Classified.id == created.json()["id"]).values(status="active")
        )
    return created.json()["id"]


async def archive_items(client, market, kind=None, headers=None):
    response = await client.get(
        "/api/v1/admin/archive/items",
        params={"kind": kind} if kind else {},
        headers=headers or market["admin"]["headers"],
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def entry_for(client, market, kind, target_id):
    return next(item for item in await archive_items(client, market, kind) if item["targetId"] == target_id)


async def act(client, market, kind, action, ids, headers=None):
    return await client.post(
        f"/api/v1/admin/archive/items/{kind}/{action}",
        headers=headers or market["admin"]["headers"],
        json={"ids": ids},
    )


async def place_order(client, market):
    response = await client.post(
        "/api/v1/checkout",
        headers={**market["buyer"]["headers"], "Idempotency-Key": "archive-" + uid()[:8]},
        json=checkout_payload(market),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def delete_user(client, market, user_id, reason="Fraudulent account"):
    return await client.post(
        f"/api/v1/admin/users/{user_id}/delete", headers=market["admin"]["headers"], json={"reason": reason}
    )


async def test_seller_and_vendor_deletes_land_in_the_archive_and_restore(client, market):
    ad_id = await live_ad(client, market)
    assert (
        await client.delete(f"/api/v1/me/ads/{ad_id}", headers=market["buyer"]["headers"])
    ).status_code == 200
    product_id = market["vendor"]["product"]
    deleted = await client.delete(
        f"/api/v1/vendor/products/{product_id}", headers=market["vendor"]["headers"]
    )
    assert deleted.status_code == 200

    ad = await entry_for(client, market, "ad", ad_id)
    assert (
        ad["deletedByRole"] == "owner"
        and ad["title"] == "Tecno Spark 6 Go"
        and ad["previousStatus"] == "active"
    )
    product = await entry_for(client, market, "product", product_id)
    assert product["deletedByRole"] == "owner" and product["subtitle"].startswith("vendor")

    assert (await act(client, market, "ad", "restore", [ad["id"]])).json() == {"restored": 1}
    assert (await act(client, market, "product", "restore", [product["id"]])).json() == {"restored": 1}
    async with Session() as db:
        assert (await db.get(Classified, ad_id)).status == "active"
        assert (await db.get(Product, product_id)).status == "active"
    assert await archive_items(client, market) == []
    summary = (await client.get("/api/v1/admin/archive/summary", headers=market["admin"]["headers"])).json()
    assert summary["deletedTotal"] == 0 and summary["canPurge"] is True


async def test_moderation_store_and_report_removals_record_the_admin_and_reason(client, market):
    ad_id = await live_ad(client, market)
    removed = await client.post(
        f"/api/v1/admin/catalog/ads/{ad_id}",
        headers=market["admin"]["headers"],
        json={"status": "archived", "note": "Duplicate listing"},
    )
    assert removed.status_code == 200, removed.text
    ad = await entry_for(client, market, "ad", ad_id)
    assert (ad["deletedByRole"], ad["deletedByName"], ad["reason"]) == ("admin", "admin", "Duplicate listing")

    shop_id = market["vendor2"]["shop"]
    store = await client.post(
        f"/api/v1/admin/vendors/{shop_id}/action",
        headers=market["admin"]["headers"],
        json={"action": "delete", "note": "Closed by request"},
    )
    assert store.status_code == 200, store.text
    assert (await entry_for(client, market, "vendor", shop_id))["reason"] == "Closed by request"
    # The vendor page restores by the store's own id.
    back_store = await client.post(
        f"/api/v1/admin/archive/targets/vendor/{shop_id}/restore", headers=market["admin"]["headers"]
    )
    assert back_store.json() == {"restored": 1}
    async with Session() as db:
        assert (await db.get(Shop, shop_id)).is_deleted is False
    missing = await client.post(
        f"/api/v1/admin/archive/targets/vendor/{shop_id}/restore", headers=market["admin"]["headers"]
    )
    assert missing.status_code == 404

    # A product removed through Reports.
    target = market["vendor"]["product"]
    report = await client.post(
        "/api/v1/reports",
        headers=market["buyer"]["headers"],
        json={
            "targetType": "product",
            "targetId": target,
            "reason": "scam",
            "details": "Reported product appears fraudulent",
        },
    )
    rid = report.json()["id"]
    assert (
        await client.post(f"/api/v1/admin/reports/{rid}/assign", headers=market["admin"]["headers"])
    ).status_code == 200
    resolved = await client.post(
        f"/api/v1/admin/reports/{rid}/resolve",
        headers=market["admin"]["headers"],
        json={"action": "remove", "note": "Prohibited listing"},
    )
    assert resolved.status_code == 200, resolved.text
    assert (await entry_for(client, market, "product", target))["reason"] == "Prohibited listing"

    # Moving an archived listing back to review outside the Archive drops its entry.
    back = await client.post(
        f"/api/v1/admin/catalog/ads/{ad_id}",
        headers=market["admin"]["headers"],
        json={"status": "pending", "note": "Second look"},
    )
    assert back.status_code == 200
    assert [i for i in await archive_items(client, market, "ad")] == []


async def test_deleted_user_cannot_sign_in_and_comes_back_on_restore(client, market):
    buyer_id = market["buyer"]["id"]
    assert (await delete_user(client, market, buyer_id)).status_code == 200
    listed = (await client.get("/api/v1/admin/users", headers=market["admin"]["headers"])).json()["items"]
    assert buyer_id not in {u["id"] for u in listed}
    login = await client.post(
        "/api/v1/auth/login", json={"identifier": "buyer@example.com", "password": "Secure-pass-123"}
    )
    assert login.status_code == 403
    assert (await delete_user(client, market, market["admin"]["id"])).status_code == 409
    assert (await delete_user(client, market, buyer_id)).status_code == 409

    entry = await entry_for(client, market, "user", buyer_id)
    assert entry["previousStatus"] == "active" and entry["title"] == "buyer"
    assert (await act(client, market, "user", "restore", [entry["id"]])).status_code == 200
    login = await client.post(
        "/api/v1/auth/login", json={"identifier": "buyer@example.com", "password": "Secure-pass-123"}
    )
    assert login.status_code == 200


async def test_erasing_keeps_order_records_and_removes_what_has_none(client, market):
    order = (await place_order(client, market))["orders"][0]
    buyer_id, vendor_shop = market["buyer"]["id"], market["vendor"]["shop"]
    sold_product = market["vendor"]["product"]
    unsold_product = market["vendor2"]["product"]
    ad_id = await live_ad(client, market)

    await delete_user(client, market, buyer_id)
    await client.delete(f"/api/v1/vendor/products/{unsold_product}", headers=market["vendor2"]["headers"])
    await client.delete(f"/api/v1/vendor/products/{sold_product}", headers=market["vendor"]["headers"])
    await client.post(
        f"/api/v1/admin/vendors/{vendor_shop}/action",
        headers=market["admin"]["headers"],
        json={"action": "delete", "note": "Store closed"},
    )

    user = await entry_for(client, market, "user", buyer_id)
    assert user["keeps"]["orders"] == 1 and user["keeps"]["ads"] >= 1
    sold = await entry_for(client, market, "product", sold_product)
    assert sold["keeps"]["orders"] == 1

    for kind, target in [
        ("user", buyer_id),
        ("product", unsold_product),
        ("product", sold_product),
        ("vendor", vendor_shop),
    ]:
        entry = await entry_for(client, market, kind, target)
        assert (await act(client, market, kind, "purge", [entry["id"]])).json() == {"purged": 1}

    async with Session() as db:
        erased = await db.get(User, buyer_id)
        assert (erased.full_name, erased.status) == ("Deleted user", "deleted")
        assert "buyer@example.com" != erased.email and erased.email.endswith("@deleted.invalid")
        assert await db.get(Classified, ad_id) is None
        assert await db.get(Order, order["id"]) is not None
        assert await db.get(Product, unsold_product) is None
        kept = await db.get(Product, sold_product)
        assert kept is not None and kept.images == [] and kept.data == {"erased": True}
        assert (
            await db.scalar(
                select(func.count()).select_from(OrderItem).where(OrderItem.product_id == sold_product)
            )
            == 1
        )
        store = await db.get(Shop, vendor_shop)
        assert store.name == "Deleted store" and store.bank_account is None
        # The audit trail records the erasure without the erased details.
        log = await db.scalar(
            select(AuditLog).where(AuditLog.action == "archive.purged", AuditLog.target_id == buyer_id)
        )
        assert log.details == "user erased" and log.after is None
        assert await db.scalar(select(func.count()).select_from(TrashEntry)) == 0
    # The email address is free again.
    again = await client.post(
        "/api/v1/auth/register",
        json={
            "fullName": "New Buyer",
            "email": "buyer@example.com",
            "phone": "03001112233",
            "password": "Secure-pass-123",
            "role": "user",
        },
    )
    assert again.status_code == 201, again.text


async def test_reviews_removed_through_reports_can_be_restored(client, market):
    order = (await place_order(client, market))["orders"][0]
    async with Session.begin() as db:
        review = Review(
            author_id=market["buyer"]["id"],
            shop_id=market["vendor"]["shop"],
            product_id=market["vendor"]["product"],
            order_id=order["id"],
            target_key="product:" + market["vendor"]["product"],
            rating=1,
            title="Rude seller",
            body="Not happy with this shop at all.",
        )
        db.add(review)
        await db.flush()
        review_id = review.id
    report = await client.post(
        "/api/v1/reports",
        headers=market["vendor2"]["headers"],
        json={
            "targetType": "review",
            "targetId": review_id,
            "reason": "offensive_content",
            "details": "This review is abusive and offensive",
        },
    )
    assert report.status_code == 201, report.text
    rid = report.json()["id"]
    await client.post(f"/api/v1/admin/reports/{rid}/assign", headers=market["admin"]["headers"])
    resolved = await client.post(
        f"/api/v1/admin/reports/{rid}/resolve",
        headers=market["admin"]["headers"],
        json={"action": "remove", "note": "Abusive language"},
    )
    assert resolved.status_code == 200, resolved.text
    entry = await entry_for(client, market, "review", review_id)
    assert entry["title"] == "Rude seller" and "1★" in entry["subtitle"]
    await act(client, market, "review", "restore", [entry["id"]])
    async with Session() as db:
        assert (await db.get(Review, review_id)).hidden is False


async def test_summary_has_this_weeks_figures_the_newest_of_each_kind_and_who_deleted(client, market):
    async def summary():
        response = await client.get("/api/v1/admin/archive/summary", headers=market["admin"]["headers"])
        return response.json()

    before = await summary()
    old, recent, expired_old, expired_recent = [await live_ad(client, market, f"Phone {n}") for n in range(4)]
    for ad_id in (old, recent):
        await client.delete(f"/api/v1/me/ads/{ad_id}", headers=market["buyer"]["headers"])
    month_ago = now() - timedelta(days=30)
    async with Session.begin() as db:
        await db.execute(update(TrashEntry).where(TrashEntry.target_id == old).values(created_at=month_ago))
        for ad_id, days in ((expired_old, 20), (expired_recent, 2)):
            await db.execute(
                update(Classified)
                .where(Classified.id == ad_id)
                .values(status="expired", expires_at=now() - timedelta(days=days))
            )
    after = await summary()
    assert after["deleted"]["ad"] == before["deleted"]["ad"] + 2
    assert after["deletedThisWeek"] == before["deletedThisWeek"] + 1
    assert after["byRole"]["owner"] == before["byRole"]["owner"] + 2
    assert after["oldest"][:10] == month_ago.isoformat()[:10]
    assert after["latest"]["ad"] > after["oldest"] and after["latest"]["user"] is None
    assert after["expiredAds"] == before["expiredAds"] + 2
    assert after["expiredThisWeek"] == before["expiredThisWeek"] + 1


async def test_viewing_and_restoring_need_the_permission_and_erasing_needs_super_admin(client, market):
    ad_id = await live_ad(client, market)
    await client.delete(f"/api/v1/me/ads/{ad_id}", headers=market["buyer"]["headers"])
    moderator = market["moderator"]["headers"]
    assert (await client.get("/api/v1/admin/archive/summary", headers=moderator)).status_code == 403
    async with Session.begin() as db:
        team = await db.get(Setting, "team")
        team.value = {**team.value, "permissions": {**team.value["permissions"]}}
        team.value["permissions"]["moderator"] = {
            **team.value["permissions"]["moderator"],
            "manage_archive": True,
        }
    summary = (await client.get("/api/v1/admin/archive/summary", headers=moderator)).json()
    assert summary["deleted"]["ad"] == 1 and summary["canPurge"] is False
    entry = (await archive_items(client, market, "ad", headers=moderator))[0]
    assert (await act(client, market, "ad", "purge", [entry["id"]], headers=moderator)).status_code == 403
    assert (await act(client, market, "ad", "restore", [entry["id"]], headers=moderator)).status_code == 200
    assert (
        await client.get("/api/v1/admin/archive/summary", headers=market["vendor"]["headers"])
    ).status_code == 403


async def test_expired_ads_are_renewed_cleared_or_erased(client, market):
    first, second, third = [
        await live_ad(client, market, title) for title in ("Old Nokia", "Old Pixel", "Old Oppo")
    ]
    async with Session.begin() as db:
        await db.execute(
            update(Classified)
            .where(Classified.id.in_([first, second, third]))
            .values(status="expired", expires_at=now() - timedelta(days=2))
        )
    headers = market["admin"]["headers"]
    listed = (await client.get("/api/v1/admin/archive/expired-ads", headers=headers)).json()
    assert {item["id"] for item in listed["items"]} == {first, second, third} and listed["total"] == 3
    assert listed["items"][0]["sellerName"] == "buyer"

    renewed = await client.post(
        "/api/v1/admin/archive/expired-ads/renew", headers=headers, json={"ids": [first], "days": 7}
    )
    assert renewed.status_code == 200, renewed.text
    trashed = await client.post(
        "/api/v1/admin/archive/expired-ads/trash", headers=headers, json={"ids": [second], "reason": "Stale"}
    )
    assert trashed.status_code == 200
    erased = await client.post(
        "/api/v1/admin/archive/expired-ads/purge", headers=headers, json={"ids": [third]}
    )
    assert erased.status_code == 200
    async with Session() as db:
        ad = await db.get(Classified, first)
        assert ad.status == "active" and ad.expires_at > now() + timedelta(days=6)
        assert (await db.get(Classified, second)).status == "archived"
        assert await db.get(Classified, third) is None
    entry = await entry_for(client, market, "ad", second)
    assert entry["previousStatus"] == "expired" and entry["reason"] == "Stale"
    # Restoring a once-expired ad keeps it expired rather than putting it back on the site.
    await act(client, market, "ad", "restore", [entry["id"]])
    async with Session() as db:
        assert (await db.get(Classified, second)).status == "expired"
    again = await client.post(
        "/api/v1/admin/archive/expired-ads/renew", headers=headers, json={"ids": [first], "days": 7}
    )
    assert again.status_code == 409


async def test_entries_heal_when_items_come_back_elsewhere(client, market):
    buyer_id = market["buyer"]["id"]
    await delete_user(client, market, buyer_id)
    async with Session.begin() as db:
        await db.execute(update(User).where(User.id == buyer_id).values(status="active"))
    assert await archive_items(client, market, "user") == []
