from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.db.models import KnowledgeRefreshJob, KnowledgeVersion
from backend.app.logging import get_logger
from backend.app.rag.chunking import split_markdown
from backend.app.rag.embeddings import build_embedding
from backend.app.rag.store import build_nodes, create_vector_store, insert_nodes, retrieve

logger = get_logger(__name__)

_MAX_ATTEMPTS = 3
_RETRY_DELAYS = (5.0, 30.0)


class KnowledgeRefreshError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def table_name_for(version_id: int) -> str:
    return f"hh_docs_v{version_id}"


def _safe_error_code(error: BaseException) -> str:
    if isinstance(error, KnowledgeRefreshError):
        return error.code
    if isinstance(error, httpx.HTTPError):
        return "download_error"
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    return re.sub(r"[^A-Za-z0-9_]+", "_", type(error).__name__).strip("_").lower()[:64]


class KnowledgeSyncService:
    """Shared YAML -> Markdown -> pgvector pipeline for startup, MAX and CLI refresh."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        activate_callback: Any | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._activate_callback = activate_callback
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def stop(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def recover_stale_jobs(self) -> list[int]:
        if self.running:
            return []
        async with self._session_factory() as session:
            interrupted = await repo.mark_stale_knowledge_refresh_jobs_interrupted(session)
            await session.commit()
        return interrupted

    async def start(
        self, *, trigger: str, actor_max_user_id: int | None = None
    ) -> tuple[bool, int]:
        async with self._lock:
            if self.running:
                async with self._session_factory() as session:
                    job = await repo.get_latest_knowledge_refresh_job(session)
                if job is None:
                    raise RuntimeError("Running knowledge refresh has no job record")
                return False, job.id
            async with self._session_factory() as session:
                job = await repo.create_knowledge_refresh_job(
                    session,
                    trigger=trigger,
                    actor_max_user_id=actor_max_user_id,
                )
                await session.commit()
                job_id = job.id
            self._task = asyncio.create_task(
                self._run_job(job_id),
                name=f"knowledge-refresh-{job_id}",
            )
            self._task.add_done_callback(self._log_task_failure)
            return True, job_id

    async def wait(self, timeout: float | None = None) -> None:
        task = self._task
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def _run_job(self, job_id: int) -> None:
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                await self._run_attempt(job_id, attempt)
                return
            except asyncio.CancelledError:
                await self._mark_interrupted(job_id)
                raise
            except Exception as exc:
                code = _safe_error_code(exc)
                logger.error(
                    "knowledge_refresh_attempt_failed",
                    job_id=job_id,
                    attempt=attempt,
                    error_code=code,
                )
                if attempt == _MAX_ATTEMPTS:
                    await self._mark_failed(job_id, code)
                    return
                await self._update_job(job_id, status="queued", stage="retry", attempt=attempt + 1)
                await asyncio.sleep(_RETRY_DELAYS[attempt - 1])

    async def _run_attempt(self, job_id: int, attempt: int) -> None:
        await self._update_job(
            job_id,
            status="running",
            stage="downloading",
            attempt=attempt,
            new_version_id=None,
            finished_at=None,
            error_code=None,
        )
        yaml_checksum = await self.download_yaml()
        markdown_checksum = await self.convert_yaml(job_id=job_id, yaml_sha256=yaml_checksum)
        if markdown_checksum is None:
            raise KnowledgeRefreshError("conversion_failed", "Markdown was not produced")
        async with self._session_factory() as session:
            await self._run_attempt_in_session(
                session,
                job_id=job_id,
                attempt=attempt,
                yaml_sha256=yaml_checksum,
                markdown_sha256=markdown_checksum,
            )

    async def _run_attempt_in_session(
        self,
        session: AsyncSession,
        *,
        job_id: int,
        attempt: int,
        yaml_sha256: str,
        markdown_sha256: str,
    ) -> None:
        settings = self._settings
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
            {"lock_key": "knowledge-refresh"},
        )
        job = await session.get(KnowledgeRefreshJob, job_id)
        if job is None:
            raise RuntimeError("Knowledge refresh job disappeared")
        job.status = "running"
        job.stage = "checking"
        job.attempt = attempt
        job.yaml_sha256 = yaml_sha256
        job.markdown_sha256 = markdown_sha256
        job.error_code = None
        await session.flush()

        previous = await repo.get_active_knowledge_version(session)
        job.previous_version_id = previous.id if previous is not None else None
        if (
            previous is not None
            and previous.status == "active"
            and previous.source_sha256 == markdown_sha256
            and previous.source_yaml_sha256 == yaml_sha256
            and previous.embedding_model == settings.embedding_model_name
            and previous.embedding_dim == settings.embedding_dim
        ):
            job.status = "succeeded"
            job.stage = "up_to_date"
            job.new_version_id = previous.id
            job.finished_at = repo.utcnow()
            await session.commit()
            logger.info("knowledge_up_to_date", job_id=job_id, version_id=previous.id)
            return

        job.stage = "indexing"
        await session.flush()
        try:
            content = settings.resolved_knowledge_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise KnowledgeRefreshError(
                "missing_markdown",
                "Markdown working copy was not produced",
            ) from None
        chunks = split_markdown(
            content,
            max_chars=settings.rag_chunk_size,
            overlap_chars=settings.rag_chunk_overlap,
            source=settings.resolved_knowledge_path.name,
        )
        if not chunks:
            raise KnowledgeRefreshError("empty_document", "Markdown produced no chunks")

        version = KnowledgeVersion(
            source_path=str(settings.resolved_knowledge_source_path),
            source_sha256=markdown_sha256,
            source_yaml_sha256=yaml_sha256,
            embedding_model=settings.embedding_model_name,
            embedding_dim=settings.embedding_dim,
            chunk_count=len(chunks),
            table_name=f"hh_docs_pending_{job_id}_{attempt}",
            status="building",
        )
        session.add(version)
        await session.flush()
        version.table_name = table_name_for(version.id)
        job.new_version_id = version.id
        await session.flush()

        store = create_vector_store(settings, version.table_name)
        embedding = build_embedding(settings)
        nodes = build_nodes(
            chunks,
            version_id=version.id,
            source=settings.resolved_knowledge_path.name,
        )
        try:
            vectors = await embedding.aget_text_embedding_batch(
                [node.get_content() for node in nodes]
            )
            await insert_nodes(store, nodes, vectors)
            smoke_query = "Как получить список вакансий?"
            smoke_vector = await embedding.aget_query_embedding(smoke_query)
            smoke = await retrieve(store, smoke_vector, top_k=settings.rag_top_k)
            if not smoke:
                raise KnowledgeRefreshError(
                    "smoke_retrieval_empty", "Smoke retrieval returned no chunks"
                )

            job.stage = "activating"
            await session.flush()
            await session.execute(
                update(KnowledgeVersion)
                .where(KnowledgeVersion.status == "active", KnowledgeVersion.id != version.id)
                .values(status="superseded")
            )
            await session.flush()
            version.status = "active"
            version.activated_at = repo.utcnow()
            await session.flush()
            job.status = "succeeded"
            job.stage = "activated"
            job.finished_at = repo.utcnow()
            await session.flush()
            await session.commit()
            if self._activate_callback is not None:
                await self._activate_callback(version.id)
            logger.info(
                "knowledge_activated",
                job_id=job_id,
                version_id=version.id,
                chunks=len(chunks),
            )
        except Exception:
            await session.rollback()
            raise

    async def download_yaml(self) -> str:
        destination = self._settings.resolved_knowledge_input_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_handle, temp_name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            dir=destination.parent,
        )
        os.close(temp_handle)
        temp_path = Path(temp_name)
        try:
            async with httpx.AsyncClient(
                timeout=self._settings.knowledge_refresh_timeout_seconds,
                follow_redirects=True,
            ) as client:
                response = await client.get(
                    self._settings.hh_openapi_url,
                    headers={"Accept": "application/x-yaml, application/yaml, text/yaml"},
                )
                response.raise_for_status()
            if not response.content.strip():
                raise KnowledgeRefreshError("empty_yaml", "HH OpenAPI response is empty")
            temp_path.write_bytes(response.content)
            checksum = sha256_file(temp_path)
            os.replace(temp_path, destination)
            return checksum
        finally:
            temp_path.unlink(missing_ok=True)

    async def convert_yaml(
        self,
        *,
        job_id: int | None = None,
        yaml_sha256: str,
    ) -> str | None:
        if job_id is not None and job_id > 0:
            await self._update_job(
                job_id,
                status="running",
                stage="converting",
                yaml_sha256=yaml_sha256,
            )
        yaml_path = self._settings.resolved_knowledge_input_path
        markdown_path = self._settings.resolved_knowledge_source_path
        working_path = self._settings.resolved_knowledge_path
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        working_path.parent.mkdir(parents=True, exist_ok=True)
        temp_markdown = markdown_path.with_name(f".{markdown_path.name}.tmp")
        proc = await asyncio.create_subprocess_exec(
            str(self._settings.resolved_widdershins_bin),
            str(yaml_path),
            "-o",
            str(temp_markdown),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._settings.knowledge_refresh_timeout_seconds,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise KnowledgeRefreshError("conversion_timeout", "Widdershins timed out") from None
        if proc.returncode != 0 or not temp_markdown.exists():
            raise KnowledgeRefreshError(
                "conversion_failed",
                stderr.decode("utf-8", errors="replace")[:500],
            )
        if temp_markdown.stat().st_size == 0:
            temp_markdown.unlink(missing_ok=True)
            raise KnowledgeRefreshError("empty_markdown", "Widdershins produced empty output")
        checksum = sha256_file(temp_markdown)
        os.replace(temp_markdown, markdown_path)
        temp_working = working_path.with_name(f".{working_path.name}.tmp")
        shutil.copyfile(markdown_path, temp_working)
        os.replace(temp_working, working_path)
        return checksum

    async def _update_job(self, job_id: int, **values: Any) -> None:
        async with self._session_factory() as session:
            job = await session.get(KnowledgeRefreshJob, job_id)
            if job is None:
                return
            for key, value in values.items():
                setattr(job, key, value)
            await session.commit()

    async def _mark_failed(self, job_id: int, error_code: str) -> None:
        await self._update_job(
            job_id,
            status="failed",
            stage="failed",
            error_code=error_code,
            finished_at=repo.utcnow(),
        )

    async def _mark_interrupted(self, job_id: int) -> None:
        await self._update_job(
            job_id,
            status="interrupted",
            stage="interrupted",
            error_code="process_stopped",
            finished_at=repo.utcnow(),
        )

    def _log_task_failure(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "knowledge_refresh_task_failed",
                error_code=_safe_error_code(error),
            )
