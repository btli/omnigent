"""Join the ring head with the A2UI merges that staging shipped before the A2UI PRs closed.

Revision ID: bf191fb359a6
Revises: 0ab296caef0f, 9674eccf80b9
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "bf191fb359a6"
down_revision: str | Sequence[str] | None = ("0ab296caef0f", "9674eccf80b9")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
