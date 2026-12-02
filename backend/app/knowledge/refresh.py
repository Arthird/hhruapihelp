from __future__ import annotations

import asyncio
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select, update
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


@dataclass(frozen=True)
class _PreparedBuild:
    job_id: int
    version_id: int
    table_name: str
    chunks: list[Any]
    source_name: str
    chunk_count: int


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
        self,
        *,
        trigger: str,
        actor_max_user_id: int | None = None,
        resume_interrupted: bool = False,
    ) -> tuple[bool, int]:
        started, job = await self.start_with_status(
            trigger=trigger,
            actor_max_user_id=actor_max_user_id,
            resume_interrupted=resume_interrupted,
        )
        return started, job.id

    async def start_with_status(
        self,
        *,
        trigger: str,
        actor_max_user_id: int | None = None,
        resume_interrupted: bool = False,
    ) -> tuple[bool, KnowledgeRefreshJob]:
        async with self._lock:
            existing = await self._running_job()
            if existing is None and resume_interrupted:
                resumed = await self._resume_interrupted(trigger=trigger)
                if resumed is not None:
                    job, created = resumed, True
                else:
                    job, created = await self._claim_job(
                        trigger=trigger,
                        actor_max_user_id=actor_max_user_id,
                    )
            elif existing is None:
                job, created = await self._claim_job(
                    trigger=trigger,
                    actor_max_user_id=actor_max_user_id,
                )
            else:
                job, created = existing, False
            if not created:
                return False, job
            job_id = job.id
            self._task = asyncio.create_task(
                self._run_job(job_id),
                name=f"knowledge-refresh-{job_id}",
            )
            self._task.add_done_callback(self._log_task_failure)
            return True, job

    async def _resume_interrupted(self, *, trigger: str) -> KnowledgeRefreshJob | None:
        async with self._session_factory() as session:
            interrupted = await repo.get_latest_interrupted_knowledge_refresh_job(session)
            if interrupted is None:
                return None
            locked = await session.scalar(
                select(KnowledgeRefreshJob)
                .where(KnowledgeRefreshJob.id == interrupted.id)
                .with_for_update()
            )
            if locked is None or locked.status != "interrupted":
                return None
            interrupted = locked
            interrupted.status = "queued"
            interrupted.stage = "queued"
            interrupted.error_code = None
            interrupted.finished_at = None
            interrupted.trigger = trigger
            await session.commit()
            return interrupted

    async def _running_job(self) -> KnowledgeRefreshJob | None:
        if self._task is not None and not self._task.done():
            async with self._session_factory() as session:
                job = await repo.get_running_knowledge_refresh_job(session)
            if job is not None:
                return job
        return None

    async def _claim_job(
        self, *, trigger: str, actor_max_user_id: int | None
    ) -> tuple[KnowledgeRefreshJob, bool]:
        try:
            async with self._session_factory() as session:
                job, created = await repo.create_knowledge_refresh_job(
                    session,
                    trigger=trigger,
                    actor_max_user_id=actor_max_user_id,
                )
                await session.commit()
                return job, created
        except Exception as first_error:
            async with self._session_factory() as session:
                running = await repo.get_running_knowledge_refresh_job(session)
            if running is None:
                raise
            logger.warning(
                "knowledge_refresh_start_race_recovered",
                error_code=_safe_error_code(first_error),
                job_id=running.id,
            )
            return running, False

    async def wait(self, timeout: float | None = None) -> None:
        task = self._task
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def _run_job(self, job_id: int) -> None:
        next_attempt = 1
        try:
            current = await self._current_job(job_id)
            if current is None or current.status not in {"queued", "running"}:
                return
            next_attempt = max(1, current.attempt)
            for attempt in range(next_attempt, _MAX_ATTEMPTS + 1):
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
                    await self._update_job(
                        job_id,
                        status="queued",
                        stage="retry",
                        attempt=attempt + 1,
                    )
                    await asyncio.sleep(_RETRY_DELAYS[attempt - 1])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "knowledge_refresh_job_finalization_failed",
                job_id=job_id,
                error_code=_safe_error_code(exc),
            )
            try:
                await self._mark_failed(job_id, _safe_error_code(exc))
            except Exception:
                logger.exception("knowledge_refresh_failure_status_write_failed", job_id=job_id)

    async def _current_job(self, job_id: int) -> KnowledgeRefreshJob | None:
        async with self._session_factory() as session:
            return await session.get(KnowledgeRefreshJob, job_id)

    async def _run_attempt(self, job_id: int, attempt: int) -> None:
        await self._update_job(
            job_id,
            status="running",
            stage="downloading",
            attempt=attempt,
            started_at=repo.utcnow() if attempt == 1 else None,
            new_version_id=None,
            finished_at=None,
            error_code=None,
        )
        yaml_checksum = await self.download_yaml()
        markdown_checksum = await self.convert_yaml(job_id=job_id, yaml_sha256=yaml_checksum)
        if markdown_checksum is None:
            raise KnowledgeRefreshError("conversion_failed", "Markdown was not produced")
        async with self._session_factory() as session:
            prep = await self._prepare_index_build(
                session,
                job_id=job_id,
                attempt=attempt,
                yaml_sha256=yaml_checksum,
                markdown_sha256=markdown_checksum,
            )
            await session.commit()
        if prep is None:
            return
        try:
            await self._build_embeddings(prep)
        except Exception as exc:
            async with self._session_factory() as session:
                await self._mark_build_failed(
                    session,
                    job_id=job_id,
                    version_id=prep.version_id,
                    error=_safe_error_code(exc),
                )
                await session.commit()
            raise
        async with self._session_factory() as session:
            await self._activate_build(
                session,
                job_id=job_id,
                version_id=prep.version_id,
            )
            await session.commit()
        self._publish_working_copy(
            self._settings.resolved_knowledge_source_path,
            self._settings.resolved_knowledge_path,
        )
        if self._activate_callback is not None:
            try:
                await self._activate_callback(prep.version_id)
            except Exception as exc:
                logger.error(
                    "knowledge_activation_callback_failed",
                    job_id=job_id,
                    version_id=prep.version_id,
                    error_code=_safe_error_code(exc),
                )
                raise KnowledgeRefreshError(
                    "activation_callback_failed",
                    "Knowledge version activated but runtime agent update failed",
                ) from exc
        logger.info(
            "knowledge_activated",
            job_id=job_id,
            version_id=prep.version_id,
            chunks=prep.chunk_count,
        )

    async def _prepare_index_build(
        self,
        session: AsyncSession,
        *,
        job_id: int,
        attempt: int,
        yaml_sha256: str,
        markdown_sha256: str,
    ) -> _PreparedBuild | None:
        settings = self._settings
        job = await session.get(KnowledgeRefreshJob, job_id)
        if job is None:
            raise RuntimeError("Knowledge refresh job disappeared")
        if job.status not in {"queued", "running"}:
            raise KnowledgeRefreshError("job_not_running", "Knowledge refresh job is not running")
        job.status = "running"
        job.stage = "checking"
        job.attempt = attempt
        job.yaml_sha256 = yaml_sha256
        job.markdown_sha256 = markdown_sha256
        job.error_code = None
        await session.flush()

        previous = await repo.get_active_knowledge_version(session)
        job.previous_version_id = previous.id if previous is not None else None
        source_path = settings.resolved_knowledge_source_path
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
            logger.info("knowledge_up_to_date", job_id=job_id, version_id=previous.id)
            return None

        job.stage = "indexing"
        await session.flush()
        try:
            content = source_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise KnowledgeRefreshError(
                "missing_markdown",
                "Markdown working copy was not produced",
            ) from None
        chunks = split_markdown(
            content,
            max_chars=settings.rag_chunk_size,
            overlap_chars=settings.rag_chunk_overlap,
            source=source_path.name,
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
        return _PreparedBuild(
            job_id=job_id,
            version_id=version.id,
            table_name=version.table_name,
            chunks=chunks,
            source_name=source_path.name,
            chunk_count=len(chunks),
        )

    async def _build_embeddings(self, prep: _PreparedBuild) -> None:
        settings = self._settings
        store = create_vector_store(settings, prep.table_name)
        embedding = build_embedding(settings)
        nodes = build_nodes(
            prep.chunks,
            version_id=prep.version_id,
            source=prep.source_name,
        )
        try:
            vectors = await embedding.aget_text_embedding_batch(
                [node.get_content() for node in nodes]
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise KnowledgeRefreshError("embedding_failed", "Embedding generation failed") from exc
        try:
            await insert_nodes(store, nodes, vectors)
        except Exception as exc:
            raise KnowledgeRefreshError("vector_store_failed", "Vector store write failed") from exc
        smoke_query = "Как получить список вакансий?"
        smoke_vector = await embedding.aget_query_embedding(smoke_query)
        try:
            smoke = await retrieve(store, smoke_vector, top_k=settings.rag_top_k)
        except Exception as exc:
            raise KnowledgeRefreshError("smoke_retrieval_failed", "Smoke retrieval failed") from exc
        if not smoke:
            raise KnowledgeRefreshError(
                "smoke_retrieval_empty", "Smoke retrieval returned no chunks"
            )

    async def _activate_build(
        self,
        session: AsyncSession,
        *,
        job_id: int,
        version_id: int,
    ) -> None:
        job = await session.get(KnowledgeRefreshJob, job_id)
        version = await session.get(KnowledgeVersion, version_id)
        if job is None or version is None:
            raise KnowledgeRefreshError("missing_build", "Knowledge build disappeared")
        if job.status not in {"queued", "running"} or version.status != "building":
            raise KnowledgeRefreshError("build_not_active", "Knowledge build is not active")
        await session.execute(
            update(KnowledgeVersion)
            .where(KnowledgeVersion.status == "active", KnowledgeVersion.id != version.id)
            .values(status="superseded")
        )
        version.status = "active"
        version.activated_at = repo.utcnow()
        job.status = "succeeded"
        job.stage = "activated"
        job.finished_at = repo.utcnow()
        await session.flush()

    @staticmethod
    async def _mark_build_failed(
        session: AsyncSession,
        *,
        job_id: int,
        version_id: int,
        error: str,
    ) -> None:
        version = await session.get(KnowledgeVersion, version_id)
        job = await session.get(KnowledgeRefreshJob, job_id)
        if version is not None and version.status == "building":
            version.status = "failed"
        if job is not None and job.status in {"queued", "running"}:
            job.stage = "indexing_failed"
            job.error_code = error[:64]
        await session.flush()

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
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        temp_markdown = markdown_path.with_name(f".{markdown_path.name}.{os.getpid()}.tmp")
        if temp_markdown.exists():
            temp_markdown.unlink()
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
        await self._add_redoc_links(yaml_path=yaml_path, markdown_path=temp_markdown)

        checksum = sha256_file(temp_markdown)
        try:
            os.replace(temp_markdown, markdown_path)
        finally:
            temp_markdown.unlink(missing_ok=True)
        return checksum

    async def _add_redoc_links(self, *, yaml_path: Path, markdown_path: Path) -> None:
        script_path = self._settings.resolved_add_links_script
        if not script_path.is_file():
            raise KnowledgeRefreshError(
                "add_links_missing",
                f"Redoc link generator is missing: {script_path}",
            )
        proc = await asyncio.create_subprocess_exec(
            "node",
            str(script_path),
            str(yaml_path),
            str(markdown_path),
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
            raise KnowledgeRefreshError(
                "add_links_timeout", "Redoc link generation timed out"
            ) from None
        if proc.returncode != 0:
            raise KnowledgeRefreshError(
                "add_links_failed",
                stderr.decode("utf-8", errors="replace")[:500],
            )

    @staticmethod
    def _publish_working_copy(source: Path, working_path: Path) -> None:
        temp_working = working_path.with_name(f".{working_path.name}.tmp")
        try:
            temp_working.write_bytes(source.read_bytes())
            os.replace(temp_working, working_path)
        finally:
            temp_working.unlink(missing_ok=True)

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
        if task.done() and task.exception() is None:
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "knowledge_refresh_task_failed",
                error_code=_safe_error_code(error),
            )
