"""Auto-join diverging ring migration heads.

Revision ID: 5c9ad976472c
Revises: 3fd1939f09ed, acd81eabe997
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "5c9ad976472c"
down_revision: str | Sequence[str] | None = ("3fd1939f09ed", "acd81eabe997")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
