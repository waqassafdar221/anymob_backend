"""Marketers in a referral tree, the vendors credited to them, and daily referral link visits.

Also adds the `manage_marketers` admin permission to a saved team permissions matrix. Stored settings
are used as saved, without defaults merged in, so without this Super Admin could not open the new
section and the team form would fail validation on its next save.

Revision ID: b5d2e8f41c07
Revises: a9c4e7d2b318
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b5d2e8f41c07"
down_revision = "a9c4e7d2b318"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_constraint(op.f("ck_users_role"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_role"), "users", "role IN ('user', 'vendor', 'admin', 'marketer')"
    )

    op.create_table(
        "marketers",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.String(36), nullable=False),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("parent_id", sa.String(36), nullable=True),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("monthly_target", sa.Integer(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(36), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("depth BETWEEN 1 AND 5", name="ck_marketers_depth"),
        sa.CheckConstraint("parent_id IS NULL OR parent_id <> id", name="ck_marketers_not_own_parent"),
        sa.CheckConstraint("monthly_target IS NULL OR monthly_target >= 0", name="ck_marketers_target"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_marketers_user_id_users"),
        sa.ForeignKeyConstraint(
            ["parent_id"], ["marketers.id"], name="fk_marketers_parent_id_marketers", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_marketers_created_by_users"),
        sa.PrimaryKeyConstraint("id", name="pk_marketers"),
        sa.UniqueConstraint("user_id", name="uq_marketers_user_id"),
        sa.UniqueConstraint("code", name="uq_marketers_code"),
    )
    op.create_index("ix_marketers_created_at", "marketers", ["created_at"])
    op.create_index("ix_marketers_parent_id", "marketers", ["parent_id"])

    op.create_table(
        "vendor_referrals",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("vendor_id", sa.String(36), nullable=False),
        sa.Column("shop_id", sa.String(36), nullable=False),
        sa.Column("marketer_id", sa.String(36), nullable=False),
        sa.Column("upline", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("code", sa.String(16), nullable=False),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("converted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attributed_by", sa.String(36), nullable=True),
        sa.CheckConstraint("source IN ('link', 'admin')", name="ck_vendor_referrals_source"),
        sa.ForeignKeyConstraint(["vendor_id"], ["users.id"], name="fk_vendor_referrals_vendor_id_users"),
        sa.ForeignKeyConstraint(["shop_id"], ["shops.id"], name="fk_vendor_referrals_shop_id_shops"),
        sa.ForeignKeyConstraint(
            ["marketer_id"],
            ["marketers.id"],
            name="fk_vendor_referrals_marketer_id_marketers",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["attributed_by"], ["users.id"], name="fk_vendor_referrals_attributed_by_users"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_vendor_referrals"),
        sa.UniqueConstraint("vendor_id", name="uq_vendor_referrals_vendor_id"),
        sa.UniqueConstraint("shop_id", name="uq_vendor_referrals_shop_id"),
    )
    op.create_index("ix_vendor_referrals_created_at", "vendor_referrals", ["created_at"])
    op.create_index("ix_vendor_referrals_marketer_id", "vendor_referrals", ["marketer_id"])

    op.create_table(
        "marketer_daily_stats",
        sa.Column("marketer_id", sa.String(36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("visits", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["marketer_id"],
            ["marketers.id"],
            name="fk_marketer_daily_stats_marketer_id_marketers",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("marketer_id", "day", name="pk_marketer_daily_stats"),
    )

    # Super Admin gets the new permission; every other role starts without it. A value already
    # present (none should be) is kept, since the right-hand side of `||` wins.
    op.execute(
        """
        UPDATE settings
        SET value = jsonb_set(
                value,
                '{permissions}',
                (
                    SELECT jsonb_object_agg(role, jsonb_build_object('manage_marketers', role = 'super_admin') || perms)
                    FROM jsonb_each(value -> 'permissions') AS t(role, perms)
                )
            ),
            version = version + 1
        WHERE key = 'team'
          AND jsonb_typeof(value -> 'permissions') = 'object'
          AND value -> 'permissions' <> '{}'::jsonb
        """
    )


def downgrade():
    op.execute(
        """
        UPDATE settings
        SET value = jsonb_set(
                value,
                '{permissions}',
                (
                    SELECT jsonb_object_agg(role, perms - 'manage_marketers')
                    FROM jsonb_each(value -> 'permissions') AS t(role, perms)
                )
            ),
            version = version + 1
        WHERE key = 'team'
          AND jsonb_typeof(value -> 'permissions') = 'object'
          AND value -> 'permissions' <> '{}'::jsonb
        """
    )
    op.drop_table("marketer_daily_stats")
    op.drop_index("ix_vendor_referrals_marketer_id", table_name="vendor_referrals")
    op.drop_index("ix_vendor_referrals_created_at", table_name="vendor_referrals")
    op.drop_table("vendor_referrals")
    op.drop_index("ix_marketers_parent_id", table_name="marketers")
    op.drop_index("ix_marketers_created_at", table_name="marketers")
    op.drop_table("marketers")
    # Marketer accounts stay as plain member accounts, which the old constraint allows.
    op.execute("UPDATE users SET role = 'user' WHERE role = 'marketer'")
    op.drop_constraint(op.f("ck_users_role"), "users", type_="check")
    op.create_check_constraint(op.f("ck_users_role"), "users", "role IN ('user', 'vendor', 'admin')")
