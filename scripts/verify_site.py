"""Check exported or deployed data, including the separation of provisional quotes."""

import argparse
import csv
import hashlib
import io
import json
import math
import os
import time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class PublicationTimeout(TimeoutError):
    """The public index did not confirm the expected deployment before the deadline."""


def read_remote(location, filename, timeout):
    request = Request(
        f"{location.rstrip('/')}/{filename}?check={time.time_ns()}",
        headers={"Cache-Control": "no-cache", "User-Agent": "MarketCapRanking-check"},
    )
    with urlopen(request, timeout=timeout) as response:
        return response.read().decode()


def is_transient_read_error(error):
    if isinstance(error, HTTPError):
        return error.code in {408, 429, 500, 502, 503, 504}
    return isinstance(error, (TimeoutError, ConnectionError, URLError, IncompleteRead))


def wait_for_index(location, publication_id, wait_seconds, attempts=None):
    started = time.monotonic()
    deadline = started + wait_seconds
    observed = None
    polls = 0
    while True:
        # Check once at the deadline. Otherwise the last sleep leaves a blind
        # interval in which Pages can finish publishing.
        final_poll = time.monotonic() >= deadline
        polls += 1
        try:
            index = json.loads(read_remote(location, "index.json", 30))
        except (OSError, IncompleteRead) as exc:
            if not is_transient_read_error(exc) and not (
                isinstance(exc, HTTPError) and exc.code == 404
            ):
                raise
            detail = str(exc)
        else:
            observed = index.get("publication_id")
            detail = f"observed={observed}"
            if observed == publication_id:
                print(
                    f"Publication confirmed after {time.monotonic() - started:.1f}s: {observed}",
                    flush=True,
                )
                return index
        print(
            f"Waiting for publication {publication_id}: {detail} "
            f"({time.monotonic() - started:.1f}s elapsed)",
            flush=True,
        )
        if final_poll or polls == attempts:
            raise PublicationTimeout(
                f"Publication confirmation timed out after {time.monotonic() - started:.1f}s: "
                f"expected={publication_id}, last observed={observed}, last check={detail}"
            )
        time.sleep(min(15, max(0, deadline - time.monotonic())))


def verify_manifest(index, read, location, remote, rotation, hashes):
    # Keep this module stdlib-only for the isolated Pages runner.
    raw = read("manifest.json")
    manifest = json.loads(raw)
    entries = manifest["files"]
    assert manifest["version"] == index["manifest_version"] == 1
    expected = {f"days/{d}.json" for d in index["dates"]}
    derived = index.get("recalculated", {})
    assert not set(derived).intersection(index["dates"])
    for day, basis in derived.items():
        assert day in index["axis_dates"] and day in index["price_dates"]
        assert basis == max(d for d in index["closed_dates"] if d < day)
        assert day < index["closed_dates"][-1]
        expected.add(f"days/{day}.json")
    histories = {i["history_file"]: i["id"] for i in index["instruments"]}
    assert len(histories) == len(index["instruments"]) == len(set(histories.values()))
    expected.update("instruments/" + name for name in histories)
    expected.update(["latest-prices.csv", "latest-rankings.csv"])
    if index.get("confirmed_file"):
        expected.add("confirmed-rankings.csv")
    if index.get("price_dates"):
        expected.add("close-history.csv")
    assert set(entries) == expected, "Missing or unexpected manifest entries"
    for name in expected:
        assert ".." not in name and name.count("/") <= 1 and "\\" not in name
    summary = {k: v for k, v in index.items() if k != "publication_id"}
    canonical = json.dumps(
        summary, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    assert hashlib.sha256(canonical).hexdigest() == index["publication_id"], "Wrong index identity"
    if remote:
        # New sessions touch nearly every instrument. Rotate across the deployed
        # set while checking every file locally before any upload.
        names = sorted(n for n in entries if n.startswith(("days/", "instruments/")))
        if rotation is not None and names:
            for offset in range(min(32, len(names))):
                name = names[(rotation * 32 + offset) % len(names)]
                hashes[name] = entries[name]["sha256"]
                content = read(name).encode()
                assert (
                    len(content) == entries[name]["size"]
                    and hashlib.sha256(content).hexdigest() == entries[name]["sha256"]
                ), f"Modified remote file {name}"
        return
    root = Path(location)
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    assert actual == expected | {"index.json", "manifest.json"}, "Unexpected published files"
    for name, meta in entries.items():
        path = root / name
        assert not path.is_symlink() and path.stat().st_size == meta["size"], f"Wrong length {name}"
        assert hashlib.sha256(path.read_bytes()).hexdigest() == meta["sha256"], f"Modified {name}"
    # Reconcile the two projections without keeping all daily documents in RAM.
    points = {}
    prices = {}
    prior = {}
    if derived:
        with (root / "close-history.csv").open(encoding="utf-8", newline="") as stream:
            for item in csv.DictReader(stream):
                if item["trade_date"] in derived:
                    prices[item["trade_date"], item["ticker"]] = Decimal(item["close"])
    for day in sorted(set(index["closed_dates"]) | set(derived)):
        document = json.loads((root / "days" / f"{day}.json").read_bytes())
        assert document["date"] == day and document["is_final_close"] == (day not in derived)
        assert document.get("shares_as_of") == derived.get(day)
        if day in derived:
            assert document["rows"]
        elif day in derived.values():
            prior = {r["ticker"]: r for r in document["rows"]}
        previous = None
        seen = set()
        for i, row in enumerate(document["rows"], 1):
            amount = Decimal(str(row["market_cap_usd"]))
            assert amount > 0 and (previous is None or amount <= previous)
            if previous != amount:
                rank = i
            assert rank == row["rank"]
            previous = amount
            ticker = row["ticker"]
            assert ticker not in seen
            seen.add(ticker)
            (price,) = row["prices"]
            assert price["ticker"] == ticker and price["close"] > 0
            if day in derived:
                assert price["trade_date"] == day
                assert Decimal(str(price["close"])) == prices[day, ticker]
                assert row["shares_as_of"] == derived[day]
                assert row["method"] == "close_x_prior_confirmed_units"
                for field in (
                    "instrument_id",
                    "issuer_id",
                    "security_type",
                    "shares_outstanding",
                    "shares_source",
                ):
                    assert row[field] == prior[ticker][field], f"Changed prior {field}"
            calc = (Decimal(str(price["close"])) * Decimal(row["shares_outstanding"])).quantize(
                Decimal(".01"), rounding=ROUND_HALF_UP
            )
            assert abs(calc - amount) <= Decimal(".01")
            key = (row["instrument_id"], day)
            assert key not in points
            points[key] = (rank, row["market_cap_usd"], ticker, price["close"])
    for name, instrument in histories.items():
        history = json.loads((root / "instruments" / name).read_bytes())
        for day, row in history.items():
            (price,) = row["prices"]
            assert row.get("shares_as_of") == derived.get(day)
            assert points.pop((instrument, day), None) == (
                row["rank"],
                row["market_cap_usd"],
                price["ticker"],
                price["close"],
            ), f"Inconsistent chart {name} {day}"
    assert not points, "Missing chart points"


def verify(
    location: str,
    publication_id: str | None = None,
    wait_seconds: int = 0,
    attempts: int | None = None,
    rotation: int | None = None,
) -> dict:
    if publication_id is not None and not publication_id.strip():
        raise ValueError("Expected publication ID is empty")
    remote = location.startswith(("http://", "https://"))

    deadline = time.monotonic() + wait_seconds

    hashes = {}

    def read(filename):
        expected = hashes.get(filename)
        attempt = 0
        while True:
            try:
                if remote:
                    content = read_remote(location, filename, 30)
                else:
                    content = (Path(location) / filename).read_bytes().decode()
            except (OSError, IncompleteRead) as exc:
                missing = isinstance(exc, HTTPError) and exc.code == 404
                if not remote or not (is_transient_read_error(exc) or missing):
                    raise
                if not publication_id or not wait_seconds:
                    if missing or attempt >= 2:
                        raise
                    time.sleep(2**attempt)
                    attempt += 1
                    continue
                if time.monotonic() >= deadline:
                    raise
                reason = str(exc)
            else:
                if not expected or hashlib.sha256(content.encode()).hexdigest() == expected:
                    return content
                if filename.startswith("latest-") and len(content.splitlines()) < 2:
                    raise AssertionError(f"Empty CSV data in {filename}")
                reason = "SHA-256 differs from the published index"
                if not remote or not publication_id or time.monotonic() >= deadline:
                    raise AssertionError(f"{filename}: {reason}")
            print(f"Waiting for {filename}: {reason}", flush=True)
            time.sleep(min(15, max(0, deadline - time.monotonic())))

    if remote and publication_id and wait_seconds > 0:
        index = wait_for_index(location, publication_id, wait_seconds, attempts)
    else:
        index = json.loads(read("index.json"))
        if publication_id:
            assert index.get("publication_id") == publication_id, "Old deployment is still served"
    assert index["schema_version"] == 2, "Unsupported schema"
    dates = index["dates"]
    assert dates == sorted(set(dates)), "Duplicate or unordered dates"
    assert dates, "No ranking data was published"
    closed = index.get("closed_dates", dates)
    provisional = index.get("provisional_date")
    assert provisional not in closed, "Provisional date entered closing history"
    assert provisional not in index["axis_dates"], "Provisional date entered chart history"
    daily_file = f"days/{dates[-1]}.json"
    histories = [f"instruments/{item['history_file']}" for item in index["instruments"][:10]]
    if "file_sha256" in index:
        hashes = index["file_sha256"].copy()
        for filename in [daily_file, "latest-prices.csv", "latest-rankings.csv", *histories]:
            assert hashes.get(filename), f"Missing checksum for {filename}"
    if index.get("price_dates"):
        hashes["close-history.csv"] = index["close_history_sha256"]
        assert hashes["close-history.csv"], "Missing closing history checksum"
    latest = json.loads(read(daily_file))
    assert latest["date"] == dates[-1], "Daily ranking date differs from index"
    rows = latest["rows"]
    assert rows, "Ranking table is empty"
    assert latest.get("is_final_close", True) == (provisional is None)
    seen_companies, seen_tickers = set(), set()
    previous_cap, expected_rank = math.inf, 0
    for position, row in enumerate(rows, 1):
        amount = row["market_cap_usd"]
        assert math.isfinite(amount) and 0 < amount <= previous_cap, "Invalid cap ordering"
        if amount != previous_cap:
            expected_rank = position
        assert row["rank"] == expected_rank, "Incorrect competition rank"
        previous_cap = amount
        assert row["instrument_id"] not in seen_companies, "Duplicate company"
        seen_companies.add(row["instrument_id"])
        assert len(row["prices"]) == 1, "A rank must contain exactly one ticker"
        assert row["prices"][0]["ticker"] == row["ticker"], "Rank/price ticker mismatch"
        calculated = (
            Decimal(str(row["prices"][0]["close"])) * Decimal(row["shares_outstanding"])
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        assert abs(calculated - Decimal(str(amount))) <= Decimal("0.01"), (
            "Ticker cap does not equal price times ticker shares"
        )
        for price in row["prices"]:
            assert math.isfinite(price["close"]) and price["close"] > 0, "Invalid price"
            assert price["ticker"] not in seen_tickers, "Duplicate ticker"
            seen_tickers.add(price["ticker"])
            if provisional:
                assert price.get("quote_date", "") <= provisional, "Future quote date"
    for filename in histories:
        history = json.loads(read(filename))
        derived = index.get("recalculated", {})
        assert set(history) <= set(closed) | set(derived), (
            "Non-closing point found in company history"
        )
        for day, point in history.items():
            assert point.get("shares_as_of") == derived.get(day)
    rankings = list(csv.DictReader(io.StringIO(read("latest-rankings.csv"))))
    prices = list(csv.DictReader(io.StringIO(read("latest-prices.csv"))))
    assert len(rankings) == len(rows), "CSV company count differs from the table"
    assert {p["ticker"] for p in prices} == seen_tickers, "CSV ticker coverage differs"
    assert len(prices) == len(rows), "Duplicate CSV price ticker"
    by_ticker = {price["ticker"]: price for price in prices}
    for ranking, row in zip(rankings, rows, strict=True):
        ticker = row["ticker"]
        price = by_ticker[ticker]
        assert ranking["ticker"] == ticker, f"CSV ranking order mismatch for {ticker}"
        assert ranking["trade_date"] == price["trade_date"] == dates[-1], f"CSV date for {ticker}"
        assert int(ranking["rank"]) == row["rank"], f"CSV rank for {ticker}"
        assert float(ranking["market_cap_usd"]) == row["market_cap_usd"], f"CSV cap for {ticker}"
        assert Decimal(ranking["shares_outstanding"]) == Decimal(str(row["shares_outstanding"])), (
            f"CSV share count for {ticker}"
        )
        value = price["price" if provisional else "close"]
        assert float(value) == row["prices"][0]["close"], f"CSV price for {ticker}"
        if provisional:
            assert price["quote_date"] == row["prices"][0]["quote_date"]
            assert price["captured_at"] == ranking["captured_at"] == index["provisional_at"]
    if provisional:
        assert all(r["is_final_close"] == "False" for r in rankings + prices)
        assert "price" in prices[0] and "close" not in prices[0], "Misleading provisional CSV"
    if index.get("confirmed_file"):
        assert provisional and closed and provisional > closed[-1]
        assert index["confirmed_file"] == "confirmed-rankings.csv"
        assert hashes.get("confirmed-rankings.csv"), "Missing confirmed CSV checksum"
        confirmed = list(csv.DictReader(io.StringIO(read("confirmed-rankings.csv"))))
        assert confirmed and all(row["trade_date"] == closed[-1] for row in confirmed)
        assert len({row["ticker"] for row in confirmed}) == len(confirmed)
        if index.get("status", {}).get("held_date"):
            assert index["coverage"].get("continuity_passed"), "Unchecked provisional ranking"
    price_dates = index.get("price_dates", [])
    closing_rows = 0
    if price_dates:
        content = read("close-history.csv")
        assert price_dates == sorted(set(price_dates)), "Duplicate or unordered price dates"
        seen = set()
        for row in csv.DictReader(io.StringIO(content)):
            key = (row["trade_date"], row["ticker"])
            assert key not in seen, "Duplicate closing price"
            seen.add(key)
            assert row["trade_date"] in price_dates, "Unexpected closing-price date"
            assert row["currency"] == "USD" and row["source"] == "yahoo"
            assert math.isfinite(float(row["close"])) and float(row["close"]) > 0
            closing_rows += 1
    if index.get("manifest_version") or "manifest.json" in hashes:
        assert hashes.get("manifest.json"), "No manifest digest"
        verify_manifest(index, read, location, remote, rotation, hashes)
    elif publication_id or (not remote and (Path(location) / "manifest.json").exists()):
        raise AssertionError("Missing release manifest")
    return {
        "state": "ok",
        "latest_date": dates[-1],
        "provisional": bool(provisional),
        "closing_days": len(closed),
        "price_days": len(price_dates),
        "closing_price_rows": closing_rows,
        "instruments": len(rows),
        "tickers": len(seen_tickers),
        "publication_id": index.get("publication_id"),
    }


def write_live_status(status):
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as stream:
            print(f"live_status={status}", file=stream)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("location", help="Export directory or URL ending in /data")
    parser.add_argument("--publication-id")
    timing = parser.add_mutually_exclusive_group()
    timing.add_argument("--wait-seconds", type=int)
    timing.add_argument("--attempts", type=int, help="Legacy publication polling count")
    parser.add_argument("--rotation", type=int)
    args = parser.parse_args()
    if args.attempts is not None and args.attempts < 1:
        parser.error("--attempts must be positive")
    wait = args.wait_seconds or 0
    if args.attempts:
        wait = 30 * args.attempts + 15 * (args.attempts - 1)
    if wait < 0:
        parser.error("--wait-seconds must be nonnegative")
    try:
        result = verify(args.location, args.publication_id, wait, args.attempts, args.rotation)
    except PublicationTimeout as exc:
        write_live_status("publication confirmation timed out")
        raise SystemExit(str(exc)) from None
    except (AssertionError, ValueError, KeyError, TypeError, InvalidOperation):
        if args.publication_id:
            write_live_status("data validation failed")
        raise
    print(json.dumps(result))
    if args.publication_id and (output := os.environ.get("GITHUB_OUTPUT")):
        with open(output, "a") as stream:
            print("live_status=verified", file=stream)
            print(f"publication_id={result['publication_id']}", file=stream)
            print(f"ranking_date={result['latest_date']}", file=stream)
