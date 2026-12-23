"""Assign streamed loans to the cheapest eligible debt facility."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("balance-the-loan-books")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0.0.0+unknown"

from balance_the_loan_books.allocator import Allocator, TieBreak
from balance_the_loan_books.covenants import (
    DEFAULT_BUILDERS,
    BannedState,
    ColumnBuilder,
    Covenant,
    CovenantBuilder,
    MaxDefaultLikelihood,
    build_covenants,
    covenants_for_facility,
)
from balance_the_loan_books.io import InputError
from balance_the_loan_books.models import (
    Bank,
    CovenantRow,
    Decision,
    Facility,
    Loan,
    Reason,
)
from balance_the_loan_books.pipeline import FacilityUsage, RunSummary, run
from balance_the_loan_books.yields import expected_yield, round_cents

__all__ = [
    "DEFAULT_BUILDERS",
    "Allocator",
    "Bank",
    "BannedState",
    "ColumnBuilder",
    "Covenant",
    "CovenantBuilder",
    "CovenantRow",
    "Decision",
    "Facility",
    "FacilityUsage",
    "InputError",
    "Loan",
    "MaxDefaultLikelihood",
    "Reason",
    "RunSummary",
    "TieBreak",
    "__version__",
    "build_covenants",
    "covenants_for_facility",
    "expected_yield",
    "round_cents",
    "run",
]
