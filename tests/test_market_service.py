"""Unit tests for MarketService caching, offline SQLite fallback, and bulk history sync."""

import asyncio
from pathlib import Path
import time

from app.data.provider import MarketDataProvider
from app.db.database import Database
from app.models import Candle, LookbackRange, Quote, ScreenerItem, Timeframe
from app.services.market_service import MarketService
from app.services.ws_manager import WSManager


# --- Deterministic Mock Market Data Provider ---
class MockProvider(MarketDataProvider):
    """In-memory test double simulating both healthy responses and network failures."""

    name = "mock"

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str, str]] = []

    async def fetch_candles(
        self, symbol: str, timeframe: Timeframe, lookback_range: LookbackRange
    ) -> tuple[list[Candle], str | None]:
        self.calls.append((symbol, timeframe, lookback_range))
        if self.fail:
            raise RuntimeError("network offline")
        base = int(time.time()) - 3600
        return [
            Candle(time=base, open=100, high=102, low=99, close=101, volume=1000),
            Candle(time=base + 300, open=101, high=103, low=100, close=102.5, volume=1200),
        ], None

    async def fetch_quote(self, symbol: str) -> Quote:
        return Quote(symbol=symbol, price=103.0, timestamp=int(time.time()))

    async def screen_by_market_cap(self, limit: int = 30) -> list[ScreenerItem]:
        if self.fail:
            raise RuntimeError("network offline")
        now = int(time.time())
        return [
            ScreenerItem(symbol="AAPL", name="Apple", market_cap=3.5e12, price=225.0, updated_at=now),
            ScreenerItem(symbol="NVDA", name="NVIDIA", market_cap=3.2e12, price=135.0, updated_at=now),
        ][:limit]


# --- Candle Persistence & Offline Cache Fallback Test ---
def test_candles_saved_and_fallback_to_sqlite(tmp_path: Path) -> None:
    # Arrange: initialize service with healthy mock provider.
    db = Database(tmp_path / "svc.db")
    db.init_schema()
    ws = WSManager()

    provider = MockProvider(fail=False)
    svc = MarketService(db=db, provider=provider, ws_manager=ws)

    # Act 1: fetch live candles and confirm they are saved into SQLite.
    res = asyncio.run(svc.get_candles("NVDA", "5m", "1D", refresh=True))
    assert len(res.candles) == 2
    assert res.stored_count == 2
    assert res.source == "mock+sqlite"

    # Act 2: swap to failing provider and confirm SQLite cache serves the chart seamlessly.
    svc.provider = MockProvider(fail=True)
    fallback = asyncio.run(svc.get_candles("NVDA", "5m", "1D", refresh=True))
    assert len(fallback.candles) == 2
    assert fallback.source == "sqlite_cache"
    assert fallback.note is not None


# --- Multi-Timeframe History Sync Test ---
def test_sync_history_populates_all_timeframes(tmp_path: Path) -> None:
    db = Database(tmp_path / "sync.db")
    db.init_schema()
    ws = WSManager()
    provider = MockProvider(fail=False)
    svc = MarketService(db=db, provider=provider, ws_manager=ws)

    # Act: run screener then sync all 4 timeframes (5m, 1h, 1D, 1W) into SQLite.
    async def run_sync() -> None:
        items = await svc.get_screener(refresh=True, limit=5)
        assert [i.symbol for i in items] == ["AAPL", "NVDA"]
        await svc._run_sync_history(["AAPL", "NVDA"], ("5m", "1h", "1D", "1W"))

    asyncio.run(run_sync())

    # Assert: every screened symbol now has stored bars across all 4 timeframes.
    stats = db.get_candle_stats()
    assert stats["distinct_symbols"] == 2
    assert set(stats["by_timeframe"].keys()) == {"5m", "1h", "1D", "1W"}
