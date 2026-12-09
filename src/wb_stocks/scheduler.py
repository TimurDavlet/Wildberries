from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from .config import Settings
from .exceptions import RunAlreadyRunning
from .logging_config import log_event, redact
from .models import utc_now
from .sync import SyncService


class Scheduler:
    def __init__(
        self,
        settings: Settings,
        service: SyncService,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.settings = settings
        self.service = service
        self.logger = logger or logging.getLogger("wb_stocks")
        self._task: asyncio.Task[None] | None = None
        self._next_due = time.monotonic()
        self.skipped_runs = 0

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._next_due = time.monotonic()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None

    def status(self) -> dict[str, Any]:
        remaining = self._next_due - time.monotonic()
        next_run_at = None
        if self.settings.scheduler_enabled:
            next_run_at = (utc_now() + timedelta(seconds=max(0, remaining))).isoformat()
        overdue = max(0.0, -remaining) if self.settings.scheduler_enabled else 0.0
        return {
            "enabled": self.settings.scheduler_enabled,
            "interval_seconds": self.settings.schedule_interval_seconds,
            "next_run_at": next_run_at,
            "overdue_seconds": round(overdue, 3),
            "skipped_runs": self.skipped_runs,
        }

    async def _loop(self) -> None:
        interval = self.settings.schedule_interval_seconds
        while True:
            await asyncio.sleep(max(0.0, self._next_due - time.monotonic()))
            if self.service.is_active:
                self.skipped_runs += 1
                log_event(self.logger, logging.WARNING, "scheduler_run_coalesced")
            else:
                try:
                    await self.service.run_once()
                except RunAlreadyRunning:
                    self.skipped_runs += 1
                except Exception as exc:
                    token = self.service.wb_client.token if self.service.wb_client else None
                    log_event(
                        self.logger,
                        logging.ERROR,
                        "scheduler_run_failed",
                        error=redact(str(exc), token),
                    )
            now = time.monotonic()
            missed = int(max(0.0, (now - self._next_due) / interval))
            if missed:
                self.skipped_runs += missed
                log_event(
                    self.logger,
                    logging.WARNING,
                    "scheduler_backlog",
                    skipped_runs=missed,
                    overdue_seconds=round(now - self._next_due, 3),
                )
            self._next_due += interval * (missed + 1)
