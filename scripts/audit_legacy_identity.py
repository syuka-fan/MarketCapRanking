"""Count legacy price identities corroborated by a directory and both adjacent rankings.

An intraday directory can help triage old rows but can never confirm a ranking.
"""

import argparse
import json
from datetime import date, datetime
from pathlib import Path

from marketcap.calendar import latest_completed, regular_session_open
from marketcap.historical import indexed
from marketcap.models import Settings
from marketcap.providers.yahoo import select_universe
from marketcap.session_recovery import compatible_identity, gaps
from marketcap.storage import Store


def audit(store, settings):
    dates = store.dates()
    for label in gaps(store):
        path = store.root / "closing-prices" / f"{label}.json"
        if not path.exists():
            continue
        old = [
            r
            for r in json.loads(path.read_bytes())["prices"]
            if "listing" not in r or "instrument_type" not in r
        ]
        if not old:
            continue
        directory = store.root / "close-requests" / f"{label}_{label}" / "universe.json"
        if not directory.exists():
            yield {"day": label, "legacy": len(old), "directory": "missing"}
            continue
        day = date.fromisoformat(label)
        bundle = json.loads(directory.read_bytes())
        stamp = datetime.fromisoformat(bundle["captured_at"])
        _, listings, _ = select_universe(bundle, settings)
        before = indexed(store.load(max(d for d in dates if d < day))["securities"])
        after = indexed(store.load(min(d for d in dates if d > day))["securities"])
        unresolved = []
        for row in old:
            t = row["ticker"]
            if t not in listings or not compatible_identity(
                row, listings[t], before.get(t), after.get(t)
            ):
                unresolved.append(t)
        yield {
            "day": label,
            "legacy": len(old),
            "directory": stamp.isoformat(),
            "closing_window": latest_completed(stamp) == day and not regular_session_open(stamp),
            "identity_matches": len(old) - len(unresolved),
            "unresolved": unresolved,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    settings = Settings.read(Path("config/settings.json"))
    print(json.dumps(list(audit(Store(args.root), settings)), indent=2))
