from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class MaxUserPayload(BaseModel):
    id: int = Field(gt=0)
    first_name: str | None = None
    last_name: str | None = None
    username: str | None = None
    is_bot: bool = False


class MaxChatPayload(BaseModel):
    id: int = Field(gt=0)
    type: Literal["dialog", "chat", "channel"]
    title: str | None = None


class MaxMessagePayload(BaseModel):
    id: str | None = None
    text: str = ""
    timestamp: int | None = None

    @field_validator("text")
    @classmethod
    def limit_text(cls, value: str) -> str:
        if len(value) > 4000:
            raise ValueError("message text exceeds MAX limit of 4000 characters")
        return value


class CallbackPayload(BaseModel):
    callback_id: str
    payload: str = ""
    timestamp: int | None = None


class UpdateIn(BaseModel):
    update_type: str
    update_timestamp: int
    user_locale: str | None = None
    chat: MaxChatPayload
    user: MaxUserPayload
    message: MaxMessagePayload | None = None
    callback: CallbackPayload | None = None


class AttachmentOut(BaseModel):
    type: Literal["file"] = "file"
    filename: str
    mime_type: str
    content: str


class ReplyOut(BaseModel):
    text: str
    format: Literal["markdown", "html"] = "markdown"
    attachments: list[AttachmentOut] = Field(default_factory=list)


class UpdateOut(BaseModel):
    reply: ReplyOut | None = None
    already_delivered: bool = False
    reset: bool = False
    status: Literal[
        "queued", "processing", "replied", "delivered", "failed", "ignored", "unknown"
    ] = "replied"
    retry_after_seconds: float | None = None


class DeliveredOut(BaseModel):
    delivered: bool


class ClearOut(BaseModel):
    closed: int


class AdminOut(BaseModel):
    max_user_id: int
    is_bootstrap: bool
    created_by_max_user_id: int | None = None


class AdminListOut(BaseModel):
    admins: list[AdminOut]


class AdminAddIn(BaseModel):
    actor_max_user_id: int = Field(gt=0)
    max_user_id: int = Field(gt=0)


KnowledgeRefreshStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "failed",
    "interrupted",
]


class KnowledgeRefreshOut(BaseModel):
    started: bool
    already_running: bool
    job_id: int
    status: KnowledgeRefreshStatus
    stage: str


class KnowledgeStatusOut(BaseModel):
    job_id: int | None = None
    trigger: str | None = None
    status: KnowledgeRefreshStatus | None = None
    stage: str | None = None
    attempt: int | None = None
    actor_max_user_id: int | None = None
    yaml_sha256: str | None = None
    markdown_sha256: str | None = None
    previous_version_id: int | None = None
    new_version_id: int | None = None
    error_code: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class HealthOut(BaseModel):
    status: Literal["ok", "degraded"]
    database: bool
    knowledge_version_id: int | None = None
    knowledge_refresh_status: str | None = None


class ReadinessOut(BaseModel):
    status: Literal["ok", "degraded"]
    database: bool
    active_knowledge_version_id: int | None = None
    refresh_status: str | None = None


class AdminStatusOut(BaseModel):
    is_admin: bool


class AdminCommandAckIn(BaseModel):
    actor_max_user_id: int = Field(gt=0)
    update_type: str
    update_timestamp: int
    update_key: str = Field(min_length=1, max_length=255)
