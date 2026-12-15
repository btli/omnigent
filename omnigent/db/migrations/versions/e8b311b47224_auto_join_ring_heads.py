"""Auto-join diverging ring migration heads.

Revision ID: e8b311b47224
Revises: 179eb1502911, 596268379567, a1be4a442d91
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "e8b311b47224"
down_revision: str | Sequence[str] | None = ("179eb1502911", "596268379567", "a1be4a442d91")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
