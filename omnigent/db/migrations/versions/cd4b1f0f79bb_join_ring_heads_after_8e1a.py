"""Join the published ring head with the mobile-push merge after 8e1a.

Revision ID: cd4b1f0f79bb
Revises: 9fa1f284ce0f, f0048e6acd11
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "cd4b1f0f79bb"
down_revision: str | Sequence[str] | None = ("9fa1f284ce0f", "f0048e6acd11")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
