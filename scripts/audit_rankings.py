"""Write a standalone audit outside of the operational tree."""

import argparse
from pathlib import Path

from marketcap.historical_audit import scan
from marketcap.storage import atomic_json

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("root", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--require-baseline", action="store_true")
    a = p.parse_args()
    if a.output.resolve().is_relative_to(a.root.resolve()):
        p.error("Choose a separate output directory")
    report = scan(a.root)
    if a.require_baseline:
        import json

        required = set(json.loads(Path("config/confirmed_baseline.json").read_bytes()))
        if required.difference(s["day"] for s in report["snapshots"]):
            raise ValueError("Missing confirmed baseline dates")
    atomic_json(a.output, report)
    print(report["counts"], report["reappearances"], report["gaps"])
