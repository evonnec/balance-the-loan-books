"""Range, state, reference and numeric-format rules of the readers, and their limits."""

import subprocess
import sys
from decimal import (
    ROUND_DOWN,
    Decimal,
    Inexact,
    Rounded,
    localcontext,
)
from pathlib import Path

import pytest

from balance_the_loan_books.allocator import Allocator
from balance_the_loan_books.cli import main
from balance_the_loan_books.io import (
    MAX_AMOUNT_CENTS,
    MAX_DECIMAL_PLACES,
    MAX_RATE,
    InputError,
    iter_loans,
    read_banks,
    read_covenants,
    read_facilities,
)
from balance_the_loan_books.pipeline import run
from balance_the_loan_books.yields import expected_yield
from helpers import (
    BANKS_HEADER,
    COVENANTS_HEADER,
    FACILITIES_HEADER,
    LOANS_HEADER,
    Cell,
    make_facility,
    make_loan,
    read_text,
    subprocess_env,
    write_csv,
    write_dataset,
)

TOP = MAX_AMOUNT_CENTS - 1
PLACES = "0." + "0" * (MAX_DECIMAL_PLACES - 1) + "1"
TOO_MANY_PLACES = "0." + "0" * MAX_DECIMAL_PLACES + "1"


def loans_file(
    tmp_path: Path,
    *,
    rate: Cell = "0.1",
    amount: Cell = 100,
    id: Cell = 1,
    likelihood: Cell = "0.01",
    state: Cell = "MO",
) -> Path:
    row = (rate, amount, id, likelihood, state)
    return write_csv(tmp_path / "loans.csv", LOANS_HEADER, [row])


def facilities_file(tmp_path: Path, *, amount: Cell = 100, rate: Cell = "0.1") -> Path:
    return write_csv(tmp_path / "facilities.csv", FACILITIES_HEADER, [(amount, rate, 1, 1)])


def covenants_file(
    tmp_path: Path, *, maximum: Cell = "", state: Cell = "", facility: Cell = "", bank: Cell = 1
) -> Path:
    row = (facility, maximum, bank, state)
    return write_csv(tmp_path / "covenants.csv", COVENANTS_HEADER, [row])


class TestAmounts:
    @pytest.mark.parametrize("text", ["1", str(TOP), "1e14", "1.0", "+5"])
    def test_loan_amounts_inside_the_bounds(self, tmp_path: Path, text: str) -> None:
        assert next(iter_loans(loans_file(tmp_path, amount=text))).amount == int(Decimal(text))

    @pytest.mark.parametrize("text", ["0", str(TOP)])
    def test_facility_capacity_edges(self, tmp_path: Path, text: str) -> None:
        assert read_facilities(facilities_file(tmp_path, amount=text))[0].amount == int(text)

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("0", "must be positive"),
            ("-1", "must be positive"),
            (str(MAX_AMOUNT_CENTS), "must be below"),
            ("1e40", "must be below"),
            ("1e-999999999", "not a whole number"),
        ],
    )
    def test_loan_amount_outside_the_bounds(self, tmp_path: Path, text: str, message: str) -> None:
        with pytest.raises(InputError, match=rf"loans\.csv, line 2: amount .*{message}"):
            list(iter_loans(loans_file(tmp_path, amount=text)))

    @pytest.mark.parametrize(
        ("text", "message"),
        [("-1", "must not be negative"), (str(MAX_AMOUNT_CENTS), "must be below")],
    )
    def test_facility_capacity_outside_the_bounds(
        self, tmp_path: Path, text: str, message: str
    ) -> None:
        with pytest.raises(InputError, match=rf"facilities\.csv, line 2: amount {message}"):
            read_facilities(facilities_file(tmp_path, amount=text))

    @pytest.mark.parametrize("name", ["loans.csv", "facilities.csv"])
    @pytest.mark.parametrize("amount", ["1e999999999", "-1e999999999", "1e-999999999"])
    def test_an_absurd_exponent_fails_fast(self, tmp_path: Path, name: str, amount: str) -> None:
        # A subprocess with a timeout: an int conversion of such a value cannot be interrupted.
        is_loan = name == "loans.csv"
        input_dir = write_dataset(
            tmp_path,
            facilities=[(1000 if is_loan else amount, "0.05", 1, 1)],
            loans=[("0.1", amount if is_loan else 100, 1, "0.01", "MO")],
        )
        result = subprocess.run(
            [
                *(sys.executable, "-m", "balance_the_loan_books"),
                *("--input-dir", str(input_dir), "--output-dir", str(tmp_path / "out")),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=subprocess_env(),
        )
        assert result.returncode == 1
        assert result.stderr.startswith("error: ")
        assert f"{name}, line 2: " in result.stderr
        assert "Traceback" not in result.stderr

    def test_huge_amounts_leave_previous_outputs_untouched(self, tmp_path: Path) -> None:
        input_dir = write_dataset(tmp_path, loans=[("0.1", 100, 1, "0.01", "MO")])
        output_dir = tmp_path / "out"
        run(input_dir, output_dir)
        before = {p.name: p.read_bytes() for p in output_dir.iterdir()}
        write_dataset(
            tmp_path,
            facilities=[("1e40", "0.05", 1, 1)],
            loans=[("0.1", "1e30", 1, "0.01", "MO")],
        )
        with pytest.raises(InputError, match=r"facilities\.csv, line 2: amount must be below"):
            run(input_dir, output_dir)
        assert {p.name: p.read_bytes() for p in output_dir.iterdir()} == before


class TestRatesAndLikelihoods:
    @pytest.mark.parametrize("text", ["0", "-0", str(MAX_RATE), PLACES, "5e-2", "0e999999999"])
    def test_rates_inside_the_bounds(self, tmp_path: Path, text: str) -> None:
        expected = Decimal(text)
        assert next(iter_loans(loans_file(tmp_path, rate=text))).interest_rate == expected
        assert read_facilities(facilities_file(tmp_path, rate=text))[0].interest_rate == expected

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("-1e-9", "must be between 0 and"),
            (f"{MAX_RATE}.1", "must be between 0 and"),
            ("1e999999999", "must be between 0 and"),
            (TOO_MANY_PLACES, "decimal places"),
            ("1e-999999999", "decimal places"),
            ("0e-999999999", "decimal places"),
        ],
    )
    def test_rates_outside_the_bounds(self, tmp_path: Path, text: str, message: str) -> None:
        with pytest.raises(InputError, match=rf"line 2: interest_rate .*{message}"):
            list(iter_loans(loans_file(tmp_path, rate=text)))
        with pytest.raises(InputError, match=rf"line 2: interest_rate .*{message}"):
            read_facilities(facilities_file(tmp_path, rate=text))

    @pytest.mark.parametrize("text", ["0", "1", "1.000", PLACES])
    def test_likelihoods_inside_the_bounds(self, tmp_path: Path, text: str) -> None:
        loan = next(iter_loans(loans_file(tmp_path, likelihood=text)))
        assert loan.default_likelihood == Decimal(text)
        row = read_covenants(covenants_file(tmp_path, maximum=text))[0]
        assert row.max_default_likelihood == Decimal(text)

    @pytest.mark.parametrize("text", ["-0.001", "1.001", "1e-999999999", TOO_MANY_PLACES])
    def test_likelihoods_outside_the_bounds(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(InputError, match=r"line 2: default_likelihood "):
            list(iter_loans(loans_file(tmp_path, likelihood=text)))
        with pytest.raises(InputError, match=r"line 2: max_default_likelihood "):
            read_covenants(covenants_file(tmp_path, maximum=text))

    def test_extreme_accepted_values_are_summed_exactly(self, tmp_path: Path) -> None:
        rate = f"{MAX_RATE - 1}." + "9" * MAX_DECIMAL_PLACES
        input_dir = write_dataset(
            tmp_path,
            facilities=[(TOP, PLACES, 1, 1)],
            loans=[(rate, TOP - 1, 1, PLACES, "MO"), (PLACES, 1, 2, PLACES, "MO")],
        )
        facility = read_facilities(input_dir / "facilities.csv")[0]
        allocator = Allocator([facility], [])
        with localcontext(prec=1000) as context:
            context.traps[Inexact] = True
            exact = Decimal(0)
            for loan in iter_loans(input_dir / "loans.csv"):
                assert allocator.assign(loan) == 1
                dl, amount = loan.default_likelihood, loan.amount
                exact += (1 - dl) * loan.interest_rate * amount
                exact -= dl * amount + facility.interest_rate * amount
        assert allocator._states[0].total_yield == exact

    def test_the_callers_decimal_context_does_not_change_results(self) -> None:
        loan = make_loan(amount=123_456_789, interest_rate="0.123456789")

        def results() -> tuple[Decimal, list[tuple[int, int]]]:
            allocator = Allocator([make_facility(amount=10**9)], [])
            allocator.assign(loan)
            allocator.assign(loan)
            return expected_yield(loan, Decimal("0.05")), allocator.yields()

        plain = results()
        with localcontext(prec=3, rounding=ROUND_DOWN) as context:
            context.traps[Inexact] = context.traps[Rounded] = True
            assert results() == plain


class TestStates:
    @pytest.mark.parametrize("text", ["MO", "mo", " Mo "])
    def test_states_are_normalised(self, tmp_path: Path, text: str) -> None:
        assert next(iter_loans(loans_file(tmp_path, state=text))).state == "MO"
        assert read_covenants(covenants_file(tmp_path, state=text))[0].banned_state == "MO"

    @pytest.mark.parametrize(
        "text",
        [
            "M",
            "MOO",
            "M1",
            "M O",
            "\u00df",
            "\u0131a",
            "\ufb01",
            "\u017fa",
            "\uff2d\uff2f",
            "M\x00",
        ],
    )
    def test_anything_but_two_ascii_letters_is_rejected(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(InputError, match=r"loans\.csv, line 2: state must be two letters"):
            list(iter_loans(loans_file(tmp_path, state=text)))
        with pytest.raises(InputError, match=r"covenants\.csv, line 2: state must be two letters"):
            read_covenants(covenants_file(tmp_path, state=text))


class TestNumberFormat:
    @pytest.mark.parametrize("text", ["1_000", "\u0661", "\uff11", "1.0", "1e3", "", "+"])
    def test_ids_must_be_plain_ascii_integers(self, tmp_path: Path, text: str) -> None:
        with pytest.raises(InputError, match=r"loans\.csv, line 2: not an integer"):
            list(iter_loans(loans_file(tmp_path, id=text)))

    def test_ids_past_the_digit_limit_are_reported(self, tmp_path: Path) -> None:
        with pytest.raises(InputError, match=r"line 2: not an integer"):
            list(iter_loans(loans_file(tmp_path, id="9" * 5000)))

    @pytest.mark.parametrize(("text", "value"), [("0001", 1), ("+2", 2), ("-3", -3), (" 4 ", 4)])
    def test_leading_zeros_and_signs_are_accepted(
        self, tmp_path: Path, text: str, value: int
    ) -> None:
        assert next(iter_loans(loans_file(tmp_path, id=text))).id == value

    @pytest.mark.parametrize("text", ["1_0", "\u0661", "\uff11"])
    def test_decimals_must_be_plain_ascii(self, tmp_path: Path, text: str) -> None:
        for kwargs in ({"amount": text}, {"rate": text}, {"likelihood": text}):
            with pytest.raises(InputError, match=r"line 2: not a number"):
                list(iter_loans(loans_file(tmp_path, **kwargs)))


class TestReferences:
    def test_duplicate_bank_id_names_the_second_row(self, tmp_path: Path) -> None:
        path = write_csv(tmp_path / "banks.csv", BANKS_HEADER, [(1, "A"), (2, "B"), ("01", "C")])
        with pytest.raises(InputError, match=r"banks\.csv, line 4: duplicate bank id: 1"):
            read_banks(path)

    def test_covenant_without_restriction_names_the_row(self, tmp_path: Path) -> None:
        with pytest.raises(
            InputError, match=r"covenants\.csv, line 2: covenant row has no restriction"
        ):
            read_covenants(covenants_file(tmp_path, state="  "))

    def test_facility_of_another_bank_names_the_row(self, tmp_path: Path) -> None:
        path = covenants_file(tmp_path, facility=1, bank=2, state="MO")
        message = r"covenants\.csv, line 2: facility 1 belongs to bank 1, not bank 2"
        with pytest.raises(InputError, match=message):
            read_covenants(path, {1: 1})
        assert read_covenants(path)[0].bank_id == 2  # nothing to compare against

    @pytest.mark.parametrize(("facility", "owner"), [(0, 1), (1, 0)])
    def test_id_zero_is_not_mistaken_for_a_missing_id(
        self, tmp_path: Path, facility: int, owner: int
    ) -> None:
        path = covenants_file(tmp_path, facility=facility, bank=2, state="MO")
        with pytest.raises(InputError, match=f"facility {facility} belongs to bank {owner}, not"):
            read_covenants(path, {facility: owner})

    def test_duplicate_facility_id_is_reported_before_a_bank_mismatch(self, tmp_path: Path) -> None:
        input_dir = write_dataset(
            tmp_path,
            banks=[(1, "A"), (2, "B")],
            facilities=[(10, "0.1", 1, 1), (10, "0.1", 1, 2)],
            covenants=[(1, "", 1, "MO")],
        )
        with pytest.raises(InputError, match="duplicate facility id: 1"):
            run(input_dir, tmp_path / "out")

    def test_unknown_facility_is_still_reported(self, tmp_path: Path) -> None:
        input_dir = write_dataset(tmp_path, covenants=[(9, "", 1, "MO")])
        with pytest.raises(InputError, match="unknown facility 9"):
            run(input_dir, tmp_path / "out")


class TestAllocator:
    @pytest.mark.parametrize("amount", [0, -1])
    def test_non_positive_amount_is_refused_and_changes_nothing(self, amount: int) -> None:
        allocator = Allocator([make_facility(amount=100)], [])
        with pytest.raises(ValueError, match="loan 7: amount must be positive"):
            allocator.assign(make_loan(id=7, amount=amount))
        assert allocator.assign(make_loan(amount=101)) is None
        assert allocator.yields() == [(1, 0)]


def test_lowercase_states_give_the_same_outputs(tmp_path: Path) -> None:
    for name, state in (("upper", "VT"), ("lower", "vt")):
        input_dir = write_dataset(
            tmp_path / name,
            facilities=[(1000, "0.05", 1, 1), (1000, "0.06", 2, 1)],
            covenants=[(1, "", 1, state)],
            loans=[("0.1", 100, 1, "0.01", state)],
        )
        assert main(["--input-dir", str(input_dir), "--output-dir", str(tmp_path / name)]) == 0
        assert read_text(tmp_path / name / "assignments.csv") == "loan_id,facility_id\n1,2\n"
