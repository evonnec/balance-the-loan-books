"""Immutable domain types shared by the rest of the package.

Rates and likelihoods are :class:`decimal.Decimal` values parsed from the CSV text so that no
binary floating-point error enters the money math. Amounts are whole cents held as ``int``.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

type Cents = int
"""A whole number of cents."""

type FacilityId = int
type LoanId = int
type BankId = int


@dataclass(frozen=True, slots=True, kw_only=True)
class Loan:
    id: LoanId
    interest_rate: Decimal
    amount: Cents
    default_likelihood: Decimal
    state: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Facility:
    id: FacilityId
    bank_id: BankId
    interest_rate: Decimal
    amount: Cents
    """Total capacity of the facility."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Bank:
    id: BankId
    name: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CovenantRow:
    """One row of ``covenants.csv``, before it is turned into concrete covenants.

    ``facility_id`` ``None`` means the row applies to every facility of ``bank_id``. A row may
    carry several restrictions (for example both a maximum default likelihood and a banned
    state); each one becomes its own covenant.

    ``extra`` holds the raw text of any other column, by header name, for custom builders; it is
    read-only, and blank cells are left out. The columns that have a field of their own here are
    never in it.
    """

    bank_id: BankId
    facility_id: FacilityId | None = None
    max_default_likelihood: Decimal | None = None
    banned_state: str | None = None
    extra: Mapping[str, str] = frozendict()

    def __post_init__(self) -> None:
        # A private read-only copy: the row stays immutable and hashable.
        object.__setattr__(self, "extra", frozendict(self.extra))


class Reason(StrEnum):
    """Why a loan ended up funded or unfunded; see :meth:`~.allocator.Allocator.decide`."""

    FUNDED = "funded"
    NO_CAPACITY = "no_capacity"
    """No facility had room for the loan (or there are no facilities)."""
    COVENANTS = "covenants"
    """Some facility had room, but covenants refused the loan on every one that did."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Decision:
    """What happened to one loan."""

    loan_id: LoanId
    facility_id: FacilityId | None
    reason: Reason
    expected_yield: Decimal | None
    """The exact, unrounded yield in cents; ``None`` when unfunded."""
    blocked_by: tuple[str, ...] = ()
    """For :attr:`Reason.COVENANTS`, the sorted class names of the covenants that refused."""
