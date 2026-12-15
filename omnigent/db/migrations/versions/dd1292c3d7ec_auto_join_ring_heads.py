"""Auto-join diverging ring migration heads.

Revision ID: dd1292c3d7ec
Revises: 0ab296caef0f, a4d1b94309e7
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "dd1292c3d7ec"
down_revision: str | Sequence[str] | None = ("0ab296caef0f", "a4d1b94309e7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
