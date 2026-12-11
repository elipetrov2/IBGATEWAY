"""Unit tests for the SQLite persistence layer (candles, screener, orders)."""

from pathlib import Path
import time

from app.db.database import Database
from app.models import Candle, OrderRecord, ScreenerItem


# --- Candle Upsert, Deduplication & Ordering Tests ---
def test_candles_upsert_dedup_and_order(tmp_path: Path) -> None:
    # Arrange: initialize an isolated temporary SQLite database and out-of-order bars.
    db = Database(tmp_path / "test.db")
    db.init_schema()

    bars = [
        Candle(time=1700000600, open=101, high=103, low=100, close=102, volume=500),
        Candle(time=1700000300, open=100, high=102, low=99, close=101, volume=400),
    ]
    assert db.upsert_candles("nvda", "5m", bars) == 2

    # Act: upsert an updated candle for an existing timestamp (tests ON CONFLICT update).
    updated = [
        Candle(time=1700000600, open=101, high=105, low=100, close=104, volume=900),
    ]
    db.upsert_candles("NVDA", "5m", updated)

    # Assert: returned bars are ascending, deduplicated, and reflect the latest values.
    result = db.get_candles("NVDA", "5m")
    assert [c.time for c in result] == [1700000300, 1700000600]
    assert result[1].close == 104
    assert result[1].volume == 900
    assert db.get_latest_candle_ts("NVDA", "5m") == 1700000600
    assert db.get_candle_count("NVDA", "5m") == 2


# --- Screener Persistence & Descending Sort Tests ---
def test_screener_save_and_sort_descending(tmp_path: Path) -> None:
    # Arrange: store unsorted equities with distinct market caps.
    db = Database(tmp_path / "test.db")
    db.init_schema()
    now = int(time.time())

    items = [
        ScreenerItem(symbol="SMALL", name="Small Co", market_cap=10e9, price=50.0, updated_at=now),
        ScreenerItem(symbol="MEGA", name="Mega Co", market_cap=3000e9, price=200.0, updated_at=now),
        ScreenerItem(symbol="MID", name="Mid Co", market_cap=500e9, price=120.0, updated_at=now),
    ]
    db.save_screened_stocks(items)

    # Assert: query returns equities ordered by market_cap descending.
    loaded = db.get_screened_stocks(limit=10)
    assert [x.symbol for x in loaded] == ["MEGA", "MID", "SMALL"]


# --- Order Audit Log Insert & Fill Update Tests ---
def test_orders_insert_and_update(tmp_path: Path) -> None:
    # Arrange: insert a submitted paper order.
    db = Database(tmp_path / "test.db")
    db.init_schema()
    now = int(time.time())

    rec = OrderRecord(
        ib_order_id=42,
        account="DU123456",
        symbol="AAPL",
        action="BUY",
        quantity=5,
        limit_price=220.5,
        tif="DAY",
        outside_rth=True,
        overnight=False,
        exchange="SMART",
        status="Submitted",
        created_at=now,
        updated_at=now,
    )
    row_id = db.insert_order(rec)
    assert row_id > 0

    # Act: apply a simulated IBKR fill status event by ib_order_id.
    db.update_order_by_ib_id(
        ib_order_id=42,
        status="Filled",
        filled=5.0,
        avg_fill_price=220.45,
        perm_id=999,
    )

    # Assert: persisted row reflects filled status, quantity, average price, and perm_id.
    orders = db.get_orders()
    assert len(orders) == 1
    assert orders[0].status == "Filled"
    assert orders[0].filled == 5.0
    assert orders[0].avg_fill_price == 220.45
    assert orders[0].perm_id == 999
