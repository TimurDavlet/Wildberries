from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .catalog import build_catalog
from .config import Settings
from .csv_source import CsvReader
from .exceptions import (
    CatalogError,
    ConfigurationError,
    RunAlreadyRunning,
    WBRequestError,
)
from .logging_config import log_event, redact
from .models import ItemState, RunSummary, StockItem, iso_utc
from .repository import Repository
from .wb_client import WBClient


@dataclass(slots=True)
class DesiredValue:
    amount: int
    revision: int = 1
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class SyncService:
    def __init__(
        self,
        settings: Settings,
        repository: Repository,
        wb_client: WBClient | None,
        *,
        csv_reader: CsvReader | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.wb_client = wb_client
        self.csv_reader = csv_reader or CsvReader.from_settings(settings)
        self.logger = logger or logging.getLogger("wb_stocks")
        self._run_lock = asyncio.Lock()
        self._background_task: asyncio.Task[dict[str, Any]] | None = None
        self._desired: dict[int, DesiredValue] = {}
        self._item_locks: dict[int, asyncio.Lock] = {}

    @property
    def is_active(self) -> bool:
        background_active = self._background_task is not None and not self._background_task.done()
        return self._run_lock.locked() or background_active

    def start_background(self) -> asyncio.Task[dict[str, Any]]:
        if self.is_active:
            raise RunAlreadyRunning("Проход уже выполняется")
        self._background_task = asyncio.create_task(self.run_once())
        self._background_task.add_done_callback(self._consume_background_result)
        return self._background_task

    def revise(self, chrt_id: int, amount: int) -> int:
        if amount < 0:
            raise ValueError("amount must be non-negative")
        state = self._desired.get(chrt_id)
        if state is None:
            state = DesiredValue(amount=amount)
            self._desired[chrt_id] = state
        else:
            state.amount = amount
            state.revision += 1
        state.changed.set()
        return state.revision

    async def run_once(self) -> dict[str, Any]:
        if self._run_lock.locked():
            raise RunAlreadyRunning("Проход уже выполняется")
        async with self._run_lock:
            return await self._run()

    async def _run(self) -> dict[str, Any]:
        run_id = uuid4().hex
        started_at = iso_utc()
        snapshot = await asyncio.to_thread(self.csv_reader.read)
        log_event(
            self.logger,
            logging.INFO,
            "csv_read",
            run_id=run_id,
            path=str(self.settings.stocks_file),
            source=snapshot.source,
            items=len(snapshot.items),
            errors=snapshot.errors,
        )
        self.repository.start_run(
            RunSummary(run_id=run_id, started_at=started_at, source=snapshot.source)
        )
        log_event(
            self.logger,
            logging.INFO,
            "run_started",
            run_id=run_id,
            started_at=started_at,
            source=snapshot.source,
        )

        if snapshot.source == "invalid":
            error = redact("; ".join(snapshot.errors), self.settings.token)
            return self._finish(run_id, error=error)
        if self.wb_client is None:
            return self._finish(
                run_id,
                error="WB_TOKEN не задан. Запросы к WB не выполнялись.",
            )

        try:
            warehouse_id = await self.wb_client.select_warehouse(run_id=run_id)
            self.repository.set_warehouse(run_id, warehouse_id)
            cards = await self.wb_client.list_cards(run_id=run_id)
            catalog = build_catalog(cards)
            log_event(
                self.logger,
                logging.INFO,
                "catalog_loaded",
                run_id=run_id,
                cards=len(cards),
                chrt_ids=len(catalog.chrt_ids),
                barcodes=len(catalog.barcode_to_chrt),
            )

            items: list[ItemState] = []
            operations: list[ItemState] = []
            if snapshot.zero_all:
                for chrt_id in sorted(catalog.chrt_ids):
                    barcode = catalog.barcode_for(chrt_id)
                    item = ItemState(
                        item_key=f"chrt:{chrt_id}",
                        barcode=barcode,
                        chrt_id=chrt_id,
                        desired_amount=0,
                    )
                    items.append(item)
                    operations.append(item)
            else:
                items_by_chrt: dict[int, list[StockItem]] = {}
                for stock_item in snapshot.items:
                    chrt_id = catalog.barcode_to_chrt.get(stock_item.barcode)
                    if chrt_id is None:
                        items.append(
                            ItemState(
                                item_key=f"barcode:{stock_item.barcode}",
                                barcode=stock_item.barcode,
                                chrt_id=None,
                                desired_amount=stock_item.amount,
                                status="failed",
                                last_error="Баркод отсутствует в каталоге WB",
                            )
                        )
                        continue
                    items_by_chrt.setdefault(chrt_id, []).append(stock_item)

                for chrt_id, chrt_items in items_by_chrt.items():
                    amount = sum(stock_item.amount for stock_item in chrt_items)
                    if len(chrt_items) > 1:
                        log_event(
                            self.logger,
                            logging.INFO,
                            "stock_amounts_combined",
                            run_id=run_id,
                            chrt_id=chrt_id,
                            barcodes=[stock_item.barcode for stock_item in chrt_items],
                            amounts=[stock_item.amount for stock_item in chrt_items],
                            amount=amount,
                        )
                    stock_item = chrt_items[0]
                    item = ItemState(
                        item_key=f"chrt:{chrt_id}",
                        barcode=stock_item.barcode,
                        chrt_id=chrt_id,
                        desired_amount=amount,
                    )
                    items.append(item)
                    operations.append(item)

                for problem in snapshot.problems:
                    items.append(
                        ItemState(
                            item_key=f"problem:{problem.line}",
                            barcode=problem.barcode,
                            chrt_id=catalog.barcode_to_chrt.get(problem.barcode),
                            desired_amount=None,
                            status="failed",
                            last_error=(
                                "Требуется ручная обработка! " + problem.format()
                            ),
                        )
                    )

            self.repository.add_items(run_id, items)
            for item in operations:
                assert item.chrt_id is not None and item.desired_amount is not None
                self.revise(item.chrt_id, item.desired_amount)
            await asyncio.gather(
                *(
                    self._update_item(run_id, warehouse_id, item)
                    for item in operations
                )
            )
            if snapshot.problems:
                log_event(
                    self.logger,
                    logging.WARNING,
                    "manual_processing_required",
                    run_id=run_id,
                    message=(
                        f"Пропущено строк: {len(snapshot.problems)}. "
                        "Эти позиции необходимо обработать вручную!"
                    ),
                    problems=snapshot.errors,
                )
            return self._finish(run_id)
        except (ConfigurationError, CatalogError, WBRequestError) as exc:
            error = redact(str(exc), self.wb_client.token)
            log_event(self.logger, logging.ERROR, "run_failed", run_id=run_id, error=error)
            return self._finish(run_id, error=error)
        except Exception as exc:
            error = redact(str(exc), self.wb_client.token)
            log_event(self.logger, logging.ERROR, "run_failed", run_id=run_id, error=error)
            self._finish(run_id, error=error)
            raise

    def _finish(self, run_id: str, *, error: str | None = None) -> dict[str, Any]:
        safe_error = redact(error, self.settings.token) if error is not None else None
        result = self.repository.finish_run(run_id, error=safe_error)
        log_event(self.logger, logging.INFO, "run_finished", **result)
        return result

    async def _update_item(
        self,
        run_id: str,
        warehouse_id: int,
        item: ItemState,
    ) -> None:
        assert self.wb_client is not None
        assert item.chrt_id is not None
        chrt_id = item.chrt_id
        item_lock = self._item_locks.setdefault(chrt_id, asyncio.Lock())
        async with item_lock:
            attempts = 0
            while True:
                state = self._desired[chrt_id]
                revision = state.revision
                amount = state.amount
                self.repository.update_item(
                    run_id,
                    item.item_key,
                    desired_amount=amount,
                    status="pending",
                    attempts=attempts,
                )
                try:
                    response_status = await self.wb_client.update_stock(
                        warehouse_id=warehouse_id,
                        chrt_id=chrt_id,
                        amount=amount,
                        barcode=item.barcode,
                        run_id=run_id,
                        max_attempts=1,
                    )
                except WBRequestError as exc:
                    attempts += 1
                    error = redact(str(exc), self.wb_client.token)
                    self.repository.update_item(
                        run_id,
                        item.item_key,
                        attempts=attempts,
                        last_status_code=exc.status_code,
                        last_error=error,
                    )
                    max_attempts = self.settings.wb_max_attempts
                    if max_attempts and attempts >= max_attempts:
                        self.repository.update_item(
                            run_id,
                            item.item_key,
                            status="failed",
                            attempts=attempts,
                            last_status_code=exc.status_code,
                            last_error=error,
                        )
                        return
                    delay = self.wb_client.retry_delay(exc, attempts)
                    log_event(
                        self.logger,
                        logging.WARNING,
                        "stock_retry",
                        run_id=run_id,
                        barcode=item.barcode,
                        chrt_id=chrt_id,
                        attempt=attempts,
                        delay_seconds=round(delay, 3),
                        error=error,
                    )
                    state.changed.clear()
                    if state.revision != revision:
                        continue
                    try:
                        await asyncio.wait_for(state.changed.wait(), timeout=delay)
                    except TimeoutError:
                        pass
                    continue

                attempts += 1
                if state.revision != revision:
                    log_event(
                        self.logger,
                        logging.INFO,
                        "stock_value_revised",
                        run_id=run_id,
                        barcode=item.barcode,
                        chrt_id=chrt_id,
                        old_amount=amount,
                        new_amount=state.amount,
                    )
                    continue
                self.repository.update_item(
                    run_id,
                    item.item_key,
                    desired_amount=amount,
                    status="success",
                    attempts=attempts,
                    last_status_code=response_status,
                )
                return

    def _consume_background_result(self, task: asyncio.Task[dict[str, Any]]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            token = self.wb_client.token if self.wb_client is not None else None
            log_event(
                self.logger,
                logging.ERROR,
                "background_run_failed",
                error=redact(str(error), token),
            )
