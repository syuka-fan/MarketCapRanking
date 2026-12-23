"""Regression report for the six December captures, without fetching or updating refs."""

import json
import subprocess

from compare_revisions import compare

if __name__ == "__main__":
    revisions = ["ea431e8", "56dbcf5", "e20e673", "433e5f6", "e978780", "b024bd7"]
    for i, rev in enumerate(revisions):

        def read(name, ref=rev):
            return json.loads(
                subprocess.check_output(["git", "show", f"{ref}:ticker-v2/{name}.json"])
            )

        h = read("holds")["2026-12-22"]
        cl = read("close-status")
        changes = compare(revisions[i - 1], rev, "2026-12-22") if i else {}
        print(
            json.dumps(
                dict(
                    revision=rev,
                    missing=h["eligible_missing"],
                    candidate=h.get("candidate_revision"),
                    error=cl.get("error"),
                    above_half_cent=changes.get("above_half_cent"),
                )
            )
        )
