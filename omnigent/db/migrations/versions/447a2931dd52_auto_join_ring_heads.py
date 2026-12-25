"""Auto-join diverging ring migration heads.

Revision ID: 447a2931dd52
Revises: 3fd1939f09ed, bf191fb359a6
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "447a2931dd52"
down_revision: str | Sequence[str] | None = ("3fd1939f09ed", "bf191fb359a6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
