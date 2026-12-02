"""add processing lease and llm run idempotency

Revision ID: 0007_update_processing_lease
Revises: 0006_single_running_refresh
Create Date: 2026-12-02
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_update_processing_lease"
down_revision: str | Sequence[str] | None = "0006_single_running_refresh"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "processed_updates",
        sa.Column("processing_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "processed_updates",
        sa.Column("processing_completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "processed_updates",
        sa.Column(
            "processing_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.add_column(
        "processed_updates",
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("processed_updates", sa.Column("queue_wait_ms", sa.Integer(), nullable=True))
    op.add_column("processed_updates", sa.Column("generation_ms", sa.Integer(), nullable=True))
    op.add_column("llm_runs", sa.Column("pipeline_latency_ms", sa.Integer(), nullable=True))
    op.add_column("llm_runs", sa.Column("queue_wait_ms", sa.Integer(), nullable=True))
    # Legacy rows could have stuck forever in processing without a lease.
    op.create_index(
        "ix_processed_updates_processing_lease",
        "processed_updates",
        ["status", "lease_expires_at"],
    )
    op.create_index(
        "uq_messages_update_key",
        "messages",
        ["update_key"],
        unique=True,
        postgresql_where=sa.text("update_key IS NOT NULL"),
    )
    op.create_index(
        "uq_llm_runs_update_key",
        "llm_runs",
        ["update_key"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_llm_runs_update_key", table_name="llm_runs")
    op.drop_column("llm_runs", "queue_wait_ms")
    op.drop_column("llm_runs", "pipeline_latency_ms")
    op.drop_index("uq_messages_update_key", table_name="messages")
    op.drop_index(
        "ix_processed_updates_processing_lease",
        table_name="processed_updates",
    )
    op.drop_column("processed_updates", "generation_ms")
    op.drop_column("processed_updates", "queue_wait_ms")
    op.drop_column("processed_updates", "lease_expires_at")
    op.drop_column("processed_updates", "processing_completed_at")
    op.drop_column("processed_updates", "processing_attempts")
    op.drop_column("processed_updates", "processing_started_at")
