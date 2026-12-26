"""cross-machine sync: folder uid, hlc stamps, sync_ops + sync_tombstones

Revision ID: 0005_sync_wal
Revises: 0004_hot_path_indexes
Create Date: 2026-06-13 00:00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_sync_wal"
down_revision: str | Sequence[str] | None = "0004_hot_path_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("virtual_folders", sa.Column("uid", sa.String(length=32), nullable=True))
    op.add_column("virtual_folders", sa.Column("last_hlc", sa.String(length=40), nullable=True))
    op.add_column("folder_items", sa.Column("last_hlc", sa.String(length=40), nullable=True))

    # Backfill a distinct uid for every pre-existing folder.
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id FROM virtual_folders WHERE uid IS NULL")).fetchall()
    for (folder_id,) in rows:
        bind.execute(
            sa.text("UPDATE virtual_folders SET uid = :uid WHERE id = :id"),
            {"uid": uuid.uuid4().hex, "id": folder_id},
        )
    op.create_index("ix_virtual_folders_uid", "virtual_folders", ["uid"], unique=True)

    op.create_table(
        "sync_ops",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("op_id", sa.String(length=32), nullable=False),
        sa.Column("hlc", sa.String(length=40), nullable=False),
        sa.Column("op_type", sa.String(length=32), nullable=False),
        sa.Column("payload", sa.String(length=4096), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_sync_ops_op_id", "sync_ops", ["op_id"], unique=True)
    op.create_index("ix_sync_ops_hlc", "sync_ops", ["hlc"])

    op.create_table(
        "sync_tombstones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("ref", sa.String(length=128), nullable=False),
        sa.Column("hlc", sa.String(length=40), nullable=False),
        sa.UniqueConstraint("kind", "ref", name="uq_tombstone_kind_ref"),
    )
    op.create_index("ix_sync_tombstones_ref", "sync_tombstones", ["ref"])


def downgrade() -> None:
    op.drop_index("ix_sync_tombstones_ref", table_name="sync_tombstones")
    op.drop_table("sync_tombstones")
    op.drop_index("ix_sync_ops_hlc", table_name="sync_ops")
    op.drop_index("ix_sync_ops_op_id", table_name="sync_ops")
    op.drop_table("sync_ops")
    op.drop_index("ix_virtual_folders_uid", table_name="virtual_folders")
    op.drop_column("folder_items", "last_hlc")
    op.drop_column("virtual_folders", "last_hlc")
    op.drop_column("virtual_folders", "uid")
