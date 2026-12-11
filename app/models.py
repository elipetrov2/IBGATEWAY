"""Pydantic v2 schemas and shared domain types used across API, DB, and broker layers."""

from typing import Literal
from pydantic import BaseModel, Field, field_validator

# --- Domain Literal Type Aliases ---
# Constrain timeframe buttons, lookback range buttons, and order ticket options.
Timeframe = Literal["5m", "1h", "1D", "1W"]
LookbackRange = Literal["1D", "1W", "1Y"]
TimeInForce = Literal["DAY", "GTC", "IOC", "FOK"]
OrderAction = Literal["BUY", "SELL"]
AmountMode = Literal["SHARES", "USD"]


# --- Market Data & Chart Schemas ---
class Candle(BaseModel):
    """Single OHLCV candle keyed by UTC Unix epoch seconds (Lightweight Charts format)."""

    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float


class CandlesResponse(BaseModel):
    """Historical + persisted candle payload returned to the chart frontend."""

    symbol: str
    timeframe: Timeframe
    range: LookbackRange
    candles: list[Candle]
    source: str
    stored_count: int
    note: str | None = None


class Quote(BaseModel):
    """Latest quote snapshot used for live WebSocket chart ticks and order price defaults."""

    symbol: str
    price: float
    prev_close: float | None = None
    change: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    timestamp: int
    market_state: str | None = None


class ScreenerItem(BaseModel):
    """Screened US equity summary ordered by market capitalization descending."""

    symbol: str
    name: str
    market_cap: float | None = None
    price: float | None = None
    change_pct: float | None = None
    volume: int | None = None
    exchange: str | None = None
    updated_at: int


# --- Order & Broker Schemas ---
class OrderRequest(BaseModel):
    """Limit order payload submitted from the UI order ticket to IBKR."""

    symbol: str = Field(..., min_length=1, max_length=16)
    action: OrderAction
    limit_price: float = Field(..., gt=0)
    amount: float = Field(..., gt=0)
    amount_mode: AmountMode = "SHARES"
    tif: TimeInForce = "DAY"
    outside_rth: bool = False
    overnight: bool = False

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        """Trim whitespace and force uppercase ticker symbols before routing."""
        cleaned = value.strip().upper()
        if not cleaned:
            raise ValueError("Symbol cannot be empty")
        return cleaned


class OrderRecord(BaseModel):
    """Persisted and/or live IBKR order status record for UI tables and SQLite logs."""

    id: int | None = None
    ib_order_id: int | None = None
    perm_id: int | None = None
    account: str | None = None
    symbol: str
    action: str
    quantity: int
    limit_price: float
    tif: str
    outside_rth: bool
    overnight: bool
    exchange: str
    status: str
    filled: float = 0.0
    avg_fill_price: float = 0.0
    message: str | None = None
    created_at: int
    updated_at: int


class PositionRecord(BaseModel):
    """Open paper-account position reported by IB Gateway."""

    account: str
    symbol: str
    quantity: float
    avg_cost: float


class IBStatus(BaseModel):
    """Current IB Gateway connection, paper-account safety check, and account balances."""

    connected: bool
    host: str
    port: int
    client_id: int
    account: str | None = None
    paper_verified: bool = False
    server_version: int | None = None
    account_currency: str | None = None
    net_liquidation: float | None = None
    buying_power: float | None = None
    error: str | None = None
