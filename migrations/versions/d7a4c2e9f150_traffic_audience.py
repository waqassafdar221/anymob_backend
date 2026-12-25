"""Approximate location, device and traffic source on public page views.

Every column is optional: page views recorded before this, and any without location headers
(local development, requests that bypass the proxy), keep NULLs and appear as "Unknown".

Revision ID: d7a4c2e9f150
Revises: c3e9a1f7d204
"""

import sqlalchemy as sa
from alembic import op

revision = "d7a4c2e9f150"
down_revision = "c3e9a1f7d204"
branch_labels = None
depends_on = None

COLUMNS = [
    ("country", sa.String(2)),
    ("region", sa.String(3)),
    ("city", sa.String(100)),
    ("latitude", sa.Float()),
    ("longitude", sa.Float()),
    ("device", sa.String(10)),
    ("browser", sa.String(30)),
    ("os", sa.String(20)),
    ("source", sa.String(100)),
    ("returning", sa.Boolean()),
]


def upgrade():
    # Nullable columns without defaults: Postgres adds them without rewriting the table.
    for name, kind in COLUMNS:
        op.add_column("traffic_page_views", sa.Column(name, kind, nullable=True))


def downgrade():
    for name, _ in reversed(COLUMNS):
        op.drop_column("traffic_page_views", name)
