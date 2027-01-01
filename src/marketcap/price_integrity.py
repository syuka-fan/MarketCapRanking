"""Append-only evidence for daily prices. Conflicts never replace a confirmed close."""

import hashlib
import json
import re
import struct
from decimal import Decimal

from marketcap.models import DataError, positive
from marketcap.storage import atomic_json, json_bytes

REGULAR = "yahoo_regular_close"
DAILY = "yahoo_daily_close_split_adjusted_not_dividend_adjusted"


class RankingConflict(DataError):
    """A candidate disagrees with a saved ranking, before publication."""


class IncompleteRefresh(RankingConflict):
    """A new capture would drop previously confirmed rows for the same session."""


def same_close(prior, observed):
    """Accept only exact decimals or a reproducible Yahoo binary32 representation."""
    old = positive(prior, "stored close")
    new = positive(observed, "observed close")
    if old == new:
        return True
    # Never bridge half a cent, even when binary32 loses cents at high prices.
    if abs(old - new) >= Decimal("0.005"):
        return False
    for price, expanded in ((old, new), (new, old)):
        # Only a short decimal quote can be the source, never two nearby floats.
        if (
            price.normalize().as_tuple().exponent < -4
            or expanded.normalize().as_tuple().exponent >= -4
        ):
            continue
        try:
            value = struct.unpack("!f", struct.pack("!f", float(price)))[0]
        except OverflowError:
            continue
        if Decimal(str(value)) == expanded:
            return True
    return False


def reconcile_ranking(previous, quotes, conflicts, coverage):
    """Use the original close for both rank and capitalization, leaving evidence intact."""
    adjustments = {}
    for row in previous["prices"]:
        ticker = row["ticker"]
        if ticker not in quotes:
            continue
        quote = quotes[ticker]
        observed = quote["regularMarketPrice"]
        prior = row["close"]
        if Decimal(str(observed)) != Decimal(prior):
            if quote.get("corporateActions") or not same_close(prior, observed):
                conflicts.add(ticker)
                continue
            adjustments[ticker] = {"observed": str(observed), "applied": prior}
        if str(observed) != prior:
            quotes[ticker] = {**quote, "regularMarketPrice": prior}
    if adjustments:
        coverage["precision_adjustments"] = adjustments


def record(root, day, kind, document):
    revision = hashlib.sha256(json_bytes(document)).hexdigest()
    path = root / "price-evidence" / day / kind / f"{revision}.json"
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != revision:
            raise DataError(f"{day}: corrupted {kind} evidence")
    else:
        atomic_json(path, document)
    return revision


def validate_row(day, ticker, row):
    if (
        row.get("trade_date") != day
        or row.get("ticker") != ticker
        or row.get("currency") != "USD"
        or row.get("source") != "yahoo"
        or row.get("price_basis") not in {REGULAR, DAILY}
        or row.get("verification_state", "confirmed") != "confirmed"
    ):
        raise DataError(f"{day} {ticker}: invalid closing price evidence")
    positive(row.get("close"), "daily close")


def verify_document(root, document):
    day = document["trade_date"]
    seen = set()
    proofs = {}
    for row in document["prices"]:
        ticker = row["ticker"]
        validate_row(day, ticker, row)
        if ticker in seen:
            raise DataError(f"{day}: duplicate closing price")
        seen.add(ticker)
        if "source_revision" not in row and "verification_state" not in row:
            continue  # Legacy rows are frozen by the pre-publication comparison.
        key = row.get("source_revision", "")
        if not re.fullmatch("[a-f0-9]{64}", key):
            raise DataError("Invalid price evidence revision")
        if key not in proofs:
            raw = (root / "price-evidence" / day / "confirmed" / f"{key}.json").read_bytes()
            if hashlib.sha256(raw).hexdigest() != key:
                raise DataError(f"{day}: price evidence revision mismatch")
            proofs[key] = json.loads(raw)
        if proofs[key].get(ticker) != {k: v for k, v in row.items() if k != "source_revision"}:
            raise DataError(f"{day} {ticker}: unverified price change")


def merge_prices(root, day, existing, incoming, report):
    """Keep both observations on disagreement. Return only accepted input to the ranker."""
    additions = {}
    conflicts = {}
    accepted = {}
    for ticker, row in incoming.items():
        validate_row(day, ticker, row)
        old = existing.get(ticker)
        if old:
            mismatch = any(
                k in old and k in row and old[k] != row[k] for k in ("listing", "instrument_type")
            )
            if mismatch or not same_close(old["close"], row["close"]):
                conflicts[ticker] = {
                    "existing": old,
                    "incoming": row,
                    "reason": "listing_mismatch" if mismatch else "price_conflict",
                }
                continue
            if Decimal(str(old["close"])) != Decimal(str(row["close"])):
                report.setdefault("precision_adjustments", {}).setdefault(day, {})[ticker] = {
                    "observed": str(row["close"]),
                    "applied": old["close"],
                }
            accepted[ticker] = old
        else:
            if "source_revision" in row:
                verify_document(root, {"trade_date": day, "prices": [row]})
                accepted[ticker] = row
                continue
            additions[ticker] = {
                **row,
                "verification_state": "confirmed",
                "evidence_type": "dated_daily_bar"
                if row["price_basis"] == DAILY
                else "regular_close",
                "captured_at": row.get("captured_at")
                or report.get("universe_captured_at")
                or report["attempted_at"],
                "verified_at": report.get("completed_at")
                or row.get("captured_at")
                or report["attempted_at"],
            }
    if conflicts:
        report.setdefault("price_conflicts", {})[day] = sorted(conflicts)
        record(
            root, day, "conflicts", {"observed_at": report["attempted_at"], "conflicts": conflicts}
        )
    if additions:
        key = record(root, day, "confirmed", additions)
        accepted.update({t: {**row, "source_revision": key} for t, row in additions.items()})
    return accepted
