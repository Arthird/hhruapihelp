from __future__ import annotations

import argparse
import asyncio

from backend.app.config import (
    ensure_database_url,
    get_settings,
    validate_runtime_settings,
)
from backend.app.knowledge.refresh import sha256_file
from backend.app.logging import configure_logging, get_logger

logger = get_logger(__name__)


async def sync(*, force: bool, skip_activation: bool) -> None:
    settings = get_settings()
    validate_runtime_settings(settings, require_llm=True)
    ensure_database_url(settings)
    if not settings.resolved_knowledge_source_path.exists():
        raise FileNotFoundError(
            f"Knowledge source not found: {settings.resolved_knowledge_source_path}"
        )
    logger.info(
        "knowledge_cli_started",
        force=force,
        skip_activation=skip_activation,
        checksum=sha256_file(settings.resolved_knowledge_source_path),
    )
    logger.warning(
        "knowledge_cli_refresh_through_backend",
        detail="Use /internal/v1/knowledge/refresh for download, conversion and activation",
    )
    if force or skip_activation:
        logger.info("knowledge_cli_flags_are_managed_by_backend_job", force=force)


async def run(force: bool, skip_activation: bool) -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    await sync(force=force, skip_activation=skip_activation)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build or refresh the HH API vector index")
    parser.add_argument("--force", action="store_true", help="Reindex even if checksum matches")
    parser.add_argument(
        "--skip-activation",
        action="store_true",
        help="Build a new version without switching the active index",
    )
    args = parser.parse_args()
    try:
        asyncio.run(run(args.force, args.skip_activation))
    except Exception as exc:
        logger.error("knowledge_sync_failed", error=type(exc).__name__, detail=str(exc))
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
