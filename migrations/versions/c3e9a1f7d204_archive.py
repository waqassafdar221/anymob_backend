"""The admin Archive: a registry of soft-deleted items, a `deleted` user status, and the
`manage_archive` permission.

Items deleted before this migration are entered too: archived products and ads, deleted stores, and
reviews and messages hidden through Reports. Who removed each comes from the audit log when an admin
did; otherwise it was the owner. Restoring one of these returns a listing to review, since its status
before archiving was not recorded. Accounts "closed" before this were really bans and stay bans.

Like `manage_marketers`, the permission is added to a saved team matrix: stored settings are used as
saved, so without it Super Admin could not open the section and the team form would fail validation.

Revision ID: c3e9a1f7d204
Revises: b5d2e8f41c07
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c3e9a1f7d204"
down_revision = "b5d2e8f41c07"
branch_labels = None
depends_on = None

# The latest admin action on a row, for backfilled entries: when, by whom, and the note.
LATEST_ADMIN_ACTION = """
    LEFT JOIN LATERAL (
        SELECT a.admin_id, a.details, a.created_at
        FROM audit_logs a
        WHERE a.target_type = '{table}' AND a.target_id = {alias}.id AND a.action IN ({actions})
        ORDER BY a.created_at DESC
        LIMIT 1
    ) act ON true
"""


def backfill(kind, table, alias, actions, select_columns, where, joins="", owner_role="owner"):
    op.execute(
        f"""
        INSERT INTO trash_entries
            (id, created_at, kind, target_id, title, subtitle, image, deleted_by, deleted_by_role, reason, previous)
        SELECT gen_random_uuid()::text,
               COALESCE(act.created_at, {alias}.created_at),
               '{kind}',
               {alias}.id,
               {select_columns},
               act.admin_id,
               CASE WHEN act.admin_id IS NOT NULL THEN 'admin' ELSE '{owner_role}' END,
               COALESCE(act.details, ''),
               '{{}}'::jsonb
        FROM {table} {alias}
        {joins}
        {LATEST_ADMIN_ACTION.format(table=table, alias=alias, actions=actions)}
        WHERE {where}
        ON CONFLICT DO NOTHING
        """
    )


def upgrade():
    op.drop_constraint(op.f("ck_users_status"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_status"), "users", "status IN ('active', 'suspended', 'banned', 'deleted')"
    )

    op.create_table(
        "trash_entries",
        sa.Column("id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=False),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("subtitle", sa.String(240), nullable=False),
        sa.Column("image", sa.Text(), nullable=False),
        sa.Column("deleted_by", sa.String(36), nullable=True),
        sa.Column("deleted_by_role", sa.String(10), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("previous", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "kind IN ('user', 'vendor', 'product', 'ad', 'review', 'message')", name="ck_trash_entries_kind"
        ),
        sa.CheckConstraint(
            "deleted_by_role IN ('admin', 'owner', 'system')", name="ck_trash_entries_deleted_by_role"
        ),
        sa.ForeignKeyConstraint(["deleted_by"], ["users.id"], name="fk_trash_entries_deleted_by_users"),
        sa.PrimaryKeyConstraint("id", name="pk_trash_entries"),
        sa.UniqueConstraint("kind", "target_id", name="uq_trash_entries_kind_target_id"),
    )
    op.create_index("ix_trash_entries_created_at", "trash_entries", ["created_at"])
    op.create_index("ix_trash_entries_kind_created_at", "trash_entries", ["kind", "created_at"])

    listing_actions = "'catalog.moderated', 'content.removed'"
    backfill(
        "product",
        "products",
        "p",
        listing_actions,
        "left(p.name, 240), left(s.name || ' · ' || s.city, 240), COALESCE(p.images ->> 0, '')",
        "p.status = 'archived'",
        joins="JOIN shops s ON s.id = p.shop_id",
    )
    backfill(
        "ad",
        "classifieds",
        "c",
        listing_actions,
        "left(c.title, 240), left(u.full_name || ' · ' || c.city, 240), COALESCE(c.images ->> 0, '')",
        "c.status = 'archived'",
        joins="JOIN users u ON u.id = c.seller_id",
    )
    backfill(
        "vendor",
        "shops",
        "s",
        "'store.delete', 'content.removed'",
        "left(s.name, 240), left(s.city, 240), COALESCE(s.data ->> 'logo', '')",
        "s.is_deleted",
        owner_role="system",
    )
    backfill(
        "review",
        "reviews",
        "r",
        "'content.removed'",
        "left(COALESCE(NULLIF(r.title, ''), r.body), 240), left(u.full_name || ' · ' || r.rating || '★', 240), ''",
        "r.hidden",
        joins="JOIN users u ON u.id = r.author_id",
        owner_role="system",
    )
    backfill(
        "message",
        "messages",
        "m",
        "'content.removed'",
        "left(m.body, 240), left(u.full_name, 240), ''",
        "m.hidden",
        joins="JOIN users u ON u.id = m.sender_id",
        owner_role="system",
    )

    op.execute(
        """
        UPDATE settings
        SET value = jsonb_set(
                value,
                '{permissions}',
                (
                    SELECT jsonb_object_agg(role, jsonb_build_object('manage_archive', role = 'super_admin') || perms)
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
                    SELECT jsonb_object_agg(role, perms - 'manage_archive')
                    FROM jsonb_each(value -> 'permissions') AS t(role, perms)
                )
            ),
            version = version + 1
        WHERE key = 'team'
          AND jsonb_typeof(value -> 'permissions') = 'object'
          AND value -> 'permissions' <> '{}'::jsonb
        """
    )
    op.drop_index("ix_trash_entries_kind_created_at", table_name="trash_entries")
    op.drop_index("ix_trash_entries_created_at", table_name="trash_entries")
    op.drop_table("trash_entries")
    # Deleted accounts become bans: the closest state the old constraint allows (still signed out).
    op.execute("UPDATE users SET status = 'banned' WHERE status = 'deleted'")
    op.drop_constraint(op.f("ck_users_status"), "users", type_="check")
    op.create_check_constraint(
        op.f("ck_users_status"), "users", "status IN ('active', 'suspended', 'banned')"
    )
