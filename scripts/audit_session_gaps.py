"""Find historical closing captures without checking out or modifying the data branch."""

import argparse
import json
import subprocess
from datetime import date, datetime
from pathlib import PurePosixPath

from marketcap.calendar import NEW_YORK, latest_completed, regular_session_open, sessions


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def capture_window(day, timestamp):
    stamp = datetime.fromisoformat(timestamp)
    if stamp.tzinfo is None:
        return "missing_timezone"
    if regular_session_open(stamp):
        return "intraday"
    if latest_completed(stamp) != day:
        return "wrong_session"
    return "review_required"


def audit(ref):
    head = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    files = set(git("ls-tree", "-r", "--name-only", head, "--", "ticker-v2").splitlines())

    def read(revision, path):
        return json.loads(git("show", f"{revision}:{path}"))

    holds = read(head, "ticker-v2/holds.json") if "ticker-v2/holds.json" in files else {}
    dates = {
        date.fromisoformat(p.parent.name)
        for p in map(PurePosixPath, files)
        if p.match("ticker-v2/snapshots/*/current.json")
        and not holds.get(p.parent.name, {}).get("withhold_existing")
    }
    if not dates:
        raise ValueError("No confirmed ticker-v2 dates found")
    rows = []
    for day in sorted(sessions(min(dates), max(dates)).keys() - dates):
        prices = f"ticker-v2/closing-prices/{day}.json"
        universe = f"ticker-v2/close-requests/{day}_{day}/universe.json"
        document = read(head, prices) if prices in files else None
        captures = []
        for rev in git(
            "log", "--no-renames", "--format=%H", "--diff-filter=AM", head, "--", universe
        ).splitlines():
            timestamp = read(rev, universe)["captured_at"]
            stamp = datetime.fromisoformat(timestamp)
            captures.append(
                {
                    "revision": rev,
                    "new_york": stamp.astimezone(NEW_YORK).isoformat() if stamp.tzinfo else None,
                    "window": capture_window(day, timestamp),
                }
            )
        rows.append(
            {
                "day": str(day),
                "held": str(day) in holds,
                "bundle": f"ticker-v2/bundles/{day}.json" in files,
                "stored_prices": len(document["prices"]) if document else 0,
                "missing_prices": len(document["missing_tickers"])
                if document and "missing_tickers" in document
                else None,
                "captures": captures,
            }
        )
    return {"data_revision": head, "missing_sessions": rows}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ref", nargs="?", default="origin/data")
    print(json.dumps(audit(parser.parse_args().ref), indent=2))
