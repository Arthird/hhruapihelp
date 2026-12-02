from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.db.models import (
    Admin,
    Conversation,
    Feedback,
    KnowledgeRefreshJob,
    KnowledgeVersion,
    LLMRun,
    MaxChat,
    MaxUser,
    Message,
    ProcessedUpdate,
)


def utcnow() -> datetime:
    return datetime.now(UTC)


async def bootstrap_admins(session: AsyncSession, max_user_ids: tuple[int, ...]) -> None:
    if not max_user_ids:
        return
    statement = (
        insert(Admin)
        .values([{"max_user_id": user_id, "is_bootstrap": True} for user_id in max_user_ids])
        .on_conflict_do_nothing(index_elements=[Admin.max_user_id])
    )
    await session.execute(statement)
    await session.execute(
        update(Admin)
        .where(Admin.max_user_id.in_(max_user_ids), Admin.is_bootstrap.is_(False))
        .values(is_bootstrap=True)
    )
    await session.flush()


async def is_admin(session: AsyncSession, max_user_id: int) -> bool:
    table_admin = (
        await session.scalar(select(Admin.max_user_id).where(Admin.max_user_id == max_user_id))
        is not None
    )
    if table_admin:
        return True
    return bool(
        await session.scalar(
            select(MaxUser.is_admin).where(MaxUser.max_user_id == max_user_id)
        )
    )


async def list_admins(session: AsyncSession) -> list[Admin]:
    return list(
        (await session.scalars(select(Admin).order_by(Admin.created_at, Admin.max_user_id))).all()
    )


async def add_admin(
    session: AsyncSession,
    *,
    max_user_id: int,
    created_by_max_user_id: int,
) -> Admin:
    admin = await session.scalar(select(Admin).where(Admin.max_user_id == max_user_id))
    if admin is not None:
        raise ValueError("Administrator already exists")
    admin = Admin(
        max_user_id=max_user_id,
        is_bootstrap=False,
        created_by_max_user_id=created_by_max_user_id,
    )
    session.add(admin)
    await session.flush()
    return admin


async def remove_admin(session: AsyncSession, *, max_user_id: int) -> bool:
    admin = await session.scalar(select(Admin).where(Admin.max_user_id == max_user_id))
    if admin is None:
        return False
    if admin.is_bootstrap:
        raise ValueError("Bootstrap administrator cannot be removed")
    total = await session.scalar(select(func.count()).select_from(Admin))
    if (total or 0) <= 1:
        raise ValueError("Cannot remove the last administrator")
    await session.execute(delete(Admin).where(Admin.max_user_id == max_user_id))
    await session.flush()
    return True


async def upsert_user(
    session: AsyncSession,
    *,
    max_user_id: int,
    first_name: str | None,
    last_name: str | None,
    username: str | None,
    is_bot: bool,
    locale: str | None = None,
) -> MaxUser:
    user = await session.scalar(select(MaxUser).where(MaxUser.max_user_id == max_user_id))
    now = utcnow()
    if user is None:
        user = MaxUser(
            max_user_id=max_user_id,
            first_name=first_name,
            last_name=last_name,
            username=username,
            is_bot=is_bot,
            locale=locale,
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(user)
        await session.flush()
        return user
    user.first_name = first_name or user.first_name
    user.last_name = last_name or user.last_name
    user.username = username or user.username
    user.is_bot = is_bot
    user.locale = locale or user.locale
    user.last_seen_at = now
    await session.flush()
    return user


async def promote_admin(session: AsyncSession, *, max_user_id: int) -> None:
    await bootstrap_admins(session, (max_user_id,))
    await session.execute(
        update(MaxUser).where(MaxUser.max_user_id == max_user_id).values(is_admin=True)
    )


async def upsert_chat(
    session: AsyncSession,
    *,
    max_chat_id: int,
    chat_type: str,
    title: str | None,
    added_by_user_id: int | None = None,
    status: str = "active",
) -> MaxChat:
    chat = await session.scalar(select(MaxChat).where(MaxChat.max_chat_id == max_chat_id))
    now = utcnow()
    if chat is None:
        chat = MaxChat(
            max_chat_id=max_chat_id,
            chat_type=chat_type,
            title=title,
            status=status,
            added_by_user_id=added_by_user_id,
            first_seen_at=now,
            last_seen_at=now,
        )
        session.add(chat)
        await session.flush()
        return chat
    chat.chat_type = chat_type
    chat.title = title if title is not None else chat.title
    chat.status = status
    chat.last_seen_at = now
    if added_by_user_id is not None:
        chat.added_by_user_id = added_by_user_id
    if status == "removed" and chat.removed_at is None:
        chat.removed_at = now
    await session.flush()
    return chat


async def get_or_create_active_conversation(
    session: AsyncSession,
    *,
    chat_id: int,
    user_id: int,
) -> Conversation:
    conversation = await session.scalar(
        select(Conversation).where(
            Conversation.chat_id == chat_id,
            Conversation.user_id == user_id,
            Conversation.status == "active",
        )
    )
    if conversation is not None:
        conversation.last_activity_at = utcnow()
        return conversation
    conversation = Conversation(
        chat_id=chat_id,
        user_id=user_id,
        status="active",
        started_at=utcnow(),
        last_activity_at=utcnow(),
    )
    session.add(conversation)
    await session.flush()
    return conversation


async def close_active_conversations(
    session: AsyncSession,
    *,
    chat_id: int,
    user_id: int | None = None,
    reason: str,
) -> int:
    query = select(Conversation).where(
        Conversation.chat_id == chat_id, Conversation.status == "active"
    )
    if user_id is not None:
        query = query.where(Conversation.user_id == user_id)
    conversations = list((await session.scalars(query)).all())
    now = utcnow()
    for conversation in conversations:
        conversation.status = "closed" if reason == "cleared" else "removed"
        conversation.close_reason = reason
        conversation.closed_at = now
    await session.flush()
    return len(conversations)


async def add_inbound_message(
    session: AsyncSession,
    *,
    conversation: Conversation,
    chat_db_id: int,
    user_db_id: int,
    max_message_id: str | None,
    update_key: str,
    text: str,
) -> Message:
    statement = (
        insert(Message)
        .values(
            conversation_id=conversation.id,
            chat_id=chat_db_id,
            user_id=user_db_id,
            direction="inbound",
            max_message_id=max_message_id,
            update_key=update_key,
            text=text,
            text_length=len(text),
            status="received",
        )
        .on_conflict_do_nothing()
        .returning(Message)
    )
    inserted = await session.scalar(statement)
    if inserted is not None:
        return inserted
    existing = await session.scalar(
        select(Message).where(
            Message.direction == "inbound",
            Message.update_key == update_key,
        )
    )
    if existing is not None:
        return existing
    existing = await session.scalar(
        select(Message).where(
            Message.conversation_id == conversation.id,
            Message.max_message_id == max_message_id,
            Message.max_message_id.is_not(None),
        )
    )
    if existing is not None:
        return existing
    raise RuntimeError("Inbound message conflict without an existing row")


async def add_outbound_message(
    session: AsyncSession,
    *,
    conversation: Conversation,
    chat_db_id: int,
    text: str,
    status: str = "pending",
) -> Message:
    message = Message(
        conversation_id=conversation.id,
        chat_id=chat_db_id,
        user_id=None,
        direction="outbound",
        max_message_id=None,
        update_key=None,
        text=text,
        text_length=len(text),
        status=status,
    )
    session.add(message)
    await session.flush()
    return message


async def reserve_update(
    session: AsyncSession,
    *,
    update_key: str,
    update_type: str,
    update_timestamp: int,
    lease_seconds: int,
    max_attempts: int,
) -> ProcessedUpdate | None:
    now = utcnow()
    lease_expires_at = now + timedelta(seconds=lease_seconds)
    statement = (
        insert(ProcessedUpdate)
        .values(
            update_key=update_key,
            update_type=update_type,
            update_timestamp=update_timestamp,
            status="processing",
            processing_started_at=now,
            processing_attempts=1,
            lease_expires_at=lease_expires_at,
        )
        .on_conflict_do_nothing(index_elements=[ProcessedUpdate.update_key])
        .returning(ProcessedUpdate)
    )
    reserved = await session.scalar(statement)
    if reserved is not None:
        return reserved

    # If the previous owner died between phases, take over only after its lease expires.
    # This preserves idempotency without making an interrupted update permanently stuck.
    existing = await session.scalar(
        select(ProcessedUpdate).where(ProcessedUpdate.update_key == update_key).with_for_update()
    )
    if (
        existing is None
        or existing.update_type != update_type
        or existing.status not in {"processing", "queued"}
        or (
            existing.status == "processing"
            and existing.lease_expires_at is not None
            and existing.lease_expires_at > now
        )
        or existing.processing_attempts >= max_attempts
    ):
        return None
    existing.status = "processing"
    existing.processing_started_at = now
    existing.processing_attempts += 1
    existing.lease_expires_at = lease_expires_at
    existing.error_code = None
    existing.completed_at = None
    await session.flush()
    return existing


async def claim_update_for_finalization(
    session: AsyncSession,
    update_row: ProcessedUpdate,
    *,
    lease_seconds: int,
    expected_attempt: int,
) -> bool:
    """Extend the lease only if another worker has not taken ownership."""

    now = utcnow()
    statement = (
        update(ProcessedUpdate)
        .where(
            ProcessedUpdate.id == update_row.id,
            ProcessedUpdate.status == "processing",
            ProcessedUpdate.processing_attempts == expected_attempt,
        )
        .values(
            processing_started_at=now,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
        )
        .returning(ProcessedUpdate.id)
    )
    claimed = await session.scalar(statement)
    return claimed is not None


async def recover_stale_updates(session: AsyncSession, *, limit: int = 100) -> list[int]:
    """Clear expired leases. A redelivery can then atomically reclaim the update."""

    now = utcnow()
    statement = (
        select(ProcessedUpdate)
        .where(
            ProcessedUpdate.status == "processing",
            ProcessedUpdate.lease_expires_at.is_not(None),
            ProcessedUpdate.lease_expires_at <= now,
        )
        .order_by(ProcessedUpdate.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    recovered: list[int] = []
    for row in (await session.scalars(statement)).all():
        row.status = "queued"
        row.error_code = "processing_lease_expired"
        row.lease_expires_at = None
        recovered.append(row.id)
    await session.flush()
    return recovered


async def recover_legacy_processing_updates(
    session: AsyncSession,
    *,
    limit: int = 100,
) -> list[int]:
    """Release pre-lease rows that have no expiry and otherwise never recover."""

    statement = (
        select(ProcessedUpdate)
        .where(
            ProcessedUpdate.status == "processing",
            ProcessedUpdate.lease_expires_at.is_(None),
        )
        .order_by(ProcessedUpdate.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    recovered: list[int] = []
    for row in (await session.scalars(statement)).all():
        row.status = "queued"
        row.error_code = "migration_recovered"
        recovered.append(row.id)
    await session.flush()
    return recovered


async def expire_update_lease(
    session: AsyncSession,
    update_row: ProcessedUpdate,
    *,
    error_code: str,
) -> None:
    update_row.status = "queued"
    update_row.error_code = error_code[:64]
    update_row.lease_expires_at = None
    update_row.processing_completed_at = utcnow()
    await session.flush()


async def complete_update(
    session: AsyncSession,
    update_row: ProcessedUpdate,
    *,
    conversation_id: int | None,
    inbound_message_id: int | None,
    outbound_message_id: int | None,
    reply_text: str | None,
    reply_format: str = "markdown",
    reply_attachments: list[dict[str, str]] | None = None,
    status: str = "replied",
    queue_wait_ms: int | None = None,
    generation_ms: int | None = None,
) -> None:
    update_row.conversation_id = conversation_id
    update_row.inbound_message_id = inbound_message_id
    update_row.outbound_message_id = outbound_message_id
    update_row.reply_text = reply_text
    update_row.reply_format = reply_format
    update_row.reply_attachments = reply_attachments or []
    update_row.status = status
    update_row.lease_expires_at = None
    update_row.processing_started_at = None
    update_row.processing_completed_at = utcnow()
    update_row.queue_wait_ms = queue_wait_ms
    update_row.generation_ms = generation_ms
    update_row.completed_at = utcnow()
    await session.flush()


async def mark_update_failed(
    session: AsyncSession, update_row: ProcessedUpdate, error_code: str
) -> None:
    update_row.status = "failed"
    update_row.error_code = error_code
    update_row.lease_expires_at = None
    update_row.processing_started_at = None
    update_row.processing_completed_at = utcnow()
    update_row.completed_at = utcnow()
    await session.flush()


async def get_update(session: AsyncSession, update_key: str) -> ProcessedUpdate | None:
    return await session.scalar(
        select(ProcessedUpdate).where(ProcessedUpdate.update_key == update_key)
    )


async def mark_update_delivered(session: AsyncSession, update_key: str) -> bool:
    update_row = await session.scalar(
        select(ProcessedUpdate).where(ProcessedUpdate.update_key == update_key)
    )
    if update_row is None:
        return False
    if update_row.status not in {"replied", "delivered"}:
        return False
    update_row.status = "delivered"
    update_row.completed_at = utcnow()
    if update_row.outbound_message_id is not None:
        await session.execute(
            update(Message)
            .where(Message.id == update_row.outbound_message_id)
            .values(status="delivered", sent_at=utcnow(), delivered_at=utcnow())
        )
    await session.flush()
    return True


async def list_conversation_messages(
    session: AsyncSession, conversation_id: int, limit: int
) -> list[Message]:
    rows = await session.scalars(
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.desc(), Message.id.desc())
        .limit(limit)
    )
    return list(reversed(rows.all()))


async def add_llm_run(
    session: AsyncSession,
    *,
    conversation_id: int,
    update_key: str,
    model_name: str,
    prompt_version: str,
    knowledge_version_id: int | None,
    retrieved_chunks: list[dict[str, object]],
    latency_ms: int | None,
    pipeline_latency_ms: int | None = None,
    queue_wait_ms: int | None = None,
    status: str,
    error_code: str | None = None,
    request_tokens: int | None = None,
    response_tokens: int | None = None,
) -> LLMRun:
    statement = (
        insert(LLMRun)
        .values(
            conversation_id=conversation_id,
            update_key=update_key,
            model_name=model_name,
            prompt_version=prompt_version,
            knowledge_version_id=knowledge_version_id,
            retrieved_chunks=retrieved_chunks,
            request_tokens=request_tokens,
            response_tokens=response_tokens,
            latency_ms=latency_ms,
            pipeline_latency_ms=pipeline_latency_ms,
            queue_wait_ms=queue_wait_ms,
            status=status,
            error_code=error_code,
        )
        .on_conflict_do_nothing(index_elements=[LLMRun.update_key])
        .returning(LLMRun)
    )
    inserted = await session.scalar(statement)
    if inserted is not None:
        return inserted
    existing = await session.scalar(select(LLMRun).where(LLMRun.update_key == update_key))
    if existing is None:
        raise RuntimeError("LLM run conflict without an existing row")
    return existing


async def add_feedback(
    session: AsyncSession,
    *,
    conversation_id: int,
    message_id: int | None,
    user_id: int,
    rating: int | None,
    comment: str | None = None,
) -> Feedback:
    feedback = Feedback(
        conversation_id=conversation_id,
        message_id=message_id,
        user_id=user_id,
        rating=rating,
        comment=comment,
    )
    session.add(feedback)
    await session.flush()
    return feedback


async def get_active_knowledge_version(
    session: AsyncSession,
) -> KnowledgeVersion | None:
    return await session.scalar(select(KnowledgeVersion).where(KnowledgeVersion.status == "active"))


async def get_latest_knowledge_refresh_job(
    session: AsyncSession,
) -> KnowledgeRefreshJob | None:
    return await session.scalar(
        select(KnowledgeRefreshJob).order_by(KnowledgeRefreshJob.id.desc()).limit(1)
    )


async def get_running_knowledge_refresh_job(
    session: AsyncSession,
) -> KnowledgeRefreshJob | None:
    return await session.scalar(
        select(KnowledgeRefreshJob)
        .where(KnowledgeRefreshJob.status.in_(["queued", "running"]))
        .order_by(KnowledgeRefreshJob.id.desc())
    )


async def get_knowledge_refresh_job(
    session: AsyncSession,
    job_id: int,
) -> KnowledgeRefreshJob | None:
    return await session.get(KnowledgeRefreshJob, job_id)


async def create_knowledge_refresh_job(
    session: AsyncSession,
    *,
    trigger: str,
    actor_max_user_id: int | None = None,
) -> tuple[KnowledgeRefreshJob, bool]:
    """Return a running job or create a new one under the database transaction lock."""

    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
        {"lock_key": "knowledge-refresh-job-start"},
    )
    running = await get_running_knowledge_refresh_job(session)
    if running is not None:
        return running, False
    job = KnowledgeRefreshJob(
        trigger=trigger,
        status="queued",
        stage="queued",
        actor_max_user_id=actor_max_user_id,
    )
    session.add(job)
    await session.flush()
    return job, True


async def mark_stale_knowledge_refresh_jobs_interrupted(session: AsyncSession) -> list[int]:
    stale = list(
        (
            await session.scalars(
                select(KnowledgeRefreshJob).where(
                    KnowledgeRefreshJob.status.in_(["queued", "running"])
                )
            )
        ).all()
    )
    now = utcnow()
    for job in stale:
        job.status = "interrupted"
        job.stage = "interrupted"
        job.error_code = "process_stopped"
        job.finished_at = now
    await session.flush()
    return [job.id for job in stale]


async def get_latest_interrupted_knowledge_refresh_job(
    session: AsyncSession,
) -> KnowledgeRefreshJob | None:
    return await session.scalar(
        select(KnowledgeRefreshJob)
        .where(
            KnowledgeRefreshJob.status == "interrupted",
            KnowledgeRefreshJob.error_code == "process_stopped",
        )
        .order_by(KnowledgeRefreshJob.id.desc())
        .limit(1)
    )
