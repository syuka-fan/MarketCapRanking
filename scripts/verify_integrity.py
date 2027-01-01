"""Reject unverified revisions before updating the data branch or Pages."""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

from restore_held_prices import original_capture

from marketcap.capture import read_capture, verify_archive
from marketcap.continuity import compare_ranking, complete_evidence
from marketcap.correction import identifier, propose, verify_history
from marketcap.historical import historical_rows, indexed
from marketcap.models import DataError, Settings
from marketcap.price_integrity import verify_document
from marketcap.ranking_evidence import verify_replay
from marketcap.session_recovery import replay_session
from marketcap.share_integrity import validate_snapshot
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
    if old:
        for t, price in indexed(old["prices"]).items():
            require(
                t in prices and Decimal(prices[t]["close"]) == Decimal(price["close"]),
                f"{day}: changed price {t}",
            )
    validate_snapshot(snapshot, old)
    dates = store.dates()
    idx = dates.index(day)
    if idx:
        result = compare_ranking(store.load(dates[idx - 1]), set(rows), coverage, settings)
        require(not result["held"], f"{day}: unsafe continuity")
    if not old:
        if any((store.root / "price-evidence" / str(day) / "session").glob("*.json")):
            require(coverage.get("session_recovery"), "Missing recovery provenance")
        if proof := coverage.get("session_recovery"):
            require(0 < idx < len(dates) - 1, "Missing adjacent rankings")
            bundle = read_proof(store.root, day, "session", proof["capture"])
            digest = proof["manifest_sha256"]
            require(
                len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
                "Invalid recovery manifest",
            )
            if "legacy_report" in proof:
                report = read_proof(store.root, day, "legacy-report", proof["legacy_report"])
                require(
                    "legacy_unverified" in bundle
                    and hashlib.sha256(
                        json_bytes({"report": report, "capture": bundle})
                    ).hexdigest()
                    == digest,
                    "Wrong legacy manifest",
                )
            else:
                archive = store.root / "share-evidence" / str(day) / digest
                require(
                    (archive / "manifest.json").is_file()
                    and verify_archive(archive) == "review_required",
                    "Missing or conflicting recovery manifest",
                )
                original, key = read_capture(archive, str(day))
                require(key == digest and original == bundle, "Manifest and session input differ")
            document = json.loads((store.root / "closing-prices" / f"{day}.json").read_text())
            verify_document(store.root, document)
            confirmed = indexed(document["prices"])
            require(document["trade_date"] == str(day), "Mismatched restored trade date")
            restored = json.loads((store.root / "bundles" / f"{day}.json").read_bytes())
            expected = {
                **bundle["closing_prices"],
                "prices": [confirmed[r["ticker"]] for r in bundle["closing_prices"]["prices"]],
            }
            require(restored == {**bundle, "closing_prices": expected}, "Restored bundle differs")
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
        else:
            verify_replay(store, day, None, settings)
        return
    old_rows = indexed(old["rankings"])
    old_prices = indexed(old["prices"])
    recovery = coverage.get("recovery")
    require(
        coverage.get("session_recovery") == old["coverage"].get("session_recovery"),
        "Changed session recovery evidence",
    )
    securities = indexed(snapshot["securities"])
    old_securities = indexed(old["securities"])
    for t in old_rows:
        require(
            t in rows
            and all(
                old_rows[t][key] == rows[t][key]
                for key in ("issuer_id", "instrument_id", "security_type")
            )
            and old_securities[t]["exchange"] == securities[t]["exchange"]
            and Decimal(old_rows[t]["shares_outstanding"])
            == Decimal(rows[t]["shares_outstanding"]),
            f"{day}: changed identity or shares {t}",
        )
        require(
            {**old_rows[t], "rank": rows[t]["rank"]} == rows[t]
            and old_securities[t] == securities[t]
            and old_prices[t] == prices[t],
            f"{day}: changed confirmed fields for {t}",
        )
        if recovery:
            require(
                {**old_rows[t], "rank": rows[t]["rank"]} == rows[t] and old_prices[t] == prices[t],
                f"{day}: modified historical row {t}",
            )
    if not recovery:
        require(not old.get("coverage", {}).get("recovery"), "Historical recovery evidence dropped")
        verify_replay(store, day, old, settings)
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


def verify_changes(root, allow_restore=False, approval=None):
    store = Store(root)
    settings = Settings.read(Path("config/settings.json"))

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root.parent, text=True)

    files = set(git("diff", "--name-only", "HEAD", "--", root.name).splitlines())
    files.update(git("ls-files", "--others", "--exclude-standard", "--", root.name).splitlines())
    tracked = set(git("ls-tree", "-r", "--name-only", "HEAD", "--", root.name).splitlines())
    require(not any((root / "recovery").glob("*.pending.json")), "Unfinished session recovery")
    holds_path = f"{root.name}/holds.json"
    old_holds = json.loads(git("show", "HEAD:" + holds_path)) if holds_path in tracked else {}
    for label, hold in store.load_holds().items():
        if (
            hold.get("withhold_existing")
            and not old_holds.get(label, {}).get("withhold_existing")
            and f"{root.name}/snapshots/{label}/current.json" in tracked
        ):
            previous = [d for d in store.dates() if str(d) < label]
            pos = store.load(date.fromisoformat(label))
            ranked = set(indexed(pos["rankings"]))
            require(
                not complete_evidence(ranked, pos.get("coverage"))
                or (
                    previous
                    and compare_ranking(
                        store.load(previous[-1]), ranked, pos["coverage"], settings
                    )["held"]
                ),
                f"{label}: cannot hide a valid confirmed ranking",
            )
    require(not any((root / "corrections").glob("*/pending.json")), "Incomplete approval")
    if approval:
        pointers = [
            n
            for n in files
            if n.startswith(f"{root.name}/snapshots/") and n.endswith("/current.json")
        ]
        require(len(pointers) == 1, "One approved revision required")
        directory = Path(pointers[0]).parent
        label = directory.name
        active = json.loads((root.parent / pointers[0]).read_bytes())["revision"]
        folder = f"{root.name}/corrections/{label}"
        proof = f"{folder}/{approval}.json"
        decisions = [n for n in files if n.startswith(folder + "/ledger/")]
        require(len(decisions) == 1 and proof in files, "Missing new approval record")
        allowed = {
            proof,
            decisions[0],
            pointers[0],
            f"{root.name}/.lock",
            f"{root.name}/.closes.lock",
        }
        allowed.update(
            str(directory / "revisions" / active / n)
            for n in (
                "rankings.csv",
                "prices.csv",
                "raw.json.gz",
                "securities.json",
                "snapshot.json",
                "complete.json",
            )
        )
        require(files <= allowed, "Unexpected files outside approval scope")
    archives = set()
    reviewed = False
    for name in sorted(files):
        rel = Path(name).relative_to(root.name)
        path = root / rel
        exists = name in tracked
        require(not path.is_symlink(), f"Unexpected link {name}")
        if rel.parts[0] == "bundles":
            if len(rel.parts) == 2:
                require(path.is_file() and not approval, "Removed or unrelated closing bundle")
                if seals := os.getenv("MARKETCAP_SEALS"):
                    session = path.stem in {str(day) for day in store.dates()} and store.load(
                        date.fromisoformat(path.stem)
                    )["coverage"].get("session_recovery")
                    if not session:
                        seal = Path(seals) / path.name
                        require(
                            seal.is_file()
                            and json.loads(seal.read_bytes())
                            == hashlib.sha256(path.read_bytes()).hexdigest(),
                            "Missing or changed collector evidence",
                        )
                if exists:
                    digest = hashlib.sha256(
                        subprocess.check_output(["git", "show", "HEAD:" + name], cwd=root.parent)
                    ).hexdigest()
                    copy = path.parent / "revisions" / path.stem / f"{digest}.json"
                    require(
                        copy.is_file() and hashlib.sha256(copy.read_bytes()).hexdigest() == digest,
                        "Prior bundle not preserved",
                    )
                    if f"{root.name}/snapshots/{path.stem}/current.json" in tracked:
                        require(
                            f"{root.name}/snapshots/{path.stem}/current.json" in files
                            or old_holds.get(path.stem),
                            "Bundle changed without a new ranking",
                        )
            else:
                require(
                    not exists
                    and len(rel.parts) == 4
                    and rel.parts[1] == "revisions"
                    and f"{root.name}/bundles/{rel.parts[2]}.json" in files
                    and path.stem == hashlib.sha256(path.read_bytes()).hexdigest(),
                    "Invalid archived bundle",
                )
        if rel.parts[0] == "corrections" and len(rel.parts) == 4 and rel.parts[2] == "ledger":
            require(
                approval and not exists and json.loads(path.read_bytes())["approval"] == approval,
                "Unapproved ledger entry",
            )
            continue
        if rel.parts[0] == "approval-denials":
            require(
                not exists and len(rel.parts) == 3 and path.suffix == ".json", "Immutable denial"
            )
            verify_history(root, store.load(date.fromisoformat(path.parent.name)))
            continue
        if rel.parts[0] == "corrections":
            require(
                not exists
                and len(rel.parts) == 3
                and approval
                and path.name == f"{approval}.json"
                and identifier(json.loads(path.read_bytes())) == approval
                and f"{root.name}/snapshots/{path.parent.name}/current.json" in files,
                "Unapproved correction proof",
            )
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
            marker = path.parent / "revisions" / revision / "complete.json"
            require(
                marker.is_file() and json.loads(marker.read_bytes()) == {"revision": revision},
                "Incomplete ranking",
            )
            digest = hashlib.sha256(
                json_bytes({k: v for k, v in new.items() if k != "collected_at"})
            ).hexdigest()
            require(digest == revision, "Snapshot content does not match revision")
            require(day in store.dates(), f"{day}: changed a hidden ranking")
            if approval:
                require(
                    not reviewed
                    and old is not None
                    and len(approval) == 64
                    and all(c in "0123456789abcdef" for c in approval),
                    "Invalid correction scope",
                )
                packet = json.loads(
                    (root / "corrections" / str(day) / (approval + ".json")).read_bytes()
                )
                require(
                    identifier(packet) == approval and propose(root, old, packet) == new,
                    "Unverified correction",
                )
                event = verify_history(root, new)
                require(event and event["approval"] == approval, "Missing approval")
                reviewed = True
            else:
                require(
                    new.get("correction") == (old or {}).get("correction")
                    and new.get("corrected_tickers") == (old or {}).get("corrected_tickers"),
                    "Changed correction history",
                )
                check_revision(store, day, old, settings)
    require(not approval or reviewed, "No matching correction")
    print("Validated changed records", len(files))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--allow-held-restore", action="store_true")
    parser.add_argument("--approved-correction")
    args = parser.parse_args()
    verify_changes(args.root.resolve(), args.allow_held_restore, args.approved_correction)
