from __future__ import annotations

from pathlib import Path

import pytest

from wb_stocks.csv_source import CsvReader


def reader(path: Path, **options) -> CsvReader:
    return CsvReader(
        path,
        barcode_column="barcode",
        stock_column="stock",
        **options,
    )


def test_utf8_bom_whitespace_and_leading_zeroes(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("barcode;stock\n 00123 ; 0 \n00456;999999999\n\n", encoding="utf-8-sig")

    snapshot = reader(path).read()

    assert snapshot.source == "ok"
    assert [(item.barcode, item.amount) for item in snapshot.items] == [
        ("00123", 0),
        ("00456", 999999999),
    ]


def test_cp1251_and_custom_headers(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_bytes("баркод;остаток\n001;7\n".encode("cp1251"))

    snapshot = CsvReader(path, encoding="cp1251").read()

    assert snapshot.source == "ok"
    assert snapshot.items[0].barcode == "001"
    assert snapshot.items[0].amount == 7


@pytest.mark.parametrize("header", ["баркод;остаток", "barcode;stock"])
def test_standard_russian_and_english_headers(tmp_path: Path, header: str) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text(f"{header}\n001;7\n", encoding="utf-8")

    snapshot = CsvReader(path).read()

    assert snapshot.source == "ok"
    assert [(item.barcode, item.amount) for item in snapshot.items] == [("001", 7)]


def test_mixed_standard_headers_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("barcode;остаток\n001;7\n", encoding="utf-8")

    assert CsvReader(path).read().source == "invalid"


@pytest.mark.parametrize("content", ["", " \r\n\n", "barcode;stock\n"])
def test_empty_variants_require_zero_all(tmp_path: Path, content: str) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text(content, encoding="utf-8")

    snapshot = reader(path).read()

    assert snapshot.source == "empty"
    assert snapshot.zero_all


def test_missing_file_requires_zero_all(tmp_path: Path) -> None:
    assert reader(tmp_path / "absent.csv").read().source == "missing"


@pytest.mark.parametrize("amount", ["-1", "12.5", "12,5", "NaN", "1e3", "", "+1", "1 2"])
def test_invalid_amounts_are_skipped_and_valid_items_remain(
    tmp_path: Path, amount: str
) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text(f"barcode;stock\nAAA;5\nBBB;{amount}\n", encoding="utf-8")

    snapshot = reader(path).read()

    assert snapshot.source == "ok"
    assert [(item.barcode, item.amount) for item in snapshot.items] == [("AAA", 5)]
    assert "Строка 3" in snapshot.errors[0]
    assert "BBB" in snapshot.errors[0]


def test_empty_barcode_and_wrong_field_count_have_line_numbers(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("barcode;stock\n;5\nAAA;1;extra\n", encoding="utf-8")

    snapshot = reader(path).read()

    assert snapshot.source == "ok"
    assert len(snapshot.errors) == 2
    assert "Строка 2" in snapshot.errors[0]
    assert "Строка 3" in snapshot.errors[1]


def test_missing_column_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("barcode;quantity\nAAA;1\n", encoding="utf-8")

    snapshot = reader(path).read()

    assert snapshot.source == "invalid"
    assert "заголовки" in snapshot.errors[0]


def test_all_duplicate_rows_are_skipped_without_choosing_an_amount(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("barcode;stock\nAAA;1\nBBB;7\nAAA;2\n", encoding="utf-8")

    snapshot = reader(path).read()

    assert snapshot.source == "ok"
    assert [(item.barcode, item.amount) for item in snapshot.items] == [("BBB", 7)]
    assert [problem.line for problem in snapshot.problems] == [2, 4]
    assert all("дубль" in problem.reason for problem in snapshot.problems)


def test_malformed_csv_is_invalid(tmp_path: Path) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text('barcode;stock\n"AAA;1\n', encoding="utf-8")

    assert reader(path).read().source == "invalid"


def test_read_error_is_not_treated_as_missing(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "stocks.csv"
    original_open = Path.open

    def fail_open(self, *args, **kwargs):
        if self == path:
            raise PermissionError("denied")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)

    snapshot = reader(path).read()

    assert snapshot.source == "invalid"
    assert "denied" in snapshot.errors[0]


def test_file_changed_during_read_is_rejected(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "stocks.csv"
    path.write_text("barcode;stock\nAAA;1\n", encoding="utf-8")
    csv_reader = reader(path)
    original_parse = csv_reader._parse

    def parse_and_change(source):
        snapshot = original_parse(source)
        with path.open("a", encoding="utf-8") as output:
            output.write("BBB;2\n")
        return snapshot

    monkeypatch.setattr(csv_reader, "_parse", parse_and_change)

    snapshot = csv_reader.read()

    assert snapshot.source == "invalid"
    assert "изменился" in snapshot.errors[0]
