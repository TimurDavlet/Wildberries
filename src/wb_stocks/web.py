from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .config import Settings
from .exceptions import RunAlreadyRunning
from .logging_config import configure_logging
from .repository import Repository
from .scheduler import Scheduler
from .sync import SyncService
from .wb_client import WBClient

_MSK = timezone(timedelta(hours=3), name="MSK")


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _format_msk(value: str | None) -> str | None:
    parsed = _parse_time(value)
    if parsed is None:
        return None
    return parsed.astimezone(_MSK).strftime("%d.%m.%Y %H:%M:%S MSK")


def build_status(app: FastAPI) -> dict[str, Any]:
    repository: Repository = app.state.repository
    service: SyncService = app.state.service
    scheduler: Scheduler = app.state.scheduler
    last_run = repository.get_last_run()
    if last_run is not None:
        started = _parse_time(last_run["started_at"])
        finished = _parse_time(last_run["finished_at"])
        ended = finished or datetime.now(UTC)
        duration = max(0.0, (ended - started).total_seconds()) if started else 0.0
        last_run["duration_seconds"] = round(duration, 3)
        last_run["lag_seconds"] = round(
            max(0.0, duration - scheduler.settings.schedule_interval_seconds),
            3,
        )
        last_run["started_at_msk"] = _format_msk(last_run["started_at"])
        last_run["finished_at_msk"] = _format_msk(last_run["finished_at"])
        items = repository.get_items(last_run["run_id"])
    else:
        items = []
    scheduler_status = scheduler.status()
    return {
        "service": {
            "status": "ok",
            "active_run": service.is_active,
            "token_configured": bool(service.settings.token),
            "scheduler": scheduler_status,
        },
        "last_run": last_run,
        "items": items,
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger = configure_logging(app_settings)
        repository = Repository(
            app_settings.database_path,
            history_limit=app_settings.run_history_limit,
        )
        client = WBClient(app_settings, logger=logger) if app_settings.token else None
        service = SyncService(app_settings, repository, client, logger=logger)
        scheduler = Scheduler(app_settings, service, logger=logger)
        app.state.repository = repository
        app.state.service = service
        app.state.scheduler = scheduler
        if app_settings.scheduler_enabled:
            scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            background = service._background_task
            if background is not None and not background.done():
                background.cancel()
                try:
                    await background
                except asyncio.CancelledError:
                    pass
            if client is not None:
                await client.close()
            repository.close()

    app = FastAPI(title="Сервис остатков Wildberries", lifespan=lifespan)
    package_dir = Path(__file__).resolve().parent
    templates = Jinja2Templates(directory=str(package_dir / "templates"))
    app.mount(
        "/static",
        StaticFiles(directory=str(package_dir / "static")),
        name="static",
    )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context=build_status(app),
        )

    @app.get("/api/status")
    async def api_status() -> dict[str, Any]:
        return build_status(app)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/runs", status_code=status.HTTP_202_ACCEPTED)
    async def start_run() -> JSONResponse:
        try:
            app.state.service.start_background()
        except RunAlreadyRunning as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"status": "running", "error": str(exc)},
            )
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"status": "accepted"},
        )

    return app
