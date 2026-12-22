"""create travelpayouts_graphql_request_log and travelpayouts_graphql_pause

The request budget of Travelpayouts GraphQL (48 requests in any 60 s, project decision;
``app.modules.flights.graphql_budget``). Separate from the ``month-matrix``
tables of 0003 and the Partner Links tables of 0004/0005: nothing of theirs is touched.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-21
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "travelpayouts_graphql_request_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_travelpayouts_graphql_request_log")),
    )
    op.create_index(
        "ix_travelpayouts_graphql_request_log_requested_at",
        "travelpayouts_graphql_request_log",
        ["requested_at"],
        unique=False,
    )
    # At most one row (id = 1); no row = no pause.
    op.create_table(
        "travelpayouts_graphql_pause",
        sa.Column("id", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("paused_until", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_travelpayouts_graphql_pause_single_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_travelpayouts_graphql_pause")),
    )


def downgrade() -> None:
    op.drop_table("travelpayouts_graphql_pause")
    op.drop_index(
        "ix_travelpayouts_graphql_request_log_requested_at",
        table_name="travelpayouts_graphql_request_log",
    )
    op.drop_table("travelpayouts_graphql_request_log")
