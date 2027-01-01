"""Replay a missing session in isolation using its own archived shares and closes."""

import fcntl
import hashlib
import json
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from marketcap.calendar import sessions
from marketcap.capture import preserve_capture, read_capture
from marketcap.continuity import compare_ranking, complete_evidence
from marketcap.historical import indexed
from marketcap.market_closes import legacy_retry_prices, recent_closes, save_prices
from marketcap.models import DataError
from marketcap.pipeline import collect_day
from marketcap.price_integrity import record, same_close, validate_row, verify_document
from marketcap.providers.yahoo import YahooProvider, listing_identity, select_universe
from marketcap.storage import Store, atomic_json, json_bytes


def gaps(store):
    dates = store.dates()
    if not dates:
        return []
    return sorted(str(day) for day in sessions(dates[0], dates[-1]).keys() - set(dates))


def legacy_capture(directory, day, settings):
    """Read a single trusted data revision predating Actions recovery artifacts."""
    label = str(day)
    requests = directory / "close-requests" / f"{day}_{day}"
    bundle = json.loads((requests / "universe.json").read_text())
    report = json.loads((directory / "close-status.json").read_text())
    document = json.loads((directory / "closing-prices" / f"{day}.json").read_text())
    if (
        report["state"] not in {"ok", "partial"}
        or report["trade_dates"] != [label]
        or report["universe_captured_at"] != bundle["captured_at"]
        or document["trade_date"] != label
        or report.get("price_conflicts")
        or report["missing_by_date"][label] != document["missing_in_latest_fetch"]
    ):
        raise DataError("Inconsistent legacy session")
    verify_document(directory, document)
    evidence = {
        "trade_date": label,
        "universe_captured_at": bundle["captured_at"],
        "verified_at": report["completed_at"],
        "batch_issues": report.get("failed_tickers", {}),
    }
    selected, listings, _ = select_universe(bundle, settings)
    listings = {
        t: row
        for t, row in listings.items()
        if row["exchange"] in settings.exchanges and row["security_type"] in settings.security_types
    }
    types = {t: "ETF" if row["security_type"] == "ETF" else "EQUITY" for t, row in listings.items()}
    # Older files retain rows for listings that disappeared between captures.
    current = listings.keys() - set(report["missing_by_date"][label])
    if (
        len(current) != report["counts_by_date"][label]
        or not current <= indexed(document["prices"]).keys()
    ):
        raise DataError("Legacy quote coverage does not match the directory")
    valid = legacy_retry_prices(requests, day, evidence, types, listings)
    normalized = {**bundle, "quotes": [selected.get(q["symbol"], q) for q in bundle["quotes"]]}
    regular = recent_closes(normalized, day, types, listings)
    valid.update((t, "yahoo_regular_close", price) for t, price in regular.items())
    evidence["prices"] = [
        row
        for row in document["prices"]
        if row["ticker"] in current and (row["ticker"], row["price_basis"], row["close"]) in valid
    ]
    # The screener can otherwise fall back to unverified or stale quotes.
    excluded = sorted(listings.keys() - indexed(evidence["prices"]).keys())
    capture = {
        **bundle,
        "trade_date": label,
        "closing_prices": evidence,
        "legacy_unverified": excluded,
    }
    return capture, hashlib.sha256(json_bytes({"report": report, "capture": capture})).hexdigest()


def compatible_identity(old, listing, left, right, incoming=None):
    kind = listing["security_type"]
    expected = "ETF" if kind == "ETF" else "EQUITY"
    if (
        not left
        or not right
        or not (
            left["security_id"] == right["security_id"]
            and left["company_id"] == right["company_id"]
            and left["exchange"] == right["exchange"] == listing["exchange"]
            and left["share_type"] == right["share_type"] == kind
            and left["company_name"]
            == right["company_name"]
            == old.get("company_name")
            == listing["display_name"]
        )
    ):
        return False
    for item in (old, incoming or {}):
        if (
            item.get("listing", listing_identity(listing)) != listing_identity(listing)
            or item.get("instrument_type", expected) != expected
            or item.get("company_name", listing["display_name"]) != listing["display_name"]
        ):
            return False
    return True


def replay_session(day, bundle, before, after, settings, prior):
    evidence = bundle["closing_prices"]
    prices = indexed(evidence["prices"])
    actions = {q["symbol"] for q in bundle["quotes"] if q.get("corporateActions")}
    left, right = indexed(before["securities"]), indexed(after["securities"])
    listings = None
    for t, row in prices.items():
        validate_row(str(day), t, row)
        if t not in prior:
            continue
        old = prior[t]
        for key in ("listing", "instrument_type"):
            if key in old and old[key] != row.get(key):
                raise DataError(f"{t}: conflicting stored {key}")
        if "listing" not in old or "instrument_type" not in old:
            # The actual closing directory is required. Neighbors only corroborate it.
            if listings is None:
                _, listings, _ = select_universe(bundle, settings)
            listing = listings.get(t)
            if not listing or not compatible_identity(old, listing, left.get(t), right.get(t), row):
                raise DataError(f"{t}: unverified legacy identity")
        if old["close"] != row["close"]:
            if t in actions or not same_close(old["close"], row["close"]):
                raise DataError(f"{t}: conflicting stored close")
            prices[t] = {**row, "close": old["close"]}
    bundle = {**bundle, "closing_prices": {**evidence, "prices": list(prices.values())}}
    if "legacy_unverified" in bundle:
        bundle["closing_prices"]["price_conflicts"] = bundle["legacy_unverified"]
    with TemporaryDirectory() as temp:
        stage = Path(temp)
        baseline = Store(stage)
        baseline.save(before, {})
        atomic_json(stage / "bundles" / f"{day}.json", bundle)
        provider = YahooProvider(settings, stage, require_dated_prices=True)
        snapshot, raw = collect_day(provider, settings, baseline, day, datetime.now(UTC))
        flagged = snapshot["coverage"].get("share_changes", {})
        blocked = sorted(t for t, change in flagged.items() if change["blocked"])
        if blocked:
            raise DataError(f"{day}: unresolved share changes: {', '.join(blocked)}")
        ranked = indexed(snapshot["prices"])
        if not ranked or not ranked.keys() <= prices.keys():
            raise DataError("Missing dated confirmation for ranked prices")
        for t, row in ranked.items():
            if row["close"] != prices[t]["close"]:
                raise DataError(f"{t}: inconsistent replay price")
        comparison = compare_ranking(
            snapshot, set(indexed(after["rankings"])), after["coverage"], settings
        )
        if comparison["held"]:
            raise DataError(f"Unsafe continuity with {after['trade_date']}")
        return snapshot, raw


def pending_commit(root, label):
    return root / "recovery" / f"{label}.pending.json"


@contextmanager
def recovery_lock(root):
    with ExitStack() as stack:
        for name in (".lock", ".closes.lock"):
            lock = stack.enter_context((root / name).open("a"))
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise DataError("Collection or recovery already running") from exc
        yield


def finish_commit(store, day):
    """A crash after the final pointer write must not leave a permanent block."""
    journal = pending_commit(store.root, str(day))
    if not journal.exists() or not store.has_snapshot(day):
        return False
    intent = json.loads(journal.read_bytes())
    bundle = store.root / "bundles" / f"{day}.json"
    snapshot = store.load(day)
    proof = snapshot["coverage"].get("session_recovery")
    if (
        not proof
        or intent != {**proof, "bundle": hashlib.sha256(bundle.read_bytes()).hexdigest()}
        or snapshot["trade_date"] != str(day)
    ):
        raise DataError("Mismatched recovery completion")
    journal.unlink()
    return True


def recover_session(root, directory, day, settings, *, apply=False, legacy=False):
    if not apply:
        return _recover_session(root, directory, day, settings, False, legacy)
    with recovery_lock(root):
        store = Store(root)
        if finish_commit(store, day):
            snapshot = store.load(day)
            return {
                "trade_date": str(day),
                "ranked": len(snapshot["rankings"]),
                "manifest_sha256": snapshot["coverage"]["session_recovery"]["manifest_sha256"],
                "applied": True,
            }
        return _recover_session(root, directory, day, settings, True, legacy)


def _recover_session(root, directory, day, settings, apply, legacy):
    label = str(day)
    journal = pending_commit(root, label)
    store = Store(root)
    path = root / "bundles" / f"{day}.json"
    if (
        label not in gaps(store)
        or store.has_snapshot(day)
        or label in store.load_holds()
        or (path.exists() and not journal.exists())
    ):
        raise DataError("Expected an empty trading session between confirmed rankings")
    dates = store.dates()
    previous = max(d for d in dates if d < day)
    following = min(d for d in dates if d > day)
    before, after = store.load(previous), store.load(following)
    for neighbor in (before, after):
        if (
            neighbor["source"] != "yahoo"
            or neighbor["is_demo"]
            or not neighbor.get("is_final_close", True)
            or neighbor["policy"] != settings.policy()
            or not complete_evidence(set(indexed(neighbor["rankings"])), neighbor["coverage"])
        ):
            raise DataError("Incompatible or incomplete neighboring ranking")

    bundle, digest = (
        legacy_capture(directory, day, settings) if legacy else read_capture(directory, label)
    )
    pending = json.loads(journal.read_bytes()) if journal.exists() else None
    if pending is not None and (
        pending["manifest_sha256"] != digest
        or pending["capture"] != hashlib.sha256(json_bytes(bundle)).hexdigest()
        or (path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() != pending["bundle"])
    ):
        raise DataError("Recovery inputs changed since interrupted commit")
    evidence = bundle["closing_prices"]
    prices = indexed(evidence["prices"])
    # The original runner's revision pointers refer to a different checkout.
    # Preserve the complete capture and seal fresh local proofs on import.
    incoming = {
        t: {k: v for k, v in row.items() if k != "source_revision"} for t, row in prices.items()
    }
    saved = root / "closing-prices" / f"{day}.json"
    prior = {}
    if saved.exists():
        document = json.loads(saved.read_text())
        if document["trade_date"] != label:
            raise DataError("Wrong price date")
        verify_document(root, document)
        prior = indexed(document["prices"])

    report = {
        "updated_dates": [],
        "attempted_at": bundle["captured_at"],
        "completed_at": evidence["verified_at"],
    }
    snapshot, raw = replay_session(day, bundle, before, after, settings, prior)
    ranked = indexed(snapshot["prices"])
    universe = (
        set(prices)
        | set(snapshot["coverage"]["unquoted_tickers"])
        | {r["ticker"] for r in snapshot["coverage"]["excluded_quotes"]}
    )
    result = {
        "trade_date": label,
        "ranked": len(ranked),
        "manifest_sha256": digest,
        "applied": apply,
    }
    if legacy:
        result["unverified_tickers"] = len(bundle["legacy_unverified"])
    if apply:
        proof = {"manifest_sha256": digest}
        if legacy:
            report_doc = json.loads((directory / "close-status.json").read_bytes())
            if (
                hashlib.sha256(json_bytes({"report": report_doc, "capture": bundle})).hexdigest()
                != digest
            ):
                raise DataError("Legacy report changed during recovery")
            proof["legacy_report"] = record(root, label, "legacy-report", report_doc)
        else:
            archive = preserve_capture(root, directory)
            if (
                archive is None
                or archive.name != digest
                or read_capture(archive, label)[0] != bundle
            ):
                raise DataError("Closing archive changed during recovery")
        key = record(root, label, "session", bundle)
        proof["capture"] = key
        if prices.keys() <= prior.keys():
            # A replay isn't a new fetch. Preserve existing fetch diagnostics verbatim.
            confirmed = {t: prior[t] for t in prices}
        else:
            confirmed = save_prices(root, label, incoming, report, universe)
        if confirmed.keys() != prices.keys():
            raise DataError("Conflicting recovery prices")
        bundle["closing_prices"]["prices"] = [confirmed[t] for t in prices]
        snapshot["coverage"]["session_recovery"] = proof
        # Only a matching interrupted transaction may reuse an existing bundle.
        intent = {**proof, "bundle": hashlib.sha256(json_bytes(bundle)).hexdigest()}
        if pending is not None and pending != intent:
            raise DataError("Interrupted recovery differs from confirmed evidence")
        atomic_json(journal, intent)
        atomic_json(path, bundle)
        atomic_json(root / "coverage" / f"{day}.json", snapshot["coverage"])
        store.save(snapshot, raw)
        journal.unlink()
    return result
