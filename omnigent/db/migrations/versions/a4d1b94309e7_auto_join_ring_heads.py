"""Auto-join diverging ring migration heads.

Revision ID: a4d1b94309e7
Revises: 86ce67d5f7f9, 9254997efc33, 9674eccf80b9, b3997f976f04
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "a4d1b94309e7"
down_revision: str | Sequence[str] | None = ("86ce67d5f7f9", "9254997efc33", "9674eccf80b9", "b3997f976f04")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
