"""Join the published ring head with the mobile-push and A2UI merges after oe1a.

Revision ID: 6006bab9f4a1
Revises: ccf7123b4515, 8500743f84be, e6b8a88a4036
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "6006bab9f4a1"
down_revision: str | Sequence[str] | None = ("ccf7123b4515", "8500743f84be", "e6b8a88a4036")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
