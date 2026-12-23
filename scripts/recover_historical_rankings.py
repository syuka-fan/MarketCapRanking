"""Replay saved daily batches in an isolated data checkout. Read only without --apply."""

import argparse
import json
from datetime import date
from pathlib import Path

from marketcap.historical import recover
from marketcap.models import Settings

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("days", type=date.fromisoformat, nargs="+")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    settings = Settings.read(Path("config/settings.json"))
    packets = [json.loads(f.read_text()) for f in sorted(args.evidence.glob("*.json"))]
    for day in sorted(set(args.days)):
        print(
            json.dumps(recover(args.data_dir, day, packets, settings, apply=args.apply)), flush=True
        )
