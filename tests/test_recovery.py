import csv
import json
from datetime import date, datetime

import pytest
from test_market_closes import closing_evidence, history
from test_yahoo import bundle, large_bundle

from marketcap.export import export_site
from marketcap.market_closes import YahooDailyBatch, collect_market_closes
from marketcap.models import DataError
from marketcap.pipeline import run
from marketcap.providers.supplements import ETF_COLUMNS, STOCK_COLUMNS
from marketcap.providers.yahoo import YahooProvider
from marketcap.storage import Store, atomic_json

DAY = date(2026, 9, 30)
PRIOR = date(2026, 9, 29)


def archive(root, day, data):
    atomic_json(root / "bundles" / f"{day}.json", data)


def replay(root, day, settings, now, refresh=False):
    return run(
        YahooProvider(settings, root), settings, root, start=day, end=day, now=now, refresh=refresh
    )


def test_interrupted_save_then_backfilled_baseline_and_failed_retry(
    tmp_path, settings, now, monkeypatch
):
    data = large_bundle()
    data["quotes"][299]["regularMarketTime"] -= 86400
    archive(tmp_path, DAY, data)
    with monkeypatch.context() as m:

        def interrupt(*args):
            raise OSError("interrupted before saving")

        m.setattr(Store, "save", interrupt)
        with pytest.raises(OSError):
            replay(tmp_path, DAY, settings, now)
    prior = large_bundle()
    prior.update(trade_date=str(PRIOR), captured_at="2026-09-29T23:00:00+00:00")
    for q in prior["quotes"]:
        q["regularMarketTime"] -= 86400
    archive(tmp_path, PRIOR, prior)
    replay(tmp_path, PRIOR, settings, now)
    for refresh in [False, True]:
        assert replay(tmp_path, DAY, settings, now, refresh)["state"] == "held"
    provisional = Store(tmp_path).load(PRIOR)
    provisional.update(trade_date=str(DAY), is_final_close=False)
    for row in provisional["prices"]:
        row["quote_date"] = str(DAY)
    atomic_json(tmp_path / "provisional.json", provisional)
    data["quotes"].append(data["quotes"][0])
    archive(tmp_path, DAY, data)
    with pytest.raises(DataError):
        replay(tmp_path, DAY, settings, now, True)
    for expected in [PRIOR, DAY]:
        if expected == DAY:
            archive(tmp_path, DAY, large_bundle())
            assert replay(tmp_path, DAY, settings, now)["state"] == "ok"
        export_site(tmp_path, tmp_path / "site")
        idx = json.loads((tmp_path / "site/index.json").read_text())
        assert idx["dates"][-1] == str(expected)
        assert idx["provisional_date"] is None
        assert idx["status"].get("held_date") == (str(DAY) if expected == PRIOR else None)
        with (tmp_path / "site/latest-rankings.csv").open() as f:
            assert {r["trade_date"] for r in csv.DictReader(f)} == {str(expected)}


@pytest.mark.parametrize(
    "exchange,stamp,source",
    [
        ("NASDAQ", "2026-09-29T21:00:00+00:00", "Yahoo Finance"),
        ("NYSE", "2026-09-30T21:00:00+00:00", "Yahoo Finance"),
        ("NASDAQ", "2026-09-30T21:00:00+00:00", "TradingView"),
    ],
)
def test_share_evidence_for_present_quote(tmp_path, settings, now, exchange, stamp, source):
    data = bundle()
    data["stock_shares"] = {
        "columns": STOCK_COLUMNS,
        "totalCount": 1,
        "captured_at": stamp,
        "data": [
            {"s": exchange + ":ALPHA", "d": ["ALPHA", "stock", "common", 999999, "USD", exchange]}
        ],
    }
    archive(tmp_path, DAY, data)
    replay(tmp_path, DAY, settings, now)
    row = next(r for r in Store(tmp_path).load(DAY)["rankings"] if r["ticker"] == "ALPHA")
    assert row["shares_source"] == source
    assert row["market_cap_usd"] == ("9999990.00" if source == "TradingView" else "1000.00")
    assert row["shares_captured_at"] == (stamp if source == "TradingView" else data["captured_at"])


def test_arca_recovery_uses_archived_amex_prefix(tmp_path, settings, now):
    from dataclasses import replace

    data = bundle()
    data["otherlisted"] += "VOO|Vanguard ETF|P|VOO|Y|100|N|VOO\n"
    data["closing_prices"] = closing_evidence(data)
    data["closing_prices"]["prices"][0]["ticker"] = "VOO"
    data["etf_shares"] = {
        "columns": ETF_COLUMNS,
        "totalCount": 1,
        "captured_at": data["captured_at"],
        "data": [{"s": "AMEX:VOO", "d": ["VOO", "fund", "etf", 100, "USD", "AMEX"]}],
    }
    archive(tmp_path, DAY, data)
    settings = replace(
        settings,
        security_types=("CS", "ETF"),
        minimum_quote_coverage=0.5,
        minimum_closing_quote_coverage=0.5,
    )
    replay(tmp_path, DAY, settings, now)
    assert "VOO" in Store(tmp_path).load(DAY)["coverage"]["supplemented_tickers"]
    data["etf_shares"]["data"][0] = {
        "s": "NYSE:VOO",
        "d": ["VOO", "fund", "etf", 100, "USD", "NYSE"],
    }
    archive(tmp_path, DAY, data)
    replay(tmp_path, DAY, settings, now, True)
    assert "VOO" in Store(tmp_path).load(DAY)["coverage"]["unquoted_tickers"]


@pytest.mark.parametrize("first_close_missing", [False, True])
def test_retry_keeps_valid_rows_after_batch_exception(
    tmp_path, settings, now, monkeypatch, first_close_missing
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("marketcap.market_closes.datetime", Clock)
    data = large_bundle()
    for q in data["quotes"]:
        q["regularMarketTime"] += 85
    calls = []

    def fetch(self, tickers, start, end):
        calls.append(list(tickers))
        if len(calls) == 2:
            raise DataError("temporary failure")
        payload = history(tickers, [end])
        if first_close_missing and len(calls) == 1:
            payload["result"][0]["response"][0]["indicators"]["quote"][0]["close"] = [None]
        return payload

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    with pytest.raises(DataError):
        collect_market_closes(YahooProvider(settings, tmp_path), bundle=data, now=now)
    collect_market_closes(YahooProvider(settings, tmp_path), bundle=data, now=now)
    retried = {t for batch in calls[2:] for t in batch}
    assert set(calls[0][1:]).isdisjoint(retried)
    assert (calls[0][0] in retried) == first_close_missing


def test_legacy_pending_without_archive_stays_held(tmp_path, settings, now):
    pending = tmp_path / "pending" / str(PRIOR)
    pending.mkdir(parents=True)
    atomic_json(pending / "universe.json", [])
    status = replay(tmp_path, PRIOR, settings, now)
    assert status["state"] == "held"
    assert status["continuity"]["reason"] == "missing_evidence"
    assert Store(tmp_path).dates() == []


def test_ambiguous_qualified_shares_fall_back_to_yahoo(settings):
    from marketcap.providers.yahoo import select_universe

    data = bundle()
    data["nasdaqlisted"] += "\nTEST-B|Test Common Stock|Q|N|N|100|N|N\n"
    data["quotes"].append({**data["quotes"][0], "symbol": "TEST-B"})
    data["stock_shares"] = {
        "columns": STOCK_COLUMNS,
        "totalCount": 2,
        "captured_at": data["captured_at"],
        "data": [
            {"s": "NASDAQ:" + t, "d": [t, "stock", "common", 999999, "USD", "NASDAQ"]}
            for t in ["TEST.B", "TEST-B"]
        ],
    }
    selected, _, coverage = select_universe(data, settings)
    assert coverage["rejected_share_evidence"]["TEST-B"] == "ambiguous qualified share rows"
    assert selected["TEST-B"]["shares_source"] == "Yahoo Finance"


def test_legacy_published_revision_is_hidden_until_verified_save(
    tmp_path, settings, now, monkeypatch
):
    data = large_bundle()
    data["quotes"][299]["regularMarketTime"] -= 86400
    archive(tmp_path, DAY, data)
    replay(tmp_path, DAY, settings, now)
    prior = large_bundle()
    prior.update(trade_date=str(PRIOR), captured_at="2026-09-29T23:00:00+00:00")
    for q in prior["quotes"]:
        q["regularMarketTime"] -= 86400
    archive(tmp_path, PRIOR, prior)
    replay(tmp_path, PRIOR, settings, now)
    store = Store(tmp_path)
    assert store.dates() == [PRIOR, DAY]
    assert replay(tmp_path, DAY, settings, now, True)["state"] == "held"
    assert store.dates() == [PRIOR]
    archive(tmp_path, DAY, large_bundle())
    original_save = Store.save

    def interrupt_after_save(self, snapshot, raw):
        original_save(self, snapshot, raw)
        raise OSError("interrupted before hold release")

    with monkeypatch.context() as m:
        m.setattr(Store, "save", interrupt_after_save)
        with pytest.raises(OSError):
            replay(tmp_path, DAY, settings, now)
    assert store.dates() == [PRIOR]
    replay(tmp_path, DAY, settings, now)
    assert store.dates() == [PRIOR, DAY]
    assert store.load_holds() == {}


def test_migrate_held_date_after_legacy_status_was_overwritten(tmp_path):
    store = Store(tmp_path)
    comparison = {"held": True, "missing_top": ["ALPHA"]}
    atomic_json(tmp_path / "coverage" / f"{DAY}.json", {"continuity": comparison})
    atomic_json(tmp_path / "status.json", {"state": "error"})
    assert store.load_holds() == {str(DAY): comparison}
    store.save_holds({})
    assert store.load_holds() == {}
