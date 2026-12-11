"""Async IBKR IB Gateway paper-trading client built on ib_async."""

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from typing import Any

from ib_async import IB, LimitOrder, Stock, Trade

from app.config import Settings, settings
from app.models import IBStatus, OrderRecord, OrderRequest, PositionRecord

logger = logging.getLogger(__name__)


# --- Symbol, Quantity & Order Builder Helpers ---
def normalize_ib_symbol(symbol: str) -> str:
    """Convert Yahoo-style class tickers (e.g. BRK-B) to IBKR space-separated format (BRK B)."""
    cleaned = symbol.strip().upper()
    if "-" in cleaned:
        return cleaned.replace("-", " ")
    return cleaned


def compute_order_quantity(
    amount: float, amount_mode: str, limit_price: float
) -> int:
    """Resolve an integer share count from either SHARES or USD notional amount mode."""
    if amount <= 0 or limit_price <= 0:
        raise ValueError("Amount and limit price must be positive")
    if amount_mode == "SHARES":
        if not float(amount).is_integer() or amount < 1:
            raise ValueError("Share quantity must be a whole number >= 1")
        return int(amount)
    if amount_mode == "USD":
        qty = int(amount // limit_price)
        if qty < 1:
            raise ValueError(
                "USD amount is smaller than 1 share at the specified limit price"
            )
        return qty
    raise ValueError(f"Unsupported amount_mode: {amount_mode}")


def format_limit_price(limit_price: float) -> float:
    """Round limit price to valid US equity tick precision ($0.01 >= $1, $0.0001 < $1)."""
    if limit_price >= 1.0:
        return round(limit_price, 2)
    return round(limit_price, 4)


def build_ib_limit_order(
    req: OrderRequest,
    server_version: int | None = None,
) -> tuple[str, LimitOrder, int, float, str | None]:
    """Construct IBKR exchange route, LimitOrder object, integer qty, rounded price, and routing note.

    Overnight rules:
    - If both Outside RTH and Overnight are checked on IB Gateway >= v189, keep SMART routing
      with `includeOvernight=True` and `outsideRth=True` to bridge regular + overnight sessions.
    - Otherwise, when Overnight is checked, route explicitly to the `OVERNIGHT` venue, which
      requires `TIF=DAY` and `outsideRth=False` (adjusting TIF with a note if needed).
    """
    qty = compute_order_quantity(req.amount, req.amount_mode, req.limit_price)
    lmt_price = format_limit_price(req.limit_price)
    note: str | None = None
    exchange = "SMART"

    order = LimitOrder(
        action=req.action,
        totalQuantity=qty,
        lmtPrice=lmt_price,
        tif=req.tif,
    )
    order.outsideRth = bool(req.outside_rth)

    if req.overnight:
        supports_include_overnight = (
            server_version is not None
            and server_version >= 189
            and hasattr(order, "includeOvernight")
        )
        if req.outside_rth and supports_include_overnight:
            exchange = "SMART"
            order.includeOvernight = True
            order.outsideRth = True
        else:
            exchange = "OVERNIGHT"
            order.outsideRth = False
            if order.tif != "DAY":
                note = (
                    f"Overnight venue requires TIF=DAY; adjusted from {order.tif} to DAY."
                )
                order.tif = "DAY"

    return exchange, order, qty, lmt_price, note


# --- IB Gateway Async Client ---
class IBKRClient:
    """Persistent async IB Gateway client on local socket (127.0.0.1:4002, no credentials)."""

    # --- Initialization & Callback Registration ---
    def __init__(self, cfg: Settings = settings) -> None:
        self.cfg = cfg
        self.ib = IB()
        self._qualified_cache: dict[tuple[str, str], Stock] = {}
        self._last_error: str | None = None
        self._connect_lock = asyncio.Lock()

        self._order_callbacks: list[
            Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
        ] = []
        self._status_callbacks: list[
            Callable[[IBStatus], Coroutine[Any, Any, None]]
        ] = []

        # Subscribe to ib_async events to push live order and connection changes to the UI.
        self.ib.orderStatusEvent += self._on_order_status
        self.ib.disconnectedEvent += self._on_disconnected
        self.ib.errorEvent += self._on_ib_error

    def add_order_callback(
        self, cb: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
    ) -> None:
        """Register an async listener notified whenever an IBKR order status changes."""
        self._order_callbacks.append(cb)

    def add_status_callback(
        self, cb: Callable[[IBStatus], Coroutine[Any, Any, None]]
    ) -> None:
        """Register an async listener notified when IB Gateway connects or disconnects."""
        self._status_callbacks.append(cb)

    def _schedule_coro(self, coro: Coroutine[Any, Any, None]) -> None:
        """Bridge synchronous ib_async callbacks safely onto the active asyncio event loop."""
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(coro)
        except RuntimeError:
            coro.close()

    # --- IBKR Event Handlers ---
    def _on_ib_error(
        self, req_id: int, error_code: int, error_string: str, contract: Any
    ) -> None:
        """Capture API errors while ignoring routine market-data farm status codes."""
        # Codes 2104/2106/2107/2158 are informational market-data farm messages from TWS/Gateway.
        if error_code in (2104, 2106, 2107, 2158):
            logger.debug("IBKR info %s: %s", error_code, error_string)
            return
        logger.warning("IBKR error %s (reqId=%s): %s", error_code, req_id, error_string)
        self._last_error = f"[{error_code}] {error_string}"

    def _on_disconnected(self) -> None:
        """Clear qualified contract cache and broadcast disconnect status to clients."""
        logger.warning("IB Gateway disconnected")
        self._qualified_cache.clear()
        status = self.get_status()
        for cb in self._status_callbacks:
            self._schedule_coro(cb(status))

    def _on_order_status(self, trade: Trade) -> None:
        """Forward IBKR fill/status updates to registered listeners (SQLite + WebSocket)."""
        payload = {
            "ib_order_id": int(trade.order.orderId),
            "perm_id": int(trade.order.permId) if trade.order.permId else None,
            "symbol": trade.contract.symbol,
            "action": trade.order.action,
            "quantity": int(trade.order.totalQuantity),
            "limit_price": float(trade.order.lmtPrice),
            "status": str(trade.orderStatus.status),
            "filled": float(trade.orderStatus.filled or 0.0),
            "avg_fill_price": float(trade.orderStatus.avgFillPrice or 0.0),
        }
        for cb in self._order_callbacks:
            self._schedule_coro(cb(payload))

    # --- Account & Paper-Trading Safety Checks ---
    @property
    def is_connected(self) -> bool:
        """Return True if the TCP socket to IB Gateway is currently connected."""
        return bool(self.ib.isConnected())

    def get_primary_account(self) -> str | None:
        """Return the first managed account ID reported by IB Gateway."""
        if not self.is_connected:
            return None
        accounts = self.ib.managedAccounts()
        return accounts[0] if accounts else None

    def is_paper_account(self, account: str | None = None) -> bool:
        """Verify that the account ID uses IBKR's 'DU' paper-trading prefix."""
        acct = account if account is not None else self.get_primary_account()
        return bool(acct and acct.strip().upper().startswith("DU"))

    # --- Connection Lifecycle ---
    async def connect(self) -> IBStatus:
        """Connect asynchronously to local IB Gateway (default 127.0.0.1:4002)."""
        async with self._connect_lock:
            if self.is_connected:
                return self.get_status()
            self._last_error = None
            try:
                await self.ib.connectAsync(
                    host=self.cfg.ib_host,
                    port=self.cfg.ib_port,
                    clientId=self.cfg.ib_client_id,
                    timeout=self.cfg.ib_connect_timeout,
                )
                self._qualified_cache.clear()
                # Request delayed data (type 3) as a safe default for unpaid accounts.
                self.ib.reqMarketDataType(3)
            except Exception as exc:
                self._last_error = f"Could not connect to IB Gateway at {self.cfg.ib_host}:{self.cfg.ib_port} ({exc})"
                logger.warning(self._last_error)

            status = self.get_status()
            for cb in self._status_callbacks:
                self._schedule_coro(cb(status))
            return status

    async def disconnect(self) -> IBStatus:
        """Disconnect cleanly from IB Gateway and notify status listeners."""
        async with self._connect_lock:
            if self.is_connected:
                self.ib.disconnect()
            self._qualified_cache.clear()
            status = self.get_status()
            for cb in self._status_callbacks:
                self._schedule_coro(cb(status))
            return status

    # --- Status, Account Balances & Contract Qualification ---
    def get_status(self) -> IBStatus:
        """Collect connection state, paper verification, and base-currency account balances."""
        connected = self.is_connected
        account = self.get_primary_account()
        paper_verified = self.is_paper_account(account)
        server_version: int | None = None
        account_currency: str | None = None
        net_liq: float | None = None
        buying_power: float | None = None

        if connected:
            try:
                server_version = self.ib.client.serverVersion()
                # Prefer USD values if present, otherwise fall back to account base currency (e.g., ILS/EUR).
                for av in self.ib.accountValues():
                    if av.tag == "NetLiquidation" and av.currency and av.currency != "BASE":
                        if net_liq is None or av.currency == "USD":
                            net_liq = float(av.value)
                            account_currency = av.currency
                    elif av.tag == "BuyingPower" and av.currency and av.currency != "BASE":
                        if buying_power is None or av.currency == "USD":
                            buying_power = float(av.value)
                            if account_currency is None:
                                account_currency = av.currency
            except Exception as exc:
                logger.debug("Failed reading IBKR account values: %s", exc)

        return IBStatus(
            connected=connected,
            host=self.cfg.ib_host,
            port=self.cfg.ib_port,
            client_id=self.cfg.ib_client_id,
            account=account,
            paper_verified=paper_verified,
            server_version=server_version,
            account_currency=account_currency,
            net_liquidation=net_liq,
            buying_power=buying_power,
            error=self._last_error,
        )

    async def qualify_stock(self, symbol: str, exchange: str = "SMART") -> Stock:
        """Resolve and cache an IBKR Stock contract (populates conId for order placement)."""
        ib_symbol = normalize_ib_symbol(symbol)
        key = (ib_symbol, exchange)
        if key in self._qualified_cache:
            return self._qualified_cache[key]

        contract = Stock(ib_symbol, exchange, "USD")
        qualified = await self.ib.qualifyContractsAsync(contract)
        if not qualified or not qualified[0].conId:
            raise ValueError(
                f"Failed to qualify IBKR contract for {ib_symbol} on {exchange}"
            )
        self._qualified_cache[key] = qualified[0]
        return qualified[0]

    # --- Order Execution, Cancellation & Portfolio Queries ---
    async def place_limit_order(self, req: OrderRequest) -> OrderRecord:
        """Validate paper guard, qualify contract, and submit a LimitOrder to IB Gateway."""
        if not self.is_connected:
            raise ConnectionError(
                f"IB Gateway is not connected on {self.cfg.ib_host}:{self.cfg.ib_port}"
            )

        account = self.get_primary_account()
        if self.cfg.ib_paper_only and not self.is_paper_account(account):
            raise PermissionError(
                f"Paper-only safeguard blocked order: account '{account}' does not start with 'DU'"
            )

        server_ver = self.ib.client.serverVersion()
        exchange, order, qty, lmt_price, note = build_ib_limit_order(
            req, server_version=server_ver
        )
        contract = await self.qualify_stock(req.symbol, exchange=exchange)

        trade = self.ib.placeOrder(contract, order)
        # Yield briefly so IBKR assigns orderId and initial status before returning.
        await asyncio.sleep(0.15)
        now_ts = int(time.time())

        return OrderRecord(
            ib_order_id=int(trade.order.orderId) if trade.order.orderId else None,
            perm_id=int(trade.order.permId) if trade.order.permId else None,
            account=account,
            symbol=req.symbol.strip().upper(),
            action=req.action,
            quantity=qty,
            limit_price=lmt_price,
            tif=str(order.tif),
            outside_rth=bool(order.outsideRth),
            overnight=bool(req.overnight),
            exchange=exchange,
            status=str(trade.orderStatus.status or "PendingSubmit"),
            filled=float(trade.orderStatus.filled or 0.0),
            avg_fill_price=float(trade.orderStatus.avgFillPrice or 0.0),
            message=note,
            created_at=now_ts,
            updated_at=now_ts,
        )

    async def cancel_order(self, ib_order_id: int) -> bool:
        """Request cancellation of an open order matching ib_order_id."""
        if not self.is_connected:
            raise ConnectionError("IB Gateway is not connected")
        for trade in self.ib.openTrades():
            if int(trade.order.orderId) == ib_order_id:
                self.ib.cancelOrder(trade.order)
                await asyncio.sleep(0.1)
                return True
        return False

    def get_open_orders(self) -> list[OrderRecord]:
        """Return currently active orders held in IB Gateway's session."""
        if not self.is_connected:
            return []
        now_ts = int(time.time())
        results: list[OrderRecord] = []
        for trade in self.ib.openTrades():
            results.append(
                OrderRecord(
                    ib_order_id=int(trade.order.orderId),
                    perm_id=int(trade.order.permId) if trade.order.permId else None,
                    account=trade.order.account or self.get_primary_account(),
                    symbol=str(trade.contract.symbol),
                    action=str(trade.order.action),
                    quantity=int(trade.order.totalQuantity),
                    limit_price=float(trade.order.lmtPrice or 0.0),
                    tif=str(trade.order.tif),
                    outside_rth=bool(trade.order.outsideRth),
                    overnight=bool(
                        getattr(trade.order, "includeOvernight", False)
                        or trade.contract.exchange == "OVERNIGHT"
                    ),
                    exchange=str(trade.contract.exchange or "SMART"),
                    status=str(trade.orderStatus.status),
                    filled=float(trade.orderStatus.filled or 0.0),
                    avg_fill_price=float(trade.orderStatus.avgFillPrice or 0.0),
                    created_at=now_ts,
                    updated_at=now_ts,
                )
            )
        return results

    def get_positions(self) -> list[PositionRecord]:
        """Return non-zero open positions for the connected paper account."""
        if not self.is_connected:
            return []
        return [
            PositionRecord(
                account=str(pos.account),
                symbol=str(pos.contract.symbol),
                quantity=float(pos.position),
                avg_cost=float(pos.avgCost),
            )
            for pos in self.ib.positions()
            if float(pos.position) != 0.0
        ]
