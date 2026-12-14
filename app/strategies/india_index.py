from datetime import datetime, time as dtime, timedelta, timezone

from app import db
from app.config import settings
from app.feeds.india_broker import (
    is_india_broker_configured,
    upstox_find_atm_option,
    upstox_intraday_candles,
    upstox_ltp,
    upstox_resolve_nse_symbol,
)
from app.strategies.indicators import ema

STRATEGY_ID = "india_index_nifty"
STRATEGY_NAME = "Nifty 50 5m Closed-Candle ORB + EMA (Option Buy)"
MARKET = "Indian Index Options (NSE)"
STYLE = "Intraday Option Buying (Max 2/day)"
UNDERLYING_KEY = "NSE_INDEX|Nifty 50"
IST = timezone(timedelta(hours=5, minutes=30))
MAX_TRADES_PER_DAY = 2
_last_signal_bar_ts = None


async def run() -> None:
    global _last_signal_bar_ts
    if not is_india_broker_configured():
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="WAITING_FOR_BROKER_CREDS",
            capital_inr=settings.initial_capital_inr,
            last_signal="NEEDS_UPSTOX_TOKEN",
            note="Set UPSTOX_ACCESS_TOKEN in Railway/env to stream live NSE Nifty 50 options.",
        )
        return

    now_ist = datetime.now(IST)
    in_session = (
        now_ist.weekday() < 5
        and dtime(9, 15) <= now_ist.time() <= dtime(15, 25)
    )

    try:
        spot = await upstox_ltp(UNDERLYING_KEY)
        candles_5m = await upstox_intraday_candles(UNDERLYING_KEY, interval="5minute") if in_session else []
    except Exception as exc:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="FEED_ERROR",
            capital_inr=settings.initial_capital_inr,
            note=f"Upstox NSE feed error: {exc}",
        )
        return

    open_pos = db.get_open_position(STRATEGY_ID)
    if open_pos:
        if not open_pos.get("display_symbol") or open_pos.get("display_symbol") == open_pos["symbol"]:
            try:
                resolved = await upstox_resolve_nse_symbol(open_pos["symbol"])
                if resolved:
                    db.set_position_display_symbol(open_pos["id"], resolved)
            except Exception:
                pass
        try:
            opt_ltp = await upstox_ltp(open_pos["symbol"]) or open_pos["current_price"]
        except Exception:
            opt_ltp = open_pos["current_price"]

        entry = open_pos["entry_price"]
        ret_pct = (opt_ltp - entry) / entry if entry > 0 else 0.0
        pnl_inr = open_pos["margin_inr"] * ret_pct
        db.update_position_mtm(open_pos["id"], opt_ltp, pnl_inr)

        exit_reason = None
        if opt_ltp <= open_pos["stop_loss"]:
            exit_reason = "STOP_LOSS_25PCT"
        elif opt_ltp >= open_pos["take_profit"]:
            exit_reason = "TAKE_PROFIT_50PCT"
        elif now_ist.time() >= dtime(15, 15):
            exit_reason = "EOD_SQUAREOFF"

        if exit_reason:
            db.close_position(
                open_pos["id"],
                STRATEGY_ID,
                exit_price=opt_ltp,
                pnl_inr=pnl_inr,
                pnl_pct=ret_pct * 100.0,
                exit_reason=exit_reason,
            )
            signal = f"CLOSED ({exit_reason})"
            unrealized = 0.0
        else:
            signal = f"HOLD ({ret_pct*100:+.1f}%)"
            unrealized = pnl_inr

        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="LIVE_PAPER",
            capital_inr=settings.initial_capital_inr,
            last_signal=signal,
            last_price=spot,
            unrealized_pnl_inr=unrealized,
            note=f"Opt LTP=₹{opt_ltp:.2f}",
        )
        return

    if not in_session:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="MARKET_CLOSED",
            capital_inr=settings.initial_capital_inr,
            last_signal="NSE_CLOSED",
            last_price=spot,
            unrealized_pnl_inr=0.0,
            note="Upstox connected. NSE opens Mon-Fri 09:15 IST.",
        )
        return

    # Use closed 5m candles; first 3 bars (09:15, 09:20, 09:25) define 15m ORB
    closed_5m = candles_5m[:-1] if len(candles_5m) > 1 else []
    if len(closed_5m) < 4 or spot is None or now_ist.time() < dtime(9, 30):
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="LIVE_PAPER",
            capital_inr=settings.initial_capital_inr,
            last_signal="BUILDING_ORB_RANGE",
            last_price=spot,
            note="Waiting for 09:15-09:30 IST Opening Range + first 5m close.",
        )
        return

    orb_high = max(b["high"] for b in closed_5m[:3])
    orb_low = min(b["low"] for b in closed_5m[:3])
    closes = [c["close"] for c in closed_5m]
    ema9 = ema(closes, min(9, len(closes)))[-1]

    ist_midnight_utc = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    trades_today = db.count_trades_since(STRATEGY_ID, ist_midnight_utc)

    latest_bar = closed_5m[-1]
    is_new_closed_5m = _last_signal_bar_ts != latest_bar["ts"]
    opt_side = None
    signal = f"DAILY_CAP_{MAX_TRADES_PER_DAY}" if trades_today >= MAX_TRADES_PER_DAY else "WAIT_5M_CLOSE"

    if trades_today < MAX_TRADES_PER_DAY and is_new_closed_5m and now_ist.time() < dtime(14, 45):
        _last_signal_bar_ts = latest_bar["ts"]
        bar_close = latest_bar["close"]
        if bar_close > orb_high and bar_close > ema9:
            opt_side = "CE"
        elif bar_close < orb_low and bar_close < ema9:
            opt_side = "PE"
        else:
            signal = "WAIT_ORB_BREAKOUT"

    if opt_side:
        contract = await upstox_find_atm_option(UNDERLYING_KEY, spot, opt_side)
        if contract:
            ltp = contract["ltp"]
            qty = max(1.0, round(settings.initial_capital_inr / ltp, 2))
            db.open_position(
                strategy_id=STRATEGY_ID,
                symbol=contract["instrument_key"],
                display_symbol=contract["display_symbol"],
                side=f"BUY_{opt_side}",
                quantity=qty,
                leverage=1.0,
                entry_price=ltp,
                stop_loss=round(ltp * 0.75, 2),
                take_profit=round(ltp * 1.50, 2),
                margin_inr=settings.initial_capital_inr,
            )
            signal = f"BUY_{opt_side} {int(contract['strike'])}"

    db.upsert_strategy_state(
        STRATEGY_ID,
        STRATEGY_NAME,
        MARKET,
        STYLE,
        status="LIVE_PAPER",
        capital_inr=settings.initial_capital_inr,
        last_signal=signal,
        last_price=spot,
        unrealized_pnl_inr=0.0,
        note=f"ORB=[{orb_low:.1f}, {orb_high:.1f}] EMA9={ema9:.1f} ({trades_today}/{MAX_TRADES_PER_DAY} today)",
    )
