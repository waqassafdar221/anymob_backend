"""Preserve daily traffic totals beyond raw event retention.

Revision ID: f62db8504c31
Revises: e51ca7493b20
"""

import sqlalchemy as sa
from alembic import op

revision = "f62db8504c31"
down_revision = "e51ca7493b20"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "traffic_daily_totals",
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("page_views", sa.BigInteger(), nullable=False),
        sa.Column("unique_visitors", sa.BigInteger(), nullable=False),
    )


def downgrade():
    op.drop_table("traffic_daily_totals")
