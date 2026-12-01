from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.app.config import Settings
from backend.app.knowledge.refresh import KnowledgeSyncService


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
