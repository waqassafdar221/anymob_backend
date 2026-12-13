"""Anonymous public traffic page views with time indexes.

Revision ID: e51ca7493b20
Revises: d4e8b1f20a37
"""

import sqlalchemy as sa
from alembic import op

revision = "e51ca7493b20"
down_revision = "d4e8b1f20a37"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "traffic_page_views",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("visitor_hash", sa.String(64), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
    )
    op.create_index("ix_traffic_page_views_created_at", "traffic_page_views", ["created_at"])
    op.create_index("ix_traffic_day_visitor", "traffic_page_views", ["created_at", "visitor_hash"])


def downgrade():
    op.drop_table("traffic_page_views")
