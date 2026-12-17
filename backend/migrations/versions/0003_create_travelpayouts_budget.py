"""create travelpayouts_request_log and travelpayouts_pause (shared budget)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-17
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "travelpayouts_request_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_travelpayouts_request_log")),
    )
    op.create_index(
        "ix_travelpayouts_request_log_requested_at",
        "travelpayouts_request_log",
        ["requested_at"],
        unique=False,
    )
    op.create_table(
        "travelpayouts_pause",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("paused_until", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_travelpayouts_pause_single_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_travelpayouts_pause")),
    )


def downgrade() -> None:
    op.drop_table("travelpayouts_pause")
    op.drop_index(
        "ix_travelpayouts_request_log_requested_at", table_name="travelpayouts_request_log"
    )
    op.drop_table("travelpayouts_request_log")
