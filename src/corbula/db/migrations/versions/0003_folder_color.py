"""add color to virtual_folders

Revision ID: 0003_folder_color
Revises: 0002_folder_upload_channel
Create Date: 2026-06-06 00:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_folder_color"
down_revision: str | Sequence[str] | None = "0002_folder_upload_channel"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "virtual_folders",
        sa.Column("color", sa.String(length=16), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("virtual_folders", "color")
