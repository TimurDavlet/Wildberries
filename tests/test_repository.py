from __future__ import annotations

from pathlib import Path

from wb_stocks.models import ItemState, RunSummary, iso_utc
from wb_stocks.repository import Repository


def test_running_run_is_interrupted_after_restart(tmp_path: Path) -> None:
    path = tmp_path / "state.db"
    repository = Repository(path)
    repository.start_run(RunSummary(run_id="run-1", started_at=iso_utc(), source="ok"))
    repository.add_items(
        "run-1",
        [ItemState(item_key="chrt:1", barcode="001", chrt_id=1, desired_amount=5)],
    )
    repository.close()

    reopened = Repository(path)
    run = reopened.get_last_run()
    items = reopened.get_items("run-1")

    assert run is not None
    assert run["status"] == "interrupted"
    assert run["finished_at"] is not None
    assert run["failed"] == 1
    assert items[0]["status"] == "failed"
    assert "остановлен" in items[0]["last_error"]
    reopened.close()


def test_history_is_bounded(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "state.db", history_limit=2)
    for number in range(4):
        run_id = f"run-{number}"
        repository.start_run(RunSummary(run_id=run_id, started_at=iso_utc(), source="ok"))
        repository.finish_run(run_id)

    assert repository.get_run("run-0") is None
    assert repository.get_run("run-1") is None
    assert repository.get_run("run-2") is not None
    assert repository.get_last_run()["run_id"] == "run-3"
    repository.close()
