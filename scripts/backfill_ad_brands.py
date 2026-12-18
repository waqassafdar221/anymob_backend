"""Fill in the brand of classified ads posted before the ad form asked for one.

Each brandless ad's title and slug are matched, as whole words, against the
active brands linked to its category or a parent category: the brand name,
its slug, the name written as one word, and a few well-known model lines
(iPhone/iPad -> Apple, Galaxy -> Samsung, Redmi/Poco -> Xiaomi, Pixel -> Google).
Ads that match no brand, or more than one, are left unchanged and listed.

Uses DATABASE_URL from the normal backend configuration.
Dry-run by default; --apply writes exactly the matches it prints.
Example: .venv/bin/python scripts/backfill_ad_brands.py --expected-database neondb --apply
"""

import argparse
import asyncio
import re

from sqlalchemy import select

from anymob.db import Session, engine
from anymob.models import Brand, Category, Classified

ALIASES = {
    "apple": ["iphone", "ipad"],
    "samsung": ["galaxy"],
    "xiaomi": ["redmi", "poco"],
    "google-pixel": ["pixel", "google"],
    "oneplus": ["one plus"],
    "vgo-tel": ["vgo", "vgo tell"],
}


def words(text: str) -> str:
    """Lower-case words separated by single spaces, padded so keys match whole words only."""
    return " " + re.sub(r"[^a-z0-9]+", " ", text.lower()).strip() + " "


def brand_keys(brand) -> set[str]:
    keys = {words(brand.name).strip(), words(brand.slug).strip(), *ALIASES.get(brand.slug, [])}
    keys |= {key.replace(" ", "") for key in keys}
    return {key for key in keys if len(key) >= 3}


def matching_brands(text: str, brands) -> list:
    haystack = words(text)
    return [brand for brand in brands if any(f" {key} " in haystack for key in brand_keys(brand))]


def lineage(category_id: str, categories: dict) -> set[str]:
    ids, current = set(), categories.get(category_id)
    while current is not None and current.id not in ids:
        ids.add(current.id)
        current = categories.get(current.parent_id)
    return ids


async def backfill(expected_database: str, apply: bool = False) -> dict:
    if engine.url.database != expected_database:
        raise ValueError("Database does not match --expected-database")
    result = {"matched": [], "unmatched": [], "ambiguous": []}
    async with Session.begin() as db:
        categories = {c.id: c for c in (await db.scalars(select(Category))).all()}
        brands = (await db.scalars(select(Brand).where(Brand.is_active.is_(True)))).all()
        ads = (
            await db.scalars(
                select(Classified)
                .where(Classified.brand_id.is_(None))
                .order_by(Classified.created_at)
                .with_for_update()
            )
        ).all()
        for ad in ads:
            scope = lineage(ad.category_id, categories)
            allowed = [b for b in brands if not b.category_ids or scope.intersection(b.category_ids)]
            hits = matching_brands(f"{ad.title} {ad.slug}", allowed)
            if len(hits) == 1:
                result["matched"].append((ad.slug, hits[0].name))
                if apply:
                    ad.brand_id = hits[0].id
            else:
                result["ambiguous" if hits else "unmatched"].append((ad.slug, [b.name for b in hits]))
        if not apply:
            await db.rollback()
    return result


async def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--expected-database", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        result = await backfill(args.expected_database, args.apply)
    finally:
        await engine.dispose()
    verb = "Set" if args.apply else "Would set"
    for slug, brand in result["matched"]:
        print(f"{verb} brand {brand!r} on {slug}")
    for slug, _ in result["unmatched"]:
        print(f"No brand found for {slug}")
    for slug, names in result["ambiguous"]:
        print(f"Several brands match {slug}: {', '.join(names)} (left unchanged)")
    print(
        f"{len(result['matched'])} matched, {len(result['unmatched'])} unmatched, "
        f"{len(result['ambiguous'])} ambiguous" + ("" if args.apply else " — dry run, nothing written")
    )


if __name__ == "__main__":
    asyncio.run(main())
