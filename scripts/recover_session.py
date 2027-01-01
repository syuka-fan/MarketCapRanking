"""Replay a trusted Actions closing artifact in an isolated data checkout."""

import argparse
import json
from datetime import date
from pathlib import Path

from marketcap.models import Settings
from marketcap.session_recovery import recover_session

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data_dir", type=Path)
    parser.add_argument("artifact", type=Path)
    parser.add_argument("day", type=date.fromisoformat)
    parser.add_argument(
        "--legacy",
        action="store_true",
        help="Read the ticker-v2 directory of a trusted historical data commit",
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    settings = Settings.read(Path("config/settings.json"))
    print(
        json.dumps(
            recover_session(
                args.data_dir,
                args.artifact,
                args.day,
                settings,
                apply=args.apply,
                legacy=args.legacy,
            )
        )
    )
