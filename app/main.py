"""FastAPI application entrypoint with REST endpoints, WebSockets, and static UI."""

from contextlib import asynccontextmanager
import logging
from pathlib import Path
import time

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.broker.ibkr_client import IBKRClient
from app.config import PROJECT_ROOT, settings
from app.data.yahoo_provider import YahooFinanceProvider
from app.db.database import Database
from app.models import (
    CandlesResponse,
    IBStatus,
    LookbackRange,
    OrderRecord,
    OrderRequest,
    PositionRecord,
    Quote,
    ScreenerItem,
    Timeframe,
)
from app.services.market_service import MarketService
from app.services.ws_manager import WSManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = PROJECT_ROOT / "static"


# --- Application Factory ---
def create_app(
    db: Database | None = None,
    provider: YahooFinanceProvider | None = None,
    ibkr: IBKRClient | None = None,
    connect_ib_on_startup: bool = True,
    start_live_loop: bool = True,
) -> FastAPI:
    """Create and wire the FastAPI app (supports dependency injection for automated tests)."""
    database = db or Database(settings.resolved_db_path)
    market_provider = provider or YahooFinanceProvider()
    ws_manager = WSManager()
    ib_client = ibkr or IBKRClient(settings)
    market_service = MarketService(
        db=database,
        provider=market_provider,
        ws_manager=ws_manager,
        poll_seconds=settings.live_poll_seconds,
    )

    # --- IBKR -> SQLite + WebSocket Event Bridges ---
    async def on_ib_order_update(payload: dict) -> None:
        """Persist IBKR order status/fill changes and push live updates to all UI tabs."""
        database.update_order_by_ib_id(
            ib_order_id=payload["ib_order_id"],
            status=payload["status"],
            filled=payload["filled"],
            avg_fill_price=payload["avg_fill_price"],
            perm_id=payload.get("perm_id"),
        )
        await ws_manager.broadcast({"type": "order_update", "data": payload})

    async def on_ib_status_update(status: IBStatus) -> None:
        """Broadcast IB Gateway connect/disconnect transitions to all open browsers."""
        await ws_manager.broadcast({"type": "ib_status", "data": status.model_dump()})

    ib_client.add_order_callback(on_ib_order_update)
    ib_client.add_status_callback(on_ib_status_update)

    # --- Startup & Shutdown Lifespan ---
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.init_schema()
        if connect_ib_on_startup:
            await ib_client.connect()
        if start_live_loop:
            market_service.start_live_loop()
        try:
            yield
        finally:
            await market_service.stop_live_loop()
            await ib_client.disconnect()

    application = FastAPI(
        title="IBKR Paper Trading & Chart Terminal",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Expose wired components on app.state for inspection in tests.
    application.state.db = database
    application.state.ibkr = ib_client
    application.state.market_service = market_service
    application.state.ws_manager = ws_manager

    # --- Static Frontend Hosting ---
    if STATIC_DIR.exists():
        application.mount(
            "/static", StaticFiles(directory=str(STATIC_DIR)), name="static"
        )

    @application.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        """Serve the single-page Lightweight Charts terminal UI."""
        index_path: Path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Frontend index.html not found")
        return FileResponse(index_path)

    # --- Health & IB Gateway Routes ---
    @application.get("/api/health")
    async def health() -> dict:
        """Return app liveness, SQLite bar stats, and IB Gateway connection status."""
        return {
            "status": "ok",
            "timestamp": int(time.time()),
            "db": database.get_candle_stats(),
            "ibkr": ib_client.get_status().model_dump(),
        }

    @application.get("/api/ibkr/status", response_model=IBStatus)
    async def ibkr_status() -> IBStatus:
        """Return current IB Gateway status and paper-account balances."""
        return ib_client.get_status()

    @application.post("/api/ibkr/connect", response_model=IBStatus)
    async def ibkr_connect() -> IBStatus:
        """Trigger a connection or reconnection attempt to local 127.0.0.1:4002."""
        return await ib_client.connect()

    @application.post("/api/ibkr/disconnect", response_model=IBStatus)
    async def ibkr_disconnect() -> IBStatus:
        """Disconnect cleanly from IB Gateway."""
        return await ib_client.disconnect()

    # --- Screener & Multi-Timeframe History Routes ---
    @application.get("/api/screener", response_model=list[ScreenerItem])
    async def get_screener(
        refresh: bool = Query(default=False),
        limit: int = Query(default=settings.screener_limit, ge=1, le=100),
    ) -> list[ScreenerItem]:
        """Return US equities sorted by market capitalization descending."""
        return await market_service.get_screener(refresh=refresh, limit=limit)

    @application.post("/api/screener/sync-history")
    async def sync_screener_history() -> dict:
        """Start background SQLite backfill of 5m, 1h, 1D, and 1W candles for screened stocks."""
        if not database.get_screened_stocks(limit=1):
            await market_service.get_screener(
                refresh=True, limit=settings.screener_limit
            )
        return market_service.start_sync_history()

    # --- Chart Candles & Quote Routes ---
    @application.get("/api/candles/{symbol}", response_model=CandlesResponse)
    async def get_candles(
        symbol: str,
        timeframe: Timeframe = Query(default="5m"),
        range: LookbackRange = Query(default="1D"),
        refresh: bool = Query(default=True),
    ) -> CandlesResponse:
        """Fetch/persist OHLCV candles and return the slice matching the requested timeframe and range."""
        return await market_service.get_candles(
            symbol=symbol,
            timeframe=timeframe,
            lookback_range=range,
            refresh=refresh,
        )

    @application.get("/api/quote/{symbol}", response_model=Quote)
    async def get_quote(symbol: str) -> Quote:
        """Return latest quote snapshot for a symbol."""
        try:
            return await market_service.get_quote(symbol)
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # --- Direct IBKR Order Execution & Portfolio Routes ---
    @application.post("/api/orders", response_model=OrderRecord)
    async def place_order(req: OrderRequest) -> OrderRecord:
        """Submit a Buy/Sell Limit order to IB Gateway, log it in SQLite, and broadcast update."""
        try:
            record = await ib_client.place_limit_order(req)
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Order submission failed")
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        row_id = database.insert_order(record)
        record.id = row_id
        await ws_manager.broadcast(
            {"type": "order_update", "data": record.model_dump()}
        )
        return record

    @application.delete("/api/orders/{ib_order_id}")
    async def cancel_order(ib_order_id: int) -> dict:
        """Cancel an open IBKR limit order by its IB order ID."""
        try:
            cancelled = await ib_client.cancel_order(ib_order_id)
        except ConnectionError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not cancelled:
            raise HTTPException(
                status_code=404,
                detail=f"Open order {ib_order_id} not found",
            )
        return {"cancelled": True, "ib_order_id": ib_order_id}

    @application.get("/api/orders/open", response_model=list[OrderRecord])
    async def open_orders() -> list[OrderRecord]:
        """Return currently active orders from IB Gateway."""
        return ib_client.get_open_orders()

    @application.get("/api/orders/history", response_model=list[OrderRecord])
    async def order_history(
        limit: int = Query(default=100, ge=1, le=500)
    ) -> list[OrderRecord]:
        """Return persisted order audit history from SQLite."""
        return database.get_orders(limit=limit)

    @application.get("/api/positions", response_model=list[PositionRecord])
    async def positions() -> list[PositionRecord]:
        """Return open positions in the connected IBKR paper account."""
        return ib_client.get_positions()

    # --- Live WebSocket Stream ---
    @application.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        """Manage client chart subscriptions and stream quotes, order updates, and IB status."""
        await ws_manager.connect(ws)
        await ws_manager.send_personal(
            ws, {"type": "ib_status", "data": ib_client.get_status().model_dump()}
        )
        try:
            while True:
                msg = await ws.receive_json()
                if isinstance(msg, dict) and msg.get("action") == "subscribe":
                    sym = str(msg.get("symbol") or "NVDA").strip().upper()
                    tf = str(msg.get("timeframe") or "5m")
                    ws_manager.subscribe(ws, sym, tf)
                    await ws_manager.send_personal(
                        ws,
                        {
                            "type": "subscribed",
                            "symbol": sym,
                            "timeframe": tf,
                        },
                    )
        except WebSocketDisconnect:
            ws_manager.disconnect(ws)
        except Exception:
            ws_manager.disconnect(ws)

    return application


# Default ASGI app instance loaded by Uvicorn.
app = create_app()
