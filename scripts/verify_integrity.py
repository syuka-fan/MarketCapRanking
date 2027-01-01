"""Reject unverified revisions before updating the data branch or Pages."""

import argparse
import hashlib
import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

from restore_held_prices import original_capture

from marketcap.capture import verify_archive
from marketcap.continuity import compare_ranking, complete_evidence
from marketcap.historical import historical_rows, indexed
from marketcap.models import DataError, Settings
from marketcap.price_integrity import verify_document
from marketcap.ranking import rank_instruments
from marketcap.session_recovery import replay_session
from marketcap.storage import Store, json_bytes


def require(condition, message):
    if not condition:
        raise DataError(message)


def read_proof(root, day, kind, key):
    require(len(key) == 64 and all(c in "0123456789abcdef" for c in key), "Invalid revision")
    path = root / "price-evidence" / str(day) / kind / f"{key}.json"
    raw = path.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == key, "Corrupted historical proof")
    return json.loads(raw)


def check_revision(store, day, old, settings):
    snapshot = store.load(day)
    require(
        snapshot["trade_date"] == str(day)
        and snapshot.get("is_final_close", True)
        and not snapshot["is_demo"],
        "Invalid closing snapshot",
    )
    rows = indexed(snapshot["rankings"])
    prices = indexed(snapshot["prices"])
    coverage = snapshot["coverage"]
    require(
        rows.keys() == prices.keys() and complete_evidence(set(rows), coverage),
        "Incomplete ranking evidence",
    )
    require(
        rank_instruments([dict(r) for r in rows.values()]) == snapshot["rankings"],
        "Invalid ranking order",
    )
    dates = store.dates()
    idx = dates.index(day)
    if idx:
        result = compare_ranking(store.load(dates[idx - 1]), set(rows), coverage, settings)
        require(not result["held"], f"{day}: unsafe continuity")
    if not old:
        if proof := coverage.get("session_recovery"):
            require(0 < idx < len(dates) - 1, "Missing adjacent rankings")
            bundle = read_proof(store.root, day, "session", proof["capture"])
            document = json.loads((store.root / "closing-prices" / f"{day}.json").read_text())
            verify_document(store.root, document)
            confirmed = indexed(document["prices"])
            require(document["trade_date"] == str(day), "Mismatched restored trade date")
            replay, _ = replay_session(
                day,
                bundle,
                store.load(dates[idx - 1]),
                store.load(dates[idx + 1]),
                settings,
                confirmed,
            )
            for field in ("rankings", "prices", "securities", "policy"):
                require(replay[field] == snapshot[field], f"{day}: unverified {field}")
            require(
                all(confirmed[t]["close"] == row["close"] for t, row in prices.items()),
                "Restored ranks disagree with confirmed closes",
            )
        return
    old_rows = indexed(old["rankings"])
    old_prices = indexed(old["prices"])
    recovery = coverage.get("recovery")
    for t in old_rows:
        if t not in rows:
            require(not recovery, f"{day}: recovery dropped {t}")
            continue
        require(
            Decimal(old_prices[t]["close"]) == Decimal(prices[t]["close"]),
            f"{day}: changed price {t}",
        )
        if recovery:
            require(
                {**old_rows[t], "rank": rows[t]["rank"]} == rows[t] and old_prices[t] == prices[t],
                f"{day}: modified historical row {t}",
            )
    if not recovery:
        require(not old.get("coverage", {}).get("recovery"), "Historical recovery evidence dropped")
        return
    added = set(rows) - old_rows.keys()
    require(added == recovery["proofs"].keys(), f"{day}: unproven additions")
    bundle = read_proof(store.root, day, "share-universe", recovery["share_revision"])
    require(
        bundle == json.loads((store.root / "bundles" / f"{day}.json").read_text()),
        "Archived share capture differs",
    )
    packets = [
        read_proof(store.root, day, "historical", k) for k in set(recovery["proofs"].values())
    ]
    verified, _ = historical_rows(bundle, settings, day, packets, added)
    require(verified.keys() == added, "Unverified historical evidence")
    confirmed = indexed(
        json.loads((store.root / "closing-prices" / f"{day}.json").read_text())["prices"]
    )
    for t, (fields, p) in verified.items():
        require(
            p["request"] == recovery["proofs"][t]
            and Decimal(p["close"]) == Decimal(prices[t]["close"]) == Decimal(confirmed[t]["close"])
            and all(rows[t].get(k) == v for k, v in fields.items()),
            f"{day}: invalid recovered price or units for {t}",
        )
    following = store.load(dates[idx + 1])
    comparison = compare_ranking(
        snapshot, set(indexed(following["rankings"])), following["coverage"], settings
    )
    require(not comparison["held"], f"{day}: next ranking would be held")
    print(day, "replayed historical additions", len(added))


def verify_changes(root, allow_restore=False):
    store = Store(root)
    settings = Settings.read(Path("config/settings.json"))

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root.parent, text=True)

    files = set(git("diff", "--name-only", "HEAD", "--", root.name).splitlines())
    files.update(git("ls-files", "--others", "--exclude-standard", "--", root.name).splitlines())
    tracked = set(git("ls-tree", "-r", "--name-only", "HEAD", "--", root.name).splitlines())
    archives = set()
    for name in sorted(files):
        rel = Path(name).relative_to(root.name)
        path = root / rel
        exists = name in tracked
        if rel.parts[0] == "share-evidence":
            if exists or len(rel.parts) != 4:
                raise DataError(f"Immutable share evidence modified: {name}")
            if path.parent not in archives:
                verify_archive(path.parent)
                archives.add(path.parent)
            continue
        if (
            exists
            and rel.parts[0] in {"snapshots", "price-evidence", "candidates", "closing-prices"}
            and ("revisions" in rel.parts or rel.parts[0] == "price-evidence")
        ):
            raise DataError(f"Immutable evidence modified: {name}")
        if rel.parts[0] == "closing-prices" and len(rel.parts) == 2:
            data = json.loads(path.read_text())
            require(data["trade_date"] == path.stem, "Price file does not match date")
            verify_document(root, data)
            rows = indexed(data["prices"])
            old = json.loads(git("show", "HEAD:" + name)) if exists else {"prices": []}
            prior = indexed(old["prices"])
            if allow_restore and data.get("quarantined_revision"):
                key = hashlib.sha256(json_bytes(old)).hexdigest()
                require(
                    key == data["quarantined_revision"]
                    and json.loads(
                        (path.parent / "revisions" / path.stem / f"{key}.json").read_text()
                    )
                    == old,
                    "Missing previous revision",
                )
                sealed = indexed(original_capture(root, path.stem)["prices"])
                require(
                    rows.keys() == sealed.keys()
                    and all(all(rows[t][k] == v for k, v in r.items()) for t, r in sealed.items()),
                    "Unproven restoration",
                )
            else:
                require(
                    all(rows.get(t) == r for t, r in prior.items()),
                    f"{name}: removed or changed price",
                )
            require(
                all("source_revision" in rows[t] for t in rows.keys() - prior.keys()),
                "Missing price proof",
            )
        if rel.parts[0] == "snapshots" and path.name == "current.json":
            day = date.fromisoformat(path.parent.name)
            old = None
            if exists:
                key = json.loads(git("show", "HEAD:" + name))["revision"]
                prior = path.parent / "revisions" / key / "snapshot.json"
                old = json.loads(prior.read_text())
            revision = json.loads(path.read_text())["revision"]
            new = store.load(day)
            digest = hashlib.sha256(
                json_bytes({k: v for k, v in new.items() if k != "collected_at"})
            ).hexdigest()
            require(digest == revision, "Snapshot content does not match revision")
            if day in store.dates():
                check_revision(store, day, old, settings)
    print("Validated changed records", len(files))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--allow-held-restore", action="store_true")
    args = parser.parse_args()
    verify_changes(args.root.resolve(), args.allow_held_restore)
