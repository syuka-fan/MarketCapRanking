"""Standalone closing captures for replay outside the publishing checkout."""

import hashlib
import json
import os
import re
import shutil
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from marketcap.calendar import latest_completed, regular_session_open
from marketcap.models import DataError
from marketcap.price_integrity import verify_document
from marketcap.storage import atomic_json, json_bytes

# Only market responses are eligible. Never archive a session, request or environment.
FIELDS = {
    "quotes",
    "captured_at",
    "nasdaqlisted",
    "otherlisted",
    "kis_directories",
    "stock_shares",
    "etf_shares",
    "quote_batches",
    "previous_shares",
    "reported_total",
    "reported_totals",
    "etf_reported_total",
    "etf_reported_totals",
    "exchange_totals",
    "etf_exchange_totals",
    "http_requests",
}
PRIVATE = re.compile(r"cookie|crumb|authorization|token|password|secret|api[-_]?key|headers", re.I)


def public_fields(value):
    if isinstance(value, dict):
        return {k: public_fields(v) for k, v in value.items() if not PRIVATE.search(k)}
    if isinstance(value, list):
        return [public_fields(v) for v in value]
    return value


def archive_capture(root, day, universe, closes=None):
    destination = os.environ.get("MARKETCAP_CAPTURE_DIR")
    if not destination:
        return
    directory = Path(destination)
    if closes is None:
        bundle = public_fields({k: v for k, v in universe.items() if k in FIELDS})
        bundle["trade_date"] = day
        atomic_json(directory / "universe.json", bundle)
        return
    verify_document(root, closes)
    atomic_json(directory / "closes.json", public_fields(closes))
    files = {
        name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
        for name in ("universe.json", "closes.json")
    }
    atomic_json(
        directory / "manifest.json",
        {
            "trade_date": day,
            "source": "yahoo",
            "files": files,
            "run_id": os.getenv("GITHUB_RUN_ID"),
            "attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
            "commit": os.getenv("GITHUB_SHA"),
        },
    )


def read_capture(directory, day):
    raw_manifest = (directory / "manifest.json").read_bytes()
    manifest = json.loads(raw_manifest)
    if manifest["trade_date"] != day or manifest["source"] != "yahoo":
        raise DataError("Wrong recovery date or provider")

    def verified(name):
        raw = (directory / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != manifest["files"][name]:
            raise DataError(f"Damaged recovery file {name}")
        return json.loads(raw)

    bundle = verified("universe.json")
    closes = verified("closes.json")
    if bundle["trade_date"] != day or closes["trade_date"] != day or closes.get("price_conflicts"):
        raise DataError("Conflicting recovery evidence")
    bundle["closing_prices"] = closes
    return bundle, hashlib.sha256(raw_manifest).hexdigest()


def verify_archive(directory):
    """The directory name seals the manifest, including the session and file set."""
    day = directory.parent.name
    raw = (directory / "manifest.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != directory.name:
        raise DataError("Damaged share manifest")
    manifest = json.loads(raw)
    files = manifest["files"]
    if (
        manifest["trade_date"] != day
        or manifest["source"] != "yahoo"
        or set(files) not in ({"universe.json"}, {"universe.json", "closes.json"})
        or {p.name for p in directory.iterdir()} != set(files) | {"manifest.json"}
    ):
        raise DataError("Inconsistent share archive")
    for name, digest in files.items():
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != digest:
            raise DataError(f"Damaged share archive {name}")
    bundle = json.loads((directory / "universe.json").read_bytes())
    stamp = datetime.fromisoformat(bundle["captured_at"])
    if (
        bundle["trade_date"] != day
        or stamp.tzinfo is None
        or str(latest_completed(stamp)) != day
        or regular_session_open(stamp)
    ):
        raise DataError("Wrong share capture session")
    if "closes.json" not in files:
        return "missing_prices"
    closes = json.loads((directory / "closes.json").read_bytes())
    if closes["trade_date"] != day or closes["universe_captured_at"] != bundle["captured_at"]:
        raise DataError("Mismatched share and price captures")
    return "conflict" if closes.get("price_conflicts") else "review_required"


def preserve_capture(root, source):
    """Keep the collector's sanitized inputs even if ranking failed."""
    path = source / "universe.json"
    if not path.exists():
        if (source / "manifest.json").exists() or (source / "closes.json").exists():
            raise DataError("Missing share capture")
        return
    day = date.fromisoformat(json.loads(path.read_bytes())["trade_date"]).isoformat()
    manifest = source / "manifest.json"
    if manifest.exists():
        raw = manifest.read_bytes()
    else:
        # A stopped collector may have written prices without sealing them.
        raw = json_bytes(
            {
                "trade_date": day,
                "source": "yahoo",
                "files": {"universe.json": hashlib.sha256(path.read_bytes()).hexdigest()},
            }
        )
    parent = root / "share-evidence" / day
    parent.mkdir(parents=True, exist_ok=True)
    destination = parent / hashlib.sha256(raw).hexdigest()
    with TemporaryDirectory(dir=parent) as temp:
        stage = Path(temp) / day / destination.name
        stage.mkdir(parents=True)
        (stage / "manifest.json").write_bytes(raw)
        shutil.copyfile(path, stage / "universe.json")
        if manifest.exists():
            shutil.copyfile(source / "closes.json", stage / "closes.json")
        verify_archive(stage)
        if destination.exists():
            verify_archive(destination)
        else:
            stage.rename(destination)
    return destination
