"""Market-wide closing prices, independent of point-in-time share counts and ranks."""

import csv
import fcntl
import hashlib
import io
import json
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote as urlquote

from marketcap.calendar import (
    NEW_YORK,
    latest_completed,
    previous_session,
    regular_session_open,
    sessions,
)
from marketcap.capture import archive_capture
from marketcap.daily_history import (
    ABSENT_DAY,
    EXCHANGES,
    NO_HISTORY,
    NULL_CLOSE,
    normalize_batch,
)
from marketcap.models import DataError, positive
from marketcap.price_integrity import merge_prices, record, verify_document
from marketcap.providers.price_provider import DailyHistory, IndependentPrices
from marketcap.providers.yahoo import (
    YahooProvider,
    listing_identity,
    reuse_share_evidence,
    select_universe,
    share_checkpoint,
)
from marketcap.storage import Store, atomic_json, json_bytes

BATCH_SIZE = 20
PRICE_BASIS = "yahoo_daily_close_split_adjusted_not_dividend_adjusted"
COLUMNS = ["company_name", "ticker", "close", "trade_date", "currency", "source", "price_basis"]


def recent_closes(
    bundle: dict, target: date, expected_types=None, listings=None, *, candidates=None
) -> dict[str, str]:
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
        if (
            listings is not None
            and quote.get("exchange")
            and EXCHANGES.get(quote["exchange"]) != listings[quote["symbol"]]["exchange"]
        ):
            continue
        try:
            traded = datetime.fromtimestamp(quote["regularMarketTime"], UTC)
            day = traded.astimezone(NEW_YORK).date()
            if traded > captured:
                continue
            if any(
                a.get("meta", {}).get("eventType") != "DIVIDEND"
                for a in quote.get("corporateActions") or []
            ):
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
            price = str(positive(value, "regular close"))
            if day != target or regular_session_open(captured):
                if candidates is not None:
                    candidates[quote["symbol"]] = {
                        "trade_date": str(target),
                        "close": price,
                        "quote_date": str(day),
                        "market_time": quote["regularMarketTime"],
                        "currency": "USD",
                        "exchange": quote.get("exchange"),
                        "instrument_type": quote["quoteType"],
                        "verification_state": "candidate",
                        "evidence_type": "previous_close" if day != target else "late_observation",
                    }
                continue
            values[quote["symbol"]] = price
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return values


def legacy_retry_prices(directory, day, evidence, expected_types, listings=None):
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
            prices, _ = normalize_batch(
                payload, tickers, [day], expected_types=expected_types, listings=listings
            )
            result.update((ticker, PRICE_BASIS, prices[ticker][str(day)]) for ticker in prices)
        except (KeyError, TypeError, ValueError):
            continue
    path = directory / "universe.json"
    if path.exists():
        old = json.loads(path.read_text())
        if old.get("captured_at") == evidence["universe_captured_at"]:
            result.update(
                (ticker, "yahoo_regular_close", price)
                for ticker, price in recent_closes(old, day, expected_types, listings).items()
            )
    return result


def reuse_verified_prices(path, day, now, expected_types, prices, report, listings=None):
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
        if (
            listings is not None
            and "listing" in row
            and row["listing"] != listing_identity(listings[ticker])
        ):
            continue
        if "instrument_type" not in row or (listings is not None and "listing" not in row):
            if legacy is None:
                legacy = legacy_retry_prices(path.parent, day, evidence, expected_types, listings)
            if (ticker, row["price_basis"], close) not in legacy:
                continue
        if row.get("instrument_type", expected_types[ticker]) != expected_types[ticker]:
            continue
        prices[ticker] = {**row, "instrument_type": expected_types[ticker]}
        if listings is not None:
            prices[ticker]["listing"] = listing_identity(listings[ticker])
        if evidence.get("dated_chart", {}).get(ticker) in {"recovered", "reused"}:
            report["dated_chart"][ticker] = "reused"
        if reason := evidence.get("batch_issues", {}).get(ticker):
            report["batch_issues_by_date"].setdefault(str(day), {})[ticker] = reason


class YahooDailyBatch:
    def __init__(self, provider: YahooProvider):
        self.provider = provider
        self.started = datetime.now(UTC)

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
        if start == end == latest_completed(self.started) and not regular_session_open(
            self.started
        ):
            history_range = "1d"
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


def recover_held_bars(
    provider,
    history: DailyHistory,
    current_listings,
    target,
    report,
    *,
    candidate,
    batches,
    current_quotes=None,
    max_batches=None,
    secondary: IndependentPrices | None = None,
):
    """Use newly available dated daily bars with the held day's own listings and shares."""
    store = Store(provider.root)
    day = str(target)
    hold = store.load_holds().get(day)
    if not hold:
        return {}
    if candidate is None:
        report.setdefault("unavailable_holds", []).append(day)
        return {}
    bundle = candidate["bundle"]
    evidence = bundle.get("closing_prices")
    if not evidence:
        return {}
    selected, listings, _ = select_universe(bundle, provider.settings)
    known = {row["ticker"] for row in evidence["prices"]} | bundle.get(
        "subsequent_prices", {}
    ).keys()
    queue_path = provider.root / "recovery" / f"{day}.json"
    state = json.loads(queue_path.read_text()) if queue_path.exists() else {}
    tries = state.get("tickers", {})
    pending = [
        ticker
        for ticker, reason in hold["missing"].items()
        if reason in {"wrong_date", "late_quote"}
        and ticker not in known
        and ticker in selected
        and ticker in current_listings
        and listing_identity(listings[ticker]) == listing_identity(current_listings[ticker])
        and not selected[ticker].get("corporateActions")
        and not (current_quotes or {}).get(ticker, {}).get("corporateActions")
    ]
    unavailable = (
        len(hold["missing"]) - len(pending) - hold.get("counts", {}).get("left_directory", 0)
    )
    issues = {}
    stamped = report.get("attempted_at") or datetime.now(UTC).isoformat()
    types = {t: "ETF" if listings[t]["security_type"] == "ETF" else "EQUITY" for t in pending}
    recovered = {}
    conflicts = []
    attempted = set()
    needed = set(pending)
    for raw in batches:
        needed.difference_update(raw["tickers"])
    protected = set(hold.get("missing_top", []))
    remaining = sorted(
        needed,
        key=lambda t: (
            t not in protected,
            tries.get(t, {}).get("count", 0),
            tries.get(t, {}).get("last_attempt_at", ""),
            t,
        ),
    )
    for offset in range(0, len(remaining), BATCH_SIZE):
        if not provider.budget.can_request() or (
            max_batches is not None and offset >= max_batches * BATCH_SIZE
        ):
            break
        batch = remaining[offset : offset + BATCH_SIZE]
        try:
            payload = history.fetch(batch, target, target)
        except DataError as exc:
            # Only an optional network lookup can be deferred. Corrupt proofs,
            # malformed archives and failures on the requested date still abort.
            if day >= report.get("end_date", day):
                raise
            report.setdefault("deferred_recoveries", {})[day] = str(exc)
            return {}
        batches.append(
            {"tickers": batch, "payload": payload, "fetched_at": datetime.now(UTC).isoformat()}
        )
    for raw in batches:
        batch = raw["tickers"]
        subset = set(batch).intersection(pending)
        if not subset:
            continue
        payload = raw["payload"]
        fetched = raw["fetched_at"]
        key = hashlib.sha256(json_bytes(raw)).hexdigest()
        directory = provider.root / "close-requests" / f"{day}_{day}" / "follow-up"
        atomic_json(directory / f"{key}.json", raw)
        if attempted & subset:
            raise DataError("Duplicate held ticker confirmation")
        attempted.update(subset)
        values, errors = normalize_batch(
            payload, batch, [target], expected_types=types, listings=listings
        )
        for ticker in subset:
            tries[ticker] = {
                "count": tries.get(ticker, {}).get("count", 0) + 1,
                "last_attempt_at": stamped,
            }
            if ticker in errors:
                issues[ticker] = {
                    ABSENT_DAY: "missing_daily_bar",
                    NULL_CLOSE: "null_daily_close",
                    NO_HISTORY: "no_history",
                }.get(errors[ticker], errors[ticker])
        for ticker in sorted(subset.intersection(values)):
            prices = values[ticker]
            quote = selected[ticker]
            try:
                original = positive(quote.get("regularMarketPrice"), "original quote")
            except DataError:
                issues[ticker] = "invalid_original"
                continue
            # Spark rounds some USD bars to cents. A split or any larger
            # disagreement requires new evidence, never a silent substitution.
            if abs(Decimal(prices[day]) - original) > Decimal("0.005"):
                conflicts.append(ticker)
                issues[ticker] = "price_conflict"
                continue
            if secondary is not None:
                independent = secondary.lookup(target, listings[ticker])
                if independent is not None and abs(Decimal(prices[day]) - independent) > Decimal(
                    "0.005"
                ):
                    conflicts.append(ticker)
                    issues[ticker] = "independent_price_conflict"
                    continue
            recovered[ticker] = {
                "ticker": ticker,
                "company_name": listings[ticker]["display_name"],
                "currency": "USD",
                "trade_date": day,
                "close": prices[day],
                "source": "yahoo",
                "price_basis": PRICE_BASIS,
                "instrument_type": types[ticker],
                "listing": listing_identity(listings[ticker]),
                "request": key,
                "captured_at": fetched,
            }
            bundle.setdefault("later_closes", {})[ticker] = {"fetched_at": fetched, "request": key}
    if report.get("candidate_observation"):
        # Only compare indications for the same session. Agreement never qualifies as a bar.
        if report["end_date"] == day:
            key = report["candidate_observation"]
            packet = json.loads(
                (
                    provider.root / "price-evidence" / day / "observations" / f"{key}.json"
                ).read_text()
            )
            indications = packet["quotes"]
            matches = []
            disagreements = []
            for ticker in sorted(set(pending) & indications.keys()):
                try:
                    delta = abs(
                        Decimal(indications[ticker]["close"])
                        - positive(selected[ticker].get("regularMarketPrice"), "original price")
                    )
                except DataError:
                    continue
                (matches if delta <= Decimal("0.005") else disagreements).append(ticker)
            report["indication_comparison"] = {
                "trade_date": day,
                "consistent": matches,
                "conflicting": disagreements,
            }
    summary = {
        "trade_date": day,
        "attempted": len(attempted),
        "recovered": len(recovered),
        "unattempted": len(pending) - len(attempted),
        "unresolved": len(pending) - len(recovered),
        "excluded": unavailable,
        "conflicts": conflicts,
        "issues": issues,
    }
    report.setdefault("follow_up", summary)
    report.setdefault("follow_ups", {})[day] = summary
    atomic_json(
        queue_path,
        {
            "last_attempt_at": stamped if attempted else state.get("last_attempt_at", ""),
            "tickers": tries,
            "result": summary,
        },
    )
    if recovered:
        bundle.setdefault("subsequent_prices", {}).update(recovered)
        provider.follow_ups[day] = {
            "trade_date": day,
            "bundle": bundle,
            "revision": hold.get("candidate_revision"),
        }
    return recovered


def save_prices(root, day, rows, report, tickers=None):
    """Merge a complete collection or a dated confirmation into that day's price file."""
    destination = root / "closing-prices" / f"{day}.json"
    old = json.loads(destination.read_text()) if destination.exists() else None
    if old:
        if old["trade_date"] != day:
            raise DataError("Price file date mismatch")
        verify_document(root, old)
    merged = {row["ticker"]: row for row in old["prices"]} if old else {}
    accepted = merge_prices(root, day, merged, rows, report)
    if tickers is None:
        if len(accepted) != len(rows):
            # Keep conflict evidence but do not partially commit this repair.
            return {}
        # Never claim today's listing set for a follow-up on a historical session.
        if not old:
            raise DataError(f"{day}: cannot merge confirmations without original price file")
        tickers = set(merged) | set(old["missing_tickers"])
        missing = sorted(set(old["missing_in_latest_fetch"]) - rows.keys())
    else:
        missing = sorted(set(tickers) - rows.keys())
    merged.update(accepted)
    document = {
        "trade_date": day,
        "price_basis": "see_individual_rows",
        "missing_tickers": sorted(set(tickers) - merged.keys()),
        "missing_in_latest_fetch": missing,
        "prices": [merged[t] for t in sorted(merged)],
        **{k: old[k] for k in ("quarantined_revision", "restored_capture") if old and k in old},
    }
    if document == old:
        return accepted
    if old:
        revision = hashlib.sha256(json_bytes(old)).hexdigest()
        atomic_json(root / "closing-prices" / "revisions" / day / f"{revision}.json", old)
    atomic_json(destination, document)
    report["updated_dates"].append(day)
    return accepted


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
    provider.follow_ups = {}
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
        # A legacy hold may reference the previous close-status and universe.
        # Resolve it before this attempt replaces either file.
        follow_day = cutoff if regular_session_open(now) else previous_session(cutoff)
        store = Store(root)
        holds = store.load_holds() if scheduled else {}

        def order(label):
            path = root / "recovery" / f"{label}.json"
            last = json.loads(path.read_text())["last_attempt_at"] if path.exists() else ""
            return (
                not bool(holds[label].get("missing_top")),
                last,
                -date.fromisoformat(label).toordinal(),
            )

        queue = sorted((label for label in holds if label <= str(follow_day)), key=order)
        legacy = {
            label: store.load_candidate(label)
            for label in queue
            if not holds[label].get("candidate_revision")
        }
        status_path = root / "close-status.json"
        atomic_json(status_path, report)
        if not days:
            report["state"] = "unchanged"
            atomic_json(status_path, report)
            return report
        try:
            bundle = bundle if bundle is not None else provider.fetch_universe()
            selected, listings, coverage = select_universe(bundle, provider.settings)
            listings = {
                ticker: listing
                for ticker, listing in listings.items()
                if listing["exchange"] in provider.settings.exchanges
                and listing["security_type"] in provider.settings.security_types
            }
            tickers = sorted(listings)
            report["requested_tickers"] = len(tickers)
            report["universe_captured_at"] = bundle["captured_at"]
            directory = root / "close-requests" / f"{start}_{end}"
            expected_types = {
                ticker: "ETF" if row["security_type"] == "ETF" else "EQUITY"
                for ticker, row in listings.items()
            }
            daily = {str(day): {} for day in days}
            candidates_intraday = {}
            normalized = bundle
            if coverage.get("corroborated_etfs") or coverage.get("corroborated_exchanges"):
                normalized = {
                    **bundle,
                    "quotes": [selected.get(q["symbol"], q) for q in bundle["quotes"]],
                }
            quick = (
                recent_closes(
                    normalized, days[0], expected_types, listings, candidates=candidates_intraday
                )
                if len(days) == 1
                else {}
            )
            if candidates_intraday:
                report["unverified_quotes"] = len(candidates_intraday)
                report["candidate_observation"] = record(
                    root,
                    str(days[0]),
                    "observations",
                    {"captured_at": bundle["captured_at"], "quotes": candidates_intraday},
                )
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
                        "listing": listing_identity(listings[ticker]),
                    }
            report["prices_from_regular_quotes"] = len(daily[str(days[0])])
            retry_path = directory / "verified-for-retry.json"
            if scheduled and retry_path.exists():
                reuse_verified_prices(
                    retry_path, cutoff, now, expected_types, daily[str(cutoff)], report, listings
                )
            captured = datetime.fromisoformat(bundle["captured_at"])
            can_checkpoint = (
                scheduled
                and captured.tzinfo is not None
                and latest_completed(captured) == cutoff
                and not regular_session_open(captured)
            )

            # Intraday observations cannot replace even a single stored closing price.
            saved = root / "closing-prices" / f"{cutoff}.json"
            if scheduled and regular_session_open(captured) and saved.exists():
                document = json.loads(saved.read_text())
                verify_document(root, document)
                if document["trade_date"] != str(cutoff):
                    raise DataError("Mismatched stored trade date")
                valid = daily[str(cutoff)]
                for row in document["prices"]:
                    ticker = row["ticker"]
                    if (
                        ticker in listings
                        and row.get("verification_state") == "confirmed"
                        and row.get("listing") == listing_identity(listings[ticker])
                        and row.get("instrument_type") == expected_types[ticker]
                    ):
                        valid[ticker] = row
            if regular_session_open(captured) != regular_session_open(now):
                queue = []
            batches = []
            if can_checkpoint:
                shares_path = directory / "verified-shares.json"
                rejected = coverage["rejected_share_evidence"]
                previous = None
                if shares_path.exists():
                    previous = json.loads(shares_path.read_text())
                elif (directory / "universe.json").exists():
                    old = json.loads((directory / "universe.json").read_text())
                    old_selected, old_listings, old_coverage = select_universe(
                        old, provider.settings
                    )
                    previous = share_checkpoint(
                        old, old_selected, old_listings, old_coverage["rejected_share_evidence"]
                    )
                if previous:
                    reused = reuse_share_evidence(bundle, listings, selected, rejected, previous)
                    if reused:
                        bundle = {
                            **bundle,
                            "previous_shares": {
                                "captured_at": previous["captured_at"],
                                "rows": reused,
                            },
                        }
                        selected, _, coverage = select_universe(bundle, provider.settings)
                report["reused_shares"] = coverage["reused_shares"]
                atomic_json(shares_path, share_checkpoint(bundle, selected, listings, rejected))
            provider.captured_universe = bundle
            atomic_json(directory / "universe.json", bundle)

            if can_checkpoint:
                archive_capture(root, str(cutoff), bundle)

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

            if can_checkpoint and daily[str(cutoff)]:
                checkpoint()
            pending = [
                ticker
                for ticker in tickers
                if ticker not in daily[str(days[0])] and ticker not in candidates_intraday
            ]
            ranks = {}
            if scheduled:
                store = Store(root)
                prior = [day for day in store.dates() if day < cutoff]
                if prior:
                    ranks = {r["ticker"]: r["rank"] for r in store.load(prior[-1])["rankings"]}
                    pending.sort(key=lambda ticker: ranks.get(ticker, float("inf")))
            report["processed_tickers"] = len(tickers) - len(pending)
            report["reused_prices"] = (
                len(daily[str(days[0])]) - report["prices_from_regular_quotes"]
            )
            history = YahooDailyBatch(provider)
            print(f"Validating {len(pending)} unresolved daily prices", flush=True)
            for offset in range(0, len(pending), BATCH_SIZE):
                batch = pending[offset : offset + BATCH_SIZE]
                key = hashlib.sha256(json_bytes(batch)).hexdigest()[:24]
                path = directory / f"{key}.json"
                if resume and path.exists():
                    payload = json.loads(path.read_text())["payload"]
                else:
                    if scheduled and not provider.budget.can_request():
                        report["unattempted_batches"] = len(pending) - offset
                        break
                    payload = history.fetch(batch, start, end)
                    raw = {
                        "tickers": batch,
                        "fetched_at": datetime.now(UTC).isoformat(),
                        "payload": payload,
                    }
                    atomic_json(path, raw)
                    if str(cutoff) in queue:
                        batches.append(raw)
                values, errors = normalize_batch(
                    payload,
                    batch,
                    days,
                    report["batch_issues_by_date"],
                    expected_types=expected_types,
                    listings=listings,
                )
                report["failed_tickers"].update(errors)
                report["batch_recovered"] = report.get("batch_recovered", 0) + len(values)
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
                            "listing": listing_identity(listings[ticker]),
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
            # Resolve current-session bars before spending remaining calls on older holds.
            # The batch requests always get first use of the shared HTTP budget.
            # pending is already ordered by the last confirmed ranking.
            if can_checkpoint and ranks:
                attempts_path = directory / "dated-chart-attempts.json"
                attempts = json.loads(attempts_path.read_text()) if attempts_path.exists() else {}
                candidates = [
                    ticker
                    for ticker in pending
                    if report["failed_tickers"].get(ticker) in {ABSENT_DAY, NULL_CLOSE, NO_HISTORY}
                    or (
                        report["failed_tickers"].get(ticker)
                        in {"instrument_type_mismatch", "exchange_mismatch"}
                        and selected.get(ticker, {}).get("quoteType") == expected_types[ticker]
                        and EXCHANGES.get(selected[ticker].get("exchange"))
                        == listings[ticker]["exchange"]
                        and selected[ticker].get("sharesOutstanding")
                        and not selected[ticker].get("corporateActions")
                    )
                ]
                close_time = sessions(cutoff, cutoff)[cutoff].timestamp()

                def priority(ticker):
                    quote = selected.get(ticker, {})
                    stamp = quote.get("regularMarketTime")
                    late = (
                        isinstance(stamp, (int, float))
                        and close_time + 60 < stamp <= captured.timestamp()
                        and datetime.fromtimestamp(stamp, NEW_YORK).date() == cutoff
                    )
                    return (
                        ranks.get(ticker, float("inf")) > provider.settings.protected_top_ranks,
                        attempts.get(ticker, {}).get("count", 0),
                        ticker not in ranks,
                        not late,
                        not quote.get("sharesOutstanding"),
                        ranks.get(ticker, float("inf")),
                    )

                candidates.sort(key=priority)
                report["chart_candidates"] = len(candidates)
                report["chart_first_attempts"] = report["chart_repeat_attempts"] = 0
                for ticker in candidates:
                    if not provider.budget.can_request():
                        break
                    print(
                        f"Individual daily bar {ticker}, requests "
                        f"{provider.requests_made}/{provider.budget.limit}",
                        flush=True,
                    )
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
                        payload,
                        [ticker],
                        [cutoff],
                        expected_types=expected_types,
                        listings=listings,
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
                        "listing": listing_identity(listings[ticker]),
                    }
                    report["dated_chart"][ticker] = "recovered"
                    del report["failed_tickers"][ticker]
                    checkpoint()
            for pos, label in enumerate(queue):
                target = date.fromisoformat(label)
                quota = max(
                    1, (provider.budget.limit - provider.budget.calls) // (len(queue) - pos)
                )
                print(f"Rechecking held date {label} ({pos + 1}/{len(queue)})", flush=True)
                extra = recover_held_bars(
                    provider,
                    history,
                    listings,
                    target,
                    report,
                    candidate=legacy[label] if label in legacy else store.load_candidate(label),
                    batches=batches if target == cutoff else [],
                    current_quotes=selected,
                    max_batches=quota,
                    secondary=provider.secondary_prices,
                )
                if extra and target != cutoff:
                    accepted = save_prices(root, label, extra, report)
                    if len(accepted) != len(extra):
                        provider.follow_ups.pop(label, None)
                        report.setdefault("deferred_recoveries", {})[label] = (
                            "conflicting historical confirmation"
                        )
                elif extra:
                    for ticker, row in extra.items():
                        daily[label][ticker] = row
                        report["failed_tickers"].pop(ticker, None)
            report["completed_at"] = datetime.now(UTC).isoformat()
            for day, rows in daily.items():
                accepted = save_prices(root, day, rows, report, tickers)
                if day in provider.follow_ups and report.get("price_conflicts", {}).get(day):
                    raise DataError(f"{day}: conflicting historical confirmation")
                daily[day] = accepted
                missing = sorted(set(tickers) - accepted.keys())
                report["missing_by_date"][day] = missing
            report["missing_reasons"] = {}
            for label, missing in report["missing_by_date"].items():
                conflicts = set(report.get("price_conflicts", {}).get(label, []))
                issues = report["batch_issues_by_date"].get(label, {})
                default = "unattempted" if report.get("unattempted_batches") else "unresolved"
                reasons = Counter()
                for ticker in missing:
                    reason = issues.get(ticker, report["failed_tickers"].get(ticker, default))
                    if label == str(cutoff):
                        reason = report["dated_chart"].get(ticker, reason)
                    if ticker in conflicts:
                        reason = "price_conflict"
                    reasons[reason] += 1
                report["missing_reasons"][label] = dict(reasons)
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
                    "price_conflicts": report.get("price_conflicts", {}).get(str(cutoff), []),
                    "batch_issues": report["batch_issues_by_date"].get(str(cutoff), {}),
                    "dated_chart": report["dated_chart"],
                    "prices": list(daily[str(cutoff)].values()),
                }
                if can_checkpoint:
                    archive_capture(root, str(cutoff), bundle, provider.captured_closes)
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
            if provider.screener_issues:
                report["screener_issues"] = provider.screener_issues
                atomic_json(
                    root / "inspection" / "screener" / f"{now.strftime('%Y%m%dT%H%M%S%f')}.json",
                    provider.screener_issues,
                )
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
        document = json.loads(path.read_text())
        if document["trade_date"] != path.stem:
            raise DataError("Closing prices document date mismatch")
        verify_document(root, document)
        writer.writerows(document["prices"])
    (destination / "close-history.csv").write_text(stream.getvalue(), encoding="utf-8")
    return [path.stem for path in paths]
