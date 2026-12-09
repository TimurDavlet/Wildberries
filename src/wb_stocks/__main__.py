from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence

import uvicorn
from pydantic import ValidationError

from .config import Settings
from .logging_config import configure_logging
from .repository import Repository
from .sync import SyncService
from .wb_client import WBClient


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Синхронизация FBS-остатков Wildberries")
    parser.add_argument(
        "--once",
        action="store_true",
        help="выполнить ровно один проход и завершить процесс",
    )
    return parser


async def run_once(settings: Settings) -> int:
    logger = configure_logging(settings)
    repository = Repository(settings.database_path, history_limit=settings.run_history_limit)
    client = WBClient(settings, logger=logger) if settings.token else None
    service = SyncService(settings, repository, client, logger=logger)
    try:
        result = await service.run_once()
        return 0 if result["status"] == "success" else 2
    finally:
        if client is not None:
            await client.close()
        repository.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = Settings()
    except ValidationError:
        print("Ошибка конфигурации: проверьте переменные окружения и .env", file=sys.stderr)
        return 2

    if args.once:
        try:
            return asyncio.run(run_once(settings))
        except Exception:
            logger = logging.getLogger("wb_stocks")
            if logger.handlers:
                logger.exception("Непредвиденная внутренняя ошибка")
            else:
                print("Непредвиденная внутренняя ошибка", file=sys.stderr)
            return 1

    from .web import create_app

    uvicorn.run(
        create_app(settings),
        host=settings.app_host,
        port=settings.app_port,
        log_config=None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
