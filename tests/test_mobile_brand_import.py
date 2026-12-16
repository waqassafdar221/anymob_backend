import importlib.util
from pathlib import Path
from unittest.mock import MagicMock

from sqlalchemy import func, select

from anymob.db import Session, engine
from anymob.models import AuditLog, Brand, Category, Upload


async def test_mobile_brand_import_preserves_existing_links_and_is_repeatable(market, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts/import_mobile_brands.py"
    spec = importlib.util.spec_from_file_location("mobile_brand_import", path)
    importer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(importer)
    storage = MagicMock()
    monkeypatch.setattr(importer, "s3", lambda: storage)
    async with Session.begin() as db:
        db.add_all([
            Category(name="Mobile Phones", slug="mobile-phones"),
            Category(name="Smartphones", slug="smartphones"),
        ])
        samsung = Brand(name="Samsung", slug="samsung", logo="https://example.test/old.png",
                        is_popular=True, popular_order=4, category_ids=[market["category"]])
        db.add(samsung)
        await db.flush()
        samsung_id = samsung.id
    await importer.import_brands(engine.url.database, apply=False)
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(Brand)) == 1
        assert await db.scalar(select(func.count()).select_from(Upload)) == 0
    await importer.import_brands(engine.url.database, apply=True)
    assert storage.put_object.call_count == 17
    await importer.import_brands(engine.url.database, apply=True)
    assert storage.put_object.call_count == 17  # No duplicate uploads on a second import.
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(Brand)) == 17
        assert await db.scalar(select(func.count()).select_from(Upload)) == 17
        assert await db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "brand.saved")) == 17
        updated = await db.get(Brand, samsung_id)
        assert updated.is_popular and updated.popular_order == 4
        assert market["category"] in updated.category_ids
        for brand in (await db.scalars(select(Brand))).all():
            assert brand.is_active and brand.kind == "phone"
            assert len(brand.category_ids) >= 2
            assert brand.logo.startswith("/api/v1/media/")
            upload = await db.get(Upload, brand.logo.rsplit("/", 1)[-1])
            assert upload.status == "ready" and upload.purpose == "catalog"
