from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

CsvSource = Literal["ok", "missing", "empty", "invalid"]
RunStatus = Literal["running", "success", "partial", "error", "interrupted"]
ItemStatus = Literal["pending", "success", "failed"]


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class StockItem:
    barcode: str
    amount: int


@dataclass(frozen=True, slots=True)
class CsvProblem:
    line: int
    barcode: str
    reason: str

    def format(self) -> str:
        return f"Строка {self.line} ({self.barcode or '<пустой баркод>'}): {self.reason}"


@dataclass(slots=True)
class CsvSnapshot:
    source: CsvSource
    items: list[StockItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    problems: list[CsvProblem] = field(default_factory=list)

    @property
    def zero_all(self) -> bool:
        return self.source in {"missing", "empty"}


@dataclass(frozen=True, slots=True)
class Warehouse:
    id: int
    name: str


@dataclass(slots=True)
class Catalog:
    barcode_to_chrt: dict[str, int]
    chrt_barcodes: dict[int, list[str]]

    @property
    def chrt_ids(self) -> set[int]:
        return set(self.chrt_barcodes)

    def barcode_for(self, chrt_id: int) -> str:
        barcodes = self.chrt_barcodes.get(chrt_id, [])
        return barcodes[0] if barcodes else ""


@dataclass(slots=True)
class ItemState:
    item_key: str
    barcode: str
    chrt_id: int | None
    desired_amount: int | None
    status: ItemStatus = "pending"
    attempts: int = 0
    last_status_code: int | None = None
    last_error: str | None = None


@dataclass(slots=True)
class RunSummary:
    run_id: str
    started_at: str
    source: CsvSource
    status: RunStatus = "running"
    finished_at: str | None = None
    total: int = 0
    updated: int = 0
    failed: int = 0
    pending: int = 0
    error: str | None = None
    warehouse_id: int | None = None

    @property
    def exit_code(self) -> int:
        return 0 if self.status == "success" else 2
