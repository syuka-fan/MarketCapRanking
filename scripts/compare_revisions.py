"""Read-only ticker and price comparison for any two data branch revisions."""

import argparse
import json
import subprocess
from datetime import date
from decimal import Decimal


def compare(before, after, day):
    def prices(rev):
        file = f"{rev}:ticker-v2/closing-prices/{day}.json"
        data = json.loads(subprocess.check_output(["git", "show", "--end-of-options", file]))
        return {r["ticker"]: r["close"] for r in data["prices"]}

    a, b = prices(before), prices(after)
    changed = {
        t: [a[t], b[t]] for t in sorted(a.keys() & b.keys()) if Decimal(a[t]) != Decimal(b[t])
    }
    return dict(
        day=str(day),
        before=before,
        after=after,
        added=sorted(b.keys() - a.keys()),
        removed=sorted(a.keys() - b.keys()),
        changed=changed,
        above_half_cent=sum(
            abs(Decimal(old) - Decimal(new)) > Decimal(".005") for old, new in changed.values()
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("before")
    p.add_argument("after")
    p.add_argument("day", type=date.fromisoformat)
    print(json.dumps(compare(**vars(p.parse_args()))))
