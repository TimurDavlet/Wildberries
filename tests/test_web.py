from __future__ import annotations

from conftest import make_env, run_once


def make_client(tmp_path, fake_wb, monkeypatch):
    env = make_env(tmp_path, fake_wb)
    for key, value in env.items():
        if key.startswith(("WB_", "CSV_", "STOCKS_", "DATABASE_", "LOG_", "SCHEDULE")):
            monkeypatch.setenv(key, value)

    from fastapi.testclient import TestClient

    from wb_stocks.web import create_app

    return TestClient(create_app())


def test_dashboard_shows_persisted_last_run(tmp_path, fake_wb, monkeypatch) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\nBBB;7\n")
    assert result.returncode == 0, result.stderr

    with make_client(tmp_path, fake_wb, monkeypatch) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "Wildberries" in response.text
    assert "Последний проход" in response.text
    assert "Запустить" in response.text


def test_status_api_returns_counters_and_items(tmp_path, fake_wb, monkeypatch) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\nBBB;7\n")
    assert result.returncode == 0, result.stderr

    with make_client(tmp_path, fake_wb, monkeypatch) as client:
        response = client.get("/api/status")
    assert response.status_code == 200
    payload = response.json()
    assert payload["last_run"]["total"] == 2
    assert payload["last_run"]["updated"] == 2
    assert payload["last_run"]["failed"] == 0
    assert isinstance(payload["items"], list)
    assert len(payload["items"]) == 2
    assert {item["barcode"] for item in payload["items"]} == {"AAA", "BBB"}


def test_health_endpoint(tmp_path, fake_wb, monkeypatch) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\n")
    assert result.returncode == 0, result.stderr

    with make_client(tmp_path, fake_wb, monkeypatch) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
