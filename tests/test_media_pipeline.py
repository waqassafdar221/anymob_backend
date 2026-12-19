import io
from unittest.mock import patch

import pytest
from PIL import Image
from sqlalchemy import select

from anymob.config import settings
from anymob.db import Session, uid
from anymob.defaults import DEFAULTS
from anymob.models import Outbox, Setting, Upload
from anymob.worker import encode_image


def jpeg(width, height):
    output = io.BytesIO()
    Image.new("RGB", (width, height), color="teal").save(output, "JPEG", quality=90)
    return output.getvalue()


class Storage:
    """In-memory stand-in for the bucket: serves one object and records what is written and deleted."""

    def __init__(self, raw=b"", error=None):
        self.raw, self.error, self.put, self.deleted = raw, error, {}, []

    def get_object(self, **kwargs):
        if self.error:
            raise self.error
        return {"Body": io.BytesIO(self.raw)}

    def put_object(self, **kwargs):
        self.put.update(kwargs)

    def delete_object(self, **kwargs):
        self.deleted.append(kwargs["Key"])


async def pending_upload(owner_id, raw, *, status="pending", content_type="image/jpeg"):
    id = uid()
    async with Session.begin() as db:
        db.add(
            Upload(
                id=id,
                owner_id=owner_id,
                object_key=f"incoming/{owner_id}/{id}",
                purpose="catalog",
                content_type=content_type,
                size=len(raw),
                status=status,
            )
        )
    return id


async def queued_media(id):
    async with Session() as db:
        return await db.scalar(select(Outbox).where(Outbox.event_key == "media:" + id))


@pytest.mark.asyncio
async def test_serverless_completion_returns_the_finished_photo(client, market, monkeypatch):
    monkeypatch.setattr(settings(), "outbox_inline", True)
    raw = jpeg(3000, 2000)
    id = await pending_upload(market["buyer"]["id"], raw)
    storage = Storage(raw)
    with patch("anymob.routes.media.s3", return_value=storage):
        response = await client.post(f"/api/v1/uploads/{id}/complete", headers=market["buyer"]["headers"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["url"]) == ("ready", "/api/v1/media/" + id)
    assert body["data"] == {"width": 2048, "height": 1365}
    assert storage.put["ContentType"] == "image/webp"
    assert storage.put["Key"] == f"processed/catalog/{id}.webp"
    assert storage.deleted == [f"incoming/{market['buyer']['id']}/{id}"]
    # Nothing is left for the outbox, so the request does not also deliver other queued events.
    assert await queued_media(id) is None


@pytest.mark.asyncio
async def test_serverless_processing_failure_is_left_to_the_outbox(client, market, monkeypatch):
    monkeypatch.setattr(settings(), "outbox_inline", True)
    raw = jpeg(64, 64)
    id = await pending_upload(market["buyer"]["id"], raw)
    with patch("anymob.routes.media.s3", return_value=Storage(raw, error=OSError("storage unreachable"))):
        response = await client.post(f"/api/v1/uploads/{id}/complete", headers=market["buyer"]["headers"])
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["url"]) == ("processing", None)
    assert await queued_media(id) is not None


@pytest.mark.asyncio
async def test_with_a_worker_completion_queues_processing(client, market, monkeypatch):
    monkeypatch.setattr(settings(), "outbox_inline", False)
    id = await pending_upload(market["buyer"]["id"], jpeg(64, 64))
    with patch("anymob.routes.media.s3", side_effect=AssertionError("the worker processes this upload")):
        response = await client.post(f"/api/v1/uploads/{id}/complete", headers=market["buyer"]["headers"])
    assert response.json()["status"] == "processing"
    assert await queued_media(id) is not None


@pytest.mark.asyncio
async def test_completing_a_finished_upload_again_returns_its_url(client, market, monkeypatch):
    monkeypatch.setattr(settings(), "outbox_inline", True)
    id = await pending_upload(market["buyer"]["id"], b"done", status="ready")
    response = await client.post(f"/api/v1/uploads/{id}/complete", headers=market["buyer"]["headers"])
    assert response.json()["url"] == "/api/v1/media/" + id
    status = await client.get(f"/api/v1/uploads/{id}", headers=market["buyer"]["headers"])
    assert status.json()["url"] == "/api/v1/media/" + id


def test_photos_are_shrunk_and_transparency_is_kept():
    stored, width, height = encode_image(jpeg(4000, 3000))
    assert (width, height) == (2048, 1536)
    assert stored[:4] == b"RIFF" and stored[8:12] == b"WEBP"
    with Image.open(io.BytesIO(stored)) as image:
        assert image.mode == "RGB"

    logo = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
    logo.paste((200, 30, 30, 255), (10, 5, 30, 15))
    output = io.BytesIO()
    logo.save(output, "PNG")
    stored, width, height = encode_image(output.getvalue())
    assert (width, height) == (40, 20)
    with Image.open(io.BytesIO(stored)) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((0, 0))[3] == 0
        assert image.getpixel((20, 10))[3] == 255


def test_small_photos_are_not_enlarged():
    assert encode_image(jpeg(800, 600))[1:] == (800, 600)


async def ready_uploads(owner_id, count):
    return ["/api/v1/media/" + await pending_upload(owner_id, b"x", status="ready") for _ in range(count)]


def ad(market, images):
    return {
        "title": "Samsung Galaxy A15",
        "slug": "samsung-galaxy-a15-" + uid()[:8],
        "categoryId": market["category"],
        "description": "Used phone in good condition, box included.",
        "price": 30000,
        "city": "Lahore",
        "images": images,
    }


async def set_ad_photo_limit(limit):
    async with Session.begin() as db:
        row = await db.get(Setting, "catalog")
        row.value = {**row.value, "maxAdImages": limit}


@pytest.mark.asyncio
async def test_ads_take_at_most_ten_photos(client, market):
    headers = market["buyer"]["headers"]
    images = await ready_uploads(market["buyer"]["id"], 11)
    assert (await client.post("/api/v1/me/ads", headers=headers, json=ad(market, images))).status_code == 422
    created = await client.post("/api/v1/me/ads", headers=headers, json=ad(market, images[:10]))
    assert created.status_code == 201, created.text
    assert len(created.json()["images"]) == 10

    # A higher stored setting, from before the cap, still allows only ten.
    await set_ad_photo_limit(20)
    assert (await client.post("/api/v1/me/ads", headers=headers, json=ad(market, images))).status_code == 422


@pytest.mark.asyncio
async def test_admin_can_lower_the_ad_photo_limit_but_not_raise_it(client, market):
    headers = market["buyer"]["headers"]
    images = await ready_uploads(market["buyer"]["id"], 4)
    await set_ad_photo_limit(3)
    rejected = await client.post("/api/v1/me/ads", headers=headers, json=ad(market, images))
    assert rejected.status_code == 422
    assert rejected.json()["error"]["message"] == "Ads can have up to 3 photos"
    accepted = await client.post("/api/v1/me/ads", headers=headers, json=ad(market, images[:3]))
    assert accepted.status_code == 201, accepted.text

    def save(limit):
        return client.put(
            "/api/v1/admin/settings/catalog",
            headers=market["admin"]["headers"],
            json={"version": 1, "value": {**DEFAULTS["catalog"], "maxAdImages": limit}},
        )

    assert (await save(11)).status_code == 422
    saved = await save(10)
    assert saved.status_code == 200, saved.text


@pytest.mark.asyncio
async def test_posting_forms_get_the_photo_limits(client, market):
    catalog = (await client.get("/api/v1/settings/public")).json()["catalog"]
    assert catalog == {"maxAdImages": 10, "maxProductImages": 10}
    await set_ad_photo_limit(20)
    assert (await client.get("/api/v1/settings/public")).json()["catalog"]["maxAdImages"] == 10
    await set_ad_photo_limit(4)
    assert (await client.get("/api/v1/settings/public")).json()["catalog"]["maxAdImages"] == 4
