from __future__ import annotations

from conftest import TEST_TOKEN, run_once, successful_amounts


def assert_cli_success(result) -> None:
    assert result.returncode == 0, (
        f"CLI failed\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


def test_updates_each_item_in_a_separate_request(tmp_path, fake_wb) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\nBBB;0\n")

    assert_cli_success(result)
    assert successful_amounts(fake_wb) == {1001: 5, 1002: 0}
    assert len(fake_wb.stock_requests) == 2
    for request in fake_wb.stock_requests:
        assert request["path"] == "/api/v3/stocks/123"
        assert len(request["body"]["stocks"]) == 1
        assert request["headers"].get("Authorization") == TEST_TOKEN


def test_missing_file_zeroes_entire_catalog(tmp_path, fake_wb) -> None:
    result = run_once(tmp_path, fake_wb, None)

    assert_cli_success(result)
    assert successful_amounts(fake_wb) == {1001: 0, 1002: 0}


def test_empty_file_zeroes_entire_catalog(tmp_path, fake_wb) -> None:
    result = run_once(tmp_path, fake_wb, "")

    assert_cli_success(result)
    assert successful_amounts(fake_wb) == {1001: 0, 1002: 0}


def test_negative_amount_is_rejected_without_wb_writes(tmp_path, fake_wb) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;-1\n")

    assert result.returncode != 0
    assert fake_wb.stock_requests == []
    assert "AAA" in result.stdout + result.stderr or (tmp_path / "service.log").exists()


def test_duplicate_barcode_is_rejected_without_wb_writes(tmp_path, fake_wb) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;1\nAAA;2\n")

    assert result.returncode != 0
    assert fake_wb.stock_requests == []


def test_retries_500_and_429_then_succeeds_and_redacts_logs(tmp_path, fake_wb) -> None:
    fake_wb.failures[1001] = [500, 429]

    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\n")

    assert_cli_success(result)
    assert [request["response_status"] for request in fake_wb.stock_requests] == [500, 429, 204]
    assert all(
        request["body"] == {"stocks": [{"chrtId": 1001, "amount": 5}]}
        for request in fake_wb.stock_requests
    )
    log = (tmp_path / "service.log").read_text(encoding="utf-8")
    assert "PUT" in log
    assert "500" in log
    assert "429" in log
    assert "204" in log
    assert "1001" in log
    assert "<redacted>" in log
    assert TEST_TOKEN not in log
    assert TEST_TOKEN not in result.stdout + result.stderr


def test_one_failed_item_does_not_block_another(tmp_path, fake_wb) -> None:
    fake_wb.failures[1001] = [400, 400]

    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\nBBB;7\n", max_attempts=2)

    assert result.returncode == 2
    aaa_attempts = [
        request
        for request in fake_wb.stock_requests
        if request["body"]["stocks"][0]["chrtId"] == 1001
    ]
    assert len(aaa_attempts) == 2
    assert successful_amounts(fake_wb) == {1002: 7}


def test_unknown_barcode_is_an_error_but_known_item_is_processed(tmp_path, fake_wb) -> None:
    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\nUNKNOWN;9\n")

    assert result.returncode == 2
    assert successful_amounts(fake_wb) == {1001: 5}
    for request in fake_wb.stock_requests:
        assert request["body"]["stocks"][0]["chrtId"] != "UNKNOWN"


def test_catalog_pagination_loads_all_cards(tmp_path, fake_wb) -> None:
    result = run_once(
        tmp_path,
        fake_wb,
        "barcode;stock\nAAA;5\nBBB;7\n",
        extra={"WB_CATALOG_PAGE_SIZE": "1"},
    )

    assert_cli_success(result)
    assert successful_amounts(fake_wb) == {1001: 5, 1002: 7}
    assert len(fake_wb.catalog_requests) >= 2
    assert fake_wb.catalog_requests[0]["settings"]["cursor"]["limit"] == 1


def test_multiple_warehouses_require_explicit_id(tmp_path, fake_wb) -> None:
    fake_wb.warehouses = [
        {"id": 123, "name": "First"},
        {"id": 456, "name": "Second"},
    ]

    result = run_once(tmp_path, fake_wb, "barcode;stock\nAAA;5\n", warehouse_id=None)

    assert result.returncode == 2
    assert fake_wb.stock_requests == []
    output = (result.stdout + result.stderr).lower()
    assert "warehouse" in output or "склад" in output
