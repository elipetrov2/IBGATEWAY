"""SQLite persistence layer for OHLCV candles, screened stocks, and order history."""

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.models import Candle, OrderRecord, ScreenerItem


# --- SQLite Repository ---
class Database:
    """Thread-safe SQLite repository with Write-Ahead Logging (WAL) enabled."""

    # --- Initialization & Connection Management ---
    def __init__(self, db_path: Path) -> None:
        """Store database path, ensure parent folder exists, and guard access with a mutex."""
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Acquire thread lock, open SQLite connection with WAL pragmas, and commit/rollback cleanly."""
        with self._lock:
            conn = sqlite3.connect(self.db_path, timeout=30.0)
            conn.row_factory = sqlite3.Row
            try:
                # WAL mode allows concurrent reads while background history sync writes occur.
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # --- Schema Bootstrap ---
    def init_schema(self) -> None:
        """Create candles, screened_stocks, and orders tables plus lookup indexes if missing."""
        with self._connect() as conn:
            # Multi-timeframe OHLCV table keyed by (symbol, timeframe, ts) to prevent duplicates.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS candles (
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    ts INTEGER NOT NULL,
                    open REAL NOT NULL,
                    high REAL NOT NULL,
                    low REAL NOT NULL,
                    close REAL NOT NULL,
                    volume REAL NOT NULL,
                    PRIMARY KEY (symbol, timeframe, ts)
                );
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_candles_sym_tf_ts
                ON candles(symbol, timeframe, ts);
                """
            )

            # Latest market-cap screener snapshot persisted for instant UI loads and offline fallback.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS screened_stocks (
                    symbol TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    market_cap REAL,
                    price REAL,
                    change_pct REAL,
                    volume INTEGER,
                    exchange TEXT,
                    updated_at INTEGER NOT NULL
                );
                """
            )

            # Audit log of all limit orders sent through IB Gateway and their live fill updates.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ib_order_id INTEGER,
                    perm_id INTEGER,
                    account TEXT,
                    symbol TEXT NOT NULL,
                    action TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    limit_price REAL NOT NULL,
                    tif TEXT NOT NULL,
                    outside_rth INTEGER NOT NULL,
                    overnight INTEGER NOT NULL,
                    exchange TEXT NOT NULL,
                    status TEXT NOT NULL,
                    filled REAL DEFAULT 0,
                    avg_fill_price REAL DEFAULT 0,
                    message TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                """
            )

    # --- Candle History CRUD & Stats ---
    def upsert_candles(self, symbol: str, timeframe: str, candles: list[Candle]) -> int:
        """Insert or update OHLCV bars for (symbol, timeframe, ts) without creating duplicates."""
        if not candles:
            return 0
        sym = symbol.strip().upper()
        rows = [
            (sym, timeframe, c.time, c.open, c.high, c.low, c.close, c.volume)
            for c in candles
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO candles (symbol, timeframe, ts, open, high, low, close, volume)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, timeframe, ts) DO UPDATE SET
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    close = excluded.close,
                    volume = excluded.volume;
                """,
                rows,
            )
        return len(rows)

    def get_candles(
        self, symbol: str, timeframe: str, since_ts: int | None = None
    ) -> list[Candle]:
        """Return stored candles sorted strictly ascending by timestamp (required by Lightweight Charts)."""
        sym = symbol.strip().upper()
        with self._connect() as conn:
            if since_ts is not None:
                cur = conn.execute(
                    """
                    SELECT ts, open, high, low, close, volume
                    FROM candles
                    WHERE symbol = ? AND timeframe = ? AND ts >= ?
                    ORDER BY ts ASC;
                    """,
                    (sym, timeframe, since_ts),
                )
            else:
                cur = conn.execute(
                    """
                    SELECT ts, open, high, low, close, volume
                    FROM candles
                    WHERE symbol = ? AND timeframe = ?
                    ORDER BY ts ASC;
                    """,
                    (sym, timeframe),
                )
            rows = cur.fetchall()
        return [
            Candle(
                time=int(r["ts"]),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r["volume"]),
            )
            for r in rows
        ]

    def get_latest_candle_ts(self, symbol: str, timeframe: str) -> int | None:
        """Return latest stored Unix timestamp for a symbol/timeframe pair, or None if empty."""
        sym = symbol.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT MAX(ts) AS max_ts
                FROM candles
                WHERE symbol = ? AND timeframe = ?;
                """,
                (sym, timeframe),
            ).fetchone()
        if row and row["max_ts"] is not None:
            return int(row["max_ts"])
        return None

    def get_candle_count(self, symbol: str, timeframe: str) -> int:
        """Return total stored bars for a specific symbol and timeframe."""
        sym = symbol.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM candles WHERE symbol = ? AND timeframe = ?;",
                (sym, timeframe),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_candle_stats(self) -> dict:
        """Aggregate global candle counts and distinct symbol counts for the header status pill."""
        with self._connect() as conn:
            total_row = conn.execute(
                "SELECT COUNT(*) AS total, COUNT(DISTINCT symbol) AS symbols FROM candles;"
            ).fetchone()
            tf_rows = conn.execute(
                "SELECT timeframe, COUNT(*) AS cnt FROM candles GROUP BY timeframe;"
            ).fetchall()
        return {
            "total_candles": int(total_row["total"]) if total_row else 0,
            "distinct_symbols": int(total_row["symbols"]) if total_row else 0,
            "by_timeframe": {r["timeframe"]: int(r["cnt"]) for r in tf_rows},
        }

    # --- Screener Snapshot Persistence ---
    def save_screened_stocks(self, items: list[ScreenerItem]) -> None:
        """Atomically replace the cached screener table with a fresh market-cap snapshot."""
        with self._connect() as conn:
            conn.execute("DELETE FROM screened_stocks;")
            conn.executemany(
                """
                INSERT INTO screened_stocks (
                    symbol, name, market_cap, price, change_pct, volume, exchange, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        item.symbol.strip().upper(),
                        item.name,
                        item.market_cap,
                        item.price,
                        item.change_pct,
                        item.volume,
                        item.exchange,
                        item.updated_at,
                    )
                    for item in items
                ],
            )

    def get_screened_stocks(self, limit: int = 50) -> list[ScreenerItem]:
        """Load persisted screened equities ordered by market capitalization descending."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT symbol, name, market_cap, price, change_pct, volume, exchange, updated_at
                FROM screened_stocks
                ORDER BY COALESCE(market_cap, 0) DESC, symbol ASC
                LIMIT ?;
                """,
                (limit,),
            ).fetchall()
        return [
            ScreenerItem(
                symbol=r["symbol"],
                name=r["name"],
                market_cap=r["market_cap"],
                price=r["price"],
                change_pct=r["change_pct"],
                volume=r["volume"],
                exchange=r["exchange"],
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]

    # --- Order Audit Log ---
    def insert_order(self, record: OrderRecord) -> int:
        """Persist a newly placed IBKR limit order and return its SQLite primary key."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO orders (
                    ib_order_id, perm_id, account, symbol, action, quantity,
                    limit_price, tif, outside_rth, overnight, exchange, status,
                    filled, avg_fill_price, message, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.ib_order_id,
                    record.perm_id,
                    record.account,
                    record.symbol.strip().upper(),
                    record.action,
                    record.quantity,
                    record.limit_price,
                    record.tif,
                    int(record.outside_rth),
                    int(record.overnight),
                    record.exchange,
                    record.status,
                    record.filled,
                    record.avg_fill_price,
                    record.message,
                    record.created_at,
                    record.updated_at,
                ),
            )
            return int(cur.lastrowid)

    def update_order_by_ib_id(
        self,
        ib_order_id: int,
        status: str,
        filled: float,
        avg_fill_price: float,
        perm_id: int | None = None,
        message: str | None = None,
    ) -> None:
        """Update status and fill metrics on the most recent order matching ib_order_id."""
        now_ts = int(time.time())
        with self._connect() as conn:
            # Targets only the latest row for ib_order_id since IBKR resets orderIds per session.
            conn.execute(
                """
                UPDATE orders
                SET status = ?,
                    filled = ?,
                    avg_fill_price = ?,
                    perm_id = COALESCE(?, perm_id),
                    message = COALESCE(?, message),
                    updated_at = ?
                WHERE id = (
                    SELECT id FROM orders
                    WHERE ib_order_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                );
                """,
                (status, filled, avg_fill_price, perm_id, message, now_ts, ib_order_id),
            )

    def get_orders(self, limit: int = 100) -> list[OrderRecord]:
        """Return persisted order history sorted newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, ib_order_id, perm_id, account, symbol, action, quantity,
                       limit_price, tif, outside_rth, overnight, exchange, status,
                       filled, avg_fill_price, message, created_at, updated_at
                FROM orders
                ORDER BY created_at DESC, id DESC
                LIMIT ?;
                """,
                (limit,),
            ).fetchall()
        return [
            OrderRecord(
                id=int(r["id"]),
                ib_order_id=r["ib_order_id"],
                perm_id=r["perm_id"],
                account=r["account"],
                symbol=r["symbol"],
                action=r["action"],
                quantity=int(r["quantity"]),
                limit_price=float(r["limit_price"]),
                tif=r["tif"],
                outside_rth=bool(r["outside_rth"]),
                overnight=bool(r["overnight"]),
                exchange=r["exchange"],
                status=r["status"],
                filled=float(r["filled"] or 0.0),
                avg_fill_price=float(r["avg_fill_price"] or 0.0),
                message=r["message"],
                created_at=int(r["created_at"]),
                updated_at=int(r["updated_at"]),
            )
            for r in rows
        ]
