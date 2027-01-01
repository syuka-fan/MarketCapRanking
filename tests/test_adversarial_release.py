import base64
import hashlib
import json
import subprocess
from datetime import timedelta
from decimal import Decimal

import pytest
from conftest import now as now
from conftest import settings as settings
from test_ranking_audit import DAY
from test_ranking_audit import correction as correction
from verify_integrity import verify_changes
from verify_site import verify

from marketcap.correction import execute, identifier, packet_for
from marketcap.export import export_site
from marketcap.historical_audit import fingerprint, scan
from marketcap.models import DataError
from marketcap.ranking import rank_instruments
from marketcap.share_integrity import action_evidence, share_change
from marketcap.storage import Store, atomic_json, json_bytes


def commit(root):
    for args in [
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.email=x@example.org", "-c", "user.name=fixture", "commit", "-qm", "fixture"],
    ]:
        subprocess.run(["git", *args], cwd=root.parent, check=True)


def apply(root, p):
    execute(root, p, identifier(p))
    verify_changes(root, approval=identifier(p))


def check(root):
    verify_changes(root)
    scan(root)


def test_approved_plus_unrelated_bundle_edit(correction):
    root, p, old = correction
    commit(root)
    f = root / "bundles" / f"{DAY}.json"
    b = json.loads(f.read_bytes())
    b["quotes"][1]["sharesOutstanding"] = 100000000
    atomic_json(f, b)
    with pytest.raises(DataError):
        apply(root, p)
        scan(root)


def test_no_approval_bundle_edit(correction):
    root, p, old = correction
    commit(root)
    f = root / "bundles" / f"{DAY}.json"
    b = json.loads(f.read_bytes())
    b["quotes"][1]["sharesOutstanding"] = 100000000
    atomic_json(f, b)
    with pytest.raises(DataError):
        check(root)


def test_approved_missing_complete(correction):
    root, p, old = correction
    commit(root)
    out = execute(root, p, identifier(p))
    f = root / "snapshots" / str(DAY) / "revisions" / out["revision"] / "complete.json"
    f.unlink()
    with pytest.raises(DataError):
        verify_changes(root, approval=identifier(p))
        scan(root)


def test_rollback_replay_without_fresh_review(correction):
    root, p, old = correction
    commit(root)
    apply(root, p)
    commit(root)
    r = {
        "record": dict(
            day=str(DAY), base=fingerprint(Store(root).load(DAY)), rollback=identifier(p)
        )
    }
    apply(root, r)
    commit(root)
    assert Store(root).load(DAY) == old
    with pytest.raises(DataError):
        apply(root, p)


def test_missing_reviewed_proof_postcommit(correction):
    root, p, old = correction
    commit(root)
    apply(root, p)
    commit(root)
    (root / "corrections" / str(DAY) / (identifier(p) + ".json")).unlink()
    with pytest.raises(DataError):
        scan(root)


def test_unsourced_high_rank_addition(correction, monkeypatch):
    root, p, old = correction
    commit(root)
    for k in ("rankings", "prices", "securities"):
        new = dict(old[k][0], ticker="FAKE")
        for key in ["instrument_id", "security_id"]:
            if key in new:
                new[key] = "yahoo:FAKE"
        if "issuer_id" in new:
            new["issuer_id"] = "issuer:TEST"
        if "company_id" in new:
            new["company_id"] = "issuer:TEST"
        old[k].append(new)
    old["rankings"] = rank_instruments(old["rankings"])
    assert next(r for r in old["rankings"] if r["ticker"] == "FAKE")["rank"] == 1
    for field in ["rankable_tickers", "directory_eligible"]:
        old["coverage"][field] += 1
    Store(root).save(old, {})
    try:
        check(root)
        report = root.parent / "audit.json"
        atomic_json(report, scan(root))
        monkeypatch.setenv("MARKETCAP_RANK_AUDIT", str(report))
        dest = root.parent / "site"
        export_site(root, dest)
        print(verify(str(dest)))
    except (DataError, AssertionError):
        return
    rows = json.loads((dest / "days" / f"{DAY}.json").read_bytes())["rows"]
    print([(r["ticker"], r["rank"]) for r in rows[:2]])
    assert not any(r["ticker"] == "FAKE" and r["rank"] == 1 for r in rows)


def test_source_rewrite(correction):
    root, p, old = correction
    commit(root)
    old["rankings"][0]["shares_source"] = "TradingView"
    Store(root).save(old, {})
    with pytest.raises(DataError):
        check(root)


def test_unrelated_quote_name(correction):
    root, p, old = correction
    commit(root)
    b = json.loads(base64.b64decode(p["document"]))
    b["quotes"][0]["longName"] = "Different Company PLC"
    doc = json_bytes(b)
    p = packet_for({**p["record"], "document_sha256": hashlib.sha256(doc).hexdigest()}, doc)
    with pytest.raises(DataError):
        apply(root, p)


def test_approval_changed_amount(correction):
    root, p, old = correction
    original = identifier(p)
    p["record"]["units"] = "3333"
    with pytest.raises(DataError):
        execute(root, p, original)
    assert Store(root).load(DAY) == old


def test_wrong_approval(correction):
    root, p, old = correction
    with pytest.raises(DataError):
        execute(root, p, "0" * 64)
    assert Store(root).load(DAY) == old


def test_altered_report_same_revision(correction, monkeypatch):
    root, p, old = correction
    report = scan(root)
    report["events"].append(dict(day=str(DAY), ticker="S0000", reason="corrected"))
    f = root.parent / "report.json"
    atomic_json(f, report)
    monkeypatch.setenv("MARKETCAP_RANK_AUDIT", str(f))
    dest = root.parent / "public"
    export_site(root, dest)
    assert not any(
        r.get("quality") == "corrected"
        for r in json.loads((dest / "days" / f"{DAY}.json").read_bytes())["rows"]
    )


def test_large_gap_unconfirmed():
    prior = dict(security_type="CS", shares_outstanding="100", shares_source="TradingView")
    assert share_change(prior, "9900", "TradingView", observed="100", adjacent=False)["blocked"]


def test_same_source_cross_conflict():
    prior = dict(security_type="ETF", shares_outstanding="100000", shares_source="TradingView")
    assert share_change(prior, "100000", "TradingView", observed="10") is not None


def test_stale_approval_different_revision(correction):
    root, p, old = correction
    execute(root, p, identifier(p))
    with pytest.raises(DataError):
        execute(root, p, identifier(p))


def test_1000_even_corroborated():
    prior = dict(security_type="ETF", shares_outstanding="100", shares_source="TradingView")
    assert share_change(
        prior, "100000", "TradingView", observed="100000", corporate_action="split_consistent"
    )["blocked"]


def test_bad_split(now):
    stamp = int((now - timedelta(hours=8)).timestamp() * 1000)
    action = {"meta": dict(eventType="SPLIT", dateEpochMs=stamp, splitRatio="1:40")}
    assert (
        action_evidence([action], DAY - timedelta(days=1), DAY, 100, 100, 1, 40) == "split_conflict"
    )


def test_verify_other_history(correction):
    root, p, old = correction
    dest = root.parent / "site"
    export_site(root, dest)
    assert verify(str(dest))["state"] == "ok"
    item = json.loads((dest / "index.json").read_bytes())["instruments"][-1]
    f = dest / "instruments" / item["history_file"]
    h = json.loads(f.read_bytes())
    h[str(DAY)]["rank"] = 9999
    atomic_json(f, h)
    with pytest.raises((DataError, AssertionError, ValueError)):
        verify(str(dest))


def test_verify_first_history(correction):
    root, p, old = correction
    dest = root.parent / "site"
    export_site(root, dest)
    assert verify(str(dest))["state"] == "ok"
    item = json.loads((dest / "index.json").read_bytes())["instruments"][0]
    f = dest / "instruments" / item["history_file"]
    h = json.loads(f.read_bytes())
    h[str(DAY)]["rank"] = 9999
    atomic_json(f, h)
    with pytest.raises((DataError, AssertionError, ValueError, RuntimeError)):
        verify(str(dest))


def test_prior_day_corruption(correction, settings, now):
    from test_adversarial_recovery import collect

    root, p, old = correction
    collect(root, settings, now + timedelta(days=1))
    dest = root.parent / "site"
    export_site(root, dest)
    assert verify(str(dest))["closing_days"] == 2
    f = dest / "days" / f"{DAY}.json"
    h = json.loads(f.read_bytes())
    h["rows"][0]["shares_outstanding"] = "-1"
    atomic_json(f, h)
    with pytest.raises((DataError, AssertionError, ValueError)):
        verify(str(dest))


def test_approved_bundle_scope(correction):
    root, p, old = correction
    commit(root)
    f = root / "bundles" / f"{DAY}.json"
    f.unlink()
    with pytest.raises((DataError, FileNotFoundError)):
        apply(root, p)
        scan(root)


def test_immutable_old_revision(correction):
    root, p, old = correction
    commit(root)
    f = root / "snapshots" / str(DAY) / "revisions" / fingerprint(old) / "snapshot.json"
    old["rankings"][0]["rank"] = 25
    atomic_json(f, old)
    with pytest.raises(DataError):
        check(root)


def test_correction_rejected_if_document_changed(correction):
    root, p, old = correction
    commit(root)
    p["document"] = base64.b64encode(b"{}").decode()
    with pytest.raises(DataError):
        apply(root, p)


def test_lock_contention(correction):
    from marketcap.session_recovery import recovery_lock

    root, p, old = correction
    with recovery_lock(root):
        with pytest.raises(DataError):
            execute(root, p, identifier(p))


def test_approval_other_price(correction):
    root, p, old = correction
    commit(root)
    execute(root, p, identifier(p))
    snap = Store(root).load(DAY)
    snap["prices"][1]["close"] = "99"
    Store(root).save(snap, {})
    with pytest.raises(DataError):
        verify_changes(root, approval=identifier(p))


def test_new_day_unconfirmed_units(correction, settings, now, monkeypatch):
    from test_adversarial_recovery import collect

    root, p, old = correction
    commit(root)
    collect(root, settings, now + timedelta(days=1))
    day = DAY + timedelta(days=1)
    snap = Store(root).load(day)
    r = snap["rankings"][0]
    r["shares_outstanding"] = str(Decimal(r["shares_outstanding"]) * 1000)
    r["market_cap_usd"] = str(Decimal(r["market_cap_usd"]) * 1000)
    Store(root).save(snap, {})
    try:
        verify_changes(root)
        report = scan(root)
        f = root.parent / "audit.json"
        atomic_json(f, report)
        monkeypatch.setenv("MARKETCAP_RANK_AUDIT", str(f))
        dest = root.parent / "site"
        export_site(root, dest)
        result = verify(str(dest))
    except (DataError, AssertionError):
        return
    print(result, report["counts"], report["events"][0]["reason"])
    pytest.fail("unverified 1000-fold change passed persistence and publication checks")


def test_rejected_if_approved_evidence_file_deleted(correction):
    root, p, old = correction
    commit(root)
    apply(root, p)
    commit(root)
    (root / "corrections" / str(DAY) / (identifier(p) + ".json")).unlink()
    with pytest.raises(DataError):
        verify_changes(root)


def test_report_wrong_rev(correction, monkeypatch):
    root, p, old = correction
    report = scan(root)
    report["snapshots"][0]["revision"] = "0" * 64
    f = root.parent / "audit.json"
    atomic_json(f, report)
    monkeypatch.setenv("MARKETCAP_RANK_AUDIT", str(f))
    with pytest.raises(ValueError):
        export_site(root, root.parent / "site")


def test_approved_proof_tampered_on_rollback(correction):
    root, p, old = correction
    commit(root)
    apply(root, p)
    commit(root)
    f = root / "corrections" / str(DAY) / (identifier(p) + ".json")
    atomic_json(f, {"record": {}})
    rp = {
        "record": dict(
            day=str(DAY), base=fingerprint(Store(root).load(DAY)), rollback=identifier(p)
        )
    }
    with pytest.raises(DataError):
        execute(root, rp, identifier(rp))
