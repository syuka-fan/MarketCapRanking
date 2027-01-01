"""Compare historical counts against published rows without changing the data store."""

import argparse
import json
import sys
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path

from marketcap.calendar import sessions
from marketcap.historical_shares import compare_series, fetch_series
from marketcap.models import Settings
from marketcap.providers.yahoo import YahooProvider
from marketcap.storage import Store

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--provider", choices=["yahoo", "sparcero"], default="yahoo")
    parser.add_argument("tickers", nargs="+")
    args = parser.parse_args()
    days = sessions(args.start, args.end)
    if not days:
        parser.error("No trading days in range")
    settings = Settings.read(Path("config/settings.json"))
    yahoo = YahooProvider(settings, args.root)
    with redirect_stdout(sys.stderr):
        series = {
            t: fetch_series(args.provider, t, args.start, args.end, yahoo)
            for t in sorted(set(args.tickers))
        }
    print(
        json.dumps(
            {
                "provider": args.provider,
                "eligible_for_ranking": False,
                "sessions": compare_series(Store(args.root), days, series),
            },
            indent=2,
        )
    )
