"""Quarantine legacy intraday prices for a held session using its sealed pre-open capture."""

import argparse
import hashlib
import json
from datetime import date, datetime
from pathlib import Path

from marketcap.calendar import latest_completed, regular_session_open
from marketcap.market_closes import save_prices
from marketcap.models import DataError
from marketcap.price_integrity import verify_document
from marketcap.storage import Store, atomic_json, json_bytes


def original_capture(root, day):
    store = Store(root)
    hold = store.load_holds()[day]
    if not hold.get("candidate_revision") or date.fromisoformat(day) in store.dates():
        raise DataError("Expected a withheld date with immutable closing evidence")
    bundle = store.load_candidate(day)["bundle"]
    evidence = bundle["closing_prices"]
    stamp = datetime.fromisoformat(evidence["verified_at"])
    captured = datetime.fromisoformat(bundle["captured_at"])
    if (
        evidence["trade_date"] != day
        or evidence["universe_captured_at"] != bundle["captured_at"]
        or captured > stamp
        or any(
            regular_session_open(t) or str(latest_completed(t)) != day for t in (stamp, captured)
        )
    ):
        raise DataError("Not a pre-open closing capture")
    verify_document(root, evidence)
    return evidence


def restore(root, day, apply):
    evidence = original_capture(root, day)
    path = root / "closing-prices" / f"{day}.json"
    original = json.loads(path.read_text())
    if any("source_revision" in r for r in original["prices"]):
        raise DataError("Cannot restore over verified price records")
    verify_document(root, original)
    rows = {r["ticker"]: r for r in evidence["prices"]}
    ticks = {r["ticker"] for r in original["prices"]} | set(original["missing_tickers"])
    if not rows.keys() <= ticks:
        raise DataError("Unexpected tickers in capture")
    key = hashlib.sha256(json_bytes(original)).hexdigest()
    print(
        day, "retained", len(rows), "quarantined", len(original["prices"]) - len(rows), "prior", key
    )
    if not apply:
        return
    atomic_json(path.parent / "revisions" / day / f"{key}.json", original)
    # Build the replacement separately, then atomically promote the verified file.
    import tempfile

    with tempfile.TemporaryDirectory(dir=root) as folder:
        tmp = Path(folder)
        report = {
            "attempted_at": evidence["verified_at"],
            "universe_captured_at": evidence["universe_captured_at"],
            "updated_dates": [],
        }
        save_prices(tmp, day, rows, report, sorted(ticks))
        for f in (tmp / "price-evidence").rglob("*.json"):
            atomic_json(root / f.relative_to(tmp), json.loads(f.read_text()))
        result = json.loads((tmp / "closing-prices" / path.name).read_text())
        result["restored_capture"] = Store(root).load_holds()[day]["candidate_revision"]
        result["quarantined_revision"] = key
        verify_document(root, result)
        atomic_json(path, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    restore(args.root, str(args.day), args.apply)
