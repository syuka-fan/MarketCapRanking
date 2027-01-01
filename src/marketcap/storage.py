import csv
import gzip
import hashlib
import json
import os
import tempfile
from datetime import date
from pathlib import Path

from marketcap.models import DataError

PRICE_COLUMNS = [
    "company_name",
    "ticker",
    "close",
    "trade_date",
    "instrument_id",
    "security_id",
    "currency",
    "source",
    "collected_at",
]
RANK_COLUMNS = [
    "trade_date",
    "instrument_id",
    "company_name",
    "market_cap_usd",
    "rank",
    "ticker",
    "shares_outstanding",
    "shares_source",
    "shares_captured_at",
    "security_type",
    "method",
    "source",
]


def json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(json_bytes(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def save_bundle(path, bundle):
    """Retain exact previous bytes when a validated retry replaces its capture."""
    if path.exists():
        original = path.read_bytes()
        if json.loads(original) == bundle:
            return
        key = hashlib.sha256(original).hexdigest()
        archived = path.parent / "revisions" / path.stem / f"{key}.json"
        archived.parent.mkdir(parents=True, exist_ok=True)
        if archived.exists():
            if archived.read_bytes() != original:
                raise DataError("Conflicting bundle archive")
        else:
            fd, tmp = tempfile.mkstemp(dir=archived.parent, prefix=".tmp-")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(original)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, archived)
            finally:
                Path(tmp).unlink(missing_ok=True)
    atomic_json(path, bundle)
    if location := os.getenv("MARKETCAP_SEALS"):
        atomic_json(Path(location) / path.name, hashlib.sha256(json_bytes(bundle)).hexdigest())


class Store:
    def __init__(self, root: Path):
        self.root = root

    def dates(self) -> list[date]:
        holds = self.load_holds()
        return sorted(
            date.fromisoformat(p.parent.name)
            for p in (self.root / "snapshots").glob("*/current.json")
            if not holds.get(p.parent.name, {}).get("withhold_existing")
        )

    def has_snapshot(self, day: date) -> bool:
        """A withheld revision is still binding for price integrity."""
        return (self.root / "snapshots" / day.isoformat() / "current.json").is_file()

    def load(self, day: date) -> dict:
        directory = self.root / "snapshots" / day.isoformat()
        pointer = json.loads((directory / "current.json").read_text())
        revision = pointer["revision"]
        if len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
            raise DataError("Invalid snapshot revision")
        return json.loads((directory / "revisions" / revision / "snapshot.json").read_text())

    def load_holds(self) -> dict:
        path = self.root / "holds.json"
        if path.exists():
            return json.loads(path.read_text())
        # Older runs kept only the last attempt in status.json. A later error
        # can erase that notice while the dated coverage still records the hold.
        holds = {}
        for report in (self.root / "coverage").glob("????-??-??.json"):
            comparison = json.loads(report.read_text()).get("continuity")
            if comparison and comparison.get("held"):
                holds[report.stem] = comparison
        status_path = self.root / "status.json"
        if status_path.exists():
            old = json.loads(status_path.read_text())
            if old.get("held_date") and old.get("continuity"):
                holds.setdefault(old["held_date"], old["continuity"])
        return holds

    def save_candidate(self, day: str, bundle: dict, coverage: dict) -> str:
        """The hold becomes the revision pointer only after all evidence is durable."""
        document = {"bundle": bundle, "coverage": coverage}
        revision = hashlib.sha256(json_bytes(document)).hexdigest()
        path = self.root / "candidates" / day / "revisions" / f"{revision}.json"
        if not path.exists():
            atomic_json(path, document)
        return revision

    def load_candidate(self, day: str) -> dict | None:
        hold = self.load_holds().get(day)
        if not hold:
            return None
        revision = hold.get("candidate_revision")
        if not revision:
            # Legacy collectors could keep a stale bundle beside a newer held
            # capture. Pair only a complete, matching session with its report.
            directory = self.root / "close-requests" / f"{day}_{day}"
            universe = directory / "universe.json"
            retry = directory / "verified-for-retry.json"
            report = self.root / "close-status.json"
            if not all(p.is_file() for p in (universe, retry, report)):
                return None
            status = json.loads(report.read_text())
            if status["state"] != "partial" or status["end_date"] != day:
                return None
            evidence = json.loads(retry.read_text())
            if (
                evidence.get("verified_at") != status.get("completed_at")
                or evidence.get("trade_date") != day
            ):
                return None
            bundle = json.loads(universe.read_text())
            if bundle["captured_at"] != evidence["universe_captured_at"] or bundle[
                "captured_at"
            ] != status.get("universe_captured_at"):
                return None
            path = self.root / "bundles" / f"{day}.json"
            if (
                path.exists()
                and json.loads(path.read_text())["captured_at"] >= bundle["captured_at"]
            ):
                return None
            bundle.update(trade_date=day, closing_prices=evidence)
            return {"bundle": bundle, "coverage": {"history_errors": status["failed_tickers"]}}
        if len(revision) != 64 or any(c not in "0123456789abcdef" for c in revision):
            raise DataError("Invalid held candidate revision")
        path = self.root / "candidates" / day / "revisions" / f"{revision}.json"
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != revision:
            raise DataError("Held candidate does not match its revision")
        candidate = json.loads(raw)
        if candidate["bundle"].get("trade_date") != day:
            raise DataError("Held candidate date mismatch")
        return candidate

    def save_holds(self, holds: dict) -> None:
        atomic_json(self.root / "holds.json", holds)

    def add_hold_status(self, status: dict) -> None:
        holds = self.load_holds()
        status["unresolved_holds"] = sorted(holds)
        if holds:
            day = max(holds)
            status.update(held_date=day, continuity=holds[day])
        else:
            status.pop("held_date", None)
            status.pop("continuity", None)

    def save(self, snapshot: dict, raw: dict) -> bool:
        existing_days = self.dates()
        if existing_days:
            last = self.load(existing_days[-1])
            if last["source"] != snapshot["source"]:
                raise DataError("Use separate data directories for demo and live providers")
            if last["policy"] != snapshot["policy"]:
                raise DataError(
                    "Ranking policy changed; use a new data directory and rebuild history"
                )
        semantic = {k: v for k, v in snapshot.items() if k != "collected_at"}
        revision = hashlib.sha256(json_bytes(semantic)).hexdigest()
        day_dir = self.root / "snapshots" / snapshot["trade_date"]
        pointer = day_dir / "current.json"
        if pointer.exists() and json.loads(pointer.read_text())["revision"] == revision:
            return False
        target = day_dir / "revisions" / revision
        if (target / "complete.json").exists():
            # Reverting a correction points back to its original immutable revision.
            atomic_json(pointer, {"revision": revision})
            return True
        target.mkdir(parents=True, exist_ok=True)
        # Readers see the old revision until current.json is replaced as the last operation.
        atomic_json(target / "snapshot.json", snapshot)
        atomic_json(target / "securities.json", snapshot["securities"])
        for name, columns, rows in (
            ("prices.csv", PRICE_COLUMNS, snapshot["prices"]),
            ("rankings.csv", RANK_COLUMNS, snapshot["rankings"]),
        ):
            with (target / name).open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
                writer.writeheader()
                for row in rows:
                    writer.writerow(
                        {
                            **row,
                            "trade_date": snapshot["trade_date"],
                            "source": snapshot["source"],
                            "collected_at": snapshot["collected_at"],
                        }
                    )
        with (target / "raw.json.gz").open("wb") as stream:
            stream.write(gzip.compress(json_bytes(raw), mtime=0))
        atomic_json(target / "complete.json", {"revision": revision})
        atomic_json(pointer, {"revision": revision})
        return True

    def status(self, value: dict) -> None:
        atomic_json(self.root / "status.json", value)
