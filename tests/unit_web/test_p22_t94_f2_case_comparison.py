from decimal import ROUND_UP, Decimal, Inexact, localcontext
from pathlib import Path

import pytest

from tests.source_import_isolation import load_isolated_source

CALC = load_isolated_source(
    "_p22_t94_f2_calculator", Path(__file__).resolve().parents[2] / "app/services/cases/calculator.py"
)


def quote(**overrides):
    terms = {
        "requested_units": 3,
        "units_per_pack": 2,
        "pack_price": "7200",
        "currency": "RUB",
        "vat_mode": "without_vat",
    }
    return CALC.compare_whole_pack_quote(**(terms | overrides))


def test_whole_packs_change_the_less_expensive_choice():
    a = quote()
    b = quote(pack_price="4000", units_per_pack=1)
    assert (a["packs_to_buy"], a["units_to_buy"]) == (2, 4)
    assert (a["unit_price_rub_no_vat"], a["normalized_total_rub_no_vat"]) == ("3600.00", "10800.00")
    assert (b["normalized_total_rub_no_vat"], b["whole_pack_total_rub_quoted_basis"]) == ("12000.00", "12000.00")
    assert Decimal(a["normalized_total_rub_no_vat"]) < Decimal(b["normalized_total_rub_no_vat"])
    assert Decimal(a["whole_pack_total_rub_quoted_basis"]) == Decimal("14400.00")
    assert Decimal(a["whole_pack_total_rub_quoted_basis"]) > Decimal(b["whole_pack_total_rub_quoted_basis"])


def test_explicit_fx_and_vat_and_no_premature_rounding():
    price = quote(pack_price="0.01", units_per_pack=3)
    assert price["unit_price_rub_no_vat"] == "0.00"
    assert price["normalized_total_rub_no_vat"] == "0.01"
    vat = quote(pack_price="12", currency="EUR", fx_to_rub="100", vat_mode="with_vat", vat_rate_percent="20")
    assert vat["whole_pack_total_rub_no_vat"] == "2000.00"
    assert vat["whole_pack_total_rub_quoted_basis"] == "2400.00"


def test_large_totals_are_rounded_from_exact_cents():
    result = quote(
        requested_units=999_999,
        units_per_pack=1,
        pack_price="999999999999",
        currency="EUR",
        fx_to_rub="999999.00499999",
    )
    # The exact fractional RUB amount is .01499999, below the .015 midpoint.
    expected = "999998004999985002004999.01"
    assert result["whole_pack_total_rub_quoted_basis"] == expected
    assert result["whole_pack_total_rub_no_vat"] == expected
    assert result["normalized_total_rub_no_vat"] == expected


def test_vat_and_canonical_terms_ignore_decimal_context_and_round_ties_even():
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.rounding = ROUND_UP
        ctx.traps[Inexact] = True
        result = quote(
            requested_units=4,
            units_per_pack=3,
            pack_price="12.3450",
            currency="EUR",
            fx_to_rub="100.2500",
            vat_mode="with_vat",
            vat_rate_percent="20.00",
        )
        assert quote(pack_price="0.005", units_per_pack=1)["unit_price_rub_no_vat"] == "0.00"
        assert quote(pack_price="0.015", units_per_pack=1)["unit_price_rub_no_vat"] == "0.02"
    assert (result["pack_price"], result["fx_to_rub"], result["vat_rate_percent"]) == ("12.345", "100.25", "20")
    assert result["unit_price_rub_no_vat"] == "343.77"
    assert result["normalized_total_rub_no_vat"] == "1375.10"
    assert result["whole_pack_total_rub_no_vat"] == "2062.64"
    assert result["whole_pack_total_rub_quoted_basis"] == "2475.17"


def test_missing_price_never_becomes_zero():
    missing = quote(pack_price=None)
    assert missing["pack_price"] is None
    assert missing["normalized_total_rub_no_vat"] is None
    assert missing["whole_pack_total_rub_quoted_basis"] is None
    assert quote(pack_price=0)["whole_pack_total_rub_quoted_basis"] == "0.00"


@pytest.mark.parametrize(
    "invalid",
    [
        {"currency": "EUR"},
        {"currency": "JPY"},
        {"vat_mode": "with_vat"},
        {"vat_rate_percent": 20},
        {"pack_price": float("nan")},
        {"pack_price": "NaN"},
        {"pack_price": -1},
        {"pack_price": True},
        {"units_per_pack": Decimal("1.5")},
        {"units_per_pack": False},
        {"requested_units": 0},
    ],
)
def test_ambiguous_or_invalid_quote_is_refused(invalid):
    with pytest.raises(CALC.CalculationInputError):
        quote(**invalid)
