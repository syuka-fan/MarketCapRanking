"""Offline adapter for separately licensed, dated USD closes. No online feed is enabled."""

from marketcap.models import DataError, positive


class ArchivedPrices:
    def __init__(self, rows, *, source):
        if not source or "yahoo" in source.casefold():
            raise DataError("Independent source required")
        self.source = source
        self.rows = {}
        for row in rows:
            key = (row["trade_date"], row["ticker"])
            if key in self.rows or row.get("source") != source:
                raise DataError("Ambiguous secondary price evidence")
            self.rows[key] = row

    def lookup(self, day, listing):
        row = self.rows.get((day.isoformat(), listing["ticker"]))
        if (
            not row
            or row.get("currency") != "USD"
            or row.get("basis") != "unadjusted_close"
            or row.get("corporate_actions") != []
            or any(row.get(k) != listing[k] for k in ("security_type", "exchange", "listing_name"))
        ):
            return None
        return positive(row.get("close"), "secondary close")
