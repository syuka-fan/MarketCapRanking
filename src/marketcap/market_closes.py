"""Market-wide closing prices, independent of point-in-time share counts and ranks."""

import csv
import fcntl
import hashlib
import io
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote as urlquote

from marketcap.calendar import (
    NEW_YORK,
    latest_completed,
    previous_session,
    regular_session_open,
    sessions,
)
from marketcap.daily_history import (
    ABSENT_DAY,
    NO_HISTORY,
    NULL_CLOSE,
    normalize_batch,
)
from marketcap.models import DataError, positive
from marketcap.providers.yahoo import YahooProvider, select_universe
from marketcap.storage import Store, atomic_json, json_bytes

BATCH_SIZE = 20
PRICE_BASIS = "yahoo_daily_close_split_adjusted_not_dividend_adjusted"
COLUMNS = ["company_name", "ticker", "close", "trade_date", "currency", "source", "price_basis"]


def recent_closes(bundle: dict, target: date, expected_types=None) -> dict[str, str]:
    """Use dated regular quotes only; never use today's shares to infer yesterday's cap."""
    captured = datetime.fromisoformat(bundle["captured_at"])
    close_at = sessions(target, target)[target]
    if captured.tzinfo is None or captured < close_at:
        return {}
    values = {}
    for quote in bundle["quotes"]:
        if quote.get("currency") != "USD" or quote.get("quoteType") not in {"EQUITY", "ETF"}:
            continue
        if expected_types is not None and expected_types.get(quote["symbol"]) != quote["quoteType"]:
            continue
        try:
            traded = datetime.fromtimestamp(quote["regularMarketTime"], UTC)
            day = traded.astimezone(NEW_YORK).date()
            if traded > captured:
                continue
            if day == target and traded <= close_at + timedelta(seconds=60):
                value = quote["regularMarketPrice"]
            elif (
                quote.get("marketState") == "REGULAR"
                and day == captured.astimezone(NEW_YORK).date()
                and previous_session(day) == target
            ):
                value = quote["regularMarketPreviousClose"]
            else:
                continue
            values[quote["symbol"]] = str(positive(value, "regular close"))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return values


def legacy_retry_prices(directory, day, evidence, expected_types):
    """Recover price, basis and type evidence for checkpoints written before typed rows."""
    result = set()
    verified = datetime.fromisoformat(evidence["verified_at"])
    for path in [
        *directory.glob("????????????????????????.json"),
        *directory.glob("dated-chart/*.json"),
    ]:
        try:
            raw = json.loads(path.read_text())
            stamp = datetime.fromisoformat(raw["fetched_at"])
            if (
                stamp.tzinfo is None
                or stamp > verified
                or latest_completed(stamp) != day
                or regular_session_open(stamp)
            ):
                continue
            if "chart" in raw:
                tickers = [raw["ticker"]]
                payload = {
                    "result": [{"symbol": raw["ticker"], "response": raw["chart"]["result"]}]
                }
            else:
                tickers, payload = raw["tickers"], raw["payload"]
            prices, _ = normalize_batch(payload, tickers, [day], expected_types=expected_types)
            result.update((ticker, PRICE_BASIS, prices[ticker][str(day)]) for ticker in prices)
        except (KeyError, TypeError, ValueError):
            continue
    path = directory / "universe.json"
    if path.exists():
        old = json.loads(path.read_text())
        if old.get("captured_at") == evidence["universe_captured_at"]:
            result.update(
                (ticker, "yahoo_regular_close", price)
                for ticker, price in recent_closes(old, day, expected_types).items()
            )
    return result


def reuse_verified_prices(path, day, now, expected_types, prices, report):
    evidence = json.loads(path.read_text())
    verified = datetime.fromisoformat(evidence["verified_at"])
    captured = datetime.fromisoformat(evidence["universe_captured_at"])
    if (
        evidence["trade_date"] != str(day)
        or verified.tzinfo is None
        or captured.tzinfo is None
        or not captured <= verified <= now
        or any(
            latest_completed(stamp) != day or regular_session_open(stamp)
            for stamp in (captured, verified)
        )
    ):
        return
    legacy = None
    for row in evidence["prices"]:
        ticker = row.get("ticker")
        if (
            ticker in prices
            or ticker not in expected_types
            or row.get("trade_date") != str(day)
            or row.get("currency") != "USD"
            or row.get("source") != "yahoo"
            or row.get("price_basis") not in {"yahoo_regular_close", PRICE_BASIS}
        ):
            continue
        try:
            close = str(positive(row.get("close"), "retry close"))
        except DataError:
            continue
        if "instrument_type" not in row:
            if legacy is None:
                legacy = legacy_retry_prices(path.parent, day, evidence, expected_types)
            if (ticker, row["price_basis"], close) not in legacy:
                continue
        elif row["instrument_type"] != expected_types[ticker]:
            continue
        prices[ticker] = {**row, "instrument_type": expected_types[ticker]}
        if evidence.get("dated_chart", {}).get(ticker) in {"recovered", "reused"}:
            report["dated_chart"][ticker] = "reused"
        if reason := evidence.get("batch_issues", {}).get(ticker):
            report["batch_issues_by_date"].setdefault(str(day), {})[ticker] = reason


class YahooDailyBatch:
    def __init__(self, provider: YahooProvider):
        self.provider = provider

    def fetch(self, tickers: list[str], start: date, end: date) -> dict:
        # Spark ignores period1/period2. Request a covering range and filter by
        # exchange-local dates in normalize_batch. At most 20 symbols per request.
        age = (datetime.now(UTC).date() - start).days
        history_range = next(
            (
                label
                for limit, label in ((28, "1mo"), (350, "1y"), (700, "2y"), (1700, "5y"))
                if age < limit
            ),
            "max",
        )
        response = self.provider.session.get(
            "https://query1.finance.yahoo.com/v7/finance/spark",
            params={
                "symbols": ",".join(tickers),
                "range": history_range,
                "interval": "1d",
                "includePrePost": "false",
            },
        )
        if response.status_code != 200:
            raise DataError(f"Yahoo daily batch returned HTTP {response.status_code}")
        payload = response.json().get("spark", {})
        if payload.get("error") or not isinstance(payload.get("result"), list):
            raise DataError("Yahoo daily batch is unavailable")
        return payload

    def fetch_day(self, ticker: str, day: date) -> dict:
        start = datetime.combine(day, datetime.min.time(), NEW_YORK)
        response = self.provider.session.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/" + urlquote(ticker, safe=""),
            params={
                "period1": int(start.timestamp()),
                "period2": int((start + timedelta(days=1)).timestamp()),
                "interval": "1d",
                "includePrePost": "false",
            },
        )
        if response.status_code == 404:
            return {"result": [], "error": {"code": "Not Found"}}
        if response.status_code != 200:
            raise DataError(f"Yahoo dated chart returned HTTP {response.status_code}")
        chart = response.json()["chart"]
        if chart.get("error"):
            raise DataError("Yahoo dated chart is unavailable")
        return chart


def collect_market_closes(
    provider: YahooProvider,
    *,
    start: date | None = None,
    end: date | None = None,
    now: datetime | None = None,
    bundle: dict | None = None,
    resume: bool = False,
) -> dict:
    """Default to exactly the last completed session; explicit dates opt into backfill.

    Current listing membership is the discovery set, not a claim about historical
    membership. Missing prices are recorded, never forward-filled. Historical share
    counts are not inferred from the current universe.
    """
    now = now or datetime.now(UTC)
    provider.captured_closes = None
    cutoff = latest_completed(now)
    scheduled = start is None and end is None
    end = end or cutoff
    start = start or end
    if end > cutoff or start > end:
        raise DataError("Request must cover completed US sessions only")
    days = list(sessions(start, end))
    root = provider.root
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".closes.lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DataError("Another closing-price collector is running") from None
        report = {
            "state": "running",
            "attempted_at": now.isoformat(),
            "start_date": str(start),
            "end_date": str(end),
            "trade_dates": [str(day) for day in days],
            "requested_tickers": 0,
            "processed_tickers": 0,
            "failed_tickers": {},
            "batch_issues_by_date": {},
            "dated_chart": {},
            "missing_by_date": {},
            "updated_dates": [],
            "price_basis": PRICE_BASIS,
            "universe_basis": "current_listing_directory",
            "historical_market_caps_reconstructed": False,
        }
        status_path = root / "close-status.json"
        atomic_json(status_path, report)
        if not days:
            report["state"] = "unchanged"
            atomic_json(status_path, report)
            return report
        try:
            bundle = bundle if bundle is not None else provider.fetch_universe()
            _, listings, _ = select_universe(bundle, provider.settings)
            listings = {
                ticker: listing
                for ticker, listing in listings.items()
                if listing["exchange"] in provider.settings.exchanges
                and listing["security_type"] in provider.settings.security_types
            }
            tickers = sorted(listings)
            provider.captured_universe = bundle
            report["requested_tickers"] = len(tickers)
            report["universe_captured_at"] = bundle["captured_at"]
            directory = root / "close-requests" / f"{start}_{end}"
            expected_types = {
                ticker: "ETF" if row["security_type"] == "ETF" else "EQUITY"
                for ticker, row in listings.items()
            }
            daily = {str(day): {} for day in days}
            quick = recent_closes(bundle, days[0], expected_types) if len(days) == 1 else {}
            for ticker, close in quick.items():
                if ticker in listings:
                    daily[str(days[0])][ticker] = {
                        "company_name": listings[ticker]["display_name"],
                        "ticker": ticker,
                        "close": close,
                        "trade_date": str(days[0]),
                        "currency": "USD",
                        "source": "yahoo",
                        "price_basis": "yahoo_regular_close",
                        "instrument_type": expected_types[ticker],
                    }
            report["prices_from_regular_quotes"] = len(daily[str(days[0])])
            retry_path = directory / "verified-for-retry.json"
            if scheduled and retry_path.exists() and not regular_session_open(now):
                reuse_verified_prices(
                    retry_path, cutoff, now, expected_types, daily[str(cutoff)], report
                )
            atomic_json(directory / "universe.json", bundle)
            captured = datetime.fromisoformat(bundle["captured_at"])
            can_checkpoint = (
                scheduled
                and captured.tzinfo is not None
                and latest_completed(captured) == cutoff
                and not regular_session_open(captured)
            )

            def checkpoint():
                if not can_checkpoint:
                    return
                verified = datetime.now(UTC)
                if (
                    captured <= verified
                    and latest_completed(verified) == cutoff
                    and not regular_session_open(verified)
                ):
                    atomic_json(
                        retry_path,
                        {
                            "trade_date": str(cutoff),
                            "verified_at": verified.isoformat(),
                            "universe_captured_at": bundle["captured_at"],
                            "batch_issues": report["batch_issues_by_date"].get(str(cutoff), {}),
                            "dated_chart": report["dated_chart"],
                            "prices": list(daily[str(cutoff)].values()),
                        },
                    )

            pending = [ticker for ticker in tickers if ticker not in daily[str(days[0])]]
            ranks = {}
            if scheduled:
                store = Store(root)
                prior = [day for day in store.dates() if day < cutoff]
                if prior:
                    ranks = {r["ticker"]: r["rank"] for r in store.load(prior[-1])["rankings"]}
                    pending.sort(key=lambda ticker: ranks.get(ticker, float("inf")))
            report["processed_tickers"] = len(tickers) - len(pending)
            history = YahooDailyBatch(provider)
            for offset in range(0, len(pending), BATCH_SIZE):
                batch = pending[offset : offset + BATCH_SIZE]
                key = hashlib.sha256(json_bytes(batch)).hexdigest()[:24]
                path = directory / f"{key}.json"
                if resume and path.exists():
                    payload = json.loads(path.read_text())["payload"]
                else:
                    payload = history.fetch(batch, start, end)
                    atomic_json(
                        path,
                        {
                            "tickers": batch,
                            "fetched_at": datetime.now(UTC).isoformat(),
                            "payload": payload,
                        },
                    )
                values, errors = normalize_batch(
                    payload,
                    batch,
                    days,
                    report["batch_issues_by_date"],
                    expected_types=expected_types,
                )
                report["failed_tickers"].update(errors)
                for ticker, prices in values.items():
                    for day, close in prices.items():
                        daily[day][ticker] = {
                            "company_name": listings[ticker]["display_name"],
                            "ticker": ticker,
                            "close": close,
                            "trade_date": day,
                            "currency": "USD",
                            "source": "yahoo",
                            "price_basis": PRICE_BASIS,
                            "instrument_type": expected_types[ticker],
                        }
                if values:
                    checkpoint()
                report["processed_tickers"] += len(batch)
                report["api_requests"] = provider.requests_made
                atomic_json(status_path, report)
                print(
                    f"Closing prices: {report['processed_tickers']}/{len(tickers)} tickers",
                    flush=True,
                )
            # The batch requests always get first use of the shared HTTP budget.
            # pending is already ordered by the last confirmed ranking.
            if can_checkpoint and ranks:
                attempts_path = directory / "dated-chart-attempts.json"
                attempts = json.loads(attempts_path.read_text()) if attempts_path.exists() else {}
                candidates = [
                    ticker
                    for ticker in pending
                    if ticker in ranks
                    and report["failed_tickers"].get(ticker)
                    in {
                        ABSENT_DAY,
                        NULL_CLOSE,
                        NO_HISTORY,
                    }
                ]
                candidates.sort(key=lambda t: (attempts.get(t, {}).get("count", 0), ranks[t]))
                report["chart_candidates"] = len(candidates)
                report["chart_first_attempts"] = report["chart_repeat_attempts"] = 0
                for ticker in candidates:
                    budget = provider.budget
                    if (
                        budget.calls
                        + 1
                        + min(
                            budget.network_retries,
                            budget.network_retry_limit - budget.network_retries_used,
                        )
                        > budget.limit
                    ):
                        break
                    count = attempts.get(ticker, {}).get("count", 0)
                    report["chart_repeat_attempts" if count else "chart_first_attempts"] += 1
                    attempts[ticker] = {"count": count + 1, "result": "started"}
                    atomic_json(attempts_path, attempts)
                    try:
                        chart = history.fetch_day(ticker, cutoff)
                    except Exception as exc:
                        reason = str(exc) if isinstance(exc, DataError) else type(exc).__name__
                        report["dated_chart"][ticker] = attempts[ticker]["result"] = reason
                        atomic_json(attempts_path, attempts)
                        checkpoint()
                        raise
                    key = hashlib.sha256(ticker.encode()).hexdigest()[:24]
                    atomic_json(
                        directory / "dated-chart" / f"{key}.json",
                        {
                            "ticker": ticker,
                            "trade_date": str(cutoff),
                            "fetched_at": datetime.now(UTC).isoformat(),
                            "chart": chart,
                        },
                    )
                    rows = chart.get("result") or []
                    payload = {"result": [{"symbol": ticker, "response": rows}]}
                    values, errors = normalize_batch(
                        payload, [ticker], [cutoff], expected_types=expected_types
                    )
                    attempts[ticker]["result"] = errors.get(ticker, "recovered")
                    atomic_json(attempts_path, attempts)
                    if ticker in errors:
                        report["dated_chart"][ticker] = errors[ticker]
                        continue
                    daily[str(cutoff)][ticker] = {
                        "company_name": listings[ticker]["display_name"],
                        "ticker": ticker,
                        "trade_date": str(cutoff),
                        "currency": "USD",
                        "source": "yahoo",
                        "price_basis": PRICE_BASIS,
                        "close": values[ticker][str(cutoff)],
                        "instrument_type": expected_types[ticker],
                    }
                    report["dated_chart"][ticker] = "recovered"
                    del report["failed_tickers"][ticker]
                    checkpoint()
            for day, rows in daily.items():
                missing = sorted(set(tickers) - rows.keys())
                report["missing_by_date"][day] = missing
                destination = root / "closing-prices" / f"{day}.json"
                # Preserve previously verified rows when a provider omits a ticker today.
                old = json.loads(destination.read_text()) if destination.exists() else None
                merged = {row["ticker"]: row for row in old["prices"]} if old else {}
                merged.update(rows)
                document = {
                    "trade_date": day,
                    "price_basis": "see_individual_rows",
                    "missing_tickers": sorted(set(tickers) - merged.keys()),
                    "missing_in_latest_fetch": missing,
                    "prices": [merged[ticker] for ticker in sorted(merged)],
                }
                if old != document:
                    if old:
                        revision = hashlib.sha256(json_bytes(old)).hexdigest()
                        atomic_json(
                            root / "closing-prices" / "revisions" / day / f"{revision}.json", old
                        )
                    atomic_json(destination, document)
                    report["updated_dates"].append(day)
            report["counts_by_date"] = {day: len(rows) for day, rows in daily.items()}
            report["state"] = "partial" if any(report["missing_by_date"].values()) else "ok"
            report["completed_at"] = datetime.now(UTC).isoformat()
            verified = datetime.fromisoformat(report["completed_at"])
            if (
                str(cutoff) in daily
                and latest_completed(captured) == cutoff
                and latest_completed(verified) == cutoff
                and not regular_session_open(captured)
                and not regular_session_open(verified)
            ):
                # Only pair this capture's share counts with its own completed
                # session. Never attach historical backfill prices to today's shares.
                provider.captured_closes = {
                    "trade_date": str(cutoff),
                    "universe_captured_at": bundle["captured_at"],
                    "verified_at": report["completed_at"],
                    "batch_issues": report["batch_issues_by_date"].get(str(cutoff), {}),
                    "dated_chart": report["dated_chart"],
                    "prices": list(daily[str(cutoff)].values()),
                }
                if scheduled:
                    if report["missing_by_date"][str(cutoff)]:
                        atomic_json(retry_path, provider.captured_closes)
                    else:
                        retry_path.unlink(missing_ok=True)
        except Exception as exc:
            report["state"] = "error"
            report["error"] = (
                str(exc) if isinstance(exc, DataError) else "Closing-price request failed"
            )
            raise
        finally:
            report["api_requests"] = provider.requests_made
            atomic_json(status_path, report)
        return report


def export_closes(root: Path, destination: Path) -> list[str]:
    paths = sorted((root / "closing-prices").glob("????-??-??.json"))
    if not paths:
        return []
    destination.mkdir(parents=True, exist_ok=True)
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=COLUMNS, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for path in paths:
        writer.writerows(json.loads(path.read_text())["prices"])
    (destination / "close-history.csv").write_text(stream.getvalue(), encoding="utf-8")
    return [path.stem for path in paths]
