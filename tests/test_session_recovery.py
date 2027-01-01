import json
from datetime import date, datetime, timedelta

import pytest
from test_recovery import archive, replay
from test_yahoo import bundle

from marketcap.market_closes import collect_market_closes
from marketcap.models import DataError
from marketcap.price_integrity import verify_document
from marketcap.providers.yahoo import YahooProvider
from marketcap.session_recovery import gaps, recover_session
from marketcap.storage import Store, atomic_json

DAY = date(2026, 9, 30)


@pytest.fixture
def captured(tmp_path, monkeypatch, settings, now):
    dest = tmp_path / "artifact"
    root = tmp_path / "history"
    for offset in (-1, 1):
        delta = timedelta(days=offset)
        day = DAY + delta
        data = bundle()
        data.update(trade_date=str(day), captured_at=(now + delta).isoformat())
        for q in data["quotes"]:
            q["regularMarketTime"] += offset * 86400
        archive(root, day, data)
        replay(root, day, settings, now + delta)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("marketcap.market_closes.datetime", Clock)
    monkeypatch.setenv("MARKETCAP_CAPTURE_DIR", str(dest))
    data = bundle()
    data["quotes"][0].update(cookie="sensitive", accessToken="sensitive")
    data["session"] = {"headers": "sensitive"}
    collect_market_closes(YahooProvider(settings, tmp_path / "runner"), now=now, bundle=data)
    return root, dest


def test_replay_whole_session_without_network_or_changing_neighbors(
    captured, settings, monkeypatch
):
    root, dest = captured
    assert "sensitive" not in (dest / "universe.json").read_text()
    store = Store(root)
    assert gaps(store) == [str(DAY)]
    monkeypatch.setattr(YahooProvider, "fetch_bundle", lambda *a: pytest.fail("network"))
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert recover_session(root, dest, DAY, settings)["ranked"] == 3
    assert before == {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    assert recover_session(root, dest, DAY, settings, apply=True)["applied"]
    assert all(path.read_bytes() == content for path, content in before.items())
    assert not gaps(store)
    verify_document(root, json.loads((root / f"closing-prices/{DAY}.json").read_text()))
    with pytest.raises(DataError, match="empty trading session"):
        recover_session(root, dest, DAY, settings, apply=True)


def test_capture_corruption_blocks_apply(captured, settings):
    root, dest = captured
    (dest / "closes.json").write_text("{}")
    with pytest.raises(DataError, match="Damaged"):
        recover_session(root, dest, DAY, settings, apply=True)
    assert not Store(root).has_snapshot(DAY)


def test_session_gap_excludes_holidays(tmp_path):
    for day in ["2026-12-22", "2026-12-30"]:
        atomic_json(tmp_path / "snapshots" / day / "current.json", {})
    assert gaps(Store(tmp_path)) == ["2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29"]


def test_verify_session_requires_original_proof(captured, settings, monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from verify_integrity import check_revision

    root, dest = captured
    recover_session(root, dest, DAY, settings, apply=True)
    check_revision(Store(root), DAY, None, settings)
    proof = next((root / "price-evidence" / str(DAY) / "session").glob("*.json"))
    proof.write_text("{}")
    with pytest.raises(DataError, match="Corrupted historical proof"):
        check_revision(Store(root), DAY, None, settings)


def test_session_rejects_unsafe_successor(captured, settings):
    root, dest = captured
    store = Store(root)
    after = store.load(DAY + timedelta(days=1))
    after["rankings"] = [r for r in after["rankings"] if r["ticker"] != "BETA"]
    after["coverage"].update(rankable_tickers=2, unquoted_tickers=["BETA"])
    store.save(after, {})
    with pytest.raises(DataError, match="Unsafe continuity"):
        recover_session(root, dest, DAY, settings, apply=True)
    assert not store.has_snapshot(DAY)


def test_session_rejects_existing_close_conflict(captured, settings):
    root, dest = captured
    row = json.loads((dest / "closes.json").read_text())["prices"][0]
    for key in ("source_revision", "verification_state"):
        row.pop(key)
    row["close"] = "999"
    atomic_json(root / "closing-prices" / f"{DAY}.json", {"trade_date": str(DAY), "prices": [row]})
    with pytest.raises(DataError, match="conflicting stored close"):
        recover_session(root, dest, DAY, settings, apply=True)
    assert not Store(root).has_snapshot(DAY)


def test_replay_keeps_original_precision_and_refuses_corporate_actions(
    captured, settings, monkeypatch
):
    from pathlib import Path

    from marketcap.capture import archive_capture

    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from verify_integrity import check_revision

    root, dest = captured
    universe = json.loads((dest / "universe.json").read_text())
    prices = json.loads((dest / "closes.json").read_text())
    row = next(r for r in prices["prices"] if r["ticker"] == "ALPHA")
    for key in ("source_revision", "verification_state"):
        row.pop(key)
    row["close"] = "31.399999618530273"
    old = {**row, "close": "31.4"}
    atomic_json(root / "closing-prices" / f"{DAY}.json", {"trade_date": str(DAY), "prices": [old]})
    quote = next(q for q in universe["quotes"] if q["symbol"] == "ALPHA")
    quote["regularMarketPrice"] = 31.4
    quote["corporateActions"] = [{"meta": {"eventType": "DIVIDEND"}}]
    runner = root.parent / "runner"
    archive_capture(runner, str(DAY), universe)
    archive_capture(runner, str(DAY), universe, prices)
    with pytest.raises(DataError, match="conflicting stored close"):
        recover_session(root, dest, DAY, settings, apply=True)
    quote.pop("corporateActions")
    archive_capture(runner, str(DAY), universe)
    archive_capture(runner, str(DAY), universe, prices)
    recover_session(root, dest, DAY, settings, apply=True)
    store = Store(root)
    check_revision(store, DAY, None, settings)
    assert next(r for r in store.load(DAY)["prices"] if r["ticker"] == "ALPHA")["close"] == "31.4"


def test_legacy_replays_only_matching_directory_and_prices(captured, settings):
    root, _ = captured
    source = root.parent / "runner"
    assert recover_session(root, source, DAY, settings, legacy=True)["ranked"] == 3
    path = source / f"closing-prices/{DAY}.json"
    rows = json.loads(path.read_text())
    row = rows["prices"][0]
    row.pop("source_revision")
    row.pop("verification_state")
    row["close"] = "99"
    atomic_json(path, rows)
    with pytest.raises(DataError, match="ranking held"):
        recover_session(root, source, DAY, settings, legacy=True, apply=True)
    assert not Store(root).has_snapshot(DAY)
    status = source / "close-status.json"
    report = json.loads(status.read_text())
    report["universe_captured_at"] = "2026-09-29T00:00:00+00:00"
    atomic_json(status, report)
    with pytest.raises(DataError, match="Inconsistent legacy"):
        recover_session(root, source, DAY, settings, legacy=True)


def test_automatic_replay_and_immutable_capture(captured, settings, monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from recover_missing_sessions import recover_all

    from marketcap.capture import preserve_capture

    root, dest = captured
    assert recover_all(root, settings)[0]["status"] == "missing_share_capture"
    saved = preserve_capture(root, dest)
    assert preserve_capture(root, dest) == saved
    assert recover_all(root, settings)[0]["status"] == "eligible"
    assert not Store(root).has_snapshot(DAY)
    assert recover_all(root, settings, True)[0]["status"] == "recovered"
    assert recover_all(root, settings, True) == []
    (saved / "universe.json").write_text("{}")
    with pytest.raises(DataError, match="Damaged"):
        preserve_capture(root, dest)


def test_preserve_incomplete_and_ambiguous_captures(captured, settings, monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from recover_missing_sessions import recover_all

    from marketcap.capture import preserve_capture

    root, dest = captured
    manifest = dest / "manifest.json"
    original = json.loads(manifest.read_bytes())
    manifest.unlink()
    saved = preserve_capture(root, dest)
    assert not (saved / "closes.json").exists()
    assert recover_all(root, settings, True)[0]["status"] == "missing_prices"
    for run in ("1", "2"):
        atomic_json(manifest, {**original, "run_id": run})
        preserve_capture(root, dest)
    assert recover_all(root, settings, True)[0]["status"] == "multiple_captures"
    assert not Store(root).has_snapshot(DAY)


def test_archive_refuses_wrong_session(captured):
    from marketcap.capture import preserve_capture

    root, dest = captured
    (dest / "manifest.json").unlink()
    path = dest / "universe.json"
    bundle = json.loads(path.read_bytes())
    bundle["captured_at"] = "2026-09-30T15:30:00+00:00"
    atomic_json(path, bundle)
    with pytest.raises(DataError, match="Wrong share"):
        preserve_capture(root, dest)
    assert not list(root.rglob("manifest.json"))


def test_replay_excludes_screener_only_ticker_before_coverage_check(captured, settings):
    from dataclasses import replace

    from test_yahoo import quote

    from marketcap.capture import read_capture
    from marketcap.session_recovery import replay_session

    root, dest = captured
    data, _ = read_capture(dest, str(DAY))
    data["nasdaqlisted"] = data["nasdaqlisted"].replace(
        "File Creation Time:", "EXTRA|Extra Inc. Common Stock|Q|N|N|100|N|N\nFile Creation Time:"
    )
    data["quotes"].append(quote("EXTRA"))
    store = Store(root)
    neighbors = [store.load(day) for day in store.dates()]
    with pytest.raises(DataError, match="incomplete market coverage"):
        replay_session(DAY, data, *neighbors, settings, {})
    snapshot, _ = replay_session(
        DAY, data, *neighbors, replace(settings, minimum_closing_quote_coverage=0.75), {}
    )
    assert len(snapshot["rankings"]) == 3
    assert {r["ticker"] for r in snapshot["coverage"]["excluded_quotes"]} == {"EXTRA"}
