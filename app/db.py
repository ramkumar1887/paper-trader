import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.config import settings


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS strategy_state (
                strategy_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                market TEXT NOT NULL,
                style TEXT NOT NULL,
                status TEXT NOT NULL,
                last_run_at TEXT,
                last_signal TEXT,
                last_price REAL,
                capital_inr REAL NOT NULL,
                realized_pnl_inr REAL NOT NULL DEFAULT 0.0,
                unrealized_pnl_inr REAL NOT NULL DEFAULT 0.0,
                note TEXT
            );

            CREATE TABLE IF NOT EXISTS positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                leverage REAL NOT NULL DEFAULT 1.0,
                entry_price REAL NOT NULL,
                current_price REAL NOT NULL,
                stop_loss REAL NOT NULL,
                take_profit REAL NOT NULL,
                margin_inr REAL NOT NULL,
                unrealized_pnl_inr REAL NOT NULL DEFAULT 0.0,
                opened_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                FOREIGN KEY(strategy_id) REFERENCES strategy_state(strategy_id)
            );

            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                leverage REAL NOT NULL DEFAULT 1.0,
                entry_price REAL NOT NULL,
                exit_price REAL NOT NULL,
                pnl_inr REAL NOT NULL,
                pnl_pct REAL NOT NULL,
                exit_reason TEXT NOT NULL,
                opened_at TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                FOREIGN KEY(strategy_id) REFERENCES strategy_state(strategy_id)
            );
            """
        )


@contextmanager
def get_conn():
    conn = sqlite3.connect(settings.db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def upsert_strategy_state(
    strategy_id: str,
    name: str,
    market: str,
    style: str,
    status: str,
    capital_inr: float,
    last_signal: Optional[str] = None,
    last_price: Optional[float] = None,
    unrealized_pnl_inr: Optional[float] = None,
    note: Optional[str] = None,
) -> None:
    now = utc_now_iso()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT strategy_id, capital_inr, realized_pnl_inr FROM strategy_state WHERE strategy_id = ?",
            (strategy_id,),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO strategy_state (
                    strategy_id, name, market, style, status, last_run_at,
                    last_signal, last_price, capital_inr, realized_pnl_inr,
                    unrealized_pnl_inr, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?)
                """,
                (
                    strategy_id,
                    name,
                    market,
                    style,
                    status,
                    now,
                    last_signal,
                    last_price,
                    capital_inr,
                    unrealized_pnl_inr or 0.0,
                    note,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE strategy_state
                SET status = ?,
                    last_run_at = ?,
                    last_signal = COALESCE(?, last_signal),
                    last_price = COALESCE(?, last_price),
                    unrealized_pnl_inr = COALESCE(?, unrealized_pnl_inr),
                    note = COALESCE(?, note)
                WHERE strategy_id = ?
                """,
                (status, now, last_signal, last_price, unrealized_pnl_inr, note, strategy_id),
            )


def get_open_position(strategy_id: str) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM positions WHERE strategy_id = ? AND status = 'OPEN' LIMIT 1",
            (strategy_id,),
        ).fetchone()
        return dict(row) if row else None


def open_position(
    strategy_id: str,
    symbol: str,
    side: str,
    quantity: float,
    leverage: float,
    entry_price: float,
    stop_loss: float,
    take_profit: float,
    margin_inr: float,
) -> int:
    now = utc_now_iso()
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO positions (
                strategy_id, symbol, side, quantity, leverage,
                entry_price, current_price, stop_loss, take_profit,
                margin_inr, unrealized_pnl_inr, opened_at, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, 'OPEN')
            """,
            (
                strategy_id,
                symbol,
                side,
                quantity,
                leverage,
                entry_price,
                entry_price,
                stop_loss,
                take_profit,
                margin_inr,
                now,
            ),
        )
        return int(cur.lastrowid)


def update_position_mtm(position_id: int, current_price: float, unrealized_pnl_inr: float) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE positions SET current_price = ?, unrealized_pnl_inr = ? WHERE id = ?",
            (current_price, unrealized_pnl_inr, position_id),
        )


def close_position(
    position_id: int,
    strategy_id: str,
    exit_price: float,
    pnl_inr: float,
    pnl_pct: float,
    exit_reason: str,
) -> None:
    now = utc_now_iso()
    with get_conn() as conn:
        pos = conn.execute("SELECT * FROM positions WHERE id = ?", (position_id,)).fetchone()
        if not pos:
            return
        conn.execute("UPDATE positions SET status = 'CLOSED', current_price = ? WHERE id = ?", (exit_price, position_id))
        conn.execute(
            """
            INSERT INTO trades (
                strategy_id, symbol, side, quantity, leverage,
                entry_price, exit_price, pnl_inr, pnl_pct, exit_reason,
                opened_at, closed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                strategy_id,
                pos["symbol"],
                pos["side"],
                pos["quantity"],
                pos["leverage"],
                pos["entry_price"],
                exit_price,
                pnl_inr,
                pnl_pct,
                exit_reason,
                pos["opened_at"],
                now,
            ),
        )
        conn.execute(
            """
            UPDATE strategy_state
            SET capital_inr = capital_inr + ?,
                realized_pnl_inr = realized_pnl_inr + ?,
                unrealized_pnl_inr = 0.0
            WHERE strategy_id = ?
            """,
            (pnl_inr, pnl_inr, strategy_id),
        )


def fetch_dashboard_snapshot() -> Dict[str, Any]:
    with get_conn() as conn:
        strategies = [dict(r) for r in conn.execute("SELECT * FROM strategy_state ORDER BY strategy_id").fetchall()]
        open_positions = [
            dict(r)
            for r in conn.execute("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC").fetchall()
        ]
        recent_trades = [
            dict(r) for r in conn.execute("SELECT * FROM trades ORDER BY closed_at DESC LIMIT 100").fetchall()
        ]
    return {
        "strategies": strategies,
        "open_positions": open_positions,
        "recent_trades": recent_trades,
        "server_time_utc": utc_now_iso(),
    }
