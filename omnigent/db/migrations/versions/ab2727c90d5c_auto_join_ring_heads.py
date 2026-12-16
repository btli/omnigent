"""Auto-join diverging ring migration heads.

Revision ID: ab2727c90d5c
Revises: 6006bab9f4a1, b06f7f99c355
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "ab2727c90d5c"
down_revision: str | Sequence[str] | None = ("6006bab9f4a1", "b06f7f99c355")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
