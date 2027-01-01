"""Keyless, batched Yahoo Finance quotes with Nasdaq's public listing directories.

This source captures the latest closed session only. It cannot reconstruct historical
company capitalization or historical listing membership from today's metadata.
"""

import csv
import hashlib
import io
import json
import math
import random
import re
import time
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import yfinance as yf
from curl_cffi import requests
from curl_cffi.const import CurlECode
from curl_cffi.requests.exceptions import ConnectionError, SSLError, Timeout
from yfinance.config import YfConfig
from yfinance.data import YfData

from marketcap.calendar import (
    NEW_YORK,
    latest_completed,
    previous_session,
    regular_session_open,
    sessions,
)
from marketcap.continuity import RankingHeld, check_candidate
from marketcap.daily_history import EXCHANGES, archived_batch_issues, normalize_batch
from marketcap.instrument_validation import corroborated_american_listing, corroborated_etf
from marketcap.models import DataError, Settings, positive
from marketcap.price_integrity import IncompleteRefresh, RankingConflict, reconcile_ranking
from marketcap.providers.supplements import etf_units, fetch_supplements, kis_rows, stock_units
from marketcap.share_integrity import action_evidence, provider_factor, share_change
from marketcap.storage import Store, atomic_json, save_bundle

METHOD = "ticker_price_x_ticker_shares_outstanding_v2"


def previous_listings(store, dates, needed):
    """Compare each returning listing to its most recent observation."""
    for start in reversed(dates):
        if not needed:
            break
        snap = store.load(start)
        rows = {r["ticker"]: r for r in snap["rankings"] if r["ticker"] in needed}
        if not rows:
            continue
        prices = {r["ticker"]: r["close"] for r in snap["prices"]}
        securities = {r["ticker"]: r for r in snap["securities"]}
        for t, r in rows.items():
            needed.remove(t)
            yield start, r, prices[t], securities[t]


def ticker_capitalization(quote: dict) -> dict:
    """Use the listed share class/ADR/ETF units, never issuer-equivalent shares or AUM."""
    price = positive(quote.get("regularMarketPrice"), "ticker price")
    shares = positive(quote.get("sharesOutstanding"), "ticker shares outstanding")
    with localcontext() as ctx:
        ctx.prec = 40
        amount = (price * shares).quantize(positive("0.01", "precision"), rounding=ROUND_HALF_UP)
    return {
        "market_cap_usd": str(amount),
        "shares_outstanding": str(shares),
        "method": METHOD,
        "shares_captured_at": quote.get("shares_captured_at"),
        "shares_source": quote.get("shares_source", "Yahoo Finance"),
    }


class UniverseChanged(DataError):
    """The listing set moved while a paginated batch was being read."""


class ExchangeMismatch(UniverseChanged):
    """The row is outside the requested exchange partition."""


class DuplicateTicker(UniverseChanged):
    """Overlapping pages require a smaller discovery query."""


class RequestBudget:
    def __init__(self, settings: Settings):
        self.limit = settings.max_requests_per_run
        self.interval = 60 / settings.requests_per_minute
        self.calls = 0
        self.last = 0.0
        self.started = time.monotonic()
        self.stop_reason = None
        self.network_retries = settings.network_retries
        self.network_retry_limit = settings.max_network_retries_per_run
        self.network_retries_used = 0

    def can_request(self):
        retries = min(self.network_retries, self.network_retry_limit - self.network_retries_used)
        return not self.stop_reason and self.calls + 1 + retries <= self.limit

    def acquire(self):
        if self.stop_reason:
            raise DataError(self.stop_reason)
        if self.calls >= self.limit:
            self.stop_reason = "Public data request budget exhausted; no further requests sent"
            raise DataError(self.stop_reason)
        time.sleep(max(0, self.interval - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        self.calls += 1
        if self.calls % 10 == 0:
            print(
                f"{datetime.now(UTC).isoformat()} requests {self.calls}/{self.limit}, "
                f"{self.limit - self.calls} remaining, retries {self.network_retries_used}, "
                f"elapsed {time.monotonic() - self.started:.0f}s",
                flush=True,
            )


class BudgetSession(requests.Session):
    def __init__(self, budget: RequestBudget):
        super().__init__(impersonate="chrome")
        self.budget = budget

    def request(self, method, url, *args, **kwargs):
        # Restrict replay to Yahoo's read-only endpoints, including screener POSTs.
        parsed = urlsplit(url)
        endpoint = f"{parsed.hostname}{parsed.path}"
        read_only = method.upper() == "GET" or (
            method.upper() == "POST"
            and parsed.hostname in {"query1.finance.yahoo.com", "query2.finance.yahoo.com"}
            and parsed.path == "/v1/finance/screener"
        )
        kwargs["timeout"] = 30
        for attempt in range(self.budget.network_retries + 1):
            self.budget.acquire()
            started = time.monotonic()
            try:
                response = super().request(method, url, *args, **kwargs)
            except (Timeout, ConnectionError) as exc:
                transient = isinstance(exc, Timeout) or (
                    not isinstance(exc, SSLError)
                    and exc.code
                    in {
                        0,
                        CurlECode.COULDNT_RESOLVE_HOST,
                        CurlECode.COULDNT_CONNECT,
                        CurlECode.GOT_NOTHING,
                        CurlECode.SEND_ERROR,
                        CurlECode.RECV_ERROR,
                    }
                )
                if not transient or not read_only:
                    raise
                elapsed = time.monotonic() - started
                exhausted = (
                    attempt == self.budget.network_retries
                    or self.budget.network_retries_used >= self.budget.network_retry_limit
                )
                if exhausted:
                    print(
                        f"Yahoo request failed: {method} {endpoint}; {type(exc).__name__}; "
                        f"elapsed={elapsed:.1f}s; attempts={attempt + 1}; retry limit reached",
                        flush=True,
                    )
                    raise DataError(
                        f"Yahoo request failed: {type(exc).__name__} at {endpoint}; "
                        f"retry limit reached after {attempt + 1} attempts"
                    ) from None
                # No extra request or backoff once the shared budget has stopped.
                if self.budget.stop_reason or self.budget.calls >= self.budget.limit:
                    self.budget.stop_reason = self.budget.stop_reason or (
                        "Public data request budget exhausted; no further requests sent"
                    )
                    raise DataError(self.budget.stop_reason) from None
                delay = min(15, 5 * (3**attempt)) + random.uniform(0, 1)
                print(
                    f"Yahoo request retry: {method} {endpoint}; {type(exc).__name__}; "
                    f"elapsed={elapsed:.1f}s; attempt={attempt + 1}; wait={delay:.1f}s",
                    flush=True,
                )
                time.sleep(delay)
                self.budget.network_retries_used += 1
                continue
            if response.status_code == 429:
                self.budget.stop_reason = "Yahoo rate limit reached; stopping without rapid retries"
                raise DataError(self.budget.stop_reason)
            if attempt and response.status_code < 400:
                print(
                    f"Yahoo request recovered: {method} {endpoint}; "
                    f"status={response.status_code}; attempts={attempt + 1}",
                    flush=True,
                )
            return response


def listing_rows(text: str, nasdaq: bool, reference: dict | None = None) -> dict[str, dict]:
    records = {}
    for row in csv.DictReader(io.StringIO(text), delimiter="|"):
        symbol = row.get("Symbol" if nasdaq else "ACT Symbol", "")
        if not symbol or "$" in symbol or symbol.startswith("File Creation Time"):
            continue
        name = row.get("Security Name", "")
        yahoo_symbol = symbol.replace(".", "-")
        extra = (reference or {}).get(yahoo_symbol, {})
        exchange = (
            "XNAS"
            if nasdaq
            else {"N": "XNYS", "A": "XASE", "P": "ARCX", "Z": "BATS"}.get(row.get("Exchange"))
        )
        if not exchange or row.get("Test Issue") != "N":
            continue
        if row.get("ETF") == "Y":
            if re.search(r"\b(ETN|exchange.traded notes?)\b", name, re.I):
                continue
            security_type = "ETF"
        elif re.search(r"\b(preferred|pfd|warrants?|units?|notes?|rights?|ETN)\b", name, re.I):
            continue
        elif extra.get("security_type") == "ADR" or re.search(
            r"\b(ADR|ADS|depositary|depository)\b",
            name,
            re.I,
        ):
            security_type = "ADR"
        elif re.search(
            r"\b(common stock|common shares?|ordinary shares?|capital stock)\b", name, re.I
        ):
            security_type = "CS"
        else:
            continue
        records[yahoo_symbol] = {
            "ticker": yahoo_symbol,
            "listing_name": name,
            "exchange": exchange,
            "security_type": security_type,
            "display_name": extra.get("name") or name,
        }
    if not records:
        raise DataError("Public listing directory is empty or its schema has changed")
    return records


def issuer_name(quote: dict) -> str:
    name = (quote.get("longName") or quote.get("shortName") or "").strip()
    name = re.sub(
        r"\s+[-–]\s+(?:Class\s+\S+\s+)?(?:Common|Capital|Ordinary).*?$", "", name, flags=re.I
    )
    name = re.sub(
        r"\s+(?:Class\s+[A-Z](?:\s+(?:Common|Capital)\s+Stock)?|Common Stock)$",
        "",
        name,
        flags=re.I,
    ).strip()
    if not name:
        raise DataError("Yahoo quote has no company name")
    return name


# TradingView uses AMEX for Arca ETFs (e.g. AMEX:AAA) in the archived US screener.
SHARE_EXCHANGES = {"XNAS": "NASDAQ", "XNYS": "NYSE", "BATS": "CBOE", "XASE": "AMEX", "ARCX": "AMEX"}


def same_capture_session(stamp, captured):
    if not stamp:
        return False
    try:
        measured = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False
    return (
        measured.tzinfo is not None
        and measured <= captured
        and latest_completed(measured) == latest_completed(captured)
        and regular_session_open(measured) == regular_session_open(captured)
    )


def listing_shares(bundle, listings, captured):
    matched, rejected = {}, {}
    ambiguous = set()
    for key, read_units in (("etf_shares", etf_units), ("stock_shares", stock_units)):
        if key not in bundle:
            continue
        table = bundle[key]
        units = read_units(table, qualified=True)
        stamp = table.get("captured_at")
        same_session = same_capture_session(stamp, captured)
        for row in table["data"]:
            symbol, kind, _, _, currency, exchange = row["d"]
            ticker = symbol.replace(".", "-")
            if ticker not in listings or ticker in ambiguous:
                continue
            listing = listings[ticker]
            expected_kind = {"ETF": "fund", "ADR": "dr", "CS": "stock"}[listing["security_type"]]
            if row["s"] not in units:
                rejected[ticker] = "invalid share units, type or currency"
            elif not same_session:
                rejected[ticker] = "share capture time mismatch"
            elif (
                kind != expected_kind
                or currency != "USD"
                or (key == "etf_shares") != (kind == "fund")
                or (listing["exchange"] == "ARCX" and kind != "fund")
                or SHARE_EXCHANGES.get(listing["exchange"]) != exchange
                or row["s"] != f"{exchange}:{symbol}"
            ):
                rejected[ticker] = "share listing mismatch"
            elif ticker in matched:
                ambiguous.add(ticker)
                del matched[ticker]
                rejected[ticker] = "ambiguous qualified share rows"
            else:
                matched[ticker] = {
                    "sharesOutstanding": units[row["s"]],
                    "shares_source": "TradingView",
                    "shares_captured_at": stamp,
                }
    return matched, {t: reason for t, reason in rejected.items() if t not in matched}


def listing_identity(listing):
    return {key: listing[key] for key in ("exchange", "security_type", "listing_name")}


def share_checkpoint(bundle, selected, listings, rejected):
    rows = {}
    for ticker, quote in selected.items():
        listing = listings[ticker]
        if (
            ticker in rejected
            or quote.get("currency") != "USD"
            or EXCHANGES.get(quote.get("exchange")) != listing["exchange"]
            or quote.get("quoteType") != ("ETF" if listing["security_type"] == "ETF" else "EQUITY")
            or quote.get("corporateActions")
        ):
            continue
        try:
            amount = positive(quote.get("sharesOutstanding"), "shares")
        except DataError:
            continue
        rows[ticker] = {
            **listing_identity(listing),
            "sharesOutstanding": str(amount),
            "shares_source": quote["shares_source"],
            "shares_captured_at": quote["shares_captured_at"],
        }
    return {"captured_at": bundle["captured_at"], "rows": rows}


def reuse_share_evidence(bundle, listings, selected, rejected, previous):
    captured = datetime.fromisoformat(bundle["captured_at"])
    if not same_capture_session(previous.get("captured_at"), captured) or regular_session_open(
        captured
    ):
        return {}
    recovered = {}
    for ticker, row in previous["rows"].items():
        current = selected.get(ticker)
        if not current or current.get("sharesOutstanding") is not None or ticker in rejected:
            continue
        listing = listings[ticker]
        if (
            listing_identity(row) != listing_identity(listing)
            or current.get("currency") != "USD"
            or current.get("quoteType")
            != ("ETF" if listing["security_type"] == "ETF" else "EQUITY")
            or EXCHANGES.get(current.get("exchange")) != listing["exchange"]
            or current.get("corporateActions")
            or row.get("shares_source") not in {"TradingView", "Yahoo Finance"}
            or not same_capture_session(
                row.get("shares_captured_at"), datetime.fromisoformat(previous["captured_at"])
            )
        ):
            continue
        try:
            positive(row.get("sharesOutstanding"), "shares")
        except DataError:
            continue
        recovered[ticker] = row
    return recovered


def select_universe(bundle: dict, settings: Settings) -> tuple[dict, dict, dict]:
    quotes, listings, coverage, _ = _select_universe(bundle, settings)
    return quotes, listings, coverage


def direct_units(observed, exchange, kind, captured):
    if (
        EXCHANGES.get(observed.get("exchange")) == exchange
        and observed.get("currency") == "USD"
        and observed.get("quoteType") == ("ETF" if kind == "ETF" else "EQUITY")
        and same_capture_session(observed.get("shares_captured_at", captured.isoformat()), captured)
    ):
        return observed.get("sharesOutstanding")
    return None


def missing_shares(quote, listing):
    return (
        listing["security_type"] in {"CS", "ADR"}
        and quote.get("sharesOutstanding") is None
        and quote.get("quoteType") == "EQUITY"
        and quote.get("currency") == "USD"
        and EXCHANGES.get(quote.get("exchange")) == listing["exchange"]
        and not quote.get("corporateActions")
    )


def apply_quote_batches(bundle, selected, eligible, listings, shares, rejected, captured):
    """Recheck optional Yahoo quote responses on each replay. Keep screener prices intact."""
    added, filled = [], []
    seen = set()
    for batch in bundle.get("quote_batches", []):
        stamp = batch["captured_at"]
        if not same_capture_session(stamp, captured):
            continue
        requested = set(batch["tickers"])
        for row in batch["quotes"]:
            t = row.get("symbol")
            if t not in requested or t in seen:
                raise DataError("Unexpected or duplicate Yahoo quote response")
            seen.add(t)
            if t not in eligible or t in rejected or row.get("corporateActions"):
                continue
            listing = listings[t]
            if (
                row.get("currency") != "USD"
                or EXCHANGES.get(row.get("exchange")) != listing["exchange"]
            ):
                continue
            try:
                validate_listing(row, listing)
                if t in selected:
                    if not missing_shares(selected[t], listing):
                        continue
                    amount = positive(row.get("sharesOutstanding"), "ticker shares outstanding")
                    selected[t] = {
                        **selected[t],
                        "sharesOutstanding": str(amount),
                        "shares_captured_at": stamp,
                    }
                    filled.append(t)
                elif regular_session_open(captured) and t in shares:
                    # The provisional validator also checks quote age, market state and price.
                    selected[t] = {**row, **shares[t]}
                    added.append(t)
            except DataError:
                continue
    return sorted(added), sorted(filled)


def _select_universe(bundle: dict, settings: Settings):
    reference = {}
    for market, directory in bundle.get("kis_directories", {}).items():
        for ticker, row in kis_rows(directory).items():
            if ticker in reference or row["market"] != market:
                row["market"] = None
            reference[ticker] = row
    listings = {
        **listing_rows(bundle["nasdaqlisted"], True, reference),
        **listing_rows(bundle["otherlisted"], False, reference),
    }
    quotes = {q["symbol"]: q for q in bundle["quotes"]}
    if len(quotes) != len(bundle["quotes"]):
        raise DataError("Duplicate tickers in the universe response")
    eligible = {
        ticker
        for ticker, listing in listings.items()
        if listing["exchange"] in settings.exchanges
        and listing["security_type"] in settings.security_types
    }
    selected = {ticker: quote for ticker, quote in quotes.items() if ticker in eligible}
    captured = datetime.fromisoformat(bundle["captured_at"])
    if captured.tzinfo is None:
        raise DataError("Universe capture time must include a timezone")
    shares, rejected = listing_shares(bundle, listings, captured)
    resolved = []
    venues = []
    valid_times = {}
    for ticker, quote in selected.items():
        if (
            ticker not in rejected
            and corroborated_american_listing(quote, listings[ticker], reference.get(ticker, {}))
            and same_capture_session(
                quote.get("shares_captured_at", bundle["captured_at"]), captured
            )
        ):
            quote = {**quote, "exchange": "ASE", "original_exchange": quote["exchange"]}
            venues.append(ticker)
        if ticker in shares:
            selected[ticker] = {**quote, **shares[ticker]}
            if corroborated_etf(quote, listings[ticker], reference.get(ticker, {}), shares[ticker]):
                selected[ticker].update(quoteType="ETF", original_quote_type="EQUITY")
                resolved.append(ticker)
        else:
            stamp = quote.get("shares_captured_at", bundle["captured_at"])
            if stamp not in valid_times:
                valid_times[stamp] = same_capture_session(stamp, captured)
            quote_exchange = quote.get("exchange")
            matches_listing = (
                not quote_exchange or EXCHANGES.get(quote_exchange) == listings[ticker]["exchange"]
            ) and (quote.get("quoteType") == "ETF") == (listings[ticker]["security_type"] == "ETF")
            selected[ticker] = {
                **quote,
                "shares_source": "Yahoo Finance",
                "shares_captured_at": stamp,
                "sharesOutstanding": quote.get("sharesOutstanding")
                if valid_times[stamp] and matches_listing
                else None,
            }
    added, filled = apply_quote_batches(
        bundle, selected, eligible, listings, shares, rejected, captured
    )
    reused = reuse_share_evidence(
        bundle, listings, selected, rejected, bundle.get("previous_shares", {})
    )
    for ticker, row in reused.items():
        selected[ticker].update(
            {key: row[key] for key in ("sharesOutstanding", "shares_source", "shares_captured_at")}
        )
    coverage = {
        "reused_shares": sorted(reused),
        "screened_tickers": len(quotes),
        "directory_eligible": len(eligible),
        "quoted_eligible": len(selected),
        "unquoted_tickers": sorted(eligible - selected.keys()),
    }
    if resolved:
        coverage["corroborated_etfs"] = sorted(resolved)
    if venues:
        coverage["corroborated_exchanges"] = sorted(venues)
    coverage["rejected_share_evidence"] = rejected
    if bundle.get("quote_batches"):
        coverage.update(additional_quotes=added, additional_shares=filled)
    return selected, listings, coverage, shares


def coverage_by_type(listings: dict, valid: dict, settings: Settings) -> dict:
    return {
        kind: {
            "eligible": sum(
                v["security_type"] == kind and v["exchange"] in settings.exchanges
                for v in listings.values()
            ),
            "ranked": sum(listings[t]["security_type"] == kind for t in valid),
        }
        for kind in settings.security_types
    }


def validate_listing(quote, listing):
    ticker = listing["ticker"]
    if quote.get("quoteType") != ("ETF" if listing["security_type"] == "ETF" else "EQUITY"):
        raise DataError(f"{ticker}: instrument_type_mismatch")
    if quote.get("exchange") and EXCHANGES.get(quote["exchange"]) != listing["exchange"]:
        raise DataError(f"{ticker}: exchange_mismatch")


def validate_closed_quote(
    quote: dict, day: date, now: datetime, daily_close: dict | None = None, *, dated_only=False
) -> None:
    symbol = quote.get("symbol", "unknown")
    if quote.get("currency") != "USD" or quote.get("quoteType") not in {"EQUITY", "ETF"}:
        raise DataError(f"{symbol}: unsupported currency or instrument type")
    if quote.get("marketState") not in {"POST", "POSTPOST", "PRE", "PREPRE", "CLOSED"} and not (
        dated_only and daily_close is not None and "marketState" not in quote
    ):
        raise DataError(f"{symbol}: regular session is still open; refusing intraday rankings")
    close = sessions(day, day).get(day)
    if not close or now < close:
        raise DataError(f"{symbol}: regular-market quote does not match the target closing date")
    if daily_close is not None:
        if (
            daily_close.get("instrument_type", quote["quoteType"]) != quote["quoteType"]
            or latest_completed(now) != day
            or regular_session_open(now)
            or daily_close.get("trade_date") != str(day)
            or daily_close.get("ticker") != symbol
            or daily_close.get("currency") != "USD"
            or daily_close.get("source") != "yahoo"
            or daily_close.get("price_basis")
            not in {"yahoo_regular_close", "yahoo_daily_close_split_adjusted_not_dividend_adjusted"}
            or positive(daily_close.get("close"), "daily close")
            != positive(quote.get("regularMarketPrice"), "closing price")
        ):
            raise DataError(f"{symbol}: daily close does not match this closing capture")
    else:
        timestamp = quote.get("regularMarketTime")
        if not isinstance(timestamp, (int, float)):
            raise DataError(f"{symbol}: regular-market timestamp is missing")
        traded_at = datetime.fromtimestamp(timestamp, UTC)
        if traded_at.astimezone(NEW_YORK).date() != day:
            raise DataError(
                f"{symbol}: regular-market quote does not match the target closing date"
            )
        if traded_at.timestamp() > close.timestamp() + 60:
            raise DataError(f"{symbol}: regular-market timestamp is outside the closing session")
    positive(quote.get("regularMarketPrice"), f"{symbol} regular close")
    ticker_capitalization(quote)


def supplement_missing_closes(shares, listings, missing, prices, captured, day):
    recovered = {}
    for ticker in missing & prices.keys() & shares.keys():
        listing = listings[ticker]
        price = prices[ticker]
        quote = {
            "symbol": ticker,
            "longName": listing["listing_name"],
            "quoteType": "ETF" if listing["security_type"] == "ETF" else "EQUITY",
            "currency": price["currency"],
            "regularMarketPrice": price["close"],
            "closing_price_basis": price["price_basis"],
            **shares[ticker],
        }
        try:
            validate_closed_quote(quote, day, captured, price, dated_only=True)
            issuer_name(quote)
        except DataError:
            continue
        recovered[ticker] = quote
    return recovered


class YahooProvider:
    name = "yahoo"
    latest_only = True

    def __init__(self, settings: Settings, root: Path, *, require_dated_prices=False):
        self.require_dated_prices = require_dated_prices
        self.settings = settings
        # The shared session owns retries and pacing; avoid multiplying attempts.
        YfConfig.network.retries = 0
        self.root = root
        self.budget = RequestBudget(settings)
        self.session = BudgetSession(self.budget)
        self.bundle = None
        self.current_day = None
        self._quotes = {}
        self.captured_universe = None
        self.captured_closes = None
        self.force_live_day = None
        self.screener_issues = []
        self.follow_ups = {}
        self.secondary_prices = None

    @property
    def requests_made(self):
        return self.budget.calls

    def _text(self, url: str) -> str:
        self.budget.acquire()
        try:
            response = httpx.get(
                url,
                timeout=25,
                headers={
                    "User-Agent": "MarketCapRanking/0.1 https://github.com/syuka-fan/MarketCapRanking"
                },
            )
            response.raise_for_status()
        except httpx.HTTPError:
            raise DataError("Nasdaq public listing directory is unavailable") from None
        return response.text

    def screen(
        self,
        offset: int,
        size: int = 250,
        *,
        etf: bool = False,
        exchange: str | None = None,
        descending: bool = False,
    ) -> dict:
        query_type = yf.ETFQuery if etf else yf.EquityQuery
        query = query_type(
            "and",
            [
                query_type("eq", ["region", "us"]),
                query_type("eq", ["exchange", exchange])
                if exchange
                else query_type(
                    "is-in",
                    [
                        "exchange",
                        *[e for e, mic in EXCHANGES.items() if mic in self.settings.exchanges],
                    ],
                ),
            ],
        )
        try:
            result = yf.screen(
                query,
                offset=offset,
                size=size,
                sortField="ticker",
                sortAsc=not descending,
                session=self.session,
            )
        except DataError:
            raise
        except Exception as exc:
            raise DataError(
                f"Yahoo batch request failed: {type(exc).__name__}; retry later"
            ) from None
        if not isinstance(result, dict) or not isinstance(result.get("quotes"), list):
            raise DataError("Yahoo screener schema is unavailable")
        return result

    def fetch_bundle(self, day: str) -> dict:
        now = datetime.now(UTC)
        target = date.fromisoformat(day)
        if target != latest_completed(now):
            raise DataError("Yahoo cannot reconstruct past company caps; supply an archived bundle")
        universe = self.captured_universe or self.fetch_universe(require_closed=True)
        result = {"trade_date": day, **universe}
        if self.captured_closes and self.captured_closes["trade_date"] == day:
            result["closing_prices"] = self.captured_closes
        return result

    def refresh_latest(self, day: str) -> None:
        self.force_live_day = day
        self.current_day = None

    def fetch_universe(self, *, require_closed: bool = False) -> dict:
        equities = self._stable_universe(require_closed=require_closed)
        if "ETF" in self.settings.security_types:
            etfs = self._stable_universe(require_closed=require_closed, etf=True)
            # Keep a validated stock batch when only the ETF listing set changes.
            # Cross-screener overlap is expected; prefer the ETF quote for ETFs.
            combined = {q["symbol"]: q for q in equities["quotes"]}
            combined.update({q["symbol"]: q for q in etfs["quotes"]})
            if "exchange_totals" in etfs:
                equities["etf_exchange_totals"] = etfs["exchange_totals"]
            equities.update(
                quotes=list(combined.values()),
                etf_reported_total=etfs["reported_total"],
                etf_reported_totals=etfs["reported_totals"],
                captured_at=etfs["captured_at"],
                http_requests=self.requests_made,
            )
        if set(self.settings.security_types) & {"ADR", "ETF"}:
            print("Collecting directories and qualified share counts", flush=True)
            equities.update(
                fetch_supplements(
                    self.budget, "ETF" in self.settings.security_types, self.settings.max_retries
                )
            )
            equities.update(
                captured_at=datetime.now(UTC).isoformat(), http_requests=self.requests_made
            )
            print("Checking missing share counts and quotes", flush=True)
            self.fill_quote_gaps(equities)
        return equities

    def fill_quote_gaps(self, bundle):
        selected, listings, coverage, shares = _select_universe(bundle, self.settings)
        targets = sorted(
            t
            for t, row in selected.items()
            if t not in coverage["rejected_share_evidence"] and missing_shares(row, listings[t])
        )
        if regular_session_open(datetime.fromisoformat(bundle["captured_at"])):
            targets.extend(t for t in coverage["unquoted_tickers"] if t in shares)
        # Reserve the bulk of the shared request budget for dated closing prices.
        for offset in range(0, min(len(targets), 225), 75):
            if not self.budget.can_request():
                break
            tickers = targets[offset : offset + 75]
            try:
                response = YfData(session=self.session).get_raw_json(
                    "https://query1.finance.yahoo.com/v7/finance/quote",
                    params={"symbols": ",".join(tickers), "formatted": "false"},
                )["quoteResponse"]
                if response.get("error") or not isinstance(response.get("result"), list):
                    raise DataError("Yahoo quote batch is unavailable")
            except DataError:
                raise
            except Exception as exc:
                if self.budget.stop_reason:
                    raise DataError(self.budget.stop_reason) from None
                print(f"Optional Yahoo quote batch unavailable: {type(exc).__name__}", flush=True)
                break
            stamp = datetime.now(UTC).isoformat()
            bundle.setdefault("quote_batches", []).append(
                {"tickers": tickers, "quotes": response["result"], "captured_at": stamp}
            )
            bundle["captured_at"] = stamp
        bundle["http_requests"] = self.requests_made

    def _stable_universe(self, *, require_closed: bool, etf: bool = False) -> dict:
        try:
            result = self._retry_pages(require_closed, etf)
        except UniverseChanged:
            if not self.settings.max_retries or not self.budget.can_request():
                raise
            print("Unstable screener pages; collecting each exchange separately", flush=True)
            quotes, seen, totals = [], set(), {}
            for exchange, mic in EXCHANGES.items():
                if mic not in self.settings.exchanges:
                    continue
                part = self._retry_pages(require_closed, etf, exchange)
                symbols = {q["symbol"] for q in part["quotes"]}
                if seen & symbols:
                    raise DataError("Duplicate Yahoo ticker across completed exchanges") from None
                seen.update(symbols)
                quotes.extend(part["quotes"])
                totals[exchange] = part["reported_total"]
            total = self.screen(0, size=1, etf=etf).get("total")
            if type(total) is not int or not quotes or len(quotes) != total:
                raise DataError(
                    "Exchange partitions do not match the complete Yahoo universe"
                ) from None
            result = {
                "quotes": quotes,
                "reported_total": total,
                "reported_totals": [total],
                "exchange_totals": totals,
            }
        result.update(
            nasdaqlisted=self._text("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"),
            otherlisted=self._text("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"),
            captured_at=datetime.now(UTC).isoformat(),
            http_requests=self.requests_made,
        )
        return result

    def _retry_pages(self, require_closed, etf, exchange=None):
        # A moving page boundary can duplicate a ticker. Start a new full scan
        # with different boundaries before resorting to exchange partitions.
        scan = {}
        for attempt in range(self.settings.max_retries + 1):
            try:
                return self._fetch_pages(require_closed, etf, exchange, **scan)
            except UniverseChanged as exc:
                remaining = self.settings.max_retries - attempt
                if not remaining or not self.budget.can_request():
                    raise
                if exchange or (attempt and not isinstance(exc, DuplicateTicker)):
                    # Requery only this partition with fresh page boundaries.
                    scan = {"size": 200 if attempt % 2 == 0 else 150}
                if exchange is None and isinstance(exc, DuplicateTicker):
                    if remaining == 1 or "size" in scan:
                        raise
                    scan = {"size": 200} if scan else {"descending": True}
                print(
                    f"{exc}; restarting {exchange or 'the affected screener'} "
                    f"from offset 0 ({scan or 'default order'})",
                    flush=True,
                )
                time.sleep(3 * (attempt + 1))
        raise DataError("No complete Yahoo universe received")

    def _fetch_pages(self, require_closed, etf, exchange, **scan):
        quotes = []
        seen = set()
        screener = "ETF" if etf else "equity"
        expected = None
        reported_totals = []
        while expected is None or len(quotes) < expected:
            options = {"etf": True} if etf else {}
            if exchange:
                options["exchange"] = exchange
            response = self.screen(len(quotes), **options, **scan)
            total = response.get("total")
            if (
                exchange
                and expected is None
                and type(total) is int
                and total == 0
                and response.get("quotes") == []
            ):
                return {"quotes": [], "reported_total": 0, "reported_totals": [0]}
            if type(total) is not int or total <= 0:
                raise DataError("Yahoo did not report the universe size")
            reported_totals.append(total)
            if expected is not None and total != expected:
                # Intraday totals can vary between Yahoo responses. Continue to the
                # current final page; exact final size, unique tickers and directory
                # coverage are still required. Closing captures remain strict.
                if (
                    exchange
                    or require_closed
                    or max(reported_totals) - min(reported_totals)
                    > max(2, int(reported_totals[0] * 0.01))
                ):
                    raise UniverseChanged("Yahoo universe changed during pagination")
                print(f"Yahoo provisional universe total: {expected} -> {total}", flush=True)
            expected = total
            page = response.get("quotes")
            if not isinstance(page, list) or not all(isinstance(row, dict) for row in page):
                raise DataError("Malformed Yahoo screener page")
            if not page:
                raise UniverseChanged(
                    "Yahoo pagination ended before the entire universe was received"
                )
            # Fail immediately during the session, before fetching the remaining pages.
            liquid = next((q for q in page if q.get("marketState") == "REGULAR"), None)
            if require_closed and liquid:
                raise DataError("US regular session is open; collect after close, before next open")
            page_time = datetime.now(UTC).isoformat()
            for row in page:
                row["shares_captured_at"] = page_time
                symbol = row.get("symbol")
                if not isinstance(symbol, str) or not symbol.strip():
                    raise DataError(f"Missing Yahoo {screener} ticker at offset {len(quotes)}")
                if exchange and row.get("exchange") != exchange:
                    self.screener_issues.append(
                        {
                            "expected_exchange": exchange,
                            "row": dict(row),
                            "offset": len(quotes),
                            "screener": screener,
                            "captured_at": page_time,
                        }
                    )
                    raise ExchangeMismatch(
                        f"{symbol}: unexpected exchange {row.get('exchange')} "
                        f"in {exchange} partition"
                    )
                if symbol in seen:
                    self.screener_issues.append(
                        {
                            "duplicate": symbol,
                            "offset": len(quotes),
                            "screener": screener,
                            "expected_exchange": exchange,
                            "captured_at": page_time,
                        }
                    )
                    raise DuplicateTicker(
                        f"Duplicate Yahoo {screener} ticker {symbol} at page offset {len(quotes)}"
                    )
                seen.add(symbol)
            quotes.extend(page)
            print(
                f"Yahoo {screener}: {len(quotes)}/{expected} tickers, "
                f"requests {self.requests_made}/{self.budget.limit}",
                flush=True,
            )
        if len(quotes) != expected:
            raise UniverseChanged(f"Yahoo {screener} returned {len(quotes)}/{expected} rows")
        return {"reported_total": expected, "reported_totals": reported_totals, "quotes": quotes}

    def _validate_follow_up(self, bundle, selected, listings, prices):
        day = bundle["trade_date"]
        target = date.fromisoformat(day)
        verified = datetime.fromisoformat(bundle["closing_prices"]["verified_at"])
        directory = self.root / "close-requests" / f"{day}_{day}" / "follow-up"
        cached = {}
        types = {
            t: "ETF" if row["security_type"] == "ETF" else "EQUITY" for t, row in listings.items()
        }
        for ticker, row in bundle["subsequent_prices"].items():
            proof = bundle["later_closes"][ticker]
            key = proof["request"]
            if not re.fullmatch("[a-f0-9]{64}", key):
                raise DataError("Invalid daily history revision")
            if key not in cached:
                raw = (directory / f"{key}.json").read_bytes()
                if hashlib.sha256(raw).hexdigest() != key:
                    raise DataError("Daily history revision mismatch")
                request = json.loads(raw)
                stamp = datetime.fromisoformat(request["fetched_at"])
                if stamp <= verified or (
                    latest_completed(stamp) <= target and not regular_session_open(stamp)
                ):
                    raise DataError("Daily confirmation predates the next session")
                bars, _ = normalize_batch(
                    request["payload"],
                    request["tickers"],
                    [target],
                    expected_types=types,
                    listings=listings,
                )
                cached[key] = request["fetched_at"], bars
            fetched, bars = cached[key]
            original = positive(selected[ticker]["regularMarketPrice"], "original price")
            if (
                ticker in prices
                or proof["fetched_at"] != fetched
                or ticker not in bars
                or row["close"] != bars[ticker][day]
                or selected[ticker].get("corporateActions")
                or abs(Decimal(row["close"]) - original) > Decimal("0.005")
            ):
                raise DataError(f"{ticker}: daily confirmation conflicts with original capture")
            prices[ticker] = row

    def _load(self, day: str):
        if self.current_day == day:
            return
        path = self.root / "bundles" / f"{day}.json"
        store = Store(self.root)
        live = self.force_live_day == day
        candidate = None if live else store.load_candidate(day)
        if follow_up := self.follow_ups.get(day):
            if follow_up["revision"] != store.load_holds().get(day, {}).get("candidate_revision"):
                raise DataError("Held candidate changed during daily history lookup")
            bundle = follow_up["bundle"]
            live = True
        elif candidate:
            bundle = candidate["bundle"]
        elif path.exists() and not live:
            bundle = json.loads(path.read_text())
        else:
            bundle = self.fetch_bundle(day)
            live = True
        if bundle.get("trade_date") != day:
            raise DataError("Archived Yahoo bundle date mismatch")
        selected, listings, self.coverage, shares = _select_universe(bundle, self.settings)
        captured = datetime.fromisoformat(bundle["captured_at"])
        if latest_completed(captured) != date.fromisoformat(day) or regular_session_open(captured):
            raise DataError("Universe does not match the closing share capture")
        closing_prices = {}
        evidence = bundle.get("closing_prices")
        if evidence is not None:
            verified = datetime.fromisoformat(evidence["verified_at"])
            target = date.fromisoformat(day)
            if (
                evidence.get("trade_date") != day
                or evidence.get("universe_captured_at") != bundle["captured_at"]
                or captured.tzinfo is None
                or verified.tzinfo is None
                or verified < captured
                or latest_completed(captured) != target
                or latest_completed(verified) != target
                or regular_session_open(captured)
                or regular_session_open(verified)
            ):
                raise DataError("Daily price evidence does not match the closing share capture")
            closing_prices = {row["ticker"]: row for row in evidence["prices"]}
            if len(closing_prices) != len(evidence["prices"]):
                raise DataError("Duplicate ticker in closing price evidence")
        if bundle.get("subsequent_prices"):
            self._validate_follow_up(bundle, selected, listings, closing_prices)
        conflicts = set((evidence or {}).get("price_conflicts", []))
        excluded = []
        validated = {}
        for ticker, quote in selected.items():
            try:
                listing = listings[ticker]
                if ticker in conflicts:
                    raise DataError(f"{ticker}: price_conflict")
                validate_listing(quote, listing)
                daily_close = closing_prices.get(ticker)
                if self.require_dated_prices and daily_close is None:
                    raise DataError(f"{ticker}: missing dated confirmation for replay")
                if daily_close is not None:
                    if "listing" in daily_close and daily_close["listing"] != listing_identity(
                        listing
                    ):
                        raise DataError(f"{ticker}: daily close listing mismatch")
                    quote = {
                        **quote,
                        "regularMarketPrice": daily_close["close"],
                        "closing_price_basis": daily_close["price_basis"],
                    }
                validate_closed_quote(quote, date.fromisoformat(day), captured, daily_close)
                issuer_name(quote)
            except DataError as exc:
                excluded.append({"ticker": ticker, "reason": str(exc)})
            else:
                validated[ticker] = quote
        total = self.coverage["directory_eligible"]
        if not total:
            raise DataError(f"{day}: no eligible directory tickers")
        quoted = self.coverage["quoted_eligible"]
        if closing_prices and self.coverage["unquoted_tickers"]:
            missing = set(self.coverage["unquoted_tickers"])
            recovered = supplement_missing_closes(
                shares, listings, missing, closing_prices, captured, date.fromisoformat(day)
            )
            validated.update(recovered)
            self.coverage["screener_quoted_eligible"] = quoted
            self.coverage["supplemented_tickers"] = sorted(recovered)
            self.coverage["unquoted_tickers"] = sorted(missing - recovered.keys())
            quoted += len(recovered)
            self.coverage["quoted_eligible"] = quoted
        target = date.fromisoformat(day)
        # Also inspect supplements and first listings, which have no prior ratio.
        changes = {}
        observations = {q["symbol"]: q for q in bundle["quotes"]}
        comparisons = {}
        for ticker, row in list(validated.items()):
            listing = listings[ticker]
            other = direct_units(
                observations.get(ticker, {}),
                listing["exchange"],
                listing["security_type"],
                captured,
            )
            factor = provider_factor(row["shares_source"], row["sharesOutstanding"], other)
            if factor and factor >= 2:
                comparisons[ticker] = str(factor)
            if (
                listings[ticker]["security_type"] == "ETF"
                and positive(row["sharesOutstanding"], "ETF units") <= 1
            ):
                del validated[ticker]
                changes[ticker] = {"blocked": True, "reason": "low_units"}
                excluded.append(
                    {"ticker": ticker, "reason": f"{ticker}: suspicious ETF shares outstanding"}
                )
        previous = store.load(target) if store.has_snapshot(target) else None
        earlier = [d for d in store.dates() if d < target]
        if earlier:
            existing = {row["ticker"] for row in previous["rankings"]} if previous else set()
            last_session = previous_session(target)
            for start, old, old_price, security in previous_listings(
                store, earlier, set(validated) - existing
            ):
                t = old["ticker"]
                adjacent = last_session == start
                if (
                    old["security_type"] != listings[t]["security_type"]
                    or security["exchange"] != listings[t]["exchange"]
                    or (
                        start != earlier[-1]
                        and security["company_name"] != listings[t]["display_name"]
                    )
                ):
                    del validated[t]
                    changes[t] = {
                        "blocked": True,
                        "reason": "identity_conflict",
                        "baseline": str(start),
                    }
                    excluded.append({"ticker": t, "reason": f"{t}: listing identity conflict"})
                    continue
                current = validated[t]
                observed = observations.get(t, {})
                direct = direct_units(
                    observed, listings[t]["exchange"], old["security_type"], captured
                )
                change = share_change(
                    old,
                    current["sharesOutstanding"],
                    current["shares_source"],
                    direct,
                    adjacent=adjacent,
                    corporate_action=action_evidence(
                        observed.get("corporateActions"),
                        start,
                        target,
                        old["shares_outstanding"],
                        current["sharesOutstanding"],
                        old_price,
                        current["regularMarketPrice"],
                    ),
                )
                if change:
                    changes[t] = {
                        **change,
                        "baseline": str(start),
                        "returning": start != earlier[-1],
                    }
                    if change["blocked"]:
                        del validated[t]
                        excluded.append(
                            {"ticker": t, "reason": f"{t}: unverified shares outstanding change"}
                        )
        if comparisons:
            self.coverage["provider_factors"] = comparisons
        if changes:
            self.coverage["share_changes"] = changes
        self.coverage["excluded_quotes"] = excluded
        self.coverage["rankable_tickers"] = len(validated)
        self.coverage["by_type"] = coverage_by_type(listings, validated, self.settings)
        self.coverage["valid_quote_ratio"] = len(validated) / self.coverage["directory_eligible"]
        self.coverage["is_partial"] = (
            self.coverage["valid_quote_ratio"] < self.settings.minimum_quote_coverage
        )
        self.coverage["minimum_closing_quote_coverage"] = (
            self.settings.minimum_closing_quote_coverage
        )
        checks = {}
        for name, count, threshold in (
            ("quoted", quoted, self.settings.minimum_quote_coverage),
            ("validated closes", len(validated), self.settings.minimum_closing_quote_coverage),
        ):
            required = math.ceil(Decimal(str(threshold)) * total)
            checks[name] = {
                "count": count,
                "total": total,
                "minimum": threshold,
                "shortfall": max(0, required - count),
            }
        self.coverage["checks"] = checks
        if evidence:
            issues = evidence.get("batch_issues")
            if issues is None:
                issues = archived_batch_issues(self.root, day, evidence)
            diagnostics = {}
            for ticker, reason in issues.items():
                if ticker not in selected:
                    quote_reason = "No screener quote"
                else:
                    try:
                        validate_closed_quote(selected[ticker], date.fromisoformat(day), captured)
                        quote_reason = "validated"
                    except DataError as exc:
                        quote_reason = str(exc)
                diagnostics[ticker] = {
                    "regular_quote": quote_reason,
                    "batch": reason,
                    "dated_chart": evidence.get("dated_chart", {}).get(ticker),
                }
            self.coverage["history_by_ticker"] = diagnostics
        close_status = self.root / "close-status.json"
        if candidate and "history_errors" in candidate["coverage"]:
            self.coverage["history_errors"] = candidate["coverage"]["history_errors"]
        elif close_status.exists():
            report = json.loads(close_status.read_text())
            if report.get("universe_captured_at") == bundle["captured_at"]:
                self.coverage["history_errors"] = report.get("failed_tickers", {})
        if later := bundle.get("later_closes"):
            self.coverage["later_closes"] = sorted(later)
            for ticker in later:
                self.coverage.get("history_errors", {}).pop(ticker, None)
        if previous is not None:
            reconcile_ranking(previous, validated, conflicts, self.coverage)
            if conflicts:
                atomic_json(
                    self.root / "inspection" / "ranking-conflicts" / f"{day}.json",
                    {"tickers": sorted(conflicts), "capture": bundle},
                )
                raise RankingConflict(f"{day}: price conflict with confirmed ranking")
        try:
            check_candidate(Store(self.root), day, set(validated), self.coverage, self.settings)
        except RankingHeld as exc:
            if live or candidate:
                # Keep the dated input independent from the published snapshot.
                revision = store.save_candidate(day, bundle, self.coverage)
                exc.comparison = {**exc.comparison, "candidate_revision": revision}
            raise
        if any(check["shortfall"] for check in checks.values()):
            detail = ", ".join(
                f"{name} {c['count']}/{total} ({c['count'] / total:.2%}, "
                f"minimum {c['minimum']:.2%}, shortfall {c['shortfall']})"
                for name, c in checks.items()
            )
            error = RankingConflict if follow_up else DataError
            raise error(f"{day}: incomplete market coverage: {detail}")
        if previous is not None and target in store.dates():
            old_rows = {row["ticker"]: row for row in previous["rankings"]}
            old_securities = {row["ticker"]: row for row in previous["securities"]}
            lost = sorted(old_rows.keys() - validated.keys())
            changes = {}
            for ticker in sorted(old_rows.keys() & validated.keys()):
                old, new = old_rows[ticker], validated[ticker]
                if (
                    positive(old["shares_outstanding"], "prior shares")
                    != positive(new["sharesOutstanding"], "new shares")
                    or old["shares_source"] != new["shares_source"]
                    or old["security_type"] != listings[ticker]["security_type"]
                    or old_securities[ticker]["exchange"] != listings[ticker]["exchange"]
                ):
                    changes[ticker] = {
                        "old": old["shares_outstanding"],
                        "new": str(new["sharesOutstanding"]),
                        "prior_source": old["shares_source"],
                        "source": new["shares_source"],
                        "shares_captured_at": new["shares_captured_at"],
                    }
            # A repeat observation may supplement the ranking, but must not
            # relabel existing units with a different capture timestamp.
            if not lost and not changes:
                for ticker, old in old_rows.items():
                    validated[ticker] = {
                        **validated[ticker],
                        "shares_captured_at": old.get("shares_captured_at"),
                    }
            if lost or changes:
                atomic_json(
                    self.root / "inspection" / "share-conflicts" / f"{day}.json",
                    {
                        "trade_date": day,
                        "captured_at": bundle["captured_at"],
                        "missing": lost,
                        "changes": changes,
                    },
                )
                # check_candidate recorded the attempt. Keep the active coverage and
                # bundle paired with the published revision. The runner seals the retry.
                atomic_json(self.root / "coverage" / f"{day}.json", previous["coverage"])
                raise IncompleteRefresh(
                    f"{day}: retained confirmed ranking, missing {len(lost)} tickers, "
                    f"{len(changes)} changed share counts or listings"
                )
            if (
                live
                and not follow_up
                and old_rows.keys() == validated.keys()
                and day not in store.load_holds()
            ):
                atomic_json(self.root / "coverage" / f"{day}.json", previous["coverage"])
                raise IncompleteRefresh(f"{day}: unchanged ranked observations")
        selected = validated
        if not selected:
            raise DataError("No eligible common stocks in Yahoo's listing coverage")
        # A durable capture is also the only supported source for historical recovery.
        # The pipeline checks the next published day before committing a follow-up.
        if not follow_up or self.force_live_day == day:
            save_bundle(path, bundle)
        self.bundle = bundle
        self._quotes = selected
        self._listings = listings
        self.current_day = day

    def tickers(self, day: str) -> list[dict]:
        self._load(day)
        return self.security_rows(self._quotes, self._listings, day)

    def security_rows(self, quotes: dict, listings: dict, day: str) -> list[dict]:
        store = Store(self.root)
        dates = [d for d in store.dates() if str(d) <= day]
        known = {s["ticker"]: s for s in store.load(dates[-1])["securities"]} if dates else {}
        names: dict[str, set[str]] = {}
        for item in known.values():
            names.setdefault(item["company_name"].casefold(), set()).add(item["company_id"])
        result = []
        for ticker, quote in quotes.items():
            name = issuer_name(quote)
            # Exact issuer-name normalization only; never fuzzy-match different businesses.
            aliases = names.get(name.casefold(), set())
            if len(aliases) > 1:
                raise DataError(f"{ticker}: issuer name is ambiguous; configure identity_overrides")
            company_id = (
                known.get(ticker, {}).get("company_id")
                or next(iter(aliases), None)
                or "issuer:" + hashlib.sha256(name.casefold().encode()).hexdigest()[:20]
            )
            result.append(
                {
                    "ticker": ticker,
                    "name": listings[ticker]["display_name"],
                    "company_id": company_id,
                    "security_id": known.get(ticker, {}).get("security_id", f"yahoo:{ticker}"),
                    "primary_exchange": listings[ticker]["exchange"],
                    "currency_name": "usd",
                    "type": listings[ticker]["security_type"],
                }
            )
        return result

    def close(self, ticker: str, day: str) -> dict:
        self._load(day)
        quote = self._quotes[ticker]
        return {
            "symbol": ticker,
            "from": day,
            "close": quote["regularMarketPrice"],
            "regular_market_time": quote.get("regularMarketTime"),
            "price_basis": quote.get("closing_price_basis", "yahoo_regular_close"),
        }

    def details(self, ticker: str, day: str) -> dict:
        self._load(day)
        quote = self._quotes[ticker]
        return {
            "ticker": ticker,
            **ticker_capitalization(quote),
            "market_cap_date": day,
            "market_cap_price": quote["regularMarketPrice"],
        }
