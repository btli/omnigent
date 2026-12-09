"""Join the published ring head with the mobile-push and A2UI merges after 6f11.

Revision ID: ccf7123b4515
Revises: da2703a7410f, aa4d30d1f26f, 2cf040a8b4fe
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "ccf7123b4515"
down_revision: str | Sequence[str] | None = ("da2703a7410f", "aa4d30d1f26f", "2cf040a8b4fe")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
