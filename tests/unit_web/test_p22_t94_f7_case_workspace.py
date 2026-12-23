"""Offline operator input and independent whole-pack/rate ranking checks."""

import pytest

from app.services.cases.calculator import compare_whole_pack_quote
from app.services.cases.comparison_workflow import rankings
from app.web.cases import _structured_terms

__source_only__ = True


def test_separate_rankings_and_unpriced_offer():
    rows = []
    # 7 requested: A costs 800 net/unit (11 520 per twelve with 20% VAT), but
    # paying for the whole pack reverses the order against a 1 000 net/unit supplier.
    for id_, pack, price, vat in [(1, 12, "11520", "20"), (2, 1, "1200", "20"), (3, 1, None, "20")]:
        rows.append(
            dict(
                document_id=id_,
                **compare_whole_pack_quote(
                    requested_units=7,
                    units_per_pack=pack,
                    pack_price=price,
                    currency="RUB",
                    vat_mode="with_vat",
                    vat_rate_percent=vat,
                ),
            )
        )
    assert [r["normalized_total_rub_no_vat"] for r in rows] == ["5600.00", "7000.00", None]
    assert [r["whole_pack_total_rub_quoted_basis"] for r in rows] == ["11520.00", "8400.00", None]
    assert rankings({"offers": rows}) == [{1: 1, 2: 2, 3: None}, {1: 2, 2: 1, 3: None}]
    for idx in range(4, 6):
        rows.append(dict(document_id=idx, normalized_total_rub_no_vat="0.00", whole_pack_total_rub_quoted_basis="0.00"))
    net, payable = rankings({"offers": rows})
    assert (net[4], payable[5], net[1], payable[2], net[3]) == (1, 1, 3, 3, None)


def test_form_preserves_unpriced_and_zero():
    form = dict(sku="X", quantity="7", case_hash="fixture")
    for n in range(2):
        form.update(
            {
                f"pin_{n}": f"{n+1}:{n+11}",
                f"pack_{n}": "2",
                f"supplier_{n}": f"S{n}",
                f"price_{n}": "0" if n else "",
                f"currency_{n}": "RUB",
                f"vat_{n}": "without_vat",
            }
        )
    terms = _structured_terms(form)
    assert [(o.document_id, o.revision_id, o.pack_price) for o in terms["offers"]] == [(1, 11, None), (2, 12, "0")]
    with pytest.raises(ValueError):
        _structured_terms({**form, "price_2": "100"})
