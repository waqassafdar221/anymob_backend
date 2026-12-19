from datetime import timedelta

import pytest
from sqlalchemy import select, update

import anymob.routes.media
from anymob.db import Session, now, uid
from anymob.models import Classified, Upload
from anymob.worker import remove_stale_uploads


def ad_payload(market, **extra):
    return {
        "title": "Tecno Spark 6 Go",
        "slug": "tecno-spark-6-go-" + uid()[:8],
        "categoryId": market["category"],
        "description": "Used phone in good condition, box included.",
        "price": 15500,
        "city": "Lahore",
        **extra,
    }


async def post_live_ad(client, market, **extra):
    created = await client.post(
        "/api/v1/me/ads", headers=market["buyer"]["headers"], json=ad_payload(market, **extra)
    )
    assert created.status_code == 201, created.text
    async with Session.begin() as db:
        await db.execute(
            update(Classified).where(Classified.id == created.json()["id"]).values(status="active")
        )
    return created.json()


@pytest.mark.asyncio
async def test_ad_contact_number_and_area_are_used(client, market):
    ad = await post_live_ad(client, market, contactPhone="0333 7654321", area="Gulberg III")
    assert (ad["contactPhone"], ad["showPhone"], ad["area"]) == ("+923337654321", True, "Gulberg III")

    public = (await client.get(f"/api/v1/ads/{ad['slug']}")).json()
    assert "contactPhone" not in public
    assert (public["showPhone"], public["area"]) == (True, "Gulberg III")
    listed = (await client.get("/api/v1/ads")).json()["items"]
    assert all("contactPhone" not in item for item in listed)

    revealed = await client.post(f"/api/v1/ads/{ad['id']}/contact", headers=market["vendor"]["headers"])
    assert revealed.status_code == 200
    assert revealed.json()["phone"] == "+923337654321"


@pytest.mark.asyncio
async def test_hidden_number_is_never_revealed(client, market):
    ad = await post_live_ad(client, market, contactPhone="03337654321", showPhone=False)
    assert ad["showPhone"] is False
    revealed = await client.post(f"/api/v1/ads/{ad['id']}/contact", headers=market["vendor"]["headers"])
    assert revealed.status_code == 403
    assert "chat" in revealed.json()["error"]["message"]
    # The seller can still see their own number.
    own = await client.post(f"/api/v1/ads/{ad['id']}/contact", headers=market["buyer"]["headers"])
    assert own.json()["phone"] == "+923337654321"


@pytest.mark.asyncio
async def test_blank_contact_number_falls_back_to_the_account(client, market):
    ad = await post_live_ad(client, market)
    revealed = await client.post(f"/api/v1/ads/{ad['id']}/contact", headers=market["vendor"]["headers"])
    assert revealed.json()["phone"] == "+923001234560"


@pytest.mark.asyncio
async def test_edit_without_contact_fields_keeps_them(client, market):
    ad = await post_live_ad(client, market, contactPhone="03337654321", showPhone=False, area="DHA")
    edited = await client.put(
        f"/api/v1/me/ads/{ad['id']}",
        headers=market["buyer"]["headers"],
        json=ad_payload(market, slug=ad["slug"], title="Tecno Spark 6 Go 64GB"),
    )
    assert edited.status_code == 200, edited.text
    assert (edited.json()["contactPhone"], edited.json()["showPhone"], edited.json()["area"]) == (
        "+923337654321",
        False,
        "DHA",
    )


@pytest.mark.asyncio
async def test_contact_number_must_be_a_pakistani_mobile(client, market):
    for phone in ("12345", "042 35761234"):
        response = await client.post(
            "/api/v1/me/ads", headers=market["buyer"]["headers"], json=ad_payload(market, contactPhone=phone)
        )
        assert response.status_code == 422, phone


@pytest.mark.asyncio
async def test_free_ads_are_saved_as_free_at_no_cost(client, market):
    ad = await post_live_ad(client, market, priceType="free", price=999)
    assert (ad["priceType"], float(ad["price"])) == ("free", 0)


@pytest.mark.asyncio
async def test_stale_unfinished_uploads_are_removed(market, monkeypatch):
    deleted = []

    class Storage:
        def delete_object(self, Bucket, Key):
            deleted.append(Key)

    monkeypatch.setattr(anymob.routes.media, "s3", lambda public=False: Storage())
    owner = market["buyer"]["id"]
    old = now() - timedelta(days=2)
    rows = {
        "stale-pending": ("pending", old),
        "stale-rejected": ("rejected", old),
        "fresh-pending": ("pending", now()),
        "old-ready": ("ready", old),
        "old-processing": ("processing", old),
    }
    async with Session.begin() as db:
        for key, (status, created_at) in rows.items():
            db.add(
                Upload(
                    id=uid(),
                    owner_id=owner,
                    object_key=f"incoming/{owner}/{key}",
                    purpose="catalog",
                    content_type="image/jpeg",
                    size=10,
                    status=status,
                    created_at=created_at,
                )
            )

    assert await remove_stale_uploads() == 2
    assert sorted(deleted) == [f"incoming/{owner}/stale-pending", f"incoming/{owner}/stale-rejected"]
    async with Session() as db:
        left = sorted(key.rsplit("/", 1)[1] for key in await db.scalars(select(Upload.object_key)))
    assert left == ["fresh-pending", "old-processing", "old-ready"]


@pytest.mark.asyncio
async def test_upload_kept_when_storage_delete_fails(market, monkeypatch):
    class Storage:
        def delete_object(self, Bucket, Key):
            raise OSError("storage unavailable")

    monkeypatch.setattr(anymob.routes.media, "s3", lambda public=False: Storage())
    async with Session.begin() as db:
        db.add(
            Upload(
                id=uid(),
                owner_id=market["buyer"]["id"],
                object_key="incoming/x/stale",
                purpose="catalog",
                content_type="image/jpeg",
                size=10,
                created_at=now() - timedelta(days=3),
            )
        )
    assert await remove_stale_uploads() == 0
    async with Session() as db:
        assert await db.scalar(select(Upload.object_key)) == "incoming/x/stale"
