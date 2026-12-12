import json
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from marketcap.export import export_site
from marketcap.pipeline import run


@pytest.fixture
def live_site(tmp_path, settings, provider, now, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import verify_site

    run(provider, settings, tmp_path, now=now)
    site = tmp_path / "site"
    export_site(tmp_path, site)
    clock = Mock()
    elapsed = 0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    clock.monotonic.side_effect = lambda: elapsed
    clock.sleep.side_effect = advance
    monkeypatch.setattr(verify_site, "time", clock)
    return verify_site, site


def test_delayed_publication_then_verify_current_files(live_site, monkeypatch):
    verifier, site = live_site
    current = (site / "index.json").read_text()
    indexes = iter([HTTPError("url", 503, "", {}, None), '{"publication_id":"old"}', current])
    calls = []

    def read(location, filename, timeout):
        calls.append(filename)
        if filename == "index.json":
            value = next(indexes)
            if isinstance(value, Exception):
                raise value
            return value
        if filename == "latest-prices.csv" and calls.count(filename) == 1:
            raise TimeoutError()
        return (site / filename).read_bytes().decode()

    monkeypatch.setattr(verifier, "read_remote", read)
    expected = json.loads(current)["publication_id"]
    result = verifier.verify("https://example.test", expected, 300)
    assert result["publication_id"] == expected
    assert result["latest_date"] == "2026-09-30"
    assert calls[:3] == ["index.json"] * 3
    assert calls.count("index.json") == 3
    assert calls.count("latest-prices.csv") == 2


def test_publication_timeout_reports_last_observation(live_site, monkeypatch):
    verifier, _ = live_site
    read = Mock(return_value='{"publication_id":"old"}')
    monkeypatch.setattr(verifier, "read_remote", read)
    with pytest.raises(
        verifier.PublicationTimeout, match=r"300.0s: expected=new, last observed=old"
    ):
        verifier.verify("https://example.test", "new", 300)
    assert {call.args[1] for call in read.call_args_list} == {"index.json"}


def test_matching_index_with_corrupt_csv_fails_immediately(live_site, monkeypatch):
    verifier, site = live_site
    (site / "latest-rankings.csv").write_text("ticker\n")
    monkeypatch.setattr(
        verifier,
        "read_remote",
        lambda _, filename, timeout: (site / filename).read_bytes().decode(),
    )
    expected = json.loads((site / "index.json").read_text())["publication_id"]
    with pytest.raises(AssertionError, match="Empty CSV data"):
        verifier.verify("https://example.test", expected, 300)
    verifier.time.sleep.assert_not_called()


@pytest.mark.parametrize(
    ("visible_after", "window", "expected_polls"),
    [(110, 900, 9), (290, 300, 21), (610, 900, 42), (900, 900, 61)],
)
def test_old_publication_until_propagation(
    live_site, monkeypatch, visible_after, window, expected_polls
):
    verifier, site = live_site
    current = (site / "index.json").read_text()
    expected = json.loads(current)["publication_id"]
    polls = []

    def read(location, filename, timeout):
        if filename == "index.json":
            polls.append(verifier.time.monotonic())
            if polls[-1] < visible_after:
                return '{"publication_id":"previous"}'
            return current
        return (site / filename).read_bytes().decode()

    monkeypatch.setattr(verifier, "read_remote", read)
    assert verifier.verify("https://example.test", expected, window)["publication_id"] == expected
    assert len(polls) == expected_polls


def test_explicit_empty_expected_id_fails(live_site):
    verifier, site = live_site
    with pytest.raises(ValueError, match="publication ID"):
        verifier.verify(str(site), "", 900)


@pytest.mark.parametrize("becomes_available", [True, False])
def test_daily_file_propagates_after_index(live_site, monkeypatch, becomes_available):
    verifier, site = live_site
    expected = json.loads((site / "index.json").read_text())["publication_id"]
    reads = []

    def read(location, filename, timeout):
        if filename.startswith("days/"):
            reads.append(verifier.time.monotonic())
            if not becomes_available or len(reads) == 1:
                raise HTTPError(filename, 404, "Not found", {}, None)
        return (site / filename).read_bytes().decode()

    monkeypatch.setattr(verifier, "read_remote", read)
    if becomes_available:
        assert verifier.verify("https://example.test", expected, 15)["publication_id"] == expected
    else:
        with pytest.raises(HTTPError, match="404"):
            verifier.verify("https://example.test", expected, 15)
    assert reads == [0, 15]


@pytest.mark.parametrize(
    "file", ["latest-rankings.csv", "latest-prices.csv", "days/2026-09-30.json"]
)
@pytest.mark.parametrize("recovers", [False, True])
def test_mixed_publication_files(live_site, monkeypatch, file, recovers):
    verifier, site = live_site
    expected = json.loads((site / "index.json").read_text())["publication_id"]
    reads = []

    def read(location, filename, timeout):
        content = (site / filename).read_bytes().decode()
        if filename == file:
            reads.append(verifier.time.monotonic())
            if not recovers or len(reads) == 1:
                return content.replace("2026-09-30", "2026-09-29")
        return content

    monkeypatch.setattr(verifier, "read_remote", read)
    if recovers:
        assert verifier.verify("https://example.test", expected, 15)["state"] == "ok"
    else:
        with pytest.raises(AssertionError, match="SHA-256"):
            verifier.verify("https://example.test", expected, 15)
    assert reads == [0, 15]


@pytest.mark.parametrize("code", [503, 403])
def test_file_server_errors(live_site, monkeypatch, code):
    verifier, site = live_site
    expected = json.loads((site / "index.json").read_text())["publication_id"]

    def read(location, filename, timeout):
        if filename.startswith("days/") and verifier.time.monotonic() < 4:
            raise HTTPError(filename, code, "unavailable", {}, None)
        return (site / filename).read_bytes().decode()

    monkeypatch.setattr(verifier, "read_remote", read)
    if code == 503:
        assert verifier.verify("https://example.test", expected, 900)["state"] == "ok"
        assert verifier.time.monotonic() == 15
    else:
        with pytest.raises(HTTPError, match="403"):
            verifier.verify("https://example.test", expected, 900)
        verifier.time.sleep.assert_not_called()


@pytest.mark.parametrize("duplicate", [True, False])
def test_price_checks_on_legacy_exports(live_site, duplicate):
    verifier, site = live_site
    index = json.loads((site / "index.json").read_text())
    del index["file_sha256"]
    (site / "index.json").write_text(json.dumps(index))
    path = site / "latest-prices.csv"
    lines = path.read_text().splitlines()
    if duplicate:
        lines.append(lines[1])
    else:
        fields = lines[1].split(",")
        fields[2] = "0"
        lines[1] = ",".join(fields)
    path.write_text("\n".join(lines))
    with pytest.raises(AssertionError, match="CSV price"):
        verifier.verify(str(site))
