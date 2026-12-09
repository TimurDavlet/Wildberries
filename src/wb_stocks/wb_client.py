from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .exceptions import ConfigurationError, WBRequestError
from .logging_config import log_event, redact
from .models import Warehouse

Validator = Callable[[Any], Any]


class RateLimiter:
    def __init__(
        self,
        interval_seconds: float,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.interval_seconds = interval_seconds
        self._sleep = sleep
        self._monotonic = monotonic
        self._next_request = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        while True:
            async with self._lock:
                delay = self._next_request - self._monotonic()
                if delay <= 0:
                    self._next_request = self._monotonic() + self.interval_seconds
                    return
            await self._sleep(delay)

    async def postpone(self, delay_seconds: float) -> None:
        async with self._lock:
            self._next_request = max(
                self._next_request,
                self._monotonic() + delay_seconds,
            )


class WBClient:
    def __init__(
        self,
        settings: Settings,
        *,
        logger: logging.Logger | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        uniform: Callable[[float, float], float] = random.uniform,
    ) -> None:
        token = settings.token
        if token is None:
            raise ConfigurationError(
                "WB_TOKEN не задан. Укажите токен в локальном .env или окружении."
            )
        for url in (
            settings.wb_content_api_url,
            settings.wb_marketplace_api_url,
            settings.wb_common_api_url,
        ):
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ConfigurationError("Базовые URL WB должны быть абсолютными HTTP(S) URL")
            if parsed.query or parsed.fragment or token in url:
                raise ConfigurationError(
                    "Базовые URL WB не должны содержать query, fragment или токен"
                )

        self.settings = settings
        self.token = token
        self.logger = logger or logging.getLogger("wb_stocks")
        self._sleep = sleep
        self._uniform = uniform
        self._limiter = RateLimiter(settings.wb_request_interval_seconds)
        timeout = httpx.Timeout(
            connect=settings.wb_connect_timeout_seconds,
            read=settings.wb_read_timeout_seconds,
            write=settings.wb_read_timeout_seconds,
            pool=settings.wb_connect_timeout_seconds,
        )
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            headers={"Authorization": token},
            follow_redirects=False,
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def list_warehouses(self, *, run_id: str) -> list[Warehouse]:
        data = await self._request(
            "GET",
            f"{self.settings.wb_marketplace_api_url}/api/v3/warehouses",
            run_id=run_id,
            validator=self._validate_warehouses,
        )
        return [Warehouse(id=item["id"], name=str(item.get("name", ""))) for item in data]

    async def select_warehouse(self, *, run_id: str) -> int:
        if self.settings.wb_warehouse_id is not None:
            warehouse_id = self.settings.wb_warehouse_id
            log_event(
                self.logger,
                logging.INFO,
                "warehouse_selected",
                run_id=run_id,
                warehouse_id=warehouse_id,
                source="configuration",
            )
            return warehouse_id
        warehouses = await self.list_warehouses(run_id=run_id)
        if len(warehouses) != 1:
            available = [{"id": item.id, "name": item.name} for item in warehouses]
            raise ConfigurationError(
                "Необходимо явно задать WB_WAREHOUSE_ID: "
                f"доступно складов {len(warehouses)} ({available!r})"
            )
        warehouse_id = warehouses[0].id
        log_event(
            self.logger,
            logging.INFO,
            "warehouse_selected",
            run_id=run_id,
            warehouse_id=warehouse_id,
            source="single_available",
        )
        return warehouse_id

    async def list_cards(self, *, run_id: str) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        cursor: dict[str, Any] = {"limit": self.settings.wb_catalog_page_size}
        seen_cursors: set[tuple[str, int]] = set()
        while True:
            payload = {
                "settings": {
                    "sort": {"ascending": True},
                    "filter": {"withPhoto": -1},
                    "cursor": cursor,
                }
            }
            data = await self._request(
                "POST",
                f"{self.settings.wb_content_api_url}/content/v2/get/cards/list",
                payload=payload,
                run_id=run_id,
                validator=self._validate_cards_page,
            )
            page = data["cards"]
            cards.extend(page)
            page_cursor = data["cursor"]
            if not page or page_cursor["total"] < self.settings.wb_catalog_page_size:
                return cards
            next_cursor = (str(page_cursor.get("updatedAt", "")), page_cursor["nmID"])
            if next_cursor in seen_cursors:
                raise WBRequestError("WB вернул повторяющийся cursor при чтении каталога")
            seen_cursors.add(next_cursor)
            cursor = {
                "limit": self.settings.wb_catalog_page_size,
                "updatedAt": next_cursor[0],
                "nmID": next_cursor[1],
            }

    async def update_stock(
        self,
        *,
        warehouse_id: int,
        chrt_id: int,
        amount: int,
        barcode: str,
        run_id: str,
        max_attempts: int | None = None,
    ) -> int:
        payload = {"stocks": [{"chrtId": chrt_id, "amount": amount}]}
        return await self._request(
            "PUT",
            f"{self.settings.wb_marketplace_api_url}/api/v3/stocks/{warehouse_id}",
            payload=payload,
            run_id=run_id,
            barcode=barcode,
            chrt_id=chrt_id,
            stock_update=True,
            max_attempts=max_attempts,
        )

    def retry_delay(self, error: WBRequestError, attempt: int) -> float:
        if error.retry_after is not None:
            return error.retry_after
        exponential = min(
            self.settings.wb_retry_max_delay_seconds,
            self.settings.wb_retry_base_delay_seconds * (2 ** (attempt - 1)),
        )
        return exponential + self._uniform(0, self.settings.wb_retry_jitter_seconds)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        run_id: str,
        payload: dict[str, Any] | None = None,
        barcode: str | None = None,
        chrt_id: int | None = None,
        stock_update: bool = False,
        validator: Validator | None = None,
        max_attempts: int | None = None,
    ) -> Any:
        attempt = 0
        while True:
            attempt += 1
            await self._limiter.wait()
            started = time.monotonic()
            try:
                response = await self._client.request(method, url, json=payload)
                duration_ms = round((time.monotonic() - started) * 1000, 3)
                self._log_response(
                    response=response,
                    method=method,
                    url=url,
                    payload=payload,
                    run_id=run_id,
                    barcode=barcode,
                    chrt_id=chrt_id,
                    attempt=attempt,
                    duration_ms=duration_ms,
                )
                if not 200 <= response.status_code < 300:
                    raise WBRequestError(
                        f"WB HTTP {response.status_code}: "
                        f"{self._response_body(response)}",
                        status_code=response.status_code,
                        retry_after=self._retry_after(response),
                    )
                if stock_update:
                    return self._validate_stock_response(response)
                data = self._parse_json_response(response)
                if isinstance(data, dict) and data.get("error") is True:
                    raise WBRequestError(
                        f"WB HTTP {response.status_code} вернул error=true",
                        status_code=response.status_code,
                    )
                return validator(data) if validator is not None else data
            except WBRequestError as exc:
                if exc.status_code == 429:
                    delay = self.retry_delay(exc, attempt)
                    await self._limiter.postpone(delay)
                    log_event(
                        self.logger,
                        logging.WARNING,
                        "wb_rate_limit_pause",
                        run_id=run_id,
                        barcode=barcode,
                        chrt_id=chrt_id,
                        attempt=attempt,
                        delay_seconds=round(delay, 3),
                    )
                await self._handle_retry(
                    exc,
                    attempt=attempt,
                    run_id=run_id,
                    barcode=barcode,
                    chrt_id=chrt_id,
                    max_attempts=max_attempts,
                )
            except httpx.HTTPError as exc:
                duration_ms = round((time.monotonic() - started) * 1000, 3)
                self._log_exception(
                    exc=exc,
                    method=method,
                    url=url,
                    payload=payload,
                    run_id=run_id,
                    barcode=barcode,
                    chrt_id=chrt_id,
                    attempt=attempt,
                    duration_ms=duration_ms,
                )
                error = WBRequestError(f"Сетевая ошибка WB: {exc}")
                await self._handle_retry(
                    error,
                    attempt=attempt,
                    run_id=run_id,
                    barcode=barcode,
                    chrt_id=chrt_id,
                    max_attempts=max_attempts,
                )

    async def _handle_retry(
        self,
        error: WBRequestError,
        *,
        attempt: int,
        run_id: str,
        barcode: str | None,
        chrt_id: int | None,
        max_attempts: int | None,
    ) -> None:
        effective_max_attempts = (
            self.settings.wb_max_attempts if max_attempts is None else max_attempts
        )
        if effective_max_attempts and attempt >= effective_max_attempts:
            raise error
        delay = self.retry_delay(error, attempt)
        log_event(
            self.logger,
            logging.WARNING,
            "wb_retry",
            run_id=run_id,
            barcode=barcode,
            chrt_id=chrt_id,
            attempt=attempt,
            delay_seconds=round(delay, 3),
            error=redact(str(error), self.token),
        )
        await self._sleep(delay)

    def _log_response(
        self,
        *,
        response: httpx.Response,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        run_id: str,
        barcode: str | None,
        chrt_id: int | None,
        attempt: int,
        duration_ms: float,
    ) -> None:
        body = self._response_body(response)
        event = {
            "event": "wb_http_response",
            "run_id": run_id,
            "barcode": barcode,
            "chrt_id": chrt_id,
            "attempt": attempt,
            "request": {
                "method": method,
                "url": url,
                "headers": dict(response.request.headers),
                "body": payload if payload is not None else "<empty body>",
            },
            "response": {
                "status": response.status_code,
                "headers": dict(response.headers),
                "body": body,
            },
            "duration_ms": duration_ms,
        }
        log_event(self.logger, logging.INFO, **redact(event, self.token))

    def _log_exception(self, *, exc: httpx.HTTPError, **fields: Any) -> None:
        request_fields = {"method", "url", "payload"}
        metadata = {key: value for key, value in fields.items() if key not in request_fields}
        event = {
            "event": "wb_http_response",
            **metadata,
            "request": {
                "method": fields["method"],
                "url": fields["url"],
                "headers": {
                    "Authorization": self.token,
                    "Content-Type": "application/json",
                },
                "body": fields["payload"] or "<empty body>",
            },
            "response": {
                "status": None,
                "headers": {},
                "body": str(exc),
            },
        }
        log_event(self.logger, logging.INFO, **redact(event, self.token))

    def _response_body(self, response: httpx.Response) -> Any:
        if not response.content:
            return "<empty body>"
        try:
            body = response.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = response.text
        return redact(body, self.token)

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        delays: list[float] = []
        value = response.headers.get("Retry-After")
        if value is not None:
            try:
                delays.append(max(0.0, float(value.strip())))
            except ValueError:
                try:
                    target = parsedate_to_datetime(value)
                    if target.tzinfo is None:
                        target = target.replace(tzinfo=UTC)
                    delays.append(max(0.0, (target - datetime.now(UTC)).total_seconds()))
                except (TypeError, ValueError, OverflowError):
                    pass
        rate_limit_retry = response.headers.get("x-ratelimit-retry")
        if rate_limit_retry is not None:
            try:
                delays.append(max(0.0, float(rate_limit_retry.strip())))
            except ValueError:
                pass
        return max(delays) if delays else None

    @staticmethod
    def _parse_json_response(response: httpx.Response) -> Any:
        try:
            return response.json()
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise WBRequestError(
                f"WB вернул невалидный JSON (HTTP {response.status_code})",
                status_code=response.status_code,
            ) from exc

    @classmethod
    def _validate_stock_response(cls, response: httpx.Response) -> int:
        if response.status_code == 204:
            return 204
        if response.status_code == 200:
            data = cls._parse_json_response(response)
            if isinstance(data, dict) and data.get("error") is False:
                return 200
        raise WBRequestError(
            f"Неожиданный успешный ответ обновления остатка: HTTP {response.status_code}",
            status_code=response.status_code,
        )

    @staticmethod
    def _validate_warehouses(data: Any) -> list[dict[str, Any]]:
        if not isinstance(data, list):
            raise WBRequestError("Ответ складов WB должен быть массивом")
        for item in data:
            if not isinstance(item, dict) or type(item.get("id")) is not int:
                raise WBRequestError("Склад WB не содержит корректный целый id")
        return data

    @staticmethod
    def _validate_cards_page(data: Any) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise WBRequestError("Страница каталога WB должна быть объектом")
        cards = data.get("cards")
        cursor = data.get("cursor")
        if not isinstance(cards, list) or not isinstance(cursor, dict):
            raise WBRequestError("Страница каталога WB должна содержать cards и cursor")
        if type(cursor.get("total")) is not int:
            raise WBRequestError("cursor.total WB должен быть целым числом")
        if cards and type(cursor.get("nmID")) is not int:
            raise WBRequestError("cursor.nmID WB должен быть целым числом")
        for card in cards:
            if not isinstance(card, dict) or not isinstance(card.get("sizes"), list):
                raise WBRequestError("Карточка WB должна содержать массив sizes")
            for size in card["sizes"]:
                if not isinstance(size, dict) or type(size.get("chrtID")) is not int:
                    raise WBRequestError("Размер WB должен содержать целый chrtID")
                if not isinstance(size.get("skus"), list) or not all(
                    isinstance(sku, str) for sku in size["skus"]
                ):
                    raise WBRequestError("Размер WB должен содержать строковые skus")
        return data
