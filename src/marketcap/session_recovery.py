"""Replay a missing session in isolation using its own archived shares and closes."""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from marketcap.calendar import sessions
from marketcap.capture import read_capture
from marketcap.continuity import compare_ranking, complete_evidence
from marketcap.historical import indexed
from marketcap.market_closes import legacy_retry_prices, recent_closes, save_prices
from marketcap.models import DataError
from marketcap.pipeline import collect_day
from marketcap.price_integrity import record, same_close, validate_row, verify_document
from marketcap.providers.yahoo import YahooProvider, select_universe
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


def replay_session(day, bundle, before, after, settings, prior):
    evidence = bundle["closing_prices"]
    prices = indexed(evidence["prices"])
    actions = {q["symbol"] for q in bundle["quotes"] if q.get("corporateActions")}
    for t, row in prices.items():
        validate_row(str(day), t, row)
        if t not in prior:
            continue
        old = prior[t]
        for key in ("listing", "instrument_type"):
            if old.get(key) != row.get(key):
                raise DataError(f"{t}: conflicting stored {key}")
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


def recover_session(root, directory, day, settings, *, apply=False, legacy=False):
    label = str(day)
    store = Store(root)
    path = root / "bundles" / f"{day}.json"
    if (
        label not in gaps(store)
        or store.has_snapshot(day)
        or label in store.load_holds()
        or path.exists()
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
        key = record(root, label, "session", bundle)
        if prices.keys() <= prior.keys():
            # A replay isn't a new fetch. Preserve existing fetch diagnostics verbatim.
            confirmed = {t: prior[t] for t in prices}
        else:
            confirmed = save_prices(root, label, incoming, report, universe)
        if confirmed.keys() != prices.keys():
            raise DataError("Conflicting recovery prices")
        bundle["closing_prices"]["prices"] = list(confirmed.values())
        snapshot["coverage"]["session_recovery"] = {"manifest_sha256": digest, "capture": key}
        atomic_json(path, bundle)
        atomic_json(root / "coverage" / f"{day}.json", snapshot["coverage"])
        store.save(snapshot, raw)
    return result
