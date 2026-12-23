"""Conservative resolution of contradictory classifications across listing feeds."""

from marketcap.daily_history import EXCHANGES


def corroborated_etf(quote, listing, reference, units):
    """Never infer an ETF from a ticker suffix, issuer name or an equity share count."""
    name = listing["listing_name"].strip().casefold()
    return (
        listing["security_type"] == "ETF"
        and quote.get("symbol") == listing["ticker"]
        and quote.get("quoteType") == "EQUITY"
        and quote.get("currency") == "USD"
        and EXCHANGES.get(quote.get("exchange")) == listing["exchange"]
        and not quote.get("corporateActions")
        and reference.get("security_type") == "ETF"
        and bool(name)
        and (quote.get("longName") or "").strip().casefold() == name
        and units.get("shares_source") == "TradingView"
        and bool(units.get("sharesOutstanding"))
    )
