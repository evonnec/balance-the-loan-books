"""CSV reading and writing. Columns are always looked up by header name, never by position."""

import errno
import os
import re
import secrets
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import IO, Protocol
lazy import csv

from balance_the_loan_books.covenants import (
    DEFAULT_BUILDERS,
    ColumnBuilder,
    CovenantBuilder,
)
from balance_the_loan_books.models import (
    Bank,
    BankId,
    Cents,
    CovenantRow,
    Decision,
    Facility,
    FacilityId,
    Loan,
    LoanId,
)


class InputError(ValueError):
    """An input file is missing or malformed, or holds an invalid or inconsistent value."""


MAX_AMOUNT_CENTS = 10**15
"""Amounts and capacities must be below this many cents."""
MAX_RATE = 10**6
"""The highest accepted interest rate, as a fraction (``1`` is 100%)."""
MAX_DECIMAL_PLACES = 30
"""The most decimal places a rate or likelihood may have.

With the two limits above, this keeps yield arithmetic exact (see ``yields.PRECISION``).
"""

_MAX_SHOWN = 200
"""The most characters of a header quoted back in an error message."""

_INTEGER = re.compile(r"[+-]?[0-9]+")
_PLAIN_AMOUNT_DIGITS = len(str(MAX_AMOUNT_CENTS)) - 1
"""An unsigned integer of at most this many digits is below ``MAX_AMOUNT_CENTS``."""
_BLANK_BUT_PRINTABLE = re.compile(
    r"[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    r"\U000e0100-\U000e01ef]"
)
"""Characters that show nothing although ``str.isprintable`` accepts them: fillers, variation
selectors and the blank Braille pattern."""


def _parse_decimal(text: str) -> Decimal:
    try:
        # Decimal() itself would also take underscores and non-ASCII digits.
        if not text.isascii() or "_" in text:
            raise InvalidOperation
        value = Decimal(text.strip())
    except InvalidOperation:
        raise ValueError(f"not a number: {text!r}") from None
    if not value.is_finite():
        raise ValueError(f"not a finite number: {text!r}")
    return value


def _parse_cents(text: str, *, allow_zero: bool) -> Cents:
    # Fast path for the usual spelling; anything it does not accept is judged below.
    if len(text) <= _PLAIN_AMOUNT_DIGITS and text.isascii() and text.isdigit():
        cents = int(text)
        if cents or allow_zero:
            return cents
    value = _parse_decimal(text)
    # Range first: converting a value such as 1e999999999 to int would never finish.
    if value < 0 or (value == 0 and not allow_zero):
        rule = "must not be negative" if allow_zero else "must be positive"
        raise ValueError(f"amount {rule}: {text!r}")
    if value >= MAX_AMOUNT_CENTS:
        raise ValueError(f"amount must be below {MAX_AMOUNT_CENTS} cents: {text!r}")
    if value != value.to_integral_value():
        raise ValueError(f"amount is not a whole number of cents: {text!r}")
    return int(value)


def _parse_bounded(text: str, name: str, maximum: int) -> Decimal:
    value = _parse_decimal(text)
    if not 0 <= value <= maximum:
        raise ValueError(f"{name} must be between 0 and {maximum}: {text!r}")
    # Without an exponent there are fewer places than characters, so most need no count.
    may_exceed = len(text) > MAX_DECIMAL_PLACES or "e" in text or "E" in text
    if may_exceed and -int(value.as_tuple().exponent) > MAX_DECIMAL_PLACES:
        raise ValueError(f"{name} has more than {MAX_DECIMAL_PLACES} decimal places: {text!r}")
    return value


def _parse_rate(text: str) -> Decimal:
    return _parse_bounded(text, "interest_rate", MAX_RATE)


def _parse_state(text: str) -> str:
    # Matched before upper-casing: upper() turns some non-ASCII letters into ASCII ones.
    state = text.strip()
    if not (len(state) == 2 and state.isascii() and state.isalpha()):
        raise ValueError(f"state must be two letters A-Z: {text!r}")
    return state.upper()


def _parse_int(text: str) -> int:
    stripped = text.strip()
    try:
        # For ASCII text, isdigit() spares the pattern match on the unsigned integers.
        if not text.isascii() or not (stripped.isdigit() or _INTEGER.fullmatch(stripped)):
            raise ValueError
        return int(stripped)  # raises ValueError past the interpreter's digit limit
    except ValueError:
        raise ValueError(f"not an integer: {text!r}") from None


def _optional[T](text: str | None, parse: Callable[[str], T]) -> T | None:
    if text is None or not text.strip():
        return None
    return parse(text)


def _undecodable_line(path: Path) -> int:
    """The 1-based physical line of the first byte sequence that is not valid UTF-8."""
    with path.open("rb") as handle:
        for number, raw in enumerate(handle, start=1):
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                return number
    return 1  # pragma: no cover - the caller only asks after a decode failure


def _records_with_start_line(path: Path, lines: Iterable[str]) -> Iterator[tuple[int, list[str]]]:
    """Yield ``(line_number, fields)`` per CSV record, each of which must be one physical line.

    A quote left open makes the reader swallow the lines that follow, so errors name the line
    where the record starts, not the line where the reader gave up.
    """
    reader = csv.reader(lines, strict=True)
    while True:
        start = reader.line_num + 1
        try:
            fields = next(reader)
        except StopIteration:
            return
        except csv.Error as error:
            # "unexpected end of data" is strict mode's report of a quote still open at the end.
            if reader.line_num == start and str(error) != "unexpected end of data":
                raise InputError(f"{path}, line {start}: {error}") from None
        else:
            if reader.line_num == start:
                yield start, fields
                continue
        raise InputError(f"{path}, line {start}: quoted field is not closed on the same line")


def _shown(value: object) -> str:
    """``repr`` of ``value``: one line with control characters escaped, truncated if very long."""
    text = repr(value)
    return text if len(text) <= _MAX_SHOWN else f"{text[:_MAX_SHOWN]}..."


def _visible(text: str) -> str:
    """``text`` as a reader sees it: without invisible characters or surrounding spaces."""
    printable = "".join(char for char in text if char.isprintable())
    return _BLANK_BUT_PRINTABLE.sub("", printable).strip()


def _header_names(
    path: Path,
    line: int,
    fields: list[str],
    required: tuple[str, ...],
    known: tuple[str, ...] | None,
) -> list[str]:
    """Return the header names, stripped, after checking them.

    Blank names (as left by trailing commas) name no column, so they may repeat. Names that
    differ only in invisible characters look the same to whoever wrote the file, so they count
    as duplicates.
    """
    names = [field.strip() for field in fields]
    seen: set[str] = set()
    for field, name in zip(fields, names, strict=True):
        visible = _visible(name)
        # csv reads a quote after a space literally, so a comma inside it would split the name.
        if visible.startswith('"') and not field.startswith('"'):
            raise InputError(f"{path}, line {line}: space before a quoted header: {_shown(field)}")
        if visible in seen:
            raise InputError(f"{path}, line {line}: duplicate column: {_shown(name)}")
        if visible:
            seen.add(visible)
    missing = [name for name in required if name not in names]
    if missing:
        raise InputError(f"{path}: missing column(s): {', '.join(missing)}; found: {_shown(names)}")
    if known is not None:
        unknown = [name for name in names if name and name not in known]
        if unknown:
            raise InputError(
                f"{path}: unknown column(s): {_shown(unknown)}; known: {', '.join(known)}"
            )
    return names


def _rows(
    path: Path, required: tuple[str, ...], known: tuple[str, ...] | None
) -> Iterator[tuple[int, dict[str, str]]]:
    """Yield ``(line_number, row)`` for each data row, checking the header first.

    A leading byte order mark is ignored. Rows whose field count differs from the header's,
    undecodable bytes, oversized fields and bad or unclosed quoting are reported as `InputError`
    with the offending line.

    With ``known``, any other column name is rejected, and so is a value under a blank name.
    """
    try:
        handle = path.open(newline="", encoding="utf-8-sig")
    except FileNotFoundError:
        raise InputError(f"missing input file: {path}") from None
    with handle:
        records = _records_with_start_line(path, handle)
        try:
            header_line, header_fields = next(records, (1, []))
            header = _header_names(path, header_line, header_fields, required, known)
            width = len(header)
            for line, fields in records:
                if not fields:
                    continue  # blank line
                if len(fields) != width:
                    raise InputError(
                        f"{path}, line {line}: expected {width} fields, found {len(fields)}"
                    )
                if known is not None and any(
                    not name and value.strip() for name, value in zip(header, fields, strict=True)
                ):
                    raise InputError(f"{path}, line {line}: value in a column with no name")
                yield line, dict(zip(header, fields, strict=True))
        except UnicodeDecodeError:
            raise InputError(f"{path}, line {_undecodable_line(path)}: not valid UTF-8") from None


def _records[R](
    path: Path,
    required: tuple[str, ...],
    build: Callable[[dict[str, str]], R],
    known: tuple[str, ...] | None = None,
) -> Iterator[R]:
    for line, row in _rows(path, required, known):
        try:
            yield build(row)
        except (ValueError, TypeError, KeyError, ArithmeticError) as error:
            raise InputError(f"{path}, line {line}: {error}") from error


def read_banks(path: Path) -> list[Bank]:
    seen: set[BankId] = set()

    def build(r: dict[str, str]) -> Bank:
        bank = Bank(id=_parse_int(r["id"]), name=r["name"])
        if bank.id in seen:
            raise ValueError(f"duplicate bank id: {bank.id}")
        seen.add(bank.id)
        return bank

    return list(_records(path, ("id", "name"), build))


def read_facilities(path: Path) -> list[Facility]:
    return list(
        _records(
            path,
            ("id", "bank_id", "interest_rate", "amount"),
            lambda r: Facility(
                id=_parse_int(r["id"]),
                bank_id=_parse_int(r["bank_id"]),
                interest_rate=_parse_rate(r["interest_rate"]),
                amount=_parse_cents(r["amount"], allow_zero=True),
            ),
        )
    )


def read_covenants(
    path: Path,
    facility_banks: Mapping[FacilityId, BankId] | None = None,
    builders: Sequence[CovenantBuilder] = DEFAULT_BUILDERS,
) -> list[CovenantRow]:
    """Read ``covenants.csv``; every row must yield at least one covenant from ``builders``.

    Every filled cell, apart from ``bank_id`` and ``facility_id``, must be in a column that a
    `ColumnBuilder` which returned a covenant for the row declares. Builders must be pure (see
    `CovenantBuilder`); an `Allocator` given these rows needs the same ``builders``.

    Only ``bank_id`` is required. The other columns allowed are ``facility_id`` and those that
    the `ColumnBuilder`s among ``builders`` declare; any other name is rejected.

    With ``facility_banks`` (facility id to bank id), a row naming one of those facilities must
    also name its bank.
    """
    columns = tuple(
        dict.fromkeys(
            column
            for builder in builders
            if isinstance(builder, ColumnBuilder)
            for column in builder.columns
        )
    )
    fields = ("bank_id", "facility_id", "max_default_likelihood", "banned_state")

    def build(r: dict[str, str]) -> CovenantRow:
        row = CovenantRow(
            bank_id=_parse_int(r["bank_id"]),
            facility_id=_optional(r.get("facility_id"), _parse_int),
            max_default_likelihood=_optional(
                r.get("max_default_likelihood"),
                lambda text: _parse_bounded(text, "max_default_likelihood", 1),
            ),
            banned_state=_optional(r.get("banned_state"), _parse_state),
            extra={
                name: value
                for name, value in r.items()
                if name and name not in fields and value.strip()
            },
        )
        built = [(builder, builder(row)) for builder in builders]
        used = {
            column
            for builder, covenant in built
            if isinstance(builder, ColumnBuilder) and covenant is not None
            for column in builder.columns
        }
        ignored = [
            name
            for name in columns
            # The key columns are not restrictions, even if a builder declares them too.
            if name not in used | {"bank_id", "facility_id"} and r.get(name, "").strip()
        ]
        if ignored:
            raise ValueError(f"no builder made a covenant from column(s): {', '.join(ignored)}")
        if all(covenant is None for _, covenant in built):
            raise ValueError(f"covenant row has no restriction; columns: {', '.join(columns)}")
        if facility_banks is not None and row.facility_id is not None:
            owner = facility_banks.get(row.facility_id)
            if owner is not None and owner != row.bank_id:
                raise ValueError(
                    f"facility {row.facility_id} belongs to bank {owner}, not bank {row.bank_id}"
                )
        return row

    known = ("bank_id", "facility_id", *columns)
    return list(_records(path, ("bank_id",), build, known))


def iter_loans(path: Path) -> Iterator[Loan]:
    """Lazily yield loans in file order; the file is read one row at a time."""
    return _records(
        path,
        ("id", "interest_rate", "amount", "default_likelihood", "state"),
        lambda r: Loan(
            id=_parse_int(r["id"]),
            interest_rate=_parse_rate(r["interest_rate"]),
            amount=_parse_cents(r["amount"], allow_zero=False),
            default_likelihood=_parse_bounded(r["default_likelihood"], "default_likelihood", 1),
            state=_parse_state(r["state"]),
        ),
    )


class RowSink(Protocol):
    """The part of a ``csv.writer`` this module uses."""

    def writerow(self, row: Iterable[object], /) -> object: ...
    def writerows(self, rows: Iterable[Iterable[object]], /) -> object: ...


_ASSIGNMENTS_HEADER = ("loan_id", "facility_id")
_YIELDS_HEADER = ("facility_id", "expected_yield")
_AUDIT_HEADER = ("loan_id", "facility_id", "reason", "expected_yield")


def _create_temp(path: Path) -> tuple[int, Path]:
    """Create a new hidden temp file beside ``path``; return its descriptor and name.

    The mode is ``0o666`` less the umask, as for any new file (``tempfile.mkstemp`` forces
    ``0o600``). The kernel applies the umask, so it is never read or changed here.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_BINARY"):  # none of these exists everywhere
        flags |= getattr(os, name, 0)
    for _ in range(100):
        tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        with suppress(FileExistsError):
            return os.open(tmp, flags, 0o666), tmp
    raise FileExistsError(errno.EEXIST, "cannot create a unique temp file", str(path))


@contextmanager
def _replacing() -> Iterator[list[tuple[Path, Path]]]:
    """Move staged files into place, back to back, if the block succeeds.

    Yields a list of ``(temp, destination)`` pairs for `_staged_file` to fill. No destination is
    touched unless every file was staged. Temp files still present on exit are removed.
    """
    staged: list[tuple[Path, Path]] = []
    try:
        yield staged
        # Checked for all destinations first, so that one cannot fail after another was replaced.
        for _, path in staged:
            if path.is_dir(follow_symlinks=False):
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
        for tmp, path in staged:
            tmp.replace(path)
    finally:
        for tmp, _ in staged:
            with suppress(OSError):  # must not hide the original error or skip the other file
                tmp.unlink(missing_ok=True)


@contextmanager
def _staged_file(path: Path, staged: list[tuple[Path, Path]]) -> Iterator[IO[str]]:
    """Write a UTF-8 file to a temp file beside ``path``, synced to disk and closed on success."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = _create_temp(path)
    staged.append((tmp, path))
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
        yield handle
        handle.flush()
        os.fsync(handle.fileno())


@contextmanager
def _staged_csv(
    path: Path, header: tuple[str, ...], staged: list[tuple[Path, Path]]
) -> Iterator[RowSink]:
    """`_staged_file` as a CSV writer with ``header`` already written."""
    with _staged_file(path, staged) as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(header)
        yield writer


class AuditLog:
    """The audit file of one `write_outputs` call, which opens it; `record` adds a row.

    ``record`` may only be called while `write_outputs` is consuming its assignments.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._writer: RowSink | None = None

    @contextmanager
    def _open(self, staged: list[tuple[Path, Path]]) -> Iterator[None]:
        with _staged_csv(self.path, _AUDIT_HEADER, staged) as self._writer:
            yield

    def record(self, decision: Decision) -> None:
        """Write one decision. The yield is exact, as a plain decimal without an exponent."""
        assert self._writer is not None, "AuditLog.record outside write_outputs"
        reason: str = decision.reason
        if decision.blocked_by:
            reason = f"{reason}:{';'.join(decision.blocked_by)}"
        value = decision.expected_yield
        self._writer.writerow(
            (
                decision.loan_id,
                "" if decision.facility_id is None else decision.facility_id,
                reason,
                "" if value is None else format(value, "f"),
            )
        )


def _write_assignment_rows(
    writer: RowSink, assignments: Iterable[tuple[LoanId, FacilityId | None]]
) -> int:
    count = 0
    for loan_id, facility_id in assignments:
        writer.writerow((loan_id, "" if facility_id is None else facility_id))
        count += 1
    return count


def write_assignments(path: Path, assignments: Iterable[tuple[LoanId, FacilityId | None]]) -> int:
    """Write ``loan_id,facility_id`` rows as they are produced; return the row count.

    Unfunded loans get an empty ``facility_id``.
    """
    with _replacing() as staged, _staged_csv(path, _ASSIGNMENTS_HEADER, staged) as writer:
        return _write_assignment_rows(writer, assignments)


def write_yields(path: Path, yields: Iterable[tuple[FacilityId, Cents]]) -> None:
    with _replacing() as staged, _staged_csv(path, _YIELDS_HEADER, staged) as writer:
        writer.writerows(yields)


def write_outputs(
    assignments_path: Path,
    assignments: Iterable[tuple[LoanId, FacilityId | None]],
    yields_path: Path,
    yields: Callable[[], Iterable[tuple[FacilityId, Cents]]],
    *,
    audit: AuditLog | None = None,
    summary: tuple[Path, Callable[[], str]] | None = None,
) -> None:
    """Write the output files and replace the previous ones only once all are complete.

    ``assignments`` is streamed as in `write_assignments`; ``yields`` is called after it is
    exhausted. ``audit`` is open while ``assignments`` is consumed. ``summary`` is a path and a
    function returning its text, called last. A failure before the first rename leaves every
    destination untouched. The renames are not one atomic step: they happen in the order
    assignments, audit, yields, summary, and if one fails, or the process dies between two, the
    files before it are new and the rest are not.
    """
    with _replacing() as staged:
        with (
            _staged_csv(assignments_path, _ASSIGNMENTS_HEADER, staged) as writer,
            nullcontext() if audit is None else audit._open(staged),
        ):
            _write_assignment_rows(writer, assignments)
        with _staged_csv(yields_path, _YIELDS_HEADER, staged) as writer:
            writer.writerows(yields())
        if summary is not None:
            path, text = summary
            with _staged_file(path, staged) as handle:
                handle.write(text())
