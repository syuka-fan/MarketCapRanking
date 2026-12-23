"""Validate dated Yahoo daily bars and replay archived batch diagnostics."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

from marketcap.calendar import NEW_YORK
from marketcap.models import DataError, positive

EXCHANGES = {
    "NMS": "XNAS",
    "NGM": "XNAS",
    "NCM": "XNAS",
    "NYQ": "XNYS",
    "ASE": "XASE",
    "PCX": "ARCX",
    "BTS": "BATS",
}

NO_HISTORY = "No daily history returned"
ABSENT_DAY = "Target date absent from daily history"
NULL_CLOSE = "Target date has null close"
BAD_METADATA = "Daily history metadata mismatch"


def normalize_batch(
    payload: dict,
    tickers: list[str],
    days: list[date],
    issues_by_date=None,
    *,
    expected_types=None,
    listings=None,
) -> tuple[dict, dict]:
    valid_days = {str(day) for day in days}
    values, errors = {}, {}
    responses = {}
    for item in payload["result"]:
        ticker = item.get("symbol")
        if ticker not in tickers or ticker in responses:
            raise DataError("Unexpected or duplicate ticker in daily history response")
        responses[ticker] = item
    for ticker in tickers:
        try:
            result = responses.get(ticker, {}).get("response") or []
            if len(result) != 1:
                raise DataError(NO_HISTORY)
            row = result[0]
            meta = row.get("meta") if isinstance(row, dict) else None
            if not isinstance(meta, dict):
                raise DataError(BAD_METADATA)
            if meta.get("symbol") != ticker:
                raise DataError("symbol_mismatch")
            if meta.get("currency") != "USD":
                raise DataError("currency_mismatch")
            if meta.get("exchangeTimezoneName") != "America/New_York":
                raise DataError("timezone_mismatch")
            if meta.get("dataGranularity") != "1d":
                raise DataError("interval_mismatch")
            kind = meta.get("instrumentType")
            if kind not in {"EQUITY", "ETF"} or (
                expected_types is not None and kind != expected_types.get(ticker)
            ):
                raise DataError("instrument_type_mismatch")
            if (
                listings is not None
                and EXCHANGES.get(meta.get("exchangeName")) != listings[ticker]["exchange"]
            ):
                raise DataError("exchange_mismatch")
            timestamps = row.get("timestamp") or []
            closes = row.get("indicators", {}).get("quote", [{}])[0].get("close") or []
            if len(timestamps) != len(closes):
                raise DataError("Daily timestamps and closes differ in length")
            prices = {}
            seen_days = set()
            for timestamp, close in zip(timestamps, closes, strict=True):
                day = str(datetime.fromtimestamp(timestamp, UTC).astimezone(NEW_YORK).date())
                if day not in valid_days:
                    continue
                if day in seen_days:
                    raise DataError("Duplicate daily close")
                seen_days.add(day)
                if close is None:
                    continue
                prices[day] = str(positive(close, f"{ticker} close"))
            for day in valid_days - prices.keys():
                reason = NULL_CLOSE if day in seen_days else ABSENT_DAY
                if issues_by_date is not None:
                    issues_by_date.setdefault(day, {})[ticker] = reason
            if prices:
                values[ticker] = prices
            else:
                errors[ticker] = NULL_CLOSE if seen_days else ABSENT_DAY
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
            errors[ticker] = str(exc)
            if issues_by_date is not None:
                for day in valid_days:
                    issues_by_date.setdefault(day, {})[ticker] = str(exc)
    return values, errors


def archived_batch_issues(root: Path, day: str, evidence: dict) -> dict:
    """Older captures lack inline diagnostics. Only use batches from their verified window."""
    issues = {}
    start = datetime.fromisoformat(evidence["universe_captured_at"])
    end = datetime.fromisoformat(evidence["verified_at"])
    directory = root / "close-requests" / f"{day}_{day}"
    for path in directory.glob("????????????????????????.json"):
        batch = json.loads(path.read_text())
        if start <= datetime.fromisoformat(batch["fetched_at"]) <= end:
            normalize_batch(batch["payload"], batch["tickers"], [date.fromisoformat(day)], issues)
    return issues.get(day, {})
