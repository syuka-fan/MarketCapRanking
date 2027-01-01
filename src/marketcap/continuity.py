"""Compare a closing candidate with the last published ticker ranking."""

from collections import Counter
from decimal import ROUND_CEILING, Decimal

from marketcap.models import DataError, Settings
from marketcap.storage import Store, atomic_json


class RankingHeld(DataError):
    def __init__(self, day: str, comparison: dict):
        self.day = day
        self.comparison = comparison
        super().__init__(
            f"{day}: ranking held, {comparison['eligible_missing']} continuing tickers missing, "
            f"missing top tickers: {', '.join(comparison['missing_top']) or 'none'}"
        )


def omission_reasons(coverage: dict) -> dict[str, str]:
    reasons = dict.fromkeys(coverage.get("unquoted_tickers", []), "unquoted")
    for row in coverage.get("excluded_quotes", []):
        reason = row["reason"]
        if "does not match the target closing date" in reason:
            code = "wrong_date"
        elif "outside the closing session" in reason:
            code = "late_quote"
        elif "instrument_type_mismatch" in reason:
            code = "instrument_type_mismatch"
        elif "exchange_mismatch" in reason:
            code = "exchange_mismatch"
        elif "price_conflict" in reason:
            code = "price_conflict"
        elif "listing identity conflict" in reason:
            code = "identity_conflict"
        elif "shares outstanding" in reason:
            code = "invalid_shares"
        elif "company name" in reason:
            code = "missing_name"
        else:
            code = "other"
        reasons[row["ticker"]] = code
    return reasons


def compare_ranking(prior: dict, ranked: set, coverage: dict, settings: Settings) -> dict:
    reasons = omission_reasons(coverage)
    missing = {}
    top = []
    continuing = 0
    for row in prior["rankings"]:
        ticker = row["ticker"]
        if ticker in ranked:
            continuing += 1
            continue
        reason = reasons.get(ticker, "left_directory")
        missing[ticker] = reason
        if reason != "left_directory":
            continuing += 1
            if row["rank"] <= settings.protected_top_ranks:
                top.append(ticker)
    counts = Counter(missing.values())
    lost = len(missing) - counts["left_directory"]
    threshold = Decimal(str(settings.hold_missing_ratio))
    allowed = max(0, int((continuing * threshold).to_integral_value(rounding=ROUND_CEILING)) - 1)
    return {
        "hold_missing_ratio": settings.hold_missing_ratio,
        "required_recoveries": max(len(top), lost - allowed),
        "baseline": prior["trade_date"],
        "missing": missing,
        "counts": dict(counts),
        "missing_top": top,
        "eligible_prior": continuing,
        "eligible_missing": lost,
        "held": bool(top or (continuing and lost >= continuing * threshold)),
    }


def complete_evidence(ranked: set, coverage: dict | None) -> bool:
    if not coverage or not {"excluded_quotes", "unquoted_tickers"} <= coverage.keys():
        return False
    excluded = omission_reasons(coverage)
    return (
        ranked.isdisjoint(excluded)
        and len(ranked) == coverage.get("rankable_tickers")
        and len(ranked) + len(excluded) == coverage.get("directory_eligible")
    )


def check_candidate(store: Store, day: str, ranked: set, coverage: dict | None, settings: Settings):
    if not complete_evidence(ranked, coverage):
        raise missing_evidence(day)
    earlier = [d for d in store.dates() if str(d) < day]
    if earlier:
        comparison = compare_ranking(store.load(earlier[-1]), ranked, coverage, settings)
        shortfalls = {
            name: check["shortfall"]
            for name, check in coverage.get("checks", {}).items()
            if check["shortfall"]
        }
        if shortfalls:
            comparison["coverage_shortfalls"] = shortfalls
        coverage["continuity"] = comparison
    atomic_json(store.root / "coverage" / f"{day}.json", coverage)
    if earlier and comparison["held"]:
        raise RankingHeld(day, comparison)


def missing_evidence(day: str) -> RankingHeld:
    return RankingHeld(
        day,
        {
            "held": True,
            "reason": "missing_evidence",
            "baseline": None,
            "counts": {},
            "missing": {},
            "missing_top": [],
            "eligible_prior": None,
            "eligible_missing": None,
        },
    )
