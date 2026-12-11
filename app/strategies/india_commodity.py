from datetime import datetime, time as dtime, timedelta, timezone

from app import db
from app.config import settings
from app.feeds.india_broker import (
    is_india_broker_configured,
    upstox_find_mcx_atm_option,
    upstox_find_mcx_crude_mini,
    upstox_intraday_candles,
    upstox_ltp,
)
from app.strategies.indicators import ema

STRATEGY_ID = "india_commodity_mcx"
STRATEGY_NAME = "MCX Crude Oil Mini EMA + ATR (Option Buy)"
MARKET = "Indian Commodity Options (MCX)"
STYLE = "Evening Session Option Buying"
IST = timezone(timedelta(hours=5, minutes=30))


async def run() -> None:
    if not is_india_broker_configured():
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="WAITING_FOR_BROKER_CREDS",
            capital_inr=settings.initial_capital_inr,
            last_signal="NEEDS_UPSTOX_TOKEN",
            note="Set UPSTOX_ACCESS_TOKEN in Railway/env to stream live MCX Crude Oil Mini options.",
        )
        return

    now_ist = datetime.now(IST)
    in_mcx_hours = now_ist.weekday() < 5 and dtime(9, 0) <= now_ist.time() <= dtime(23, 30)
    in_entry_window = now_ist.weekday() < 5 and dtime(18, 0) <= now_ist.time() <= dtime(22, 30)

    try:
        fut = await upstox_find_mcx_crude_mini()
        if not fut:
            raise RuntimeError("No active CRUDEOILM futures contract found")
        fut_key = fut["instrument_key"]
        spot = await upstox_ltp(fut_key)
        candles = await upstox_intraday_candles(fut_key, interval="15minute") if in_mcx_hours else []
    except Exception as exc:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="FEED_ERROR",
            capital_inr=settings.initial_capital_inr,
            note=f"Upstox MCX feed error: {exc}",
        )
        return

    open_pos = db.get_open_position(STRATEGY_ID)
    if open_pos:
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
            exit_reason = "STOP_LOSS_30PCT"
        elif opt_ltp >= open_pos["take_profit"]:
            exit_reason = "TAKE_PROFIT_60PCT"
        elif now_ist.time() >= dtime(23, 15):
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
            note=f"{fut['trading_symbol']} | Opt LTP=₹{opt_ltp:.2f}",
        )
        return

    if not in_mcx_hours:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="MARKET_CLOSED",
            capital_inr=settings.initial_capital_inr,
            last_signal="MCX_CLOSED",
            last_price=spot,
            unrealized_pnl_inr=0.0,
            note=f"Upstox connected ({fut['trading_symbol']}). MCX active 09:00-23:30 IST.",
        )
        return

    closed_candles = candles[:-1] if len(candles) > 1 else []
    if len(closed_candles) < 22 or spot is None:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="LIVE_PAPER",
            capital_inr=settings.initial_capital_inr,
            last_signal="WARMING_UP",
            last_price=spot,
            note=f"{fut['trading_symbol']} | Waiting for 22+ closed 15m candles.",
        )
        return

    closes = [c["close"] for c in closed_candles]
    ema9 = ema(closes, 9)[-1]
    ema21 = ema(closes, 21)[-1]
    trs = [
        max(
            closed_candles[i]["high"] - closed_candles[i]["low"],
            abs(closed_candles[i]["high"] - closed_candles[i - 1]["close"]),
            abs(closed_candles[i]["low"] - closed_candles[i - 1]["close"]),
        )
        for i in range(max(1, len(closed_candles) - 14), len(closed_candles))
    ]
    atr14 = sum(trs) / len(trs) if trs else 0.0
    last_bar = closed_candles[-1]
    bar_range = last_bar["high"] - last_bar["low"]

    opt_side = None
    if in_entry_window and bar_range >= atr14:
        if ema9 > ema21 and last_bar["close"] > last_bar["open"]:
            opt_side = "CE"
        elif ema9 < ema21 and last_bar["close"] < last_bar["open"]:
            opt_side = "PE"

    signal = "WAIT_EVENING_SIGNAL" if in_entry_window else "OUTSIDE_EVENING_WINDOW"
    if opt_side:
        contract = await upstox_find_mcx_atm_option(spot, opt_side)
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
                stop_loss=round(ltp * 0.70, 2),
                take_profit=round(ltp * 1.60, 2),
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
        note=f"{fut['trading_symbol']} EMA9={ema9:.1f} EMA21={ema21:.1f} ATR={atr14:.1f}",
    )
