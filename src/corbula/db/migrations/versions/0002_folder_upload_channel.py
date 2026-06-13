"""add upload_chat_id to virtual_folders

Revision ID: 0002_folder_upload_channel
Revises: 0001_initial
Create Date: 2026-05-31 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_folder_upload_channel"
down_revision: str | Sequence[str] | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "virtual_folders",
        sa.Column("upload_chat_id", sa.BigInteger, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("virtual_folders", "upload_chat_id")
