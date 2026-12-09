from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_TOKEN = "test-secret-token"


class FakeWB:
    """Локальный read/write имитатор только нужных методов WB."""

    def __init__(self) -> None:
        self.cards = [
            {
                "nmID": 1,
                "updatedAt": "2026-01-01T00:00:00Z",
                "sizes": [{"chrtID": 1001, "skus": ["AAA"]}],
            },
            {
                "nmID": 2,
                "updatedAt": "2026-01-01T00:00:01Z",
                "sizes": [{"chrtID": 1002, "skus": ["BBB"]}],
            },
        ]
        self.warehouses = [{"id": 123, "name": "Test warehouse"}]
        self.failures: dict[int, list[int]] = defaultdict(list)
        self.stock_requests: list[dict[str, Any]] = []
        self.catalog_requests: list[dict[str, Any]] = []
        self.all_requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _json_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw or b"{}")

            def _record(self, body: Any = None) -> None:
                with fake._lock:
                    fake.all_requests.append(
                        {
                            "method": self.command,
                            "path": self.path,
                            "headers": dict(self.headers),
                            "body": copy.deepcopy(body),
                        }
                    )

            def _send(
                self,
                status: int,
                payload: Any = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                if status == 204:
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                raw = json.dumps(payload if payload is not None else {}).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                self._record()
                if self.path == "/api/v3/warehouses":
                    with fake._lock:
                        warehouses = copy.deepcopy(fake.warehouses)
                    self._send(200, warehouses)
                    return
                self._send(404, {"error": True, "errorText": "Unknown route"})

            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                body = self._json_body()
                self._record(body)
                if self.path != "/content/v2/get/cards/list":
                    self._send(404, {"error": True, "errorText": "Unknown route"})
                    return

                with fake._lock:
                    fake.catalog_requests.append(copy.deepcopy(body))
                    cards = copy.deepcopy(fake.cards)
                settings = body.get("settings", {})
                cursor = settings.get("cursor", {})
                limit = int(cursor.get("limit", 100))
                after_nm_id = int(cursor.get("nmID", 0) or 0)
                page = [card for card in cards if card["nmID"] > after_nm_id][:limit]
                last = page[-1] if page else {}
                self._send(
                    200,
                    {
                        "cards": page,
                        "cursor": {
                            "updatedAt": last.get("updatedAt", ""),
                            "nmID": last.get("nmID", 0),
                            "total": len(page),
                        },
                    },
                )

            def do_PUT(self) -> None:  # noqa: N802 - stdlib handler API
                body = self._json_body()
                self._record(body)
                if self.path != "/api/v3/stocks/123":
                    self._send(404, {"code": "NotFound", "message": self.path})
                    return

                stocks = body.get("stocks", [])
                chrt_id = stocks[0].get("chrtId") if stocks else None
                with fake._lock:
                    status = fake.failures[chrt_id].pop(0) if fake.failures[chrt_id] else 204
                    fake.stock_requests.append(
                        {
                            "path": self.path,
                            "headers": dict(self.headers),
                            "body": copy.deepcopy(body),
                            "response_status": status,
                        }
                    )
                if status == 204:
                    self._send(204)
                elif status == 429:
                    self._send(
                        429,
                        {"code": "TooManyRequests", "message": "slow down"},
                        headers={"Retry-After": "0"},
                    )
                else:
                    self._send(status, {"code": "FakeError", "message": f"fake {status}"})

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


@pytest.fixture
def fake_wb() -> Any:
    fake = FakeWB()
    fake.start()
    try:
        yield fake
    finally:
        fake.stop()


def make_env(
    tmp_path: Path,
    fake: FakeWB,
    *,
    warehouse_id: str | None = "123",
    max_attempts: int = 3,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("WB_", "CSV_", "APP_", "SCHEDULE", "DATABASE_", "LOG_")):
            env.pop(key)
    env.update(
        {
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
            "PYTHONUNBUFFERED": "1",
            "NO_PROXY": "127.0.0.1,localhost",
            "WB_TOKEN": TEST_TOKEN,
            "WB_CONTENT_API_URL": fake.url,
            "WB_MARKETPLACE_API_URL": fake.url,
            "WB_COMMON_API_URL": fake.url,
            "STOCKS_FILE": str(tmp_path / "stocks.csv"),
            "CSV_ENCODING": "utf-8-sig",
            "CSV_DELIMITER": ";",
            "CSV_BARCODE_COLUMN": "barcode",
            "CSV_STOCK_COLUMN": "stock",
            "DATABASE_PATH": str(tmp_path / "state.db"),
            "LOG_FILE": str(tmp_path / "service.log"),
            "LOG_LEVEL": "DEBUG",
            "SCHEDULER_ENABLED": "false",
            "SCHEDULE_INTERVAL_SECONDS": "60",
            "WB_CONNECT_TIMEOUT_SECONDS": "2",
            "WB_READ_TIMEOUT_SECONDS": "2",
            "WB_REQUEST_INTERVAL_SECONDS": "0",
            "WB_CATALOG_PAGE_SIZE": "100",
            "WB_RETRY_BASE_DELAY_SECONDS": "0",
            "WB_RETRY_MAX_DELAY_SECONDS": "0",
            "WB_RETRY_JITTER_SECONDS": "0",
            "WB_MAX_ATTEMPTS": str(max_attempts),
        }
    )
    if warehouse_id is not None:
        env["WB_WAREHOUSE_ID"] = warehouse_id
    env.update(extra or {})
    return env


def run_once(
    tmp_path: Path,
    fake: FakeWB,
    csv_text: str | None,
    **env_options: Any,
) -> subprocess.CompletedProcess[str]:
    stocks_path = tmp_path / "stocks.csv"
    if csv_text is None:
        stocks_path.unlink(missing_ok=True)
    else:
        stocks_path.write_text(csv_text, encoding="utf-8-sig")
    env = make_env(tmp_path, fake, **env_options)
    return subprocess.run(
        [sys.executable, "-m", "wb_stocks", "--once"],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )


def successful_amounts(fake: FakeWB) -> dict[int, int]:
    result: dict[int, int] = {}
    for request in fake.stock_requests:
        if request["response_status"] != 204:
            continue
        stocks = request["body"]["stocks"]
        assert len(stocks) == 1
        result[stocks[0]["chrtId"]] = stocks[0]["amount"]
    return result
