import hashlib
import json
import subprocess
from copy import deepcopy

import pytest
from data_branch import persist
from test_adversarial_release import commit
from test_ranking_audit import DAY
from test_ranking_audit import correction as correction
from verify_integrity import check_revision, verify_changes
from verify_site import verify

from marketcap.correction import deny, execute, identifier, verify_history
from marketcap.export import export_site
from marketcap.historical_audit import price_differences, scan
from marketcap.models import DataError
from marketcap.providers.yahoo import direct_units
from marketcap.storage import Store, atomic_json, json_bytes, save_bundle


def test_new_session_offline_replay(correction, settings):
    root, _, _ = correction
    check_revision(Store(root), DAY, None, settings)


@pytest.mark.parametrize("field", ["company_name", "shares_captured_at", "shares_source", "source"])
def test_new_session_recomputed_fields(correction, settings, field):
    root, _, snap = correction
    store = Store(root)
    row = snap["rankings"][0]
    row[field] = "unverified"
    store.save(snap, {})
    with pytest.raises(DataError):
        check_revision(store, DAY, None, settings)


@pytest.mark.parametrize("state", ["revoked", "rejected"])
def test_denials_are_final_and_immutable(correction, state):
    root, packet, old = correction
    commit(root)
    key = identifier(packet)
    deny(root, packet, state, "operator", "wrong date")
    verify_changes(root)
    commit(root)
    with pytest.raises(DataError, match="revoked"):
        execute(root, packet, key)
    assert Store(root).load(DAY) == old
    (root / "approval-denials" / str(DAY) / f"{key}.json").unlink()
    with pytest.raises(DataError, match="Immutable"):
        verify_changes(root)


def test_no_denial_after_application(correction):
    root, packet, _ = correction
    execute(root, packet, identifier(packet))
    with pytest.raises(DataError, match="already recorded"):
        deny(root, packet, "revoked", "actor", "rollback required")


@pytest.mark.parametrize("after", [False, True])
def test_only_pending_packet_can_resume(correction, monkeypatch, after):
    root, packet, _ = correction
    key = identifier(packet)
    original = Store.save

    def interrupted(store, *args):
        if after:
            original(store, *args)
        raise OSError("power failure")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "save", interrupted)
        with pytest.raises(OSError):
            execute(root, packet, key)
    with pytest.raises(DataError, match="Interrupted"):
        scan(root)
    other = deepcopy(packet)
    other["record"]["reason"] = "different"
    with pytest.raises(DataError, match="Conflicting"):
        execute(root, other, identifier(other))
    execute(root, packet, key)
    assert verify_history(root, Store(root).load(DAY))["approval"] == key
    with pytest.raises(DataError, match="consumed"):
        execute(root, packet, key)


@pytest.mark.parametrize("mutation", ["append", "extra", "remove", "index"])
def test_sealed_publication(correction, mutation):
    root, _, _ = correction
    dest = root.parent / "site"
    export_site(root, dest)
    key = verify(str(dest))["publication_id"]
    path = dest / "manifest.json"
    if mutation == "append":
        path.write_bytes(path.read_bytes() + b" ")
    elif mutation == "extra":
        (dest / "unexpected.csv").touch()
    elif mutation == "remove":
        next((dest / "instruments").iterdir()).unlink()
    else:
        index = json.loads((dest / "index.json").read_bytes())
        atomic_json(dest / "index.json", dict(index, extra=True))
    with pytest.raises((AssertionError, FileNotFoundError)):
        verify(str(dest), key)


def test_ci_digest_blocks_modified_audit(correction, monkeypatch):
    root, _, _ = correction
    report = scan(root)
    path = root.parent / "audit.json"
    monkeypatch.setenv("MARKETCAP_RANK_AUDIT", str(path))
    monkeypatch.setenv("MARKETCAP_AUDIT_SHA256", hashlib.sha256(json_bytes(report)).hexdigest())
    atomic_json(path, dict(report, provider_comparisons=[], extra=True))
    with pytest.raises(ValueError, match="Untrusted"):
        export_site(root, root.parent / "site")


def test_exact_reviewed_price_set():
    doc = {"trade_date": str(DAY), "prices": [{"ticker": "AAA", "close": "2"}]}
    diff = {"AAA": ["1", "2"]}
    anchor = {"price_difference_sha256": hashlib.sha256(json_bytes(diff)).hexdigest()}
    assert price_differences({"AAA": "1"}, doc, anchor) == diff
    with pytest.raises(DataError):
        price_differences({"AAA": "3"}, doc, anchor)


@pytest.mark.parametrize(
    "field,value",
    [
        ("currency", "KRW"),
        ("exchange", "NYQ"),
        ("quoteType", "ETF"),
        ("shares_captured_at", "2001-01-01T00:00:00+00:00"),
    ],
)
def test_direct_observation_requires_same_listing_and_time(now, field, value):
    quote = dict(currency="USD", exchange="NMS", quoteType="EQUITY", sharesOutstanding=10)
    assert direct_units(quote, "XNAS", "CS", now) == 10
    quote[field] = value
    assert direct_units(quote, "XNAS", "CS", now) is None


def test_sealed_capture_detects_rewrite(tmp_path, monkeypatch):
    root = tmp_path / "ticker-v2"
    root.mkdir()
    atomic_json(root / "status.json", {})
    commit(root)
    monkeypatch.setenv("MARKETCAP_SEALS", str(tmp_path / "seals"))
    path = root / "bundles" / f"{DAY}.json"
    save_bundle(path, {"units": 12})
    verify_changes(root)
    atomic_json(path, {"units": 12000})
    with pytest.raises(DataError, match="collector"):
        verify_changes(root)


def test_data_mutation_after_verification(tmp_path):
    root = tmp_path / "ticker-v2"
    root.mkdir()
    path = root / "status.json"
    path.touch()
    commit(root)
    tree = subprocess.check_output(["git", "write-tree"], cwd=tmp_path, text=True).strip()
    path.write_text("changed")
    with pytest.raises(RuntimeError, match="tree"):
        persist(tmp_path, tree)
