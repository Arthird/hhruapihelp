from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.db.models import KnowledgeVersion, LLMRun, Message, ProcessedUpdate
from backend.app.orchestrator.service import MAX_REPLY_CHARS, PreparedMessage, UpdateService
from backend.app.rag.agent import AgentResult


@dataclass
class FakeAgent:
    text: str = "Краткий ответ"
    sources: list[dict[str, object]] | None = None
    documentation_links: list[str] | None = None
    intent: str = "api_question"
    knowledge_version_id: int | None = 1
    started: asyncio.Event | None = None
    release: asyncio.Event | None = None
    error: Exception | None = None

    async def answer(self, *, question: str, history: list[Any]) -> Any:
        from backend.app.rag.agent import AgentResult

        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return AgentResult(
            text=self.text,
            sources=self.sources or [{"section": "get-vacancies", "endpoint": "GET /vacancies"}],
            documentation_links=self.documentation_links or [],
            prompt_version="test",
            latency_ms=5,
            intent=self.intent,
        )


class CountingFactory:
    def __init__(self, agent: FakeAgent) -> None:
        self.agent = agent
        self.calls = 0

    async def __call__(self) -> FakeAgent:
        self.calls += 1
        return self.agent


@pytest.fixture
def settings() -> Settings:
    return Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "DATABASE_URL": "postgresql+asyncpg://db",
            "MODEL_NAME": "test-model",
            "YANDEX_CLOUD_FOLDER": "folder",
            "YANDEX_CLOUD_API_KEY": "key",
            "MAX_ADMIN_USER_IDS": "20",
        }
    )


def make_payload(
    update_key: str = "message_created:1:mid-1",
    message_id: str = "mid-1",
) -> tuple[str, dict[str, Any]]:
    return (
        update_key,
        {
            "update_type": "message_created",
            "update_timestamp": 1,
            "chat": {"id": 10, "type": "dialog", "title": None},
            "user": {"id": 20, "first_name": "Иван", "is_bot": False},
            "message": {
                "id": message_id,
                "text": "Как получить вакансии?",
                "timestamp": 1,
            },
        },
    )


async def create_service(
    session: AsyncSession,
    settings: Settings,
    *,
    session_factory: Any | None = None,
) -> tuple[UpdateService, CountingFactory]:
    version = KnowledgeVersion(
        source_path="openapi.md",
        source_sha256="a" * 64,
        embedding_model="text-search-doc",
        embedding_dim=256,
        chunk_count=10,
        table_name="hh_docs_v1",
        status="active",
    )
    session.add(version)
    await session.flush()
    factory = CountingFactory(FakeAgent())
    return (
        UpdateService(
            settings=settings,
            agent_factory=factory,
            session_factory=session_factory,
        ),
        factory,
    )


@pytest_asyncio.fixture
async def service(
    db_session: AsyncSession, settings: Settings
) -> tuple[UpdateService, CountingFactory]:
    return await create_service(db_session, settings)


@pytest.mark.asyncio
async def test_duplicate_update_does_not_call_agent_twice(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    key, payload = make_payload()
    first = await update_service.process(db_session, update_key=key, payload=payload)
    await db_session.commit()
    second = await update_service.process(db_session, update_key=key, payload=payload)
    assert first.reply is not None
    assert second.reply is not None
    assert second.reply.text == first.reply.text
    assert factory.calls == 1
    count = await db_session.scalar(select(func.count()).select_from(Message))
    assert count == 2
    runs = await db_session.scalar(select(func.count()).select_from(LLMRun))
    assert runs == 1


@pytest.mark.asyncio
async def test_duplicate_update_replays_attachments(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    factory.agent.text = "Пример:\n```python\nprint('hello')\nprint('world')\n```"
    key, payload = make_payload("message_created:5:mid-5")

    first = await update_service.process(db_session, update_key=key, payload=payload)
    await db_session.commit()
    second = await update_service.process(db_session, update_key=key, payload=payload)

    assert first.reply is not None
    assert first.reply.attachments
    assert second.reply is not None
    assert second.reply.attachments == first.reply.attachments
    assert second.reply.text == first.reply.text
    assert factory.calls == 1


@pytest.mark.asyncio
async def test_delivered_duplicate_returns_no_reply(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    key, payload = make_payload("message_created:2:mid-2")
    await update_service.process(db_session, update_key=key, payload=payload)
    await db_session.commit()
    from backend.app.db.repositories import mark_update_delivered

    assert await mark_update_delivered(db_session, key) is True
    await db_session.commit()
    result = await update_service.process(db_session, update_key=key, payload=payload)
    assert result.reply is None
    assert result.already_delivered is True
    assert factory.calls == 1


@pytest.mark.asyncio
async def test_clear_creates_new_conversation_for_next_message(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, _ = service
    key, payload = make_payload("message_created:3:mid-3")
    await update_service.process(db_session, update_key=key, payload=payload)
    clear_payload = {
        **payload,
        "update_type": "dialog_cleared",
        "update_timestamp": 2,
        "message": None,
    }
    await update_service.process(db_session, update_key="dialog_cleared:2", payload=clear_payload)
    next_key, next_payload = make_payload("message_created:4:mid-4")
    result = await update_service.process(db_session, update_key=next_key, payload=next_payload)
    assert result.reply is not None
    from backend.app.db.models import Conversation

    active = await db_session.scalar(
        select(func.count()).select_from(Conversation).where(Conversation.status == "active")
    )
    assert active == 1


def test_format_for_max_removes_lists_and_moves_code_to_attachment() -> None:
    text = 'Параметры:\n- text — поиск\n1. page — страница\n```json\n{\n  "page": 0\n}\n```\n'
    formatted, attachments = UpdateService._format_for_max(text)
    assert "text — поиск" in formatted
    assert "page — страница" in formatted
    assert "- text" not in formatted
    assert "```" not in formatted
    assert "example-1.json" in formatted
    assert attachments[0]["filename"] == "example-1.json"
    assert attachments[0]["content"] == '{\n  "page": 0\n}'
    assert "Источник" not in formatted


def test_format_for_max_truncates_long_reply() -> None:
    formatted, _ = UpdateService._format_for_max("x" * (MAX_REPLY_CHARS + 100))

    assert len(formatted) == MAX_REPLY_CHARS
    assert formatted.endswith("…")


def test_format_for_max_preserves_documentation_footer_when_truncating() -> None:
    url = (
        "https://api.hh.ru/openapi/redoc#tag/Adresa-rabotodatelya/operation/get-employer-addresses"
    )

    formatted, _ = UpdateService._format_for_max(
        "x" * (MAX_REPLY_CHARS + 100),
        documentation_links=[url],
    )

    assert len(formatted) <= MAX_REPLY_CHARS
    assert formatted.endswith(f"Документация: {url}")
    assert "…" in formatted


def test_format_for_max_enforces_total_limit_with_footer() -> None:
    url = "https://api.hh.ru/openapi/redoc#tag/A/operation/" + "x" * 80
    text = "x" * (MAX_REPLY_CHARS // 2)

    formatted, _ = UpdateService._format_for_max(text, documentation_links=[url])

    assert len(formatted) <= MAX_REPLY_CHARS
    assert formatted.endswith(f"Документация: {url}")


def test_documentation_links_are_deduplicated_and_capped() -> None:
    links = [
        "https://api.hh.ru/openapi/redoc#tag/A/operation/one",
        "https://api.hh.ru/openapi/redoc#tag/A/operation/one",
        "https://api.hh.ru/openapi/redoc#tag/B/operation/two",
        "https://api.hh.ru/openapi/redoc#tag/C/operation/three",
        "https://api.hh.ru/openapi/redoc#tag/D/operation/four",
        "https://example.com/not-allowed",
    ]

    assert UpdateService._documentation_links(links, include_fallback=True) == [
        "https://api.hh.ru/openapi/redoc#tag/A/operation/one",
        "https://api.hh.ru/openapi/redoc#tag/B/operation/two",
        "https://api.hh.ru/openapi/redoc#tag/C/operation/three",
    ]


def test_documentation_links_fallback_only_for_api_questions() -> None:
    assert UpdateService._documentation_links([], include_fallback=True) == [
        "https://api.hh.ru/openapi/redoc"
    ]
    assert UpdateService._documentation_links([], include_fallback=False) == []


@pytest.mark.asyncio
async def test_reply_omits_sources_but_llm_run_keeps_them(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, _ = service
    key, payload = make_payload("message_created:6:mid-6")

    result = await update_service.process(db_session, update_key=key, payload=payload)

    assert result.reply is not None
    assert "Источник" not in result.reply.text
    run = await db_session.scalar(select(LLMRun))
    assert run is not None
    assert run.retrieved_chunks[0]["section"] == "get-vacancies"


@pytest.mark.asyncio
async def test_slow_llm_releases_database_transaction(
    db_session_factory: Any,
    settings: Settings,
) -> None:
    primary_session = db_session_factory()
    try:
        update_service, factory = await create_service(
            primary_session,
            settings,
            session_factory=db_session_factory,
        )
        await primary_session.commit()
        factory.agent.started = asyncio.Event()
        factory.agent.release = asyncio.Event()
        key, payload = make_payload("message_created:20:mid-slow")
        second_key, second_payload = make_payload(
            "message_created:22:mid-concurrent", message_id="mid-concurrent"
        )

        class SequentialAgent:
            def __init__(self) -> None:
                self.calls = 0
                self.second_started = asyncio.Event()
                self._first_blocked = True

            async def answer(self, *, question: str, history: list[Any]) -> Any:
                self.calls += 1
                if self.calls == 1:
                    factory.agent.started.set()
                    if self._first_blocked:
                        self._first_blocked = False
                        await factory.agent.release.wait()
                elif self.calls > 1:
                    self.second_started.set()
                return AgentResult(
                    text=f"Ответ {self.calls}",
                    sources=[],
                    documentation_links=[],
                    prompt_version="test",
                    latency_ms=5,
                    intent="api_question",
                )

        sequential = SequentialAgent()

        async def agent_factory() -> Any:
            return sequential

        update_service._agent_factory = agent_factory

        first_task = asyncio.create_task(
            update_service.process(primary_session, update_key=key, payload=payload)
        )
        await asyncio.wait_for(factory.agent.started.wait(), timeout=2)
        await asyncio.sleep(0)

        async with db_session_factory() as second_session:
            inbound = await second_session.scalar(
                select(Message).where(Message.update_key == key, Message.direction == "inbound")
            )
            assert inbound is not None
            update_row = await second_session.scalar(
                select(ProcessedUpdate).where(ProcessedUpdate.update_key == key)
            )
            assert update_row is not None
            assert update_row.status == "processing"

        factory.agent.release.set()
        result = await asyncio.wait_for(first_task, timeout=2)
        assert result.reply is not None
        assert primary_session.is_active

        async with db_session_factory() as third_session:
            second_result = await update_service.process(
                third_session, update_key=second_key, payload=second_payload
            )
            await third_session.commit()
        assert second_result.reply is not None
        assert result.status == "replied"
    finally:
        if primary_session.is_active:
            await primary_session.close()


@pytest.mark.asyncio
async def test_replay_reports_processing_status(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, _ = service
    await repo.reserve_update(
        db_session,
        update_key="message_created:30:mid-pending",
        update_type="message_created",
        update_timestamp=30,
        lease_seconds=60,
        max_attempts=3,
    )
    await db_session.commit()

    result = await update_service.status(db_session, "message_created:30:mid-pending")

    assert result.reply is None
    assert result.status == "processing"
    assert result.retry_after_seconds is not None


@pytest.mark.asyncio
async def test_lost_lease_releases_saved_error_result(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, _ = service
    prepared = PreparedMessage(
        update_key="message_created:33:mid-lost",
        processed_update_id=10_000_000,
        update_attempt=1,
        conversation_id=1,
        chat_db_id=1,
        inbound_message_id=1,
        question="question",
        history=[],
    )
    generated = update_service._generation_error_reply("TimeoutError")

    result = await update_service._finalize_message(
        db_session,
        prepared=prepared,
        generated=generated,
    )
    assert result.reply is None
    assert result.status == "failed"


@pytest.mark.asyncio
async def test_finalization_failure_releases_owned_lease(
    db_session_factory: Any,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with db_session_factory() as session:
        update_service, _ = await create_service(
            session,
            settings,
            session_factory=db_session_factory,
        )
        await session.commit()

    key, payload = make_payload("message_created:34:mid-release", message_id="mid-release")

    async def fail_finalize(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("finalization failed")

    update_service._finalize_message = fail_finalize  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="finalization failed"):
        await update_service.process_with_sessions(
            session_factory=db_session_factory,
            update_key=key,
            payload=payload,
        )

    async with db_session_factory() as session:
        row = await repo.get_update(session, key)
    assert row is not None
    assert row.status == "queued"
    assert row.error_code == "finalization_failed"


@pytest.mark.asyncio
async def test_status_of_unknown_update_is_explicit(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, _ = service

    result = await update_service.status(db_session, "message_created:999:missing")

    assert result.reply is None
    assert result.status == "unknown"


@pytest.mark.asyncio
async def test_expired_processing_update_can_be_reclaimed(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    key, payload = make_payload("message_created:31:mid-expired", message_id="mid-expired")
    reserved = await repo.reserve_update(
        db_session,
        update_key=key,
        update_type="message_created",
        update_timestamp=31,
        lease_seconds=60,
        max_attempts=3,
    )
    assert reserved is not None
    reserved.lease_expires_at = repo.utcnow()
    await db_session.commit()

    result = await update_service.process(db_session, update_key=key, payload=payload)
    await db_session.commit()

    assert result.reply is not None
    assert factory.calls == 1
    row = await repo.get_update(db_session, key)
    assert row is not None
    assert row.status == "replied"
    assert row.processing_attempts == 2


@pytest.mark.asyncio
async def test_processed_update_attempt_limit_prevents_endless_retry(
    db_session: AsyncSession,
) -> None:
    update_key = "message_created:32:mid-exhausted"
    reserved = await repo.reserve_update(
        db_session,
        update_key=update_key,
        update_type="message_created",
        update_timestamp=32,
        lease_seconds=60,
        max_attempts=1,
    )
    assert reserved is not None
    reserved.status = "queued"
    await db_session.commit()

    reclaimed = await repo.reserve_update(
        db_session,
        update_key=update_key,
        update_type="message_created",
        update_timestamp=32,
        lease_seconds=60,
        max_attempts=1,
    )

    assert reclaimed is None


@pytest.mark.asyncio
async def test_legacy_processing_row_without_lease_is_recovered(
    db_session: AsyncSession,
) -> None:
    row = repo.ProcessedUpdate(
        update_key="message_created:35:mid-legacy",
        update_type="message_created",
        update_timestamp=35,
        status="processing",
        lease_expires_at=None,
    )
    db_session.add(row)
    await db_session.commit()

    recovered = await repo.recover_legacy_processing_updates(db_session)
    await db_session.commit()

    assert recovered == [row.id]
    assert row.status == "queued"
    assert row.error_code == "migration_recovered"


@pytest.mark.asyncio
async def test_llm_error_is_saved_once(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    factory.agent.error = RuntimeError("provider failed")
    key, payload = make_payload("message_created:21:mid-error")

    result = await update_service.process(db_session, update_key=key, payload=payload)
    await db_session.commit()
    replay = await update_service.process(db_session, update_key=key, payload=payload)

    assert result.reply is not None
    assert "Не удалось получить ответ" in result.reply.text
    assert replay.reply is not None
    assert replay.reply.text == result.reply.text
    assert factory.calls == 1
    runs = list((await db_session.scalars(select(LLMRun))).all())
    assert len(runs) == 1
    assert runs[0].status == "error"


@pytest.mark.asyncio
async def test_reply_appends_documentation_links_and_replays_them(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    url = (
        "https://api.hh.ru/openapi/redoc#tag/Adresa-rabotodatelya/operation/get-employer-addresses"
    )
    factory.agent.documentation_links = [url]
    key, payload = make_payload("message_created:7:mid-7")

    first = await update_service.process(db_session, update_key=key, payload=payload)
    await db_session.commit()
    second = await update_service.process(db_session, update_key=key, payload=payload)

    assert first.reply is not None
    assert first.reply.text.endswith(f"Документация: {url}")
    assert second.reply is not None
    assert second.reply.text == first.reply.text


@pytest.mark.asyncio
async def test_history_reply_does_not_get_documentation_fallback(
    db_session: AsyncSession,
    service: tuple[UpdateService, CountingFactory],
) -> None:
    update_service, factory = service
    factory.agent.intent = "history_question"
    key, payload = make_payload("message_created:8:mid-8")

    result = await update_service.process(db_session, update_key=key, payload=payload)

    assert result.reply is not None
    assert "Документация:" not in result.reply.text
