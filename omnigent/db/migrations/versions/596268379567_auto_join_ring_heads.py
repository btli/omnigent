"""Auto-join diverging ring migration heads.

Revision ID: 596268379567
Revises: 447a2931dd52, 5c9ad976472c, a91eb3f04160
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "596268379567"
down_revision: str | Sequence[str] | None = ("447a2931dd52", "5c9ad976472c", "a91eb3f04160")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
