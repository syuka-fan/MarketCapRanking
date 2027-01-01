import hashlib
import subprocess
from datetime import timedelta

import pytest
from test_adversarial_recovery import collect
from test_session_recovery import DAY
from test_yahoo import large_bundle
from verify_integrity import verify_changes

from marketcap.correction import execute, identifier, packet_for
from marketcap.historical_audit import fingerprint, scan
from marketcap.models import DataError
from marketcap.share_integrity import action_evidence, share_change
from marketcap.storage import Store, atomic_json, json_bytes


@pytest.fixture
def correction(tmp_path, settings, now):
    root = tmp_path / "records"
    collect(root, settings, now)
    snap = Store(root).load(DAY)
    row = next(r for r in snap["rankings"] if r["ticker"] == "S0000")
    source = large_bundle()
    source["quotes"][0]["sharesOutstanding"] = 1000000
    doc = json_bytes(source)
    record = dict(
        day=str(DAY),
        base=fingerprint(snap),
        ticker="S0000",
        issuer_id=row["issuer_id"],
        instrument_id=row["instrument_id"],
        security_type="CS",
        exchange="XNAS",
        previous_units=row["shares_outstanding"],
        units="1000000",
        provider="Yahoo Finance",
        captured_at=now.isoformat(),
        basis="exact_close",
        reason="confirmed correction",
        source_url="https://example.org/closing",
        reviewer="reviewer",
        document_sha256=hashlib.sha256(doc).hexdigest(),
    )
    return root, packet_for(record, doc), snap


def test_review_apply_verify_rollback(correction):
    root, packet, old = correction

    def save_baseline():
        for args in (
            ["add", "."],
            ["-c", "user.email=test@example.org", "-c", "user.name=test", "commit", "-qm", "test"],
        ):
            subprocess.run(["git", *args], cwd=root.parent, check=True)

    subprocess.run(["git", "init", "-q"], cwd=root.parent, check=True)
    save_baseline()
    proposed = execute(root, packet)
    assert Store(root).load(DAY) == old and proposed["change"]["affected"] > 0
    key = proposed["approval"]
    execute(root, packet, key)
    with pytest.raises(DataError):
        verify_changes(root)
    verify_changes(root, approval=key)
    save_baseline()
    current = Store(root).load(DAY)
    assert current["prices"] == old["prices"]
    with pytest.raises(DataError):
        execute(root, packet, key)
    rollback = {"record": dict(day=str(DAY), base=fingerprint(current), rollback=key)}
    execute(root, rollback, identifier(rollback))
    verify_changes(root, approval=identifier(rollback))
    assert Store(root).load(DAY) == old


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuer_id", "wrong"),
        ("security_type", "ETF"),
        ("instrument_id", "invalid"),
        ("provider", "TradingView"),
        ("units", "0"),
        ("units", "300"),
        ("units", "NaN"),
        ("ticker", "OTHER"),
        ("exchange", "XNYS"),
        ("captured_at", "2026-10-04T17:00:00+00:00"),
        ("previous_units", "2"),
        ("base", "0" * 64),
        ("source_url", ""),
        ("reason", ""),
        ("reviewer", ""),
        ("document_sha256", "0" * 64),
        ("basis", "estimated"),
    ],
)
def test_reject_changed_proposal(correction, field, value):
    root, packet, snap = correction
    packet["record"][field] = value
    with pytest.raises(DataError):
        execute(root, packet, identifier(packet))
    assert Store(root).load(DAY) == snap


def test_interrupted_correction(correction, monkeypatch):
    root, packet, old = correction
    with pytest.raises(DataError):
        execute(root, packet, "a" * 64)
    key = identifier(packet)

    def crash(*args):
        raise OSError()

    with monkeypatch.context() as m:
        m.setattr(Store, "save", crash)
        with pytest.raises(OSError):
            execute(root, packet, key)
    assert Store(root).load(DAY) == old
    execute(root, packet, key)
    assert fingerprint(Store(root).load(DAY)) != fingerprint(old)


@pytest.mark.parametrize(
    "factor,adjacent,corroborated,blocked",
    [
        (99, False, False, False),
        (100, False, False, True),
        (100, False, True, True),
        (100, True, True, True),
        (0.01, False, True, True),
        (0.001, True, True, True),
        (10, True, True, False),
        (10, True, False, True),
        (10, False, False, False),
    ],
)
def test_risk_across_gaps(factor, adjacent, corroborated, blocked):
    prior = dict(shares_outstanding=10000, security_type="ETF", shares_source="TradingView")
    value = 10000 * factor
    assert (
        share_change(
            prior, value, "TradingView", value if corroborated else None, adjacent=adjacent
        )["blocked"]
        == blocked
    )


def test_duplicate_action(now):
    event = dict(
        meta=dict(
            eventType="SPLIT",
            dateEpochMs=int((now - timedelta(hours=6)).timestamp() * 1000),
            splitRatio="1:10",
        )
    )
    assert (
        action_evidence([event, event], DAY - timedelta(days=1), DAY, 1000, 10, 1, 100)
        == "split_conflict"
    )


def test_audit_corrupt_revision(correction):
    root, _, old = correction
    assert scan(root)["snapshots"][0]["ranked"] == 303
    file = root / "snapshots" / str(DAY) / "revisions" / fingerprint(old) / "snapshot.json"
    old["rankings"][0]["rank"] = 7
    atomic_json(file, old)
    with pytest.raises(DataError):
        scan(root)


def test_correction_survives_ordinary_refresh(correction, settings, now):
    root, packet, _ = correction
    execute(root, packet, identifier(packet))
    original = Store(root).load(DAY)
    collect(root, settings, now)
    assert original == Store(root).load(DAY)


def test_etf_placeholder_rejected_even_without_baseline(correction):
    from marketcap.share_integrity import validate_snapshot

    root, _, snap = correction
    r = snap["rankings"][0]
    sec = next(x for x in snap["securities"] if x["ticker"] == r["ticker"])
    sec["share_type"] = r["security_type"] = "ETF"
    r["shares_outstanding"] = "1"
    with pytest.raises(DataError, match="suspicious ETF units"):
        validate_snapshot(snap)


def test_previous_listing_survives_absence(correction):
    from marketcap.providers.yahoo import previous_listings

    root, _, old = correction
    store = Store(root)
    later = store.load(DAY)
    later["trade_date"] = str(DAY + timedelta(days=1))
    later["rankings"] = [row for row in later["rankings"] if row["ticker"] != "S0000"]
    store.save(later, {})
    rows = list(previous_listings(store, store.dates(), {"S0000", "S0001"}))
    assert [(d, r["ticker"]) for d, r, _, _ in rows] == [
        (DAY + timedelta(days=1), "S0001"),
        (DAY, "S0000"),
    ]


def test_audit_rejects_modified_capture(correction):
    root, _, _ = correction
    bundle = large_bundle()
    bundle["quotes"].append(bundle["quotes"][0])
    atomic_json(root / "bundles" / f"{DAY}.json", bundle)
    with pytest.raises(DataError, match="duplicate"):
        scan(root)
