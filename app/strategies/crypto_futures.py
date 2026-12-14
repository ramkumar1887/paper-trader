from app import db
from app.config import settings
from app.feeds.deribit import get_cached_price, get_candles, get_ticker
from app.strategies.indicators import ema, rsi

STRATEGY_ID = "crypto_futures_btc"
STRATEGY_NAME = "BTC Perpetual EMA + RSI Momentum (3x)"
MARKET = "Crypto Futures (Deribit)"
STYLE = "Leveraged Perpetuals (3x Isolated)"
_last_signal_candle_ts = None


async def run() -> None:
    global _last_signal_candle_ts
    try:
        candles = await get_candles("BTC-PERPETUAL", resolution="15", lookback_bars=60)
        ws_price = get_cached_price("BTC-PERPETUAL")
        if ws_price is not None:
            last_price = ws_price
        else:
            ticker = await get_ticker("BTC-PERPETUAL")
            last_price = float(ticker.get("mark_price") or candles[-1]["close"])
    except Exception as exc:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="FEED_ERROR",
            capital_inr=settings.initial_capital_inr,
            note=f"Deribit feed error: {exc}",
        )
        return

    # Use only closed 15m candles for indicator signals to avoid mid-candle whipsaws
    closed_candles = candles[:-1] if len(candles) > 1 else []
    if len(closed_candles) < 30:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="WARMING_UP",
            capital_inr=settings.initial_capital_inr,
            last_price=last_price,
            note="Waiting for 30+ closed 15m candles.",
        )
        return

    closes = [c["close"] for c in closed_candles]
    ema9 = ema(closes, 9)
    ema21 = ema(closes, 21)
    rsi14 = rsi(closes, 14)
    closed_ts = closed_candles[-1]["ts"]
    is_new_closed_bar = _last_signal_candle_ts != closed_ts

    open_pos = db.get_open_position(STRATEGY_ID)
    if open_pos:
        entry = open_pos["entry_price"]
        side = open_pos["side"]
        lev = open_pos["leverage"]
        raw_ret = (last_price - entry) / entry if side == "LONG" else (entry - last_price) / entry
        lev_ret = raw_ret * lev
        pnl_inr = open_pos["margin_inr"] * lev_ret
        db.update_position_mtm(open_pos["id"], last_price, pnl_inr)

        exit_reason = None
        if side == "LONG" and last_price <= open_pos["stop_loss"]:
            exit_reason = "STOP_LOSS"
        elif side == "LONG" and last_price >= open_pos["take_profit"]:
            exit_reason = "TAKE_PROFIT"
        elif side == "SHORT" and last_price >= open_pos["stop_loss"]:
            exit_reason = "STOP_LOSS"
        elif side == "SHORT" and last_price <= open_pos["take_profit"]:
            exit_reason = "TAKE_PROFIT"
        elif is_new_closed_bar and side == "LONG" and ema9[-1] < ema21[-1]:
            exit_reason = "EMA_CROSS_EXIT"
        elif is_new_closed_bar and side == "SHORT" and ema9[-1] > ema21[-1]:
            exit_reason = "EMA_CROSS_EXIT"

        _last_signal_candle_ts = closed_ts

        if exit_reason:
            db.close_position(
                open_pos["id"],
                STRATEGY_ID,
                exit_price=last_price,
                pnl_inr=pnl_inr,
                pnl_pct=lev_ret * 100.0,
                exit_reason=exit_reason,
            )
            signal = f"CLOSED_{side} ({exit_reason})"
            unrealized = 0.0
        else:
            signal = f"HOLD_{side} ({lev_ret*100:+.2f}%)"
            unrealized = pnl_inr

        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="LIVE_PAPER",
            capital_inr=settings.initial_capital_inr,
            last_signal=signal,
            last_price=last_price,
            unrealized_pnl_inr=unrealized,
            note=f"EMA9={ema9[-1]:.1f} EMA21={ema21[-1]:.1f} RSI14={rsi14[-1]:.1f}",
        )
        return

    # Flat: only evaluate new entry on a newly closed 15m candle
    signal = "WAIT_15M_CLOSE"
    side = None
    if is_new_closed_bar:
        _last_signal_candle_ts = closed_ts
        if ema9[-1] > ema21[-1] and 45.0 <= rsi14[-1] <= 65.0:
            side = "LONG"
            sl = last_price * 0.985  # 1.5% spot move = 4.5% margin risk at 3x
            tp = last_price * 1.030  # 3.0% spot move = 9.0% margin target (1:2 RR)
            signal = "ENTER_LONG"
        elif ema9[-1] < ema21[-1] and 35.0 <= rsi14[-1] <= 55.0:
            side = "SHORT"
            sl = last_price * 1.015
            tp = last_price * 0.970
            signal = "ENTER_SHORT"
        else:
            signal = "WAIT"

    if side:
        margin_inr = settings.initial_capital_inr
        lev = settings.crypto_futures_leverage
        notional_usd = (margin_inr / settings.usd_inr_rate) * lev
        qty = notional_usd / last_price
        db.open_position(
            strategy_id=STRATEGY_ID,
            symbol="BTC-PERPETUAL",
            side=side,
            quantity=round(qty, 6),
            leverage=lev,
            entry_price=last_price,
            stop_loss=round(sl, 2),
            take_profit=round(tp, 2),
            margin_inr=margin_inr,
        )

    db.upsert_strategy_state(
        STRATEGY_ID,
        STRATEGY_NAME,
        MARKET,
        STYLE,
        status="LIVE_PAPER",
        capital_inr=settings.initial_capital_inr,
        last_signal=signal,
        last_price=last_price,
        unrealized_pnl_inr=0.0,
        note=f"EMA9={ema9[-1]:.1f} EMA21={ema21[-1]:.1f} RSI14={rsi14[-1]:.1f}",
    )
