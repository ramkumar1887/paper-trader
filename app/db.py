import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.config import settings

USE_POSTGRES = settings.database_url.startswith("postgres")
if USE_POSTGRES:
    import psycopg
    from psycopg.rows import dict_row


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def calculate_side_fee_inr(strategy_id: str, margin_inr: float, leverage: float = 1.0) -> float:
    """Estimate realistic single-side (entry or exit) broker/exchange commission in INR."""
    if strategy_id.startswith("crypto_futures"):
        # Deribit taker fee: 0.05% of notional
        return round(margin_inr * leverage * 0.0005, 2)
    if strategy_id.startswith("crypto_options"):
        # Deribit options taker fee: ~1.5% of premium (capped at 12.5% of premium)
        return round(min(margin_inr * 0.125, margin_inr * 0.015), 2)
    # Indian NSE / MCX (Upstox): Rs 20 flat brokerage + ~0.06% STT/exchange/GST per side
    return round(20.0 + margin_inr * 0.0006, 2)


def _ph() -> str:
    return "%s" if USE_POSTGRES else "?"


@contextmanager
def get_conn():
    if USE_POSTGRES:
        conn = psycopg.connect(settings.database_url, row_factory=dict_row)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()
    else:
        conn = sqlite3.connect(settings.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init_db() -> None:
    id_col = "SERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS strategy_state (
                strategy_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                market TEXT NOT NULL,
                style TEXT NOT NULL,
                status TEXT NOT NULL,
                last_run_at TEXT,
                last_signal TEXT,
                last_price DOUBLE PRECISION,
                capital_inr DOUBLE PRECISION NOT NULL,
                realized_pnl_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                unrealized_pnl_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                note TEXT
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS positions (
                id {id_col},
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                display_symbol TEXT,
                side TEXT NOT NULL,
                quantity DOUBLE PRECISION NOT NULL,
                leverage DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                entry_price DOUBLE PRECISION NOT NULL,
                current_price DOUBLE PRECISION NOT NULL,
                stop_loss DOUBLE PRECISION NOT NULL,
                take_profit DOUBLE PRECISION NOT NULL,
                margin_inr DOUBLE PRECISION NOT NULL,
                commission_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                unrealized_pnl_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                opened_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN'
            )
            """
        )
        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS trades (
                id {id_col},
                strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                display_symbol TEXT,
                side TEXT NOT NULL,
                quantity DOUBLE PRECISION NOT NULL,
                leverage DOUBLE PRECISION NOT NULL DEFAULT 1.0,
                entry_price DOUBLE PRECISION NOT NULL,
                exit_price DOUBLE PRECISION NOT NULL,
                margin_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                commission_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0,
                pnl_inr DOUBLE PRECISION NOT NULL,
                pnl_pct DOUBLE PRECISION NOT NULL,
                exit_reason TEXT NOT NULL,
                opened_at TEXT NOT NULL,
                closed_at TEXT NOT NULL
            )
            """
        )
        # Lightweight column migrations for existing tables
        if USE_POSTGRES:
            cur.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS commission_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0")
            cur.execute("ALTER TABLE positions ADD COLUMN IF NOT EXISTS display_symbol TEXT")
            cur.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS margin_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0")
            cur.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS commission_inr DOUBLE PRECISION NOT NULL DEFAULT 0.0")
            cur.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS display_symbol TEXT")
        else:
            pos_cols = {r["name"] for r in cur.execute("PRAGMA table_info(positions)").fetchall()}
            if "commission_inr" not in pos_cols:
                cur.execute("ALTER TABLE positions ADD COLUMN commission_inr REAL NOT NULL DEFAULT 0.0")
            if "display_symbol" not in pos_cols:
                cur.execute("ALTER TABLE positions ADD COLUMN display_symbol TEXT")
            trade_cols = {r["name"] for r in cur.execute("PRAGMA table_info(trades)").fetchall()}
            if "margin_inr" not in trade_cols:
                cur.execute("ALTER TABLE trades ADD COLUMN margin_inr REAL NOT NULL DEFAULT 0.0")
            if "commission_inr" not in trade_cols:
                cur.execute("ALTER TABLE trades ADD COLUMN commission_inr REAL NOT NULL DEFAULT 0.0")
            if "display_symbol" not in trade_cols:
                cur.execute("ALTER TABLE trades ADD COLUMN display_symbol TEXT")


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
    p = _ph()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT strategy_id FROM strategy_state WHERE strategy_id = {p}", (strategy_id,))
        existing = cur.fetchone()
        if existing is None:
            cur.execute(
                f"""
                INSERT INTO strategy_state (
                    strategy_id, name, market, style, status, last_run_at,
                    last_signal, last_price, capital_inr, realized_pnl_inr,
                    unrealized_pnl_inr, note
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, 0.0, {p}, {p})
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
            cur.execute(
                f"""
                UPDATE strategy_state
                SET status = {p},
                    last_run_at = {p},
                    last_signal = COALESCE({p}, last_signal),
                    last_price = COALESCE({p}, last_price),
                    unrealized_pnl_inr = COALESCE({p}, unrealized_pnl_inr),
                    note = COALESCE({p}, note)
                WHERE strategy_id = {p}
                """,
                (status, now, last_signal, last_price, unrealized_pnl_inr, note, strategy_id),
            )


def get_open_position(strategy_id: str) -> Optional[Dict[str, Any]]:
    p = _ph()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"SELECT * FROM positions WHERE strategy_id = {p} AND status = 'OPEN' LIMIT 1",
            (strategy_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def count_trades_since(strategy_id: str, since_utc_iso: str) -> int:
    p = _ph()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"SELECT COUNT(*) AS cnt FROM trades WHERE strategy_id = {p} AND opened_at >= {p}",
            (strategy_id, since_utc_iso),
        )
        closed_cnt = int(cur.fetchone()["cnt"])
        cur.execute(
            f"SELECT COUNT(*) AS cnt FROM positions WHERE strategy_id = {p} AND status = 'OPEN' AND opened_at >= {p}",
            (strategy_id, since_utc_iso),
        )
        open_cnt = int(cur.fetchone()["cnt"])
        return closed_cnt + open_cnt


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
    display_symbol: Optional[str] = None,
) -> int:
    now = utc_now_iso()
    p = _ph()
    entry_fee = calculate_side_fee_inr(strategy_id, margin_inr, leverage)
    with get_conn() as conn:
        cur = conn.cursor()
        returning = " RETURNING id" if USE_POSTGRES else ""
        cur.execute(
            f"""
            INSERT INTO positions (
                strategy_id, symbol, display_symbol, side, quantity, leverage,
                entry_price, current_price, stop_loss, take_profit,
                margin_inr, commission_inr, unrealized_pnl_inr, opened_at, status
            ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, 0.0, {p}, 'OPEN'){returning}
            """,
            (
                strategy_id,
                symbol,
                display_symbol or symbol,
                side,
                quantity,
                leverage,
                entry_price,
                entry_price,
                stop_loss,
                take_profit,
                margin_inr,
                entry_fee,
                now,
            ),
        )
        if USE_POSTGRES:
            return int(cur.fetchone()["id"])
        return int(cur.lastrowid)


def set_position_display_symbol(position_id: int, display_symbol: str) -> None:
    p = _ph()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"UPDATE positions SET display_symbol = {p} WHERE id = {p}", (display_symbol, position_id))


def update_position_mtm(position_id: int, current_price: float, unrealized_pnl_inr: float) -> None:
    p = _ph()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            f"UPDATE positions SET current_price = {p}, unrealized_pnl_inr = {p} WHERE id = {p}",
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
    p = _ph()
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT * FROM positions WHERE id = {p}", (position_id,))
        pos = cur.fetchone()
        if not pos:
            return
        pos = dict(pos)
        margin_inr = float(pos["margin_inr"])
        leverage = float(pos["leverage"])
        entry_fee = float(pos.get("commission_inr") or 0.0)
        exit_fee = calculate_side_fee_inr(strategy_id, margin_inr, leverage)
        total_commission = round(entry_fee + exit_fee, 2)
        net_pnl_inr = round(pnl_inr - total_commission, 2)
        net_pnl_pct = round((net_pnl_inr / margin_inr) * 100.0, 2) if margin_inr > 0 else pnl_pct

        cur.execute(
            f"UPDATE positions SET status = 'CLOSED', current_price = {p} WHERE id = {p}",
            (exit_price, position_id),
        )
        cur.execute(
            f"""
            INSERT INTO trades (
                strategy_id, symbol, display_symbol, side, quantity, leverage,
                entry_price, exit_price, margin_inr, commission_inr,
                pnl_inr, pnl_pct, exit_reason, opened_at, closed_at
            ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})
            """,
            (
                strategy_id,
                pos["symbol"],
                pos.get("display_symbol") or pos["symbol"],
                pos["side"],
                pos["quantity"],
                leverage,
                pos["entry_price"],
                exit_price,
                margin_inr,
                total_commission,
                net_pnl_inr,
                net_pnl_pct,
                exit_reason,
                pos["opened_at"],
                now,
            ),
        )
        cur.execute(
            f"""
            UPDATE strategy_state
            SET capital_inr = capital_inr + {p},
                realized_pnl_inr = realized_pnl_inr + {p},
                unrealized_pnl_inr = 0.0
            WHERE strategy_id = {p}
            """,
            (net_pnl_inr, net_pnl_inr, strategy_id),
        )


def fetch_dashboard_snapshot() -> Dict[str, Any]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM strategy_state ORDER BY strategy_id")
        strategies = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT * FROM positions WHERE status = 'OPEN' ORDER BY opened_at DESC")
        open_positions = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT * FROM trades ORDER BY closed_at DESC LIMIT 100")
        recent_trades = [dict(r) for r in cur.fetchall()]
    return {
        "strategies": strategies,
        "open_positions": open_positions,
        "recent_trades": recent_trades,
        "storage_backend": "postgresql" if USE_POSTGRES else "sqlite",
        "server_time_utc": utc_now_iso(),
    }
