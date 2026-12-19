import json
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional
import httpx

from app import db
from app.config import settings
from app.feeds.deribit import (
    find_near_option,
    get_cached_price,
    get_candles,
    get_ticker,
    subscribe_instrument,
)
from app.feeds.india_broker import (
    is_india_broker_configured,
    upstox_find_atm_option,
    upstox_find_mcx_atm_option,
    upstox_find_mcx_crude_mini,
    upstox_intraday_candles,
    upstox_ltp,
)
from app.strategies.indicators import bollinger_bands, ema, rsi

IST = timezone(timedelta(hours=5, minutes=30))
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

AI_SPECS = {
    "ai_crypto_futures_btc": {
        "name": "AI Trader: BTC Perpetual (3x)",
        "market": "Crypto Futures (Deribit)",
        "style": "AI Structured Analyst (15m)",
    },
    "ai_crypto_options_btc": {
        "name": "AI Trader: BTC Options",
        "market": "Crypto Options (Deribit)",
        "style": "AI Structured Analyst (1h)",
    },
    "ai_india_index_nifty": {
        "name": "AI Trader: Nifty 50 Options",
        "market": "Indian Index Options (NSE)",
        "style": "AI Structured Analyst (5m)",
    },
    "ai_india_commodity_mcx": {
        "name": "AI Trader: MCX Crude Oil Mini",
        "market": "Indian Commodity Options (MCX)",
        "style": "AI Structured Analyst (15m)",
    },
}

_last_bar_seen: Dict[str, Any] = {}
_resolved_gemini_model: Optional[str] = None


async def _pick_gemini_model(client: httpx.AsyncClient) -> str:
    global _resolved_gemini_model
    if _resolved_gemini_model:
        return _resolved_gemini_model
    resp = await client.get(
        "https://generativelanguage.googleapis.com/v1beta/models",
        headers={"x-goog-api-key": settings.gemini_api_key},
    )
    resp.raise_for_status()
    models = resp.json().get("models", [])
    bad_tags = ("tts", "audio", "image", "vision", "embedding", "live", "native", "robotics", "computer")
    flash_candidates = [
        m["name"].replace("models/", "")
        for m in models
        if "generateContent" in m.get("supportedGenerationMethods", [])
        and "flash" in m.get("name", "").lower()
        and "lite" not in m.get("name", "").lower()
        and not any(tag in m.get("name", "").lower() for tag in bad_tags)
    ]
    if not flash_candidates:
        flash_candidates = [
            m["name"].replace("models/", "")
            for m in models
            if "generateContent" in m.get("supportedGenerationMethods", [])
            and "gemini" in m.get("name", "").lower()
            and not any(tag in m.get("name", "").lower() for tag in bad_tags)
        ]
    # Prefer clean stable flash names (avoiding preview/exp if possible, or newest standard flash)
    stable = [c for c in flash_candidates if "exp" not in c and "preview" not in c]
    pool = stable or flash_candidates
    _resolved_gemini_model = pool[-1] if pool else settings.gemini_model
    return _resolved_gemini_model


async def ask_gemini(market_label: str, context: Dict[str, Any]) -> Dict[str, Any]:
    """Single structured Bull/Bear/Risk LLM call returning JSON decision."""
    global _resolved_gemini_model
    prompt = (
        f"You are a disciplined quantitative derivatives trader for {market_label}.\n"
        "Analyze the market data below. First weigh bull_case, bear_case, and risk_note.\n"
        "Return ONLY valid JSON with keys: bull_case (string, <=15 words), bear_case (string, <=15 words), "
        "risk_note (string, <=15 words), action ('ENTER_LONG' | 'ENTER_SHORT' | 'WAIT'), "
        "sl_pct (number), tp_pct (number).\n"
        "Only choose ENTER_LONG (Bullish/Call) or ENTER_SHORT (Bearish/Put) on high-conviction setups; "
        "otherwise choose WAIT.\n\n"
        f"DATA:\n{json.dumps(context)}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 300,
            "responseMimeType": "application/json",
        },
    }
    headers = {"x-goog-api-key": settings.gemini_api_key}
    model = _resolved_gemini_model or settings.gemini_model
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(GEMINI_URL.format(model=model), headers=headers, json=payload)
        if resp.status_code == 404:
            _resolved_gemini_model = None
            model = await _pick_gemini_model(client)
            resp = await client.post(GEMINI_URL.format(model=model), headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return json.loads(text)


def _clamp(val: Any, lo: float, hi: float, default: float) -> float:
    try:
        v = float(val)
        return max(lo, min(hi, v))
    except Exception:
        return default


async def _manage_open_crypto_fut(pos: Dict[str, Any], price: float, spec: Dict[str, str]) -> None:
    sid = "ai_crypto_futures_btc"
    entry = pos["entry_price"]
    side = pos["side"]
    lev = pos["leverage"]
    raw_ret = (price - entry) / entry if side == "LONG" else (entry - price) / entry
    lev_ret = raw_ret * lev
    pnl_inr = pos["margin_inr"] * lev_ret
    db.update_position_mtm(pos["id"], price, pnl_inr)

    reason = None
    if side == "LONG" and price <= pos["stop_loss"]:
        reason = "STOP_LOSS"
    elif side == "LONG" and price >= pos["take_profit"]:
        reason = "TAKE_PROFIT"
    elif side == "SHORT" and price >= pos["stop_loss"]:
        reason = "STOP_LOSS"
    elif side == "SHORT" and price <= pos["take_profit"]:
        reason = "TAKE_PROFIT"

    if reason:
        db.close_position(pos["id"], sid, price, pnl_inr, lev_ret * 100.0, reason)
        sig, unreal = f"CLOSED_{side} ({reason})", 0.0
    else:
        sig, unreal = f"HOLD_{side} ({lev_ret*100:+.2f}%)", pnl_inr

    db.upsert_strategy_state(
        sid, spec["name"], spec["market"], spec["style"],
        status="LIVE_PAPER", capital_inr=settings.initial_capital_inr,
        last_signal=sig, last_price=price, unrealized_pnl_inr=unreal,
    )


async def _manage_open_option(
    sid: str, pos: Dict[str, Any], cur_opt_price: float, spot_price: Optional[float],
    spec: Dict[str, str], eod_exit: bool = False, max_hours: Optional[float] = None,
) -> None:
    entry = pos["entry_price"]
    ret_pct = (cur_opt_price - entry) / entry if entry > 0 else 0.0
    pnl_inr = pos["margin_inr"] * ret_pct
    db.update_position_mtm(pos["id"], cur_opt_price, pnl_inr)

    reason = None
    if cur_opt_price <= pos["stop_loss"]:
        reason = "STOP_LOSS"
    elif cur_opt_price >= pos["take_profit"]:
        reason = "TAKE_PROFIT"
    elif eod_exit:
        reason = "EOD_SQUAREOFF"
    elif max_hours is not None:
        hrs = (datetime.now(timezone.utc) - datetime.fromisoformat(pos["opened_at"])).total_seconds() / 3600.0
        if hrs >= max_hours:
            reason = f"TIME_STOP_{int(max_hours)}H"

    if reason:
        db.close_position(pos["id"], sid, cur_opt_price, pnl_inr, ret_pct * 100.0, reason)
        sig, unreal = f"CLOSED ({reason})", 0.0
    else:
        sig, unreal = f"HOLD ({ret_pct*100:+.1f}%)", pnl_inr

    db.upsert_strategy_state(
        sid, spec["name"], spec["market"], spec["style"],
        status="LIVE_PAPER", capital_inr=settings.initial_capital_inr,
        last_signal=sig, last_price=spot_price, unrealized_pnl_inr=unreal,
    )


async def run_ai_crypto_futures() -> None:
    sid = "ai_crypto_futures_btc"
    spec = AI_SPECS[sid]
    if not settings.gemini_api_key:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "WAITING_FOR_GEMINI_KEY", settings.initial_capital_inr, "NEEDS_GEMINI_KEY", note="Add GEMINI_API_KEY in Railway Variables.")
        return

    try:
        candles = await get_candles("BTC-PERPETUAL", resolution="15", lookback_bars=60)
        price = get_cached_price("BTC-PERPETUAL") or float((await get_ticker("BTC-PERPETUAL")).get("mark_price") or candles[-1]["close"])
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "FEED_ERROR", settings.initial_capital_inr, note=f"Feed error: {exc}")
        return

    pos = db.get_open_position(sid)
    if pos:
        await _manage_open_crypto_fut(pos, price, spec)
        return

    closed = candles[:-1] if len(candles) > 1 else []
    if len(closed) < 30:
        return
    bar_ts = closed[-1]["ts"]
    if _last_bar_seen.get(sid) == bar_ts:
        return
    _last_bar_seen[sid] = bar_ts

    closes = [c["close"] for c in closed]
    e9, e21, r14 = ema(closes, 9)[-1], ema(closes, 21)[-1], rsi(closes, 14)[-1]
    ctx = {
        "price": price, "ema9": round(e9, 2), "ema21": round(e21, 2), "rsi14": round(r14, 1),
        "last_8_candles_15m": [{"o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]} for c in closed[-8:]],
    }
    try:
        dec = await ask_gemini("BTC-PERPETUAL 15m Futures (3x isolated)", ctx)
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "AI_WAIT", price, 0.0, f"Gemini error ({type(exc).__name__}): {exc}")
        return

    act = dec.get("action", "WAIT")
    note = f"Bull: {dec.get('bull_case','')} | Bear: {dec.get('bear_case','')}"
    if act in ("ENTER_LONG", "ENTER_SHORT"):
        side = "LONG" if act == "ENTER_LONG" else "SHORT"
        sl_p = _clamp(dec.get("sl_pct"), 1.0, 2.5, 1.5) / 100.0
        tp_p = _clamp(dec.get("tp_pct"), 2.0, 5.0, 3.0) / 100.0
        sl = price * (1 - sl_p) if side == "LONG" else price * (1 + sl_p)
        tp = price * (1 + tp_p) if side == "LONG" else price * (1 - tp_p)
        lev = settings.crypto_futures_leverage
        qty = ((settings.initial_capital_inr / settings.usd_inr_rate) * lev) / price
        db.open_position(sid, "BTC-PERPETUAL", side, round(qty, 6), lev, price, round(sl, 2), round(tp, 2), settings.initial_capital_inr)

    db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, f"AI_{act}", price, 0.0, note)


async def run_ai_crypto_options() -> None:
    sid = "ai_crypto_options_btc"
    spec = AI_SPECS[sid]
    if not settings.gemini_api_key:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "WAITING_FOR_GEMINI_KEY", settings.initial_capital_inr, "NEEDS_GEMINI_KEY", note="Add GEMINI_API_KEY in Railway Variables.")
        return

    try:
        candles = await get_candles("BTC-PERPETUAL", resolution="60", lookback_bars=60)
        spot = get_cached_price("BTC-PERPETUAL") or float((await get_ticker("BTC-PERPETUAL")).get("mark_price") or candles[-1]["close"])
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "FEED_ERROR", settings.initial_capital_inr, note=f"Feed error: {exc}")
        return

    pos = db.get_open_position(sid)
    if pos:
        subscribe_instrument(pos["symbol"])
        ws_btc = get_cached_price(pos["symbol"])
        cur = ws_btc * spot if ws_btc is not None else float((await get_ticker(pos["symbol"])).get("mark_price") or 0) * spot or pos["current_price"]
        await _manage_open_option(sid, pos, cur, spot, spec, max_hours=48.0)
        return

    closed = candles[:-1] if len(candles) > 1 else []
    if len(closed) < 25:
        return
    bar_ts = closed[-1]["ts"]
    if _last_bar_seen.get(sid) == bar_ts:
        return
    _last_bar_seen[sid] = bar_ts

    closes = [c["close"] for c in closed]
    _, up, lo, bbw = bollinger_bands(closes, 20, 2.0)
    r14 = rsi(closes, 14)[-1]
    ctx = {
        "spot": spot, "bb_upper": round(up[-1], 1), "bb_lower": round(lo[-1], 1),
        "bb_width_pct": round(bbw[-1], 2), "rsi14": round(r14, 1),
        "last_8_candles_1h": [{"o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]} for c in closed[-8:]],
    }
    try:
        dec = await ask_gemini("BTC 1h Options Buying (Call/Put, defined risk)", ctx)
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "AI_WAIT", spot, 0.0, f"Gemini error ({type(exc).__name__}): {exc}")
        return

    act = dec.get("action", "WAIT")
    note = f"Bull: {dec.get('bull_case','')} | Bear: {dec.get('bear_case','')}"
    if act in ("ENTER_LONG", "ENTER_SHORT"):
        opt_type = "call" if act == "ENTER_LONG" else "put"
        contract = await find_near_option("BTC", option_type=opt_type, spot_price=spot)
        if contract:
            ep = contract["mark_price_usd"]
            sl_p = _clamp(dec.get("sl_pct"), 25.0, 45.0, 40.0) / 100.0
            tp_p = _clamp(dec.get("tp_pct"), 50.0, 90.0, 80.0) / 100.0
            qty = (settings.initial_capital_inr / settings.usd_inr_rate) / ep
            db.open_position(sid, contract["instrument_name"], f"BUY_{opt_type.upper()}", round(qty, 4), 1.0, round(ep, 2), round(ep * (1 - sl_p), 2), round(ep * (1 + tp_p), 2), settings.initial_capital_inr)

    db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, f"AI_{act}", spot, 0.0, note)


async def run_ai_india_index() -> None:
    sid = "ai_india_index_nifty"
    spec = AI_SPECS[sid]
    if not settings.gemini_api_key:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "WAITING_FOR_GEMINI_KEY", settings.initial_capital_inr, "NEEDS_GEMINI_KEY", note="Add GEMINI_API_KEY in Railway Variables.")
        return
    if not is_india_broker_configured():
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "WAITING_FOR_BROKER_CREDS", settings.initial_capital_inr, "NEEDS_UPSTOX_TOKEN")
        return

    now_ist = datetime.now(IST)
    in_session = now_ist.weekday() < 5 and dtime(9, 15) <= now_ist.time() <= dtime(15, 25)
    try:
        spot = await upstox_ltp("NSE_INDEX|Nifty 50")
        candles = await upstox_intraday_candles("NSE_INDEX|Nifty 50", interval="15minute") if in_session else []
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "FEED_ERROR", settings.initial_capital_inr, note=f"Upstox error: {exc}")
        return

    pos = db.get_open_position(sid)
    if pos:
        cur = await upstox_ltp(pos["symbol"]) or pos["current_price"]
        await _manage_open_option(sid, pos, cur, spot, spec, eod_exit=now_ist.time() >= dtime(15, 15))
        return

    if not in_session:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "MARKET_CLOSED", settings.initial_capital_inr, "NSE_CLOSED", spot, 0.0, "NSE opens Mon-Fri 09:15 IST.")
        return

    closed = candles[:-1] if len(candles) > 1 else []
    if len(closed) < 2 or spot is None or now_ist.time() >= dtime(14, 45):
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "WAIT_15M_BAR", spot, 0.0, "Building intraday context.")
        return

    bar_ts = closed[-1]["ts"]
    if _last_bar_seen.get(sid) == bar_ts:
        return
    _last_bar_seen[sid] = bar_ts

    ist_mid = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()
    if db.count_trades_since(sid, ist_mid) >= 3:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "DAILY_CAP_3", spot, 0.0, "Max 3 AI trades/day reached.")
        return

    closes = [c["close"] for c in closed]
    ctx = {
        "spot": spot, "ema9": round(ema(closes, min(9, len(closes)))[-1], 2),
        "ist_time": now_ist.strftime("%H:%M"),
        "candles_15m": [{"o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]} for c in closed[-8:]],
    }
    try:
        dec = await ask_gemini("NSE Nifty 50 Intraday Option Buying (15m)", ctx)
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "AI_WAIT", spot, 0.0, f"Gemini error ({type(exc).__name__}): {exc}")
        return

    act = dec.get("action", "WAIT")
    note = f"Bull: {dec.get('bull_case','')} | Bear: {dec.get('bear_case','')}"
    if act in ("ENTER_LONG", "ENTER_SHORT"):
        opt_side = "CE" if act == "ENTER_LONG" else "PE"
        contract = await upstox_find_atm_option("NSE_INDEX|Nifty 50", spot, opt_side)
        if contract:
            ltp = contract["ltp"]
            sl_p = _clamp(dec.get("sl_pct"), 15.0, 35.0, 25.0) / 100.0
            tp_p = _clamp(dec.get("tp_pct"), 30.0, 70.0, 50.0) / 100.0
            qty = max(1.0, round(settings.initial_capital_inr / ltp, 2))
            db.open_position(sid, contract["instrument_key"], f"BUY_{opt_side}", qty, 1.0, ltp, round(ltp * (1 - sl_p), 2), round(ltp * (1 + tp_p), 2), settings.initial_capital_inr, display_symbol=contract["display_symbol"])

    db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, f"AI_{act}", spot, 0.0, note)


async def run_ai_india_commodity() -> None:
    sid = "ai_india_commodity_mcx"
    spec = AI_SPECS[sid]
    if not settings.gemini_api_key:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "WAITING_FOR_GEMINI_KEY", settings.initial_capital_inr, "NEEDS_GEMINI_KEY", note="Add GEMINI_API_KEY in Railway Variables.")
        return
    if not is_india_broker_configured():
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "WAITING_FOR_BROKER_CREDS", settings.initial_capital_inr, "NEEDS_UPSTOX_TOKEN")
        return

    now_ist = datetime.now(IST)
    in_mcx = now_ist.weekday() < 5 and dtime(9, 0) <= now_ist.time() <= dtime(23, 30)
    try:
        fut = await upstox_find_mcx_crude_mini()
        if not fut:
            raise RuntimeError("No active CRUDEOILM contract")
        spot = await upstox_ltp(fut["instrument_key"])
        candles = await upstox_intraday_candles(fut["instrument_key"], interval="15minute") if in_mcx else []
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "FEED_ERROR", settings.initial_capital_inr, note=f"Upstox MCX error: {exc}")
        return

    pos = db.get_open_position(sid)
    if pos:
        cur = await upstox_ltp(pos["symbol"]) or pos["current_price"]
        await _manage_open_option(sid, pos, cur, spot, spec, eod_exit=now_ist.time() >= dtime(23, 15))
        return

    if not in_mcx:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "MARKET_CLOSED", settings.initial_capital_inr, "MCX_CLOSED", spot, 0.0, "MCX active 09:00-23:30 IST.")
        return

    closed = candles[:-1] if len(candles) > 1 else []
    if len(closed) < 10 or spot is None or now_ist.time() >= dtime(22, 45):
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "WAIT_15M_BAR", spot, 0.0, f"{fut['trading_symbol']} | Warming up.")
        return

    bar_ts = closed[-1]["ts"]
    if _last_bar_seen.get(sid) == bar_ts:
        return
    _last_bar_seen[sid] = bar_ts

    closes = [c["close"] for c in closed]
    ctx = {
        "contract": fut["trading_symbol"], "spot": spot,
        "ema9": round(ema(closes, 9)[-1], 2), "ema21": round(ema(closes, min(21, len(closes)))[-1], 2),
        "ist_time": now_ist.strftime("%H:%M"),
        "candles_15m": [{"o": c["open"], "h": c["high"], "l": c["low"], "c": c["close"]} for c in closed[-8:]],
    }
    try:
        dec = await ask_gemini("MCX Crude Oil Mini Option Buying (15m)", ctx)
    except Exception as exc:
        db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, "AI_WAIT", spot, 0.0, f"Gemini error ({type(exc).__name__}): {exc}")
        return

    act = dec.get("action", "WAIT")
    note = f"Bull: {dec.get('bull_case','')} | Bear: {dec.get('bear_case','')}"
    if act in ("ENTER_LONG", "ENTER_SHORT"):
        opt_side = "CE" if act == "ENTER_LONG" else "PE"
        contract = await upstox_find_mcx_atm_option(spot, opt_side)
        if contract:
            ltp = contract["ltp"]
            sl_p = _clamp(dec.get("sl_pct"), 20.0, 40.0, 30.0) / 100.0
            tp_p = _clamp(dec.get("tp_pct"), 40.0, 80.0, 60.0) / 100.0
            qty = max(1.0, round(settings.initial_capital_inr / ltp, 2))
            db.open_position(sid, contract["instrument_key"], f"BUY_{opt_side}", qty, 1.0, ltp, round(ltp * (1 - sl_p), 2), round(ltp * (1 + tp_p), 2), settings.initial_capital_inr, display_symbol=contract["display_symbol"])

    db.upsert_strategy_state(sid, spec["name"], spec["market"], spec["style"], "LIVE_PAPER", settings.initial_capital_inr, f"AI_{act}", spot, 0.0, note)


async def run_all_ai() -> None:
    await run_ai_crypto_futures()
    await run_ai_crypto_options()
    await run_ai_india_index()
    await run_ai_india_commodity()
