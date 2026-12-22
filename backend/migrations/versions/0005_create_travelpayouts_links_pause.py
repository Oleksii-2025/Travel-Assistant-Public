"""create travelpayouts_links_pause (shared Partner Links pause after 429)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-18
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # One row per marker (no row = no pause); every statement selects one marker, so the
    # primary key is the only index.
    op.create_table(
        "travelpayouts_links_pause",
        sa.Column("marker", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("paused_until", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("marker > 0", name=op.f("ck_travelpayouts_links_pause_marker_positive")),
        sa.PrimaryKeyConstraint("marker", name=op.f("pk_travelpayouts_links_pause")),
    )


def downgrade() -> None:
    op.drop_table("travelpayouts_links_pause")
