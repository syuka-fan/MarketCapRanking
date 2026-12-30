import json

import pytest

from marketcap.market_closes import save_prices
from marketcap.models import DataError
from marketcap.price_integrity import verify_document

DAY = "2026-12-22"


def row(close="10"):
    return dict(
        ticker="ABC",
        close=close,
        trade_date=DAY,
        company_name="ABC",
        currency="USD",
        source="yahoo",
        price_basis="yahoo_regular_close",
        instrument_type="EQUITY",
    )


def save(root, price):
    report = {"updated_dates": [], "attempted_at": "2026-12-23T00:00:00+00:00"}
    save_prices(root, DAY, {"ABC": row(price)}, report, ["ABC"])
    return report


def test_immutable_close_and_replay(tmp_path):
    save(tmp_path, "10")
    path = tmp_path / "closing-prices" / f"{DAY}.json"
    data = path.read_bytes()
    assert save(tmp_path, "10.00")["updated_dates"] == []
    assert save(tmp_path, "11")["price_conflicts"][DAY] == ["ABC"]
    assert path.read_bytes() == data
    assert save(tmp_path, "11")["updated_dates"] == []
    assert len(list((tmp_path / "price-evidence" / DAY / "conflicts").glob("*.json"))) == 1
    verify_document(tmp_path, json.loads(data))
    other = json.loads(data)
    other["prices"][0]["close"] = "9"
    with pytest.raises(DataError):
        verify_document(tmp_path, other)
    proof = next((tmp_path / "price-evidence" / DAY / "confirmed").glob("*.json"))
    proof.write_text("{}")
    with pytest.raises(DataError):
        verify_document(tmp_path, json.loads(data))


@pytest.mark.parametrize(
    "field,value",
    [
        ("currency", "EUR"),
        ("trade_date", "2026-12-21"),
        ("close", "nan"),
        ("price_basis", "previous_close"),
        ("ticker", "WRONG"),
    ],
)
def test_reject_invalid_price(tmp_path, field, value):
    with pytest.raises(DataError):
        save_prices(tmp_path, DAY, {"ABC": {**row(), field: value}}, {"updated_dates": []}, ["ABC"])
    assert not (tmp_path / "closing-prices" / f"{DAY}.json").exists()


def test_independent_evidence_requires_exact_identity_and_basis():
    from datetime import date

    from marketcap.providers.secondary_price import ArchivedPrices

    listing = dict(ticker="ABC", security_type="ETF", exchange="XNAS", listing_name="ABC ETF")
    source = dict(
        **listing,
        trade_date=DAY,
        source="archive",
        close="12",
        basis="unadjusted_close",
        corporate_actions=[],
        currency="USD",
    )
    with pytest.raises(DataError):
        ArchivedPrices([], source="Yahoo Finance")
    with pytest.raises(DataError):
        ArchivedPrices([source, source], source="archive")
    prices = ArchivedPrices([source], source="archive")
    day = date.fromisoformat(DAY)
    assert prices.lookup(day, listing) == 12
    assert prices.lookup(day, {**listing, "exchange": "XNYS"}) is None
    for change in [{"basis": "adjusted"}, {"currency": "EUR"}, {"corporate_actions": ["split"]}]:
        assert ArchivedPrices([{**source, **change}], source="archive").lookup(day, listing) is None


def test_etf_requires_qualified_fund_and_exact_name():
    from marketcap.instrument_validation import corroborated_etf

    q = dict(symbol="ABC", exchange="NMS", quoteType="EQUITY", currency="USD", longName="ABC ETF")
    listing = dict(ticker="ABC", security_type="ETF", exchange="XNAS", listing_name="ABC ETF")
    units = dict(shares_source="TradingView", sharesOutstanding="1")
    assert corroborated_etf(q, listing, listing, units)
    assert not corroborated_etf(q, listing, {}, units)
    assert not corroborated_etf(q, listing, listing, {})
    for change in [{"exchange": "NYQ"}, {"longName": "ABC"}, {"corporateActions": ["split"]}]:
        assert not corroborated_etf({**q, **change}, listing, listing, units)


@pytest.mark.parametrize(
    "price,event,accepted",
    [
        (10, None, True),
        (10.004, None, True),
        (10.01, None, False),
        (10, "DIVIDEND", True),
        (10.004, "DIVIDEND", False),
        (10, "SPLIT", False),
        (None, None, False),
    ],
)
def test_archived_additions_require_dated_evidence(settings, price, event, accepted):
    from datetime import date

    from test_market_closes import history
    from test_yahoo import bundle

    from marketcap.historical import historical_rows

    data = bundle()
    day = date.fromisoformat(data["trade_date"])
    q = data["quotes"][0]
    q["exchange"] = "NMS"
    if event:
        q["corporateActions"] = [{"meta": {"eventType": event}}]
    packet = {
        "tickers": ["ALPHA"],
        "payload": history(["ALPHA"], [day], close=price),
        "fetched_at": "2026-10-01T21:00:00+00:00",
    }
    result, _ = historical_rows(data, settings, day, [packet], {"ALPHA"})
    assert ("ALPHA" in result) == accepted
    with pytest.raises(DataError, match="duplicate"):
        historical_rows(data, settings, day, [packet, packet], {"ALPHA"})


@pytest.mark.parametrize(
    "prior,observed",
    [
        ("31.4", "31.399999618530273"),
        ("24.08", "24.079999923706055"),
        ("28.72", "28.719999313354492"),
    ],
)
def test_yahoo_binary32_close_keeps_first_record(tmp_path, prior, observed):
    save(tmp_path, prior)
    report = save(tmp_path, observed)
    assert report["updated_dates"] == []
    assert not report.get("price_conflicts")
    assert report["precision_adjustments"][DAY]["ABC"] == {"observed": observed, "applied": prior}
    assert (
        json.loads((tmp_path / f"closing-prices/{DAY}.json").read_text())["prices"][0]["close"]
        == prior
    )


@pytest.mark.parametrize(
    "prior,observed",
    [
        ("31.4", "31.41"),
        ("31.4", "31.399999618530274"),
        ("0.001", "0.001001"),
        ("1000000.01", "1000000"),
        ("1000000.001", "1000000"),
        ("31.40000001", "31.399999618530273"),
    ],
)
def test_genuine_changes_stay_conflicts(tmp_path, prior, observed):
    save(tmp_path, prior)
    assert save(tmp_path, observed)["price_conflicts"][DAY] == ["ABC"]
