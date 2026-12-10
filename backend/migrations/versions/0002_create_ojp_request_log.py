"""create ojp_request_log (shared OJP request budget)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ojp_request_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ojp_request_log")),
    )
    op.create_index(
        "ix_ojp_request_log_requested_at", "ojp_request_log", ["requested_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_ojp_request_log_requested_at", table_name="ojp_request_log")
    op.drop_table("ojp_request_log")
