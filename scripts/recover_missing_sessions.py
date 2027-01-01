"""Review historical gaps, replaying only a unique, sealed closing archive per date."""

import argparse
import json
import os
from datetime import date
from pathlib import Path

from marketcap.capture import preserve_capture, verify_archive
from marketcap.models import DataError, Settings
from marketcap.session_recovery import (
    finish_commit,
    gaps,
    pending_commit,
    recover_session,
    recovery_lock,
)
from marketcap.storage import Store


def inspect_gap(store, day):
    root = store.root
    path = root / "closing-prices" / f"{day}.json"
    prices = json.loads(path.read_bytes()) if path.exists() else {}
    archives = sorted((root / "share-evidence" / day).glob("*/manifest.json"))
    states = [verify_archive(p.parent) for p in archives]
    candidates = [p.parent for p, s in zip(archives, states, strict=True) if s == "review_required"]
    if day in store.load_holds() or store.has_snapshot(date.fromisoformat(day)):
        status = "held"
    elif (root / "bundles" / f"{day}.json").exists() and not pending_commit(root, day).exists():
        status = "existing_bundle"
    elif "conflict" in states:
        status = "conflict"
    elif len(candidates) > 1:
        status = "multiple_captures"
    elif candidates:
        status = "review_required"
    elif archives:
        status = "missing_prices"
    else:
        status = "missing_share_capture"
    return {
        "day": day,
        "status": status,
        "stored_prices": len(prices.get("prices", [])),
        "missing_prices": len(prices["missing_tickers"]) if "missing_tickers" in prices else None,
        "archives": len(archives),
    }, candidates


def recover_all(root, settings, apply=False):
    store = Store(root)
    if apply:
        with recovery_lock(root):
            for marker in (root / "recovery").glob("*.pending.json"):
                finish_commit(store, date.fromisoformat(marker.name.removesuffix(".pending.json")))
    results = []
    for day in gaps(store):
        result, candidates = inspect_gap(store, day)
        results.append(result)
        if result["status"] != "review_required":
            continue
        args = root, candidates[0], date.fromisoformat(day), settings
        try:
            preview = recover_session(*args)
        except DataError as exc:
            result.update(status="deferred", reason=str(exc))
            continue
        # Never suppress errors during writes. Integrity verification gates publication.
        if apply:
            preview = recover_session(*args, apply=True)
        result.update(status="recovered" if apply else "eligible", ranked=preview["ranked"])
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--capture", type=Path, help="Current trusted runner directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.capture:
        if not args.apply:
            parser.error("--capture requires --apply")
        saved = preserve_capture(args.root, args.capture)
        if saved:
            print("Archived", saved)
            if not (saved / "closes.json").exists():
                print("::warning::Closing capture incomplete; preserved share evidence only")
    rows = recover_all(args.root, Settings.read(Path("config/settings.json")), args.apply)
    print(json.dumps(rows, indent=2))
    if rows and os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            print("### Historical ranking recovery\n", file=summary)
            print("| Session | Stored closes | Missing closes | Archives | Result |", file=summary)
            print("|---|---:|---:|---:|---|", file=summary)
            for r in rows:
                missing = r["missing_prices"] if r["missing_prices"] is not None else "unknown"
                print(
                    f"| {r['day']} | {r['stored_prices']} | {missing} | "
                    f"{r['archives']} | {r['status']} |",
                    file=summary,
                )
