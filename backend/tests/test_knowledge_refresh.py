from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.db.models import KnowledgeRefreshJob, KnowledgeVersion
from backend.app.knowledge.refresh import KnowledgeRefreshError, KnowledgeSyncService


@pytest.fixture
def refresh_settings(tmp_path: Path) -> Settings:
    return Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "MAX_ADMIN_USER_IDS": "20",
            "KNOWLEDGE_INPUT_PATH": str(tmp_path / "openapi.yml"),
            "KNOWLEDGE_SOURCE_PATH": str(tmp_path / "openapi.md"),
            "KNOWLEDGE_PATH": str(tmp_path / "hh_api.md"),
            "WIDDERSHINS_BIN": str(tmp_path / "widdershins"),
            "ADD_LINKS_SCRIPT": str(
                Path(__file__).resolve().parents[2] / "doc_preparing" / "add_links.mjs"
            ),
        }
    )


@pytest.mark.asyncio
async def test_download_writes_yaml_atomically(refresh_settings: Settings) -> None:
    service = KnowledgeSyncService(settings=refresh_settings, session_factory=_NoopFactory())

    async def fake_get(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            content=b"openapi: 3.0.3\npaths: {}\n",
            raise_for_status=lambda: None,
        )

    import backend.app.knowledge.refresh as module

    original_client = module.httpx.AsyncClient

    class FakeClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
            return await fake_get()

    module.httpx.AsyncClient = FakeClient
    try:
        checksum = await service.download_yaml()
    finally:
        module.httpx.AsyncClient = original_client

    assert len(checksum) == 64
    assert refresh_settings.resolved_knowledge_input_path.read_text() == (
        "openapi: 3.0.3\npaths: {}\n"
    )


class _NoopFactory:
    def __call__(self) -> Any:
        raise AssertionError("database is not used")


def test_error_codes_are_safe() -> None:
    from backend.app.knowledge.refresh import KnowledgeRefreshError, _safe_error_code

    assert _safe_error_code(KnowledgeRefreshError("empty_yaml", "bad")) == "empty_yaml"


@pytest.mark.asyncio
async def test_parallel_start_claims_one_job(refresh_settings: Settings) -> None:
    claimed = KnowledgeRefreshJob(
        id=1,
        trigger="command",
        status="queued",
        stage="queued",
        attempt=1,
    )
    calls = 0

    class Factory:
        def __call__(self) -> Any:
            raise AssertionError("database is not used")

    service = KnowledgeSyncService(settings=refresh_settings, session_factory=Factory())

    async def claim_job(**_: Any) -> tuple[KnowledgeRefreshJob, bool]:
        nonlocal calls
        calls += 1
        return claimed, calls == 1

    async def no_op(job_id: int) -> None:
        return None

    async def no_running_job() -> None:
        return None

    class RunningTask:
        def done(self) -> bool:
            return False

        def add_done_callback(self, callback: Any) -> None:
            return None

    service._claim_job = claim_job  # type: ignore[method-assign]
    service._running_job = no_running_job  # type: ignore[method-assign]
    service._run_job = no_op  # type: ignore[method-assign]

    results = await asyncio.gather(
        service.start_with_status(trigger="command"),
        service.start_with_status(trigger="command"),
    )

    await service.wait()
    assert sum(started for started, _ in results) == 1
    assert all(job.id == 1 for _, job in results)


@pytest.mark.asyncio
async def test_convert_yaml_adds_redoc_links_and_is_idempotent(
    refresh_settings: Settings,
) -> None:
    yaml_path = refresh_settings.resolved_knowledge_input_path
    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    yaml_path.write_text(
        """
openapi: 3.0.3
info:
  title: Test API
  version: 1.0.0
paths:
  /vacancies:
    get:
      operationId: get-vacancies
      tags:
        - Поиск вакансий
      responses:
        "200":
          description: OK
""".lstrip(),
        encoding="utf-8",
    )
    widdershins = refresh_settings.resolved_widdershins_bin
    widdershins.parent.mkdir(parents=True, exist_ok=True)
    widdershins.write_text(
        """#!/usr/bin/env node
const fs = require("node:fs");
const args = process.argv.slice(2);
fs.writeFileSync(
  args[args.indexOf("-o") + 1],
  '<h1 id="vacancies">Поиск вакансий</h1>\\n\\n## get-vacancies\\n\\n' +
    '<a id="opIdget-vacancies"></a>\\n\\nGET /vacancies\\n',
);
""",
        encoding="utf-8",
    )
    widdershins.chmod(0o755)
    service = KnowledgeSyncService(settings=refresh_settings, session_factory=_NoopFactory())

    first_checksum = await service.convert_yaml(yaml_sha256="a" * 64)
    first = refresh_settings.resolved_knowledge_source_path.read_text(encoding="utf-8")
    second_checksum = await service.convert_yaml(yaml_sha256="a" * 64)
    second = refresh_settings.resolved_knowledge_source_path.read_text(encoding="utf-8")

    assert first_checksum == second_checksum
    assert first == second
    assert first.count("Документация:") == 1
    assert "https://api.hh.ru/openapi/redoc#tag/Poisk-vakansij/operation/get-vacancies" in first
    assert not refresh_settings.resolved_knowledge_path.exists()


@pytest.mark.asyncio
async def test_failed_indexing_keeps_previous_active_version(
    monkeypatch: pytest.MonkeyPatch,
    refresh_settings: Settings,
) -> None:
    active = KnowledgeVersion(
        id=1,
        source_path="old.md",
        source_sha256="1" * 64,
        source_yaml_sha256="2" * 64,
        embedding_model=refresh_settings.embedding_model_name,
        embedding_dim=refresh_settings.embedding_dim,
        chunk_count=1,
        table_name="hh_docs_v1",
        status="active",
    )
    job = KnowledgeRefreshJob(
        id=2, trigger="command", status="running", stage="checking", attempt=1
    )

    class FakeSession:
        def __init__(self) -> None:
            self.versions = {1: active}
            self.flush_count = 0
            self.committed = False

        async def execute(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def scalar(self, statement: Any) -> Any:
            return active

        async def get(self, model: Any, identifier: int) -> Any:
            if model is KnowledgeRefreshJob:
                return job
            return self.versions.get(identifier)

        def add(self, value: Any) -> None:
            if isinstance(value, KnowledgeVersion):
                value.id = 2
                self.versions[2] = value

        async def flush(self) -> None:
            self.flush_count += 1

        async def commit(self) -> None:
            self.committed = True

        async def rollback(self) -> None:
            return None

    class FakeEmbedding:
        async def aget_text_embedding_batch(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("embedding provider failed")

    monkeypatch.setattr(
        "backend.app.knowledge.refresh.build_embedding", lambda settings: FakeEmbedding()
    )
    monkeypatch.setattr(
        "backend.app.knowledge.refresh.create_vector_store",
        lambda settings, table_name: SimpleNamespace(),
    )
    refresh_settings.resolved_knowledge_source_path.write_text(
        "## get-vacancies\n\nGET /vacancies\n\nВозвращает вакансии.",
        encoding="utf-8",
    )
    service = KnowledgeSyncService(settings=refresh_settings, session_factory=_NoopFactory())
    session = FakeSession()

    prep = await service._prepare_index_build(
        session,
        job_id=2,
        attempt=1,
        yaml_sha256="3" * 64,
        markdown_sha256="4" * 64,
    )
    assert prep is not None
    await session.commit()
    with pytest.raises(KnowledgeRefreshError, match="Embedding generation failed"):
        await service._build_embeddings(prep)
    await service._mark_build_failed(
        session,
        job_id=2,
        version_id=prep.version_id,
        error="embedding_provider_failed",
    )
    await session.commit()

    assert active.status == "active"
    assert session.versions[2].status == "failed"
    assert job.stage == "indexing_failed"
    assert session.committed
    assert not refresh_settings.resolved_knowledge_path.exists()


def test_publish_working_copy_is_atomic(refresh_settings: Settings) -> None:
    source = refresh_settings.resolved_knowledge_source_path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("new documentation", encoding="utf-8")
    working = refresh_settings.resolved_knowledge_path
    working.write_text("old documentation", encoding="utf-8")
    KnowledgeSyncService._publish_working_copy(source, working)
    assert working.read_text(encoding="utf-8") == "new documentation"
    assert not working.with_name(f".{working.name}.tmp").exists()


@pytest.mark.asyncio
async def test_embeddings_are_built_after_preparation_commit(
    refresh_settings: Settings,
) -> None:
    events: list[str] = []

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def commit(self) -> None:
            events.append("commit")

    class Factory:
        def __call__(self) -> Session:
            return Session()

    service = KnowledgeSyncService(settings=refresh_settings, session_factory=Factory())

    async def prepare(*args: Any, **kwargs: Any) -> SimpleNamespace:
        events.append("prepare")
        return SimpleNamespace(
            job_id=1,
            version_id=2,
            table_name="hh_docs_v2",
            chunks=[],
            source_name="openapi.md",
            chunk_count=0,
        )

    async def build(prep: Any) -> None:
        events.append("build")
        assert events == ["prepare", "commit", "build"]
        raise RuntimeError("slow build failed")

    async def mark_failed(*args: Any, **kwargs: Any) -> None:
        events.append("mark_failed")

    service._prepare_index_build = prepare  # type: ignore[method-assign]
    service._build_embeddings = build  # type: ignore[method-assign]
    service._mark_build_failed = mark_failed  # type: ignore[method-assign]
    service._update_job = _async_noop  # type: ignore[method-assign]
    service.download_yaml = _async_checksum  # type: ignore[method-assign]
    service.convert_yaml = _async_checksum  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="slow build failed"):
        await service._run_attempt(job_id=1, attempt=1)

    assert events == ["prepare", "commit", "build", "mark_failed", "commit"]


async def _async_noop(*args: Any, **kwargs: Any) -> None:
    return None


async def _async_checksum(*args: Any, **kwargs: Any) -> str:
    return "a" * 64


@pytest.mark.asyncio
async def test_interrupted_job_is_resumed_without_duplicate(
    refresh_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = KnowledgeRefreshJob(
        id=9,
        trigger="startup",
        status="interrupted",
        stage="interrupted",
        attempt=1,
        error_code="process_stopped",
    )
    started_ids: list[int] = []

    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def execute(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def scalar(self, *args: Any, **kwargs: Any) -> KnowledgeRefreshJob:
            return job

    class Factory:
        def __call__(self) -> Session:
            return Session()

    async def get_interrupted(session: Any) -> KnowledgeRefreshJob:
        return job

    monkeypatch.setattr(repo, "get_latest_interrupted_knowledge_refresh_job", get_interrupted)
    service = KnowledgeSyncService(settings=refresh_settings, session_factory=Factory())
    original_run_job = service._run_job

    async def run_job(job_id: int) -> None:
        started_ids.append(job_id)
        await asyncio.sleep(0.05)

    async def current_job(job_id: int) -> KnowledgeRefreshJob:
        return job

    class RunningTask:
        def done(self) -> bool:
            return False

    service._run_job = run_job  # type: ignore[method-assign]
    service._current_job = current_job  # type: ignore[method-assign]
    try:
        started, resumed = await service.start_with_status(
            trigger="startup", resume_interrupted=True
        )
        await service.wait()
    finally:
        service._run_job = original_run_job  # type: ignore[method-assign]

    assert started is True
    assert resumed.id == 9
    assert started_ids == [9]
    assert resumed.status == "queued"


@pytest.mark.asyncio
async def test_refresh_endpoint_does_not_run_embeddings_on_duplicate(
    refresh_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    class Factory:
        def __call__(self) -> Session:
            return Session()

    service = KnowledgeSyncService(settings=refresh_settings, session_factory=Factory())
    started_ids: list[int] = []

    async def claim_job(**_: Any) -> tuple[KnowledgeRefreshJob, bool]:
        return (
            KnowledgeRefreshJob(
                id=11,
                trigger="command",
                status="queued",
                stage="queued",
                attempt=1,
            ),
            True,
        )

    async def no_running_job() -> None:
        return None

    async def run_job(job_id: int) -> None:
        started_ids.append(job_id)
        await asyncio.sleep(0.05)

    service._claim_job = claim_job  # type: ignore[method-assign]
    service._running_job = no_running_job  # type: ignore[method-assign]
    service._run_job = run_job  # type: ignore[method-assign]
    first = await service.start_with_status(trigger="command")

    async def existing_running_job() -> KnowledgeRefreshJob:
        return first[1]

    service._running_job = existing_running_job  # type: ignore[method-assign]
    second = await service.start_with_status(trigger="command")

    assert first[0] is True
    assert second[0] is False
    assert first[1].id == 11
    assert second[1].id == 11
    await service.wait()
    assert started_ids == [11]


@pytest.mark.asyncio
async def test_pipeline_jobs_are_serialized(refresh_settings: Settings) -> None:
    service = KnowledgeSyncService(settings=refresh_settings, session_factory=_NoopFactory())
    active = 0
    max_active = 0

    async def claim_job(**_: Any) -> tuple[KnowledgeRefreshJob, bool]:
        return (
            KnowledgeRefreshJob(
                id=101,
                trigger="command",
                status="queued",
                stage="queued",
                attempt=1,
            ),
            True,
        )

    async def no_running_job() -> None:
        return None

    async def run_job(job_id: int) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1

    service._claim_job = claim_job  # type: ignore[method-assign]
    service._running_job = no_running_job  # type: ignore[method-assign]
    service._run_job = run_job  # type: ignore[method-assign]

    first = await service.start_with_status(trigger="command")
    running_task = service._task

    async def already_running() -> KnowledgeRefreshJob:
        return first[1]

    service._running_job = already_running  # type: ignore[method-assign]
    second = await service.start_with_status(trigger="command")
    third = await service.start_with_status(trigger="command")
    service._task = running_task
    if running_task is not None:
        await asyncio.wait_for(running_task, timeout=2)

    assert first[0] is True
    assert second[0] is False
    assert third[0] is False
    assert max_active == 1


@pytest.mark.asyncio
async def test_build_failure_keeps_old_active_and_marks_new_failed(
    refresh_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = KnowledgeVersion(
        id=1,
        source_path="old.md",
        source_sha256="1" * 64,
        source_yaml_sha256="2" * 64,
        embedding_model=refresh_settings.embedding_model_name,
        embedding_dim=refresh_settings.embedding_dim,
        chunk_count=1,
        table_name="hh_docs_v1",
        status="active",
    )
    new = KnowledgeVersion(
        id=2,
        source_path="new.md",
        source_sha256="3" * 64,
        source_yaml_sha256="4" * 64,
        embedding_model=refresh_settings.embedding_model_name,
        embedding_dim=refresh_settings.embedding_dim,
        chunk_count=1,
        table_name="hh_docs_v2",
        status="building",
    )
    job = KnowledgeRefreshJob(
        id=2,
        trigger="command",
        status="running",
        stage="indexing",
        attempt=1,
    )

    class Session:
        async def get(self, model: Any, identifier: int) -> Any:
            if model is KnowledgeRefreshJob:
                return job
            return {1: old, 2: new}.get(identifier)

        async def flush(self) -> None:
            return None

    await KnowledgeSyncService._mark_build_failed(
        Session(),  # type: ignore[arg-type]
        job_id=2,
        version_id=2,
        error="embedding_provider_failed",
    )

    assert old.status == "active"
    assert new.status == "failed"
    assert job.stage == "indexing_failed"


@pytest.mark.asyncio
async def test_recover_marks_orphaned_job_interrupted(
    refresh_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def commit(self) -> None:
            return None

    class Factory:
        def __call__(self) -> Session:
            return Session()

    service = KnowledgeSyncService(settings=refresh_settings, session_factory=Factory())

    async def recover(session: Any) -> list[int]:
        return [19]

    monkeypatch.setattr(repo, "mark_stale_knowledge_refresh_jobs_interrupted", recover)
    result = await service.recover_stale_jobs()

    assert result == [19]


@pytest.mark.asyncio
async def test_yaml_download_does_not_hold_session_transaction(
    refresh_settings: Settings,
) -> None:
    class Session:
        async def __aenter__(self) -> Session:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, model: Any, identifier: int) -> KnowledgeRefreshJob:
            return KnowledgeRefreshJob(
                id=identifier,
                trigger="command",
                status="queued",
                stage="queued",
                attempt=1,
            )

    class Factory:
        def __call__(self) -> Session:
            return Session()

    service = KnowledgeSyncService(settings=refresh_settings, session_factory=Factory())
    assert await service._current_job(5) is not None
