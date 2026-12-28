"""Auto-join diverging ring migration heads.

Revision ID: 7ec131ba0ab9
Revises: 28eafbe861ff, 447a2931dd52
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "7ec131ba0ab9"
down_revision: str | Sequence[str] | None = ("28eafbe861ff", "447a2931dd52")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
