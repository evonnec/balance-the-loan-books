"""Measure allocator throughput, in loans per second of CPU time, on a seeded data set.

Usage, from the repository root:

    uv run python benchmarks/bench_allocator.py                  # 100,000 loans, 500 facilities
    uv run python benchmarks/bench_allocator.py --loans 300000 --facilities 15 --end-to-end
    uv run python benchmarks/bench_allocator.py --help

By default only ``Allocator.assign`` over loans already in memory is timed (setup is excluded).
``--end-to-end`` writes the data set as CSV files to a temporary directory and times
``pipeline.run``: reading, validating, allocating and writing.

Each run repeats the same work; the best is the headline figure and the slowest shows the spread.
To compare two versions, alternate between them in one session, pointing ``PYTHONPATH`` at the
``src`` directory of the other version's checkout.
"""

import argparse
import csv
import random
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from balance_the_loan_books.allocator import Allocator
from balance_the_loan_books.models import CovenantRow, Facility, Loan
from balance_the_loan_books.pipeline import run

_STATES = ("AZ", "CA", "MO", "NY", "TX", "VT", "WA")
_RATES = tuple(map(Decimal, ("0.02", "0.04", "0.06", "0.08")))
_MAXIMA = (None, Decimal("0.06"), Decimal("0.09"))
_LIKELIHOODS = tuple(map(Decimal, ("0.01", "0.05", "0.09")))
_LOAN_RATE = Decimal("0.25")


@dataclass(frozen=True)
class Dataset:
    facilities: list[Facility]
    rows: list[CovenantRow]
    loans: list[Loan]


def generate(n_loans: int, n_facilities: int, seed: int) -> Dataset:
    """Seeded data with less capacity than demand, and four covenant rows per facility."""
    rng = random.Random(seed)
    facilities = [
        Facility(
            id=i,
            bank_id=1,
            interest_rate=rng.choice(_RATES),
            amount=n_loans * 45_000 // n_facilities,
        )
        for i in range(1, n_facilities + 1)
    ]
    rows = [
        CovenantRow(
            facility_id=rng.randint(1, n_facilities),
            max_default_likelihood=rng.choice(_MAXIMA),
            bank_id=1,
            banned_state=rng.choice(_STATES),
        )
        for _ in range(4 * n_facilities)
    ]
    loans = [
        Loan(
            id=i,
            interest_rate=_LOAN_RATE,
            amount=rng.randint(5_000, 95_000),
            default_likelihood=rng.choice(_LIKELIHOODS),
            state=rng.choice(_STATES),
        )
        for i in range(1, n_loans + 1)
    ]
    return Dataset(facilities, rows, loans)


def _write_csv(path: Path, header: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)


def write_dataset(data: Dataset, directory: Path) -> None:
    _write_csv(directory / "banks.csv", ("id", "name"), [(1, "Bank A")])
    _write_csv(
        directory / "facilities.csv",
        ("amount", "interest_rate", "id", "bank_id"),
        [(f.amount, f.interest_rate, f.id, f.bank_id) for f in data.facilities],
    )
    _write_csv(
        directory / "covenants.csv",
        ("facility_id", "max_default_likelihood", "bank_id", "banned_state"),
        [(r.facility_id, r.max_default_likelihood, r.bank_id, r.banned_state) for r in data.rows],
    )
    _write_csv(
        directory / "loans.csv",
        ("interest_rate", "amount", "id", "default_likelihood", "state"),
        [(n.interest_rate, n.amount, n.id, n.default_likelihood, n.state) for n in data.loans],
    )


def time_assign(data: Dataset) -> tuple[float, int]:
    """CPU seconds to assign every loan with a fresh allocator, and how many were funded."""
    allocator = Allocator(data.facilities, data.rows)
    assign = allocator.assign
    funded = 0
    start = time.process_time()
    for loan in data.loans:
        if assign(loan) is not None:
            funded += 1
    return time.process_time() - start, funded


def time_end_to_end(directory: Path) -> tuple[float, int]:
    """CPU seconds for a whole run over the files in ``directory``, and how many were funded."""
    start = time.process_time()
    summary = run(directory, directory / "output")
    return time.process_time() - start, summary.funded


def _report(measure: Callable[[], tuple[float, int]], n_loans: int, runs: int) -> None:
    results = [measure() for _ in range(runs)]
    times = sorted(seconds for seconds, _ in results)
    print(f"funded {results[0][1]} of {n_loans} loans")
    print(f"CPU seconds over {runs} runs: best {times[0]:.3f}, worst {times[-1]:.3f}")
    print(f"loans per second: best {n_loans / times[0]:,.0f}, worst {n_loans / times[-1]:,.0f}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure allocator throughput.")
    parser.add_argument("--loans", type=int, default=100_000)
    parser.add_argument("--facilities", type=int, default=500)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--end-to-end", action="store_true", help="time pipeline.run on CSV files")
    args = parser.parse_args()
    if min(args.loans, args.facilities, args.runs) < 1:
        parser.error("--loans, --facilities and --runs must be at least 1")
    data = generate(args.loans, args.facilities, args.seed)
    if not args.end_to_end:
        _report(lambda: time_assign(data), args.loans, args.runs)
        return
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        write_dataset(data, directory)
        _report(lambda: time_end_to_end(directory), args.loans, args.runs)


if __name__ == "__main__":
    main()
