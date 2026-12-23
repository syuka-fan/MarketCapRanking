"""Publish current quotes separately from immutable, completed-session history."""

import fcntl
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from marketcap.calendar import NEW_YORK, latest_completed, regular_session_open
from marketcap.continuity import compare_ranking
from marketcap.identity import identify
from marketcap.models import DataError, positive
from marketcap.providers.yahoo import (
    YahooProvider,
    coverage_by_type,
    issuer_name,
    listing_identity,
    select_universe,
    ticker_capitalization,
    validate_listing,
)
from marketcap.ranking import rank_instruments
from marketcap.storage import Store, atomic_json


def previous_intraday(root, day, captured):
    path = root / "provisional.json"
    if not path.exists():
        return None
    prior = json.loads(path.read_text())
    if prior.get("trade_date") != str(day) or prior.get("is_final_close") is not False:
        return None
    if datetime.fromisoformat(prior["collected_at"]) > captured:
        raise DataError("Cannot roll back an intraday capture")
    return prior


def restore_intraday(provider, prior, selected, listings, coverage):
    """Only fill absent quotes or missing shares. Never override a changed identity."""
    path = provider.root / "provisional-bundle.json"
    if not prior or not path.exists():
        return
    raw = json.loads(path.read_text())
    if raw["captured_at"] != prior["collected_at"] or not regular_session_open(
        datetime.fromisoformat(raw["captured_at"])
    ):
        return
    old, directory, _ = select_universe(raw, provider.settings)
    absent = set(coverage["unquoted_tickers"])
    restored = {}
    prices = {r["ticker"]: r for r in prior["prices"]}
    for rank in prior["rankings"]:
        t = rank["ticker"]
        if t not in listings or t not in old or t in coverage["rejected_share_evidence"]:
            continue
        quote = old[t]
        if (
            not quote.get("exchange")
            or quote.get("corporateActions")
            or listing_identity(listings[t]) != listing_identity(directory[t])
        ):
            continue
        try:
            validate_listing(quote, listings[t])
            if t not in prices or positive(quote.get("regularMarketPrice"), "price") != positive(
                prices[t]["close"], "prior price"
            ):
                continue
            if positive(quote.get("sharesOutstanding"), "units") != positive(
                rank.get("shares_outstanding"), "original"
            ):
                continue
        except DataError:
            continue
        if t in absent:
            selected[t] = quote
            absent.remove(t)
            restored[t] = "quote"
        elif (
            t in selected
            and not selected[t].get("corporateActions")
            and selected[t].get("sharesOutstanding") is None
            and selected[t].get("exchange") == quote.get("exchange")
            and selected[t].get("quoteType") == quote.get("quoteType")
        ):
            selected[t] = {
                **selected[t],
                **{
                    k: quote[k]
                    for k in ("sharesOutstanding", "shares_source", "shares_captured_at")
                },
            }
            restored[t] = "shares"
    coverage.update(
        unquoted_tickers=sorted(absent),
        quoted_eligible=len(selected),
        carried_intraday=restored,
        carried_from=prior["collected_at"],
    )


def intraday_checks(previous, prior, valid, coverage, settings):
    checks = {}
    for key, base in (("closed", previous), ("intraday", prior)):
        if not base:
            continue
        comparison = compare_ranking(base, set(valid), coverage, settings)
        previous_counts = base.get("coverage", {}).get("by_type", {})
        comparison["type_drops"] = [
            kind
            for kind, counts in previous_counts.items()
            if kind in coverage["by_type"]
            and coverage["by_type"][kind]["ranked"]
            < counts["ranked"] * settings.minimum_universe_ratio
        ]
        checks[key] = comparison
    coverage["continuity_checks"] = checks
    coverage["continuity_passed"] = all(
        not c["held"] and not c["type_drops"] for c in checks.values()
    )


def collect_provisional(provider: YahooProvider, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    root = provider.root
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DataError("Another collector is writing to this data directory") from None
        status_path = root / "status.json"
        status = json.loads(status_path.read_text()) if status_path.exists() else {}
        status.update(
            attempted_at=now.isoformat(),
            provisional_trade_date=str(now.astimezone(NEW_YORK).date()),
            error=None,
            updated_dates=[],
        )
        try:
            if not regular_session_open(now):
                raise DataError("Provisional collection requires an open regular session")
            bundle = provider.captured_universe or provider.fetch_universe()
            atomic_json(root / "inspection" / "provisional-bundle.json", bundle)
            captured = datetime.fromisoformat(bundle["captured_at"])
            day = captured.astimezone(NEW_YORK).date()
            if day != now.astimezone(NEW_YORK).date():
                raise DataError("Provisional bundle date mismatch")
            if captured.tzinfo is None or not regular_session_open(captured):
                raise DataError("Invalid intraday capture session")
            selected, listings, coverage = select_universe(bundle, provider.settings)
            prior = previous_intraday(root, day, captured)
            restore_intraday(provider, prior, selected, listings, coverage)
            valid, excluded, stale = {}, [], []
            for ticker, quote in selected.items():
                try:
                    validate_listing(quote, listings[ticker])
                    if quote.get("currency") != "USD":
                        raise DataError("Not a USD equity or ETF")
                    timestamp = quote.get("regularMarketTime")
                    if not isinstance(timestamp, (int, float)):
                        raise DataError("Missing regular-market timestamp")
                    traded = datetime.fromtimestamp(timestamp, UTC)
                    if traded > captured or captured - traded > timedelta(days=14):
                        raise DataError("Quote timestamp is future or older than 14 days")
                    if quote.get("marketState") not in {"REGULAR", "POST", "POSTPOST", "CLOSED"}:
                        raise DataError("Unexpected market state")
                    positive(quote.get("regularMarketPrice"), "regular price")
                    ticker_capitalization(quote)
                    issuer_name(quote)
                except DataError as exc:
                    excluded.append({"ticker": ticker, "reason": str(exc)})
                else:
                    valid[ticker] = quote
                    if traded.astimezone(NEW_YORK).date() != day:
                        stale.append(ticker)
            coverage.update(
                excluded_quotes=excluded,
                rankable_tickers=len(valid),
                valid_quote_ratio=len(valid) / coverage["directory_eligible"],
                stale_quote_tickers=stale,
                by_type=coverage_by_type(listings, valid, provider.settings),
            )
            store = Store(root)
            dates = store.dates()
            previous = store.load(dates[-1]) if dates else None
            intraday_checks(previous, prior, valid, coverage, provider.settings)
            atomic_json(root / "inspection" / "provisional-coverage.json", coverage)
            if coverage["valid_quote_ratio"] < provider.settings.minimum_quote_coverage:
                raise DataError(
                    f"Provisional quotes have incomplete market coverage: "
                    f"{len(valid)}/{coverage['directory_eligible']} eligible tickers"
                )
            if not coverage["continuity_passed"]:
                raise DataError("Provisional continuity failed; preserving the previous capture")
            securities = identify(
                provider.security_rows(valid, listings, str(day)), provider.settings
            )
            rankings, prices = [], []
            for instrument_id, members in {s.security_id: [s] for s in securities}.items():
                representative = members[0]
                quote = valid[representative.ticker]
                rankings.append(
                    {
                        "instrument_id": instrument_id,
                        "company_name": representative.company_name,
                        "ticker": representative.ticker,
                        **ticker_capitalization(quote),
                        "security_type": representative.share_type,
                        "issuer_id": representative.company_id,
                    }
                )
                for security in members:
                    prices.append(
                        {
                            "instrument_id": instrument_id,
                            "company_name": representative.company_name,
                            "security_id": security.security_id,
                            "ticker": security.ticker,
                            "close": str(valid[security.ticker]["regularMarketPrice"]),
                            "quote_date": datetime.fromtimestamp(
                                valid[security.ticker]["regularMarketTime"], UTC
                            )
                            .astimezone(NEW_YORK)
                            .date()
                            .isoformat(),
                            "currency": "USD",
                            "quoted_at": datetime.fromtimestamp(
                                valid[security.ticker]["regularMarketTime"], UTC
                            ).isoformat(),
                            "carried": coverage.get("carried_intraday", {}).get(security.ticker),
                        }
                    )
            if previous and (
                previous["source"] != provider.name
                or previous["policy"] != provider.settings.policy()
            ):
                raise DataError("Provider or universe policy differs from stored history")
            if previous and len(rankings) < (
                len(previous["rankings"]) * provider.settings.minimum_universe_ratio
            ):
                raise DataError("Provisional universe shrank unexpectedly")
            snapshot = {
                "schema_version": 2,
                "trade_date": str(day),
                "collected_at": captured.isoformat(),
                "source": "yahoo",
                "is_demo": False,
                "is_final_close": False,
                "policy": provider.settings.policy(),
                "coverage": coverage,
                "securities": [asdict(s) for s in securities],
                "rankings": rank_instruments(rankings),
                "prices": prices,
            }
            # Never write provisional quotes under snapshots/ or closing bundles/.
            if coverage.get("carried_intraday"):
                # Preserve the source of each carried observation for repeated same-session retries.
                bundle = {
                    **bundle,
                    "quotes": [
                        q
                        for q in bundle["quotes"]
                        if q["symbol"] not in coverage["carried_intraday"]
                    ],
                }
                bundle["quotes"].extend(selected[t] for t in coverage["carried_intraday"])
            atomic_json(root / "provisional-bundle.json", bundle)
            atomic_json(root / "provisional.json", snapshot)
            status.update(
                state="provisional",
                expected_trade_date=str(latest_completed(now)),
                latest_trade_date=str(dates[-1]) if dates else None,
                last_success_at=previous["collected_at"] if previous else None,
                provisional_at=captured.isoformat(),
                instrument_count=len(rankings),
                ticker_count=len(prices),
                coverage=coverage,
            )
        except Exception as exc:
            status.update(state="error", error=str(exc))
            raise
        finally:
            status["api_requests"] = provider.requests_made
            atomic_json(status_path, status)
        return status
