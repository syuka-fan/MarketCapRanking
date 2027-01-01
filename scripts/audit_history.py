"""Read-only inspection of all published and held rankings."""

import argparse
import json
from collections import Counter
from pathlib import Path

from marketcap.continuity import compare_ranking, omission_reasons
from marketcap.models import Settings
from marketcap.session_recovery import gaps
from marketcap.storage import Store


def audit(root):
    store = Store(root)
    settings = Settings.read(Path("config/settings.json"))
    previous = None
    rows = []
    previous_set = set()
    for day in store.dates():
        snapshot = store.load(day)
        current = {r["ticker"] for r in snapshot["rankings"]}
        coverage = snapshot.get("coverage") or {}
        if previous:
            gap = previous_set - current
            rows[-1]["returning"] = sorted(current & set(rows[-1]["lost"]))
            comparison = compare_ranking(previous, current, coverage, settings)
        else:
            gap = set()
            comparison = {}
        rows.append(
            dict(
                date=str(day),
                size=len(current),
                lost=sorted(gap),
                reasons=dict(Counter(omission_reasons(coverage).values())),
                missing_top=comparison.get("missing_top", []),
                missing=comparison.get("eligible_missing"),
                held=comparison.get("held"),
                has_coverage=bool(coverage),
            )
        )
        previous_set = current
        previous = snapshot
    return dict(rankings=rows, holds=store.load_holds(), missing_sessions=gaps(store))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    print(json.dumps(audit(parser.parse_args().root), ensure_ascii=False))
