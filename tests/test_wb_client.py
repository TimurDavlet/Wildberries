from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from io import StringIO
from typing import Any

import httpx
import pytest

from wb_stocks.config import Settings
from wb_stocks.exceptions import WBRequestError
from wb_stocks.wb_client import RateLimiter, WBClient

TEST_TOKEN = "unit-test-secret"


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "wb_token": TEST_TOKEN,
        "wb_content_api_url": "https://content.test",
        "wb_marketplace_api_url": "https://marketplace.test",
        "wb_common_api_url": "https://common.test",
        "wb_warehouse_id": 123,
        "wb_request_interval_seconds": 0,
        "wb_retry_base_delay_seconds": 0,
        "wb_retry_max_delay_seconds": 0,
        "wb_retry_jitter_seconds": 0,
        "wb_max_attempts": 3,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def client_for(
    handler,
    *,
    config: Settings | None = None,
    sleeps: list[float] | None = None,
    uniform=None,
) -> WBClient:
    async def sleep(delay: float) -> None:
        if sleeps is not None:
            sleeps.append(delay)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": TEST_TOKEN},
    )
    return WBClient(
        config or settings(),
        client=client,
        sleep=sleep,
        uniform=uniform or (lambda _start, _end: 0.0),
    )


def empty_page() -> dict[str, Any]:
    return {"cards": [], "cursor": {"updatedAt": "", "nmID": 0, "total": 0}}


async def test_timeout_is_retried_and_exception_is_redacted() -> None:
    stream = StringIO()
    logger = logging.getLogger("test-timeout-redaction")
    logger.handlers = [logging.StreamHandler(stream)]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout(f"failed with {TEST_TOKEN}", request=request)
        return httpx.Response(204)

    client = client_for(handler)
    client.logger = logger
    await client.update_stock(
        warehouse_id=123,
        chrt_id=1001,
        amount=5,
        barcode="001",
        run_id="run-1",
    )

    assert calls == 2
    logs = stream.getvalue()
    assert "<redacted>" in logs
    assert TEST_TOKEN not in logs
    await client.close()


async def test_retry_after_seconds_is_used() -> None:
    responses = iter(
        [
            httpx.Response(429, headers={"Retry-After": "2.5"}, json={"error": True}),
            httpx.Response(204),
        ]
    )
    sleeps: list[float] = []
    client = client_for(lambda _request: next(responses), sleeps=sleeps)

    await client.update_stock(
        warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
    )

    assert sleeps == [2.5]
    await client.close()


async def test_rate_limit_retry_header_causes_global_pause(monkeypatch) -> None:
    responses = iter(
        [
            httpx.Response(429, headers={"x-ratelimit-retry": "24"}),
            httpx.Response(204),
        ]
    )
    sleeps: list[float] = []
    pauses: list[float] = []
    client = client_for(lambda _request: next(responses), sleeps=sleeps)

    async def postpone(delay: float) -> None:
        pauses.append(delay)

    monkeypatch.setattr(client._limiter, "postpone", postpone)
    await client.update_stock(
        warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
    )

    assert sleeps == [24]
    assert pauses == [24]
    await client.close()


async def test_waiting_request_rechecks_rate_limit_after_postpone() -> None:
    now = 0.0
    delays: list[float] = []
    sleeping = asyncio.Event()
    resume = asyncio.Event()

    async def sleep(delay: float) -> None:
        nonlocal now
        delays.append(delay)
        if len(delays) == 1:
            sleeping.set()
            await resume.wait()
        else:
            now += delay

    limiter = RateLimiter(1, sleep=sleep, monotonic=lambda: now)
    await limiter.wait()
    task = asyncio.create_task(limiter.wait())
    await sleeping.wait()

    await limiter.postpone(24)
    resume.set()
    await task

    assert delays == [1, 24]


async def test_retry_after_http_date_is_used(monkeypatch) -> None:
    fixed = datetime(2026, 1, 1, tzinfo=UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr("wb_stocks.wb_client.datetime", FixedDateTime)
    responses = iter(
        [
            httpx.Response(
                429,
                headers={"Retry-After": format_datetime(fixed + timedelta(seconds=7))},
            ),
            httpx.Response(204),
        ]
    )
    sleeps: list[float] = []
    client = client_for(lambda _request: next(responses), sleeps=sleeps)

    await client.update_stock(
        warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
    )

    assert sleeps == pytest.approx([7.0])
    await client.close()


async def test_backoff_is_capped_and_jitter_is_deterministic() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500 if calls < 4 else 204)

    sleeps: list[float] = []
    client = client_for(
        handler,
        config=settings(
            wb_retry_base_delay_seconds=1,
            wb_retry_max_delay_seconds=3,
            wb_retry_jitter_seconds=0.5,
            wb_max_attempts=4,
        ),
        sleeps=sleeps,
        uniform=lambda _start, _end: 0.25,
    )

    await client.update_stock(
        warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
    )

    assert sleeps == [1.25, 2.25, 3.25]
    await client.close()


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 422, 500])
async def test_http_errors_remain_errors_at_attempt_limit(status_code: int) -> None:
    client = client_for(
        lambda _request: httpx.Response(status_code, json={"error": True}),
        config=settings(wb_max_attempts=1),
    )

    with pytest.raises(WBRequestError) as error:
        await client.update_stock(
            warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
        )

    assert error.value.status_code == status_code
    await client.close()


async def test_http_200_error_true_is_retried_not_accepted() -> None:
    responses = iter(
        [
            httpx.Response(200, json={"error": True}),
            httpx.Response(200, json={"error": False}),
        ]
    )
    client = client_for(lambda _request: next(responses))

    response_status = await client.update_stock(
        warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
    )

    assert response_status == 200
    await client.close()


async def test_unexpected_http_200_structure_is_not_success() -> None:
    client = client_for(
        lambda _request: httpx.Response(200, json={}),
        config=settings(wb_max_attempts=1),
    )

    with pytest.raises(WBRequestError):
        await client.update_stock(
            warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
        )
    await client.close()


async def test_malformed_json_read_is_retried() -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, content=b"not-json")
        return httpx.Response(200, json=empty_page())

    client = client_for(handler)

    assert await client.list_cards(run_id="run") == []
    assert calls == 2
    await client.close()


async def test_unexpected_read_schema_is_retriable_error() -> None:
    client = client_for(
        lambda _request: httpx.Response(200, json={"cards": []}),
        config=settings(wb_max_attempts=1),
    )

    with pytest.raises(WBRequestError, match="cursor"):
        await client.list_cards(run_id="run")
    await client.close()


async def test_pagination_stops_on_empty_last_page() -> None:
    requests: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "cards": [
                        {"sizes": [{"chrtID": 1, "skus": ["001"]}]}
                    ],
                    "cursor": {"updatedAt": "date", "nmID": 1, "total": 1},
                },
            )
        return httpx.Response(200, json=empty_page())

    client = client_for(handler, config=settings(wb_catalog_page_size=1))

    cards = await client.list_cards(run_id="run")

    assert len(cards) == 1
    assert len(requests) == 2
    assert requests[1]["settings"]["cursor"]["nmID"] == 1
    await client.close()


async def test_repeated_cursor_is_rejected() -> None:
    page = {
        "cards": [{"sizes": [{"chrtID": 1, "skus": ["001"]}]}],
        "cursor": {"updatedAt": "same", "nmID": 1, "total": 1},
    }
    client = client_for(
        lambda _request: httpx.Response(200, json=page),
        config=settings(wb_catalog_page_size=1),
    )

    with pytest.raises(WBRequestError, match="cursor"):
        await client.list_cards(run_id="run")
    await client.close()


async def test_full_log_redacts_authorization_and_response_secrets() -> None:
    stream = StringIO()
    logger = logging.getLogger("test-response-redaction")
    logger.handlers = [logging.StreamHandler(stream)]
    logger.propagate = False
    logger.setLevel(logging.INFO)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            500,
            json={"token": "another-secret", "message": TEST_TOKEN},
            headers={"X-Api-Key": "header-secret"},
        )

    client = client_for(handler, config=settings(wb_max_attempts=1))
    client.logger = logger
    with pytest.raises(WBRequestError) as error:
        await client.update_stock(
            warehouse_id=123, chrt_id=1001, amount=5, barcode="001", run_id="run"
        )

    logs = stream.getvalue()
    assert '"method": "PUT"' in logs
    assert '"body": "<empty body>"' not in logs
    assert "<redacted>" in logs
    assert TEST_TOKEN not in logs
    assert "another-secret" not in logs
    assert "header-secret" not in logs
    assert "another-secret" not in str(error.value)
    await client.close()


async def test_204_empty_body_is_explicitly_logged() -> None:
    stream = StringIO()
    logger = logging.getLogger("test-empty-response")
    logger.handlers = [logging.StreamHandler(stream)]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    client = client_for(lambda _request: httpx.Response(204))
    client.logger = logger

    await client.update_stock(
        warehouse_id=123, chrt_id=1, amount=1, barcode="A", run_id="run"
    )

    assert "<empty body>" in stream.getvalue()
    await client.close()
