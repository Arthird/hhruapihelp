from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any

from llama_index.core.llms import ChatMessage
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.config import Settings
from backend.app.db import repositories as repo
from backend.app.logging import get_logger

logger = get_logger(__name__)

HISTORY_LIMIT = 12
MAX_REPLY_CHARS = 3900
DOCUMENTATION_BASE_URL = "https://api.hh.ru/openapi/redoc"
MAX_DOCUMENTATION_LINKS = 3


@dataclass
class Reply:
    text: str
    format: str = "markdown"
    attachments: list[dict[str, str]] = field(default_factory=list)


@dataclass
class UpdateResult:
    reply: Reply | None
    already_delivered: bool = False
    reset: bool = False
    status: str = "replied"
    retry_after_seconds: float | None = None


@dataclass
class AdminCommandResult:
    text: str
    reset: bool = False


@dataclass(frozen=True)
class PreparedMessage:
    update_key: str
    processed_update_id: int
    update_attempt: int
    conversation_id: int
    chat_db_id: int
    inbound_message_id: int
    question: str
    history: list[ChatMessage]


@dataclass(frozen=True)
class GeneratedReply:
    text: str
    attachments: list[dict[str, str]]
    sources: list[dict[str, object]]
    prompt_version: str
    knowledge_version_id: int | None
    latency_ms: int
    status: str
    error_code: str | None = None
    queue_wait_ms: int = 0
    pipeline_latency_ms: int = 0


API_INTENTS = {"api_question", "clarification"}


class UpdateService:
    def __init__(
        self,
        *,
        settings: Settings,
        agent_factory: Any,
        knowledge_sync: Any | None = None,
        session_factory: Any | None = None,
    ) -> None:
        self._settings = settings
        self._agent_factory = agent_factory
        self._knowledge_sync = knowledge_sync
        self._session_factory = session_factory
        self._conversation_locks: dict[int, asyncio.Lock] = {}
        self._conversation_locks_guard = asyncio.Lock()

    async def process(
        self,
        session: AsyncSession,
        *,
        update_key: str,
        payload: dict[str, Any],
    ) -> UpdateResult:
        update_type = str(payload["update_type"])
        update_timestamp = int(payload["update_timestamp"])

        reserved = await repo.reserve_update(
            session,
            update_key=update_key,
            update_type=update_type,
            update_timestamp=update_timestamp,
            lease_seconds=self._settings.update_processing_lease_seconds,
            max_attempts=self._settings.update_processing_max_attempts,
        )
        if reserved is None:
            return await self._replay(session, update_key)
        update_attempt = reserved.processing_attempts

        chat_payload = payload["chat"]
        user_payload = payload["user"]
        user = await repo.upsert_user(
            session,
            max_user_id=int(user_payload["id"]),
            first_name=user_payload.get("first_name"),
            last_name=user_payload.get("last_name"),
            username=user_payload.get("username"),
            is_bot=bool(user_payload.get("is_bot", False)),
            locale=payload.get("user_locale"),
        )
        if self._settings.admin_id == user.max_user_id and not user.is_admin:
            await repo.promote_admin(session, max_user_id=user.max_user_id)
            user.is_admin = True
            await session.flush()
        chat = await repo.upsert_chat(
            session,
            max_chat_id=int(chat_payload["id"]),
            chat_type=str(chat_payload["type"]),
            title=chat_payload.get("title"),
            added_by_user_id=user.id if update_type in {"bot_added", "bot_started"} else None,
        )

        if update_type in {"bot_removed", "dialog_removed"}:
            await repo.upsert_chat(
                session,
                max_chat_id=int(chat_payload["id"]),
                chat_type=str(chat_payload["type"]),
                title=chat_payload.get("title"),
                status="removed",
            )
            await repo.close_active_conversations(session, chat_id=chat.id, reason="removed")
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=None,
                status="ignored",
            )
            await session.commit()
            return UpdateResult(reply=None)

        if update_type in {"dialog_cleared", "bot_stopped"}:
            await repo.close_active_conversations(
                session, chat_id=chat.id, user_id=None, reason="cleared"
            )
            text = "Контекст очищен. Задайте новый вопрос по API HH.ru."
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=text,
                status="replied",
            )
            await session.commit()
            return UpdateResult(reply=Reply(text=text), reset=update_type == "dialog_cleared")

        if update_type == "bot_started":
            text = "Здравствуйте! Я Хеша, помогу с API HH.ru. Задайте вопрос."
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=text,
                status="replied",
            )
            await session.commit()
            return UpdateResult(reply=Reply(text=text))

        if user.is_bot:
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=None,
                status="ignored",
            )
            await session.commit()
            return UpdateResult(reply=None)

        if update_type == "message_callback":
            return await self._handle_callback(session, reserved, chat, user, payload)

        if update_type != "message_created":
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=None,
                status="ignored",
            )
            await session.commit()
            return UpdateResult(reply=None)

        message_payload = payload.get("message") or {}
        question = str(message_payload.get("text") or "").strip()
        if not question:
            await repo.complete_update(
                session,
                reserved,
                conversation_id=None,
                inbound_message_id=None,
                outbound_message_id=None,
                reply_text=None,
                status="ignored",
            )
            await session.commit()
            return UpdateResult(reply=None)

        conversation = await repo.get_or_create_active_conversation(
            session, chat_id=chat.id, user_id=user.id
        )
        inbound = await repo.add_inbound_message(
            session,
            conversation=conversation,
            chat_db_id=chat.id,
            user_db_id=user.id,
            max_message_id=message_payload.get("id"),
            update_key=update_key,
            text=question,
        )

        if question.startswith("/"):
            result = await self._handle_command(
                session,
                reserved,
                conversation,
                chat,
                user,
                question,
                inbound_message_id=inbound.id,
            )
            await session.commit()
            return result

        history = await self._history(session, conversation.id)
        prepared = PreparedMessage(
            update_key=update_key,
            processed_update_id=reserved.id,
            update_attempt=update_attempt,
            conversation_id=conversation.id,
            chat_db_id=chat.id,
            inbound_message_id=inbound.id,
            question=question,
            history=history,
        )

        # Phase 1 ends here. The session is closed before slow I/O when a factory is available.
        await session.commit()
        phase_started = time.monotonic()
        generation_started = int((time.monotonic() - phase_started) * 1000)
        generated = await self._generate(prepared)
        try:
            if self._session_factory is None:
                result = await self._finalize_message(
                    session,
                    prepared=prepared,
                    generated=generated,
                )
                await session.commit()
            else:
                await session.close()
                async with self._session_factory() as finalize_session:
                    try:
                        result = await self._finalize_message(
                            finalize_session,
                            prepared=prepared,
                            generated=generated,
                        )
                        await finalize_session.commit()
                    except Exception:
                        await finalize_session.rollback()
                        raise
        except Exception:
            await self._release_failed_lease(prepared, "finalization_failed")
            raise
        save_finished = int((time.monotonic() - phase_started) * 1000)
        logger.info(
            "update_pipeline_completed",
            update_key=prepared.update_key,
            conversation_id=prepared.conversation_id,
            queue_wait_ms=generated.queue_wait_ms,
            generation_ms=generated.latency_ms,
            total_ms=save_finished,
            pipeline_ms=generated.pipeline_latency_ms,
            save_ms=max(0, save_finished - generation_started - generated.pipeline_latency_ms),
            status=result.status,
        )
        return result

    async def process_with_sessions(
        self,
        *,
        session_factory: Any,
        update_key: str,
        payload: dict[str, Any],
    ) -> UpdateResult:
        """Compatibility helper for callers that own a session factory, not a session."""

        async with session_factory() as session:
            result = await self.process(
                session,
                update_key=update_key,
                payload=payload,
            )
            if session.is_active:
                await session.commit()
        return result

    async def _release_failed_lease(self, prepared: PreparedMessage, error_code: str) -> None:
        if self._session_factory is None:
            return
        update_status = "unknown"
        try:
            async with self._session_factory() as session:
                update_row = await session.get(repo.ProcessedUpdate, prepared.processed_update_id)
                if (
                    update_row is not None
                    and update_row.processing_attempts == prepared.update_attempt
                ):
                    update_status = update_row.status
                    if update_row.status != "failed":
                        await repo.expire_update_lease(session, update_row, error_code=error_code)
                        update_status = "queued"
                    await session.commit()
        except Exception:
            logger.exception(
                "update_lease_release_failed",
                update_key=prepared.update_key,
                update_id=prepared.processed_update_id,
            )
        finally:
            logger.info(
                "update_finalization_released",
                update_key=prepared.update_key,
                status=update_status,
                error_code=error_code,
            )

    async def _replay(self, session: AsyncSession, update_key: str) -> UpdateResult:
        try:
            await repo.recover_stale_updates(session)
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        row = await repo.get_update(session, update_key)
        if row is None:
            return UpdateResult(reply=None, status="unknown")
        if row.status == "processing":
            return UpdateResult(reply=None, status="processing", retry_after_seconds=1.0)
        if row.status == "failed":
            return UpdateResult(reply=None, status="failed")
        if row.status == "delivered":
            return UpdateResult(reply=None, already_delivered=True, status="delivered")
        return self._replay_result(row)

    async def status(self, session: AsyncSession, update_key: str) -> UpdateResult:
        return await self._replay(session, update_key)

    async def _conversation_lock(self, conversation_id: int) -> asyncio.Lock:
        async with self._conversation_locks_guard:
            return self._conversation_locks.setdefault(conversation_id, asyncio.Lock())

    async def _ensure_lease(self, prepared: PreparedMessage) -> None:
        if self._session_factory is None:
            return
        async with self._session_factory() as session:
            row = await session.get(repo.ProcessedUpdate, prepared.processed_update_id)
            if (
                row is None
                or row.status != "processing"
                or row.processing_attempts != prepared.update_attempt
            ):
                raise RuntimeError("update lease lost")

    async def _generate(self, prepared: PreparedMessage) -> GeneratedReply:
        budget = self._settings.llm_pipeline_timeout_seconds
        try:
            return await asyncio.wait_for(self._generate_serialized(prepared), timeout=budget)
        except TimeoutError:
            logger.error(
                "agent_pipeline_timeout",
                update_key=prepared.update_key,
                conversation_id=prepared.conversation_id,
                timeout_seconds=budget,
            )
            return self._generation_error_reply("TimeoutError")
        except Exception as exc:
            logger.error(
                "agent_failed",
                update_key=prepared.update_key,
                conversation_id=prepared.conversation_id,
                error=type(exc).__name__,
            )
            return self._generation_error_reply(type(exc).__name__)

    async def _generate_serialized(self, prepared: PreparedMessage) -> GeneratedReply:
        lock = await self._conversation_lock(prepared.conversation_id)
        pipeline_started = asyncio.get_running_loop().time()
        async with lock:
            elapsed = asyncio.get_running_loop().time() - pipeline_started
            remaining = self._settings.llm_pipeline_timeout_seconds - elapsed
            if remaining <= 0:
                raise TimeoutError
            result = await asyncio.wait_for(self._generate_locked(prepared), timeout=remaining)
            await self._ensure_lease(prepared)
            return replace(
                result,
                queue_wait_ms=int(elapsed * 1000),
                pipeline_latency_ms=int(
                    (asyncio.get_running_loop().time() - pipeline_started) * 1000
                ),
            )

    async def _generate_locked(self, prepared: PreparedMessage) -> GeneratedReply:
        history = prepared.history
        if self._session_factory is not None:
            # A short read-only transaction picks up the previous serialized answer.
            async with self._session_factory() as history_session:
                history = await self._history(history_session, prepared.conversation_id)
                await history_session.rollback()
        agent = await self._agent_factory()
        result = await agent.answer(question=prepared.question, history=history)
        documentation_links = self._documentation_links(
            result.documentation_links,
            include_fallback=_is_api_intent(result.intent),
        )
        text, attachments = self._format_for_max(
            result.text,
            documentation_links=documentation_links,
        )
        return GeneratedReply(
            text=text,
            attachments=attachments,
            sources=result.sources,
            prompt_version=result.prompt_version,
            knowledge_version_id=getattr(agent, "knowledge_version_id", None),
            latency_ms=result.latency_ms,
            status="success",
        )

    @staticmethod
    def _generation_error_reply(error_code: str) -> GeneratedReply:
        text = (
            "Не удалось получить ответ из базы знаний. Попробуйте переформулировать вопрос позже."
        )
        return GeneratedReply(
            text=text,
            attachments=[],
            sources=[],
            prompt_version="unknown",
            knowledge_version_id=None,
            latency_ms=0,
            status="error",
            error_code=error_code[:64],
        )

    async def _finalize_message(
        self,
        session: AsyncSession,
        *,
        prepared: PreparedMessage,
        generated: GeneratedReply,
    ) -> UpdateResult:
        update_row = await session.get(repo.ProcessedUpdate, prepared.processed_update_id)
        if update_row is None:
            return UpdateResult(reply=None, status="failed")
        claimed = await repo.claim_update_for_finalization(
            session,
            update_row,
            lease_seconds=self._settings.update_processing_lease_seconds,
            expected_attempt=prepared.update_attempt,
        )
        if not claimed:
            return UpdateResult(reply=None, status="processing", retry_after_seconds=1.0)
        conversation = await session.get(repo.Conversation, prepared.conversation_id)
        if conversation is None:
            await repo.mark_update_failed(session, update_row, "conversation_missing")
            return UpdateResult(reply=None, status="failed")
        if update_row.outbound_message_id is not None:
            return self._replay_result(update_row)
        await repo.add_llm_run(
            session,
            conversation_id=prepared.conversation_id,
            update_key=prepared.update_key,
            model_name=self._settings.model_name,
            prompt_version=generated.prompt_version,
            knowledge_version_id=generated.knowledge_version_id,
            retrieved_chunks=generated.sources,
            latency_ms=generated.latency_ms,
            pipeline_latency_ms=generated.pipeline_latency_ms,
            queue_wait_ms=generated.queue_wait_ms,
            status=generated.status,
            error_code=generated.error_code,
        )
        outbound = await repo.add_outbound_message(
            session,
            conversation=conversation,
            chat_db_id=prepared.chat_db_id,
            text=generated.text,
        )
        await repo.complete_update(
            session,
            update_row,
            conversation_id=prepared.conversation_id,
            inbound_message_id=prepared.inbound_message_id,
            outbound_message_id=outbound.id,
            reply_text=generated.text,
            reply_attachments=generated.attachments,
            status="replied",
            queue_wait_ms=generated.queue_wait_ms,
            generation_ms=generated.latency_ms,
        )
        return UpdateResult(
            reply=Reply(text=generated.text, attachments=generated.attachments),
            status="replied",
        )

    @staticmethod
    def _replay_result(row: repo.ProcessedUpdate) -> UpdateResult:
        if row.status == "delivered":
            return UpdateResult(reply=None, already_delivered=True, status=row.status)
        if row.reply_text is None:
            return UpdateResult(reply=None, status=row.status)
        return UpdateResult(
            reply=Reply(
                text=row.reply_text,
                format=row.reply_format or "markdown",
                attachments=row.reply_attachments or [],
            ),
            reset=row.update_type == "dialog_cleared",
            status=row.status,
        )

    async def _handle_command(
        self,
        session: AsyncSession,
        reserved: repo.ProcessedUpdate,
        conversation: repo.Conversation,
        chat: repo.MaxChat,
        user: repo.MaxUser,
        question: str,
        inbound_message_id: int | None = None,
    ) -> UpdateResult:
        command = question.split(maxsplit=1)[0].lower()
        admin_result = await self._handle_admin_command(session, conversation, question)
        if admin_result is not None:
            return await self._complete_command(
                session,
                reserved=reserved,
                conversation=conversation,
                chat=chat,
                text=admin_result.text,
                reset=admin_result.reset,
                inbound_message_id=inbound_message_id,
            )

        is_admin = await repo.is_admin(session, conversation.user.max_user_id)
        if command in {"/start", "/help"}:
            lines = [
                "Я помогаю с API HH.ru: методы, параметры, ошибки и примеры кода.",
                "Очистить контекст: /clear.",
            ]
            if is_admin:
                lines.extend(
                    [
                        "",
                        "Администратору доступно:",
                        "/sync — запустить обновление базы знаний.",
                        "/sync_status — проверить состояние обновления.",
                        "/admin_list — показать администраторов.",
                        "/admin_add <max_user_id> — добавить администратора.",
                        "/admin_remove <max_user_id> — удалить администратора.",
                    ]
                )
            text = "\n".join(lines)
        elif command == "/clear":
            return await self._complete_command(
                session,
                reserved=reserved,
                conversation=conversation,
                chat=chat,
                text="Контекст очищен. Задайте новый вопрос.",
                reset=True,
            )
        elif command == "/am_i_admin":
            text = f"{is_admin}, id: {user.max_user_id}"
        elif command == "/update_knowledge" and is_admin:
            text = "Этой ф-ии пока нет :/"
        else:
            text = "Неизвестная команда. Доступны /start, /help и /clear."
        return await self._complete_command(
            session,
            reserved=reserved,
            conversation=conversation,
            chat=chat,
            text=text,
        )

    async def _handle_admin_command(
        self,
        session: AsyncSession,
        conversation: repo.Conversation,
        question: str,
    ) -> AdminCommandResult | None:
        command = question.split(maxsplit=1)[0].lower()
        if command not in {"/sync", "/sync_status", "/admin_list", "/admin_add", "/admin_remove"}:
            return None
        if not await repo.is_admin(session, conversation.user.max_user_id):
            return AdminCommandResult(text="Недостаточно прав.")

        if command == "/admin_list":
            admins = await repo.list_admins(session)
            lines = ["Администраторы:"]
            for admin in admins:
                suffix = " (bootstrap)" if admin.is_bootstrap else ""
                lines.append(f"{admin.max_user_id}{suffix}")
            return AdminCommandResult(text="\n".join(lines))

        if command == "/sync_status":
            job = await repo.get_latest_knowledge_refresh_job(session)
            if job is None:
                return AdminCommandResult(text="Обновлений знаний ещё не было.")
            lines = [
                f"Статус: {job.status}",
                f"Этап: {job.stage}",
                f"Попытка: {job.attempt}",
                f"Запуск: {job.trigger}",
            ]
            if job.yaml_sha256:
                lines.append(f"YAML SHA-256: {job.yaml_sha256}")
            if job.markdown_sha256:
                lines.append(f"Markdown SHA-256: {job.markdown_sha256}")
            if job.previous_version_id is not None:
                lines.append(f"Предыдущая версия: {job.previous_version_id}")
            if job.new_version_id is not None:
                lines.append(f"Новая версия: {job.new_version_id}")
            if job.started_at is not None:
                lines.append(f"Начало: {job.started_at:%Y-%m-%d %H:%M:%S UTC}")
            if job.finished_at is not None:
                lines.append(f"Завершение: {job.finished_at:%Y-%m-%d %H:%M:%S UTC}")
            if job.error_code:
                lines.append(f"Ошибка: {job.error_code}")
            return AdminCommandResult(text="\n".join(lines))

        if command in {"/admin_add", "/admin_remove"}:
            parts = question.split(maxsplit=1)
            if len(parts) != 2:
                return AdminCommandResult(text=f"Использование: {command} <max_user_id>")
            try:
                max_user_id = int(parts[1].strip())
            except ValueError:
                return AdminCommandResult(
                    text="MAX user ID должен быть целым положительным числом."
                )
            if max_user_id <= 0:
                return AdminCommandResult(
                    text="MAX user ID должен быть целым положительным числом."
                )
            if command == "/admin_add":
                try:
                    await repo.add_admin(
                        session,
                        max_user_id=max_user_id,
                        created_by_max_user_id=conversation.user.max_user_id,
                    )
                except ValueError:
                    return AdminCommandResult(text="Этот пользователь уже администратор.")
                return AdminCommandResult(text=f"Администратор {max_user_id} добавлен.")
            try:
                removed = await repo.remove_admin(session, max_user_id=max_user_id)
            except ValueError as exc:
                return AdminCommandResult(text=str(exc))
            return AdminCommandResult(
                text=(
                    f"Администратор {max_user_id} удалён."
                    if removed
                    else "Администратор с таким MAX user ID не найден."
                )
            )

        if self._knowledge_sync is None:
            return AdminCommandResult(text="Фоновый сервис знаний недоступен.")
        if command == "/sync":
            started, job = await self._knowledge_sync.start_with_status(
                trigger="command",
                actor_max_user_id=conversation.user.max_user_id,
            )
            if started:
                text = (
                    f"Обновление знаний запущено. Job ID: {job.id}. "
                    "Проверить состояние: /sync_status."
                )
            elif job.status in {"queued", "running"}:
                text = f"Обновление уже выполняется. Job ID: {job.id}. Проверить: /sync_status."
            elif job.status == "succeeded":
                text = (
                    f"Последнее обновление уже завершено. Job ID: {job.id}. "
                    "Проверить: /sync_status."
                )
            else:
                text = (
                    f"Последнее обновление завершилось со статусом {job.status}. "
                    f"Job ID: {job.id}. Повторите /sync для новой попытки."
                )
            return AdminCommandResult(text=text)
        return AdminCommandResult(text="Состояние обновления временно недоступно.")

    async def _complete_command(
        self,
        session: AsyncSession,
        *,
        reserved: repo.ProcessedUpdate,
        conversation: repo.Conversation,
        chat: repo.MaxChat,
        text: str,
        reset: bool = False,
        inbound_message_id: int | None = None,
    ) -> UpdateResult:
        if reset:
            await repo.close_active_conversations(
                session, chat_id=chat.id, user_id=conversation.user_id, reason="command"
            )
        outbound = await repo.add_outbound_message(
            session, conversation=conversation, chat_db_id=chat.id, text=text
        )
        await repo.complete_update(
            session,
            reserved,
            conversation_id=conversation.id,
            inbound_message_id=inbound_message_id,
            outbound_message_id=outbound.id,
            reply_text=text,
            status="replied",
        )
        return UpdateResult(reply=Reply(text=text), reset=reset)

    async def _handle_callback(
        self,
        session: AsyncSession,
        reserved: repo.ProcessedUpdate,
        chat: repo.MaxChat,
        user: repo.MaxUser,
        payload: dict[str, Any],
    ) -> UpdateResult:
        callback = payload.get("callback") or {}
        action = str(callback.get("payload") or "")
        conversation = await repo.get_or_create_active_conversation(
            session, chat_id=chat.id, user_id=user.id
        )
        if action == "clear":
            await repo.close_active_conversations(
                session, chat_id=chat.id, user_id=user.id, reason="cleared"
            )
            text = "Контекст очищен."
        elif action.startswith("feedback:"):
            rating = 1 if action.endswith("positive") else -1
            await repo.add_feedback(
                session,
                conversation_id=conversation.id,
                message_id=None,
                user_id=user.id,
                rating=rating,
            )
            text = "Спасибо за оценку."
        else:
            text = "Действие не распознано."
        await repo.complete_update(
            session,
            reserved,
            conversation_id=conversation.id,
            inbound_message_id=None,
            outbound_message_id=None,
            reply_text=text,
        )
        return UpdateResult(reply=Reply(text=text))

    async def _history(self, session: AsyncSession, conversation_id: int) -> list[ChatMessage]:
        messages = await repo.list_conversation_messages(session, conversation_id, HISTORY_LIMIT)
        return [
            ChatMessage(
                role="user" if item.direction == "inbound" else "assistant",
                content=item.text,
            )
            for item in messages[:-1]
        ]

    @staticmethod
    def _documentation_links(links: list[str], *, include_fallback: bool) -> list[str]:
        valid: list[str] = []
        for url in links:
            if url.startswith(f"{DOCUMENTATION_BASE_URL}#") and url not in valid:
                valid.append(url)
        if valid:
            return valid[:MAX_DOCUMENTATION_LINKS]
        return [DOCUMENTATION_BASE_URL] if include_fallback else []

    @classmethod
    def _truncate_reply(cls, text: str, *, reserved_chars: int = 0) -> str:
        available = MAX_REPLY_CHARS - reserved_chars
        if available < 1:
            raise ValueError("documentation footer exceeds MAX reply limit")
        if len(text) > available:
            return text[: max(available - 1, 0)].rstrip() + "…"
        return text

    @classmethod
    def _format_for_max(
        cls,
        text: str,
        *,
        documentation_links: list[str] | None = None,
    ) -> tuple[str, list[dict[str, str]]]:
        links = cls._documentation_links(documentation_links or [], include_fallback=False)
        attachments: list[dict[str, str]] = []
        normalized = _strip_markdown_lists(text)

        def replace_code(match: re.Match[str]) -> str:
            language = match.group(1).strip().lower()
            code = match.group(2).rstrip("\n")
            if "\n" not in code:
                return f"`{code.strip()}`"
            attachment_index = len(attachments) + 1
            extension = _extension_for(language)
            filename = f"example-{attachment_index}.{extension}"
            attachments.append(
                {
                    "type": "file",
                    "filename": filename,
                    "mime_type": _mime_for(extension),
                    "content": code,
                }
            )
            return f"Пример кода: {filename} (во вложении)."

        normalized = CODE_BLOCK_RE.sub(replace_code, normalized)
        normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
        footer = "\n".join(f"Документация: {url}" for url in links)
        if not footer:
            return cls._truncate_reply(normalized), attachments

        available = MAX_REPLY_CHARS - len(footer) - 2
        if available < 1:
            raise ValueError("documentation footer exceeds MAX reply limit")
        body = normalized
        if len(normalized) + len(footer) + 2 > MAX_REPLY_CHARS:
            body = normalized[: max(available - 1, 0)].rstrip() + "…"
        return f"{body}\n\n{footer}", attachments


def _is_api_intent(intent: str) -> bool:
    return intent in API_INTENTS


CODE_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")


def _strip_markdown_lists(text: str) -> str:
    lines: list[str] = []
    in_code = False
    for raw_line in text.splitlines():
        if raw_line.strip().startswith("```"):
            in_code = not in_code
            lines.append(raw_line)
            continue
        if in_code:
            lines.append(raw_line)
            continue
        item = LIST_ITEM_RE.match(raw_line)
        if item:
            lines.append(item.group(1).strip())
        else:
            lines.append(raw_line)
    return "\n".join(lines)


def _extension_for(language: str) -> str:
    return {
        "python": "py",
        "py": "py",
        "javascript": "js",
        "js": "js",
        "typescript": "ts",
        "ts": "ts",
        "json": "json",
        "bash": "sh",
        "shell": "sh",
        "sh": "sh",
        "http": "http",
        "sql": "sql",
        "java": "java",
        "go": "go",
        "ruby": "rb",
        "php": "php",
    }.get(language, "txt")


def _mime_for(extension: str) -> str:
    return {
        "py": "text/x-python",
        "js": "text/javascript",
        "ts": "text/typescript",
        "json": "application/json",
        "sh": "text/x-shellscript",
        "http": "text/plain",
        "sql": "application/sql",
        "java": "text/x-java-source",
        "go": "text/x-go",
        "rb": "text/x-ruby",
        "php": "text/x-php",
        "txt": "text/plain",
    }.get(extension, "text/plain")
