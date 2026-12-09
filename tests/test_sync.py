from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from wb_stocks.config import Settings
from wb_stocks.exceptions import RunAlreadyRunning
from wb_stocks.models import ItemState, RunSummary, iso_utc
from wb_stocks.repository import Repository
from wb_stocks.sync import SyncService
from wb_stocks.wb_client import WBClient


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "wb_token": "test-token",
        "wb_content_api_url": "https://content.test",
        "wb_marketplace_api_url": "https://marketplace.test",
        "wb_common_api_url": "https://common.test",
        "wb_warehouse_id": 123,
        "wb_request_interval_seconds": 0,
        "wb_retry_base_delay_seconds": 100,
        "wb_retry_max_delay_seconds": 100,
        "wb_retry_jitter_seconds": 0,
        "wb_max_attempts": 3,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def service_for(
    tmp_path: Path,
    handler,
) -> tuple[SyncService, Repository, WBClient, ItemState]:
    config = settings()
    repository = Repository(tmp_path / "state.db")
    repository.start_run(RunSummary(run_id="run", started_at=iso_utc(), source="ok"))
    item = ItemState(item_key="chrt:1001", barcode="001", chrt_id=1001, desired_amount=5)
    repository.add_items("run", [item])
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "test-token"},
    )
    wb_client = WBClient(config, client=http_client)
    service = SyncService(config, repository, wb_client)
    service.revise(1001, 5)
    return service, repository, wb_client, item


async def test_latest_value_wakes_retry_and_replaces_payload(tmp_path: Path) -> None:
    amounts: list[int] = []
    first_attempt = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        amount = json.loads(request.content)["stocks"][0]["amount"]
        amounts.append(amount)
        if len(amounts) == 1:
            first_attempt.set()
            return httpx.Response(500)
        return httpx.Response(204)

    service, repository, client, item = service_for(tmp_path, handler)
    task = asyncio.create_task(service._update_item("run", 123, item))
    await asyncio.wait_for(first_attempt.wait(), timeout=1)
    service.revise(1001, 2)
    await asyncio.wait_for(task, timeout=1)

    assert amounts == [5, 2]
    state = repository.get_items("run")[0]
    assert state["status"] == "success"
    assert state["desired_amount"] == 2
    await client.close()
    repository.close()


async def test_revision_after_old_success_is_sent_again(tmp_path: Path) -> None:
    amounts: list[int] = []
    service: SyncService

    def handler(request: httpx.Request) -> httpx.Response:
        amounts.append(json.loads(request.content)["stocks"][0]["amount"])
        if len(amounts) == 1:
            service.revise(1001, 2)
        return httpx.Response(204)

    service, repository, client, item = service_for(tmp_path, handler)
    await asyncio.wait_for(service._update_item("run", 123, item), timeout=1)

    assert amounts == [5, 2]
    assert repository.get_items("run")[0]["desired_amount"] == 2
    await client.close()
    repository.close()


async def test_same_chrt_id_is_never_updated_in_parallel(tmp_path: Path) -> None:
    active = 0
    maximum_active = 0
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal active, maximum_active, calls
        active += 1
        maximum_active = max(maximum_active, active)
        calls += 1
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(204)

    service, repository, client, item = service_for(tmp_path, handler)
    await asyncio.gather(
        service._update_item("run", 123, item),
        service._update_item("run", 123, item),
    )

    assert calls == 2
    assert maximum_active == 1
    await client.close()
    repository.close()


async def test_overlapping_full_run_is_rejected(tmp_path: Path) -> None:
    service, repository, client, _item = service_for(
        tmp_path, lambda _request: httpx.Response(204)
    )
    await service._run_lock.acquire()

    with pytest.raises(RunAlreadyRunning):
        await service.run_once()

    service._run_lock.release()
    await client.close()
    repository.close()


def integrated_service(
    tmp_path: Path,
    csv_text: str | None,
    *,
    warehouse_id: int | None = 123,
) -> tuple[SyncService, Repository, WBClient, list[dict[str, Any]], list[str]]:
    csv_path = tmp_path / "stocks.csv"
    if csv_text is not None:
        csv_path.write_text(csv_text, encoding="utf-8")
    amounts: list[dict[str, Any]] = []
    routes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        routes.append(request.url.path)
        if request.url.path == "/api/v3/warehouses":
            return httpx.Response(200, json=[{"id": 123, "name": "One"}])
        if request.url.path == "/content/v2/get/cards/list":
            return httpx.Response(
                200,
                json={
                    "cards": [
                        {"sizes": [{"chrtID": 1001, "skus": ["AAA"]}]},
                        {"sizes": [{"chrtID": 1002, "skus": ["BBB"]}]},
                    ],
                    "cursor": {"updatedAt": "", "nmID": 2, "total": 2},
                },
            )
        if request.url.path == "/api/v3/stocks/123":
            amounts.append(json.loads(request.content)["stocks"][0])
            return httpx.Response(204)
        return httpx.Response(404)

    config = settings(stocks_file=csv_path, wb_warehouse_id=warehouse_id)
    repository = Repository(tmp_path / "state.db")
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "test-token"},
    )
    client = WBClient(config, client=http_client)
    return SyncService(config, repository, client), repository, client, amounts, routes


async def test_complete_run_and_background_interface(tmp_path: Path) -> None:
    service, repository, client, amounts, _routes = integrated_service(
        tmp_path, "баркод;остаток\nAAA;5\nBBB;0\n"
    )

    result = await service.start_background()

    assert result["status"] == "success"
    assert result["updated"] == 2
    assert result["total"] == 2
    assert amounts == [{"chrtId": 1001, "amount": 5}, {"chrtId": 1002, "amount": 0}]
    assert not service.is_active
    await client.close()
    repository.close()


async def test_missing_csv_zeroes_catalog_and_auto_selects_single_warehouse(
    tmp_path: Path,
) -> None:
    service, repository, client, amounts, routes = integrated_service(
        tmp_path, None, warehouse_id=None
    )

    result = await service.run_once()

    assert result["status"] == "success"
    assert result["source"] == "missing"
    assert result["warehouse_id"] == 123
    assert amounts == [{"chrtId": 1001, "amount": 0}, {"chrtId": 1002, "amount": 0}]
    assert "/api/v3/warehouses" in routes
    await client.close()
    repository.close()


async def test_unknown_barcode_is_visible_alongside_successful_item(tmp_path: Path) -> None:
    service, repository, client, amounts, _routes = integrated_service(
        tmp_path, "баркод;остаток\nAAA;5\nUNKNOWN;9\n"
    )

    result = await service.run_once()
    items = repository.get_items(result["run_id"])

    assert result["status"] == "partial"
    assert result["updated"] == 1
    assert result["failed"] == 1
    assert amounts == [{"chrtId": 1001, "amount": 5}]
    assert any(item["barcode"] == "UNKNOWN" and item["status"] == "failed" for item in items)
    await client.close()
    repository.close()


async def test_bad_rows_are_listed_for_manual_processing_after_valid_update(
    tmp_path: Path,
) -> None:
    service, repository, client, amounts, _routes = integrated_service(
        tmp_path,
        "баркод;остаток\nAAA;-1\nAAA;8\nBBB;7\n",
    )

    result = await service.run_once()
    items = repository.get_items(result["run_id"])

    assert result["status"] == "partial"
    assert result["source"] == "ok"
    assert result["updated"] == 1
    assert result["failed"] == 2
    assert amounts == [{"chrtId": 1002, "amount": 7}]
    failed_items = [item for item in items if item["status"] == "failed"]
    assert len(failed_items) == 2
    assert all("Требуется ручная обработка" in item["last_error"] for item in failed_items)
    await client.close()
    repository.close()


async def test_missing_token_is_a_visible_configuration_error(tmp_path: Path) -> None:
    csv_path = tmp_path / "stocks.csv"
    csv_path.write_text("баркод;остаток\nAAA;5\n", encoding="utf-8")
    config = settings(stocks_file=csv_path, wb_token=None)
    repository = Repository(tmp_path / "state.db")
    service = SyncService(config, repository, None)

    result = await service.run_once()

    assert result["status"] == "error"
    assert "WB_TOKEN" in result["error"]
    repository.close()


async def test_negative_revision_is_rejected(tmp_path: Path) -> None:
    service, repository, client, _item = service_for(
        tmp_path, lambda _request: httpx.Response(204)
    )

    with pytest.raises(ValueError):
        service.revise(1001, -1)

    await client.close()
    repository.close()
