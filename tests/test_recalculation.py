from copy import deepcopy

import pytest

from marketcap.models import DataError
from marketcap.recalculation import recalculate


@pytest.fixture
def inputs():
    before = dict(trade_date="2026-12-22", is_final_close=True, rankings=[], securities=[])
    prices = dict(trade_date="2026-12-29", prices=[])
    for i, t in enumerate("ABCD", 1):
        kind = "ETF" if t == "A" else "CS"
        before["rankings"].append(
            dict(
                instrument_id=t,
                ticker=t,
                company_name=t,
                shares_outstanding="10",
                security_type=kind,
                rank=i,
                market_cap_usd="1",
            )
        )
        before["securities"].append(dict(ticker=t, security_id=t, exchange="XNAS", share_type=kind))
        prices["prices"].append(
            dict(
                ticker=t,
                company_name=t,
                close="20.0555" if t in "BC" else "10",
                currency="USD",
                trade_date="2026-12-29",
                price_basis="yahoo_regular_close",
                source="yahoo",
            )
        )
    return before, prices


def test_daily_repricing_and_competition_ranks(inputs):
    before, prices = inputs
    saved = deepcopy(before)
    result = recalculate("2026-12-29", before, prices)
    assert not result["is_final_close"]
    assert result["shares_as_of"] == "2026-12-22"
    assert [(r["ticker"], r["rank"], r["market_cap_usd"]) for r in result["rankings"]] == [
        ("B", 1, "200.56"),
        ("C", 1, "200.56"),
        ("A", 3, "100.00"),
        ("D", 3, "100.00"),
    ]
    assert before == saved


def test_no_price_fill_or_identity_substitution(inputs):
    before, prices = inputs
    prices["prices"].pop()
    prices["prices"][0]["listing"] = {"exchange": "XNYS", "security_type": "ETF"}
    prices["prices"].append(dict(prices["prices"][1], ticker="E"))
    result = recalculate("2026-12-29", before, prices)
    assert result["omissions"] == {
        "A": "identity_conflict",
        "D": "missing_close",
        "E": "missing_prior_units",
    }
    assert len(result["rankings"]) == 2


@pytest.mark.parametrize(
    "bad", ["future", "derived", "currency", "wrong_day", "duplicate", "unreviewed"]
)
def test_invalid_basis_is_rejected(inputs, bad):
    before, prices = inputs
    day = "2026-12-29"
    if bad == "future":
        before["trade_date"] = "2026-12-30"
    if bad == "derived":
        before["is_final_close"] = False
    if bad == "currency":
        prices["prices"][0]["currency"] = "CAD"
    if bad == "wrong_day":
        prices["prices"][0]["trade_date"] = "2026-12-24"
    if bad == "duplicate":
        prices["prices"].append(prices["prices"][0])
    if bad == "unreviewed":
        day = prices["trade_date"] = "2027-01-05"
    with pytest.raises(DataError):
        recalculate(day, before, prices)
