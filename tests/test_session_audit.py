import json
import subprocess
from pathlib import Path

from marketcap.storage import atomic_json


def test_audit_finds_overwritten_capture_and_skips_holiday(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path("scripts").resolve()))
    from audit_session_gaps import audit

    monkeypatch.chdir(tmp_path)

    def git(*args):
        subprocess.run(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.org", *args], check=True
        )

    git("init", "-q")
    root = tmp_path / "ticker-v2"
    for day in ("2026-12-23", "2026-12-28"):
        atomic_json(root / "snapshots" / day / "current.json", {})
    path = root / "close-requests/2026-12-24_2026-12-24/universe.json"
    # Early close on Christmas Eve, before the regular 16:00 ET close.
    atomic_json(path, {"captured_at": "2026-12-24T18:30:00+00:00"})
    atomic_json(root / "closing-prices/2026-12-24.json", {"prices": [{"ticker": "ABC"}]})
    git("add", ".")
    git("commit", "-qm", "close")
    atomic_json(path, {"captured_at": "2026-12-28T16:00:00+00:00"})
    git("commit", "-qam", "intraday")
    rows = audit("HEAD")["missing_sessions"]
    assert [row["day"] for row in rows] == ["2026-12-24"]
    assert rows[0]["stored_prices"] == 1
    assert [x["window"] for x in rows[0]["captures"]] == ["intraday", "review_required"]
    assert json.loads(path.read_text())["captured_at"] == "2026-12-28T16:00:00+00:00"
