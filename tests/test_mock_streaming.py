"""Streaming proof: no lookahead, no buffering, and memory that does not grow with the loans."""

import csv
import gc
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from balance_the_loan_books import pipeline
from balance_the_loan_books.io import InputError, iter_loans
from balance_the_loan_books.models import Loan
from helpers import LOANS_HEADER, write_csv, write_dataset

LOANS = [("0.15", 100, i, "0.01", "MO") for i in range(1, 21)]


def _on_assignment_rows(monkeypatch: pytest.MonkeyPatch, record: Callable[[int], None]) -> None:
    """Call ``record(loan_id)`` for each data row of ``assignments.csv``, and no other file's.

    The file is recognised by its header, so how ``yields.csv`` is written does not matter.
    """
    real_writer = csv.writer

    class Recorder:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self._header: list[Any] | None = None

        def writerow(self, row: Any) -> object:
            cells = list(row)
            if self._header is None:
                self._header = cells
            elif self._header[0] == "loan_id":
                record(cells[0])
            return self._inner.writerow(cells)

        def writerows(self, rows: Any) -> None:
            for row in rows:
                self.writerow(row)

    monkeypatch.setattr(csv, "writer", lambda *a, **k: Recorder(real_writer(*a, **k)))


def test_each_assignment_is_written_before_the_next_loan_is_pulled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Interleave the events 'loan i handed to the allocator' and 'row for loan i written'."""
    input_dir = write_dataset(tmp_path / "ds", loans=LOANS)
    events: list[tuple[str, int]] = []
    real_iter = iter_loans

    def recording_iter(path: Path) -> Iterator[Loan]:
        for loan in real_iter(path):
            events.append(("pull", loan.id))
            yield loan

    monkeypatch.setattr(pipeline, "iter_loans", recording_iter)
    _on_assignment_rows(monkeypatch, lambda loan_id: events.append(("emit", loan_id)))
    pipeline.run(input_dir, tmp_path / "out")

    expected = [event for i in range(1, 21) for event in (("pull", i), ("emit", i))]
    assert events == expected


def test_loan_source_is_consumed_one_at_a_time_and_never_materialised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source that tracks its own position: the writer never gets ahead of it by more than one."""
    input_dir = write_dataset(tmp_path / "ds", loans=LOANS)
    state = {"pulled": 0, "max_gap": 0}
    real_iter = iter_loans
    written: list[int] = []

    def tracked(path: Path) -> Iterator[Loan]:
        for loan in real_iter(path):
            state["pulled"] += 1
            state["max_gap"] = max(state["max_gap"], state["pulled"] - len(written))
            yield loan

    monkeypatch.setattr(pipeline, "iter_loans", tracked)
    _on_assignment_rows(monkeypatch, written.append)
    pipeline.run(input_dir, tmp_path / "out")
    # When loan k is pulled, the rows for loans 1 to k - 1 are already written: the gap is one.
    assert state["pulled"] == len(LOANS)
    assert state["max_gap"] == 1


def test_earlier_rows_are_written_before_a_late_bad_row_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pipeline that read every loan up front would fail before writing any assignment."""
    input_dir = write_dataset(tmp_path / "ds", loans=LOANS)
    with (input_dir / "loans.csv").open("a", encoding="utf-8") as handle:
        handle.write("0.15,oops,99,0.01,MO\n")
    written: list[int] = []
    _on_assignment_rows(monkeypatch, written.append)
    with pytest.raises(InputError, match=r"line 22"):
        pipeline.run(input_dir, tmp_path / "out")
    assert written == list(range(1, 21))
    assert not (tmp_path / "out" / "assignments.csv").exists()


# --- memory ---------------------------------------------------------------------------------


def _write_loans(path: Path, count: int) -> None:
    states = ["MO", "VT", "AZ", "CA"]
    rows = ((f"0.{10 + i % 20}", 100 + i % 900, i + 1, "0.02", states[i % 4]) for i in range(count))
    write_csv(path, LOANS_HEADER, rows)


def _peak_bytes(input_dir: Path, out: Path) -> int:
    gc.collect()
    tracemalloc.start()
    try:
        pipeline.run(input_dir, out)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _scaled_dataset(root: Path, count: int) -> Path:
    input_dir = write_dataset(
        root,
        facilities=((10**12, "0.05", 1, 1), (10**12, "0.06", 2, 1)),
        covenants=((None, "0.05", 1, "VT"),),
    )
    _write_loans(input_dir / "loans.csv", count)
    return input_dir


def test_peak_memory_does_not_scale_with_the_number_of_loans(tmp_path: Path) -> None:
    small = _scaled_dataset(tmp_path / "small", 1_000)
    large = _scaled_dataset(tmp_path / "large", 10_000)
    peak_small = _peak_bytes(small, tmp_path / "small_out")
    peak_large = _peak_bytes(large, tmp_path / "large_out")
    # 10x the loans: a program that held them would use roughly 10x the memory.
    assert peak_large < 2 * peak_small + 64 * 1024, (peak_small, peak_large)


def test_memory_probe_detects_a_non_streaming_reader(tmp_path: Path) -> None:
    """Control: the probe above would catch a reader that materialises every loan."""
    small = _scaled_dataset(tmp_path / "small", 1_000)
    large = _scaled_dataset(tmp_path / "large", 10_000)

    def eager_peak(input_dir: Path) -> int:
        gc.collect()
        tracemalloc.start()
        try:
            held = list(iter_loans(input_dir / "loans.csv"))
            assert held
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    assert eager_peak(large) > 5 * eager_peak(small)
