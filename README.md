# Balance the Loan Books

A small, dependency-free Python 3.15 command-line tool for a lender that funds customer loans
from several bank debt facilities. It streams a list of loans, assigns each one to the cheapest
facility whose covenants and remaining capacity allow it, and reports the expected yield per
facility. Money math uses `Decimal` (no binary-float error), output is deterministic, and the
covenant rules and the equal-rate tie-break are pluggable.

## Problem

- A bank offers one or more facilities. A facility has an interest rate (what the lender pays to
  draw on it) and a capacity in cents.
- A covenant restricts which loans a facility may fund. Two kinds exist: a **maximum default
  likelihood** (loans above it are refused) and a **banned state** (loans originating there are
  refused).
- A covenant row names a `bank_id` and optionally a `facility_id`. With a `facility_id` it binds
  that facility only; without one it binds every facility of the bank. One row may carry both
  restrictions, which count as two covenants.
- Loans arrive in order and are processed as a stream: a loan's assignment never depends on later
  loans.
- Each loan goes to the cheapest facility (lowest interest rate) that satisfies every applicable
  covenant and has enough capacity left. A loan nothing can take stays unfunded.
- Expected yield of a loan on a facility:

  ```
  (1 - default_likelihood) * loan_rate * amount
    - default_likelihood * amount
    - facility_rate * amount
  ```

  A facility's yield is the sum over its loans, rounded to whole cents.

A hand-worked example is in [docs/worked-example.md](docs/worked-example.md).

## Quick start

Requires Python 3.15 and [uv](https://docs.astral.sh/uv/getting-started/installation/). The uv
versions that work are set by `required-version` in `pyproject.toml`; with another one installed,
run `uvx --from 'uv<that range>' uv <command>`, for example `uvx --from 'uv>=0.14,<0.15' uv sync`.

```
uv sync
uv run balance-the-loan-books data/small --output-dir out/small    # reads data/small/input
uv run balance-the-loan-books data/large --output-dir out/large
```

Always pass `--output-dir` when trying the bundled data: without it the tool writes into
`data/<name>/output`, which holds the committed reference results that the golden tests compare
against.

Install it as a standalone tool, or run the module directly:

```
uv tool install .                               # or: pipx install .
balance-the-loan-books data/small --output-dir out/small

uv run python -m balance_the_loan_books data/small --output-dir out/small
```

## CLI reference

```
balance-the-loan-books [dataset_dir] [--input-dir DIR] [--output-dir DIR]
                        [--tie-break {lowest-id,file-order,highest-id}]
                        [--audit-file PATH] [--summary-json PATH] [--version]
```

| Argument | Meaning |
| --- | --- |
| `dataset_dir` | Directory holding `input/` and `output/`. |
| `--input-dir` | Read the CSVs from here instead of `<dataset_dir>/input`. |
| `--output-dir` | Write results here instead of `<dataset_dir>/output` (created if missing). |
| `--tie-break` | Order of facilities with equal interest rates: `lowest-id` (default), `file-order` (row order of `facilities.csv`) or `highest-id`. See [Tie-break](#tie-break-among-equal-rates). |
| `--audit-file` | Also write why each loan was or was not funded, as CSV. See [Audit file](#audit-file). |
| `--summary-json` | Also write the run summary as JSON. |
| `--version` | Print the version and exit. |

Give either `dataset_dir` or both `--input-dir` and `--output-dir`. A two-line summary goes to
stderr:

```
funded N of M loans across F facilities; wrote DIR
unfunded K loans totalling A cents; utilisation: 1=99.9%, 2=0.0%
```

Utilisation is used capacity over total capacity, rounded down to one decimal place (`n/a` for a
facility with no capacity). At most 20 facilities are listed, lowest ids first;
`--summary-json` has them all.

`--audit-file` and `--summary-json` are refused (exit 1), before anything is read or written, if
they name:

- something that exists and is not a regular file, such as a directory, a link to one or a FIFO;
- an input file, an output file or each other, including through relative paths, symlinks, hard
  links or another name for a directory (such as a volume alias);
- a place inside one of those files, or a directory that one of them needs.

Names that differ only in letter case or Unicode form (composed or decomposed accents) count as
the same. A link to a regular file that the run does not otherwise use is replaced by the new file;
its target is not touched.

| Exit code | Meaning |
| --- | --- |
| 0 | Success. |
| 1 | Bad input (missing file or column, repeated, unknown or badly quoted column name, unparseable or out-of-range value, duplicate bank or facility id, dangling or mismatched reference) or an I/O error. The message on stderr starts with `error:` and, for row problems, names `path, line N`. A duplicate facility id and a reference to an unknown bank or facility name only the ids. |
| 2 | Usage error (argparse). |

## Input and output formats

Columns are looked up by header name, so column order in the files does not matter. Extra
columns are ignored, except in `covenants.csv`, where they are rejected. The orders below are
those of the bundled files.

Inputs are UTF-8, with or without a byte order mark (as in Excel's "CSV UTF-8" export).
Whitespace around header names is ignored. A header name may not repeat, even with invisible
characters added, although blank ones (from trailing commas) may. A quoted header name may not have spaces between its quotes and
the commas around it.

| File | Columns | Notes |
| --- | --- | --- |
| `input/banks.csv` | `id,name` | `id` is unique. |
| `input/facilities.csv` | `amount,interest_rate,id,bank_id` | `amount` is capacity in cents, 0 or more; `61104.0` is accepted, `61104.5` is rejected. `id` is unique. |
| `input/covenants.csv` | `facility_id,max_default_likelihood,bank_id,banned_state` | Only the `bank_id` column is required. `facility_id` may be blank or absent; each row needs at least one restriction, and every filled restriction cell must produce one. A `facility_id` must belong to the row's `bank_id`. |
| `input/loans.csv` | `interest_rate,amount,id,default_likelihood,state` | `amount` in whole cents, above 0. `id` uniqueness is the caller's job (see below). |
| `output/assignments.csv` | `loan_id,facility_id` | One row per loan, in input order; `facility_id` is empty when unfunded. |
| `output/yields.csv` | `facility_id,expected_yield` | One row per facility, sorted by id, including those that funded nothing (`0`). Whole cents. |
| `--audit-file` | `loan_id,facility_id,reason,expected_yield` | One row per loan, in input order. See [Audit file](#audit-file). |
| `--summary-json` | JSON object | `loans`, `funded`, `unfunded`, `unfunded_amount`, `facilities` and `utilisation`, a list sorted by id of `facility_id`, `capacity`, `used`, `remaining`. |

Every number in the summary JSON is an integer, with money in cents, so none is rounded. A
utilisation ratio is `used / capacity`, which is left to the reader because as a decimal it
would often need rounding.

Output uses `\n` line endings on every platform.

### Value rules

| Value | Accepted |
| --- | --- |
| ids | Integers in ASCII digits, with an optional sign and leading zeros (`0001` is id 1). No underscores. |
| amounts | Below 10^15 cents. |
| `interest_rate` | A fraction from 0 to 1000000 (`1` is 100%). |
| `default_likelihood`, `max_default_likelihood` | 0 to 1 inclusive. |
| amounts, rates, likelihoods | ASCII, no underscores; scientific notation is accepted. Rates and likelihoods have at most 30 decimal places. |
| `state`, `banned_state` | Two letters `A`-`Z` in either case, upper-cased after trimming whitespace. The list of real postal codes is not checked. |

The limits are far above real values; they keep every sum exact and stop absurd exponents from
hanging or crashing a run.

## Audit file

```
uv run balance-the-loan-books data/large --output-dir out/large --audit-file out/audit.csv
```

The `reason` column is one of:

| `reason` | Meaning |
| --- | --- |
| `funded` | The loan went to `facility_id`. |
| `no_capacity` | No facility had room for the loan (`amount <= remaining`), or there are no facilities. |
| `covenants:TYPE[;TYPE...]` | At least one facility had room, and covenants refused the loan on every one that did. |

A loan is `covenants` as soon as one facility had room, however many others were full, because
more capacity elsewhere is not the only thing that could have funded it. The types named are
those of every covenant that refuses the loan on the cheapest facilities with room: all that
share the lowest interest rate among them, whatever the tie-break. Dearer facilities are not
reported. A type is the covenant's class name (`MaxDefaultLikelihood`, `BannedState`, or that
of a custom `Covenant` subclass), sorted and listed once.

`expected_yield` is the loan's exact yield in cents, as a plain decimal with no exponent (such as
`-12.3450`). Summing a facility's rows with exact decimals and then rounding once, halves away
from zero, gives its row in `yields.csv`. Unfunded rows leave `facility_id` and `expected_yield`
empty. Rows are streamed, so memory does not grow with the number of loans.

In code, `Allocator.decide(loan)` returns a `Decision` (`loan_id`, `facility_id`, `reason`,
`expected_yield`, `blocked_by`) and `Allocator.remaining()` the capacity left per facility.

## Behaviour decisions

The problem statement leaves these open; each is covered by a test.

| Decision | Reason |
| --- | --- |
| Facilities are tried cheapest first; equal rates go to the lowest facility id (`--tie-break lowest-id`, the default). | Output does not change when the rows of `facilities.csv` are re-sorted. This choice decides whether loan 425 of `data/large` is funded; see [Tie-break](#tie-break-among-equal-rates). |
| A loan fits when `amount <= remaining capacity`. | A facility may be filled exactly. |
| The maximum default likelihood is inclusive (`<=`). | "At most" reads as inclusive, and the worked example needs it (loan 3 sits exactly on facility 1's 0.06). |
| A covenant row with a blank `facility_id` binds the whole bank. | That is what the blank means. |
| A row with both a likelihood and a state is two covenants. | Both restrictions must hold. |
| `covenants.csv` may only have `bank_id`, `facility_id` and columns a builder declares. | Restriction columns are optional, so ignoring a misspelt one (`banned_sate`, `facilty_id`) would drop or widen covenants and still exit 0. |
| A filled restriction cell from which no builder declaring its column makes a covenant is an error. | Another restriction in the row would otherwise hide that the cell was ignored. |
| All money math is `Decimal` in the package's own 100-digit context, exact for any accepted input whatever the caller's `decimal` context; rounding is `ROUND_HALF_UP` to whole cents, once per facility on the exact sum. | No binary-float error; rounding per loan would accumulate error. Halves round away from zero, so `-0.5` becomes `-1`. |
| `yields.csv` lists every facility, sorted by id, including id `0` and unused facilities. | A complete, stable report. |
| Unfunded loans appear in `assignments.csv` with an empty `facility_id`. | Every input loan has exactly one output row. |
| All output files are written to hidden temp files and renamed into place only when all are complete ([details](#streaming-and-atomic-writes)). | A failed run does not leave a truncated file or, short of a failure between two renames, a mix of old and new results. |
| Bad input raises `InputError` with a `path, line N:` message; the CLI prints one `error:` line and exits 1. Detected: missing file or column (the header found is shown), a repeated column name, a space next to the quotes of a header name, a row whose field count differs from the header's, bytes that are not UTF-8, a quoted field not closed on the line it opens (so no field may contain a line break) or followed by stray text, a field over the csv size limit, unparseable numbers, non-finite numbers (`NaN`, `sNaN`, `Infinity`), a value outside the [value rules](#value-rules), a duplicate bank id, an unknown column in `covenants.csv` or a value under a blank one, a covenant row with no restriction or with a filled cell that no builder uses, and a covenant row naming another bank's facility. | Actionable errors, and no silent misparse: an unquoted `10,552` is a six-field row and is rejected rather than read as a different loan. Blank lines are skipped. |
| The CSV readers trim and upper-case state codes on both sides and reject anything but two ASCII letters. Objects built in code are compared exactly. | A lower-case `vt` must not slip past a ban on `VT`. |
| A non-positive loan amount is rejected, by the reader and by `Allocator.assign` (`ValueError`). | A negative amount would add capacity to a facility. |
| Duplicate loan ids are not detected; keeping them unique is the caller's responsibility. A repeated id is processed as a separate loan and gets its own output row. | Detecting them needs a set of seen ids, O(N) memory, and loans are streamed. |

## Design

```
src/balance_the_loan_books/
  models.py     frozen dataclasses: Loan, Facility, Bank, CovenantRow, Decision; Reason; type aliases
  yields.py     expected_yield, round_cents (Decimal arithmetic)
  covenants.py  Covenant ABC, MaxDefaultLikelihood, BannedState, ColumnBuilder, DEFAULT_BUILDERS
  allocator.py  Allocator, TieBreak: ordered facility states, Allocator.assign and Allocator.decide
  io.py         CSV readers (by header), lazy iter_loans, atomic writers, InputError
  pipeline.py   validate_references, run(input_dir, output_dir) -> RunSummary
  cli.py        argparse front end, exit codes
```

Data flow: `run` reads banks, facilities and covenant rows eagerly, validates references,
builds one `Allocator`, then pulls loans from the lazy `iter_loans` reader. Each decision is
passed to the writer as it is made and streamed into a hidden temp file (the audit file, if asked
for, into its own alongside). When the stream ends the yields, and then any summary JSON, are each
written to a temp file, and only then are all of them renamed into place.

### Adding a covenant type

Subclass `Covenant`, write a builder that returns an instance or `None` for rows that do not use
it, wrap it in a `ColumnBuilder` naming the columns it reads, and pass the builders to `run` or
the allocator. Neither `io.py` nor `models.py` needs editing. There is no global registry:
`DEFAULT_BUILDERS` is an immutable tuple, and each `Allocator` (or `run`) takes its own
`builders`, so allocators with different covenant sets can coexist in one process.

```python
from dataclasses import dataclass
from typing import override

from balance_the_loan_books import DEFAULT_BUILDERS, ColumnBuilder, Covenant, CovenantRow, Loan, run


@dataclass(frozen=True, slots=True)
class MinAmount(Covenant):
    minimum: int

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.amount >= self.minimum


def build_min_amount(row: CovenantRow) -> Covenant | None:
    text = row.extra.get("min_amount")  # absent when the column or the cell is blank
    if text is None:
        return None
    minimum = int(text)
    if minimum <= 0:
        raise ValueError(f"min_amount must be positive: {text!r}")
    return MinAmount(minimum)


min_amount = ColumnBuilder(("min_amount",), build_min_amount)
run(input_dir, output_dir, builders=(*DEFAULT_BUILDERS, min_amount))
```

- `row.extra` holds the raw cell text of custom columns, so the builder parses and validates it.
  Raise `ValueError` to reject a cell; the reader reports it with the file and line.
- `bank_id`, `facility_id`, `max_default_likelihood` and `banned_state` are parsed onto the row's
  own fields of those names and are never in `extra`.
- A column that no builder declares is an error, and so is a row that no builder turns into a
  covenant, or a filled cell unless a builder declaring its column returns a covenant for that
  row. This is checked per builder: one that declares two columns and uses only one of them is not
  detected.
- `allows` must have no side effects and must work for any loan, whatever the other covenants
  say. Do not rely on an earlier covenant having refused a loan, or count calls: assigning stops
  at the first refusal, but explaining an unfunded loan (`--audit-file`, `Allocator.decide`) calls
  `allows` again, on every covenant of each facility it reports.
- A plain function works as a builder but declares no columns. To replace a built-in, wrap the
  replacement in a `ColumnBuilder` that declares the built-in's column.
- Builders must be pure. Each is called more than once per row (to validate the file, then once
  for each facility the row applies to), so it must give an equal result every time and have no
  side effects.
- An `Allocator` given rows needs the same `builders` that `read_covenants` was given; `run` does
  this itself.
- Code that already has covenants, and no rows, can use
  `Allocator.from_covenants(facilities, {facility_id: [covenant, ...]})`. Each entry must be a
  sequence.

### Streaming and atomic writes

Loans are read one row at a time and decisions are written as they are made, so the program never
holds the loan list. Each output is written to a hidden temp file (`.<name>.*.tmp`) next to its
destination, including the audit file and summary JSON when asked for. Only when all are complete
and `fsync`ed are they renamed over the previous files, in the order `assignments.csv`, audit
file, `yields.csv`, summary JSON. The guarantee:

- A failure or interrupt before the first rename (for example a malformed row late in `loans.csv`,
  a full disk, or a directory in the place of any output) leaves every previous file untouched.
- Each file is replaced atomically, so it is wholly old or wholly new.
- The set is not atomic. If a later rename fails, or the process is killed between two, the files
  renamed so far are new and the rest are old: for example a new `assignments.csv` next to an old
  `yields.csv`. Fix the cause and rerun to get a matching set.
- Temp files are removed on failure. A process that is killed or interrupted at the wrong moment, or
  whose output directory becomes unwritable, can leave them behind; they are safe to delete.
- The directory itself is not `fsync`ed, so a power loss just after a run can undo a rename.

New output files get mode `0o666` less the umask; the mode of a replaced file is not carried over.

### Complexity

With F facilities, C covenant rows, k covenants per facility and N loans:

- setup: O(F log F + C·F) (sort facilities, match every row against every facility);
- per loan: O(F·k) worst case, with early exit at the first facility that accepts;
- memory: O(F·k + C), independent of N. A bank-wide covenant row is instantiated once per
  facility of that bank, so in the worst case k grows with C and memory is O(F·C).

The constant per facility is kept small. When the allocator is built, each facility's built-in
covenants (exactly `MaxDefaultLikelihood` and `BannedState`, not subclasses) become one maximum
likelihood and one set of banned states, checked inline. Covenants from the first custom one
onwards are asked through `Covenant.allows`, in order, so the extension point behaves as before.
A facility with nothing left is no longer scanned. One with a small remainder still is, since a
later loan in the stream may fit it.

CPU time on an Apple M3 (macOS, arm64) with Python 3.15.1, best of several runs, with other work
running on the machine; compare the two columns rather than the absolute figures:

| Benchmark | Before | After |
| --- | --- | --- |
| `Allocator.assign`, 100,000 loans x 500 facilities | 2.09 s (48,000 loans/s) | 0.46 s (217,000 loans/s) |
| End to end, 300,000 loans x 15 facilities | 2.57 s (117,000 loans/s) | 1.50 s (200,000 loans/s) |

"Before" is the same program without the compiled checks and the reader shortcuts. Reproduce with:

```
uv run python benchmarks/bench_allocator.py
uv run python benchmarks/bench_allocator.py --loans 300000 --facilities 15 --end-to-end
```

## Results on the bundled data sets

| Data set | Loans | Funded | Outcome |
| --- | --- | --- | --- |
| `data/small` | 3 | 3 | Output equals the committed reference, which predates this program and matches the [hand-worked example](docs/worked-example.md), exactly (`1,1 / 2,2 / 3,1`; yields 16375 and 3504). |
| `data/large` | 425 | 424 | Default (`lowest-id`) output equals the committed files in `data/large/output`. Those are a snapshot of this program's own output, verified by the independent checker in `tests/checker.py`. Loan 425 is unfunded. |

### Tie-break among equal rates

Several facilities share an interest rate, so the order among them matters. On `data/large` it
decides the headline result. Measured by running each policy:

| `--tie-break` | Funded | Unfunded | Assignments that differ from `lowest-id` |
| --- | --- | --- | --- |
| `lowest-id` (default) | 424 of 425 | loan 425 | - |
| `file-order` | 425 of 425 | none | 158 of 425 |
| `highest-id` | 425 of 425 | none | 313 of 425 |

Loan 425 (amount 86614, state `AZ`) is the last loan in the file. Under `lowest-id` the roomiest
facility when it arrives is facility 13 with 77357 left, which is too little. Under `file-order`
or `highest-id` earlier loans land on other equal-rate facilities, facility 13 still has 87402,
and it takes loan 425. So the loan is not unfundable in itself: whether it is funded depends on
the tie-break.

`lowest-id` is the default because its results do not depend on the row order of
`facilities.csv` (reversing the rows gives byte-identical output), and it keeps the committed
reference outputs valid. The trade-off is that funding loan 425 is a property of this data set's
tie order, not of any general rule: ordering ties by capacity (not offered as a policy) leaves 425
unfunded again. The problem statement accepts that tie ordering may leave the last large loan
unassigned.

Covenant readings are also constrained by the guarantee that loans can be placed: reading the
maximum default likelihood as exclusive leaves 36 loans unfunded on `data/large` under every
tie-break, while the inclusive reading chosen here leaves at most loan 425.

In code: `Allocator(facilities, rows, tie_break=TieBreak.FILE_ORDER)` or
`run(input_dir, output_dir, tie_break=TieBreak.FILE_ORDER)`.

## Development

```
uv sync --locked
uv run pytest                    # includes coverage, fails under 100%
uv run ruff check .
uv run ruff format --check .
uv run mypy src tests
uv run python benchmarks/bench_allocator.py    # throughput; not part of the test suite
uv build
```

The suite has per-module unit tests, golden tests against the committed outputs, and
[hypothesis](https://hypothesis.readthedocs.io/) property tests that compare the allocator with a
brute-force oracle (the profile is derandomized, 200 examples). Add `--no-cov` when running a
subset, since the coverage threshold applies to the whole suite.

## Python 3.15 notes

- **Lazy imports (PEP 810):** `csv` in `io.py`, `argparse` in `cli.py`, and `json`, `fractions`
  and `unicodedata` in `pipeline.py` are imported lazily, so each loads on first use. The CLI
  builds its parser and reads CSV on every run, so `csv` and `argparse` are loaded anyway.
  `pipeline.py` needs `json` only for `--summary-json`, `unicodedata` only to check the paths of
  the two optional files, and `fractions` only for `FacilityUsage.utilisation`, which the CLI does
  not read.
- **Unparenthesised `except` (PEP 758):** `except InputError, OSError:` in `cli.py`. Without
  parentheses the clause cannot bind `as`, so the error is read from `sys.exception()`.
- **`type` aliases (PEP 695):** `Cents`, `FacilityId`, `LoanId`, `BankId` in `models.py` and
  `CovenantBuilder` in `covenants.py`; generic functions use the `def f[T]` syntax in `io.py`.
- `typing.override` marks the covenant `allows` methods.

## Releasing

See [docs/RELEASING.md](docs/RELEASING.md).

## Future work

Design notes, not commitments.

- **More covenant types.** Likely candidates are a minimum or maximum loan amount, a per-state
  exposure cap, and a concentration limit (share of a facility's capacity per state). Exposure
  caps need per-facility running state; that fits behind the same `Covenant` interface if
  `allows` gains access to the facility's current usage.
- **Service form.** Wrap `Allocator` in a long-lived service: load facilities and covenants at
  start-up, expose `POST /loans` returning the chosen facility and `GET /yields`, and persist
  remaining capacity transactionally so a restart or a second replica cannot over-allocate.
  Assignment must stay serialised per facility pool (single writer or row-level locking).
- **Batch optimisation.** Greedy cheapest-first is the policy the problem specifies for the stream.
  It maximises each loan's own yield, but not total yield or the number of funded loans, even
  online: a low-yield loan can use up a cheap facility that a later loan needed. With all loans in
  hand, assignment is a capacitated matching problem
  (min-cost flow or an ILP) that can fund more loans or earn more yield. It would be an
  alternative `run` mode, with the streaming path kept as the default.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
