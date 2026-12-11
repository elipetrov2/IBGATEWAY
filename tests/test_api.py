"""FastAPI endpoint integration tests using TestClient and injected test doubles."""

from pathlib import Path
from fastapi.testclient import TestClient

from app.broker.ibkr_client import IBKRClient
from app.config import Settings
from app.db.database import Database
from app.main import create_app
from tests.test_market_service import MockProvider


# --- TestClient Factory ---
def make_test_client(tmp_path: Path) -> TestClient:
    """Build an isolated FastAPI TestClient backed by a temp DB and mock market provider."""
    db = Database(tmp_path / "api.db")
    provider = MockProvider(fail=False)
    ibkr = IBKRClient(Settings(ib_host="127.0.0.1", ib_port=4002))
    app = create_app(
        db=db,
        provider=provider,
        ibkr=ibkr,
        connect_ib_on_startup=False,
        start_live_loop=False,
    )
    return TestClient(app)


# --- Health, Screener, Candles & Order Validation Tests ---
def test_health_screener_candles_and_disconnected_order(tmp_path: Path) -> None:
    with make_test_client(tmp_path) as client:
        # 1. Health endpoint reports configured port 4002.
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ibkr"]["port"] == 4002

        # 2. Screener endpoint returns stocks sorted by market cap descending.
        screener = client.get("/api/screener?refresh=true&limit=2")
        assert screener.status_code == 200
        symbols = [item["symbol"] for item in screener.json()]
        assert symbols == ["AAPL", "NVDA"]

        # 3. Candles endpoint returns OHLCV bars and persists them in SQLite.
        candles = client.get("/api/candles/NVDA?timeframe=5m&range=1D")
        assert candles.status_code == 200
        body = candles.json()
        assert body["symbol"] == "NVDA"
        assert len(body["candles"]) == 2
        assert body["stored_count"] == 2

        # 4. Submitting an order while IB Gateway is disconnected returns 503.
        order_resp = client.post(
            "/api/orders",
            json={
                "symbol": "NVDA",
                "action": "BUY",
                "limit_price": 135.0,
                "amount": 5,
                "amount_mode": "SHARES",
                "tif": "DAY",
                "outside_rth": True,
                "overnight": False,
            },
        )
        assert order_resp.status_code == 503

        # 5. Submitting an invalid negative limit price fails Pydantic validation with 422.
        bad_resp = client.post(
            "/api/orders",
            json={
                "symbol": "NVDA",
                "action": "BUY",
                "limit_price": -10,
                "amount": 5,
            },
        )
        assert bad_resp.status_code == 422
