"""Why loans are unfunded: ``decide``, the audit file, the run summary and their guarantees."""

import csv
import errno
import json
import os
import sys
import tempfile
import tracemalloc
import unicodedata
from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import override
from unittest import mock

import pytest
from hypothesis import given

import checker
from balance_the_loan_books import allocator as allocator_module
from balance_the_loan_books import pipeline, yields
from balance_the_loan_books.allocator import Allocator, TieBreak
from balance_the_loan_books.cli import main
from balance_the_loan_books.covenants import BannedState, Covenant, MaxDefaultLikelihood
from balance_the_loan_books.io import AuditLog, InputError, iter_loans
from balance_the_loan_books.models import Decision, Loan, Reason
from balance_the_loan_books.pipeline import FacilityUsage, RunSummary, run
from datasets import Dataset, datasets
from helpers import DATA, make_facility, make_loan, read_text, write_dataset

OUTPUTS = ("assignments.csv", "yields.csv")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX links")


@dataclass(frozen=True)
class MinAmount(Covenant):
    minimum: int

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.amount >= self.minimum


def _decide(facilities: dict[int, tuple[str, int, list[Covenant]]], **loan: object) -> Decision:
    """Decide one loan against ``{id: (rate, capacity, covenants)}``."""
    allocator = Allocator.from_covenants(
        [make_facility(id=i, interest_rate=r, amount=a) for i, (r, a, _) in facilities.items()],
        {i: c for i, (_, _, c) in facilities.items()},
    )
    return allocator.decide(make_loan(**loan))  # type: ignore[arg-type]


# --- decide and remaining ----------------------------------------------------------------------


def test_funded_decision_has_the_exact_yield() -> None:
    decision = _decide({7: ("0.05", 1000, [])})
    assert decision == Decision(
        loan_id=1, facility_id=7, reason=Reason.FUNDED, expected_yield=Decimal("77")
    )


@pytest.mark.parametrize(
    "facilities",
    [
        {},
        {1: ("0.05", 999, [])},
        {1: ("0.05", 0, [BannedState("MO")]), 2: ("0.06", 999, [BannedState("MO")])},
    ],
    ids=["no-facilities", "too-small", "too-small-and-banned"],
)
def test_no_capacity(facilities: dict[int, tuple[str, int, list[Covenant]]]) -> None:
    decision = _decide(facilities)
    assert (decision.facility_id, decision.reason) == (None, Reason.NO_CAPACITY)
    assert (decision.expected_yield, decision.blocked_by) == (None, ())


def test_covenants_even_when_cheaper_facilities_were_full() -> None:
    decision = _decide(
        {
            1: ("0.01", 10, [MaxDefaultLikelihood(Decimal(0))]),  # full: not reported
            2: ("0.05", 1000, [BannedState("MO")]),
            3: ("0.09", 1000, [MinAmount(5000)]),  # dearer: not reported
        }
    )
    assert (decision.reason, decision.blocked_by) == (Reason.COVENANTS, ("BannedState",))


@pytest.mark.parametrize("tie_break", list(TieBreak))
def test_every_cheapest_facility_with_room_is_reported(tie_break: TieBreak) -> None:
    allocator = Allocator.from_covenants(
        [make_facility(id=i, interest_rate=r) for i, r in ((1, "0.05"), (2, "0.050"), (3, "0.05"))],
        {
            1: [MinAmount(5000), MinAmount(6000)],  # listed once
            2: [BannedState("MO"), BannedState("VT")],
            3: [MaxDefaultLikelihood(Decimal("0.02")), BannedState("MO")],  # the first one allows
        },
        tie_break=tie_break,
    )
    assert allocator.decide(make_loan()).blocked_by == ("BannedState", "MinAmount")


def test_assign_matches_decide_and_does_not_explain(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Allocator, "_blocked_by", mock.Mock(side_effect=AssertionError))
    allocator = Allocator([make_facility(amount=1000)], [])
    assert [allocator.assign(make_loan()), allocator.assign(make_loan())] == [1, None]


@pytest.mark.parametrize("method", ["assign", "decide"])
def test_money_context_is_entered_once_per_funded_loan(
    method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered: list[None] = []
    real = yields.money_context

    def counting() -> AbstractContextManager[Context]:
        entered.append(None)
        return real()

    monkeypatch.setattr(yields, "money_context", counting)
    monkeypatch.setattr(allocator_module, "money_context", counting)
    call = getattr(Allocator([make_facility(amount=2000)], []), method)
    for _ in range(3):  # two funded, one not
        call(make_loan())
    assert len(entered) == 2


def test_decide_is_exact_under_a_coarse_caller_context() -> None:
    with localcontext(prec=2):
        decision = _decide({1: ("0.012345", 10**9, [])}, amount=123_456_789)
    assert decision.expected_yield == Decimal("14154938.142795")


def test_decide_rejects_a_non_positive_amount() -> None:
    with pytest.raises(ValueError, match="must be positive"):
        _decide({1: ("0.05", 10, [])}, amount=0)


def test_remaining_is_sorted_by_id_and_tracks_funding() -> None:
    allocator = Allocator(
        [make_facility(id=9, interest_rate="0.01"), make_facility(id=2, amount=50)], []
    )
    allocator.assign(make_loan())
    assert allocator.remaining() == [(2, 50), (9, 999_000)]


# --- the audit file and the summary ------------------------------------------------------------


def _mixed_input(root: Path) -> Path:
    """One funded loan, one refused by covenants, one too large; a zero-capacity facility."""
    return write_dataset(
        root,
        facilities=((1000, "0.05", 1, 1), (0, "0.09", 2, 1)),
        covenants=((1, "0.05", 1, "VT"),),
        loans=(
            ("0.15", 600, 1, "0.01", "MO"),
            ("0.15", 100, 2, "0.09", "VT"),
            ("0.15", 500, 3, "0.01", "MO"),
        ),
    )


def _args(input_dir: Path, output_dir: Path, *extra: str | Path) -> list[str]:
    return ["--input-dir", str(input_dir), "--output-dir", str(output_dir), *map(str, extra)]


def test_audit_file_and_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    input_dir = _mixed_input(tmp_path / "ds")
    out = tmp_path / "out"
    audit, summary = tmp_path / "a" / "audit.csv", tmp_path / "s" / "summary.json"
    assert main(_args(input_dir, out, "--audit-file", audit, "--summary-json", summary)) == 0
    assert read_text(audit) == (
        "loan_id,facility_id,reason,expected_yield\n"
        "1,1,funded,53.1000\n"
        "2,,covenants:BannedState;MaxDefaultLikelihood,\n"
        "3,,no_capacity,\n"
    )
    assert read_text(summary).endswith("}\n")
    assert json.loads(read_text(summary)) == {
        "loans": 3,
        "funded": 1,
        "unfunded": 2,
        "unfunded_amount": 600,
        "facilities": 2,
        "utilisation": [
            {"facility_id": 1, "capacity": 1000, "used": 600, "remaining": 400},
            {"facility_id": 2, "capacity": 0, "used": 0, "remaining": 0},
        ],
    }
    assert capsys.readouterr().err.splitlines() == [
        f"funded 1 of 3 loans across 2 facilities; wrote {out}",
        "unfunded 2 loans totalling 600 cents; utilisation: 1=60.0%, 2=n/a",
    ]


def test_utilisation_is_exact() -> None:
    usage = FacilityUsage(facility_id=1, capacity=3, used=1, remaining=2)
    assert usage.utilisation == Fraction(1, 3)
    assert FacilityUsage(facility_id=1, capacity=0, used=0, remaining=0).utilisation is None


def test_summary_line_stays_short_with_many_facilities(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    facilities = [(1000, "0.05", i, 1) for i in range(1, 24)]
    input_dir = write_dataset(tmp_path, facilities=facilities)
    assert main(_args(input_dir, tmp_path / "out")) == 0
    second = capsys.readouterr().err.splitlines()[1]
    assert second.endswith("20=0.0%, and 3 more (see --summary-json)")


def test_a_facility_that_is_not_full_never_shows_100_percent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = write_dataset(
        tmp_path,
        facilities=((10_000, "0.05", 1, 1),),
        loans=(("0.15", 9999, 1, "0", "MO"),),
    )
    assert main(_args(input_dir, tmp_path / "out")) == 0
    assert capsys.readouterr().err.splitlines()[1].endswith("utilisation: 1=99.9%")


def test_one_facility_past_the_limit_is_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    facilities = [(1000, "0.05", i, 1) for i in range(1, 22)]
    assert main(_args(write_dataset(tmp_path, facilities=facilities), tmp_path / "out")) == 0
    second = capsys.readouterr().err.splitlines()[1]
    assert second.endswith("20=0.0%, and 1 more (see --summary-json)")


def test_yields_are_plain_decimals_without_an_exponent(tmp_path: Path) -> None:
    input_dir = write_dataset(
        tmp_path,
        facilities=((10**14 + 1, "1E-30", 1, 1),),
        loans=(("0", 1, 1, "0", "MO"), ("1E+6", 10**14, 2, "0", "MO")),
    )
    run(input_dir, tmp_path / "out", audit_file=tmp_path / "audit.csv")
    rows = list(csv.reader(read_text(tmp_path / "audit.csv").splitlines()))[1:]
    assert rows[0][3] == "-0." + "0" * 29 + "1"
    assert "E" not in rows[1][3].upper()
    assert checker.read_audit(tmp_path / "audit.csv")[1][3] == Fraction(10**20) - Fraction(
        1, 10**16
    )


def test_outputs_are_unchanged_by_the_new_flags_and_no_extra_files_appear(tmp_path: Path) -> None:
    plain, flagged = tmp_path / "plain", tmp_path / "flagged"
    run(DATA / "large" / "input", plain)
    run(
        DATA / "large" / "input",
        flagged,
        audit_file=tmp_path / "audit.csv",
        summary_json=tmp_path / "summary.json",
    )
    for directory in (plain, flagged):
        assert sorted(p.name for p in directory.iterdir()) == list(OUTPUTS)
    for name in OUTPUTS:
        committed = (DATA / "large" / "output" / name).read_bytes().replace(b"\r\n", b"\n")
        assert (plain / name).read_bytes() == (flagged / name).read_bytes() == committed


# --- the independent checker -------------------------------------------------------------------


def _assert_audit_matches_checker(input_dir: Path, work: Path, tie_break: TieBreak) -> None:
    run(input_dir, work / "out", tie_break=tie_break, audit_file=work / "audit.csv")
    rows = checker.read_audit(work / "audit.csv")
    assert rows == checker.audit(checker.load(input_dir), tie_break.value)
    with (work / "out" / "yields.csv").open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            fid = int(row["facility_id"])
            total = sum((v for _, f, _, v in rows if f == fid and v is not None), Fraction(0))
            assert checker.round_half_up(total) == int(row["expected_yield"])


@pytest.mark.parametrize("tie_break", list(TieBreak))
@pytest.mark.parametrize("name", ["small", "large"])
def test_checker_confirms_the_audit_of_the_bundled_data(
    name: str, tie_break: TieBreak, tmp_path: Path
) -> None:
    _assert_audit_matches_checker(DATA / name / "input", tmp_path, tie_break)


def test_loan_425_is_unfunded_for_lack_of_capacity(tmp_path: Path) -> None:
    run(DATA / "large" / "input", tmp_path / "out", audit_file=tmp_path / "audit.csv")
    unfunded = [row for row in checker.read_audit(tmp_path / "audit.csv") if row[1] is None]
    assert unfunded == [(425, None, "no_capacity", None)]


@given(dataset=datasets())
def test_checker_agrees_with_the_audit_on_random_datasets(dataset: Dataset) -> None:
    with tempfile.TemporaryDirectory() as work:
        input_dir = write_dataset(
            Path(work),
            banks=dataset.banks,
            facilities=dataset.facilities,
            covenants=dataset.covenants,
            loans=dataset.loans,
        )
        _assert_audit_matches_checker(input_dir, Path(work), TieBreak.LOWEST_ID)


# --- paths that would overwrite something ------------------------------------------------------


def _tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _assert_refused(
    tmp_path: Path,
    flags: list[str | Path],
    capsys: pytest.CaptureFixture[str],
    named: str = "--",
) -> None:
    before = _tree(tmp_path)
    assert main(_args(tmp_path / "input", tmp_path / "out", *flags)) == 1
    assert capsys.readouterr().err.startswith(f"error: {named}")
    assert _tree(tmp_path) == before


FLAGS = ["--audit-file", "--summary-json"]
TAKEN = [
    "input/banks.csv",
    "input/facilities.csv",
    "input/covenants.csv",
    "input/loans.csv",
    "out/assignments.csv",
    "out/yields.csv",
    "out/../out/yields.csv",
    "out/Yields.CSV",
    "out/yields.csv/inside",
]


@pytest.mark.parametrize("previous_run", [False, True])
@pytest.mark.parametrize("target", TAKEN)
@pytest.mark.parametrize("flag", FLAGS)
def test_a_path_that_clashes_is_refused(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flag: str,
    target: str,
    previous_run: bool,
) -> None:
    input_dir = _mixed_input(tmp_path)
    if previous_run:
        run(input_dir, tmp_path / "out")
    _assert_refused(tmp_path, [flag, tmp_path / target], capsys, f"{flag} {tmp_path / target} ")


@pytest.mark.parametrize("flag", FLAGS)
def test_a_relative_path_to_an_output_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flag: str,
) -> None:
    _mixed_input(tmp_path)
    monkeypatch.chdir(tmp_path)
    _assert_refused(tmp_path, [flag, "out/yields.csv"], capsys)


@posix_only
@pytest.mark.parametrize("link", [Path.symlink_to, Path.hardlink_to], ids=["symlink", "hardlink"])
@pytest.mark.parametrize("target", ["input/loans.csv", "out/assignments.csv"])
def test_a_link_to_a_used_file_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], target: str, link: object
) -> None:
    run(_mixed_input(tmp_path), tmp_path / "out")
    link(tmp_path / "alias", tmp_path / target)  # type: ignore[operator]
    _assert_refused(tmp_path, ["--audit-file", tmp_path / "alias"], capsys)


@posix_only
def test_a_path_through_a_linked_directory_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _mixed_input(tmp_path)
    (tmp_path / "alias").symlink_to(tmp_path / "out", target_is_directory=True)
    _assert_refused(tmp_path, ["--summary-json", tmp_path / "alias" / "yields.csv"], capsys)


def test_the_two_new_files_may_not_be_the_same(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _mixed_input(tmp_path)
    same = tmp_path / "same"
    _assert_refused(tmp_path, ["--audit-file", same, "--summary-json", same], capsys)


@pytest.mark.parametrize("path", [".", ".."])
def test_a_path_without_a_file_name_is_refused(tmp_path: Path, path: str) -> None:
    with pytest.raises(InputError, match="not a file path"):
        run(_mixed_input(tmp_path), tmp_path / "out", audit_file=Path(path))


@posix_only
@pytest.mark.parametrize(
    ("output_dir", "flags", "named"),
    [
        ("out", {"--audit-file": "link"}, "--audit-file"),
        ("linked_out", {"--audit-file": "linked_out"}, "--audit-file"),
        ("out", {"--audit-file": "link/a.csv", "--summary-json": "link"}, "--summary-json"),
        ("out", {"--summary-json": "fifo"}, "--summary-json"),
        ("out", {"--audit-file": "v1"}, "--audit-file"),
    ],
    ids=["link-to-directory", "linked-output-dir", "link-used-as-parent", "fifo", "directory"],
)
def test_a_path_that_is_not_a_regular_file_is_refused_before_any_input_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output_dir: str,
    flags: dict[str, str],
    named: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("v1").mkdir()
    Path("link").symlink_to("v1", target_is_directory=True)
    Path("linked_out").symlink_to("v1", target_is_directory=True)
    os.mkfifo("fifo")
    argv = _args(tmp_path / "no-input", Path(output_dir), *(a for f in flags.items() for a in f))
    assert main(argv) == 1
    assert capsys.readouterr().err == (
        f"error: {named} exists and is not a regular file: {flags[named]}\n"
    )
    assert Path("link").is_symlink() and Path("linked_out").is_symlink()
    assert Path("fifo").is_fifo()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["fifo", "link", "linked_out", "v1"]
    assert not list(Path("v1").iterdir())


@pytest.mark.parametrize(
    ("output_dir", "flags", "named"),
    [
        ("out/sub", {"--audit-file": "out"}, "--audit-file"),
        ("out", {"--audit-file": "rep/audit.csv", "--summary-json": "rep"}, "--summary-json"),
        ("out", {"--audit-file": "rep", "--summary-json": "rep/s.json"}, "--summary-json"),
    ],
)
def test_a_path_needed_as_a_directory_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    output_dir: str,
    flags: dict[str, str],
    named: str,
) -> None:
    _mixed_input(tmp_path)
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    extra = (a for f in flags.items() for a in f)
    assert main(_args(tmp_path / "input", Path(output_dir), *extra)) == 1
    assert capsys.readouterr().err.startswith(f"error: {named} {Path(flags[named])} ")
    assert sorted(tmp_path.rglob("*")) == before


COMPOSED = unicodedata.normalize("NFC", "caf\u00e9")
DECOMPOSED = unicodedata.normalize("NFD", COMPOSED)


@pytest.mark.parametrize(
    ("output_dir", "audit", "summary"),
    [
        (COMPOSED, None, f"{DECOMPOSED}/yields.csv"),
        (DECOMPOSED, f"{COMPOSED}/assignments.csv", None),
        ("out", COMPOSED, DECOMPOSED),
    ],
)
def test_two_unicode_forms_of_one_new_name_are_refused(
    tmp_path: Path, output_dir: str, audit: str | None, summary: str | None
) -> None:
    input_dir = _mixed_input(tmp_path)
    before = _tree(tmp_path)
    with pytest.raises(InputError, match="is the same file"):
        run(
            input_dir,
            tmp_path / output_dir,
            audit_file=None if audit is None else tmp_path / audit,
            summary_json=None if summary is None else tmp_path / summary,
        )
    assert _tree(tmp_path) == before


@posix_only
@pytest.mark.parametrize("previous_run", [False, True])
def test_a_volume_alias_of_an_output_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], previous_run: bool
) -> None:
    real = tmp_path.resolve()
    alias = Path("/System/Volumes/Data", real.relative_to(real.anchor))
    if not alias.exists():
        pytest.skip("no /System/Volumes/Data alias of the temporary directory")
    input_dir = _mixed_input(tmp_path)
    if previous_run:
        run(input_dir, tmp_path / "out")
    _assert_refused(tmp_path, ["--summary-json", alias / "out" / "yields.csv"], capsys)


@pytest.mark.parametrize("name", ["yields.csv.audit", "yields"])
def test_a_name_that_only_starts_like_an_output_is_allowed(tmp_path: Path, name: str) -> None:
    out = tmp_path / "out"
    run(_mixed_input(tmp_path), out, audit_file=out / name)
    assert read_text(out / name).startswith("loan_id,facility_id,reason,")


@posix_only
def test_a_link_to_a_file_is_replaced_by_the_new_file(tmp_path: Path) -> None:
    other, link = tmp_path / "other", tmp_path / "link"
    other.write_text("kept")
    link.symlink_to(other)
    run(_mixed_input(tmp_path), tmp_path / "out", summary_json=link)
    assert not link.is_symlink()
    assert other.read_text() == "kept"
    assert read_text(link).endswith("}\n")


# --- staged with the two outputs ---------------------------------------------------------------

ALL_FOUR = ["assignments.csv", "audit.csv", "yields.csv", "summary.json"]
"""In rename order."""


def _run_all(input_dir: Path, out: Path) -> RunSummary:
    return run(input_dir, out, audit_file=out / "audit.csv", summary_json=out / "summary.json")


@pytest.mark.parametrize("failing", range(4))
def test_a_failed_rename_leaves_later_files_old_and_no_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    out = tmp_path / "out"
    _run_all(write_dataset(tmp_path / "old"), out)
    before = _tree(out)
    new_input = _mixed_input(tmp_path / "new")
    _run_all(new_input, tmp_path / "expected")
    after = _tree(tmp_path / "expected")
    real = Path.replace
    renamed: list[str] = []

    def replace(self: Path, target: Path) -> Path:
        if len(renamed) == failing:
            raise OSError(errno.EIO, "injected")
        renamed.append(target.name)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", replace)
    with pytest.raises(OSError, match="injected"):
        _run_all(new_input, out)
    assert renamed == ALL_FOUR[:failing]
    assert _tree(out) == {n: (after if n in renamed else before)[n] for n in ALL_FOUR}


@pytest.mark.parametrize("failing", range(1, 5))
def test_a_failed_sync_leaves_every_previous_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: int
) -> None:
    out = tmp_path / "out"
    _run_all(write_dataset(tmp_path / "old"), out)
    before = _tree(out)
    calls: list[int] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        calls.append(fd)
        if len(calls) == failing:
            raise OSError(errno.EIO, "injected")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError, match="injected"):
        _run_all(_mixed_input(tmp_path / "new"), out)
    assert _tree(out) == before


@pytest.mark.parametrize("blocked", ["audit.csv", "summary.json"])
def test_a_directory_in_the_way_of_a_new_file_keeps_everything(
    tmp_path: Path, blocked: str
) -> None:
    out = tmp_path / "out"
    (out / blocked).mkdir(parents=True)
    with pytest.raises(InputError, match="not a regular file"):
        _run_all(_mixed_input(tmp_path), out)
    assert [p.name for p in out.iterdir()] == [blocked]


# --- streaming ---------------------------------------------------------------------------------


def test_each_audit_row_is_written_before_the_next_loan_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    real_record = AuditLog.record

    def reading(path: Path) -> Iterator[Loan]:
        for loan in iter_loans(path):
            events.append(f"read {loan.id}")
            yield loan

    def record(self: AuditLog, decision: Decision) -> None:
        events.append(f"audit {decision.loan_id}")
        real_record(self, decision)

    monkeypatch.setattr(pipeline, "iter_loans", reading)
    monkeypatch.setattr(AuditLog, "record", record)
    _run_all(_mixed_input(tmp_path), tmp_path / "out")
    assert events == [f"{what} {i}" for i in (1, 2, 3) for what in ("read", "audit")]


def test_memory_does_not_grow_with_the_loans_when_auditing(tmp_path: Path) -> None:
    def peak(count: int) -> int:
        root = tmp_path / str(count)
        loans = [("0.15", 100, i, "0.02", "MO") for i in range(1, count + 1)]
        input_dir = write_dataset(root, facilities=((100_000, "0.05", 1, 1),), loans=loans)
        del loans
        tracemalloc.start()
        try:
            _run_all(input_dir, root / "out")
            return tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    peak(10)  # pays for the lazy imports
    small, large = peak(2_000), peak(20_000)  # both fill the facility and overflow it
    assert large < 2 * small + 64 * 1024, (small, large)
