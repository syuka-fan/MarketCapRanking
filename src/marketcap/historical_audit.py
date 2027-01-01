"""Read-only screening. A flag is never a corrected number."""

import hashlib
import json
from bisect import bisect_left
from collections import Counter
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from marketcap.calendar import sessions
from marketcap.continuity import omission_reasons
from marketcap.models import DataError
from marketcap.price_integrity import same_close
from marketcap.providers.yahoo import direct_units
from marketcap.share_integrity import action_evidence, provider_factor, validate_snapshot
from marketcap.storage import Store, json_bytes


def fingerprint(snap):
    return hashlib.sha256(
        json_bytes({k: v for k, v in snap.items() if k != "collected_at"})
    ).hexdigest()


def multiple(a, b):
    x, y = Decimal(a), Decimal(b)
    return max(x, y) / min(x, y)


def comparable_count(value):
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 else None
    except InvalidOperation:
        return None


def price_differences(prices, document, baseline):
    changes = {}
    for item in document["prices"]:
        ticker = item["ticker"]
        if (
            ticker in prices
            and item["close"] != prices[ticker]
            and not same_close(prices[ticker], item["close"])
        ):
            changes[ticker] = [prices[ticker], item["close"]]
    if changes and hashlib.sha256(json_bytes(changes)).hexdigest() != baseline.get(
        "price_difference_sha256"
    ):
        raise DataError(
            f"{document['trade_date']}: unreviewed ranking and history price difference"
        )
    return changes


def scan(root: Path, baseline=None):
    from marketcap.correction import verify_history

    store = Store(root)
    dates = store.dates()
    if not dates:
        raise DataError("No confirmed rankings to audit")
    if baseline is None:
        config = Path("config/confirmed_baseline.json")
        baseline = json.loads(config.read_bytes()) if config.exists() else {}
    calendar = list(sessions(dates[0], dates[-1]))
    unresolved = {}
    carry = []
    last = {}
    events = []
    summary = []
    omissions = {}
    small = []
    comparisons = []
    price_reviews = {}
    for i, d in enumerate(dates):
        snap = store.load(d)
        label = str(d)
        pointer = root / "snapshots" / label / "current.json"
        rev = json.loads(pointer.read_bytes())["revision"]
        if snap["trade_date"] != label or fingerprint(snap) != rev:
            raise DataError(f"{d}: inconsistent snapshot")
        marker = pointer.parent / "revisions" / rev / "complete.json"
        if not marker.is_file() or json.loads(marker.read_bytes()) != {"revision": rev}:
            raise DataError(f"{d}: incomplete revision")
        verify_history(root, snap)
        validate_snapshot(snap, snap)
        path = root / "bundles" / f"{d}.json"
        raw = path.read_bytes()
        anchor = baseline.get(label, {})
        if anchor:
            original = pointer.parent / "revisions" / anchor["revision"] / "snapshot.json"
            if (
                not original.is_file()
                or hashlib.sha256(original.read_bytes()).hexdigest() != anchor["snapshot_sha256"]
            ):
                raise DataError(f"{d}: missing baseline revision")
            digest = anchor["bundle_sha256"]
            if hashlib.sha256(raw).hexdigest() != digest:
                archive = path.parent / "revisions" / label / f"{digest}.json"
                if (
                    not archive.is_file()
                    or hashlib.sha256(archive.read_bytes()).hexdigest() != digest
                ):
                    raise DataError(f"{d}: missing baseline bundle")
        bundle = json.loads(raw)
        captured = datetime.fromisoformat(bundle["captured_at"])
        quotes = {q["symbol"]: q for q in bundle["quotes"]}
        if bundle.get("trade_date") != label or len(quotes) != len(bundle["quotes"]):
            raise DataError(f"{d}: invalid or duplicate quotes in bundle")
        price_file = root / "closing-prices" / f"{label}.json"
        prices = {p["ticker"]: p["close"] for p in snap["prices"]}
        venues = {p["ticker"]: p["exchange"] for p in snap["securities"]}
        if price_file.exists():
            differences = price_differences(prices, json.loads(price_file.read_bytes()), anchor)
            if differences:
                price_reviews[label] = differences
        coverage = snap["coverage"]
        missing = omission_reasons(coverage)
        omissions[label] = missing
        summary.append(
            dict(
                day=label,
                revision=rev,
                snapshot_sha256=hashlib.sha256(
                    (pointer.parent / "revisions" / rev / "snapshot.json").read_bytes()
                ).hexdigest(),
                bundle_sha256=hashlib.sha256(raw).hexdigest(),
                prices_sha256=hashlib.sha256(price_file.read_bytes()).hexdigest()
                if price_file.exists()
                else None,
                ranked=len(prices),
                by_type=coverage.get("by_type"),
                blocked=sum(c["blocked"] for c in coverage.get("share_changes", {}).values()),
                omissions=dict(Counter(missing.values())),
                total_usd=str(sum(Decimal(r["market_cap_usd"]) for r in snap["rankings"])),
            )
        )
        caps = [-Decimal(r["market_cap_usd"]) for r in snap["rankings"]]
        for r in snap["rankings"]:
            t = r["ticker"]
            q = quotes.get(t, {})
            observed = comparable_count(direct_units(q, venues[t], r["security_type"], captured))
            factor = provider_factor(r["shares_source"], r["shares_outstanding"], observed)
            if factor and factor >= 2:
                comparisons.append(
                    dict(
                        day=label,
                        ticker=t,
                        kind=r["security_type"],
                        rank=r["rank"],
                        units=r["shares_outstanding"],
                        yahoo=str(observed),
                        factor=str(factor),
                        level=next(v for v in (1000, 100, 10, 2) if factor >= v),
                    )
                )
            if r["security_type"] == "ETF" and Decimal(r["shares_outstanding"]) <= 1:
                small.append(
                    dict(
                        day=label,
                        ticker=t,
                        rank=r["rank"],
                        units=r["shares_outstanding"],
                        provider=r["shares_source"],
                    )
                )
            previous = last.get(t)
            last[t] = (i, d, r, prices[t], venues[t], None)
            if not previous:
                continue
            j, start, old, price, venue, before = previous
            same = (
                all(r[k] == old[k] for k in ["issuer_id", "instrument_id", "security_type"])
                and venues[t] == venue
            )
            units = r["shares_outstanding"]
            prior = old["shares_outstanding"]
            if same:
                last[t] = (*last[t][:-1], prior)
            ratio = multiple(units, prior)
            cap_ratio = multiple(r["market_cap_usd"], old["market_cap_usd"])
            if t in unresolved:
                if not same or ratio != 1 or snap.get("correction", {}).get("ticker") == t:
                    del unresolved[t]
                else:
                    carry.append(dict(day=label, ticker=t, start=unresolved[t]))
            if same and ratio < 10 and cap_ratio < 10 and not q.get("corporateActions"):
                continue
            action = action_evidence(
                q.get("corporateActions"), start, d, prior, units, price, prices[t]
            )
            if same and ratio < 10 and cap_ratio < 10 and not action:
                continue
            if action == "split_conflict":
                unresolved[t] = label
            conflict = (
                observed is not None
                and str(observed) != str(units)
                and r["shares_source"] == "TradingView"
                and observed != Decimal(units)
            )
            reason = (
                "identity_conflict"
                if not same
                else "timing_mismatch"
                if action == "split_conflict"
                else "provider_conflict"
                if conflict
                else "split_consistent"
                if action == "split_consistent"
                else "insufficient_evidence"
            )
            # One substitution at a time. Never persist hypothetical prices or units.
            impact = None
            if conflict and same:
                alternative = (observed * Decimal(prices[t])).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                pos = (
                    1
                    + bisect_left(caps, -alternative)
                    - int(Decimal(r["market_cap_usd"]) > alternative)
                )
                impact = dict(
                    diagnostic_rank=pos,
                    cap_difference=str(alternative - Decimal(r["market_cap_usd"])),
                    thresholds=[
                        k
                        for k in (10, 50, 100, 500)
                        if min(pos, r["rank"]) <= k < max(pos, r["rank"])
                    ],
                )
            events.append(
                dict(
                    day=label,
                    start=str(start),
                    ticker=t,
                    kind=r["security_type"],
                    instrument_id=r["instrument_id"],
                    issuer=r["issuer_id"],
                    prior_issuer=old["issuer_id"],
                    previous_listing=venue,
                    listing=venues[t],
                    adjacent_snapshot=i == j + 1,
                    elapsed_sessions=calendar.index(d) - calendar.index(start),
                    same_instrument=r["instrument_id"] == old["instrument_id"],
                    previous_units=prior,
                    units=units,
                    yahoo=str(observed) if observed else None,
                    sensitivity=impact,
                    previous_provider=old["shares_source"],
                    provider=r["shares_source"],
                    previous_close=price,
                    close=prices[t],
                    previous_cap=old["market_cap_usd"],
                    cap=r["market_cap_usd"],
                    previous_rank=old["rank"],
                    rank=r["rank"],
                    rank_change=old["rank"] - r["rank"],
                    crossings=[
                        k
                        for k in (10, 50, 100, 500)
                        if min(old["rank"], r["rank"]) <= k < max(old["rank"], r["rank"])
                    ],
                    factor=str(ratio),
                    reversal=bool(
                        before
                        and ratio >= 10
                        and multiple(before, prior) >= 10
                        and multiple(before, units) <= Decimal("1.1")
                    ),
                    action=action,
                    provider_conflict=conflict,
                    reason=reason,
                )
            )
        del quotes, bundle, raw
    extremes = [
        e
        for e in events
        if e["adjacent_snapshot"] and e["same_instrument"] and Decimal(e["factor"]) >= 10
    ]
    return dict(
        price_reviews=price_reviews,
        provider_comparisons=comparisons,
        pending_splits=carry,
        small_etfs=small,
        snapshots=summary,
        gaps=[str(d) for d in calendar if d not in dates],
        omissions=omissions,
        events=events,
        counts={str(k): sum(Decimal(e["factor"]) >= k for e in extremes) for k in [10, 100, 1000]},
        reappearances=sum(
            not e["adjacent_snapshot"] and Decimal(e["factor"]) >= 10 for e in events
        ),
    )
