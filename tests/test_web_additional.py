from __future__ import annotations

import asyncio

from conftest import make_env
from fastapi.testclient import TestClient

from wb_stocks.web import create_app


def configure(monkeypatch, tmp_path, fake_wb) -> None:
    for key, value in make_env(tmp_path, fake_wb).items():
        if key.startswith(("WB_", "CSV_", "STOCKS_", "DATABASE_", "LOG_", "SCHEDULE")):
            monkeypatch.setenv(key, value)


def test_dashboard_and_health_work_with_empty_history(tmp_path, fake_wb, monkeypatch) -> None:
    configure(monkeypatch, tmp_path, fake_wb)

    with TestClient(create_app()) as client:
        page = client.get("/")
        status = client.get("/api/status")
        health = client.get("/health")

    assert page.status_code == 200
    assert "Проходов ещё не было" in page.text
    assert status.json()["last_run"] is None
    assert status.json()["items"] == []
    assert health.json() == {"status": "ok"}


def test_manual_run_returns_409_during_active_run(tmp_path, fake_wb, monkeypatch) -> None:
    configure(monkeypatch, tmp_path, fake_wb)

    with TestClient(create_app()) as client:
        lock = client.app.state.service._run_lock
        asyncio.run(lock.acquire())
        response = client.post("/api/runs")
        lock.release()

    assert response.status_code == 409
    assert response.json()["status"] == "running"
