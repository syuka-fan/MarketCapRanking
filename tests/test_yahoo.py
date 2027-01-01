import json
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from marketcap.models import DataError
from marketcap.pipeline import run
from marketcap.providers.yahoo import (
    BudgetSession,
    RequestBudget,
    YahooProvider,
    listing_rows,
    validate_closed_quote,
)
from marketcap.storage import Store

NASDAQ = (
    (
        "Symbol|Security Name|Market Category|Test Issue|Financial Status|"
        "Round Lot Size|ETF|NextShares\n"
    )
    + """ALPHA|Alpha Inc. - Class A Common Stock|Q|N|N|100|N|N
ALPHB|Alpha Inc. - Class B Common Stock|Q|N|N|100|N|N
ETF|Example ETF|Q|N|N|100|Y|N
ADR|Example American Depositary Shares|Q|N|N|100|N|N
File Creation Time: 0930202622:00|||||||
"""
)
OTHER = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
BETA|Beta Inc. Common Stock|N|BETA|N|100|N|BETA
File Creation Time: 0930202622:00|||||||
"""


def quote(symbol="ALPHA", **changes):
    return {
        "symbol": symbol,
        "longName": "Alpha Inc." if symbol != "BETA" else "Beta Inc.",
        "marketState": "POSTPOST",
        "regularMarketTime": 1790798400,
        "regularMarketPrice": 10,
        "marketCap": 1000,
        "sharesOutstanding": (
            changes.get("marketCap", 1000) / changes.get("regularMarketPrice", 10)
        )
        if changes.get("marketCap", 1000)
        else None,
        "currency": "USD",
        "quoteType": "EQUITY",
        **changes,
    }


def bundle():
    return {
        "trade_date": "2026-09-30",
        "captured_at": "2026-10-01T00:00:00+00:00",
        "nasdaqlisted": NASDAQ,
        "otherlisted": OTHER,
        "quotes": [
            quote(),
            quote("ALPHB", regularMarketPrice=9, marketCap=950),
            quote("BETA", marketCap=2000),
        ],
    }


def test_directories_include_etf_adr_and_map_class_symbols():
    assert set(listing_rows(NASDAQ, True)) == {"ALPHA", "ALPHB", "ETF", "ADR"}
    assert listing_rows(OTHER.replace("BETA", "BRK.B"), False)["BRK-B"]["exchange"] == "XNYS"


def test_only_closed_date_matched_regular_quotes_are_accepted():
    day = date(2026, 9, 30)
    now = datetime(2026, 10, 1, tzinfo=UTC)
    validate_closed_quote(quote(), day, now)
    with pytest.raises(DataError, match="still open"):
        validate_closed_quote(quote(marketState="REGULAR"), day, now)
    with pytest.raises(DataError, match="closing date"):
        validate_closed_quote(quote(regularMarketTime=1790712000), day, now)
    with pytest.raises(DataError, match="shares outstanding"):
        validate_closed_quote(quote(marketCap=None), day, now)


def test_bulk_ticker_caps_are_separate_and_can_be_recovered_without_network(
    tmp_path, settings, now, monkeypatch
):
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: bundle())
    run(provider, settings, tmp_path, now=now)
    snapshot = Store(tmp_path).load(date(2026, 9, 30))
    assert len(snapshot["prices"]) == 3
    assert len(snapshot["rankings"]) == 3
    alpha = next(r for r in snapshot["rankings"] if r["ticker"] == "ALPHA")
    assert alpha["market_cap_usd"] == "1000.00"
    assert snapshot["coverage"]["quoted_eligible"] == 3
    again = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(again, "fetch_bundle", lambda day: pytest.fail("Must reuse the archive"))
    run(again, settings, tmp_path, now=now, refresh=True)


def test_no_fabricated_historical_caps(tmp_path, settings, now, monkeypatch):
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(
        provider, "fetch_bundle", lambda day: pytest.fail("No historical network call")
    )
    status = run(
        provider, settings, tmp_path, now=now, start=date(2026, 9, 29), end=date(2026, 9, 29)
    )
    assert status["state"] == "incomplete"
    assert status["unrecoverable_dates"] == ["2026-09-29"]
    assert Store(tmp_path).dates() == []


def test_request_budget_counts_every_attempt_and_paces_calls(settings, monkeypatch):
    elapsed = [0.0]
    waits = []
    monkeypatch.setattr("marketcap.providers.yahoo.time.monotonic", lambda: elapsed[0])

    def sleep(duration):
        waits.append(duration)
        elapsed[0] += duration

    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", sleep)
    budget = RequestBudget(replace(settings, requests_per_minute=4, max_requests_per_run=2))
    budget.acquire()
    budget.acquire()
    with pytest.raises(DataError, match="budget"):
        budget.acquire()
    assert budget.calls == 2
    assert waits[-1] == 15


def test_live_collection_stops_after_first_page_during_regular_session(
    tmp_path, settings, now, monkeypatch
):
    from marketcap.providers import yahoo

    provider = YahooProvider(settings, tmp_path)
    calls = []
    monkeypatch.setattr(yahoo, "latest_completed", lambda now: date(2026, 9, 30))

    def screen(offset):
        calls.append(offset)
        return {"total": 1000, "quotes": [quote(marketState="REGULAR")]}

    monkeypatch.setattr(provider, "screen", screen)
    with pytest.raises(DataError, match="session is open"):
        provider.fetch_bundle("2026-09-30")
    assert calls == [0]


def test_stale_date_archive_is_rejected(tmp_path, settings):
    (tmp_path / "bundles").mkdir()
    invalid = bundle()
    invalid["trade_date"] = "2026-09-29"
    (tmp_path / "bundles/2026-09-30.json").write_text(json.dumps(invalid))
    with pytest.raises(DataError, match="date mismatch"):
        YahooProvider(settings, tmp_path).tickers("2026-09-30")


def test_429_stops_later_requests_at_the_session_boundary(settings, monkeypatch):
    from types import SimpleNamespace

    from curl_cffi import requests

    sent = []

    def rate_limited(*args, **kwargs):
        sent.append(1)
        return SimpleNamespace(status_code=429)

    monkeypatch.setattr(requests.Session, "request", rate_limited)
    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", lambda seconds: None)
    session = BudgetSession(RequestBudget(settings))
    for _ in range(2):
        with pytest.raises(DataError, match="rate limit"):
            session.get("https://query1.finance.yahoo.com/example")
    assert len(sent) == 1
    assert session.budget.calls == 1


def large_bundle():
    quotes = [
        quote(f"S{i:04}", longName=f"Company {i} Inc.", marketCap=(i + 1) * 10000)
        for i in range(300)
    ] + [quote(), quote("ALPHB"), quote("BETA")]
    header = NASDAQ.splitlines()[0]
    listing = (
        header
        + "\n"
        + "\n".join(
            f"{q['symbol']}|{q['longName']} - Common Stock|Q|N|N|100|N|N"
            for q in quotes
            if q["symbol"] != "BETA"
        )
    )
    return {**bundle(), "quotes": quotes, "nasdaqlisted": listing}


def test_all_pages_become_rankings_with_no_fixed_ticker_or_top_n_limit(
    tmp_path, settings, now, monkeypatch
):
    data = large_bundle()
    settings = replace(settings, minimum_instruments=300)
    provider = YahooProvider(settings, tmp_path)
    offsets = []

    def screen(offset):
        offsets.append(offset)
        return {"total": len(data["quotes"]), "quotes": data["quotes"][offset : offset + 250]}

    monkeypatch.setattr(provider, "screen", screen)
    monkeypatch.setattr(
        provider,
        "_text",
        lambda url: data["nasdaqlisted" if url.endswith("/nasdaqlisted.txt") else "otherlisted"],
    )

    class CaptureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("marketcap.providers.yahoo.datetime", CaptureClock)
    captured = provider.fetch_universe(require_closed=True)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: {**captured, "trade_date": day})
    status = run(provider, settings, tmp_path, now=now)
    assert offsets == [0, 250]
    assert status["ticker_count"] == 303
    assert status["instrument_count"] == 303
    snapshot = Store(tmp_path).load(date(2026, 9, 30))
    assert snapshot["rankings"][0]["ticker"] == "S0299"
    assert {row["ticker"] for row in snapshot["prices"]} == {q["symbol"] for q in data["quotes"]}


def test_small_missing_cap_is_reported_but_mass_missing_data_is_rejected(
    tmp_path, settings, now, monkeypatch
):
    data = large_bundle()
    data["quotes"][0]["sharesOutstanding"] = None
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    run(provider, settings, tmp_path, now=now)
    snapshot = Store(tmp_path).load(date(2026, 9, 30))
    assert len(snapshot["prices"]) == 302
    assert snapshot["coverage"]["excluded_quotes"][0]["ticker"] == "S0000"
    assert snapshot["coverage"]["valid_quote_ratio"] >= 0.98
    for q in data["quotes"][:10]:
        q["sharesOutstanding"] = None
    other = tmp_path / "failed"
    broken = YahooProvider(settings, other)
    monkeypatch.setattr(broken, "fetch_bundle", lambda day: data)
    with pytest.raises(DataError, match="incomplete market coverage"):
        run(broken, settings, other, now=now)
    assert Store(other).dates() == []
    assert (
        len(json.loads((other / "coverage/2026-09-30.json").read_text())["excluded_quotes"]) == 10
    )


def test_intraday_universe_inspection_never_creates_a_daily_snapshot(tmp_path, settings):
    from marketcap.inspection import inspect_universe

    data = large_bundle()
    for q in data["quotes"]:
        q["marketState"] = "REGULAR"
    report = inspect_universe(YahooProvider(settings, tmp_path), data)
    assert report["instrument_count"] == 303
    assert report["rankable_tickers"] == 303
    assert report["is_final_close"] is False
    assert report["market_states"] == {"REGULAR": 303}
    assert report["top_10"][0]["ticker"] == "S0299"
    assert (tmp_path / "inspection/rankings-preview.csv").exists()
    assert Store(tmp_path).dates() == []


def test_duplicate_pagination_does_not_publish_an_incomplete_universe(
    tmp_path, settings, monkeypatch
):
    provider = YahooProvider(replace(settings, max_retries=0), tmp_path)
    monkeypatch.setattr(provider, "screen", lambda offset: {"total": 2, "quotes": [quote()]})
    with pytest.raises(DataError, match="Duplicate Yahoo equity ticker ALPHA at page offset 1"):
        provider.fetch_universe(require_closed=True)


def test_listing_change_retries_from_first_page_without_mixing_batches(
    tmp_path, settings, monkeypatch
):
    provider = YahooProvider(settings, tmp_path)
    responses = iter(
        [
            {"total": 2, "quotes": [quote()]},
            {"total": 3, "quotes": [quote("ALPHB")]},
            {"total": 3, "quotes": [quote(), quote("ALPHB"), quote("BETA")]},
        ]
    )
    offsets = []

    def screen(offset):
        offsets.append(offset)
        return next(responses)

    monkeypatch.setattr(provider, "screen", screen)
    monkeypatch.setattr(provider, "_text", lambda url: "directory")
    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", lambda seconds: None)
    result = provider.fetch_universe(require_closed=True)
    assert offsets == [0, 1, 0]
    assert [q["symbol"] for q in result["quotes"]] == ["ALPHA", "ALPHB", "BETA"]


def test_intraday_small_total_change_still_requires_exact_final_size_and_unique_tickers(
    tmp_path, settings, monkeypatch
):
    provider = YahooProvider(replace(settings, max_retries=0), tmp_path)
    pages = {
        0: {"total": 2, "quotes": [quote()]},
        1: {"total": 3, "quotes": [quote("ALPHB"), quote("BETA")]},
    }
    monkeypatch.setattr(provider, "screen", lambda offset: pages[offset])
    monkeypatch.setattr(provider, "_text", lambda url: "directory")
    result = provider.fetch_universe()
    assert result["reported_totals"] == [2, 3]
    assert len(result["quotes"]) == result["reported_total"] == 3
    pages[1]["quotes"][0] = quote()
    with pytest.raises(DataError, match="Duplicate Yahoo equity ticker ALPHA at page offset 1"):
        provider.fetch_universe()


@pytest.mark.parametrize("recovers", [True, False])
def test_duplicate_stops_page_scan_and_retries_only_affected_screener(
    tmp_path, settings, monkeypatch, recovers
):
    provider = YahooProvider(replace(settings, max_retries=1), tmp_path)
    calls = []

    def screen(offset, size=250, *, etf, exchange=None):
        assert etf
        calls.append((exchange, offset))
        if size == 1:
            return {"total": 3, "quotes": [quote("ONE")]}
        if exchange is None:
            return {"total": 3, "quotes": [quote("DUP")]}
        if exchange == "NMS":
            return {"total": 1, "quotes": [quote("ONE", exchange=exchange)]}
        if exchange == "NYQ":
            ticker = "THREE" if recovers and offset and calls.count((exchange, 0)) == 2 else "TWO"
            return {"total": 2, "quotes": [quote(ticker, exchange=exchange)]}
        return {"total": 0, "quotes": []}

    monkeypatch.setattr(provider, "screen", screen)
    monkeypatch.setattr(provider, "_text", lambda url: "directory")
    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", lambda seconds: None)
    if recovers:
        result = provider._stable_universe(require_closed=True, etf=True)
        assert [row["symbol"] for row in result["quotes"]] == ["ONE", "TWO", "THREE"]
        assert result["exchange_totals"]["NYQ"] == 2
    else:
        with pytest.raises(DataError, match="Duplicate Yahoo ETF ticker TWO"):
            provider._stable_universe(require_closed=True, etf=True)
    assert calls.count(("NMS", 0)) == 1
    assert calls.count(("NYQ", 0)) == 2


@pytest.mark.parametrize("invalid", ["global_count", "exchange", "cross_duplicate"])
def test_rejects_inconsistent_equity_exchange_partitions(tmp_path, settings, monkeypatch, invalid):
    provider = YahooProvider(replace(settings, max_retries=1), tmp_path)

    def screen(offset, size=250, *, exchange=None, etf=False):
        assert not etf
        if size == 1:
            return {"total": 3, "quotes": [quote()]}
        if exchange is None:
            return {"total": 2, "quotes": [quote()]}
        if exchange in {"NMS", "NYQ"}:
            ticker = "DUP" if invalid == "cross_duplicate" else exchange
            reported = "NYQ" if invalid == "exchange" else exchange
            return {"total": 1, "quotes": [quote(ticker, exchange=reported)]}
        return {"total": 0, "quotes": []}

    monkeypatch.setattr(provider, "screen", screen)
    with pytest.raises(
        DataError,
        match={
            "global_count": "do not match",
            "exchange": "unexpected exchange",
            "cross_duplicate": "across completed exchanges",
        }[invalid],
    ):
        provider._stable_universe(require_closed=True)


def test_partition_exchange_mismatch_retries_and_records_original_row(
    tmp_path, settings, monkeypatch
):
    provider = YahooProvider(replace(settings, max_retries=1), tmp_path)
    exchanges = iter(["PNK", "NGM"])
    calls = []

    def screen(offset, size=250, *, exchange):
        calls.append((exchange, offset, size))
        return {"total": 1, "quotes": [quote("ENGY", exchange=next(exchanges))]}

    monkeypatch.setattr(provider, "screen", screen)
    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", lambda seconds: None)
    result = provider._retry_pages(True, False, "NGM")
    assert calls == [("NGM", 0, 250), ("NGM", 0, 200)]
    assert result["quotes"][0]["exchange"] == "NGM"
    issue = provider.screener_issues[0]
    assert issue["expected_exchange"] == "NGM"
    assert issue["row"]["exchange"] == "PNK"
    assert issue["row"]["symbol"] == "ENGY"


@pytest.mark.parametrize("reverse_overlaps", [False, True])
def test_restart_overlapping_pages_without_mixing_scans(
    tmp_path, settings, monkeypatch, reverse_overlaps
):
    provider = YahooProvider(replace(settings, max_retries=3), tmp_path)
    calls = []

    def screen(query, *, sortField, sortAsc, size, offset, session):
        assert sortField == "ticker"
        calls.append((sortAsc, size, offset))
        overlap = size == 250 and (sortAsc or reverse_overlaps)
        ticker = "OLD" if overlap else ("BETA", "ALPHA")[offset if not sortAsc else 1 - offset]
        return {"total": 2, "quotes": [quote(ticker)]}

    monkeypatch.setattr("marketcap.providers.yahoo.yf.screen", screen)
    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", lambda seconds: None)
    monkeypatch.setattr(provider, "_text", lambda url: "directory")
    result = provider.fetch_universe(require_closed=True)
    assert sorted(q["symbol"] for q in result["quotes"]) == ["ALPHA", "BETA"]
    scans = [(True, 250), (False, 250)]
    if reverse_overlaps:
        scans.append((True, 200))
    assert calls == [(asc, size, i) for asc, size in scans for i in (0, 1)]
    assert len(provider.screener_issues) == len(scans) - 1


def test_repeated_short_scan_uses_only_complete_partitions(tmp_path, settings, monkeypatch):
    provider = YahooProvider(replace(settings, max_retries=1, exchanges=("XNYS",)), tmp_path)
    calls = []

    def screen(offset, exchange=None, **options):
        calls.append((offset, exchange))
        if exchange:
            return {"total": 1, "quotes": [quote("BETA", exchange="NYQ")]}
        if options.get("size") == 1:
            return {"total": 1}
        return {"total": 2, "quotes": [quote()] if offset == 0 else []}

    monkeypatch.setattr(provider, "screen", screen)
    monkeypatch.setattr(provider, "_text", lambda url: "directory")
    monkeypatch.setattr("marketcap.providers.yahoo.time.sleep", lambda seconds: None)
    result = provider.fetch_universe(require_closed=True)
    assert calls == [(0, None), (1, None)] * 2 + [(0, "NYQ"), (0, None)]
    assert [q["symbol"] for q in result["quotes"]] == ["BETA"]


def test_same_day_retry_cannot_lose_confirmed_tickers(tmp_path, settings, now, monkeypatch):
    settings = replace(settings, minimum_closing_quote_coverage=0.6)
    original = bundle()
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: original)
    run(provider, settings, tmp_path, now=now)
    day = date.fromisoformat(original["trade_date"])
    store = Store(tmp_path)
    before = store.load(day)
    retry = bundle()
    retry["quotes"][0]["sharesOutstanding"] = None
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: retry)
    report = run(provider, settings, tmp_path, now=now)
    assert report["state"] == "unchanged"
    assert str(day) in report["preserved_refreshes"]
    assert store.load(day) == before
    assert json.loads((tmp_path / f"bundles/{day}.json").read_bytes()) == original
    assert json.loads((tmp_path / f"coverage/{day}.json").read_bytes()) == before["coverage"]
