"""add administrators and knowledge refresh jobs

Revision ID: 0005_admin_refresh
Revises: 0004_reindex_versions
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_admin_refresh"
down_revision: str | Sequence[str] | None = "0004_reindex_versions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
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
    op.add_column(
        "knowledge_versions",
        sa.Column("source_yaml_sha256", sa.String(length=64), nullable=True),
    )
    op.create_table(
        "knowledge_refresh_jobs",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("stage", sa.String(length=32), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("actor_max_user_id", sa.BigInteger(), nullable=True),
        sa.Column("yaml_sha256", sa.String(length=64), nullable=True),
        sa.Column("markdown_sha256", sa.String(length=64), nullable=True),
        sa.Column("previous_version_id", sa.BigInteger(), nullable=True),
        sa.Column("new_version_id", sa.BigInteger(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["new_version_id"],
            ["knowledge_versions.id"],
        ),
        sa.ForeignKeyConstraint(
            ["previous_version_id"],
            ["knowledge_versions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_knowledge_refresh_jobs_started",
        "knowledge_refresh_jobs",
        ["started_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_knowledge_refresh_jobs_started",
        table_name="knowledge_refresh_jobs",
    )
    op.drop_table("knowledge_refresh_jobs")
    op.drop_column("knowledge_versions", "source_yaml_sha256")
    op.drop_table("admins")
