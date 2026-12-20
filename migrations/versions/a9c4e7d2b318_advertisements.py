"""Banner advertisements in fixed site slots, with daily impression and click counts.

Revision ID: a9c4e7d2b318
Revises: f62db8504c31
"""

import sqlalchemy as sa
from alembic import op

revision = "a9c4e7d2b318"
down_revision = "f62db8504c31"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "advertisements",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("slot", sa.String(40), nullable=False),
        sa.Column("image", sa.Text(), nullable=False),
        sa.Column("image_width", sa.Integer(), nullable=False),
        sa.Column("image_height", sa.Integer(), nullable=False),
        sa.Column("mobile_image", sa.Text(), nullable=False),
        sa.Column("mobile_width", sa.Integer(), nullable=True),
        sa.Column("mobile_height", sa.Integer(), nullable=True),
        sa.Column("href", sa.Text(), nullable=False),
        sa.Column("alt", sa.String(200), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "starts_at IS NULL OR ends_at IS NULL OR ends_at > starts_at", name="ck_advertisements_schedule"
        ),
        sa.CheckConstraint("image_width > 0 AND image_height > 0", name="ck_advertisements_image_size"),
        sa.PrimaryKeyConstraint("id", name="pk_advertisements"),
    )
    op.create_index("ix_advertisements_created_at", "advertisements", ["created_at"])
    op.create_index("ix_advertisements_slot", "advertisements", ["slot"])
    op.create_table(
        "advertisement_daily_stats",
        sa.Column("advertisement_id", sa.String(36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("impressions", sa.BigInteger(), nullable=False),
        sa.Column("clicks", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["advertisement_id"],
            ["advertisements.id"],
            name="fk_advertisement_daily_stats_advertisement_id_advertisements",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("advertisement_id", "day", name="pk_advertisement_daily_stats"),
    )


def downgrade():
    op.drop_table("advertisement_daily_stats")
    op.drop_index("ix_advertisements_slot", table_name="advertisements")
    op.drop_index("ix_advertisements_created_at", table_name="advertisements")
    op.drop_table("advertisements")
