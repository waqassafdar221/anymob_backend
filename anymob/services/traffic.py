"""Anonymous public-site traffic: what a page view records, and daily totals kept after detail expires."""

import re
from datetime import datetime, time, timedelta
from urllib.parse import unquote
from zoneinfo import ZoneInfo

from sqlalchemy import Date, cast, delete, func, select
from sqlalchemy.dialects.postgresql import insert

from anymob.common import advisory_lock
from anymob.db import now
from anymob.models import TrafficDailyTotal, TrafficPageView

PKT = ZoneInfo("Asia/Karachi")


def traffic_day():
    return cast(func.timezone("Asia/Karachi", TrafficPageView.created_at), Date)


async def archive_traffic(db):
    # Archive complete Pakistan calendar days in the caller's transaction.
    # The lock prevents overlapping cron runs from replacing totals twice.
    await advisory_lock(db, "traffic:archive")
    cutoff = datetime.combine(now().astimezone(PKT).date() - timedelta(days=30), time.min, PKT)
    day = traffic_day()
    statement = insert(TrafficDailyTotal).from_select(
        ["day", "page_views", "unique_visitors"],
        select(day, func.count(), func.count(func.distinct(TrafficPageView.visitor_hash)))
        .where(TrafficPageView.created_at < cutoff)
        .group_by(day),
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["day"],
            set_={
                "page_views": statement.excluded.page_views,
                "unique_visitors": statement.excluded.unique_visitors,
            },
        )
    )
    await db.execute(delete(TrafficPageView).where(TrafficPageView.created_at < cutoff))


# --- What a page view records -------------------------------------------------------------------

# Location headers the site's proxy copies from Vercel's IP geolocation. Trusted only with the proxy key.
GEO_HEADERS = {
    "country": "x-anymob-geo-country",
    "region": "x-anymob-geo-region",
    "city": "x-anymob-geo-city",
    "latitude": "x-anymob-geo-latitude",
    "longitude": "x-anymob-geo-longitude",
}
UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f]")


def _coordinate(value: str, limit: float) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    # Two decimals (about 1 km): Vercel's coordinates are a city's, and finer would add nothing.
    return round(number, 2) if -limit <= number <= limit else None


def location(headers) -> dict:
    """City-level location from the proxy's headers; anything malformed is dropped, never guessed."""
    raw = {key: headers.get(name, "").strip() for key, name in GEO_HEADERS.items()}
    country = raw["country"].upper()
    country = country if re.fullmatch(r"[A-Z]{2}", country) and country != "XX" else None
    region = raw["region"].upper()
    city = UNPRINTABLE.sub("", unquote(raw["city"])).strip()[:100] or None
    latitude, longitude = _coordinate(raw["latitude"], 90), _coordinate(raw["longitude"], 180)
    if latitude is None or longitude is None:
        latitude = longitude = None
    return {
        "country": country,
        "region": region if country and re.fullmatch(r"[A-Z0-9]{1,3}", region) else None,
        "city": city if country else None,
        "latitude": latitude if country else None,
        "longitude": longitude if country else None,
    }


# Checked in order; the first match wins. In-app browsers come first: their user agents also say Chrome or Safari.
BROWSERS = [
    ("Facebook app", r"FBAN|FBAV|FB_IAB"),
    ("Instagram app", r"Instagram"),
    ("TikTok app", r"musical_ly|BytedanceWebview|TikTok"),
    ("Snapchat app", r"Snapchat"),
    ("Edge", r"Edg(?:e|A|iOS)?/"),
    ("Opera", r"OPR/|Opera|OPiOS"),
    ("Samsung Internet", r"SamsungBrowser"),
    ("UC Browser", r"UCBrowser|UCWEB"),
    ("Firefox", r"Firefox|FxiOS"),
    ("Chrome", r"Chrome/|CriOS"),
    ("Safari", r"Version/[\d.]+.*Safari"),
]
SYSTEMS = [
    ("Android", r"Android"),
    ("iOS", r"iPhone|iPad|iPod"),
    ("Windows", r"Windows"),
    ("ChromeOS", r"CrOS"),
    ("macOS", r"Macintosh|Mac OS X"),
    ("Linux", r"Linux|X11"),
]


def device(user_agent: str) -> dict:
    """The kind of device, browser and operating system: never the full user agent."""
    agent = user_agent[:512]
    if re.search(r"iPad|Tablet|PlayBook|Silk|Kindle|Android(?!.*Mobile)", agent, re.I):
        kind = "tablet"
    elif re.search(r"Mobi|iPhone|iPod|Android|Windows Phone", agent, re.I):
        kind = "mobile"
    else:
        kind = "desktop"
    browser = next((name for name, pattern in BROWSERS if re.search(pattern, agent)), "Other")
    system = next((name for name, pattern in SYSTEMS if re.search(pattern, agent)), "Other")
    return {"device": kind, "browser": browser, "os": system}


# Known sites, by the end of their host name, with the channel they belong to.
SOURCES = {
    "google": ("Google", "search"),
    "bing.com": ("Bing", "search"),
    "duckduckgo.com": ("DuckDuckGo", "search"),
    "yahoo": ("Yahoo", "search"),
    "yandex": ("Yandex", "search"),
    "baidu.com": ("Baidu", "search"),
    "ecosia.org": ("Ecosia", "search"),
    "facebook.com": ("Facebook", "social"),
    "fb.com": ("Facebook", "social"),
    "instagram.com": ("Instagram", "social"),
    "whatsapp.com": ("WhatsApp", "social"),
    "wa.me": ("WhatsApp", "social"),
    "t.co": ("X (Twitter)", "social"),
    "twitter.com": ("X (Twitter)", "social"),
    "x.com": ("X (Twitter)", "social"),
    "linkedin.com": ("LinkedIn", "social"),
    "lnkd.in": ("LinkedIn", "social"),
    "youtube.com": ("YouTube", "social"),
    "tiktok.com": ("TikTok", "social"),
    "pinterest": ("Pinterest", "social"),
    "reddit.com": ("Reddit", "social"),
    "snapchat.com": ("Snapchat", "social"),
    "t.me": ("Telegram", "social"),
    "telegram.org": ("Telegram", "social"),
    "chatgpt.com": ("ChatGPT", "referral"),
    "claude.ai": ("Claude", "referral"),
    "mail.google.com": ("Gmail", "email"),
    "com.google.android.gm": ("Gmail", "email"),
    "outlook.live.com": ("Outlook", "email"),
    "outlook.office.com": ("Outlook", "email"),
}
# Exact hosts and their subdomains are checked before brands on any country domain, so Gmail is not Google search.
SITES = sorted(SOURCES, key=lambda key: "." not in key)
SOURCE_PATTERN = re.compile(r"(?:utm:)?[a-z0-9](?:[a-z0-9._-]{0,98}[a-z0-9])?")


def clean_source(value: str | None) -> str | None:
    """A host name ("google.com"), "direct", or a campaign tag ("utm:spring_sale")."""
    if not value:
        return None
    value = value.strip().lower()
    if value.startswith("utm:"):
        return value if SOURCE_PATTERN.fullmatch(value) else None
    value = re.sub(r"^(?:www\d*|m|l|lm|mobile)\.", "", value)
    return value if SOURCE_PATTERN.fullmatch(value) else None


def describe_source(source: str | None) -> dict:
    """A readable name and channel (direct, search, social, email, campaign or referral) for a stored source."""
    if not source:
        return {"source": None, "label": None, "channel": None}
    if source == "direct":
        return {"source": source, "label": "Direct", "channel": "direct"}
    if source.startswith("utm:"):
        tag = source[4:].replace("_", " ").replace("-", " ")
        return {"source": source, "label": tag[:1].upper() + tag[1:], "channel": "campaign"}
    for key in SITES:
        label, channel = SOURCES[key]
        if "." in key:
            matched = source == key or source.endswith("." + key)
        else:
            # A brand on any country domain: google.com.pk, google.co.uk, yahoo.com.
            matched = bool(re.search(r"(?:^|\.)" + key + r"\.[a-z.]+$", source))
        if matched:
            return {"source": source, "label": label, "channel": channel}
    if re.fullmatch(r"(?:com|org|net)\.[a-z0-9_]+\.android\.[a-z0-9_.]+", source):
        # An Android app that opened the link, e.g. com.google.android.googlequicksearchbox.
        return {"source": source, "label": "Android app", "channel": "referral"}
    return {"source": source, "label": source, "channel": "referral"}
