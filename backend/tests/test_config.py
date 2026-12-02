from __future__ import annotations

import pytest

from backend.app.config import Settings, validate_runtime_settings
from backend.app.llm.client import build_llm


def test_database_url_is_built_from_parts() -> None:
    settings = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "POSTGRES_USER": "user",
            "POSTGRES_PASSWORD": "secret",
            "POSTGRES_HOST": "localhost",
            "POSTGRES_PORT": 5432,
            "POSTGRES_DB": "db",
            "DATABASE_URL": "",
        }
    )
    assert settings.sqlalchemy_url == "postgresql+asyncpg://user:secret@localhost:5432/db"
    assert settings.sync_database_url == "postgresql+psycopg://user:secret@localhost:5432/db"


def test_missing_llm_settings_are_reported_without_values() -> None:
    settings = Settings.model_validate(
        {"INTERNAL_API_TOKEN": "x" * 20, "DATABASE_URL": "postgresql+asyncpg://db"}
    )
    with pytest.raises(ValueError) as exc:
        validate_runtime_settings(settings, require_llm=True)
    message = str(exc.value)
    assert "YANDEX_CLOUD_API_KEY" in message
    assert "MODEL_NAME" in message
    assert "secret" not in message


def test_short_internal_token_is_rejected() -> None:
    with pytest.raises(ValueError):
        Settings.model_validate({"INTERNAL_API_TOKEN": "short"})


def test_admin_id_parses_and_blank_is_none() -> None:
    settings = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "ADMIN_ID": "123",
        }
    )
    blank = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "ADMIN_ID": "",
        }
    )

    assert settings.admin_id == 123
    assert settings.is_admin(123)
    assert not settings.is_admin(124)
    assert blank.admin_id is None
    assert not blank.is_admin(123)


def test_unknown_settings_are_ignored() -> None:
    settings = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "ADMIN_ID": "123",
            "UNKNOWN_SETTING": "ignored",
        }
    )

    assert settings.is_admin(123)
    assert not settings.is_admin(456)


def test_openapi_url_requires_https() -> None:
    with pytest.raises(ValueError, match="HTTPS"):
        Settings.model_validate(
            {
                "INTERNAL_API_TOKEN": "x" * 20,
                "HH_OPENAPI_URL": "http://example.com/openapi.yml",
            }
        )


def test_timeouts_are_independent() -> None:
    settings = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "BACKEND_HTTP_TIMEOUT_SECONDS": 20,
            "LLM_REQUEST_TIMEOUT_SECONDS": 110,
            "LLM_PIPELINE_TIMEOUT_SECONDS": 240,
        }
    )

    assert settings.backend_http_timeout_seconds == 20
    assert settings.effective_backend_http_timeout_seconds == 20
    assert settings.llm_request_timeout_seconds == 110
    assert settings.effective_llm_request_timeout_seconds == 110
    assert settings.llm_pipeline_timeout_seconds == 240


def test_llm_uses_request_timeout_not_backend_http_timeout() -> None:
    settings = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "MODEL_NAME": "gpt://folder/model",
            "YANDEX_CLOUD_FOLDER": "folder",
            "YANDEX_CLOUD_API_KEY": "key",
            "BACKEND_HTTP_TIMEOUT_SECONDS": 17,
            "LLM_REQUEST_TIMEOUT_SECONDS": 93,
        }
    )

    llm = build_llm(settings)

    assert llm.timeout == 93
    assert llm.timeout != settings.backend_http_timeout_seconds


def test_legacy_backend_timeout_remains_transport_only() -> None:
    settings = Settings.model_validate(
        {
            "INTERNAL_API_TOKEN": "x" * 20,
            "BACKEND_HTTP_TIMEOUT_SECONDS": 20,
            "BACKEND_TIMEOUT_SECONDS": 45,
        }
    )

    assert settings.effective_backend_http_timeout_seconds == 45
    assert settings.llm_request_timeout_seconds == 120
    assert settings.effective_llm_request_timeout_seconds == 45
