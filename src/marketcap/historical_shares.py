"""Diagnostic time series only. Neither endpoint proves publication at the close."""

import os
import re
from datetime import UTC, date, datetime, time, timedelta

import httpx

from marketcap.models import DataError, positive


def yahoo_series(ticker, results):
    rows = {}
    for result in results:
        meta = result["meta"]
        if meta["symbol"] != [ticker] or meta["type"] != ["shares_out"]:
            raise DataError("Unexpected share series")
        for stamp, value in zip(
            result.get("timestamp", []), result.get("shares_out", []), strict=True
        ):
            if value is None:
                continue
            day = datetime.fromtimestamp(stamp, UTC).date()
            amount = positive(value, "historical shares")
            rows[day] = amount if rows.get(day, amount) == amount else None
    return rows


def sparcero_series(payload):
    rows = {}
    for day, observation in payload["sharesOutstanding"].items():
        if observation.get("approximateDate") is False and observation.get("isCalculated") is False:
            rows[date.fromisoformat(day)] = positive(observation["sharesOutstanding"], "ETF units")
    return rows


def fetch_series(provider, ticker, start, end, yahoo):
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}", ticker):
        raise DataError("Invalid ticker")
    if provider == "yahoo":
        first = datetime.combine(start, time.min, UTC)
        stop = datetime.combine(end + timedelta(days=1), time.min, UTC)
        response = yahoo.session.get(
            "https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/"
            + ticker,
            params={
                "symbol": ticker,
                "period1": int(first.timestamp()),
                "period2": int(stop.timestamp()),
            },
        )
        if response.status_code != 200:
            raise DataError(f"Yahoo request failed ({response.status_code})")
        return yahoo_series(ticker, response.json()["timeseries"]["result"])
    key = os.getenv("SPARCERO_API_KEY")
    if provider != "sparcero" or not key:
        raise DataError("Sparcero requires SPARCERO_API_KEY")
    try:
        response = httpx.get(
            "https://etfs.sparcero.com/api/1.0/cgi/shares-outstanding/",
            params={"ticker": ticker, "api_key": key},
            timeout=30,
        )
    except httpx.HTTPError:
        raise DataError("Sparcero request failed") from None
    if response.status_code != 200:
        raise DataError(f"Sparcero request failed ({response.status_code})")
    return sparcero_series(response.json())


def compare_series(store, days, series):
    confirmed = set(store.dates())
    report = []
    for day in days:
        reference = {}
        if day in confirmed:
            reference = {r["ticker"]: r for r in store.load(day)["rankings"]}
        groups = {}
        for ticker, rows in series.items():
            if day not in rows:
                status = "missing"
            elif rows[day] is None:
                status = "conflict"
            elif ticker not in reference:
                status = "unverified"
            elif positive(reference[ticker]["shares_outstanding"], "reference") == rows[day]:
                status = "match"
            else:
                status = "mismatch"
            groups.setdefault(status, []).append(ticker)
        report.append({"day": str(day), "confirmed": day in confirmed, "comparison": groups})
    return report
