"""Reprice the previous confirmed universe for the eight historical gaps only."""

from decimal import ROUND_HALF_UP, Decimal

from marketcap.historical import indexed
from marketcap.models import DataError, positive
from marketcap.ranking import rank_instruments

GAP_DAYS = frozenset(f"2026-12-{day:02d}" for day in (1, 2, 7, 14, 23, 24, 28, 29))


def recalculate(day, before, document):
    """Use same-day prices, never a later share count or a previously estimated row."""
    basis = before["trade_date"]
    if (
        day not in GAP_DAYS
        or day != document["trade_date"]
        or basis >= day
        or not before.get("is_final_close", True)
        or before.get("is_demo")
    ):
        raise DataError("Invalid recalculation basis")
    prior = indexed(before["rankings"])
    securities = indexed(before["securities"])
    prices = indexed(document["prices"])
    omitted = dict.fromkeys(set(prior) - prices.keys(), "missing_close")
    ranks, quotes = [], []
    for ticker, price in prices.items():
        if price["trade_date"] != day or price["currency"] != "USD" or price["source"] != "yahoo":
            raise DataError("Wrong close for recalculation")
        row = prior.get(ticker)
        if not row:
            omitted[ticker] = "missing_prior_units"
            continue
        security = securities[ticker]
        listing = price.get("listing", {})
        kind = row["security_type"]
        if (
            security["security_id"] != row["instrument_id"]
            or security["share_type"] != kind
            or price["company_name"] != row["company_name"]
            or listing.get("exchange", security["exchange"]) != security["exchange"]
            or listing.get("security_type", kind) != kind
            or price.get("instrument_type", "ETF" if kind == "ETF" else "EQUITY")
            != ("ETF" if kind == "ETF" else "EQUITY")
        ):
            omitted[ticker] = "identity_conflict"
            continue
        units = positive(row["shares_outstanding"], "prior shares")
        close = positive(price["close"], "closing price")
        cap = (units * close).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        ranks.append(
            dict(
                row,
                market_cap_usd=str(cap),
                method="close_x_prior_confirmed_units",
                shares_as_of=basis,
            )
        )
        quotes.append(
            {
                **{
                    key: price[key]
                    for key in (
                        "ticker",
                        "close",
                        "currency",
                        "company_name",
                        "price_basis",
                        "trade_date",
                    )
                },
                "instrument_id": row["instrument_id"],
            }
        )
    if not ranks:
        raise DataError("No matching instruments for recalculation")
    return dict(
        trade_date=day,
        is_final_close=False,
        shares_as_of=basis,
        rankings=rank_instruments(ranks),
        prices=quotes,
        omissions=omitted,
    )
