"""Auto-join diverging ring migration heads.

Revision ID: acd81eabe997
Revises: 78f3bd86b684, bf191fb359a6, dd1292c3d7ec
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "acd81eabe997"
down_revision: str | Sequence[str] | None = ("78f3bd86b684", "bf191fb359a6", "dd1292c3d7ec")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
