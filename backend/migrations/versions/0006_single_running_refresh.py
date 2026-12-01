"""enforce one queued or running knowledge refresh job

Revision ID: 0006_single_running_refresh
Revises: 0005_admin_refresh
Create Date: 2026-12-01
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_single_running_refresh"
down_revision: str | Sequence[str] | None = "0005_admin_refresh"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_knowledge_refresh_jobs_running")
    # Resolve jobs left behind by an older version before adding the partial unique index.
    op.execute(
        """
        WITH ranked AS (
            SELECT id, row_number() OVER (ORDER BY id DESC) AS position
            FROM knowledge_refresh_jobs
            WHERE status IN ('queued', 'running')
        )
        UPDATE knowledge_refresh_jobs AS jobs
        SET status = 'interrupted',
            stage = 'interrupted',
            error_code = 'superseded_by_migration',
            finished_at = now()
        FROM ranked
        WHERE jobs.id = ranked.id AND ranked.position > 1
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_knowledge_refresh_jobs_running "
        "ON knowledge_refresh_jobs ((status IN ('queued', 'running'))) "
        "WHERE status IN ('queued', 'running')"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_knowledge_refresh_jobs_running")
