"""use only ADMIN_ID for administrator authorization

Revision ID: 0009_use_admin_id_only
Revises: 0008_add_user_admin_flag
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_use_admin_id_only"
down_revision: str | Sequence[str] | None = "0008_add_user_admin_flag"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("admins")
    op.drop_column("max_users", "is_admin")


def downgrade() -> None:
    op.add_column(
        "max_users",
        sa.Column(
            "is_admin",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    op.create_table(
        "admins",
        sa.Column("max_user_id", sa.BigInteger(), nullable=False),
        sa.Column("is_bootstrap", sa.Boolean(), nullable=False),
        sa.Column("created_by_max_user_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("max_user_id"),
    )
