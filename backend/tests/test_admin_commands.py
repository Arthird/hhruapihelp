from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.db.models import KnowledgeRefreshJob, ProcessedUpdate
from backend.app.orchestrator.service import UpdateService


@dataclass
class FakeKnowledgeSync:
    started: bool = True
    job_id: int = 42

    async def start(
        self,
        *,
        trigger: str,
        actor_max_user_id: int | None = None,
        **_: Any,
    ) -> tuple[bool, int]:
        return self.started, self.job_id

    async def start_with_status(
        self,
        *,
        trigger: str,
        actor_max_user_id: int | None = None,
        **_: Any,
    ) -> tuple[bool, KnowledgeRefreshJob]:
        return self.started, KnowledgeRefreshJob(
            id=self.job_id,
            trigger=trigger,
            actor_max_user_id=actor_max_user_id,
            status="running" if not self.started else "queued",
            stage="queued",
            attempt=1,
        )


@pytest.fixture
def settings() -> Settings:
    return Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "DATABASE_URL": "postgresql+asyncpg://db",
            "ADMIN_ID": "20",
        }
    )


def payload(text: str, *, user_id: int = 20, message_id: str = "mid-admin") -> dict[str, Any]:
    return {
        "update_type": "message_created",
        "update_timestamp": 1,
        "chat": {"id": 10, "type": "dialog", "title": None},
        "user": {"id": user_id, "first_name": "Admin", "is_bot": False},
        "message": {"id": message_id, "text": text, "timestamp": 1},
    }


@pytest.mark.asyncio
async def test_non_admin_cannot_run_sync(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    service = UpdateService(
        settings=settings, agent_factory=object(), knowledge_sync=FakeKnowledgeSync()
    )

    result = await service.process(
        db_session,
        update_key="message_created:1:mid-denied",
        payload=payload("/sync", user_id=99, message_id="mid-denied"),
    )

    assert result.reply is not None
    assert result.reply.text == "Недостаточно прав."
    count = await db_session.scalar(select(func.count()).select_from(ProcessedUpdate))
    assert count == 1


@pytest.mark.asyncio
async def test_admin_status_command_uses_max_user_id(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    service = UpdateService(settings=settings, agent_factory=object())

    result = await service.process(
        db_session,
        update_key="message_created:14:mid-admin-status",
        payload=payload("/am_i_admin", message_id="mid-admin-status"),
    )

    assert result.reply is not None
    assert result.reply.text == "True, id: 20"


@pytest.mark.asyncio
async def test_admin_can_start_sync(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    sync = FakeKnowledgeSync()
    service = UpdateService(settings=settings, agent_factory=object(), knowledge_sync=sync)

    started = await service.process(
        db_session,
        update_key="message_created:4:mid-sync",
        payload=payload("/sync", message_id="mid-sync"),
    )
    assert started.reply is not None
    assert "Обновление знаний запущено" in started.reply.text


@pytest.mark.asyncio
async def test_unknown_admin_commands_are_not_available(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    service = UpdateService(settings=settings, agent_factory=object())

    for index, command in enumerate(("/unknown_admin_command", "/legacy_command 33")):
        result = await service.process(
            db_session,
            update_key=f"message_created:2{index}:mid-retired-admin",
            payload=payload(command, message_id=f"mid-retired-admin-{index}"),
        )

        assert result.reply is not None
        assert result.reply.text == "Неизвестная команда. Доступны /start, /help и /clear."


@pytest.mark.asyncio
async def test_sync_status_reports_latest_job(db_session: AsyncSession, settings: Settings) -> None:
    db_session.add(
        KnowledgeRefreshJob(
            trigger="command",
            status="succeeded",
            stage="activated",
            attempt=1,
            yaml_sha256="a" * 64,
            markdown_sha256="b" * 64,
        )
    )
    await db_session.flush()
    service = UpdateService(settings=settings, agent_factory=object())

    result = await service.process(
        db_session,
        update_key="message_created:5:mid-status",
        payload=payload("/sync_status", message_id="mid-status"),
    )

    assert result.reply is not None
    assert "Статус: succeeded" in result.reply.text
    assert "activation" not in result.reply.text


@pytest.mark.asyncio
async def test_non_admin_cannot_run_admin_commands(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    service = UpdateService(settings=settings, agent_factory=object())

    sync = await service.process(
        db_session,
        update_key="message_created:11:mid-denied-sync",
        payload=payload("/sync", user_id=99, message_id="mid-denied-sync"),
    )
    status = await service.process(
        db_session,
        update_key="message_created:12:mid-denied-status",
        payload=payload("/sync_status", user_id=99, message_id="mid-denied-status"),
    )

    assert sync.reply is not None and sync.reply.text == "Недостаточно прав."
    assert status.reply is not None and status.reply.text == "Недостаточно прав."


@pytest.mark.asyncio
async def test_sync_reports_current_status_on_repeated_request(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    service = UpdateService(
        settings=settings,
        agent_factory=object(),
        knowledge_sync=FakeKnowledgeSync(started=False, job_id=7),
    )

    result = await service.process(
        db_session,
        update_key="message_created:13:mid-sync-running",
        payload=payload("/sync", message_id="mid-sync-running"),
    )

    assert result.reply is not None
    assert "уже выполняется" in result.reply.text
    assert "запущено" not in result.reply.text


@pytest.mark.asyncio
async def test_parallel_sync_updates_create_one_job(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    first = await repo.create_knowledge_refresh_job(
        db_session,
        trigger="command",
        actor_max_user_id=20,
    )
    await db_session.commit()
    second = await repo.create_knowledge_refresh_job(
        db_session,
        trigger="command",
        actor_max_user_id=20,
    )
    await db_session.commit()

    assert first[1] is True
    assert second[1] is False
    assert first[0].id == second[0].id
    job_count = await db_session.scalar(
        select(func.count())
        .select_from(KnowledgeRefreshJob)
        .where(KnowledgeRefreshJob.status.in_(["queued", "running"]))
    )
    assert job_count == 1
