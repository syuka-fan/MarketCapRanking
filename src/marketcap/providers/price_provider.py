"""Interfaces for dated prices and optional independent corroboration."""

from datetime import date
from decimal import Decimal
from typing import Protocol


class DailyHistory(Protocol):
    def fetch(self, tickers: list[str], start: date, end: date) -> dict: ...


class IndependentPrices(Protocol):
    def lookup(self, day: date, listing: dict) -> Decimal | None: ...
