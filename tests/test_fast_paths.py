"""The optimised paths must behave exactly like the plain ones they replace.

The allocator compiles built-in covenants and stops scanning full facilities; it is compared with
a linear scan that asks every covenant. The readers skip work for the usual spellings of a value;
they are checked at the edges of those shortcuts.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from typing import override

import pytest
from hypothesis import given
from hypothesis import strategies as st

from balance_the_loan_books.allocator import Allocator, TieBreak
from balance_the_loan_books.covenants import (
    DEFAULT_BUILDERS,
    BannedState,
    ColumnBuilder,
    Covenant,
    CovenantBuilder,
    MaxDefaultLikelihood,
    covenants_for_facility,
)
from balance_the_loan_books.io import (
    MAX_AMOUNT_CENTS,
    MAX_DECIMAL_PLACES,
    InputError,
    iter_loans,
    read_facilities,
)
from balance_the_loan_books.models import CovenantRow, Facility, Loan, Reason
from checker import round_half_up
from helpers import make_facility, make_loan, make_row, write_dataset

type Calls = list[tuple[str, int]]


@dataclass(frozen=True)
class MinAmount(Covenant):
    """A custom type that also records each question, to compare what the allocators ask."""

    minimum: int
    calls: Calls = field(compare=False)

    @override
    def allows(self, loan: Loan) -> bool:
        self.calls.append(("MinAmount", loan.id))
        return loan.amount >= self.minimum


@dataclass(frozen=True, slots=True)
class BelowMaximum(MaxDefaultLikelihood):
    """A subclass with an exclusive bound, which must not be compiled as its parent."""

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.default_likelihood < self.maximum


@dataclass(frozen=True, slots=True)
class OnlyState(BannedState):
    """A subclass that means the opposite of its parent."""

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.state == self.state


def _builders(calls: Calls) -> tuple[CovenantBuilder, ...]:
    def custom(row: CovenantRow) -> Covenant | None:
        match row.extra.get("custom"):
            case "min":
                return MinAmount(3, calls)
            case "below":
                return BelowMaximum(Decimal("0.05"))
            case "only":
                return OnlyState("AA")
            case _:
                return None

    return (*DEFAULT_BUILDERS, ColumnBuilder(("custom",), custom))


@dataclass
class Reference:
    """A linear scan over every facility that asks every covenant; no shortcuts."""

    facilities: list[Facility]
    covenants: dict[int, tuple[Covenant, ...]]
    remaining: dict[int, int]
    yields: dict[int, Fraction]

    @classmethod
    def build(
        cls,
        facilities: Sequence[Facility],
        rows: Sequence[CovenantRow],
        tie_break: TieBreak,
        builders: Sequence[CovenantBuilder],
    ) -> Reference:
        position = {f.id: i for i, f in enumerate(facilities)}

        def order(f: Facility) -> tuple[Decimal, int]:
            match tie_break:
                case TieBreak.LOWEST_ID:
                    return f.interest_rate, f.id
                case TieBreak.HIGHEST_ID:
                    return f.interest_rate, -f.id
                case TieBreak.FILE_ORDER:
                    return f.interest_rate, position[f.id]

        return cls(
            sorted(facilities, key=order),
            {f.id: covenants_for_facility(f, rows, builders) for f in facilities},
            {f.id: f.amount for f in facilities},
            {f.id: Fraction(0) for f in facilities},
        )

    def decide(self, loan: Loan) -> tuple[int | None, Reason, Fraction | None, tuple[str, ...]]:
        for facility in self.facilities:
            if loan.amount <= self.remaining[facility.id] and all(
                c.allows(loan) for c in self.covenants[facility.id]
            ):
                self.remaining[facility.id] -= loan.amount
                dl = Fraction(loan.default_likelihood)
                value = loan.amount * (
                    (1 - dl) * Fraction(loan.interest_rate) - dl - Fraction(facility.interest_rate)
                )
                self.yields[facility.id] += value
                return facility.id, Reason.FUNDED, value, ()
        roomy = [f for f in self.facilities if loan.amount <= self.remaining[f.id]]
        if not roomy:
            return None, Reason.NO_CAPACITY, None, ()
        names = {
            type(c).__name__
            for f in roomy
            if f.interest_rate == roomy[0].interest_rate
            for c in self.covenants[f.id]
            if not c.allows(loan)
        }
        return None, Reason.COVENANTS, None, tuple(sorted(names))


LIKELIHOODS = st.sampled_from([Decimal(s) for s in ("0", "0.01", "0.05", "0.050", "0.09", "1")])
RATES = st.sampled_from([Decimal(s) for s in ("0.01", "0.02", "0.020", "0.1")])
STATES = st.sampled_from(["AA", "BB", "CC"])


@st.composite
def scenarios(draw: st.DrawFn) -> tuple[list[Facility], list[CovenantRow], list[Loan]]:
    ids = draw(st.lists(st.integers(0, 9), min_size=1, max_size=6, unique=True))
    facilities = [
        Facility(
            id=i,
            bank_id=draw(st.integers(1, 2)),
            interest_rate=draw(RATES),
            amount=draw(st.integers(0, 12)),  # small, so that facilities often fill exactly
        )
        for i in ids
    ]
    rows = draw(
        st.lists(
            st.builds(
                CovenantRow,
                bank_id=st.integers(1, 2),
                facility_id=st.one_of(st.none(), st.sampled_from(ids)),
                max_default_likelihood=st.one_of(st.none(), LIKELIHOODS),
                banned_state=st.one_of(st.none(), STATES),
                extra=st.sampled_from(
                    [{}, {}, {"custom": "min"}, {"custom": "below"}, {"custom": "only"}]
                ),
            ),
            max_size=8,
        )
    )
    loans = [
        Loan(
            id=i,
            interest_rate=draw(RATES),
            amount=draw(st.integers(1, 6)),
            default_likelihood=draw(LIKELIHOODS),
            state=draw(STATES),
        )
        for i in range(draw(st.integers(0, 20)))
    ]
    return facilities, rows, loans


@given(scenarios(), st.sampled_from(TieBreak))
def test_allocator_matches_a_plain_linear_scan(
    scenario: tuple[list[Facility], list[CovenantRow], list[Loan]], tie_break: TieBreak
) -> None:
    facilities, rows, loans = scenario
    calls: Calls = []
    expected_calls: Calls = []
    builders = _builders(calls)
    deciding = Allocator(facilities, rows, tie_break=tie_break, builders=builders)
    reference = Reference.build(facilities, rows, tie_break, _builders(expected_calls))
    assigned = []
    for loan in loans:
        decision = deciding.decide(loan)
        value = None if decision.expected_yield is None else Fraction(decision.expected_yield)
        assert (
            decision.facility_id,
            decision.reason,
            value,
            decision.blocked_by,
        ) == reference.decide(loan)
        assert calls == expected_calls
        assert deciding.remaining() == sorted(reference.remaining.items())
        assigned.append(decision.facility_id)

    assert deciding.yields() == sorted((i, round_half_up(v)) for i, v in reference.yields.items())
    assigning = Allocator(facilities, rows, tie_break=tie_break, builders=_builders([]))
    assert [assigning.assign(loan) for loan in loans] == assigned
    assert (assigning.remaining(), assigning.yields()) == (deciding.remaining(), deciding.yields())


def test_the_lowest_of_several_maxima_applies() -> None:
    rows = [make_row(max_default_likelihood=m) for m in ("0.09", "0.05", "0.07")]
    allocator = Allocator([make_facility()], rows)
    assert allocator.assign(make_loan(default_likelihood="0.06")) is None
    assert allocator.assign(make_loan(default_likelihood="0.05")) == 1


class SpecialDecimal(Decimal):
    """A subclass, which is as valid a likelihood as a plain ``Decimal``."""


@pytest.mark.parametrize("kind", [Decimal, SpecialDecimal])
@pytest.mark.parametrize("text", ["NaN", "sNaN"])
def test_a_nan_likelihood_built_in_code_is_compared_as_before(
    text: str, kind: type[Decimal]
) -> None:
    loan = replace(make_loan(state="VT"), default_likelihood=kind(text))
    assert Allocator([make_facility()], []).assign(make_loan(amount=1)) == 1
    # The maximum comes first, so comparing with it signals before the ban is looked at.
    covenants = {1: [MaxDefaultLikelihood(Decimal("0.05")), BannedState("VT")]}
    with pytest.raises(InvalidOperation):
        Allocator.from_covenants([make_facility()], covenants).assign(loan)
    # The ban comes first and refuses the loan, so no comparison is made.
    reversed_order = {1: covenants[1][::-1]}
    assert Allocator.from_covenants([make_facility()], reversed_order).assign(loan) is None


def test_a_nan_maximum_built_in_code_is_still_compared() -> None:
    # It comes first, so comparing with it signals before the ban is looked at.
    covenants = {1: [MaxDefaultLikelihood(Decimal("NaN")), BannedState("VT")]}
    allocator = Allocator.from_covenants([make_facility()], covenants)
    with pytest.raises(InvalidOperation):
        allocator.assign(make_loan(state="VT"))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1", 1),
        ("007", 7),
        ("9" * 15, MAX_AMOUNT_CENTS - 1),
        ("0" * 15 + "1", 1),  # too long for the shortcut, still valid
        (" 12 ", 12),
        ("12.0", 12),
    ],
)
def test_amount_spellings_on_both_paths(tmp_path: Path, text: str, expected: int) -> None:
    directory = write_dataset(tmp_path, loans=[("0.1", text, 1, "0.01", "MO")])
    assert next(iter_loans(directory / "loans.csv")).amount == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("0", "amount must be positive: '0'"),
        ("1" + "0" * 15, "amount must be below"),
        ("\u0661", "not a number"),
        ("1_0", "not a number"),
    ],
)
def test_amounts_the_shortcut_must_not_accept(tmp_path: Path, text: str, message: str) -> None:
    directory = write_dataset(tmp_path, loans=[("0.1", text, 1, "0.01", "MO")])
    with pytest.raises(InputError, match=message):
        list(iter_loans(directory / "loans.csv"))


def test_a_zero_capacity_is_accepted(tmp_path: Path) -> None:
    directory = write_dataset(tmp_path, facilities=[("0", "0.05", 1, 1)])
    assert read_facilities(directory / "facilities.csv")[0].amount == 0


@pytest.mark.parametrize(
    "text",
    [
        "0." + "0" * MAX_DECIMAL_PLACES + "1",
        "." + "0" * MAX_DECIMAL_PLACES + "1",
        "1e-31",
        "1E-31",
    ],
)
def test_too_many_decimal_places_however_written(tmp_path: Path, text: str) -> None:
    directory = write_dataset(tmp_path, loans=[("0.1", 1, 1, text, "MO")])
    with pytest.raises(InputError, match="more than 30 decimal places"):
        list(iter_loans(directory / "loans.csv"))
