"""add item_tags and smart_views tables for local tags and saved smart filters

Revision ID: 0007_tags_and_smart_views
Revises: 0006_folder_items_indexes
Create Date: 2026-12-25 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_tags_and_smart_views"
down_revision: str | Sequence[str] | None = "0006_folder_items_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "item_tags" not in existing:
        op.create_table(
            "item_tags",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("chat_id", sa.BigInteger(), nullable=False),
            sa.Column("message_id", sa.BigInteger(), nullable=False),
            sa.Column("tag", sa.String(length=64), nullable=False),
            sa.Column("last_hlc", sa.String(length=40), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("chat_id", "message_id", "tag", name="uq_item_tag"),
        )
        op.create_index("ix_item_tags_tag", "item_tags", ["tag"])
        op.create_index("ix_item_tags_chat_message", "item_tags", ["chat_id", "message_id"])

    if "smart_views" not in existing:
        op.create_table(
            "smart_views",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("uid", sa.String(length=32), nullable=False),
            sa.Column("name", sa.String(length=128), nullable=False),
            sa.Column("query", sa.String(length=256), nullable=False, server_default=""),
            sa.Column("kind", sa.String(length=32), nullable=True),
            sa.Column("min_size", sa.BigInteger(), nullable=True),
            sa.Column("max_size", sa.BigInteger(), nullable=True),
            sa.Column("tags_json", sa.String(length=1024), nullable=False, server_default="[]"),
            sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("color", sa.String(length=16), nullable=True),
            sa.Column("last_hlc", sa.String(length=40), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("uid", name="uq_smart_views_uid"),
        )
        op.create_index("ix_smart_views_uid", "smart_views", ["uid"], unique=True)


def downgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "smart_views" in existing:
        op.drop_index("ix_smart_views_uid", table_name="smart_views")
        op.drop_table("smart_views")
    if "item_tags" in existing:
        op.drop_index("ix_item_tags_chat_message", table_name="item_tags")
        op.drop_index("ix_item_tags_tag", table_name="item_tags")
        op.drop_table("item_tags")
