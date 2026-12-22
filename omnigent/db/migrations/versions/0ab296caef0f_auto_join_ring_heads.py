"""Auto-join diverging ring migration heads.

Revision ID: 0ab296caef0f
Revises: 4ba762d9ce13, 9254997efc33
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "0ab296caef0f"
down_revision: str | Sequence[str] | None = ("4ba762d9ce13", "9254997efc33")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
