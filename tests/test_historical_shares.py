from datetime import UTC, date, datetime

import httpx
import pytest

from marketcap.historical_shares import compare_series, fetch_series, sparcero_series, yahoo_series
from marketcap.models import DataError
from marketcap.storage import Store


def test_yahoo_conflicts_missing_and_identity(tmp_path):
    day = date(2026, 12, 1)
    stamp = datetime(2026, 12, 1, tzinfo=UTC).timestamp()
    item = {"meta": {"type": ["shares_out"], "symbol": ["A"]}}
    assert yahoo_series("A", [item]) == {}
    item.update(timestamp=[stamp] * 3, shares_out=[12, 13, 12])
    series = yahoo_series("A", [item])
    assert series == {day: None}
    with pytest.raises(DataError):
        yahoo_series("B", [item])
    result = compare_series(Store(tmp_path), [day], {"A": series, "B": {}, "C": {day: 100}})
    assert result[0]["comparison"] == {"conflict": ["A"], "missing": ["B"], "unverified": ["C"]}


def test_sparcero_only_reported_dates():
    row = {"sharesOutstanding": 50, "approximateDate": False, "isCalculated": False}
    assert sparcero_series(
        {
            "sharesOutstanding": {
                "2026-12-01": row,
                "2026-12-02": dict(row, approximateDate=True),
                "2026-12-03": dict(row, isCalculated=True),
                "2026-12-04": {"sharesOutstanding": 1},
            }
        }
    ) == {date(2026, 12, 1): 50}


def test_no_api_key_in_exception(monkeypatch):
    def failed(*args, **kwargs):
        raise httpx.ConnectError("secret-value")

    monkeypatch.setenv("SPARCERO_API_KEY", "secret-value")
    monkeypatch.setattr(httpx, "get", failed)
    with pytest.raises(DataError, match="Sparcero request failed") as error:
        fetch_series("sparcero", "IVV", None, None, None)
    assert "secret-value" not in str(error.value)
