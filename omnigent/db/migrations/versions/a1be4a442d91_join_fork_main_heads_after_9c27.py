"""join fork main heads after 9c27

Joins fork main's ring head (7ec131ba0ab9) with upstream's
pending_elicitation_since migration (9c27d4e8b6a1) after syncing fork main
to upstream 6931015e.

Revision ID: a1be4a442d91
Revises: 7ec131ba0ab9, 9c27d4e8b6a1
Create Date: 2026-12-31 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "a1be4a442d91"
down_revision: str | Sequence[str] | None = ("7ec131ba0ab9", "9c27d4e8b6a1")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
