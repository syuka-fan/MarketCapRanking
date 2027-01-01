"""Offline re-derivation before publishing a new or refreshed Yahoo ranking."""

import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from marketcap.historical_audit import fingerprint
from marketcap.models import DataError
from marketcap.pipeline import collect_day
from marketcap.providers.yahoo import YahooProvider
from marketcap.storage import Store, atomic_json


def verify_replay(store, day, old, settings):
    root = store.root.resolve()
    label = str(day)
    source = root / "bundles" / f"{day}.json"
    if not source.is_file():
        raise DataError(f"{day}: missing closing bundle")
    snapshot = store.load(day)
    with TemporaryDirectory() as folder:
        stage = Path(folder)
        # Only prior confirmed sessions and the original revision of this day are visible.
        for earlier in store.dates():
            if earlier >= day:
                break
            path = Path("snapshots") / str(earlier)
            (stage / path).parent.mkdir(exist_ok=True)
            (stage / path).symlink_to(root / path, target_is_directory=True)
        if old:
            key = fingerprint(old)
            path = stage / "snapshots" / label
            atomic_json(path / "current.json", {"revision": key})
            atomic_json(path / "revisions" / key / "snapshot.json", old)
        if (root / "close-requests").exists():
            (stage / "close-requests").symlink_to(root / "close-requests", target_is_directory=True)
        for filename in ["close-status.json", f"bundles/{day}.json"]:
            if (root / filename).exists():
                atomic_json(stage / filename, json.loads((root / filename).read_bytes()))
        provider = YahooProvider(settings, stage)

        # Explicitly disable any fallback to the network.
        def offline(*args):
            raise DataError("Missing offline evidence")

        provider.fetch_bundle = offline
        expected, _ = collect_day(
            provider, settings, Store(stage), day, datetime.fromisoformat(snapshot["collected_at"])
        )
        for field in ("prices", "rankings", "securities", "policy", "source", "market_close_at"):
            if expected[field] != snapshot[field]:
                raise DataError(f"{label}: {field} differ from closing evidence")
        for field in (
            "by_type",
            "directory_eligible",
            "excluded_quotes",
            "unquoted_tickers",
            "share_changes",
        ):
            if expected["coverage"].get(field) != snapshot["coverage"].get(field):
                raise DataError(f"{label}: inconsistent coverage {field}")
