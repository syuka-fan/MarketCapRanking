import json
from dataclasses import asdict, dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path


class DataError(ValueError):
    """A data contract failed; the previous published snapshot remains authoritative."""


def positive(value: object, label: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise DataError(f"{label}: missing or invalid number") from None
    if not result.is_finite() or result <= 0:
        raise DataError(f"{label}: expected a finite positive number")
    return result


@dataclass(frozen=True)
class Settings:
    exchanges: tuple[str, ...] = ("XNYS", "XNAS", "XASE", "ARCX", "BATS")
    security_types: tuple[str, ...] = ("CS", "ADR", "ETF")
    requests_per_minute: int = 20
    max_requests_per_run: int = 180
    max_retries: int = 3
    network_retries: int = 2
    max_network_retries_per_run: int = 10
    minimum_instruments: int = 1000
    minimum_universe_ratio: float = 0.9
    minimum_quote_coverage: float = 0.98
    minimum_closing_quote_coverage: float = 0.98
    protected_top_ranks: int = 100
    hold_missing_ratio: float = 0.03
    company_names: dict[str, str] = field(default_factory=dict)
    identity_overrides: dict[str, dict[str, str]] = field(default_factory=dict)

    @classmethod
    def read(cls, path: Path) -> "Settings":
        values = json.loads(path.read_text())
        for key in ("exchanges", "security_types"):
            if key in values:
                values[key] = tuple(values[key])
        result = cls(**values)
        if (
            result.requests_per_minute <= 0
            or result.max_requests_per_run < 1
            or not 0 <= result.max_retries <= 8
            or type(result.network_retries) is not int
            or not 0 <= result.network_retries <= 8
            or type(result.max_network_retries_per_run) is not int
            or not 0 <= result.max_network_retries_per_run <= 180
        ):
            raise DataError("Invalid request limit or retry count")
        if result.minimum_instruments < 1 or not 0 < result.minimum_universe_ratio <= 1:
            raise DataError("Invalid universe coverage threshold")
        if not 0 < result.minimum_quote_coverage <= 1:
            raise DataError("Invalid quote coverage threshold")
        if not 0 < result.minimum_closing_quote_coverage <= 1:
            raise DataError("Invalid closing quote coverage threshold")
        if (
            type(result.protected_top_ranks) is not int
            or result.protected_top_ranks < 1
            or not 0 < result.hold_missing_ratio <= 1
        ):
            raise DataError("Invalid ranking continuity threshold")
        if not result.security_types or set(result.security_types) - {"CS", "ADR", "ETF"}:
            raise DataError("Supported instruments are CS, ADR and ETF")
        if not result.exchanges or set(result.exchanges) - {"XNYS", "XNAS", "XASE", "ARCX", "BATS"}:
            raise DataError("Unsupported exchange calendar")
        return result

    def policy(self) -> dict:
        values = asdict(self)
        values["ranking_basis"] = "ticker_price_x_ticker_shares_outstanding_v2"
        values["shares_priority"] = "tradingview_ticker_then_yahoo"
        return json.loads(
            json.dumps(
                {
                    k: v
                    for k, v in values.items()
                    if k
                    not in (
                        "protected_top_ranks",
                        "hold_missing_ratio",
                        "requests_per_minute",
                        "max_requests_per_run",
                        "max_retries",
                        "network_retries",
                        "max_network_retries_per_run",
                    )
                }
            )
        )


@dataclass(frozen=True)
class Security:
    company_id: str
    security_id: str
    company_name: str
    ticker: str
    exchange: str
    share_type: str
    currency: str = "USD"
