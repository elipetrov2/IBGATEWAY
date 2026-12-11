"""WebSocket connection & symbol subscription manager."""

import logging
from fastapi import WebSocket

logger = logging.getLogger(__name__)


# --- WebSocket Subscription Registry ---
class WSManager:
    """Tracks connected browser WebSockets and their active (symbol, timeframe) chart subscriptions."""

    def __init__(self) -> None:
        # Maps each open WebSocket -> (subscribed_symbol, subscribed_timeframe).
        self._clients: dict[WebSocket, tuple[str, str]] = {}

    # --- Connection & Subscription Lifecycle ---
    async def connect(self, ws: WebSocket) -> None:
        """Accept a new WebSocket client with a default NVDA/5m subscription."""
        await ws.accept()
        self._clients[ws] = ("NVDA", "5m")

    def disconnect(self, ws: WebSocket) -> None:
        """Remove a closed or broken WebSocket client from the registry."""
        self._clients.pop(ws, None)

    def subscribe(self, ws: WebSocket, symbol: str, timeframe: str) -> None:
        """Update the active ticker and timeframe tracked for a connected client."""
        if ws in self._clients:
            self._clients[ws] = (symbol.strip().upper(), timeframe)

    def active_symbols(self) -> set[str]:
        """Return the distinct set of symbols currently viewed by at least one client."""
        return {sym for sym, _ in self._clients.values() if sym}

    def active_subscriptions_for_symbol(self, symbol: str) -> set[str]:
        """Return all timeframes currently open for a given symbol across clients."""
        sym = symbol.strip().upper()
        return {tf for s, tf in self._clients.values() if s == sym}

    # --- Message Delivery & Broadcasts ---
    async def send_personal(self, ws: WebSocket, payload: dict) -> None:
        """Send a JSON event to a single client, dropping it if the socket failed."""
        try:
            await ws.send_json(payload)
        except Exception:
            self.disconnect(ws)

    async def broadcast(self, payload: dict) -> None:
        """Broadcast global events (IB status, order updates, sync progress) to all clients."""
        stale: list[WebSocket] = []
        for ws in list(self._clients.keys()):
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect(ws)

    async def broadcast_to_symbol(self, symbol: str, payload: dict) -> None:
        """Push live quote ticks only to clients currently viewing the matching symbol."""
        sym = symbol.strip().upper()
        stale: list[WebSocket] = []
        for ws, (sub_sym, _) in list(self._clients.items()):
            if sub_sym != sym:
                continue
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect(ws)
