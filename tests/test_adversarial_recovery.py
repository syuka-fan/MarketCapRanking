"""Regression probes. Run from repo root with PYTHONPATH=src:tests:scripts."""

import json
from datetime import timedelta

import pytest
from recover_missing_sessions import recover_all
from test_session_recovery import DAY
from test_session_recovery import captured as captured
from test_yahoo import large_bundle
from verify_integrity import check_revision

from marketcap.capture import preserve_capture, verify_archive
from marketcap.models import DataError
from marketcap.pipeline import run
from marketcap.providers.yahoo import YahooProvider
from marketcap.session_recovery import recover_session
from marketcap.storage import Store, atomic_json


def collect(root, settings, now, missing=(), factor=1):
    data = large_bundle()
    delta = (now.date() - DAY).days - 1
    data.update(trade_date=str(DAY + timedelta(days=delta)), captured_at=now.isoformat())
    for i, q in enumerate(data["quotes"]):
        q["regularMarketTime"] += delta * 86400
        if i in missing:
            q["sharesOutstanding"] = None
        elif i == 0:
            q["sharesOutstanding"] *= factor
    provider = YahooProvider(settings, root)
    provider.fetch_bundle = lambda day: data
    return run(provider, settings, root, now=now)["state"]


def test_visible_ranking_survives_hold_and_retry(tmp_path, settings, now):
    collect(tmp_path, settings, now - timedelta(days=1))
    collect(tmp_path, settings, now)
    store = Store(tmp_path)
    old = store.load(DAY)
    assert collect(tmp_path, settings, now, [299]) == "held"
    assert DAY in store.dates() and store.load(DAY) == old
    state = collect(tmp_path, settings, now, [0])
    check_revision(store, DAY, old, settings)
    assert store.load(DAY) == old, (state, len(old["rankings"]), len(store.load(DAY)["rankings"]))


def test_normal_retry_preserves_rows(tmp_path, settings, now):
    collect(tmp_path, settings, now)
    assert collect(tmp_path, settings, now, [0]) == "unchanged"
    assert len(Store(tmp_path).load(DAY)["rankings"]) == 303


def test_same_tickers_different_shares(tmp_path, settings, now):
    collect(tmp_path, settings, now)
    store = Store(tmp_path)
    old = store.load(DAY)
    state = collect(tmp_path, settings, now, factor=1000)
    check_revision(store, DAY, old, settings)

    def rank(snapshot):
        return next(r["rank"] for r in snapshot["rankings"] if r["ticker"] == "S0000")

    assert rank(old) == rank(store.load(DAY)), (state, rank(old), rank(store.load(DAY)))


def test_formula_checked_on_revision(tmp_path, settings, now):
    collect(tmp_path, settings, now)
    store = Store(tmp_path)
    old = store.load(DAY)
    snap = store.load(DAY)
    snap["rankings"][0]["shares_outstanding"] = "1"
    store.save(snap, {})
    with pytest.raises(DataError):
        check_revision(store, DAY, old, settings)


def test_replay_manifest_binding(captured, settings):
    root, dest = captured
    preserve_capture(root, dest)
    recover_all(root, settings, apply=True)
    store = Store(root)
    snap = store.load(DAY)
    snap["coverage"]["session_recovery"]["manifest_sha256"] = "0" * 64
    store.save(snap, {})
    with pytest.raises(DataError):
        check_revision(store, DAY, None, settings)


def test_wrong_price_blocked(captured, settings):
    root, dest = captured
    archive = preserve_capture(root, dest)
    (archive / "closes.json").write_text("{}")
    with pytest.raises(DataError):
        recover_all(root, settings, apply=True)
    assert not Store(root).has_snapshot(DAY)


def test_duplicate_import_checks_source(captured):
    root, dest = captured
    saved = preserve_capture(root, dest)
    (dest / "closes.json").write_text("{}")
    assert verify_archive(saved) == "review_required"
    with pytest.raises(DataError):
        preserve_capture(root, dest)


def test_partial_write_retry(captured, settings, monkeypatch):
    root, dest = captured
    preserve_capture(root, dest)
    original = Store.save

    def interrupted(self, snap, raw):
        if self.root == root and snap["trade_date"] == str(DAY):
            raise OSError("simulated interruption")
        return original(self, snap, raw)

    with monkeypatch.context() as patch:
        patch.setattr(Store, "save", interrupted)
        with pytest.raises(OSError):
            recover_all(root, settings, apply=True)
    assert not Store(root).has_snapshot(DAY)
    result = recover_all(root, settings, apply=True)
    assert result[0]["status"] == "recovered", result[0]["status"]


def test_legacy_price_without_identity(captured, settings):
    root, dest = captured
    data = json.loads((dest / "closes.json").read_bytes())
    row = {
        k: v
        for k, v in data["prices"][0].items()
        if k
        in ("ticker", "company_name", "trade_date", "price_basis", "close", "currency", "source")
    }
    atomic_json(root / f"closing-prices/{DAY}.json", {"trade_date": str(DAY), "prices": [row]})
    assert recover_session(root, dest, DAY, settings)["ranked"] == 3


def test_hold_can_clear_only_after_complete_refresh(tmp_path, settings, now):
    collect(tmp_path, settings, now - timedelta(days=1))
    collect(tmp_path, settings, now)
    assert collect(tmp_path, settings, now, [299]) == "held"
    assert collect(tmp_path, settings, now, [0]) == "held"
    assert Store(tmp_path).load_holds()
    assert collect(tmp_path, settings, now) in {"ok", "unchanged"}
    assert not Store(tmp_path).load_holds()


@pytest.mark.parametrize(
    "field,value",
    [
        ("rank", 33),
        ("market_cap_usd", "0"),
        ("instrument_id", "other"),
        ("shares_source", "unknown"),
        ("shares_captured_at", "2026-10-01T16:30:00+00:00"),
        ("security_type", "ETF"),
        ("shares_outstanding", "NaN"),
    ],
)
def test_invalid_rank_fields(tmp_path, settings, now, field, value):
    collect(tmp_path, settings, now)
    store = Store(tmp_path)
    snap = store.load(DAY)
    snap["rankings"][0][field] = value
    store.save(snap, {})
    with pytest.raises(DataError):
        check_revision(store, DAY, None, settings)


def test_check_does_not_allow_same_size_identity_swap(tmp_path, settings, now):
    collect(tmp_path, settings, now)
    store = Store(tmp_path)
    snap = store.load(DAY)
    old = store.load(DAY)
    for key in ("securities", "rankings", "prices"):
        next(r for r in snap[key] if r["ticker"] == "S0000")["ticker"] = "REPLACED"
    store.save(snap, {})
    with pytest.raises(DataError):
        check_revision(store, DAY, old, settings)


def test_extreme_move_is_quarantined_for_new_session(tmp_path, settings, now):
    collect(tmp_path, settings, now - timedelta(days=1))
    collect(tmp_path, settings, now, factor=1000)
    snap = Store(tmp_path).load(DAY)
    assert snap["coverage"]["share_changes"]["S0000"]["blocked"]
    assert "S0000" not in {r["ticker"] for r in snap["rankings"]}


@pytest.mark.parametrize(
    "kind,units,corroboration,blocked",
    [
        ("ETF", "190", None, False),
        ("ETF", "10000", None, True),
        ("ADR", "1000", "1000", False),
        ("CS", "10", "10", False),
        ("CS", "10", "100", True),
        ("CS", "100000", None, True),
    ],
)
def test_cross_session_unit_checks(kind, units, corroboration, blocked):
    from marketcap.share_integrity import share_change

    prior = {"security_type": kind, "shares_outstanding": "100", "shares_source": "TradingView"}
    assert share_change(prior, units, "TradingView", corroboration)["blocked"] == blocked


def test_lock_contention_does_not_write(captured, settings):
    from marketcap.session_recovery import recovery_lock

    root, dest = captured
    with recovery_lock(root), pytest.raises(DataError, match="already running"):
        recover_session(root, dest, DAY, settings, apply=True)
    assert not Store(root).has_snapshot(DAY)


def test_failed_commit_cannot_adopt_modified_bundle(captured, settings, monkeypatch):
    root, dest = captured
    preserve_capture(root, dest)
    original = Store.save

    def fail(self, snapshot, raw):
        if self.root == root:
            raise OSError("simulated")
        return original(self, snapshot, raw)

    with monkeypatch.context() as m:
        m.setattr(Store, "save", fail)
        with pytest.raises(OSError):
            recover_all(root, settings, True)
    (root / f"bundles/{DAY}.json").write_text("{}")
    assert recover_all(root, settings, True)[0]["status"] == "deferred"
    assert not Store(root).has_snapshot(DAY)


def test_interruption_after_pointer(captured, settings, monkeypatch):
    root, dest = captured
    preserve_capture(root, dest)
    original = Store.save

    def fail(self, snapshot, raw):
        saved = original(self, snapshot, raw)
        if self.root == root:
            raise OSError("after pointer")
        return saved

    with monkeypatch.context() as m:
        m.setattr(Store, "save", fail)
        with pytest.raises(OSError):
            recover_all(root, settings, True)
    assert recover_all(root, settings, True) == []
    assert not list((root / "recovery").glob("*.pending.json"))
    check_revision(Store(root), DAY, None, settings)


def test_legacy_report_reverified(captured, settings):
    root, _ = captured
    recover_session(root, root.parent / "runner", DAY, settings, apply=True, legacy=True)
    check_revision(Store(root), DAY, None, settings)
    next((root / f"price-evidence/{DAY}/legacy-report").glob("*.json")).write_text("{}")
    with pytest.raises(DataError, match="Corrupted"):
        check_revision(Store(root), DAY, None, settings)


def test_legacy_name_conflict_prevents_backfill(captured, settings):
    root, dest = captured
    row = json.loads((dest / "closes.json").read_bytes())["prices"][0]
    for key in ("listing", "instrument_type", "verification_state", "source_revision"):
        row.pop(key, None)
    row["company_name"] = "Unrelated issuer"
    atomic_json(root / f"closing-prices/{DAY}.json", {"trade_date": str(DAY), "prices": [row]})
    with pytest.raises(DataError, match="legacy identity"):
        recover_session(root, dest, DAY, settings, apply=True)


@pytest.mark.parametrize(
    "units,adjacent,action,corroboration,blocked",
    [
        ("1000", False, False, None, False),
        ("100000", False, False, "100000", True),
        ("200", True, True, None, True),
        ("200", True, True, "200", False),
        ("50", True, True, "50", False),
    ],
)
def test_unit_error_and_split_evidence(units, adjacent, action, corroboration, blocked):
    from marketcap.share_integrity import share_change

    prior = {"security_type": "CS", "shares_outstanding": "100", "shares_source": "TradingView"}
    change = share_change(
        prior, units, "TradingView", corroboration, adjacent=adjacent, corporate_action=action
    )
    assert change["blocked"] is blocked


@pytest.mark.parametrize(
    "offset,ratio,units,price,expected",
    [
        (0, "1:40", 100, 400, "split_conflict"),
        (0, "1:40", 2.5, 10, "split_conflict"),
        (0, "1:40", 2.5, 400, "split_consistent"),
        (0, "4:1", 400, 2.5, "split_consistent"),
        (1, "1:40", 100, 10, None),
        (-1, "1:40", 100, 10, None),
        (0, "bogus", 100, 10, "review"),
    ],
)
def test_effective_split(offset, ratio, units, price, expected, now):
    from marketcap.share_integrity import action_evidence

    stamp = int((now + timedelta(days=offset, hours=-5)).timestamp() * 1000)
    actions = [{"meta": {"eventType": "SPLIT", "splitRatio": ratio, "dateEpochMs": stamp}}]
    assert action_evidence(actions, DAY - timedelta(days=1), DAY, 100, units, 10, price) == expected


def test_replay_defers_unresolved_share_jump(captured, settings, monkeypatch):
    from marketcap.capture import archive_capture

    root, dest = captured
    b = json.loads((dest / "universe.json").read_bytes())
    b["quotes"][0]["sharesOutstanding"] *= 1000
    closes = json.loads((dest / "closes.json").read_bytes())
    archive_capture(root.parent / "runner", str(DAY), b)
    archive_capture(root.parent / "runner", str(DAY), b, closes)
    preserve_capture(root, dest)
    assert recover_all(root, settings, True)[0]["status"] == "deferred"
    assert not Store(root).has_snapshot(DAY)
