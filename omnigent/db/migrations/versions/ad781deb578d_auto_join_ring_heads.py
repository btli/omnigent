"""Auto-join diverging ring migration heads.

Revision ID: ad781deb578d
Revises: ab2727c90d5c, b12ce0b8323f, c7b13f13d482
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "ad781deb578d"
down_revision: str | Sequence[str] | None = ("ab2727c90d5c", "b12ce0b8323f", "c7b13f13d482")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
