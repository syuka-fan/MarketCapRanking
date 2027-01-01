"""Conservative resolution of contradictory classifications across listing feeds."""

import re

from marketcap.daily_history import EXCHANGES
from marketcap.models import DataError, positive


def _etf_name_matches(quote, listing, reference):
    name = listing["listing_name"].strip().casefold()
    long_name = (quote.get("longName") or "").strip().casefold()
    if not name:
        return False
    if long_name == name:
        return True
    # Require both directories to spell out the entire fund name before
    # accepting either of the abbreviated Yahoo representations.
    if (
        not name.endswith(" etf")
        or reference.get("english_name", "").casefold() != name
        or (listing["exchange"], reference.get("market"))
        not in {("ARCX", "ams"), ("XASE", "ams"), ("XNAS", "nas")}
    ):
        return False
    prefix, _, fund = long_name.partition(" - ")
    if fund == name and re.search(r"\btrust(?: [ivx]+)?$", prefix):
        return True
    return (
        name.endswith(" index etf")
        and (quote.get("shortName") or "").strip().casefold() == name
        and long_name == name.removesuffix(" index etf") + " etf"
    )


def corroborated_etf(quote, listing, reference, units):
    """Never infer an ETF from a ticker suffix, issuer name or an equity share count."""
    return (
        listing["security_type"] == "ETF"
        and quote.get("symbol") == listing["ticker"]
        and quote.get("quoteType") == "EQUITY"
        and quote.get("currency") == "USD"
        and EXCHANGES.get(quote.get("exchange")) == listing["exchange"]
        and not quote.get("corporateActions")
        and reference.get("security_type") == "ETF"
        and _etf_name_matches(quote, listing, reference)
        and units.get("shares_source") == "TradingView"
        and bool(units.get("sharesOutstanding"))
    )


def corroborated_american_listing(quote, listing, reference):
    """Resolve NYQ only for fund common shares listed on NYSE American by both directories."""
    if not (
        listing["exchange"] == "XASE"
        and listing["security_type"] == "CS"
        and quote.get("exchange") == "NYQ"
        and quote.get("symbol") == listing["ticker"]
        and quote.get("quoteType") == "EQUITY"
        and quote.get("currency") == "USD"
        and quote.get("exchangeTimezoneName") == "America/New_York"
        and reference.get("market") == "ams"
        # KIS groups these funds with ETFs. Keep the listing's common share class.
        and reference.get("security_type") == "ETF"
    ):
        return False
    if any(
        action.get("meta", {}).get("eventType") != "DIVIDEND"
        for action in quote.get("corporateActions") or []
    ):
        return False
    try:
        positive(quote.get("sharesOutstanding"), "shares")
    except DataError:
        return False
    match = re.fullmatch(
        r"(.+?)(?: \(the\))? common (?:stock|shares(?: of beneficial interest)?)",
        listing["listing_name"].strip().casefold(),
    )
    name = (quote.get("longName") or "").strip().casefold()
    prefix, _, fund = name.partition(" - ")
    if fund and prefix.endswith(" funds"):
        name = fund
    return bool(match and name == match[1])
