"""Error and performance reporting to Sentry."""

import os
from functools import cache

import sentry_sdk

from anymob.config import settings


@cache
def init_sentry() -> None:
    """Starts Sentry once per process when SENTRY_DSN is set. The SDK finds FastAPI, SQLAlchemy, Redis and Celery
    on its own, and reports unhandled exceptions, 5xx responses and logged errors. Tests never report."""
    config = settings()
    if not config.sentry_dsn or config.environment == "test":
        return
    sentry_sdk.init(
        dsn=config.sentry_dsn,
        # Vercel's own name, so production and preview deployments stay apart in Sentry.
        environment=os.environ.get("VERCEL_ENV") or config.environment,
        traces_sample_rate=config.sentry_traces_sample_rate,
        # Keep customers' details out of Sentry: no IP addresses or user fields, cookies, request bodies (phone
        # numbers, addresses, verification codes), SQL or Redis values, or headers that carry an IP.
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_bodies": [],
            "http_headers": {"request": {"mode": "denylist", "terms": ["ip", "forwarded"]}},
            "database_query_data": False,
        },
    )
