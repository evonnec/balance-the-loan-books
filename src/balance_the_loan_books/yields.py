"""Expected-yield arithmetic.

All math is done in :class:`~decimal.Decimal`, inside :func:`money_context` so that the caller's
decimal context cannot change a result. For inputs within the limits in ``io`` it is exact; the
only rounding happens in :func:`round_cents`, which rounds half away from zero
(``ROUND_HALF_UP``) to a whole number of cents.
"""

from contextlib import AbstractContextManager
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)

from balance_the_loan_books.models import Cents, Loan

_ONE = Decimal(1)

PRECISION = 100
"""Significant digits. A facility total needs at most 22 integer digits and 60 decimal places."""

# Every field is given: omitted ones would come from the mutable ``decimal.DefaultContext``.
_CONTEXT = Context(
    prec=PRECISION,
    rounding=ROUND_HALF_EVEN,
    Emin=MIN_EMIN,
    Emax=MAX_EMAX,
    capitals=1,
    clamp=0,
    flags=[],
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def money_context() -> AbstractContextManager[Context]:
    """A fresh copy of the package's decimal context, for use in a ``with`` block."""
    return localcontext(_CONTEXT)


def expected_yield(loan: Loan, facility_interest_rate: Decimal) -> Decimal:
    """Expected yield, in (fractional) cents, of funding ``loan`` from a facility.

    ``(1 - dl) * loan_rate * amount - dl * amount - facility_rate * amount``
    """
    with money_context():
        return yield_in_context(loan, facility_interest_rate)


def yield_in_context(loan: Loan, facility_interest_rate: Decimal) -> Decimal:
    """`expected_yield` for a caller already inside :func:`money_context`."""
    amount = Decimal(loan.amount)
    dl = loan.default_likelihood
    return (_ONE - dl) * loan.interest_rate * amount - dl * amount - facility_interest_rate * amount


def round_cents(value: Decimal) -> Cents:
    """Round to the nearest whole cent, halves away from zero."""
    with money_context():
        return int(value.quantize(_ONE, rounding=ROUND_HALF_UP))
