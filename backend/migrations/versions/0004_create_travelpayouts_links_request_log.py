"""create travelpayouts_links_request_log (Partner Links API budget)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "travelpayouts_links_request_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("marker", sa.BigInteger(), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_travelpayouts_links_request_log")),
    )
    op.create_index(
        "ix_travelpayouts_links_request_log_marker_requested_at",
        "travelpayouts_links_request_log",
        ["marker", "requested_at"],
        unique=False,
    )
    op.create_index(
        "ix_travelpayouts_links_request_log_requested_at",
        "travelpayouts_links_request_log",
        ["requested_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_travelpayouts_links_request_log_requested_at",
        table_name="travelpayouts_links_request_log",
    )
    op.drop_index(
        "ix_travelpayouts_links_request_log_marker_requested_at",
        table_name="travelpayouts_links_request_log",
    )
    op.drop_table("travelpayouts_links_request_log")
