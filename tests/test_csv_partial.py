from __future__ import annotations

from conftest import make_env, run_once, successful_amounts
from fastapi.testclient import TestClient

from wb_stocks.web import create_app


def test_bad_rows_are_skipped_and_reported_after_processing(tmp_path, fake_wb) -> None:
    result = run_once(
        tmp_path,
        fake_wb,
        "barcode;stock\nAAA;5\nBBB;7\nAAA;9\nUNKNOWN;-1\n",
    )

    assert result.returncode == 2
    assert successful_amounts(fake_wb) == {1002: 7}
    output = result.stdout + result.stderr
    assert "manual_processing_required" in output
    assert "AAA" in output
    assert "UNKNOWN" in output
    assert "обработать вручную" in output
    assert output.index("manual_processing_required") > output.index('"method": "PUT"')


def test_dashboard_lists_skipped_rows_for_manual_processing(
    tmp_path, fake_wb, monkeypatch
) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\nBBB;7\nAAA;9\n")
    assert result.returncode == 2
    for key, value in make_env(tmp_path, fake_wb).items():
        if key.startswith(("WB_", "CSV_", "STOCKS_", "DATABASE_", "LOG_", "SCHEDULE")):
            monkeypatch.setenv(key, value)

    with TestClient(create_app()) as client:
        page = client.get("/")
        payload = client.get("/api/status").json()

    assert page.status_code == 200
    assert "Требуется ручная обработка" in page.text
    assert payload["last_run"]["status"] == "partial"
    assert payload["last_run"]["updated"] == 1
    assert payload["last_run"]["failed"] == 2
    skipped = [item for item in payload["items"] if item["status"] == "failed"]
    assert [item["attempts"] for item in skipped] == [0, 0]
    assert {item["chrt_id"] for item in skipped} == {1001}


def test_shared_chrt_barcodes_are_summed_into_one_update(
    tmp_path, fake_wb, monkeypatch
) -> None:
    fake_wb.cards[0]["sizes"][0]["skus"].append("AAA_2")

    result = run_once(
        tmp_path,
        fake_wb,
        "barcode;stock\nAAA;38\nAAA_2;188\nBBB;7\n",
    )

    assert result.returncode == 0
    assert successful_amounts(fake_wb) == {1001: 226, 1002: 7}
    assert len(fake_wb.stock_requests) == 2
    output = result.stdout + result.stderr
    assert "stock_amounts_combined" in output
    assert "manual_processing_required" not in output

    for key, value in make_env(tmp_path, fake_wb).items():
        if key.startswith(("WB_", "CSV_", "STOCKS_", "DATABASE_", "LOG_", "SCHEDULE")):
            monkeypatch.setenv(key, value)

    with TestClient(create_app()) as client:
        payload = client.get("/api/status").json()

    assert payload["last_run"]["status"] == "success"
    assert payload["last_run"]["total"] == 2
    assert payload["last_run"]["updated"] == 2
    assert payload["last_run"]["failed"] == 0
    combined = next(item for item in payload["items"] if item["chrt_id"] == 1001)
    assert combined["barcode"] == "AAA"
    assert combined["desired_amount"] == 226
    assert combined["attempts"] == 1
