from datetime import datetime, timezone

from app import db
from app.config import settings
from app.feeds.deribit import (
    find_near_option,
    get_cached_price,
    get_candles,
    get_ticker,
    subscribe_instrument,
)
from app.strategies.indicators import bollinger_bands

STRATEGY_ID = "crypto_options_btc"
STRATEGY_NAME = "BTC Volatility Squeeze Breakout (Option Buy)"
MARKET = "Crypto Options (Deribit)"
STYLE = "Option Buying (Defined Risk)"
_last_signal_bar_ts = None


async def run() -> None:
    global _last_signal_bar_ts
    try:
        candles = await get_candles("BTC-PERPETUAL", resolution="60", lookback_bars=140)
        ws_spot = get_cached_price("BTC-PERPETUAL")
        if ws_spot is not None:
            spot_price = ws_spot
        else:
            spot_ticker = await get_ticker("BTC-PERPETUAL")
            spot_price = float(spot_ticker.get("mark_price") or candles[-1]["close"])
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

    if len(candles) < 40:
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="WARMING_UP",
            capital_inr=settings.initial_capital_inr,
            last_price=spot_price,
            note="Waiting for 40+ 1h candles.",
        )
        return

    open_pos = db.get_open_position(STRATEGY_ID)
    if open_pos:
        subscribe_instrument(open_pos["symbol"])
        ws_opt_btc = get_cached_price(open_pos["symbol"])
        if ws_opt_btc is not None:
            current_opt_usd = ws_opt_btc * spot_price
        else:
            try:
                opt_ticker = await get_ticker(open_pos["symbol"])
                mark_btc = float(opt_ticker.get("mark_price") or 0.0)
                current_opt_usd = mark_btc * spot_price
            except Exception:
                current_opt_usd = open_pos["current_price"]

        entry = open_pos["entry_price"]
        ret_pct = (current_opt_usd - entry) / entry if entry > 0 else 0.0
        pnl_inr = open_pos["margin_inr"] * ret_pct
        db.update_position_mtm(open_pos["id"], current_opt_usd, pnl_inr)

        opened_dt = datetime.fromisoformat(open_pos["opened_at"])
        hours_open = (datetime.now(timezone.utc) - opened_dt).total_seconds() / 3600.0

        exit_reason = None
        if current_opt_usd <= open_pos["stop_loss"]:
            exit_reason = "STOP_LOSS_40PCT"
        elif current_opt_usd >= open_pos["take_profit"]:
            exit_reason = "TAKE_PROFIT_80PCT"
        elif hours_open >= 48.0:
            exit_reason = "TIME_STOP_48H"

        if exit_reason:
            db.close_position(
                open_pos["id"],
                STRATEGY_ID,
                exit_price=current_opt_usd,
                pnl_inr=pnl_inr,
                pnl_pct=ret_pct * 100.0,
                exit_reason=exit_reason,
            )
            signal = f"CLOSED ({exit_reason})"
            unrealized = 0.0
        else:
            signal = f"HOLD_{open_pos['symbol']} ({ret_pct*100:+.1f}%)"
            unrealized = pnl_inr

        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="LIVE_PAPER",
            capital_inr=settings.initial_capital_inr,
            last_signal=signal,
            last_price=spot_price,
            unrealized_pnl_inr=unrealized,
            note=f"Open {hours_open:.1f}h | Opt=${current_opt_usd:.2f}",
        )
        return

    closed_candles = candles[:-1] if len(candles) > 1 else []
    closes = [c["close"] for c in closed_candles]
    if len(closes) < 120:
        return
    _, upper, lower, bb_width = bollinger_bands(closes, period=20, num_std=2.0)

    win_cur = bb_width[-100:]
    win_prev = bb_width[-101:-1]
    pct_cur = sum(1 for x in win_cur if x <= bb_width[-1]) / len(win_cur) * 100.0
    pct_prev = sum(1 for x in win_prev if x <= bb_width[-2]) / len(win_prev) * 100.0
    in_squeeze = (pct_cur <= 25.0) or (pct_prev <= 25.0)

    cross_up = closes[-2] <= upper[-2] and closes[-1] > upper[-1]
    cross_dn = closes[-2] >= lower[-2] and closes[-1] < lower[-1]

    latest_ts = closed_candles[-1]["ts"]
    is_new_closed_1h = _last_signal_bar_ts != latest_ts
    opt_type = None
    signal = "WAIT_SQUEEZE"
    if is_new_closed_1h:
        _last_signal_bar_ts = latest_ts
        if in_squeeze and cross_up:
            opt_type = "call"
        elif in_squeeze and cross_dn:
            opt_type = "put"
    if opt_type:
        contract = await find_near_option("BTC", option_type=opt_type, spot_price=spot_price)
        if contract:
            entry_usd = contract["mark_price_usd"]
            budget_usd = settings.initial_capital_inr / settings.usd_inr_rate
            qty = budget_usd / entry_usd
            db.open_position(
                strategy_id=STRATEGY_ID,
                symbol=contract["instrument_name"],
                side=f"BUY_{opt_type.upper()}",
                quantity=round(qty, 4),
                leverage=1.0,
                entry_price=round(entry_usd, 2),
                stop_loss=round(entry_usd * 0.60, 2),
                take_profit=round(entry_usd * 1.80, 2),
                margin_inr=settings.initial_capital_inr,
            )
            signal = f"BUY_{opt_type.upper()} {contract['instrument_name']}"

    db.upsert_strategy_state(
        STRATEGY_ID,
        STRATEGY_NAME,
        MARKET,
        STYLE,
        status="LIVE_PAPER",
        capital_inr=settings.initial_capital_inr,
        last_signal=signal,
        last_price=spot_price,
        unrealized_pnl_inr=0.0,
        note=f"BBW={bb_width[-1]:.2f}% PctRank={pct_cur:.0f}% (<=25%)",
    )
