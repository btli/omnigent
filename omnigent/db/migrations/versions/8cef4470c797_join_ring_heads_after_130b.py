"""Join the published ring head with the mobile-push merge after 130b.

Revision ID: 8cef4470c797
Revises: cd4b1f0f79bb, fc9018150b8c
"""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "8cef4470c797"
down_revision: str | Sequence[str] | None = ("cd4b1f0f79bb", "fc9018150b8c")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Join the migration branches without additional DDL."""


def downgrade() -> None:
    """Split the migration branches without additional DDL."""
