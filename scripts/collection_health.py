"""Count consecutive scheduled attempts that reached the verified data checkout."""

import argparse
import json
from pathlib import Path

from marketcap.storage import atomic_json


def update(root, attempt, decision):
    path = root / "collection-health.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    if old.get("attempt") == attempt:
        return
    atomic_json(
        path,
        {
            "attempt": attempt,
            "consecutive_errors": old.get("consecutive_errors", 0) + 1
            if decision == "error"
            else 0,
            "consecutive_holds": old.get("consecutive_holds", 0) + 1 if decision == "held" else 0,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("attempt")
    parser.add_argument("decision")
    args = parser.parse_args()
    update(args.root, args.attempt, args.decision or "error")
