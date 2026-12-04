"""Join the published ring head with the mobile-push and A2UI merges after 2f98.

Revision ID: da2703a7410f
Revises: f58d127e15bf, 25082a793c5d, cced46c493e7
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "da2703a7410f"
down_revision: str | Sequence[str] | None = ("f58d127e15bf", "25082a793c5d", "cced46c493e7")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
