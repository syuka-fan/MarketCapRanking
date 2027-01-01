"""Standalone closing captures for replay outside the publishing checkout."""

import hashlib
import json
import os
import re
from pathlib import Path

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
    manifest = json.loads((directory / "manifest.json").read_text())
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
    return bundle, hashlib.sha256(json_bytes(manifest)).hexdigest()
