from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal, cast

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from sqlalchemy import text

from backend.app.api.dependencies import require_internal_token
from backend.app.api.schemas import (
    AdminAddIn,
    AdminCommandAckIn,
    AdminListOut,
    AdminOut,
    AdminStatusOut,
    AttachmentOut,
    ClearOut,
    DeliveredOut,
    HealthOut,
    KnowledgeRefreshOut,
    KnowledgeRefreshStatus,
    KnowledgeStatusOut,
    ReadinessOut,
    ReplyOut,
    UpdateIn,
    UpdateOut,
)
from backend.app.config import (
    ensure_database_url,
    get_settings,
    validate_runtime_settings,
)
from backend.app.db import repositories as repo
from backend.app.db.models import KnowledgeVersion
from backend.app.db.session import create_engine, create_session_factory
from backend.app.knowledge.refresh import KnowledgeSyncService
from backend.app.llm.client import build_llm
from backend.app.logging import configure_logging, get_logger
from backend.app.orchestrator.service import UpdateService
from backend.app.rag.agent import HHDocsAgent
from backend.app.rag.embeddings import build_embedding
from backend.app.rag.store import create_vector_store

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level)
    validate_runtime_settings(settings, require_llm=False)
    ensure_database_url(settings)

    engine = create_engine(settings)
    session_factory = create_session_factory(engine)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.agent_cache = None
    app.state.agent_lock = asyncio.Lock()

    if settings.admin_id is not None:
        async with session_factory() as session:
            await repo.promote_admin(session, max_user_id=settings.admin_id)
            await session.commit()
            logger.info("admin_initialized", admin_id=settings.admin_id)

    async def build_agent() -> HHDocsAgent:
        async with app.state.agent_lock:
            if app.state.agent_cache is not None:
                return app.state.agent_cache
            validate_runtime_settings(settings, require_llm=True)
            async with session_factory() as session:
                version = await repo.get_active_knowledge_version(session)
                if version is None:
                    raise RuntimeError(
                        "No active knowledge version. Wait for the startup knowledge refresh."
                    )
                agent = HHDocsAgent(
                    settings=settings,
                    llm=build_llm(settings),
                    embedding=build_embedding(settings),
                    vector_store=create_vector_store(settings, version.table_name),
                    knowledge_version_id=version.id,
                )
                app.state.agent_cache = agent
                return agent

    async def activate_agent(version_id: int) -> None:
        validate_runtime_settings(settings, require_llm=True)
        async with session_factory() as session:
            version = await session.get(KnowledgeVersion, version_id)
            if version is None or version.status != "active":
                raise RuntimeError("Knowledge version is not active")
            agent = HHDocsAgent(
                settings=settings,
                llm=build_llm(settings),
                embedding=build_embedding(settings),
                vector_store=create_vector_store(settings, version.table_name),
                knowledge_version_id=version.id,
            )
        async with app.state.agent_lock:
            app.state.agent_cache = agent

    app.state.agent_factory = build_agent
    async with session_factory() as session:
        await repo.bootstrap_admins(session, settings.bootstrap_admin_max_user_ids)
        await session.commit()
    app.state.knowledge_sync = KnowledgeSyncService(
        settings=settings,
        session_factory=session_factory,
        activate_callback=activate_agent,
    )
    app.state.service = UpdateService(
        settings=settings,
        agent_factory=build_agent,
        knowledge_sync=app.state.knowledge_sync,
        session_factory=session_factory,
    )
    async with session_factory() as session:
        recovered = await repo.recover_stale_updates(session)
        recovered.extend(await repo.recover_legacy_processing_updates(session))
        await session.commit()
    if recovered:
        logger.warning("stale_updates_recovered", update_ids=recovered)
    interrupted = await app.state.knowledge_sync.recover_stale_jobs()
    if interrupted:
        logger.warning("knowledge_refresh_interrupted_jobs_marked", job_ids=interrupted)
    await app.state.knowledge_sync.start(
        trigger="startup",
        resume_interrupted=bool(interrupted),
    )
    logger.info("backend_started")
    try:
        yield
    finally:
        await app.state.knowledge_sync.stop()
        await engine.dispose()
        logger.info("backend_stopped")


app = FastAPI(title="HH API Help Bot", version="0.1.0", lifespan=lifespan)


@app.get("/health", response_model=HealthOut)
async def health(request: Request) -> HealthOut:
    database_ok = False
    version_id = None
    refresh_status = None
    try:
        async with request.app.state.session_factory() as session:
            await session.execute(text("SELECT 1"))
            version = await repo.get_active_knowledge_version(session)
            version_id = version.id if version is not None else None
            latest = await repo.get_latest_knowledge_refresh_job(session)
            refresh_status = latest.status if latest is not None else None
            database_ok = True
    except Exception:
        logger.exception("health_database_failed")
    if not database_ok:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database down")
    return HealthOut(
        status="degraded" if refresh_status in {"failed", "interrupted"} else "ok",
        database=database_ok,
        knowledge_version_id=version_id,
        knowledge_refresh_status=refresh_status,
    )


@app.get("/ready", response_model=ReadinessOut)
async def readiness(request: Request) -> ReadinessOut:
    database_ok = False
    version_id = None
    refresh_status = None
    try:
        async with request.app.state.session_factory() as session:
            await session.execute(text("SELECT 1"))
            version = await repo.get_active_knowledge_version(session)
            version_id = version.id if version is not None else None
            latest = await repo.get_latest_knowledge_refresh_job(session)
            refresh_status = latest.status if latest is not None else None
            database_ok = True
    except Exception:
        logger.exception("readiness_database_failed")
    if not database_ok or version_id is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Not ready")
    return ReadinessOut(
        status="degraded" if refresh_status in {"failed", "interrupted"} else "ok",
        database=True,
        active_knowledge_version_id=version_id,
        refresh_status=refresh_status,
    )


@app.post(
    "/internal/v1/updates",
    response_model=UpdateOut,
    dependencies=[Depends(require_internal_token)],
)
async def process_update(
    payload: UpdateIn,
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key"),
) -> UpdateOut:
    if not idempotency_key.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty key")
    service: UpdateService = request.app.state.service
    started = time.monotonic()
    try:
        result = await service.process_with_sessions(
            session_factory=request.app.state.session_factory,
            update_key=idempotency_key,
            payload=payload.model_dump(),
        )
    except Exception:
        logger.exception("update_processing_failed", update_key=idempotency_key)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Update processing failed",
        ) from None
    logger.info(
        "update_http_completed",
        update_key=idempotency_key,
        status=result.status,
        total_ms=int((time.monotonic() - started) * 1000),
    )
    if result.status in {"processing", "queued"}:
        return UpdateOut(
            reply=None,
            already_delivered=False,
            reset=False,
            status=cast("Any", result.status),
            retry_after_seconds=result.retry_after_seconds,
        )
    if result.reset:
        async with request.app.state.agent_lock:
            request.app.state.agent_cache = None
        try:
            await request.app.state.agent_factory()
        except Exception:
            logger.exception("agent_rebuild_after_reset_failed", update_key=idempotency_key)
    return _update_out(result)


@app.get(
    "/internal/v1/updates/{update_key}/status",
    response_model=UpdateOut,
    dependencies=[Depends(require_internal_token)],
)
async def update_status(update_key: str, request: Request) -> UpdateOut:
    service: UpdateService = request.app.state.service
    async with request.app.state.session_factory() as session:
        result = await service.status(session, update_key)
        await session.commit()
    return _update_out(result)


def _update_out(result: Any) -> UpdateOut:
    reply = None
    if result.reply is not None:
        reply = ReplyOut(
            text=result.reply.text,
            format=cast("Literal['markdown', 'html']", result.reply.format),
            attachments=[
                AttachmentOut(
                    filename=item["filename"],
                    mime_type=item["mime_type"],
                    content=item["content"],
                )
                for item in result.reply.attachments
            ],
        )
    return UpdateOut(
        reply=reply,
        already_delivered=result.already_delivered,
        reset=result.reset,
        status=cast("Any", result.status),
        retry_after_seconds=result.retry_after_seconds,
    )


@app.post(
    "/internal/v1/updates/{update_key}/delivered",
    response_model=DeliveredOut,
    dependencies=[Depends(require_internal_token)],
)
async def mark_delivered(update_key: str, request: Request) -> DeliveredOut:
    async with request.app.state.session_factory() as session:
        delivered = await repo.mark_update_delivered(session, update_key)
        await session.commit()
    return DeliveredOut(delivered=delivered)


@app.post(
    "/internal/v1/actions/clear",
    response_model=ClearOut,
    dependencies=[Depends(require_internal_token)],
)
async def clear_context(
    request: Request,
    chat_id: int = Query(gt=0),
    user_id: int = Query(gt=0),
) -> ClearOut:
    async with request.app.state.session_factory() as session:
        chat = await _find_chat(session, chat_id)
        if chat is None:
            return ClearOut(closed=0)
        closed = await repo.close_active_conversations(
            session, chat_id=chat.id, user_id=None, reason="cleared"
        )
        await session.commit()
    return ClearOut(closed=closed)


@app.get(
    "/internal/v1/admins/status",
    response_model=AdminStatusOut,
    dependencies=[Depends(require_internal_token)],
)
async def admin_status(
    request: Request,
    max_user_id: int = Query(gt=0),
) -> AdminStatusOut:
    async with request.app.state.session_factory() as session:
        return AdminStatusOut(is_admin=await repo.is_admin(session, max_user_id))


@app.post(
    "/internal/v1/admins/commands/ack",
    response_model=DeliveredOut,
    dependencies=[Depends(require_internal_token)],
)
async def ack_admin_command(
    payload: AdminCommandAckIn,
    request: Request,
) -> DeliveredOut:
    async with request.app.state.session_factory() as session:
        await _require_admin(session, payload.actor_max_user_id)
        if not payload.update_key.startswith(f"{payload.update_type}:{payload.update_timestamp}:"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid update key"
            )
        reserved = await repo.reserve_update(
            session,
            update_key=payload.update_key,
            update_type=payload.update_type,
            update_timestamp=payload.update_timestamp,
            lease_seconds=request.app.state.settings.update_processing_lease_seconds,
            max_attempts=request.app.state.settings.update_processing_max_attempts,
        )
        if reserved is not None:
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=None,
                status="delivered",
            )
        await session.commit()
    return DeliveredOut(delivered=True)


@app.get(
    "/internal/v1/admins",
    response_model=AdminListOut,
    dependencies=[Depends(require_internal_token)],
)
async def list_admins(request: Request, actor_max_user_id: int = Query(gt=0)) -> AdminListOut:
    async with request.app.state.session_factory() as session:
        await _require_admin(session, actor_max_user_id)
        admins = await repo.list_admins(session)
    return AdminListOut(
        admins=[
            AdminOut(
                max_user_id=admin.max_user_id,
                is_bootstrap=admin.is_bootstrap,
                created_by_max_user_id=admin.created_by_max_user_id,
            )
            for admin in admins
        ]
    )


@app.post(
    "/internal/v1/admins",
    response_model=AdminOut,
    dependencies=[Depends(require_internal_token)],
)
async def add_admin(payload: AdminAddIn, request: Request) -> AdminOut:
    async with request.app.state.session_factory() as session:
        await _require_admin(session, payload.actor_max_user_id)
        try:
            admin = await repo.add_admin(
                session,
                max_user_id=payload.max_user_id,
                created_by_max_user_id=payload.actor_max_user_id,
            )
            await session.commit()
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    assert admin is not None
    return AdminOut(
        max_user_id=admin.max_user_id,
        is_bootstrap=admin.is_bootstrap,
        created_by_max_user_id=admin.created_by_max_user_id,
    )


@app.delete(
    "/internal/v1/admins/{max_user_id}",
    response_model=DeliveredOut,
    dependencies=[Depends(require_internal_token)],
)
async def remove_admin(
    max_user_id: int,
    request: Request,
    actor_max_user_id: int = Query(gt=0),
) -> DeliveredOut:
    async with request.app.state.session_factory() as session:
        await _require_admin(session, actor_max_user_id)
        try:
            removed = await repo.remove_admin(session, max_user_id=max_user_id)
            await session.commit()
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Administrator not found")
    return DeliveredOut(delivered=True)


@app.post(
    "/internal/v1/knowledge/refresh",
    response_model=KnowledgeRefreshOut,
    dependencies=[Depends(require_internal_token)],
)
async def refresh_knowledge(
    request: Request,
    actor_max_user_id: int = Query(gt=0),
) -> KnowledgeRefreshOut:
    async with request.app.state.session_factory() as session:
        await _require_admin(session, actor_max_user_id)
    sync: KnowledgeSyncService = request.app.state.knowledge_sync
    started, job_id = await sync.start(trigger="command", actor_max_user_id=actor_max_user_id)
    async with request.app.state.session_factory() as session:
        job = await repo.get_knowledge_refresh_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="No job")
    return KnowledgeRefreshOut(
        started=started,
        already_running=not started,
        job_id=job_id,
        status=cast(KnowledgeRefreshStatus, job.status),
        stage=job.stage,
    )


@app.get(
    "/internal/v1/knowledge/status",
    response_model=KnowledgeStatusOut,
    dependencies=[Depends(require_internal_token)],
)
async def knowledge_status(
    request: Request,
    actor_max_user_id: int = Query(gt=0),
) -> KnowledgeStatusOut:
    async with request.app.state.session_factory() as session:
        await _require_admin(session, actor_max_user_id)
        job = await repo.get_latest_knowledge_refresh_job(session)
    if job is None:
        return KnowledgeStatusOut()
    return KnowledgeStatusOut(
        job_id=job.id,
        trigger=job.trigger,
        status=cast(KnowledgeRefreshStatus, job.status),
        stage=job.stage,
        attempt=job.attempt,
        actor_max_user_id=job.actor_max_user_id,
        yaml_sha256=job.yaml_sha256,
        markdown_sha256=job.markdown_sha256,
        previous_version_id=job.previous_version_id,
        new_version_id=job.new_version_id,
        error_code=job.error_code,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


async def _require_admin(session: Any, max_user_id: int) -> None:
    if not await repo.is_admin(session, max_user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator required")


async def _find_chat(session: Any, max_chat_id: int) -> Any:
    from sqlalchemy import select

    from backend.app.db.models import MaxChat

    return await session.scalar(select(MaxChat).where(MaxChat.max_chat_id == max_chat_id))
