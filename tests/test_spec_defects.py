"""Strict ``xfail`` tests pinning the agreed behaviour for each confirmed defect.

Every test asserts the *end* behaviour a user sees (for input problems: exit code 1, one stderr
line starting ``error:`` that names the file and ``line N``, no traceback, previous outputs
untouched). They fail on the current code, which ``xfail(strict=True)`` records; once a defect is
fixed the test XPASSes, strict mode fails the suite, and the marker is removed. ``#N`` is the
GitHub issue the behaviour belongs to. Tests that already pass (current behaviour that the fix
must keep) are ordinary tests, not xfails.

Test inputs derive from ``data/small/input``; unless a test says otherwise, the replaced
line is line 2 (the first data row), so expected messages name ``line 2``.
"""

import contextlib
import csv
import os
import re
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from balance_the_loan_books.allocator import Allocator
from balance_the_loan_books.cli import main
from helpers import DATA, make_facility, make_loan, read_text, write_dataset

FILES = ("banks.csv", "facilities.csv", "covenants.csv", "loans.csv")


def defect(issue: int, text: str) -> pytest.MarkDecorator:
    """The strict xfail marker, tagged with its issue number."""
    return pytest.mark.xfail(strict=True, reason=f"#{issue}: {text}")


def small_input(tmp_path: Path) -> Path:
    target = tmp_path / "ds" / "input"
    shutil.copytree(DATA / "small" / "input", target)
    return target


def replace_line(path: Path, line: int, new: bytes) -> None:
    """Replace the 1-based ``line`` of ``path`` (keeping all other bytes, ``\\n`` endings)."""
    lines = path.read_bytes().replace(b"\r\n", b"\n").split(b"\n")
    lines[line - 1] = new
    path.write_bytes(b"\n".join(lines))


def run_cli(input_dir: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """Run the CLI against ``input_dir`` (outputs next to it); return (exit code, stderr)."""
    code = main(["--input-dir", str(input_dir), "--output-dir", str(input_dir.parent / "output")])
    return code, capsys.readouterr().err


def assert_rejected(
    input_dir: Path, capsys: pytest.CaptureFixture[str], name: str, line: int | None = 2
) -> None:
    """Exit 1, a single ``error:`` line naming the file (and line), and no traceback."""
    code, err = run_cli(input_dir, capsys)
    assert code == 1, f"exit code {code}, stderr: {err!r}"
    assert err.startswith("error: "), err
    assert err.count("\n") == 1, err
    assert "Traceback" not in err
    assert name in err, err
    if line is None:
        assert re.search(r"line \d+", err), err
    else:
        assert f"line {line}" in err, err


def rows_of(input_dir: Path, name: str) -> list[bytes]:
    """Lines of an input file (the bundled inputs use CRLF; it is normalised to LF)."""
    return input_dir.joinpath(name).read_bytes().replace(b"\r\n", b"\n").split(b"\n")


# --- #1: malformed rows ---------------------------------------------------------------------


@pytest.mark.parametrize("name", FILES)
def test_short_row_is_rejected_with_path_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    replace_line(input_dir / name, 2, b"1")
    assert_rejected(input_dir, capsys, name)


def test_short_loan_row_raises_input_error_with_line(tmp_path: Path) -> None:
    from balance_the_loan_books.io import InputError, iter_loans

    path = tmp_path / "l.csv"
    path.write_bytes(b"id,interest_rate,amount,default_likelihood,state\n1,0.1,10\n")
    with pytest.raises(InputError, match="line 2"):
        list(iter_loans(path))


@pytest.mark.parametrize("name", FILES)
def test_extra_field_is_rejected_with_path_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    good = rows_of(input_dir, name)[1]
    replace_line(input_dir / name, 2, good + b",9")
    assert_rejected(input_dir, capsys, name)


def test_unquoted_thousands_separator_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    replace_line(input_dir / "loans.csv", 2, b"0.15,10,552,1,0.02,MO")
    assert_rejected(input_dir, capsys, "loans.csv")
    assert not (input_dir.parent / "output" / "assignments.csv").exists()


NON_FINITE = ["NaN", "-NaN", "sNaN", "Infinity", "-Infinity", "inf"]
# (file, zero-based column in that file's header, human name)
NUMERIC_COLUMNS = [
    ("loans.csv", 0, "loan interest_rate"),
    ("loans.csv", 1, "loan amount"),
    ("loans.csv", 3, "loan default_likelihood"),
    ("facilities.csv", 1, "facility interest_rate"),
    ("facilities.csv", 0, "facility amount"),
    ("covenants.csv", 1, "covenant max_default_likelihood"),
]


NON_FINITE_CASES = [
    pytest.param(
        name,
        column,
        label,
        value,
        id=f"{name}-{label.replace(' ', '_')}-{value}",
    )
    for name, column, label in NUMERIC_COLUMNS
    for value in NON_FINITE
]


@pytest.mark.parametrize(("name", "column", "label", "value"), NON_FINITE_CASES)
def test_non_finite_number_is_rejected_with_path_and_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
    column: int,
    label: str,
    value: str,
) -> None:
    input_dir = small_input(tmp_path)
    fields = rows_of(input_dir, name)[1].split(b",")
    fields[column] = value.encode()
    replace_line(input_dir / name, 2, b",".join(fields))
    assert_rejected(input_dir, capsys, name)


@pytest.mark.parametrize("name", FILES)
def test_non_utf8_byte_is_rejected_with_path_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    fields = rows_of(input_dir, name)[1].split(b",")
    fields[-1] = b"Caf\xe9"
    replace_line(input_dir / name, 2, b",".join(fields))
    assert_rejected(input_dir, capsys, name, line=2)


def test_non_utf8_byte_deep_in_a_large_file_reports_its_physical_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The decoder works in chunks, so the reader's own line count lags far behind the bad byte.
    input_dir = small_input(tmp_path)
    rows = [b"interest_rate,amount,id,default_likelihood,state"]
    rows += [b"0.15,100,%d,0.01,MO" % i for i in range(1, 6000)]
    rows[5000] = b"0.15,100,5000,0.01,M\xe9"
    (input_dir / "loans.csv").write_bytes(b"\n".join(rows) + b"\n")
    assert_rejected(input_dir, capsys, "loans.csv", line=5001)


@pytest.mark.parametrize("name", FILES)
def test_huge_field_is_rejected_with_path_and_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    fields = rows_of(input_dir, name)[1].split(b",")
    fields[-1] = b"9" * 131_073
    replace_line(input_dir / name, 2, b",".join(fields))
    assert_rejected(input_dir, capsys, name)


def test_nan_loan_rate_leaves_previous_outputs_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    output_dir = input_dir.parent / "output"
    assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 0
    before = {p.name: p.read_bytes() for p in output_dir.iterdir()}
    capsys.readouterr()
    replace_line(input_dir / "loans.csv", 2, b"NaN,10552,1,0.02,MO")
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert err.startswith("error: ")
    assert {p.name: p.read_bytes() for p in output_dir.iterdir()} == before


# --- #21: unclosed and cross-line quotes -------------------------------------------------------


def open_quote(path: Path, line: int) -> None:
    """Open a quote, never closed, in the last column of the 1-based ``line``."""
    fields = path.read_bytes().replace(b"\r\n", b"\n").split(b"\n")[line - 1].split(b",")
    fields[-1] = b'"' + fields[-1]
    replace_line(path, line, b",".join(fields))


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("line", [1, 2], ids=["header", "first_row"])
def test_unclosed_quote_is_rejected_on_the_line_it_starts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, line: int
) -> None:
    input_dir = small_input(tmp_path)
    open_quote(input_dir / name, line)
    assert_rejected(input_dir, capsys, name, line=line)


def test_unclosed_quote_in_an_ignored_column_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    header, *rows = rows_of(input_dir, "loans.csv")
    lines = [header + b",note", *(row + b",x" for row in rows if row)]
    (input_dir / "loans.csv").write_bytes(b"\n".join(lines) + b"\n")
    open_quote(input_dir / "loans.csv", 2)
    assert_rejected(input_dir, capsys, "loans.csv")


def test_stray_quotes_pairing_up_across_lines_are_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    open_quote(input_dir / "loans.csv", 2)
    last = rows_of(input_dir, "loans.csv")[3]
    replace_line(input_dir / "loans.csv", 4, last + b'"')
    assert_rejected(input_dir, capsys, "loans.csv")


def test_unclosed_quote_leaves_previous_outputs_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    output_dir = input_dir.parent / "output"
    assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 0
    before = {p.name: p.read_bytes() for p in output_dir.iterdir()}
    capsys.readouterr()
    open_quote(input_dir / "loans.csv", 3)
    assert_rejected(input_dir, capsys, "loans.csv", line=3)
    assert {p.name: p.read_bytes() for p in output_dir.iterdir()} == before


def test_single_line_quoted_field_with_a_comma_is_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    fields = rows_of(input_dir, "banks.csv")[1].split(b",")
    fields[-1] = b'"Bank, Inc"'
    replace_line(input_dir / "banks.csv", 2, b",".join(fields))
    _assert_small_reference(input_dir, capsys)


# --- #2: value ranges, states, references ---------------------------------------------------

LOAN = ("0.1", 100, 1, "0.01", "MO")


def _dataset(
    tmp_path: Path,
    *,
    facilities: Any = ((1000, "0.05", 1, 1),),
    covenants: Any = (),
    loans: Any = (LOAN,),
    banks: Any = ((1, "A"), (2, "B")),
) -> Path:
    return write_dataset(
        tmp_path / "ds", banks=banks, facilities=facilities, covenants=covenants, loans=loans
    )


@pytest.mark.parametrize("amount", [-50, 0])
def test_non_positive_loan_amount_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], amount: int
) -> None:
    input_dir = _dataset(tmp_path, loans=[("0.1", amount, 1, "0.01", "MO")])
    assert_rejected(input_dir, capsys, "loans.csv")


def test_negative_facility_capacity_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = _dataset(tmp_path, facilities=[(-1, "0.05", 1, 1)])
    assert_rejected(input_dir, capsys, "facilities.csv")


@pytest.mark.parametrize("value", ["1.2", "-0.3"])
def test_loan_default_likelihood_out_of_range_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    input_dir = _dataset(tmp_path, loans=[("0.1", 100, 1, value, "MO")])
    assert_rejected(input_dir, capsys, "loans.csv")


@pytest.mark.parametrize("value", ["1.5", "-0.1"])
def test_covenant_max_default_likelihood_out_of_range_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    input_dir = _dataset(tmp_path, covenants=[(1, value, 1, None)])
    assert_rejected(input_dir, capsys, "covenants.csv")


@pytest.mark.parametrize("which", ["loan", "facility"])
def test_negative_interest_rate_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], which: str
) -> None:
    if which == "loan":
        input_dir = _dataset(tmp_path, loans=[("-0.1", 100, 1, "0.01", "MO")])
        assert_rejected(input_dir, capsys, "loans.csv")
    else:
        input_dir = _dataset(tmp_path, facilities=[(1000, "-0.05", 1, 1)])
        assert_rejected(input_dir, capsys, "facilities.csv")


def test_covenant_row_without_any_restriction_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = _dataset(tmp_path, covenants=[(None, None, 1, None)])
    assert_rejected(input_dir, capsys, "covenants.csv")


def test_covenant_bank_must_match_the_facility_bank(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = _dataset(
        tmp_path,
        facilities=[(1000, "0.05", 1, 1), (1000, "0.06", 2, 2)],
        covenants=[(1, None, 2, "MO")],  # facility 1 belongs to bank 1, the row says bank 2
    )
    assert_rejected(input_dir, capsys, "covenants.csv")


def test_duplicate_bank_ids_are_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = _dataset(tmp_path, banks=[(1, "A"), (1, "B")])
    assert_rejected(input_dir, capsys, "banks.csv", line=None)


@pytest.mark.parametrize("state", ["", "V", "VTX", "V1"])
def test_malformed_loan_state_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    input_dir = _dataset(tmp_path, loans=[("0.1", 100, 1, "0.01", state)])
    assert_rejected(input_dir, capsys, "loans.csv")


@pytest.mark.parametrize("state", ["V", "VTX", "V1"])
def test_malformed_banned_state_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], state: str
) -> None:
    input_dir = _dataset(tmp_path, covenants=[(1, None, 1, state)])
    assert_rejected(input_dir, capsys, "covenants.csv")


def _assignment_of_vt_loan(tmp_path: Path, loan_state: str, banned: str) -> str | None:
    """Facility 1 (cheaper) bans ``banned``; facility 2 does not. Return the loan's facility.

    ``None`` means the run was rejected (exit 1), which the agreed spec also allows.
    """
    input_dir = _dataset(
        tmp_path,
        facilities=[(1000, "0.05", 1, 1), (1000, "0.06", 2, 2)],
        covenants=[(1, None, 1, banned)],
        loans=[("0.1", 100, 1, "0.01", loan_state)],
    )
    out = tmp_path / "out"
    if main(["--input-dir", str(input_dir), "--output-dir", str(out)]) != 0:
        return None
    return read_text(out / "assignments.csv").splitlines()[1].split(",")[1]


def test_lowercase_loan_state_cannot_bypass_a_banned_state(tmp_path: Path) -> None:
    assert _assignment_of_vt_loan(tmp_path, "vt", "VT") in (None, "2")


def test_lowercase_banned_state_still_bans(tmp_path: Path) -> None:
    assert _assignment_of_vt_loan(tmp_path, "VT", "vt") in (None, "2")


def test_allocator_never_exceeds_capacity_after_a_negative_loan() -> None:
    allocator = Allocator([make_facility(id=1, amount=100)], [])
    # Rejecting the negative loan is acceptable; accepting it and growing capacity is not.
    with contextlib.suppress(ValueError, AssertionError):
        allocator.assign(make_loan(id=1, amount=-50))
    assert allocator.assign(make_loan(id=2, amount=150)) is None


# --- #3: BOM and padded headers -------------------------------------------------------------


def _assert_small_reference(input_dir: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, err = run_cli(input_dir, capsys)
    assert (code, err.startswith("funded 3 of 3 loans")) == (0, True), err
    output = input_dir.parent / "output"
    for name in ("assignments.csv", "yields.csv"):
        assert read_text(output / name) == read_text(DATA / "small" / "output" / name)


@pytest.mark.parametrize("name", FILES)
def test_bom_prefixed_file_is_read_correctly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    path = input_dir / name
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    _assert_small_reference(input_dir, capsys)


@pytest.mark.parametrize("name", FILES)
def test_padded_header_names_are_read_correctly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    header = rows_of(input_dir, name)[0].decode().split(",")
    replace_line(input_dir / name, 1, (" , ".join(header)).encode())
    _assert_small_reference(input_dir, capsys)


def test_missing_column_error_shows_the_header_found(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    (input_dir / "banks.csv").write_bytes(b"id;name\n1;A\n2;B\n")
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert err.startswith("error: ")
    assert "id;name" in err


@pytest.mark.parametrize("name", ["banks.csv", "loans.csv"])
def test_duplicate_header_names_are_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    input_dir = small_input(tmp_path)
    lines = rows_of(input_dir, name)
    first = lines[0].split(b",")[-1]  # a column the run does not otherwise depend on
    # Same width in every row, so only the duplicate name (not a ragged row) can be the problem.
    # The repeated column copies each row's own value, so it cannot trip a value rule either.
    lines = [
        lines[0] + b"," + first,
        *(line + b"," + line.split(b",")[-1] for line in lines[1:] if line),
    ]
    (input_dir / name).write_bytes(b"\n".join(lines) + b"\n")
    assert_rejected(input_dir, capsys, name, line=None)


BOM = b"\xef\xbb\xbf"


def test_bom_before_a_quoted_first_header_is_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    for name in FILES:
        first, *rest = rows_of(input_dir, name)[0].split(b",")
        replace_line(input_dir / name, 1, BOM + b",".join([b'"' + first + b'"', *rest]))
    _assert_small_reference(input_dir, capsys)


@pytest.mark.parametrize("line", [1, 2, 3])
def test_non_utf8_byte_in_a_bom_file_reports_its_physical_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: int
) -> None:
    input_dir = small_input(tmp_path)
    path = input_dir / "banks.csv"
    replace_line(path, line, rows_of(input_dir, "banks.csv")[line - 1] + b"\xe9")
    path.write_bytes(BOM + path.read_bytes())
    assert_rejected(input_dir, capsys, "banks.csv", line=line)


def test_repeated_amount_column_is_rejected_instead_of_changing_yields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Keeping either copy would silently pick one of two different amounts.
    input_dir = small_input(tmp_path)
    header, *rows = rows_of(input_dir, "loans.csv")
    lines = [header + b",amount", *(row + b",1" for row in rows if row)]
    (input_dir / "loans.csv").write_bytes(b"\n".join(lines) + b"\n")
    assert_rejected(input_dir, capsys, "loans.csv", line=1)
    assert not (input_dir.parent / "output" / "assignments.csv").exists()


def test_header_names_that_differ_only_in_padding_are_duplicates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    (input_dir / "banks.csv").write_bytes(b"id,name, name \n1,A,B\n2,C,D\n")
    assert_rejected(input_dir, capsys, "banks.csv", line=1)


def test_trailing_empty_header_cells_are_accepted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    for name in FILES:
        header, *rows = rows_of(input_dir, name)
        lines = [header + b",, ", *(row + b",," for row in rows if row)]
        (input_dir / name).write_bytes(b"\n".join(lines) + b"\n")
    _assert_small_reference(input_dir, capsys)


@pytest.mark.parametrize(
    "header",
    [b'id, "name"', b'id,name, "note"', b'id,name, "note,more"', b'"id" ,name'],
    ids=["required", "extra", "extra_with_comma", "after_quote"],
)
def test_space_next_to_a_header_quote_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], header: bytes
) -> None:
    input_dir = small_input(tmp_path)
    (input_dir / "banks.csv").write_bytes(header + b"\n1,A,x\n2,B,y\n")
    assert_rejected(input_dir, capsys, "banks.csv", line=1)


def test_header_found_is_escaped_and_truncated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    header = "id,a\tb\x1b\u2028c," + "x" * 10_000
    (input_dir / "banks.csv").write_bytes(header.encode() + b"\n")
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert len(err.splitlines()) == 1
    assert r"a\tb\x1b\u2028c" in err
    assert err.endswith("...\n")
    assert len(err) < 500


def _with_extra_columns(input_dir: Path, *names: bytes) -> None:
    """Append columns called ``names`` to ``loans.csv``, holding ``1`` in every row."""
    header, *rows = rows_of(input_dir, "loans.csv")
    lines = [b",".join((header, *names)), *(row + b",1" * len(names) for row in rows if row)]
    (input_dir / "loans.csv").write_bytes(b"\n".join(lines) + b"\n")


@pytest.mark.parametrize("name", [b"note", b"a\tb"], ids=["plain", "control_character"])
def test_repeated_ignored_column_is_rejected_with_its_name_escaped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: bytes
) -> None:
    input_dir = small_input(tmp_path)
    _with_extra_columns(input_dir, name, name)
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert err.endswith(f"line 1: duplicate column: {name.decode()!r}\n")


@pytest.mark.parametrize(
    "invisible",
    ["\u200b", "\u00ad", "\0", "\ufeff", " \u200b", "\u034f", "\ufe0f", "\u3164", "\u2800"],
    ids=["zwsp", "shy", "nul", "bom", "space_zwsp", "joiner", "variation", "filler", "braille"],
)
def test_column_repeated_with_an_invisible_character_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], invisible: str
) -> None:
    input_dir = small_input(tmp_path)
    _with_extra_columns(input_dir, f"amount{invisible}".encode())
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert err.endswith(f"line 1: duplicate column: {f'amount{invisible}'!r}\n")


def test_invisible_character_before_a_quoted_header_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    _with_extra_columns(input_dir, '\u200b"amount"'.encode())
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert "line 1: space before a quoted header" in err


def test_required_column_with_an_invisible_character_is_reported_as_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    header = rows_of(input_dir, "loans.csv")[0].replace(b"amount", "amount\u200b".encode())
    replace_line(input_dir / "loans.csv", 1, header)
    code, err = run_cli(input_dir, capsys)
    assert code == 1
    assert "missing column(s): amount; found:" in err
    assert r"amount\u200b" in err


def test_columns_that_differ_visibly_are_not_duplicates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    _with_extra_columns(input_dir, "amount €".encode(), "amóunt".encode(), b'"""note"""')
    _assert_small_reference(input_dir, capsys)


def test_header_names_are_case_sensitive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    _with_extra_columns(input_dir, b"Amount")  # another, ignored column: not a second "amount"
    _assert_small_reference(input_dir, capsys)


# --- #5: paired replacement and umask ---------------------------------------------------------


def _tmp_files(directory: Path) -> list[str]:
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


@defect(5, "a failure computing yields must not replace assignments.csv on its own")
def test_yields_failure_leaves_both_previous_files_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    input_dir = small_input(tmp_path)
    output_dir = input_dir.parent / "output"
    assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 0
    before = {p.name: p.read_bytes() for p in output_dir.iterdir()}
    replace_line(input_dir / "loans.csv", 2, b"0.15,100,7,0.01,MO")
    capsys.readouterr()
    with mock.patch.object(Allocator, "yields", side_effect=OSError("injected")):
        assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 1
    assert {p.name: p.read_bytes() for p in output_dir.iterdir()} == before
    assert _tmp_files(output_dir) == []


def _fail_on_yields_rows(monkeypatch: pytest.MonkeyPatch, fired: list[str]) -> None:
    """Fail on the first data row of ``yields.csv``, however it is handed to ``csv.writer``."""
    real_writer = csv.writer

    class FailsOnYields:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self._header: list[Any] | None = None

        def writerow(self, row: Any) -> object:
            cells = list(row)
            if self._header is None:
                self._header = cells
            elif self._header[0] == "facility_id":
                fired.append("yields row")
                raise OSError("injected: disk full")
            return self._inner.writerow(cells)

        def writerows(self, rows: Any) -> None:
            for row in rows:
                self.writerow(row)

    monkeypatch.setattr(csv, "writer", lambda *a, **k: FailsOnYields(real_writer(*a, **k)))


def _fail_first_replace(monkeypatch: pytest.MonkeyPatch, fired: list[str]) -> None:
    """Fail the first rename; ``Path.replace`` and ``Path.rename`` go through these too."""
    for name in ("replace", "rename"):
        real = getattr(os, name)

        def fail_once(*args: Any, _real: Any = real, **kwargs: Any) -> None:
            if not fired:
                fired.append("replace")
                raise OSError("injected: replace failed")
            _real(*args, **kwargs)

        monkeypatch.setattr(os, name, fail_once)


@pytest.mark.parametrize(
    "inject",
    [
        pytest.param(
            _fail_on_yields_rows,
            id="writing_yields",
            marks=defect(5, "a failure writing yields.csv must not replace assignments.csv"),
        ),
        # Passes today (nothing has been replaced yet): a regression guard for the fix.
        pytest.param(_fail_first_replace, id="first_replace"),
    ],
)
def test_yields_write_failure_leaves_both_previous_files_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inject: Callable[[pytest.MonkeyPatch, list[str]], None],
) -> None:
    input_dir = small_input(tmp_path)
    output_dir = input_dir.parent / "output"
    assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 0
    before = {p.name: p.read_bytes() for p in output_dir.iterdir()}
    replace_line(input_dir / "loans.csv", 2, b"0.15,100,7,0.01,MO")
    fired: list[str] = []
    inject(monkeypatch, fired)
    assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 1
    assert fired, "the injected failure was never reached"
    assert {p.name: p.read_bytes() for p in output_dir.iterdir()} == before
    assert _tmp_files(output_dir) == []


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@posix_only
@pytest.mark.parametrize(
    "umask",
    [
        0o077,  # owner-only is what the code produces today: a regression guard
        pytest.param(0o022, marks=defect(5, "outputs honour the umask (0644 under 022)")),
        pytest.param(0o002, marks=defect(5, "outputs honour the umask (0664 under 002)")),
        pytest.param(0o000, marks=defect(5, "outputs honour the umask (0666 under 000)")),
    ],
)
def test_output_files_have_mode_0o666_minus_umask(tmp_path: Path, umask: int) -> None:
    input_dir = small_input(tmp_path)
    output_dir = input_dir.parent / "output"
    previous = os.umask(umask)
    try:
        assert main(["--input-dir", str(input_dir), "--output-dir", str(output_dir)]) == 0
    finally:
        os.umask(previous)
    for name in ("assignments.csv", "yields.csv"):
        assert (output_dir / name).stat().st_mode & 0o777 == 0o666 & ~umask
