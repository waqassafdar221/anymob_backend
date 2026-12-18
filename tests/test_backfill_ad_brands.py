import importlib.util
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from anymob.db import Session, engine, now, uid
from anymob.models import Brand, Category, Classified


def load_script():
    path = Path(__file__).resolve().parents[1] / "scripts/backfill_ad_brands.py"
    spec = importlib.util.spec_from_file_location("backfill_ad_brands", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ad(market, title, slug, category_id=None):
    return Classified(
        id=uid(),
        seller_id=market["buyer"]["id"],
        category_id=category_id or market["category"],
        title=title,
        slug=slug,
        description="Used phone in good condition.",
        price=20000,
        city="Lahore",
        status="active",
        expires_at=now() + timedelta(days=30),
    )


async def test_backfill_sets_single_whole_word_matches_only(market):
    script = load_script()
    async with Session.begin() as db:
        accessories = Category(id=uid(), name="Accessories", slug="accessories")
        db.add(accessories)
        await db.flush()
        db.add_all(
            [
                Brand(id=uid(), name="Vivo", slug="vivo", category_ids=[market["category"]]),
                Brand(id=uid(), name="VGO Tel", slug="vgo-tel", category_ids=[market["category"]]),
                Brand(id=uid(), name="itel", slug="itel", category_ids=[market["category"]]),
                Brand(id=uid(), name="Apple", slug="apple", category_ids=[market["category"]]),
                Brand(id=uid(), name="Samsung", slug="samsung", category_ids=[market["category"]]),
            ]
        )
        db.add_all(
            [
                ad(market, "Vivo Y18 128GB", "vivo-y18-128gb-a1"),
                ad(market, "Vgo Tell i10", "vgo-tell-i10-a2"),  # A common misspelling of the brand.
                ad(market, "iPhone 13 Pro", "iphone-13-pro-a3"),
                ad(market, "Samsung or iPhone exchange", "swap-a4"),  # Two brands: left alone.
                ad(market, "Satellite charger", "satellite-a5"),  # "itel" inside a word is not a match.
                ad(
                    market, "Samsung 25W adaptor", "samsung-adaptor-a6", accessories.id
                ),  # Brand not in this category.
            ]
        )
    dry = await script.backfill(engine.url.database)
    assert sorted(dry["matched"]) == [
        ("iphone-13-pro-a3", "Apple"),
        ("vgo-tell-i10-a2", "VGO Tel"),
        ("vivo-y18-128gb-a1", "Vivo"),
    ]
    assert [slug for slug, _ in dry["ambiguous"]] == ["swap-a4"]
    assert sorted(slug for slug, _ in dry["unmatched"]) == ["samsung-adaptor-a6", "satellite-a5"]
    async with Session() as db:
        assert set((await db.scalars(select(Classified.brand_id))).all()) == {None}

    await script.backfill(engine.url.database, apply=True)
    async with Session() as db:
        rows = dict((await db.execute(select(Classified.slug, Classified.brand_id))).all())
        brands = dict((await db.execute(select(Brand.id, Brand.name))).all())
    assert brands[rows["vivo-y18-128gb-a1"]] == "Vivo"
    assert brands[rows["vgo-tell-i10-a2"]] == "VGO Tel"
    assert rows["swap-a4"] is None and rows["satellite-a5"] is None and rows["samsung-adaptor-a6"] is None
    # A second run finds nothing left to change.
    assert (await script.backfill(engine.url.database))["matched"] == []
