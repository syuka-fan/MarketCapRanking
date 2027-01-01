import json
from copy import deepcopy
from dataclasses import replace
from datetime import datetime

import pytest
from test_provisional import intraday_bundle
from test_ticker_ranking import master_row
from test_yahoo import bundle, quote

from marketcap.market_closes import YahooDailyBatch, collect_market_closes
from marketcap.models import DataError
from marketcap.providers.supplements import ETF_COLUMNS
from marketcap.providers.yahoo import YahooProvider, select_universe, validate_listing
from marketcap.provisional import collect_provisional


def fund_bundle(data):
    data["otherlisted"] += (
        "FND|Example Fund Common Shares of Beneficial Interest|A|FND|N|100|N|FND\n"
    )
    data["kis_directories"] = {
        "ams": master_row("FND", "Example", "EXAMPLE FD COM SHS", kind="3").replace("NYS", "AMS")
    }
    data["quotes"].append(
        {
            **data["quotes"][0],
            "symbol": "FND",
            "longName": "Example Funds - Example Fund",
            "exchange": "NYQ",
            "exchangeTimezoneName": "America/New_York",
        }
    )
    return data


def test_repeated_venue_drift_preserves_current_quote_and_raw_capture(tmp_path, settings):
    data = fund_bundle(intraday_bundle())
    provider = YahooProvider(settings, tmp_path)
    provider.captured_universe = data
    row = data["quotes"][-1]
    for i, exchange in enumerate(["ASE", "NYQ", "NYQ", "ASE"]):
        row.update(exchange=exchange, regularMarketPrice=20 + i, sharesOutstanding=100 + i)
        data["captured_at"] = f"2026-09-30T15:0{i}:00+00:00"
        status = collect_provisional(provider, datetime.fromisoformat(data["captured_at"]))
        current = json.loads((tmp_path / "provisional.json").read_text())
        rank = next(r for r in current["rankings"] if r["ticker"] == "FND")
        assert rank["market_cap_usd"] == f"{(20 + i) * (100 + i)}.00"
        assert rank["security_type"] == "CS"
        assert status["coverage"].get("corroborated_exchanges", []) == (
            ["FND"] if exchange == "NYQ" else []
        )
        assert not status["coverage"].get("carried_intraday")
        assert json.loads((tmp_path / "provisional-bundle.json").read_text()) == data


def test_closing_collection_uses_the_same_venue_check(tmp_path, settings, now, monkeypatch):
    data = fund_bundle(bundle())
    original = deepcopy(data)
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(YahooDailyBatch, "fetch", lambda *args: pytest.fail("unexpected history"))
    result = collect_market_closes(provider, bundle=data, now=now)
    assert result["prices_from_regular_quotes"] == 4
    assert data == original
    prices = json.loads((tmp_path / "closing-prices/2026-09-30.json").read_text())["prices"]
    assert next(r for r in prices if r["ticker"] == "FND")["listing"]["exchange"] == "XASE"


@pytest.mark.parametrize(
    "change",
    [
        {"exchange": "NMS"},
        {"longName": "Another Fund"},
        {"currency": "CAD"},
        {"quoteType": "ETF"},
        {"sharesOutstanding": 0},
        {"exchangeTimezoneName": "UTC"},
        {"shares_captured_at": "2026-09-29T22:00:00+00:00"},
        {"corporateActions": [{"meta": {"eventType": "SPLIT"}}]},
    ],
)
def test_exchange_conflict_needs_matching_identity_and_current_shares(settings, change):
    data = fund_bundle(bundle())
    data["quotes"][-1].update(change)
    quotes, listings, coverage = select_universe(data, settings)
    assert "corroborated_exchanges" not in coverage
    with pytest.raises(DataError):
        validate_listing(quotes["FND"], listings["FND"])


@pytest.mark.parametrize(
    "case", ["missing", "wrong_market", "wrong_symbol", "duplicate", "conflict"]
)
def test_missing_or_ambiguous_market_reference_keeps_venue_mismatch(settings, case):
    data = fund_bundle(bundle())
    directories = data["kis_directories"]
    row = directories["ams"]
    if case == "missing":
        directories.clear()
    elif case == "wrong_market":
        directories["ams"] = row.replace("AMS", "NYS")
    elif case == "wrong_symbol":
        directories["ams"] = row.replace("AMSFND", "AMSXYZ")
    elif case == "duplicate":
        directories["ams"] += "\n" + row
    else:
        directories["nys"] = row.replace("AMS", "NYS")
    quotes, listings, _ = select_universe(data, settings)
    with pytest.raises(DataError, match="exchange_mismatch"):
        validate_listing(quotes["FND"], listings["FND"])


@pytest.mark.parametrize(
    "long_name,short_name,valid",
    [
        ("Example Trust III - Beta Index ETF", "Beta Index ET", True),
        ("Beta ETF", "Beta Index ETF", True),
        ("Beta ETF", "Beta Index ET", False),
        ("Another ETF", "Beta Index ETF", False),
        ("Another Fund - Beta Index ETF", "Beta Index ETF", False),
        ("Example Trust III - Beta Index ETF 2X", "Beta Index ETF", False),
    ],
)
def test_etf_names_require_complete_directory_agreement(settings, long_name, short_name, valid):
    data = bundle()
    data["nasdaqlisted"] = data["nasdaqlisted"].replace("Example ETF", "Beta Index ETF")
    data["quotes"].append(quote("ETF", exchange="NMS", longName=long_name, shortName=short_name))
    data["etf_shares"] = {
        "columns": ETF_COLUMNS,
        "totalCount": 1,
        "captured_at": data["captured_at"],
        "data": [{"s": "NASDAQ:ETF", "d": ["ETF", "fund", "etf", 320, "USD", "NASDAQ"]}],
    }
    settings = replace(settings, security_types=("CS", "ETF"))
    for english in ("BETA INDEX ETF", "OTHER ETF"):
        data["kis_directories"] = {
            "nas": master_row("ETF", "Beta", english, kind="3").replace("NYS", "NAS")
        }
        selected, _, coverage = select_universe(data, settings)
        expected = valid and english == "BETA INDEX ETF"
        assert (selected["ETF"]["quoteType"] == "ETF") == expected
        assert coverage.get("corroborated_etfs", []) == (["ETF"] if expected else [])
        assert selected["ETF"]["sharesOutstanding"] == "320"
        assert data["quotes"][-1]["quoteType"] == "EQUITY"
