import csv
import json
from datetime import UTC, date, datetime

import pytest
from test_yahoo import bundle, quote

from marketcap.calendar import sessions
from marketcap.export import export_site
from marketcap.market_closes import (
    YahooDailyBatch,
    collect_market_closes,
    normalize_batch,
    recent_closes,
)
from marketcap.models import DataError
from marketcap.pipeline import run
from marketcap.providers.yahoo import YahooProvider
from marketcap.storage import Store


def history(tickers, days, close=10):
    return {
        "result": [
            {
                "symbol": ticker,
                "response": [
                    {
                        "meta": {
                            "symbol": ticker,
                            "currency": "USD",
                            "exchangeTimezoneName": "America/New_York",
                            "exchangeName": "NYQ" if ticker == "BETA" else "NMS",
                            "instrumentType": "EQUITY",
                            "dataGranularity": "1d",
                        },
                        "timestamp": [
                            int(datetime.combine(day, datetime.min.time(), UTC).timestamp())
                            + 15 * 3600
                            for day in days
                        ],
                        "indicators": {"quote": [{"close": [close] * len(days)}]},
                    }
                ],
            }
            for ticker in tickers
        ]
    }


def test_history_excludes_unfinished_sessions_and_never_fills_missing_prices():
    days = [date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1)]
    payload = history(["AAPL"], days)
    payload["result"][0]["response"][0]["indicators"]["quote"][0]["close"][0] = None
    values, errors = normalize_batch(payload, ["AAPL", "MISSING"], days[:2])
    assert values == {"AAPL": {"2026-09-30": "10"}}
    assert errors == {"MISSING": "No daily history returned"}


def test_dated_previous_close_ignores_intraday_afterhours_and_missing_shares():
    data = bundle()
    data["captured_at"] = "2026-10-01T15:00:00+00:00"
    data["quotes"] = [
        quote(
            marketState="REGULAR",
            regularMarketTime=1790865000,
            regularMarketPrice=999,
            postMarketPrice=888,
            regularMarketPreviousClose=12,
            sharesOutstanding=None,
        )
    ]
    candidates = {}
    assert recent_closes(data, date(2026, 9, 30), candidates=candidates) == {}
    assert candidates["ALPHA"]["close"] == "12"
    data["quotes"][0]["regularMarketTime"] = 1790629200  # Older session, not September 30.
    assert recent_closes(data, date(2026, 9, 30)) == {}
    data["captured_at"] = "2026-09-30T15:00:00+00:00"
    assert recent_closes(data, date(2026, 9, 30)) == {}


def test_backfill_all_directory_tickers_without_fabricating_caps(
    tmp_path, settings, now, monkeypatch
):
    provider = YahooProvider(settings, tmp_path)
    data = bundle()
    data["quotes"] = []  # Prices must include directory members with no current cap/quote.
    days = list(sessions(date(2026, 9, 17), date(2026, 9, 30)))
    calls = []

    def fetch(self, tickers, start, end):
        calls.append((tickers, start, end))
        return history(tickers, days + [date(2026, 10, 1)])

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    report = collect_market_closes(provider, start=days[0], now=now, bundle=data)
    assert len(report["trade_dates"]) == 10
    assert set(calls[0][0]) == {"ALPHA", "ALPHB", "BETA"}
    assert report["counts_by_date"] == {str(day): 3 for day in days}
    assert Store(tmp_path).dates() == []
    assert not (tmp_path / "closing-prices/2026-10-01.json").exists()
    export_site(tmp_path, tmp_path / "site")
    index = json.loads((tmp_path / "site/index.json").read_text())
    assert index["closed_dates"] == index["axis_dates"] == []
    assert index["price_dates"] == [str(day) for day in days]
    with (tmp_path / "site/close-history.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 30
    assert set(rows[0]) >= {"company_name", "ticker", "close", "trade_date"}


def test_daily_rereads_only_last_session_and_preserves_old_dates(
    tmp_path, settings, now, monkeypatch
):
    provider = YahooProvider(settings, tmp_path)
    data = bundle()
    data["quotes"] = []
    value = [10]
    calls = []

    def fetch(self, tickers, start, end):
        calls.append((start, end))
        return history(tickers, list(sessions(start, end)), close=value[0])

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    collect_market_closes(provider, start=date(2026, 9, 29), now=now, bundle=data)
    older = (tmp_path / "closing-prices/2026-09-29.json").read_bytes()
    value[0] = 12
    result = collect_market_closes(provider, now=now, bundle=data)
    assert calls[-1] == (date(2026, 9, 30), date(2026, 9, 30))
    assert (tmp_path / "closing-prices/2026-09-29.json").read_bytes() == older
    assert (
        json.loads((tmp_path / "closing-prices/2026-09-30.json").read_text())["prices"][0]["close"]
        == "10"
    )
    assert result["price_conflicts"]["2026-09-30"] == ["ALPHA", "ALPHB", "BETA"]
    calls_before = len(calls)
    collect_market_closes(provider, now=now, bundle=data)
    assert len(calls) == calls_before + 1  # No network skip for an already saved date.


def test_daily_closed_quote_fast_path_requires_no_history_or_shares(
    tmp_path, settings, now, monkeypatch
):
    provider = YahooProvider(settings, tmp_path)
    data = bundle()
    for row in data["quotes"]:
        row["sharesOutstanding"] = None
    monkeypatch.setattr(YahooDailyBatch, "fetch", lambda *args: pytest.fail("Unneeded history"))
    report = collect_market_closes(provider, bundle=data, now=now)
    assert report["prices_from_regular_quotes"] == 3
    assert report["counts_by_date"] == {"2026-09-30": 3}


def test_failure_keeps_prices_and_explicit_resume_reuses_saved_batches(
    tmp_path, settings, now, monkeypatch
):
    provider = YahooProvider(settings, tmp_path)
    data = bundle()
    data["quotes"] = []
    monkeypatch.setattr(YahooDailyBatch, "fetch", lambda self, ts, start, end: history(ts, [end]))
    collect_market_closes(provider, start=date(2026, 9, 29), now=now, bundle=data)
    path = tmp_path / "closing-prices/2026-09-30.json"
    before = path.read_bytes()

    def fail(*args):
        raise DataError("Rate limit")

    monkeypatch.setattr(YahooDailyBatch, "fetch", fail)
    with pytest.raises(DataError, match="Rate limit"):
        collect_market_closes(provider, now=now, bundle=data)
    assert path.read_bytes() == before
    report = collect_market_closes(
        provider, start=date(2026, 9, 29), now=now, bundle=data, resume=True
    )
    assert report["state"] == "partial"  # September 29 is absent, never forward-filled.
    assert report["missing_by_date"]["2026-09-29"] == ["ALPHA", "ALPHB", "BETA"]


def test_daily_rank_refresh_quarantines_price_conflict(tmp_path, settings, now, monkeypatch):
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: bundle())
    run(provider, settings, tmp_path, now=now)
    data = bundle()
    data["quotes"][0]["regularMarketPrice"] = 11
    fresh = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(fresh, "fetch_bundle", lambda day: data)
    with pytest.raises(DataError, match="price conflict"):
        run(fresh, settings, tmp_path, now=now)
    row = next(
        row for row in Store(tmp_path).load(date(2026, 9, 30))["prices"] if row["ticker"] == "ALPHA"
    )
    assert row["close"] == "10"
    assert len(list((tmp_path / "snapshots/2026-09-30/revisions").iterdir())) == 1


def test_future_request_rejected_before_network(tmp_path, settings, now, monkeypatch):
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_universe", lambda: pytest.fail("Future query"))
    with pytest.raises(DataError, match="completed"):
        collect_market_closes(provider, end=date(2026, 10, 1), now=now)


def closing_evidence(data):
    return {
        "trade_date": "2026-09-30",
        "universe_captured_at": data["captured_at"],
        "verified_at": "2026-10-01T00:10:00+00:00",
        "prices": [
            {
                "ticker": "ALPHA",
                "trade_date": "2026-09-30",
                "currency": "USD",
                "source": "yahoo",
                "close": "12",
                "price_basis": "yahoo_daily_close_split_adjusted_not_dividend_adjusted",
            }
        ],
    }


@pytest.mark.parametrize("timestamp", [1790712000, 1790799300])
def test_dated_daily_close_pairs_with_same_closing_share_capture(
    tmp_path, settings, now, monkeypatch, timestamp
):
    data = bundle()
    data["quotes"][0]["regularMarketTime"] = timestamp
    data["closing_prices"] = closing_evidence(data)
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    run(provider, settings, tmp_path, now=now)
    snapshot = Store(tmp_path).load(date(2026, 9, 30))
    row = next(row for row in snapshot["rankings"] if row["ticker"] == "ALPHA")
    assert row["market_cap_usd"] == "1200.00"
    assert provider.close("ALPHA", "2026-09-30")["regular_market_time"] == timestamp
    assert provider.close("ALPHA", "2026-09-30")["close"] == "12"
    # The immutable archive retains evidence and can be replayed without live shares.
    archived = json.loads((tmp_path / "bundles/2026-09-30.json").read_text())
    assert archived["closing_prices"] == data["closing_prices"]
    replay = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(replay, "fetch_bundle", lambda day: pytest.fail("Historical network call"))
    assert run(replay, settings, tmp_path, now=now, refresh=True)["state"] == "unchanged"


@pytest.mark.parametrize(
    "change",
    [
        {"trade_date": "2026-09-29"},
        {"universe_captured_at": "2026-10-01T01:00:00+00:00"},
        {"verified_at": "2026-10-01T15:00:00+00:00"},
    ],
)
def test_daily_price_evidence_cannot_reconstruct_old_caps(
    tmp_path, settings, now, monkeypatch, change
):
    data = bundle()
    data["closing_prices"] = {**closing_evidence(data), **change}
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    with pytest.raises(DataError, match="closing share capture"):
        run(provider, settings, tmp_path, now=now)
    assert Store(tmp_path).dates() == []


def test_partial_closing_coverage_keeps_missing_dates_and_complete_universe_checks(
    tmp_path, settings, now, monkeypatch
):
    from dataclasses import replace

    from test_yahoo import large_bundle

    settings = replace(settings, minimum_closing_quote_coverage=0.9)
    data = large_bundle()
    for quote_row in data["quotes"][:20]:
        quote_row["regularMarketTime"] = 1790712000
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    run(provider, settings, tmp_path, now=now)
    snapshot = Store(tmp_path).load(date(2026, 9, 30))
    assert len(snapshot["rankings"]) == 283
    assert snapshot["coverage"]["is_partial"] is True
    assert len(snapshot["coverage"]["excluded_quotes"]) == 20
    for quote_row in data["quotes"][:40]:
        quote_row["regularMarketTime"] = 1790712000
    with pytest.raises(DataError, match="incomplete market coverage"):
        run(provider, settings, tmp_path, now=now)
    assert Store(tmp_path).load(date(2026, 9, 30)) == snapshot
    report = json.loads((tmp_path / "coverage/2026-09-30.json").read_text())["checks"]
    assert report["quoted"]["shortfall"] == 0
    assert report["validated closes"]["shortfall"] == 10
    data["quotes"] = large_bundle()["quotes"][20:]
    with pytest.raises(DataError, match="incomplete market coverage"):
        run(provider, settings, tmp_path, now=now)

    report = json.loads((tmp_path / "coverage/2026-09-30.json").read_text())["checks"]
    assert report["quoted"]["shortfall"] == 14
    assert report["validated closes"]["shortfall"] == 0

    published = tmp_path / "site"
    export_site(tmp_path, published)
    index = json.loads((published / "index.json").read_text())
    assert index["status"]["state"] == "error"
    assert index["dates"][-1] == snapshot["trade_date"]
    with (published / "latest-rankings.csv").open() as rankings:
        assert [r["ticker"] for r in csv.DictReader(rankings)] == [
            r["ticker"] for r in snapshot["rankings"]
        ]


@pytest.mark.parametrize("invalid", [None, "exchange", "share_date", "price_date", "missing_price"])
def test_missing_screener_ticker_requires_matching_price_and_shares(
    tmp_path, settings, now, monkeypatch, invalid
):
    from marketcap.providers.supplements import STOCK_COLUMNS

    data = bundle()
    data["quotes"] = data["quotes"][1:]
    data["closing_prices"] = closing_evidence(data)
    exchange = "NYSE" if invalid == "exchange" else "NASDAQ"
    data["stock_shares"] = {
        "columns": STOCK_COLUMNS,
        "totalCount": 1,
        "data": [
            {"s": f"{exchange}:ALPHA", "d": ["ALPHA", "stock", "common", 100, "USD", exchange]}
        ],
        "captured_at": "2026-09-29T21:00:00+00:00"
        if invalid == "share_date"
        else data["captured_at"],
    }
    if invalid == "price_date":
        data["closing_prices"]["prices"][0]["trade_date"] = "2026-09-29"
    if invalid == "missing_price":
        data["closing_prices"]["prices"] = []
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    if invalid:
        with pytest.raises(DataError, match="incomplete market coverage"):
            run(provider, settings, tmp_path, now=now)
        assert not Store(tmp_path).dates()
    else:
        run(provider, settings, tmp_path, now=now)
        snapshot = Store(tmp_path).load(date(2026, 9, 30))
        assert snapshot["coverage"]["supplemented_tickers"] == ["ALPHA"]
        assert snapshot["coverage"]["screener_quoted_eligible"] == 2
        row = next(r for r in snapshot["rankings"] if r["ticker"] == "ALPHA")
        assert (row["market_cap_usd"], row["shares_source"]) == ("1200.00", "TradingView")


@pytest.mark.parametrize("provisional", [True, False])
def test_cli_intraday_always_saves_previous_close_before_optional_live_quotes(
    tmp_path, settings, monkeypatch, provisional
):
    import sys
    from dataclasses import asdict

    from marketcap import cli, market_closes, pipeline
    from marketcap import provisional as provisional_module

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 1, 15, tzinfo=UTC)

    for module in (cli, market_closes, pipeline, provisional_module):
        monkeypatch.setattr(module, "datetime", Clock)
    data = bundle()
    data["captured_at"] = "2026-10-01T15:00:00+00:00"
    for row in data["quotes"]:
        row.update(
            marketState="REGULAR",
            regularMarketTime=1790865000,
            regularMarketPreviousClose=10,
            regularMarketPrice=11,
        )
    calls = []

    def fetch(self):
        calls.append(1)
        return data

    monkeypatch.setattr(YahooProvider, "fetch_universe", fetch)
    monkeypatch.setattr(YahooDailyBatch, "fetch", lambda *args: pytest.fail("Unexpected history"))
    configuration = tmp_path / "settings.json"
    configuration.write_text(json.dumps(asdict(settings)))
    argv = ["marketcap", "collect", "--data-dir", str(tmp_path), "--settings", str(configuration)]
    if provisional:
        argv.append("--allow-provisional")
    monkeypatch.setattr(sys, "argv", argv)
    assert cli.main() == 0
    prices = json.loads((tmp_path / "closing-prices/2026-09-30.json").read_text())["prices"]
    assert prices == []
    proof = next((tmp_path / "price-evidence/2026-09-30/observations").glob("*.json"))
    assert {r["close"] for r in json.loads(proof.read_text())["quotes"].values()} == {"10"}
    assert Store(tmp_path).dates() == []  # Current shares never enter historical caps.
    assert calls == [1]  # The current capture is shared, not fetched a second time.
    if provisional:
        live = json.loads((tmp_path / "provisional.json").read_text())
        assert live["trade_date"] == "2026-10-01"
        assert {row["close"] for row in live["prices"]} == {"11"}
    else:
        assert not (tmp_path / "provisional.json").exists()
    assert (
        json.loads((tmp_path / "status.json").read_text())["closing_prices"]["state"] == "partial"
    )


def test_partial_session_retries_only_unverified_and_holds_until_recovery(
    tmp_path, settings, now, monkeypatch
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("marketcap.market_closes.datetime", Clock)
    yesterday = date(2026, 9, 29)
    prior = bundle()
    prior.update(trade_date=str(yesterday), captured_at="2026-09-29T23:00:00+00:00")
    for q in prior["quotes"]:
        q["regularMarketTime"] -= 86400
    (tmp_path / "bundles").mkdir()
    (tmp_path / "bundles" / f"{yesterday}.json").write_text(json.dumps(prior))
    first = YahooProvider(settings, tmp_path)
    run(first, settings, tmp_path, now=now, start=yesterday, end=yesterday)

    data = bundle()
    for q in data["quotes"]:
        q["regularMarketTime"] += 85
    calls = []

    def fetch(self, tickers, start, end):
        calls.append(tickers)
        payload = history(tickers, [end])
        if len(calls) == 1:
            for row in payload["result"]:
                if row["symbol"] == "ALPHA":
                    row["response"][0]["indicators"]["quote"][0]["close"] = [None]
        return payload

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    monkeypatch.setattr(YahooDailyBatch, "fetch_day", lambda self, t, day: {"result": []})
    for expected in ["held", "ok"]:
        provider = YahooProvider(settings, tmp_path)
        collect_market_closes(provider, now=now, bundle=data)
        monkeypatch.setattr(
            provider,
            "fetch_bundle",
            lambda day, p=provider: {**data, "closing_prices": p.captured_closes},
        )
        status = run(provider, settings, tmp_path, now=now)
        assert status["state"] == expected
        if expected == "held":
            assert Store(tmp_path).dates() == [yesterday]
            assert status["continuity"]["missing"] == {"ALPHA": "late_quote"}
            coverage = json.loads((tmp_path / "coverage/2026-09-30.json").read_text())
            assert coverage["history_errors"]["ALPHA"] == "Target date has null close"
            export_site(tmp_path, tmp_path / "site")
            index = json.loads((tmp_path / "site/index.json").read_text())
            assert index["dates"][-1] == str(yesterday)
            assert index["status"]["held_date"] == "2026-09-30"
    assert calls[1:] == [["ALPHA"]]
    assert len(Store(tmp_path).load(date(2026, 9, 30))["rankings"]) == 3


def test_daily_history_diagnostics_follow_each_ticker_and_date():
    from marketcap.daily_history import ABSENT_DAY, BAD_METADATA, NO_HISTORY, NULL_CLOSE

    days = [date(2026, 9, d) for d in (28, 29, 30)]
    payload = history(["ALPHA", "BETA"], days[:2])
    payload["result"][0]["response"][0]["indicators"]["quote"][0]["close"][1] = None
    payload["result"][1]["response"][0]["meta"] = None
    issues = {}
    prices, errors = normalize_batch(payload, ["ALPHA", "BETA", "ALPHB"], days, issues)
    assert prices == {"ALPHA": {str(days[0]): "10"}}
    assert errors == {"BETA": BAD_METADATA, "ALPHB": NO_HISTORY}
    assert issues[str(days[1])]["ALPHA"] == NULL_CLOSE
    assert issues[str(days[2])]["ALPHA"] == ABSENT_DAY
    assert issues[str(days[0])] == errors


@pytest.mark.parametrize("wrong_type", [False, True])
def test_dated_chart_prioritizes_previous_rank_and_respects_budget(
    tmp_path, settings, now, monkeypatch, wrong_type
):
    from types import SimpleNamespace

    data = bundle()
    for q in data["quotes"]:
        q["regularMarketTime"] += 85
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(Store, "dates", lambda self: [date(2026, 9, 29)])
    monkeypatch.setattr(
        Store,
        "load",
        lambda *args: {"rankings": [{"ticker": "BETA", "rank": 1}, {"ticker": "ALPHA", "rank": 2}]},
    )
    monkeypatch.setattr(YahooDailyBatch, "fetch", lambda *args: {"result": []})
    provider.budget.limit = 1
    provider.budget.network_retries = 0
    calls = []

    def get(url, params):
        provider.budget.acquire()
        calls.append(url.split("/")[-1])
        assert params == {
            "period1": 1790740800,
            "period2": 1790827200,
            "includePrePost": "false",
            "interval": "1d",
        }
        rows = history(["BETA"], [date(2026, 9, 30)], close=123)["result"][0]["response"]
        rows[0]["indicators"]["adjclose"] = [{"adjclose": [98]}]
        if wrong_type:
            rows[0]["meta"]["instrumentType"] = "ETF"
        return SimpleNamespace(status_code=200, json=lambda: {"chart": {"result": rows}})

    monkeypatch.setattr(provider.session, "get", get)
    report = collect_market_closes(provider, now=now, bundle=data)
    assert calls == ["BETA"]
    assert report["dated_chart"] == {
        "BETA": "instrument_type_mismatch" if wrong_type else "recovered"
    }
    assert report["api_requests"] == 1
    prices = json.loads((tmp_path / "closing-prices/2026-09-30.json").read_text())["prices"]
    assert [row["close"] for row in prices] == ([] if wrong_type else ["123"])


def test_batch_rejects_etf_bar_for_common_stock(tmp_path, settings, now, monkeypatch):

    data = bundle()
    for row in data["quotes"]:
        row["regularMarketTime"] += 85

    def wrong_type(self, tickers, start, end):
        bars = history(tickers, [end], 777)
        for item in bars["result"]:
            item["response"][0]["meta"]["instrumentType"] = "ETF"
        return bars

    monkeypatch.setattr(YahooDailyBatch, "fetch", wrong_type)
    report = collect_market_closes(YahooProvider(settings, tmp_path), now=now, bundle=data)
    assert report["counts_by_date"] == {"2026-09-30": 0}
    assert list(report["failed_tickers"].values()) == ["instrument_type_mismatch"] * 3


def test_retry_after_chart_http_failure_advances_and_reuses_prices(
    tmp_path, settings, now, monkeypatch
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("marketcap.market_closes.datetime", Clock)
    data = bundle()
    for row in data["quotes"]:
        row["regularMarketTime"] += 85
    monkeypatch.setattr(Store, "dates", lambda self: [date(2026, 9, 29)])
    monkeypatch.setattr(
        Store,
        "load",
        lambda *args: {"rankings": [{"ticker": "BETA", "rank": 1}, {"ticker": "ALPHA", "rank": 2}]},
    )
    batches = []

    def fetch(self, tickers, start, end):
        batches.append(tickers)
        return history([t for t in tickers if t == "ALPHB"], [end])

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    calls = []

    def chart(self, ticker, day):
        self.provider.budget.acquire()
        calls.append(ticker)
        if ticker == "BETA":
            raise DataError("Yahoo dated chart returned HTTP 503")
        return {"result": history([ticker], [day])["result"][0]["response"]}

    monkeypatch.setattr(YahooDailyBatch, "fetch_day", chart)
    for attempt in range(3):
        provider = YahooProvider(settings, tmp_path)
        provider.budget.limit = 1
        provider.budget.network_retries = 0
        if attempt == 1:
            report = collect_market_closes(provider, now=now, bundle=data)
            assert report["dated_chart"] == {"ALPHA": "recovered"}
        else:
            with pytest.raises(DataError, match="503"):
                collect_market_closes(provider, now=now, bundle=data)
            report = json.loads((tmp_path / "close-status.json").read_text())
            assert report["dated_chart"]["BETA"].endswith("503")
    assert calls == ["BETA", "ALPHA", "BETA"]
    assert batches[1:] == [["BETA", "ALPHA"], ["BETA"]]
    assert report["dated_chart"]["ALPHA"] == "reused"
    assert report["chart_repeat_attempts"] == 1


def test_legacy_retry_requires_matching_raw_evidence(tmp_path, now):
    from marketcap.market_closes import PRICE_BASIS, reuse_verified_prices

    day = date(2026, 9, 30)
    tickers = ["VALID", "WRONG", "MISSING"]
    bars = history(tickers[:2], [day], 777)
    bars["result"][1]["response"][0]["meta"]["instrumentType"] = "ETF"
    (tmp_path / ("a" * 24 + ".json")).write_text(
        json.dumps({"fetched_at": now.isoformat(), "tickers": tickers[:2], "payload": bars})
    )
    path = tmp_path / "verified-for-retry.json"
    path.write_text(
        json.dumps(
            {
                "verified_at": now.isoformat(),
                "trade_date": str(day),
                "universe_captured_at": now.isoformat(),
                "prices": [
                    dict(
                        ticker=t,
                        close="777",
                        currency="USD",
                        source="yahoo",
                        trade_date=str(day),
                        price_basis=PRICE_BASIS,
                    )
                    for t in tickers
                ],
            }
        )
    )
    prices = {}
    reuse_verified_prices(path, day, now, dict.fromkeys(tickers, "EQUITY"), prices, {})
    assert list(prices) == ["VALID"]
    assert prices["VALID"]["instrument_type"] == "EQUITY"


def test_cli_reports_both_below_minimum_coverage_and_hold(tmp_path, settings, now, monkeypatch):
    import sys
    from dataclasses import asdict

    from marketcap import cli

    previous = date(2026, 9, 29)
    prior = bundle()
    prior.update(trade_date=str(previous), captured_at="2026-09-29T23:00:00+00:00")
    for row in prior["quotes"]:
        row["regularMarketTime"] -= 86400
    (tmp_path / "bundles").mkdir()
    (tmp_path / "bundles" / f"{previous}.json").write_text(json.dumps(prior))
    run(
        YahooProvider(settings, tmp_path), settings, tmp_path, now=now, start=previous, end=previous
    )
    day = "2026-09-30"
    candidate = bundle()
    candidate["quotes"] = candidate["quotes"][:1]
    (tmp_path / "bundles" / f"{day}.json").write_text(json.dumps(candidate))
    cfg = tmp_path / "settings.json"
    cfg.write_text(json.dumps(asdict(settings)))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "marketcap",
            "collect",
            "--from",
            day,
            "--to",
            day,
            "--refresh",
            "--data-dir",
            str(tmp_path),
            "--settings",
            str(cfg),
        ],
    )
    assert cli.main() == 1
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["state"] == "held"
    assert status["collection_failures"][day] == {"quoted": 2, "validated closes": 2}
    assert Store(tmp_path).dates() == [previous]


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("symbol", "WRONG", "symbol_mismatch"),
        ("currency", "KRW", "currency_mismatch"),
        ("instrumentType", "ETF", "instrument_type_mismatch"),
        ("exchangeName", "PNK", "exchange_mismatch"),
        ("exchangeTimezoneName", "Europe/London", "timezone_mismatch"),
    ],
)
def test_misidentified_daily_history_is_quarantined(field, value, reason):
    day = date(2026, 9, 30)
    payload = history(["ALPHA"], [day])
    payload["result"][0]["response"][0]["meta"][field] = value
    values, errors = normalize_batch(
        payload,
        ["ALPHA"],
        [day],
        expected_types={"ALPHA": "EQUITY"},
        listings={"ALPHA": {"exchange": "XNAS"}},
    )
    assert not values
    assert errors == {"ALPHA": reason}


def test_spark_uses_one_day_range_for_latest_closed_session(tmp_path, settings, now, monkeypatch):
    from types import SimpleNamespace

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("marketcap.market_closes.datetime", Clock)
    provider = YahooProvider(settings, tmp_path)
    ranges = []

    def get(url, params):
        ranges.append(params["range"])
        return SimpleNamespace(status_code=200, json=lambda: {"spark": {"result": []}})

    monkeypatch.setattr(provider.session, "get", get)
    history_client = YahooDailyBatch(provider)
    day = date(2026, 9, 30)
    history_client.fetch(["ALPHA"], day, day)
    history_client.fetch(["ALPHA"], date(2026, 9, 29), day)
    assert ranges == ["1d", "1mo"]


@pytest.mark.parametrize("matched", [True, False])
def test_conflicting_batch_checks_independent_chart_metadata(
    tmp_path, settings, now, monkeypatch, matched
):
    data = bundle()
    data["quotes"][0].update(exchange="NMS", regularMarketTime=1790799300)
    monkeypatch.setattr(Store, "dates", lambda self: [date(2026, 9, 29)])
    monkeypatch.setattr(Store, "load", lambda *args: {"rankings": [{"ticker": "ALPHA", "rank": 1}]})

    def fetch(self, tickers, start, end):
        bars = history(tickers, [end], 777)
        bars["result"][0]["response"][0]["meta"]["instrumentType"] = "ETF"
        return bars

    def chart(self, ticker, day):
        assert ticker == "ALPHA"
        row = history([ticker], [day], 12)["result"][0]["response"][0]
        if not matched:
            row["meta"]["exchangeName"] = "NYQ"
        return {"result": [row]}

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    monkeypatch.setattr(YahooDailyBatch, "fetch_day", chart)
    result = collect_market_closes(YahooProvider(settings, tmp_path), now=now, bundle=data)
    day = data["trade_date"]
    assert result["missing_reasons"][day] == ({} if matched else {"exchange_mismatch": 1})
    rows = json.loads((tmp_path / "closing-prices" / f"{day}.json").read_text())["prices"]
    assert [r["close"] for r in rows if r["ticker"] == "ALPHA"] == (["12"] if matched else [])
