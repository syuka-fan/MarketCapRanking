"""Add verified omissions to archived rankings without repricing any existing security."""

import gzip
import hashlib
import json
import math
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal

from marketcap.calendar import latest_completed, regular_session_open
from marketcap.continuity import compare_ranking, complete_evidence, omission_reasons
from marketcap.daily_history import normalize_batch
from marketcap.market_closes import PRICE_BASIS, save_prices
from marketcap.models import DataError, positive
from marketcap.price_integrity import record
from marketcap.providers.yahoo import (
    listing_identity,
    select_universe,
    ticker_capitalization,
    validate_listing,
)
from marketcap.ranking import rank_instruments
from marketcap.storage import Store, atomic_json, json_bytes


def indexed(rows):
    result = {r["ticker"]: r for r in rows}
    if len(result) != len(rows):
        raise DataError("Duplicate archived ticker")
    return result


def historical_rows(bundle, settings, day, packets, targets):
    cap = datetime.fromisoformat(bundle["captured_at"])
    if (
        bundle["trade_date"] != str(day)
        or latest_completed(cap) != day
        or regular_session_open(cap)
    ):
        raise DataError("Invalid historical share session")
    quotes, listings, _ = select_universe(bundle, settings)
    types = {
        t: ("ETF" if listing["security_type"] == "ETF" else "EQUITY")
        for t, listing in listings.items()
    }
    found = {}
    rejected = {}
    for raw in packets:
        tickers = raw["tickers"]
        batch = targets.intersection(tickers)
        if not batch:
            continue
        stamp = datetime.fromisoformat(raw["fetched_at"])
        if stamp <= cap or stamp > datetime.now(UTC) or latest_completed(stamp) <= day:
            raise DataError("Invalid date for historical proof")
        key = hashlib.sha256(json_bytes(raw)).hexdigest()
        values, errors = normalize_batch(
            raw["payload"], tickers, [day], expected_types=types, listings=listings
        )
        for t in batch:
            if t in found or t in rejected:
                raise DataError(f"{t}: duplicate historical observation")
            if t in errors or t not in quotes:
                rejected[t] = errors.get(t, "missing quote")
                continue
            quote = quotes[t]
            try:
                validate_listing(quote, listings[t])
                if not quote.get("exchange") or quote.get("currency") != "USD":
                    raise DataError("invalid venue or currency")
                if any(
                    a.get("meta", {}).get("eventType") != "DIVIDEND"
                    for a in quote.get("corporateActions") or []
                ):
                    raise DataError("corporate_action")
                close = values[t][str(day)]
                # Daily quote.close is not dividend-adjusted. For dividend notices
                # require exact agreement, including on the ex-date.
                tolerance = Decimal(0) if quote.get("corporateActions") else Decimal("0.005")
                if (
                    abs(Decimal(close) - positive(quote["regularMarketPrice"], "archived price"))
                    > tolerance
                ):
                    raise DataError("price_conflict")
                cap_row = ticker_capitalization({**quote, "regularMarketPrice": close})
                shares_at = datetime.fromisoformat(cap_row["shares_captured_at"])
                if (
                    shares_at > cap
                    or latest_completed(shares_at) != day
                    or regular_session_open(shares_at)
                ):
                    raise DataError("wrong share session")
            except DataError as exc:
                rejected[t] = str(exc)
                continue
            found[t] = (
                cap_row,
                dict(
                    ticker=t,
                    company_name=listings[t]["display_name"],
                    currency="USD",
                    trade_date=str(day),
                    close=close,
                    source="yahoo",
                    price_basis=PRICE_BASIS,
                    instrument_type=types[t],
                    listing=listing_identity(listings[t]),
                    request=key,
                    captured_at=raw["fetched_at"],
                ),
            )
    return found, rejected


def recover(root, day, packets, settings, *, apply=False):
    store = Store(root)
    dates = store.dates()
    if day not in dates[1:-1] or str(day) in store.load_holds():
        raise DataError("Recovery requires a visible ranking between two confirmed dates")
    idx = dates.index(day)
    before, now, after = [store.load(d) for d in dates[idx - 1 : idx + 2]]
    if any(
        x["is_demo"]
        or x["source"] != "yahoo"
        or x.get("is_final_close") is False
        or x["policy"] != now["policy"]
        for x in (before, now, after)
    ):
        raise DataError("Incompatible historical rankings")
    coverage = now["coverage"]
    if not complete_evidence(set(indexed(now["rankings"])), coverage):
        raise DataError("Incomplete archived ranking evidence")
    left, right = indexed(before["securities"]), indexed(after["securities"])
    reasons = omission_reasons(coverage)
    targets = {
        t for t in left.keys() & right.keys() if reasons.get(t) in {"wrong_date", "late_quote"}
    }
    bundle = json.loads((root / "bundles" / f"{day}.json").read_text())
    found, rejected = historical_rows(bundle, settings, day, packets, targets)
    old_prices = json.loads((root / "closing-prices" / f"{day}.json").read_text())
    prices = indexed(old_prices["prices"])
    added = {}
    for t, (fields, row) in sorted(found.items()):
        sec = left[t]
        listing = row["listing"]
        if (
            any(
                sec[k] != right[t][k]
                for k in ("company_id", "security_id", "exchange", "share_type")
            )
            or sec["exchange"] != listing["exchange"]
            or sec["share_type"] != listing["security_type"]
            or sec["company_name"] != row["company_name"]
            or right[t]["company_name"] != row["company_name"]
        ):
            rejected[t] = "identity mismatch"
            continue
        if t in prices and Decimal(prices[t]["close"]) != Decimal(row["close"]):
            rejected[t] = "price_conflict"
            continue
        added[t] = row
        now["securities"].append(sec)
        now["prices"].append(
            dict(
                company_name=sec["company_name"],
                ticker=t,
                close=row["close"],
                instrument_id=sec["security_id"],
                security_id=sec["security_id"],
                currency="USD",
            )
        )
        now["rankings"].append(
            dict(
                company_name=sec["company_name"],
                ticker=t,
                issuer_id=sec["company_id"],
                instrument_id=sec["security_id"],
                security_type=sec["share_type"],
                **fields,
            )
        )
        coverage["by_type"][sec["share_type"]]["ranked"] += 1
    now["rankings"] = rank_instruments(now["rankings"])
    coverage["excluded_quotes"] = [
        r for r in coverage["excluded_quotes"] if r["ticker"] not in added
    ]
    coverage["rankable_tickers"] = len(now["rankings"])
    coverage["valid_quote_ratio"] = len(now["rankings"]) / coverage["directory_eligible"]
    coverage["is_partial"] = coverage["valid_quote_ratio"] < settings.minimum_quote_coverage
    total = coverage["directory_eligible"]
    coverage["checks"] = {}
    for name, count, minimum in (
        ("quoted", coverage["quoted_eligible"], settings.minimum_quote_coverage),
        ("validated closes", len(now["rankings"]), settings.minimum_closing_quote_coverage),
    ):
        coverage["checks"][name] = {
            "count": count,
            "total": total,
            "minimum": minimum,
            "shortfall": max(0, math.ceil(Decimal(str(minimum)) * total) - count),
        }
    tickers = set(indexed(now["rankings"]))
    current = compare_ranking(before, tickers, coverage, settings)
    following = compare_ranking(now, set(indexed(after["rankings"])), after["coverage"], settings)
    coverage["continuity"] = current
    ok = (
        not current["held"]
        and not following["held"]
        and complete_evidence(tickers, coverage)
        and coverage["valid_quote_ratio"] >= settings.minimum_closing_quote_coverage
        and coverage["quoted_eligible"] / coverage["directory_eligible"]
        >= settings.minimum_quote_coverage
        and not any(c["shortfall"] for c in coverage["checks"].values())
    )
    report = dict(
        day=str(day),
        eligible=ok,
        applied=False,
        added=len(added),
        missing=current["eligible_missing"],
        missing_top=current["missing_top"],
        next_missing=following["eligible_missing"],
        next_missing_top=following["missing_top"],
        rejected=dict(Counter(rejected.values())),
    )
    if not (apply and ok and added):
        return report
    directory = root / "snapshots" / str(day)
    old = json.loads((directory / "current.json").read_text())["revision"]
    with gzip.open(directory / "revisions" / old / "raw.json.gz") as stream:
        raw = json.load(stream)
    stamp = datetime.now(UTC).isoformat()
    proof = {t: row["request"] for t, row in added.items()}
    for packet in packets:
        if hashlib.sha256(json_bytes(packet)).hexdigest() in proof.values():
            record(root, str(day), "historical", packet)
    revision = record(root, str(day), "share-universe", bundle)
    raw["recovery"] = {"prior_revision": old, "prices": added, "share_revision": revision}
    coverage["recovery"] = {"prior_revision": old, "proofs": proof, "share_revision": revision}
    now["collected_at"] = stamp
    outcome = {"updated_dates": [], "attempted_at": stamp, "completed_at": stamp}
    save_prices(root, str(day), added, outcome)
    if outcome.get("price_conflicts"):
        raise DataError("Conflicting recovery prices")
    atomic_json(root / "coverage" / f"{day}.json", coverage)
    report["applied"] = store.save(now, raw)
    return report
