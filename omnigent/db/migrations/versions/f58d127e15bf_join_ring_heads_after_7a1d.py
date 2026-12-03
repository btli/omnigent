"""Join the published ring head with the mobile-push merge after 7a1d and the A2UI tables.

Revision ID: f58d127e15bf
Revises: 8cef4470c797, e1a163443a5e, a21c0e5f7a02
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "f58d127e15bf"
down_revision: str | Sequence[str] | None = ("8cef4470c797", "e1a163443a5e", "a21c0e5f7a02")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
