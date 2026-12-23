"""Covenants: restrictions on which loans a facility may fund.

To add a new kind of covenant, subclass :class:`Covenant`, write a builder function that turns a
:class:`~balance_the_loan_books.models.CovenantRow` into an instance (or ``None`` when the row
does not use that kind), wrap it in a :class:`ColumnBuilder` naming the CSV columns it reads, and
pass it with the defaults as ``builders=(*DEFAULT_BUILDERS, builder)`` to
:class:`~balance_the_loan_books.allocator.Allocator` or
:func:`~balance_the_loan_books.pipeline.run`. There is no global registry to mutate.
"""

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import override

from balance_the_loan_books.models import CovenantRow, Facility, Loan


class Covenant(ABC):
    """A single restriction on the loans a facility may fund."""

    @abstractmethod
    def allows(self, loan: Loan) -> bool:
        """Return ``True`` if the covenant permits funding ``loan``.

        It must have no side effects and must work for any loan, whatever the other covenants
        say: how often it is called, and for which loans, is not fixed. For example, explaining
        an unfunded loan calls it again, without stopping at the first refusal.
        """


@dataclass(frozen=True, slots=True)
class MaxDefaultLikelihood(Covenant):
    """Loans whose default likelihood is above ``maximum`` are not allowed.

    The bound is inclusive: a loan with exactly ``maximum`` is allowed.
    """

    maximum: Decimal

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.default_likelihood <= self.maximum


@dataclass(frozen=True, slots=True)
class BannedState(Covenant):
    """Loans originating in ``state`` are not allowed."""

    state: str

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.state != self.state


type CovenantBuilder = Callable[[CovenantRow], Covenant | None]
"""Turns a row into one covenant, or ``None`` when the row does not use that kind.

A builder must be pure: it is called more than once per row (once to validate the file, then once
for each facility the row applies to), so it must return an equal result every time and have no
side effects. A plain function declares no columns; see `ColumnBuilder`.
"""


@dataclass(frozen=True, slots=True)
class ColumnBuilder:
    """A builder together with the ``covenants.csv`` columns it reads.

    The reader rejects a column that no builder declares, so that a misspelt header cannot
    silently drop restrictions. It also rejects a filled cell unless a builder declaring its
    column returns a covenant for that row. Columns are checked per builder, not one by one: a
    builder that declares two columns and uses only one of them is not detected.

    ``build`` raises :class:`ValueError` to reject a cell. It finds ``max_default_likelihood`` and
    ``banned_state`` on the row's fields of those names (as ``bank_id`` and ``facility_id`` are),
    never in ``row.extra``, which holds only the other columns. Replacing a built-in therefore
    takes a ``ColumnBuilder`` declaring its column: a plain function declares none.
    """

    columns: tuple[str, ...]
    build: CovenantBuilder

    def __call__(self, row: CovenantRow) -> Covenant | None:
        return self.build(row)


def _max_default_likelihood(row: CovenantRow) -> Covenant | None:
    if row.max_default_likelihood is None:
        return None
    return MaxDefaultLikelihood(row.max_default_likelihood)


def _banned_state(row: CovenantRow) -> Covenant | None:
    if row.banned_state is None:
        return None
    return BannedState(row.banned_state)


DEFAULT_BUILDERS: tuple[CovenantBuilder, ...] = (
    ColumnBuilder(("max_default_likelihood",), _max_default_likelihood),
    ColumnBuilder(("banned_state",), _banned_state),
)
"""The built-in builders, consulted for every covenant row unless others are injected."""

COVENANT_BUILDERS = DEFAULT_BUILDERS
"""Backward-compatible alias of :data:`DEFAULT_BUILDERS` (an immutable tuple)."""


def build_covenants(
    row: CovenantRow, builders: Iterable[CovenantBuilder] = DEFAULT_BUILDERS
) -> tuple[Covenant, ...]:
    """Turn one covenant row into its covenants (a row may hold more than one)."""
    built = (builder(row) for builder in builders)
    return tuple(covenant for covenant in built if covenant is not None)


def covenants_for_facility(
    facility: Facility,
    rows: Iterable[CovenantRow],
    builders: Iterable[CovenantBuilder] = DEFAULT_BUILDERS,
) -> tuple[Covenant, ...]:
    """Collect every covenant that applies to ``facility``.

    A row applies when its ``facility_id`` equals the facility's id, or, when the row has no
    ``facility_id``, when its ``bank_id`` equals the facility's bank.
    """
    applicable: list[Covenant] = []
    for row in rows:
        if row.facility_id is None:
            applies = row.bank_id == facility.bank_id
        else:
            applies = row.facility_id == facility.id
        if applies:
            applicable.extend(build_covenants(row, builders))
    return tuple(applicable)
