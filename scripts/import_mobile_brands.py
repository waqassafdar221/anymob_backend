"""Import the requested mobile brands without deleting existing catalog data.

Uses DATABASE_URL and S3 settings from the normal backend configuration.
Dry-run by default; --apply writes after validating every bundled logo.
Example: .venv/bin/python scripts/import_mobile_brands.py --expected-database neondb --apply
Logo origins and checksums are recorded in mobile_brands.json and upload metadata.
"""

import argparse
import asyncio
import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from PIL import Image
from sqlalchemy import select

from anymob.common import advisory_lock, audit, record
from anymob.config import settings
from anymob.db import Session, engine, uid
from anymob.models import Brand, Category, Upload, User
from anymob.routes.media import s3
from anymob.schemas import BrandInput

ROOT = Path(__file__).resolve().parent


def load_assets():
    entries = json.loads((ROOT / "mobile_brands.json").read_text())
    assert len(entries) == 17 and len({entry["slug"] for entry in entries}) == 17
    assets = {}
    for entry in entries:
        filename = entry["asset"]
        if Path(filename).name != filename:
            raise ValueError("Asset must be a local filename")
        content = (ROOT / "mobile_brand_assets" / filename).read_bytes()
        if not 0 < len(content) <= 2 * 1024 * 1024:
            raise ValueError(f"Invalid asset size: {filename}")
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ValueError(f"Asset checksum mismatch: {filename}")
        if entry["contentType"] == "image/svg+xml":
            # Only passive SVG artwork is accepted by this maintenance import.
            if b"<!DOCTYPE" in content.upper() or b"<!ENTITY" in content.upper():
                raise ValueError("SVG declarations are not allowed")
            svg = ET.fromstring(content)
            allowed = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
                       "defs", "clipPath", "mask", "linearGradient", "radialGradient", "stop", "title", "desc"}
            for node in svg.iter():
                if node.tag.split("}")[-1] not in allowed:
                    raise ValueError(f"Unsupported SVG element: {filename}")
                for key, value in node.attrib.items():
                    key = key.split("}")[-1].lower()
                    if key.startswith("on") or key in {"href", "src", "style"} or re.search(r"url\(\s*[^#]", value):
                        raise ValueError(f"Unsupported SVG attribute: {filename}")
        else:
            with Image.open(io.BytesIO(content)) as image:
                if Image.MIME.get(image.format) != entry["contentType"]:
                    raise ValueError(f"Image type mismatch: {filename}")
                image.verify()
        assets[entry["slug"]] = content
    return entries, assets


async def import_brands(expected_database, apply=False):
    if engine.url.database != expected_database:
        raise ValueError("Database does not match --expected-database")
    entries, assets = load_assets()
    client = s3() if apply else None
    async with Session.begin() as db:
        await advisory_lock(db, "catalog:brands")
        categories = (await db.scalars(select(Category).where(
            Category.slug.in_(["mobile-phones", "smartphones"]), Category.is_active.is_(True),
        ))).all()
        if len(categories) != 2:
            raise ValueError("Expected active Mobile Phones and Smartphones categories")
        category_ids = sorted(category.id for category in categories)
        # Catalog assets belong to the existing platform administrator. Audit
        # entries identify this as a maintenance import, not an admin session.
        owner = await db.scalar(select(User.id).where(
            User.role == "admin", User.admin_role == "super_admin", User.status == "active",
        ).order_by(User.created_at).limit(1))
        if not owner:
            raise ValueError("No active platform administrator to own catalog assets")
        brands = (await db.scalars(select(Brand).with_for_update())).all()
        counts = {"created": 0, "updated": 0, "unchanged": 0}
        for index, entry in enumerate(entries):
            candidates = [brand for brand in brands if brand.slug == entry["slug"] or
                          brand.name.casefold() == entry["name"].casefold()]
            if len(candidates) > 1:
                raise ValueError(f"Ambiguous existing brand: {entry['name']}")
            brand = candidates[0] if candidates else None
            before = record(brand) if brand else None
            key = f"processed/catalog/brands/{entry['slug']}-{entry['sha256'][:16]}.{entry['asset'].split('.')[-1]}"
            upload = await db.scalar(select(Upload).where(Upload.object_key == key))
            if upload and (upload.checksum != entry["sha256"] or upload.status != "ready" or upload.purpose != "catalog"):
                raise ValueError("Existing logo upload has unexpected metadata")
            upload_id = upload.id if upload else uid()
            draft = BrandInput(
                name=entry["name"], slug=brand.slug if brand else entry["slug"],
                logo=f"/api/v1/media/{upload_id}", kind="phone", is_active=True,
                category_ids=sorted(set((brand.category_ids if brand else []) + category_ids)),
                is_popular=brand.is_popular if brand else False,
                popular_order=brand.popular_order if brand else index,
            )
            changes = not brand or any(getattr(brand, key) != value for key, value in draft.model_dump().items())
            outcome = "created" if not brand else "updated" if changes else "unchanged"
            counts[outcome] += 1
            print(f"{outcome}: {entry['name']}")
            if not apply:
                continue
            if not upload:
                content = assets[entry["slug"]]
                await asyncio.to_thread(
                    client.put_object, Bucket=settings().s3_bucket, Key=key, Body=content,
                    ContentType=entry["contentType"], ContentDisposition="inline",
                    CacheControl="public, max-age=31536000, immutable",
                )
                db.add(Upload(
                    id=upload_id, owner_id=owner, object_key=key, purpose="catalog",
                    content_type=entry["contentType"], size=len(content), status="ready",
                    checksum=entry["sha256"],
                    data={"sourcePage": entry["sourcePage"], "sourceAsset": entry["sourceAsset"],
                          "import": "requested-mobile-brands", "brandSlug": entry["slug"]},
                ))
            if changes:
                brand = brand or Brand(id=uid())
                for key, value in draft.model_dump().items():
                    setattr(brand, key, value)
                db.add(brand)
                await db.flush()
                await audit(db, None, None, "brand.saved", brand, before=before,
                            note="User-requested mobile brand import; official logo copied to catalog storage.")
    print(json.dumps({"applied": apply, **counts}))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-database", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        await import_brands(args.expected_database, args.apply)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
