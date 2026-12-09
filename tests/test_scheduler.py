from __future__ import annotations

import asyncio
import time

from wb_stocks.config import Settings
from wb_stocks.scheduler import Scheduler


class SlowService:
    def __init__(self) -> None:
        self.wb_client = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.run_count = 0

    @property
    def is_active(self) -> bool:
        return self.started.is_set() and not self.release.is_set()

    async def run_once(self):
        self.run_count += 1
        self.started.set()
        await self.release.wait()
        return {"status": "success"}


async def test_scheduler_reports_backlog_and_coalesces_missed_ticks() -> None:
    config = Settings(
        _env_file=None,
        scheduler_enabled=True,
        schedule_interval_seconds=0.02,
    )
    service = SlowService()
    scheduler = Scheduler(config, service)
    scheduler.start()
    await asyncio.wait_for(service.started.wait(), timeout=1)
    await asyncio.sleep(0.07)

    active_status = scheduler.status()
    service.release.set()
    for _attempt in range(100):
        if scheduler.skipped_runs:
            break
        await asyncio.sleep(0.01)
    await scheduler.stop()

    assert active_status["overdue_seconds"] > 0
    assert scheduler.skipped_runs >= 1
    assert service.run_count >= 1
    assert scheduler.status()["next_run_at"] is not None


async def test_disabled_scheduler_has_no_backlog() -> None:
    config = Settings(_env_file=None, scheduler_enabled=False)
    scheduler = Scheduler(config, SlowService())
    scheduler._next_due = time.monotonic() - 10

    assert scheduler.status()["overdue_seconds"] == 0
    assert scheduler.status()["next_run_at"] is None
    await scheduler.stop()
