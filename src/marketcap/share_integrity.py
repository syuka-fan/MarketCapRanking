"""Checks for closing shares, independent of the ranking calculation."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext

from marketcap.calendar import NEW_YORK, latest_completed, regular_session_open
from marketcap.models import DataError, positive
from marketcap.ranking import rank_instruments

# Screening thresholds, not corrections to reported units.
NOTICE = {"CS": Decimal(".05"), "ADR": Decimal(".10"), "ETF": Decimal(".20")}


def action_evidence(actions, start, end, old_units, new_units, old_price, new_price):
    """Classify effective events without manufacturing adjusted prices or units."""
    ratio = Decimal(1)
    seen = set()
    split = False
    for event in actions or []:
        try:
            meta = event["meta"]
            if meta["eventType"] == "DIVIDEND":
                continue
            effective = datetime.fromtimestamp(meta["dateEpochMs"] / 1000, NEW_YORK).date()
            if not start < effective <= end:
                continue
            if meta["eventType"] != "SPLIT":
                return "review"
            if effective in seen:
                return "split_conflict"
            seen.add(effective)
            numerator, denominator = meta["splitRatio"].split(":")
            ratio *= positive(numerator, "split numerator") / positive(
                denominator, "split denominator"
            )
            split = True
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
            return "review"
    if not split:
        return None
    # Reject direction-only matches that are orders of magnitude off.
    shares = positive(new_units, "new units") / positive(old_units, "prior units")
    inverse_price = positive(old_price, "prior price") / positive(new_price, "new price")

    def fits(value):
        return max(value / ratio, ratio / value) < min(Decimal(2), max(value, 1 / value))

    return "split_consistent" if fits(shares) and fits(inverse_price) else "split_conflict"


def provider_factor(source, units, observed):
    if source != "TradingView" or observed is None:
        return None
    try:
        yahoo = positive(observed, "Yahoo shares")
    except DataError:
        return None
    actual = positive(units, "selected shares")
    return max(yahoo, actual) / min(yahoo, actual)


def share_change(prior, units, source, observed=None, *, adjacent=True, corporate_action=None):
    old = positive(prior["shares_outstanding"], "prior shares")
    new = positive(units, "reported shares")
    kind = prior["security_type"]
    factor = provider_factor(source, new, observed)
    if (
        not corporate_action
        and abs(new - old) < old * NOTICE[kind]
        and (factor is None or factor < 2)
    ):
        return None
    extreme = max(old, new) >= 10 * min(old, new)
    high_risk = max(old, new) >= 100 * min(old, new)
    unit_error = max(old, new) >= 1000 * min(old, new)
    split = corporate_action == "split_consistent"
    # A second value must come from the same listing's original Yahoo quote,
    # before TradingView overrides shares. Never infer units from a price ratio.
    corroborated = factor == 1
    # During a gap, a contradictory contemporaneous observation still matters.
    needs_review = extreme and (
        adjacent or factor is not None or (kind != "ETF" and max(old, new) >= 50 * min(old, new))
    )
    return {
        "type": kind,
        "previous": str(old),
        "observed": str(new),
        "previous_source": prior["shares_source"],
        "source": source,
        "corroborated": corroborated,
        "provider_factor": str(factor) if factor else None,
        "adjacent": adjacent,
        "extreme": extreme,
        "high_risk": high_risk,
        "provider_changed": source != prior["shares_source"],
        "corporate_action": corporate_action,
        # A multi-session difference cannot establish a one-session jump.
        "blocked": bool(
            unit_error
            or (high_risk and not split)
            or corporate_action in ("split_conflict", "review")
            or (not corroborated and not split and (needs_review or corporate_action))
        ),
    }


def validate_snapshot(snapshot, previous=None):
    day = date.fromisoformat(snapshot["trade_date"])

    def by_ticker(key):
        items = snapshot[key]
        result = {r["ticker"]: r for r in items}
        if len(items) != len(result):
            raise DataError(f"{day}: duplicate {key}")
        return result

    prices = by_ticker("prices")
    securities = by_ticker("securities")
    ranks = by_ticker("rankings")
    if not ranks or ranks.keys() != prices.keys() or ranks.keys() != securities.keys():
        raise DataError(f"{day}: inconsistent closing tickers")
    inherited = {r["ticker"]: r for r in previous["rankings"]} if previous else {}
    checked = set()
    for t, r in ranks.items():
        p, security = prices[t], securities[t]
        if not (
            r["instrument_id"] == p["instrument_id"] == p["security_id"] == security["security_id"]
            and r["issuer_id"] == security["company_id"]
            and r["security_type"] == security["share_type"]
            and r["security_type"] in NOTICE
            and p["currency"] == security["currency"] == "USD"
            and r["shares_source"] in {"TradingView", "Yahoo Finance"}
            and p.get("trade_date", str(day)) == str(day)
            and r.get("trade_date", str(day)) == str(day)
        ):
            raise DataError(f"{day}: inconsistent identity or source {t}")
        if (
            r["security_type"] == "ETF"
            and positive(r["shares_outstanding"], "ETF units") <= 1
            and (
                t not in inherited or inherited[t]["shares_outstanding"] != r["shares_outstanding"]
            )
        ):
            raise DataError(f"{day}: suspicious ETF units {t}")
        stamp = r.get("shares_captured_at")
        # Pre-timestamp rows may only survive unchanged, including their original units.
        unchanged = t in inherited and {**inherited[t], "rank": r["rank"]} == r
        if stamp not in checked and (stamp or not unchanged):
            if not stamp:
                raise DataError(f"{day}: missing share timestamp")
            try:
                captured = datetime.fromisoformat(stamp)
            except (TypeError, ValueError) as exc:
                raise DataError(f"{day}: invalid share timestamp {t}") from exc
            if (
                captured.tzinfo is None
                or latest_completed(captured) != day
                or regular_session_open(captured)
            ):
                raise DataError(f"{day}: invalid share session {t}")
            checked.add(stamp)
        with localcontext() as ctx:
            ctx.prec = 40
            amount = positive(p["close"], "close") * positive(r["shares_outstanding"], "shares")
            if amount.quantize(Decimal(".01"), rounding=ROUND_HALF_UP) != positive(
                r["market_cap_usd"], "cap"
            ):
                raise DataError(f"{day}: inconsistent market capitalization {t}")
    if rank_instruments([dict(r) for r in ranks.values()]) != snapshot["rankings"]:
        raise DataError(f"{day}: invalid rank order")
