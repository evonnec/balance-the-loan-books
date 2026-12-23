"""The streaming assignment engine."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Self

from balance_the_loan_books.covenants import (
    DEFAULT_BUILDERS,
    BannedState,
    Covenant,
    CovenantBuilder,
    MaxDefaultLikelihood,
    covenants_for_facility,
)
from balance_the_loan_books.models import (
    Cents,
    CovenantRow,
    Decision,
    Facility,
    FacilityId,
    Loan,
    Reason,
)
from balance_the_loan_books.yields import money_context, round_cents, yield_in_context


class TieBreak(StrEnum):
    """How facilities with equal interest rates are ordered; the CLI spells these as the values."""

    LOWEST_ID = "lowest-id"
    """Lowest facility id first. Independent of the row order of ``facilities.csv`` (default)."""
    FILE_ORDER = "file-order"
    """Order of the rows in ``facilities.csv``."""
    HIGHEST_ID = "highest-id"
    """Highest facility id first."""


_SORT_KEYS: dict[TieBreak, Callable[[Facility], tuple[Decimal, int]]] = {
    TieBreak.LOWEST_ID: lambda f: (f.interest_rate, f.id),
    TieBreak.HIGHEST_ID: lambda f: (f.interest_rate, -f.id),
    TieBreak.FILE_ORDER: lambda f: (f.interest_rate, 0),
}


def _compile(
    covenants: tuple[Covenant, ...],
) -> tuple[Decimal | None, frozenset[str], tuple[Covenant, ...]]:
    """Split ``covenants`` into ``(lowest maximum likelihood, banned states, the rest)``.

    Only the leading run of built-ins is folded into the first two, so a covenant that keeps
    state is asked about exactly the same loans as if nothing were compiled. Exact types only: a
    subclass may override ``allows``. Unusual field values (a NaN maximum, say) end the run too.
    """
    maxima: list[Decimal] = []
    banned: set[str] = set()
    compiled = 0
    for covenant in covenants:
        if (
            type(covenant) is MaxDefaultLikelihood
            and type(covenant.maximum) is Decimal
            and not covenant.maximum.is_nan()
        ):
            maxima.append(covenant.maximum)
        elif type(covenant) is BannedState and type(covenant.state) is str:
            banned.add(covenant.state)
        else:
            break
        compiled += 1
    return min(maxima, default=None), frozenset(banned), covenants[compiled:]


@dataclass(slots=True, eq=False)  # compared by identity, for removal from a list
class _FacilityState:
    facility: Facility
    covenants: tuple[Covenant, ...]
    remaining: Cents
    total_yield: Decimal = field(default_factory=Decimal)
    maximum: Decimal | None = field(init=False)
    banned: frozenset[str] = field(init=False)
    others: tuple[Covenant, ...] = field(init=False)
    """The covenants that `_compile` left to be asked one at a time."""

    def __post_init__(self) -> None:
        self.maximum, self.banned, self.others = _compile(self.covenants)

    def accepts(self, loan: Loan) -> bool:
        return loan.amount <= self.remaining and all(c.allows(loan) for c in self.covenants)


class Allocator:
    """Assigns loans one at a time to the cheapest facility that can take them.

    Facilities are tried in ascending interest rate order; equal rates are ordered by
    ``tie_break`` (default :attr:`TieBreak.LOWEST_ID`, which does not depend on the order of
    ``facilities``). Covenant rows are turned into covenants by ``builders``, which must be the
    ones the rows were read with; `from_covenants` takes covenants already built. A loan only fits
    when ``loan.amount`` is at most the facility's remaining capacity.
    """

    def __init__(
        self,
        facilities: Iterable[Facility],
        covenant_rows: Sequence[CovenantRow],
        *,
        tie_break: TieBreak = TieBreak.LOWEST_ID,
        builders: Sequence[CovenantBuilder] = DEFAULT_BUILDERS,
    ):
        self._set_up(
            facilities, lambda f: covenants_for_facility(f, covenant_rows, builders), tie_break
        )

    @classmethod
    def from_covenants(
        cls,
        facilities: Iterable[Facility],
        covenants: Mapping[FacilityId, Sequence[Covenant]],
        *,
        tie_break: TieBreak = TieBreak.LOWEST_ID,
    ) -> Self:
        """Build an allocator from covenants keyed by facility id, without covenant rows.

        A facility with no entry is unrestricted. Each entry is copied, and ``__init__`` is not
        called. Raises :class:`ValueError` for a repeated facility id or for an entry that names
        none of ``facilities``, since its restrictions would otherwise be lost, and
        :class:`TypeError` for an entry that is not a sequence (an iterator shared between
        facilities would leave all but the first unrestricted).
        """
        facilities = tuple(facilities)
        ids: set[FacilityId] = set()
        for facility in facilities:
            if facility.id in ids:
                raise ValueError(f"duplicate facility id: {facility.id}")
            ids.add(facility.id)
        unknown = covenants.keys() - ids
        if unknown:
            # By repr, since keys of the wrong type need not be comparable with each other.
            raise ValueError(f"covenants for unknown facilities: {sorted(unknown, key=repr)}")
        copied: dict[FacilityId, tuple[Covenant, ...]] = {}
        for facility_id, entry in covenants.items():
            if not isinstance(entry, Sequence):
                raise TypeError(f"covenants for facility {facility_id} must be a sequence")
            copied[facility_id] = tuple(entry)
        allocator = cls.__new__(cls)
        allocator._set_up(facilities, lambda f: copied.get(f.id, ()), tie_break)
        return allocator

    def _set_up(
        self,
        facilities: Iterable[Facility],
        covenants_of: Callable[[Facility], tuple[Covenant, ...]],
        tie_break: TieBreak,
    ) -> None:
        # sorted() is stable, so FILE_ORDER only needs the interest rate as its key.
        ordered = sorted(facilities, key=_SORT_KEYS[TieBreak(tie_break)])
        self._states = [_FacilityState(f, covenants_of(f), f.amount) for f in ordered]
        # Those that can still take a loan, in the same order: amounts are whole and positive.
        self._open = [s for s in self._states if s.remaining > 0]

    def assign(self, loan: Loan) -> FacilityId | None:
        """Assign ``loan`` and return its facility id, or ``None`` if no facility can take it.

        The same assignment as `decide`, without working out why a loan is unfunded.
        Raises :class:`ValueError` for a non-positive amount, which would add capacity.
        """
        funded = self._fund(loan)
        return None if funded is None else funded[0]

    def decide(self, loan: Loan) -> Decision:
        """Assign ``loan`` as `assign` does and say why it was or was not funded.

        An unfunded loan's reason is decided by the facilities that still had room for it
        (``loan.amount <= remaining``):

        * none, including when there are no facilities: :attr:`Reason.NO_CAPACITY`;
        * otherwise :attr:`Reason.COVENANTS`, however many other facilities lacked room.
          ``blocked_by`` names the class of every covenant that refuses the loan on the cheapest
          of those with room: all of them that share the lowest interest rate, whatever the
          tie-break. Names are sorted and listed once. Dearer facilities are not reported.

        Raises :class:`ValueError` as `assign` does.
        """
        funded = self._fund(loan)
        if funded is not None:
            facility_id, value = funded
            return Decision(
                loan_id=loan.id,
                facility_id=facility_id,
                reason=Reason.FUNDED,
                expected_yield=value,
            )
        blocked_by = self._blocked_by(loan)
        return Decision(
            loan_id=loan.id,
            facility_id=None,
            reason=Reason.NO_CAPACITY if blocked_by is None else Reason.COVENANTS,
            expected_yield=None,
            blocked_by=blocked_by or (),
        )

    def _fund(self, loan: Loan) -> tuple[FacilityId, Decimal] | None:
        """Fund ``loan`` if possible; return the facility id and the loan's exact yield."""
        if loan.amount <= 0:
            raise ValueError(f"loan {loan.id}: amount must be positive, got {loan.amount}")
        state = self._first_accepting(loan)
        if state is None:
            return None
        state.remaining -= loan.amount
        if state.remaining == 0:
            self._open.remove(state)
        with money_context():
            value = yield_in_context(loan, state.facility.interest_rate)
            state.total_yield += value
        return state.facility.id, value

    def _first_accepting(self, loan: Loan) -> _FacilityState | None:
        """The first open facility that accepts ``loan``.

        The loop is `_FacilityState.accepts` with the compiled covenants written out inline.
        """
        likelihood = loan.default_likelihood
        # Ordering a NaN signals, so which comparisons are made matters: take the plain path.
        if isinstance(likelihood, Decimal) and likelihood.is_nan():
            return next((s for s in self._open if s.accepts(loan)), None)
        amount = loan.amount
        origin = loan.state
        for state in self._open:
            if (
                amount <= state.remaining
                and origin not in state.banned
                and (state.maximum is None or likelihood <= state.maximum)
                and (not state.others or all(c.allows(loan) for c in state.others))
            ):
                return state
        return None

    def _blocked_by(self, loan: Loan) -> tuple[str, ...] | None:
        """For an unfunded loan: the refusing covenant types, or ``None`` if nothing had room."""
        cheapest: Decimal | None = None
        names: set[str] = set()
        for state in self._open:  # ascending interest rate; a full one has no room
            rate = state.facility.interest_rate
            if cheapest is not None and rate != cheapest:
                break
            if loan.amount <= state.remaining:
                cheapest = rate
                names.update(type(c).__name__ for c in state.covenants if not c.allows(loan))
        return None if cheapest is None else tuple(sorted(names))

    def remaining(self) -> list[tuple[FacilityId, Cents]]:
        """Capacity left per facility, sorted by facility id."""
        return sorted((s.facility.id, s.remaining) for s in self._states)

    def yields(self) -> list[tuple[FacilityId, Cents]]:
        """Rounded total expected yield per facility, sorted by facility id.

        Every facility is listed, including those that funded nothing (yield 0).
        """
        return sorted((s.facility.id, round_cents(s.total_yield)) for s in self._states)
