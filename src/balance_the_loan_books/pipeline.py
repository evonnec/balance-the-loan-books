"""Wire the readers, the allocator and the writers together."""

import os
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
lazy import json
lazy import unicodedata
lazy from fractions import Fraction

from balance_the_loan_books.allocator import Allocator, TieBreak
from balance_the_loan_books.covenants import DEFAULT_BUILDERS, CovenantBuilder
from balance_the_loan_books.io import (
    AuditLog,
    InputError,
    iter_loans,
    read_banks,
    read_covenants,
    read_facilities,
    write_outputs,
)
from balance_the_loan_books.models import Cents, CovenantRow, Facility, FacilityId, LoanId


@dataclass(frozen=True, slots=True, kw_only=True)
class FacilityUsage:
    """How much of one facility's capacity a run used."""

    facility_id: FacilityId
    capacity: Cents
    used: Cents
    remaining: Cents

    @property
    def utilisation(self) -> Fraction | None:
        """``used / capacity``, exactly; ``None`` for a facility with no capacity."""
        return Fraction(self.used, self.capacity) if self.capacity else None


@dataclass(frozen=True, slots=True, kw_only=True)
class RunSummary:
    loans: int
    funded: int
    facilities: int
    unfunded_amount: Cents = 0
    """Total amount of the unfunded loans."""
    usage: tuple[FacilityUsage, ...] = ()
    """One entry per facility, sorted by facility id."""

    @property
    def unfunded(self) -> int:
        return self.loans - self.funded

    def to_json(self) -> str:
        """The summary as JSON. Every number is an integer (money in cents), so all are exact.

        A facility's utilisation ratio is ``used / capacity``; it is left to the reader, since as
        a decimal it would often have to be rounded.
        """
        data = {
            "loans": self.loans,
            "funded": self.funded,
            "unfunded": self.unfunded,
            "unfunded_amount": self.unfunded_amount,
            "facilities": self.facilities,
            "utilisation": [asdict(u) for u in self.usage],
        }
        return json.dumps(data, indent=2) + "\n"


def validate_references(
    facilities: list[Facility], rows: list[CovenantRow], bank_ids: set[int]
) -> None:
    """Raise :class:`InputError` for duplicate facility ids or dangling references."""
    ids: set[int] = set()
    for facility in facilities:
        if facility.id in ids:
            raise InputError(f"duplicate facility id: {facility.id}")
        ids.add(facility.id)
        if facility.bank_id not in bank_ids:
            raise InputError(f"facility {facility.id} references unknown bank {facility.bank_id}")
    for row in rows:
        if row.facility_id is not None and row.facility_id not in ids:
            raise InputError(f"covenant references unknown facility {row.facility_id}")
        if row.bank_id not in bank_ids:
            raise InputError(f"covenant references unknown bank {row.bank_id}")


_INPUT_NAMES = ("banks.csv", "facilities.csv", "covenants.csv", "loans.csv")


def _folded(name: str) -> str:
    """``name`` without differences of letter case or Unicode form."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _keys(path: Path) -> tuple[tuple[object, ...], tuple[object, ...]]:
    """Where ``path`` leads, links followed: by name, and by what already exists of it.

    The second key starts with the identity of the nearest existing file or directory, which
    sees through hard links and other names for one directory, such as a volume alias.
    """
    real = Path(os.path.realpath(path))
    names = tuple(map(_folded, real.parts))
    found = next((p for p in (real, *real.parents) if p.exists()), Path(real.anchor))
    info = found.stat()
    return names, ((info.st_dev, info.st_ino), *names[len(found.parts) :])


def _clashes(path: Path, other: Path) -> bool:
    """True if the two are one file, or one of them needs the other as a directory.

    Names differing only in letter case or Unicode form count as the same, since they are one
    file on some file systems and it may not exist yet.
    """
    return any(
        mine[: len(theirs)] == theirs[: len(mine)]
        for mine, theirs in zip(_keys(path), _keys(other), strict=True)
    )


def _check_extra_paths(extras: Sequence[tuple[str, Path | None]], used: list[Path]) -> None:
    """Raise :class:`InputError` if an optional output cannot be written without harm."""
    for flag, path in extras:
        if path is None:
            continue
        if path.name in ("", ".."):
            raise InputError(f"{flag} is not a file path: {path}")
        # Renaming over a link to a directory, or a FIFO, would destroy it.
        if path.exists() and not path.is_file():
            raise InputError(f"{flag} exists and is not a regular file: {path}")
        for other in used:
            if _clashes(path, other):
                raise InputError(f"{flag} {path} is the same file as, inside or above {other}")
        used.append(path)


def run(
    input_dir: Path,
    output_dir: Path,
    *,
    tie_break: TieBreak = TieBreak.LOWEST_ID,
    builders: Sequence[CovenantBuilder] = DEFAULT_BUILDERS,
    audit_file: Path | None = None,
    summary_json: Path | None = None,
) -> RunSummary:
    """Read ``input_dir/*.csv`` and write ``output_dir/assignments.csv`` and ``yields.csv``.

    Loans are read lazily and each assignment is written as soon as it is decided; yields are
    computed once the stream ends. Neither previous file is replaced until both new ones are
    complete (see :func:`~balance_the_loan_books.io.write_outputs`). ``tie_break`` and ``builders``
    are passed to :class:`~balance_the_loan_books.allocator.Allocator`; ``builders`` also
    decides which columns ``covenants.csv`` may have.

    ``audit_file`` receives one row per loan saying why it was or was not funded, streamed like
    the assignments; ``summary_json`` receives the returned summary (`RunSummary.to_json`). Both
    are replaced along with the two outputs. :class:`InputError` is raised before anything is
    read or written if either path exists and is not a regular file (links are followed), or
    names an input, an output or the other, or a place inside or above one of them.
    """
    assignments_path = output_dir / "assignments.csv"
    yields_path = output_dir / "yields.csv"
    _check_extra_paths(
        (("--audit-file", audit_file), ("--summary-json", summary_json)),
        [*(input_dir / name for name in _INPUT_NAMES), assignments_path, yields_path],
    )
    banks = read_banks(input_dir / "banks.csv")
    facilities = read_facilities(input_dir / "facilities.csv")
    bank_ids = {b.id for b in banks}
    # Facilities are checked first so that each facility id names exactly one bank.
    validate_references(facilities, [], bank_ids)
    covenant_rows = read_covenants(
        input_dir / "covenants.csv", {f.id: f.bank_id for f in facilities}, builders
    )
    validate_references(facilities, covenant_rows, bank_ids)
    allocator = Allocator(facilities, covenant_rows, tie_break=tie_break, builders=builders)

    loans = 0
    funded = 0
    unfunded_amount = 0
    audit = None if audit_file is None else AuditLog(audit_file)

    def decisions() -> Iterator[tuple[LoanId, FacilityId | None]]:
        nonlocal loans, funded, unfunded_amount
        for loan in iter_loans(input_dir / "loans.csv"):
            if audit is None:
                facility_id = allocator.assign(loan)
            else:
                decision = allocator.decide(loan)
                audit.record(decision)
                facility_id = decision.facility_id
            loans += 1
            if facility_id is None:
                unfunded_amount += loan.amount
            else:
                funded += 1
            yield loan.id, facility_id

    def summarise() -> RunSummary:
        capacity = {f.id: f.amount for f in facilities}
        return RunSummary(
            loans=loans,
            funded=funded,
            facilities=len(facilities),
            unfunded_amount=unfunded_amount,
            usage=tuple(
                FacilityUsage(
                    facility_id=facility_id,
                    capacity=capacity[facility_id],
                    used=capacity[facility_id] - remaining,
                    remaining=remaining,
                )
                for facility_id, remaining in allocator.remaining()
            ),
        )

    write_outputs(
        assignments_path,
        decisions(),
        yields_path,
        allocator.yields,
        audit=audit,
        summary=None if summary_json is None else (summary_json, lambda: summarise().to_json()),
    )
    return summarise()
