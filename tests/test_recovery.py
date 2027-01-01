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
    report = replay(tmp_path, DAY, settings, now, True)
    assert str(DAY) in report["preserved_refreshes"]
    assert "VOO" in Store(tmp_path).load(DAY)["coverage"]["supplemented_tickers"]
    # Check rejection independently from the protected published revision.
    fresh = tmp_path / "fresh"
    archive(fresh, DAY, data)
    replay(fresh, DAY, settings, now)
    assert "VOO" in Store(fresh).load(DAY)["coverage"]["unquoted_tickers"]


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


def test_held_live_candidate_replays_even_with_existing_snapshot(
    tmp_path, settings, now, monkeypatch
):
    prior = bundle()
    prior.update(trade_date=str(PRIOR), captured_at="2026-09-29T23:00:00+00:00")
    for q in prior["quotes"]:
        q["regularMarketTime"] -= 86400
    archive(tmp_path, PRIOR, prior)
    replay(tmp_path, PRIOR, settings, now)
    archive(tmp_path, DAY, bundle())
    replay(tmp_path, DAY, settings, now)
    held = bundle()
    held["quotes"][0]["regularMarketTime"] -= 86400
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: held)
    first = run(provider, settings, tmp_path, now=now)
    assert first["state"] == "held"
    again = replay(tmp_path, DAY, settings, now, True)
    assert again["state"] == "held"
    assert again["continuity"] == first["continuity"]
    assert Store(tmp_path).load_candidate(str(DAY))["bundle"] == held
    assert Store(tmp_path).dates() == [PRIOR, DAY]


@pytest.mark.parametrize("change", [None, "exchange", "type", "name", "action", "previous_session"])
def test_same_session_units_need_matching_listing_and_no_actions(tmp_path, settings, now, change):
    from marketcap.providers.yahoo import select_universe, share_checkpoint

    original = bundle()
    original["quotes"][0]["exchange"] = "NMS"
    selected, listings, coverage = select_universe(original, settings)
    rows = share_checkpoint(original, selected, listings, coverage["rejected_share_evidence"])
    current = bundle()
    current["quotes"][0].update(exchange="NMS", sharesOutstanding=None)
    if change == "exchange":
        current["quotes"][0]["exchange"] = "NYQ"
    elif change == "type":
        current["quotes"][0]["quoteType"] = "ETF"
    elif change == "name":
        current["nasdaqlisted"] = current["nasdaqlisted"].replace("Alpha Inc.", "New Corp.")
    elif change == "action":
        current["quotes"][0]["corporateActions"] = [{"type": "SPLIT"}]
    elif change == "previous_session":
        rows["captured_at"] = "2026-09-29T23:00:00+00:00"
    current["previous_shares"] = rows
    selected, _, coverage = select_universe(current, settings)
    assert selected["ALPHA"]["sharesOutstanding"] == (None if change else "100.0")
    assert coverage["reused_shares"] == ([] if change else ["ALPHA"])


@pytest.mark.parametrize("close", [10, 777, None])
def test_follow_up_requires_dated_bar_and_uses_held_share_counts(
    tmp_path, settings, now, monkeypatch, close
):
    from datetime import UTC

    from marketcap.market_closes import recover_held_bars
    from marketcap.providers.yahoo import select_universe

    prior = bundle()
    prior.update(trade_date=str(PRIOR), captured_at="2026-09-29T23:00:00+00:00")
    for row in prior["quotes"]:
        row["regularMarketTime"] -= 86400
    archive(tmp_path, PRIOR, prior)
    replay(tmp_path, PRIOR, settings, now)
    data = bundle()
    data["quotes"][0]["regularMarketTime"] -= 86400
    data["closing_prices"] = {**closing_evidence(data), "prices": []}
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    assert run(provider, settings, tmp_path, now=now)["state"] == "held"
    store = Store(tmp_path)
    next_provider = YahooProvider(settings, tmp_path)
    next_data = bundle()
    next_data["quotes"][0]["sharesOutstanding"] = 9999
    _, listings, _ = select_universe(next_data, settings)
    raw = {
        "tickers": ["ALPHA"],
        "fetched_at": "2026-10-01T15:30:00+00:00",
        "payload": history(["ALPHA"], [DAY], close),
    }
    report = {}
    rows = recover_held_bars(
        next_provider,
        YahooDailyBatch(next_provider),
        listings,
        DAY,
        report,
        candidate=store.load_candidate(str(DAY)),
        batches=[raw],
    )
    if close != 10:
        assert rows == {}
        assert report["follow_up"]["conflicts"] == (["ALPHA"] if close else [])
        assert store.dates() == [PRIOR]
        return
    follow_now = datetime(2026, 10, 1, 16, tzinfo=UTC)
    result = run(
        next_provider, settings, tmp_path, now=follow_now, start=DAY, end=DAY, archives_only=True
    )
    assert result["state"] == "ok"
    assert store.load_holds() == {}
    rank = next(row for row in store.load(DAY)["rankings"] if row["ticker"] == "ALPHA")
    assert rank["market_cap_usd"] == "1000.00"
    assert replay(tmp_path, DAY, settings, follow_now, True)["state"] == "unchanged"
    path = next(tmp_path.glob("close-requests/*/follow-up/*.json"))
    path.write_text("{}")
    with pytest.raises(DataError, match="revision mismatch"):
        replay(tmp_path, DAY, settings, follow_now, True)


@pytest.mark.parametrize("issue", [None, "network", "price_file", "ranking"])
def test_next_session_rechecks_held_date_before_new_ranking(
    tmp_path, settings, now, monkeypatch, issue
):
    from datetime import UTC

    next_day = date(2026, 10, 1)
    after = datetime(2026, 10, 1, 23, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return after

    monkeypatch.setattr("marketcap.market_closes.datetime", Clock)
    prior = bundle()
    prior.update(trade_date=str(PRIOR), captured_at="2026-09-29T23:00:00+00:00")
    for row in prior["quotes"]:
        row["regularMarketTime"] -= 86400
    archive(tmp_path, PRIOR, prior)
    replay(tmp_path, PRIOR, settings, now)
    data = bundle()
    data["quotes"][0]["regularMarketTime"] -= 86400
    data["closing_prices"] = {**closing_evidence(data), "prices": []}
    provider = YahooProvider(settings, tmp_path)
    monkeypatch.setattr(provider, "fetch_bundle", lambda day: data)
    assert run(provider, settings, tmp_path, now=now)["state"] == "held"
    atomic_json(
        tmp_path / "closing-prices" / f"{DAY}.json",
        {
            "trade_date": str(DAY),
            "prices": [],
            "missing_tickers": ["ALPHA"],
            "missing_in_latest_fetch": ["ALPHA"],
        },
    )
    store = Store(tmp_path)
    if issue == "price_file":
        from marketcap.market_closes import save_prices

        row = closing_evidence(data)["prices"][0]
        save_prices(
            tmp_path,
            str(DAY),
            {"ALPHA": row},
            {"updated_dates": [], "attempted_at": str(now)},
            ["ALPHA"],
        )
    if issue == "ranking":
        # A withheld snapshot is still authoritative even though it is not public.
        original = bundle()
        original["quotes"][0]["regularMarketPrice"] = 12
        holds = store.load_holds()
        store.save_holds({})
        archive(tmp_path, DAY, original)
        replay(tmp_path, DAY, settings, now)
        holds[str(DAY)]["withhold_existing"] = True
        store.save_holds(holds)
    before = store.load_holds()
    current = bundle()
    current.update(trade_date=str(next_day), captured_at=after.isoformat())
    for row in current["quotes"]:
        row["regularMarketTime"] += 86400
        row["sharesOutstanding"] = 999
    newer = YahooProvider(settings, tmp_path)

    def fetch(self, tickers, start, end):
        if issue == "network" and end == DAY:
            raise DataError("temporary network failure")
        return history(tickers, [end])

    monkeypatch.setattr(YahooDailyBatch, "fetch", fetch)
    report = collect_market_closes(newer, now=after, bundle=current)
    if issue != "network":
        assert report["follow_up"]["recovered"] == 1
    monkeypatch.setattr(
        newer, "fetch_bundle", lambda day: {**current, "closing_prices": newer.captured_closes}
    )
    status = run(newer, settings, tmp_path, now=after)
    if issue:
        assert status["state"] == "ok"
        assert status["updated_dates"] == [str(next_day)]
        assert str(DAY) in (status if issue == "ranking" else report)["deferred_recoveries"]
        assert store.load_holds() == before
        assert store.load(next_day)["coverage"]["continuity"]["baseline"] == str(PRIOR)
        if issue == "ranking":
            assert json.loads((tmp_path / f"bundles/{DAY}.json").read_text()) == original
        return
    assert status["updated_dates"] == [str(DAY), str(next_day)]
    assert Store(tmp_path).load(next_day)["coverage"]["continuity"]["baseline"] == str(DAY)
    assert Store(tmp_path).load_holds() == {}


def test_targeted_yahoo_shares_replay_without_replacing_close(tmp_path, settings, now, monkeypatch):
    from marketcap.providers.yahoo import YfData

    data = bundle()
    data["quotes"][0].update(exchange="NMS", sharesOutstanding=None)
    provider = YahooProvider(settings, tmp_path)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    def response(self, url, params):
        assert params["symbols"] == "ALPHA"
        row = {**data["quotes"][0], "sharesOutstanding": 120, "regularMarketPrice": 999}
        return {"quoteResponse": {"result": [row]}}

    monkeypatch.setattr("marketcap.providers.yahoo.datetime", Clock)
    monkeypatch.setattr(YfData, "get_raw_json", response)
    provider.budget.limit = 0
    provider.fill_quote_gaps(data)
    assert "quote_batches" not in data
    provider.budget.limit = 10
    provider.fill_quote_gaps(data)
    archive(tmp_path, DAY, data)
    replay(tmp_path, DAY, settings, now)
    snapshot = Store(tmp_path).load(DAY)
    assert snapshot["coverage"]["additional_shares"] == ["ALPHA"]
    assert (
        next(r for r in snapshot["rankings"] if r["ticker"] == "ALPHA")["market_cap_usd"]
        == "1200.00"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"exchange": "NYQ"},
        {"exchange": None},
        {"quoteType": "ETF"},
        {"currency": "EUR"},
        {"corporateActions": ["split"]},
        {"sharesOutstanding": -1},
    ],
)
def test_targeted_shares_reject_conflicts(settings, change):
    from marketcap.providers.yahoo import select_universe

    data = bundle()
    data["quotes"][0].update(exchange="NMS", sharesOutstanding=None)
    data["quote_batches"] = [
        {
            "captured_at": data["captured_at"],
            "tickers": ["ALPHA"],
            "quotes": [{**data["quotes"][0], "sharesOutstanding": 101, **change}],
        }
    ]
    assert select_universe(data, settings)[0]["ALPHA"]["sharesOutstanding"] is None


def test_targeted_quotes_only_for_intraday_with_verified_shares(settings):
    from marketcap.providers.yahoo import select_universe

    data = bundle()
    row = data["quotes"].pop(0)
    row.update(exchange="NMS", marketState="REGULAR", regularMarketTime=1790780340)
    stamp = "2026-09-30T15:00:00+00:00"
    data["captured_at"] = stamp
    batch = {"tickers": ["ALPHA"], "quotes": [row], "captured_at": stamp}
    data["quote_batches"] = [batch]
    assert "ALPHA" not in select_universe(data, settings)[0]
    data["stock_shares"] = {
        "columns": STOCK_COLUMNS,
        "totalCount": 1,
        "captured_at": stamp,
        "data": [{"s": "NASDAQ:ALPHA", "d": ["ALPHA", "stock", "common", 150, "USD", "NASDAQ"]}],
    }
    selected, _, coverage = select_universe(data, settings)
    assert selected["ALPHA"]["sharesOutstanding"] == "150"
    assert coverage["additional_quotes"] == ["ALPHA"]
    batch["quotes"] = [row, row]
    with pytest.raises(DataError, match="duplicate"):
        select_universe(data, settings)
    batch["quotes"] = [row]
    batch["captured_at"] = "2026-09-29T15:00:00+00:00"
    assert "ALPHA" not in select_universe(data, settings)[0]
    data["captured_at"] = data["stock_shares"]["captured_at"] = batch["captured_at"] = bundle()[
        "captured_at"
    ]
    assert "ALPHA" not in select_universe(data, settings)[0]


def test_hidden_snapshot_keeps_close_and_cap_without_rewriting_capture(
    tmp_path, settings, now, monkeypatch
):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from verify_integrity import check_revision

    original = bundle()
    original["quotes"][0].update(regularMarketPrice=31.4, sharesOutstanding=1000000)
    archive(tmp_path, DAY, original)
    replay(tmp_path, DAY, settings, now)
    store = Store(tmp_path)
    previous = store.load(DAY)
    observed = bundle()
    observed["quotes"][0].update(regularMarketPrice=31.399999618530273, sharesOutstanding=1000000)
    revision = store.save_candidate(str(DAY), observed, {})
    store.save_holds({str(DAY): {"withhold_existing": True, "candidate_revision": revision}})
    assert store.dates() == []
    replay(tmp_path, DAY, settings, now)
    assert store.dates() == [DAY]
    snapshot = store.load(DAY)
    assert next(r for r in snapshot["prices"] if r["ticker"] == "ALPHA")["close"] == "31.4"
    assert snapshot["rankings"][0]["market_cap_usd"] == "31400000.00"
    assert json.loads((tmp_path / f"bundles/{DAY}.json").read_text()) == observed
    assert replay(tmp_path, DAY, settings, now, True)["state"] == "unchanged"

    check_revision(store, DAY, previous, settings)
    # An otherwise valid revision that persists the expanded float must still fail.
    next(row for row in snapshot["prices"] if row["ticker"] == "ALPHA")["close"] = (
        "31.399999618530273"
    )
    store.save(snapshot, {})
    with pytest.raises(DataError, match="changed price ALPHA"):
        check_revision(store, DAY, previous, settings)
