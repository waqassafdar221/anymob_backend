"""Preserve anonymous daily totals before detailed traffic events expire."""

from datetime import datetime, time, timedelta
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
    await db.execute(statement.on_conflict_do_update(
        index_elements=["day"],
        set_={"page_views": statement.excluded.page_views, "unique_visitors": statement.excluded.unique_visitors},
    ))
    await db.execute(delete(TrafficPageView).where(TrafficPageView.created_at < cutoff))
