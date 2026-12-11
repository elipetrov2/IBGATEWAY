"""Market data orchestration, SQLite candle caching, and live quote polling."""

import asyncio
import logging

from app.data.provider import MarketDataProvider
from app.db.database import Database
from app.models import (
    Candle,
    CandlesResponse,
    LookbackRange,
    Quote,
    ScreenerItem,
    Timeframe,
)
from app.services.ws_manager import WSManager

logger = logging.getLogger(__name__)

# --- Timeframe Constants & Bucket Alignment ---
TIMEFRAME_SECONDS: dict[str, int] = {
    "5m": 300,
    "1h": 3600,
    "1D": 86400,
    "1W": 7 * 86400,
}


def bucket_timestamp(ts: int, timeframe: Timeframe) -> int:
    """Align a Unix epoch timestamp to the opening timestamp of its candle bucket."""
    if timeframe == "5m":
        return (ts // 300) * 300
    if timeframe == "1h":
        return (ts // 3600) * 3600
    if timeframe == "1D":
        return (ts // 86400) * 86400
    # 1W aligned to Monday 00:00 UTC (Unix epoch 1970-01-01 was a Thursday -> +3 days offset).
    week_secs = 7 * 86400
    offset = 3 * 86400
    return ((ts + offset) // week_secs) * week_secs - offset


# --- Market Data & Live Stream Service ---
class MarketService:
    """Coordinates external market data fetching, SQLite history storage, and live WS ticks."""

    def __init__(
        self,
        db: Database,
        provider: MarketDataProvider,
        ws_manager: WSManager,
        poll_seconds: float = 3.0,
    ) -> None:
        self.db = db
        self.provider = provider
        self.ws_manager = ws_manager
        self.poll_seconds = poll_seconds
        self._live_task: asyncio.Task | None = None
        self._sync_task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()

    # --- Candle History Retrieval & Range Slicing ---
    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        lookback_range: LookbackRange,
        refresh: bool = True,
    ) -> CandlesResponse:
        """Fetch latest candles from provider into SQLite (falling back to cache on error), then slice."""
        sym = symbol.strip().upper()
        source = f"{self.provider.name}+sqlite"
        note: str | None = None

        if refresh:
            try:
                fetched, provider_note = await self.provider.fetch_candles(
                    sym, timeframe, lookback_range
                )
                if fetched:
                    self.db.upsert_candles(sym, timeframe, fetched)
                note = provider_note
            except Exception as exc:
                logger.warning(
                    "Provider fetch failed for %s (%s/%s): %s",
                    sym,
                    timeframe,
                    lookback_range,
                    exc,
                )
                source = "sqlite_cache"
                note = f"Showing cached SQLite history (live fetch failed: {exc})"
        else:
            source = "sqlite_cache"

        # Read full persisted history for (symbol, timeframe), then slice to requested lookback.
        all_candles = self.db.get_candles(sym, timeframe)
        sliced, slice_note = self._slice_by_range(all_candles, timeframe, lookback_range)
        if slice_note:
            note = f"{note} {slice_note}".strip() if note else slice_note

        return CandlesResponse(
            symbol=sym,
            timeframe=timeframe,
            range=lookback_range,
            candles=sliced,
            source=source,
            stored_count=len(all_candles),
            note=note,
        )

    def _slice_by_range(
        self,
        candles: list[Candle],
        timeframe: Timeframe,
        lookback_range: LookbackRange,
    ) -> tuple[list[Candle], str | None]:
        """Slice stored candles to the selected 1D / 1W / 1Y window while keeping charts readable."""
        if not candles:
            return [], None

        latest_ts = candles[-1].time
        if lookback_range == "1Y":
            cutoff = latest_ts - 365 * 86400
            sliced = [c for c in candles if c.time >= cutoff]
            return sliced or candles, None

        if lookback_range == "1W":
            cutoff = latest_ts - 7 * 86400
            sliced = [c for c in candles if c.time >= cutoff]
            # Avoid showing an almost empty chart on 1W/1D bars during short lookbacks.
            if len(sliced) < 3 and len(candles) >= 3:
                return candles[-10:], (
                    f"Showing latest {min(10, len(candles))} bars for {timeframe} readability."
                )
            return sliced or candles[-10:], None

        # lookback_range == "1D": return last 24h of bars for intraday timeframes.
        if timeframe in ("5m", "1h"):
            cutoff = latest_ts - 86400
            sliced = [c for c in candles if c.time >= cutoff]
            return sliced or candles[-30:], None

        # Daily/weekly bars span >= 1 day per candle; show recent context instead of a single bar.
        return candles[-10:], (
            f"{timeframe} bars cover >=1 day each; showing latest {min(10, len(candles))} bars."
        )

    async def get_quote(self, symbol: str) -> Quote:
        """Fetch an on-demand quote snapshot for the given symbol."""
        return await self.provider.fetch_quote(symbol.strip().upper())

    # --- Market Cap Screener & Bulk SQLite Sync ---
    async def get_screener(
        self, refresh: bool = False, limit: int = 30
    ) -> list[ScreenerItem]:
        """Return cached screened stocks or refresh from provider and persist into SQLite."""
        if not refresh:
            cached = self.db.get_screened_stocks(limit=limit)
            if cached:
                return cached

        try:
            items = await self.provider.screen_by_market_cap(limit=limit)
            if items:
                self.db.save_screened_stocks(items)
                return items
        except Exception as exc:
            logger.warning("Screener refresh failed, falling back to SQLite: %s", exc)

        return self.db.get_screened_stocks(limit=limit)

    def start_sync_history(
        self,
        timeframes: tuple[Timeframe, ...] = ("5m", "1h", "1D", "1W"),
        max_symbols: int | None = None,
    ) -> dict:
        """Launch background backfill of all 4 timeframes for every screened stock."""
        if self._sync_task and not self._sync_task.done():
            return {"started": False, "already_running": True}

        stocks = self.db.get_screened_stocks(limit=max_symbols or 100)
        symbols = [s.symbol for s in stocks]
        self._sync_task = asyncio.create_task(
            self._run_sync_history(symbols, timeframes)
        )
        return {"started": True, "symbols": len(symbols)}

    async def _run_sync_history(
        self, symbols: list[str], timeframes: tuple[Timeframe, ...]
    ) -> None:
        """Fetch and upsert up to 1Y of history per (symbol, timeframe) with bounded concurrency."""
        # Limit concurrent Yahoo requests to 3 to avoid rate-limiting.
        sem = asyncio.Semaphore(3)
        total = len(symbols) * len(timeframes)
        done = 0

        async def sync_one(sym: str, tf: Timeframe) -> None:
            nonlocal done
            lookback: LookbackRange = "1Y"
            async with sem:
                try:
                    candles, _ = await self.provider.fetch_candles(sym, tf, lookback)
                    if candles:
                        self.db.upsert_candles(sym, tf, candles)
                except Exception as exc:
                    logger.debug("History sync skipped %s %s: %s", sym, tf, exc)
                finally:
                    done += 1
                    await self.ws_manager.broadcast(
                        {
                            "type": "sync_progress",
                            "done": done,
                            "total": total,
                            "symbol": sym,
                            "timeframe": tf,
                            "finished": done >= total,
                        }
                    )

        if total == 0:
            await self.ws_manager.broadcast(
                {
                    "type": "sync_progress",
                    "done": 0,
                    "total": 0,
                    "finished": True,
                }
            )
            return

        await asyncio.gather(
            *(sync_one(sym, tf) for sym in symbols for tf in timeframes)
        )

    # --- Background Live Quote Loop ---
    def start_live_loop(self) -> None:
        """Start background polling task for symbols subscribed via WebSocket."""
        if self._live_task and not self._live_task.done():
            return
        self._stop_event.clear()
        self._live_task = asyncio.create_task(self._live_poll_loop())

    async def stop_live_loop(self) -> None:
        """Cancel live polling and any active history sync cleanly on shutdown."""
        self._stop_event.set()
        for task in (self._live_task, self._sync_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _live_poll_loop(self) -> None:
        """Periodically fetch quotes for active chart symbols, update SQLite, and push via WS."""
        while not self._stop_event.is_set():
            symbols = list(self.ws_manager.active_symbols())
            for sym in symbols:
                if self._stop_event.is_set():
                    break
                try:
                    quote = await self.provider.fetch_quote(sym)
                    self._update_latest_candle_from_quote(quote)
                    await self.ws_manager.broadcast_to_symbol(
                        sym, {"type": "quote", "data": quote.model_dump()}
                    )
                except Exception as exc:
                    logger.debug("Live quote poll error for %s: %s", sym, exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self.poll_seconds
                )
            except asyncio.TimeoutError:
                continue

    def _update_latest_candle_from_quote(self, quote: Quote) -> None:
        """Fold a live quote tick into the current timeframe candle bucket in SQLite."""
        active_tfs = self.ws_manager.active_subscriptions_for_symbol(quote.symbol)
        if not active_tfs:
            active_tfs = {"5m"}
        for tf in active_tfs:
            existing = self.db.get_candles(quote.symbol, tf)
            if not existing:
                continue
            last_bar = existing[-1]
            bucket_ts = bucket_timestamp(quote.timestamp, tf)  # type: ignore[arg-type]
            if bucket_ts == last_bar.time:
                updated = Candle(
                    time=last_bar.time,
                    open=last_bar.open,
                    high=max(last_bar.high, quote.price),
                    low=min(last_bar.low, quote.price),
                    close=quote.price,
                    volume=last_bar.volume,
                )
                self.db.upsert_candles(quote.symbol, tf, [updated])
            elif bucket_ts > last_bar.time:
                new_bar = Candle(
                    time=bucket_ts,
                    open=quote.price,
                    high=quote.price,
                    low=quote.price,
                    close=quote.price,
                    volume=0.0,
                )
                self.db.upsert_candles(quote.symbol, tf, [new_bar])
