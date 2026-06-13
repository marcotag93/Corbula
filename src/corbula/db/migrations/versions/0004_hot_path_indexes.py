"""add hot-path indexes on folder_items and virtual_folders

Revision ID: 0004_hot_path_indexes
Revises: 0003_folder_color
Create Date: 2026-06-08 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_hot_path_indexes"
down_revision: str | Sequence[str] | None = "0003_folder_color"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_virtual_folders_parent_id", "virtual_folders", ["parent_id"])
    op.create_index("ix_folder_items_folder_id", "folder_items", ["folder_id"])
    op.create_index("ix_folder_items_chat_message", "folder_items", ["chat_id", "message_id"])


def downgrade() -> None:
    op.drop_index("ix_folder_items_chat_message", table_name="folder_items")
    op.drop_index("ix_folder_items_folder_id", table_name="folder_items")
    op.drop_index("ix_virtual_folders_parent_id", table_name="virtual_folders")
