from __future__ import annotations

import csv
import os
import re
from pathlib import Path

from .config import Settings
from .models import CsvProblem, CsvSnapshot, StockItem

_AMOUNT_PATTERN = re.compile(r"^[0-9]+$")


class CsvReader:
    def __init__(
        self,
        path: Path,
        *,
        encoding: str = "utf-8-sig",
        delimiter: str = ";",
        barcode_column: str = "баркод",
        stock_column: str = "остаток",
    ) -> None:
        self.path = path
        self.encoding = encoding
        self.delimiter = delimiter
        self.barcode_column = barcode_column
        self.stock_column = stock_column

    @classmethod
    def from_settings(cls, settings: Settings) -> CsvReader:
        return cls(
            settings.stocks_file,
            encoding=settings.csv_encoding,
            delimiter=settings.csv_delimiter,
            barcode_column=settings.csv_barcode_column,
            stock_column=settings.csv_stock_column,
        )

    def read(self) -> CsvSnapshot:
        try:
            with self.path.open("r", encoding=self.encoding, newline="") as source:
                before = os.fstat(source.fileno())
                snapshot = self._parse(source)
                after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return CsvSnapshot(
                    source="invalid",
                    errors=["CSV изменился во время чтения; снимок отклонён"],
                )
            return snapshot
        except FileNotFoundError:
            return CsvSnapshot(source="missing")
        except (OSError, UnicodeError, csv.Error) as exc:
            return CsvSnapshot(
                source="invalid",
                errors=[f"Не удалось прочитать CSV {self.path}: {exc}"],
            )

    def _parse(self, source) -> CsvSnapshot:
        reader = csv.reader(source, delimiter=self.delimiter, strict=True)
        header: list[str] | None = None
        items: list[StockItem] = []
        problems: list[CsvProblem] = []
        seen: dict[str, int] = {}
        problem_lines: set[int] = set()

        try:
            for row in reader:
                if not row or all(not value.strip() for value in row):
                    continue
                if header is None:
                    header = row
                    expected = [self.barcode_column, self.stock_column]
                    allowed = [
                        expected,
                        ["баркод", "остаток"],
                        ["barcode", "stock"],
                    ]
                    if header not in allowed:
                        return CsvSnapshot(
                            source="invalid",
                            errors=[
                                f"Неверные заголовки CSV в строке {reader.line_num}: "
                                f"ожидались {expected!r} или стандартные русская/английская "
                                f"пара, получены {header!r}"
                            ],
                        )
                    continue

                line_number = reader.line_num
                if len(row) != 2:
                    problems.append(
                        CsvProblem(
                            line=line_number,
                            barcode=row[0].strip() if row else "",
                            reason=f"ожидалось 2 поля, получено {len(row)}",
                        )
                    )
                    problem_lines.add(line_number)
                    continue

                barcode = row[0].strip()
                raw_amount = row[1].strip()
                reasons: list[str] = []
                if not barcode:
                    reasons.append("пустой баркод")
                if not _AMOUNT_PATTERN.fullmatch(raw_amount):
                    reasons.append(
                        f"остаток должен быть целым числом >= 0, получено {raw_amount!r}"
                    )
                if barcode in seen:
                    first_line = seen[barcode]
                    reasons.append(
                        f"дубль баркода, первая строка {first_line}; "
                        "все дубли пропущены"
                    )
                    if first_line not in problem_lines:
                        problems.append(
                            CsvProblem(
                                line=first_line,
                                barcode=barcode,
                                reason=(
                                    f"дубль баркода, также строка {line_number}; "
                                    "все дубли пропущены"
                                ),
                            )
                        )
                        problem_lines.add(first_line)
                    items = [item for item in items if item.barcode != barcode]
                elif barcode:
                    seen[barcode] = line_number

                if reasons:
                    problems.append(
                        CsvProblem(
                            line=line_number,
                            barcode=barcode,
                            reason="; ".join(reasons),
                        )
                    )
                    problem_lines.add(line_number)
                else:
                    items.append(StockItem(barcode=barcode, amount=int(raw_amount)))
        except csv.Error as exc:
            return CsvSnapshot(
                source="invalid",
                errors=[f"Ошибка CSV около строки {reader.line_num}: {exc}"],
            )

        if header is None:
            return CsvSnapshot(source="empty")
        problems.sort(key=lambda problem: problem.line)
        if problems:
            return CsvSnapshot(
                source="ok",
                items=items,
                errors=[problem.format() for problem in problems],
                problems=problems,
            )
        if not items:
            return CsvSnapshot(source="empty")
        return CsvSnapshot(source="ok", items=items)
