# IBKR Paper Trading & Chart Terminal

A local FastAPI + WebSockets + TradingView Lightweight Charts terminal that:
- Connects directly to **IB Gateway** on `127.0.0.1:4002` (paper trading account `DU*`, no username/password stored or requested).
- Pulls stock quotes, multi-timeframe history (`5m`, `1h`, `1D`, `1W`), and screens US equities by **market capitalization descending** via Yahoo Finance (`yfinance`) — no paid IBKR market data subscription required.
- Persists timeframe OHLCV history, screener snapshots, and order audit logs locally in **SQLite** (`data/market_data.db`).
- Displays interactive candlestick + volume charts with **Buy / Sell Limit** order controls (`Limit Price`, `Shares / USD` amount, `Time in Force`, `Outside RTH`, and `Overnight`).

## Prerequisites

1. **IB Gateway** running locally and logged into your **Paper Trading** account.
2. In IB Gateway API settings (`Configure -> Settings -> API -> Settings`):
   - Enable ActiveX and Socket Clients
   - Socket port: `4002`
   - Trusted IP / localhost allowed (`127.0.0.1`)

## Quickstart

Activate the virtual environment and start the server:

```powershell
.\.venv\Scripts\Activate.ps1
python run.py
```

Open your browser to: `http://127.0.0.1:8000`

## Project Layout

- `app/config.py` — Settings (`.env` optional; defaults to `127.0.0.1:4002`, `DU*` paper guard)
- `app/models.py` — Shared Pydantic v2 schemas
- `app/db/database.py` — Thread-safe SQLite repository (`candles`, `screened_stocks`, `orders`)
- `app/data/yahoo_provider.py` — Yahoo Finance provider & market-cap screener
- `app/broker/ibkr_client.py` — Async `ib_async` IB Gateway client & order builder
- `app/services/market_service.py` — Caching, background history sync & WebSocket quote loop
- `app/main.py` — FastAPI REST & `/ws` endpoints
- `static/` — Lightweight Charts v4.2.3 frontend UI
- `pythonProject/` — Original starter script preserved for reference

## Running Tests

```powershell
.\.venv\Scripts\pytest.exe -v
```

Application Preview:
<img width="1366" height="768" alt="image" src="https://github.com/user-attachments/assets/e3c1026c-1c68-4e96-a651-e9ef37354dd7" />
