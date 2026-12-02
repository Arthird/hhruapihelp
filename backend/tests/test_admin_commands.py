from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.db.models import Admin, KnowledgeRefreshJob, ProcessedUpdate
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
    count = await db_session.scalar(select(func.count()).select_from(ProcessedUpdate))
    assert count == 1


@pytest.mark.asyncio
async def test_admin_status_command_uses_max_user_id(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    service = UpdateService(settings=settings, agent_factory=object())

    result = await service.process(
        db_session,
        update_key="message_created:14:mid-admin-status",
        payload=payload("/am_i_admin", message_id="mid-admin-status"),
    )

    assert result.reply is not None
    assert result.reply.text == "True, id: 20"


@pytest.mark.asyncio
async def test_update_knowledge_is_available_only_to_admin(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    service = UpdateService(settings=settings, agent_factory=object())

    admin_result = await service.process(
        db_session,
        update_key="message_created:15:mid-update-admin",
        payload=payload("/update_knowledge", message_id="mid-update-admin"),
    )
    user_result = await service.process(
        db_session,
        update_key="message_created:16:mid-update-user",
        payload=payload("/update_knowledge", user_id=99, message_id="mid-update-user"),
    )

    assert admin_result.reply is not None
    assert admin_result.reply.text == "Этой ф-ии пока нет :/"
    assert user_result.reply is not None
    assert user_result.reply.text == "Неизвестная команда. Доступны /start, /help и /clear."


@pytest.mark.asyncio
async def test_admin_id_is_promoted_on_first_contact(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    admin_settings = settings.model_copy(update={"admin_id": 99})
    service = UpdateService(settings=admin_settings, agent_factory=object())

    result = await service.process(
        db_session,
        update_key="message_created:17:mid-configured-admin",
        payload=payload("/am_i_admin", user_id=99, message_id="mid-configured-admin"),
    )

    assert result.reply is not None
    assert result.reply.text == "True, id: 99"
    assert await repo.is_admin(db_session, 99)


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


@pytest.mark.asyncio
async def test_redelivered_admin_add_runs_once(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    service = UpdateService(settings=settings, agent_factory=object())
    key = "message_created:10:mid-admin-add"
    update = payload("/admin_add 45", message_id="mid-admin-add")

    first = await service.process(db_session, update_key=key, payload=update)
    await db_session.commit()
    second = await service.process(db_session, update_key=key, payload=update)

    assert first.reply is not None
    assert second.reply is not None
    assert second.reply.text == first.reply.text
    admins = list((await db_session.scalars(select(Admin.max_user_id))).all())
    assert admins == [20, 45]


@pytest.mark.asyncio
async def test_non_admin_cannot_add_or_remove(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
    service = UpdateService(settings=settings, agent_factory=object())

    added = await service.process(
        db_session,
        update_key="message_created:11:mid-denied-add",
        payload=payload("/admin_add 45", user_id=99, message_id="mid-denied-add"),
    )
    await db_session.commit()
    removed = await service.process(
        db_session,
        update_key="message_created:12:mid-denied-remove",
        payload=payload("/admin_remove 20", user_id=99, message_id="mid-denied-remove"),
    )

    assert added.reply is not None and added.reply.text == "Недостаточно прав."
    assert removed.reply is not None and removed.reply.text == "Недостаточно прав."
    admins = list((await db_session.scalars(select(Admin.max_user_id))).all())
    assert admins == [20]


@pytest.mark.asyncio
async def test_sync_reports_current_status_on_repeated_request(
    db_session: AsyncSession,
    settings: Settings,
) -> None:
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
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
    await repo.bootstrap_admins(db_session, settings.bootstrap_admin_max_user_ids)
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
