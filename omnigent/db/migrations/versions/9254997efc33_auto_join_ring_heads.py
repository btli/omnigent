"""Auto-join diverging ring migration heads.

Revision ID: 9254997efc33
Revises: ab2727c90d5c, c41f7a92d5b6
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "9254997efc33"
down_revision: str | Sequence[str] | None = ("ab2727c90d5c", "c41f7a92d5b6")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
