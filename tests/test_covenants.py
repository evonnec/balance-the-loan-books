from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, override

import pytest

from balance_the_loan_books import covenants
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
from balance_the_loan_books.io import InputError, read_covenants
from balance_the_loan_books.models import CovenantRow, Loan
from balance_the_loan_books.pipeline import run
from helpers import (
    LOANS_HEADER,
    make_facility,
    make_loan,
    make_row,
    read_text,
    write_csv,
    write_dataset,
)


class TestMaxDefaultLikelihood:
    covenant = MaxDefaultLikelihood(Decimal("0.09"))

    def test_below_maximum_is_allowed(self) -> None:
        assert self.covenant.allows(make_loan(default_likelihood="0.08"))

    def test_exactly_maximum_is_allowed(self) -> None:
        assert self.covenant.allows(make_loan(default_likelihood="0.09"))

    def test_equal_value_with_different_exponent_is_allowed(self) -> None:
        assert self.covenant.allows(make_loan(default_likelihood="0.090"))

    def test_just_above_maximum_is_rejected(self) -> None:
        assert not self.covenant.allows(make_loan(default_likelihood="0.0900001"))

    def test_zero_maximum_only_allows_zero(self) -> None:
        zero = MaxDefaultLikelihood(Decimal(0))
        assert zero.allows(make_loan(default_likelihood="0"))
        assert not zero.allows(make_loan(default_likelihood="0.01"))


class TestBannedState:
    covenant = BannedState("MT")

    def test_banned_state_is_rejected(self) -> None:
        assert not self.covenant.allows(make_loan(state="MT"))

    def test_other_state_is_allowed(self) -> None:
        assert self.covenant.allows(make_loan(state="MO"))

    def test_covenant_compares_exactly_and_leaves_normalisation_to_the_readers(self) -> None:
        # The CSV readers upper-case both sides; objects built directly are compared as given.
        assert self.covenant.allows(make_loan(state="mt"))
        assert not BannedState("mt").allows(make_loan(state="mt"))

    def test_covenant_is_abstract(self) -> None:
        with pytest.raises(TypeError):
            Covenant()  # type: ignore[abstract]


class TestBuildCovenants:
    def test_row_with_no_restrictions_builds_nothing(self) -> None:
        assert build_covenants(make_row()) == ()

    def test_max_default_only(self) -> None:
        row = make_row(max_default_likelihood="0.05")
        assert build_covenants(row) == (MaxDefaultLikelihood(Decimal("0.05")),)

    def test_banned_state_only(self) -> None:
        assert build_covenants(make_row(banned_state="VT")) == (BannedState("VT"),)

    def test_row_with_both_fields_is_two_covenants(self) -> None:
        row = make_row(max_default_likelihood="0.05", banned_state="VT")
        assert build_covenants(row) == (MaxDefaultLikelihood(Decimal("0.05")), BannedState("VT"))


class TestCovenantsForFacility:
    def test_facility_level_row_applies_only_to_that_facility(self) -> None:
        rows = [make_row(bank_id=1, facility_id=2, banned_state="VT")]
        assert covenants_for_facility(make_facility(id=2, bank_id=1), rows) == (BannedState("VT"),)
        assert covenants_for_facility(make_facility(id=3, bank_id=1), rows) == ()

    def test_bank_level_row_applies_to_every_facility_of_the_bank(self) -> None:
        rows = [make_row(bank_id=1, banned_state="VT")]
        for facility_id in (2, 3):
            facility = make_facility(id=facility_id, bank_id=1)
            assert covenants_for_facility(facility, rows) == (BannedState("VT"),)

    def test_other_banks_rows_are_ignored(self) -> None:
        rows = [make_row(bank_id=2, banned_state="VT")]
        assert covenants_for_facility(make_facility(id=1, bank_id=1), rows) == ()

    def test_facility_level_row_ignores_bank_id_match_alone(self) -> None:
        # The facility id decides for facility-level rows, whatever the row's bank_id says.
        rows = [make_row(bank_id=1, facility_id=9, banned_state="VT")]
        assert covenants_for_facility(make_facility(id=2, bank_id=1), rows) == ()

    def test_bank_and_facility_rows_accumulate_in_row_order(self) -> None:
        rows = [
            make_row(bank_id=1, max_default_likelihood="0.10"),
            make_row(bank_id=1, facility_id=1, banned_state="CA"),
            make_row(bank_id=2, banned_state="NY"),
        ]
        assert covenants_for_facility(make_facility(id=1, bank_id=1), rows) == (
            MaxDefaultLikelihood(Decimal("0.10")),
            BannedState("CA"),
        )


@dataclass(frozen=True, slots=True)
class MinAmount(Covenant):
    """Test-only covenant, used to show the registry is the single extension point."""

    minimum: int

    @override
    def allows(self, loan: Loan) -> bool:
        return loan.amount >= self.minimum


def _min_amount_builder(row: CovenantRow) -> Covenant | None:
    # Piggy-back on banned_state text like "MIN:500" to avoid changing CovenantRow.
    if row.banned_state is not None and row.banned_state.startswith("MIN:"):
        return MinAmount(int(row.banned_state.removeprefix("MIN:")))
    return None


WITH_MIN_AMOUNT = (*DEFAULT_BUILDERS, _min_amount_builder)


class TestExtensibility:
    def test_default_builders_are_an_immutable_tuple(self) -> None:
        assert isinstance(DEFAULT_BUILDERS, tuple)
        assert covenants.COVENANT_BUILDERS is DEFAULT_BUILDERS

    def test_injected_builder_is_used_by_build_covenants(self) -> None:
        row = make_row(banned_state="MIN:500")
        assert MinAmount(500) in build_covenants(row, WITH_MIN_AMOUNT)

    def test_defaults_ignore_the_custom_covenant(self) -> None:
        row = make_row(banned_state="MIN:500")
        assert MinAmount(500) not in build_covenants(row)
        assert build_covenants(row) == (BannedState("MIN:500"),)

    def test_covenants_for_facility_accepts_builders(self) -> None:
        rows = [make_row(bank_id=1, facility_id=1, banned_state="MIN:500")]
        found = covenants_for_facility(make_facility(id=1), rows, WITH_MIN_AMOUNT)
        assert MinAmount(500) in found

    def test_allocator_honours_injected_covenant(self) -> None:
        facilities = [
            make_facility(id=1, interest_rate="0.01"),
            make_facility(id=2, interest_rate="0.02"),
        ]
        rows = [make_row(bank_id=1, facility_id=1, banned_state="MIN:500")]
        allocator = Allocator(facilities, rows, builders=WITH_MIN_AMOUNT)

        assert allocator.assign(make_loan(id=1, amount=499)) == 2  # too small for facility 1
        assert allocator.assign(make_loan(id=2, amount=500)) == 1

    def test_allocators_with_different_builders_coexist(self) -> None:
        facilities = [
            make_facility(id=1, interest_rate="0.01"),
            make_facility(id=2, interest_rate="0.02"),
        ]
        rows = [make_row(bank_id=1, facility_id=1, banned_state="MIN:500")]
        custom = Allocator(facilities, rows, builders=WITH_MIN_AMOUNT)
        default = Allocator(facilities, rows)

        small = make_loan(amount=499)
        assert custom.assign(small) == 2
        assert default.assign(small) == 1  # "MIN:500" is just a banned state here


def _min_amount_column(row: CovenantRow) -> Covenant | None:
    text = row.extra.get("min_amount")
    return None if text is None else MinAmount(int(text))


WITH_MIN_AMOUNT_COLUMN: tuple[CovenantBuilder, ...] = (
    *DEFAULT_BUILDERS,
    ColumnBuilder(("min_amount",), _min_amount_column),
)


def _covenants_csv(tmp_path: Path, header: str, *rows: str) -> Path:
    cells = [row.split(",") for row in rows]
    return write_csv(tmp_path / "covenants.csv", header.split(","), cells)


class TestCustomColumn:
    def test_new_column_is_enforced_end_to_end(self, tmp_path: Path) -> None:
        input_dir = write_dataset(
            tmp_path,
            facilities=[(10_000, "0.01", 1, 1), (10_000, "0.02", 2, 1)],
        )
        write_csv(
            input_dir / "covenants.csv", ("bank_id", "facility_id", "min_amount"), [(1, 1, 500)]
        )
        write_csv(
            input_dir / "loans.csv",
            LOANS_HEADER,
            [("0.15", 499, 1, "0.02", "MO"), ("0.15", 500, 2, "0.02", "MO")],
        )

        run(input_dir, tmp_path / "out", builders=WITH_MIN_AMOUNT_COLUMN)

        assert read_text(tmp_path / "out" / "assignments.csv") == "loan_id,facility_id\n1,2\n2,1\n"

    def test_cells_reach_builders_raw_and_blank_cells_are_left_out(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,min_amount,banned_state", "1, 500 ,", "1,  ,VT")
        rows = read_covenants(path, builders=WITH_MIN_AMOUNT_COLUMN)
        assert rows == [
            CovenantRow(bank_id=1, extra={"min_amount": " 500 "}),
            CovenantRow(bank_id=1, banned_state="VT"),
        ]

    def test_only_bank_id_and_a_restriction_column_are_needed(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,banned_state", "1,vt")
        assert read_covenants(path) == [CovenantRow(bank_id=1, banned_state="VT")]

    @pytest.mark.parametrize(
        "misspelt", ["max_default_likelyhood", "banned_sate", "facilty_id", "min_amout"]
    )
    def test_column_no_builder_declares_is_rejected(self, tmp_path: Path, misspelt: str) -> None:
        # The row has a valid restriction too, so only the header check can catch the typo.
        path = _covenants_csv(tmp_path, f"bank_id,banned_state,{misspelt}", "1,VT,1")
        with pytest.raises(
            InputError, match=rf"covenants\.csv: unknown column\(s\): \['{misspelt}'"
        ):
            read_covenants(path, builders=WITH_MIN_AMOUNT_COLUMN)

    def test_builtin_column_without_its_builder_is_rejected(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,min_amount,banned_state", "1,500,VT")
        only_custom = (ColumnBuilder(("min_amount",), _min_amount_column),)
        with pytest.raises(InputError, match="unknown column"):
            read_covenants(path, builders=only_custom)

    def test_value_under_a_blank_header_is_rejected(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,banned_state,,", "1,VT,0.05,")
        with pytest.raises(InputError, match="line 2: value in a column with no name"):
            read_covenants(path)

    def test_blank_trailing_columns_are_accepted(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,banned_state,,", "1,VT,, ")
        assert read_covenants(path) == [CovenantRow(bank_id=1, banned_state="VT")]

    def test_row_no_builder_turns_into_a_covenant_is_rejected(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,min_amount", "1,500", "1,")
        with pytest.raises(InputError, match=r"covenants\.csv, line 3: covenant row has no"):
            read_covenants(path, builders=WITH_MIN_AMOUNT_COLUMN)

    def test_cell_a_builder_rejects_names_path_and_line(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,min_amount", "1,500", "1,lots")
        with pytest.raises(InputError, match=r"covenants\.csv, line 3: invalid literal"):
            read_covenants(path, builders=WITH_MIN_AMOUNT_COLUMN)


def _ignores_its_column(row: CovenantRow) -> Covenant | None:
    value = row.extra.get("wrong_key")
    return None if value is None else MinAmount(int(value))


def _plain_min_amount(row: CovenantRow) -> Covenant | None:
    # Declares no column: it piggy-backs on the built-in state field.
    return MinAmount(500) if row.banned_state == "ZZ" else None


class TestIgnoredCells:
    @pytest.mark.parametrize(
        ("column", "builders"),
        [
            (
                "min_amount",
                (*DEFAULT_BUILDERS, ColumnBuilder(("min_amount",), _ignores_its_column)),
            ),
            (
                "banned_state",
                (
                    DEFAULT_BUILDERS[0],
                    ColumnBuilder(("banned_state",), _ignores_its_column),
                    ColumnBuilder(("min_amount",), _min_amount_column),
                ),
            ),
        ],
    )
    def test_cell_its_builder_ignores_is_rejected_despite_another_restriction(
        self, tmp_path: Path, column: str, builders: tuple[CovenantBuilder, ...]
    ) -> None:
        path = _covenants_csv(tmp_path, "bank_id,facility_id,min_amount,banned_state", "1,1,500,VT")
        message = rf"covenants\.csv, line 2: no builder made a covenant from column\(s\): {column}$"
        with pytest.raises(InputError, match=message):
            read_covenants(path, builders=builders)

    def test_builders_may_share_a_column(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,min_amount", "1,500")
        builders: tuple[CovenantBuilder, ...] = (
            ColumnBuilder(("min_amount",), _ignores_its_column),
            ColumnBuilder(("min_amount",), _min_amount_column),
        )
        assert len(read_covenants(path, builders=builders)) == 1

    def test_declared_key_column_is_not_treated_as_a_restriction(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,banned_state", "1,VT")
        key = ColumnBuilder(("bank_id",), _ignores_its_column)
        builders: tuple[CovenantBuilder, ...] = (*DEFAULT_BUILDERS, key)
        assert len(read_covenants(path, builders=builders)) == 1


class TestPlainFunctionBuilder:
    builders: tuple[CovenantBuilder, ...] = (*DEFAULT_BUILDERS, _plain_min_amount)

    def test_runs_end_to_end(self, tmp_path: Path) -> None:
        input_dir = write_dataset(
            tmp_path,
            covenants=[(1, None, 1, "ZZ")],
            loans=[("0.15", 499, 1, "0.02", "MO"), ("0.15", 500, 2, "0.02", "MO")],
        )
        run(input_dir, tmp_path / "out", builders=self.builders)
        assert read_text(tmp_path / "out" / "assignments.csv") == "loan_id,facility_id\n1,\n2,1\n"

    def test_misspelt_column_is_still_rejected(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,banned_state,banned_sate", "1,ZZ,VT")
        with pytest.raises(InputError, match="unknown column"):
            read_covenants(path, builders=self.builders)


class TestCustomRows:
    def test_bank_wide_row_with_a_custom_column_binds_every_facility(self, tmp_path: Path) -> None:
        path = _covenants_csv(tmp_path, "bank_id,min_amount", "1,500")
        rows = read_covenants(path, builders=WITH_MIN_AMOUNT_COLUMN)
        for id in (1, 2):
            facility = make_facility(id=id)
            assert covenants_for_facility(facility, rows, WITH_MIN_AMOUNT_COLUMN) == (
                MinAmount(500),
            )

    def test_row_with_two_custom_columns_yields_both(self, tmp_path: Path) -> None:
        def other(row: CovenantRow) -> Covenant | None:
            text = row.extra.get("blocked")
            return None if text is None else BannedState(text)

        builders: tuple[CovenantBuilder, ...] = (
            *WITH_MIN_AMOUNT_COLUMN,
            ColumnBuilder(("blocked",), other),
        )
        path = _covenants_csv(tmp_path, "bank_id,min_amount,blocked", "1,500,VT")
        [row] = read_covenants(path, builders=builders)
        assert build_covenants(row, builders) == (MinAmount(500), BannedState("VT"))


class TestCovenantRowExtra:
    def test_extra_is_a_read_only_copy(self) -> None:
        source = {"min_amount": "500"}
        row = CovenantRow(bank_id=1, extra=source)
        source["min_amount"] = "1"
        assert row.extra == {"min_amount": "500"}
        with pytest.raises(TypeError):
            row.extra["min_amount"] = "1"  # type: ignore[index]

    def test_rows_are_equal_and_hashable_by_value(self) -> None:
        first = CovenantRow(bank_id=1, extra={"a": "1", "b": "2"})
        second = CovenantRow(bank_id=1, extra={"b": "2", "a": "1"})
        assert first == second
        assert hash(first) == hash(second)
        assert first != CovenantRow(bank_id=1)


class TestFromCovenants:
    facilities = (make_facility(id=1, interest_rate="0.01"), make_facility(id=2))

    def test_prebuilt_covenants_are_enforced(self) -> None:
        allocator = Allocator.from_covenants(self.facilities, {1: [MinAmount(500)]})
        assert allocator.assign(make_loan(id=1, amount=499)) == 2
        assert allocator.assign(make_loan(id=2, amount=500)) == 1

    def test_tie_break_and_one_shot_facilities_are_honoured(self) -> None:
        facilities = (make_facility(id=id) for id in (1, 2))
        allocator = Allocator.from_covenants(
            facilities, {2: (BannedState("VT"),)}, tie_break=TieBreak.HIGHEST_ID
        )
        assert allocator.assign(make_loan(id=1, state="VT")) == 1
        assert allocator.assign(make_loan(id=2, state="VT")) == 1
        assert allocator.assign(make_loan(id=3)) == 2

    def test_entry_for_an_unknown_facility_is_rejected(self) -> None:
        with pytest.raises(ValueError, match=r"unknown facilities: \[3\]"):
            Allocator.from_covenants(self.facilities, {3: [BannedState("VT")]})

    def test_unknown_keys_of_mixed_types_are_still_reported(self) -> None:
        covenants: Any = {3: [BannedState("VT")], "1": [BannedState("VT")]}
        with pytest.raises(ValueError, match=r"unknown facilities: \['1', 3\]"):
            Allocator.from_covenants(self.facilities, covenants)

    def test_repeated_facility_id_is_rejected(self) -> None:
        facilities = (make_facility(id=1), make_facility(id=1, bank_id=2))
        with pytest.raises(ValueError, match="duplicate facility id: 1"):
            Allocator.from_covenants(facilities, {})

    def test_shared_iterator_is_rejected_rather_than_drained(self) -> None:
        shared: Any = iter([BannedState("VT")])
        with pytest.raises(TypeError, match="facility 1 must be a sequence"):
            Allocator.from_covenants(self.facilities, {1: shared, 2: shared})

    def test_shared_sequence_binds_every_facility_and_is_copied(self) -> None:
        shared: list[Covenant] = [BannedState("VT")]
        allocator = Allocator.from_covenants(self.facilities, {1: shared, 2: shared})
        shared.clear()
        assert allocator.assign(make_loan(state="VT")) is None

    def test_subclass_gets_its_own_type(self) -> None:
        class Named(Allocator):
            pass

        allocator = Named.from_covenants(self.facilities, {1: [BannedState("VT")]})
        assert type(allocator) is Named
        assert allocator.assign(make_loan(state="VT")) == 2
