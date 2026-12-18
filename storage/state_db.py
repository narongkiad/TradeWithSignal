from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class OrderRecord:
    ticket: int
    symbol: str
    side: str
    volume: float
    entry_price: float
    sl: float
    tp: float
    telegram_message_id: int | None
    is_dry_run: bool
    created_at: str


class StateDB:
    """SQLite persistence for MT5 tickets, Telegram message mappings, and cooldowns."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    ticket INTEGER PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    volume REAL NOT NULL,
                    entry_price REAL NOT NULL,
                    sl REAL NOT NULL DEFAULT 0.0,
                    tp REAL NOT NULL DEFAULT 0.0,
                    telegram_message_id INTEGER UNIQUE,
                    raw_signal TEXT,
                    is_dry_run INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_orders_tg_msg
                    ON orders(telegram_message_id);

                CREATE TABLE IF NOT EXISTS cooldowns (
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    last_triggered_at REAL NOT NULL,
                    PRIMARY KEY (symbol, side)
                );
                """
            )

    def save_order(
        self,
        ticket: int,
        symbol: str,
        side: str,
        volume: float,
        entry_price: float,
        sl: float = 0.0,
        tp: float = 0.0,
        telegram_message_id: int | None = None,
        raw_signal: str = "",
        is_dry_run: bool = False,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO orders (
                    ticket, symbol, side, volume, entry_price,
                    sl, tp, telegram_message_id, raw_signal, is_dry_run, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket,
                    symbol,
                    side.upper(),
                    volume,
                    entry_price,
                    sl,
                    tp,
                    telegram_message_id,
                    raw_signal,
                    1 if is_dry_run else 0,
                    now_iso,
                ),
            )

    def link_telegram_message(self, ticket: int, telegram_message_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE orders SET telegram_message_id = ? WHERE ticket = ?",
                (telegram_message_id, ticket),
            )

    def update_order_sltp(self, ticket: int, sl: float, tp: float) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE orders SET sl = ?, tp = ? WHERE ticket = ?",
                (sl, tp, ticket),
            )

    def get_order_by_telegram_msg(self, telegram_message_id: int) -> OrderRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE telegram_message_id = ?",
                (telegram_message_id,),
            ).fetchone()
        return self._row_to_order(row) if row else None

    def get_order_by_ticket(self, ticket: int) -> OrderRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE ticket = ?",
                (ticket,),
            ).fetchone()
        return self._row_to_order(row) if row else None

    def list_recent_orders(self, limit: int = 20) -> list[OrderRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._row_to_order(r) for r in rows]

    def is_in_cooldown(self, symbol: str, side: str, cooldown_seconds: int) -> tuple[bool, float]:
        if cooldown_seconds <= 0:
            return False, 0.0
        with self._connect() as conn:
            row = conn.execute(
                "SELECT last_triggered_at FROM cooldowns WHERE symbol = ? AND side = ?",
                (symbol.upper(), side.upper()),
            ).fetchone()
        if not row:
            return False, 0.0
        elapsed = time.time() - float(row["last_triggered_at"])
        remaining = cooldown_seconds - elapsed
        if remaining > 0:
            return True, remaining
        return False, 0.0

    def record_cooldown(self, symbol: str, side: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO cooldowns (symbol, side, last_triggered_at)
                VALUES (?, ?, ?)
                """,
                (symbol.upper(), side.upper(), time.time()),
            )

    @staticmethod
    def _row_to_order(row: sqlite3.Row) -> OrderRecord:
        return OrderRecord(
            ticket=int(row["ticket"]),
            symbol=str(row["symbol"]),
            side=str(row["side"]),
            volume=float(row["volume"]),
            entry_price=float(row["entry_price"]),
            sl=float(row["sl"]),
            tp=float(row["tp"]),
            telegram_message_id=(
                int(row["telegram_message_id"])
                if row["telegram_message_id"] is not None
                else None
            ),
            is_dry_run=bool(row["is_dry_run"]),
            created_at=str(row["created_at"]),
        )

