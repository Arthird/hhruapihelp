from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.db.models import Admin, KnowledgeRefreshJob
from backend.app.orchestrator.service import UpdateService


@dataclass
class FakeKnowledgeSync:
    started: bool = True
    job_id: int = 42

    async def start(
        self, *, trigger: str, actor_max_user_id: int | None = None
    ) -> tuple[bool, int]:
        return self.started, self.job_id


@pytest.fixture
def settings() -> Settings:
    return Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "DATABASE_URL": "postgresql+asyncpg://db",
            "MAX_ADMIN_USER_IDS": "20",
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


@pytest.mark.asyncio
async def test_admin_can_add_remove_and_start_sync(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    sync = FakeKnowledgeSync()
    service = UpdateService(settings=settings, agent_factory=object(), knowledge_sync=sync)

    added = await service.process(
        db_session,
        update_key="message_created:2:mid-add",
        payload=payload("/admin_add 33", message_id="mid-add"),
    )
    assert added.reply is not None
    assert "добавлен" in added.reply.text
    assert await repo.is_admin(db_session, 33)

    removed = await service.process(
        db_session,
        update_key="message_created:3:mid-remove",
        payload=payload("/admin_remove 33", message_id="mid-remove"),
    )
    assert removed.reply is not None
    assert "удалён" in removed.reply.text
    assert not await repo.is_admin(db_session, 33)

    started = await service.process(
        db_session,
        update_key="message_created:4:mid-sync",
        payload=payload("/sync", message_id="mid-sync"),
    )
    assert started.reply is not None
    assert "Обновление знаний запущено" in started.reply.text


@pytest.mark.asyncio
async def test_bootstrap_admin_cannot_be_removed(
    db_session: AsyncSession, settings: Settings
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    await repo.add_admin(db_session, max_user_id=33, created_by_max_user_id=20)

    with pytest.raises(ValueError, match="Bootstrap"):
        await repo.remove_admin(db_session, max_user_id=20)


@pytest.mark.asyncio
async def test_sync_status_reports_latest_job(db_session: AsyncSession, settings: Settings) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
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
    admins = list((await db_session.scalars(select(Admin.max_user_id))).all())
    assert admins == [20]


@pytest.mark.asyncio
async def test_bootstrap_refresh_is_idempotent(
    db_session: AsyncSession, settings: Settings
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    admins = list((await db_session.scalars(select(Admin.max_user_id))).all())
    assert admins == [20]


@pytest.mark.asyncio
async def test_admin_add_validates_identifier(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    service = UpdateService(settings=settings, agent_factory=object())

    result = await service.process(
        db_session,
        update_key="message_created:6:mid-invalid",
        payload=payload("/admin_add not-an-id", message_id="mid-invalid"),
    )

    assert result.reply is not None
    assert "целым положительным" in result.reply.text
