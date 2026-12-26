"""replace redundant folder_items indexes with (folder_id, added_at, id)

Revision ID: 0006_folder_items_indexes
Revises: 0005_sync_wal
Create Date: 2026-12-24 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_folder_items_indexes"
down_revision: str | Sequence[str] | None = "0005_sync_wal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DROPPED_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_folder_items_folder_id", ["folder_id"]),
    ("ix_folder_items_chat_id", ["chat_id"]),
    ("ix_folder_items_message_id", ["message_id"]),
)


def upgrade() -> None:
    present = {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes("folder_items")}
    if "ix_folder_items_folder_added" not in present:
        op.create_index(
            "ix_folder_items_folder_added",
            "folder_items",
            ["folder_id", "added_at", "id"],
        )
    for name, _cols in _DROPPED_INDEXES:
        if name in present:
            op.drop_index(name, table_name="folder_items")


def downgrade() -> None:
    present = {ix["name"] for ix in sa.inspect(op.get_bind()).get_indexes("folder_items")}
    for name, cols in _DROPPED_INDEXES:
        if name not in present:
            op.create_index(name, "folder_items", cols)
    if "ix_folder_items_folder_added" in present:
        op.drop_index("ix_folder_items_folder_added", table_name="folder_items")
