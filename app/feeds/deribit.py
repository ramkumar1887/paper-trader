import asyncio
import json
import time
from typing import Any, Dict, List, Optional, Set
import httpx
import websockets

DERIBIT_PUBLIC_BASE = "https://www.deribit.com/api/v2/public"
DERIBIT_WS_URL = "wss://www.deribit.com/ws/api/v2"

_live_prices: Dict[str, float] = {}
_subscribed_instruments: Set[str] = {"BTC-PERPETUAL"}
_ws_ref = None


def subscribe_instrument(instrument_name: str) -> None:
    _subscribed_instruments.add(instrument_name)


def get_cached_price(instrument_name: str) -> Optional[float]:
    return _live_prices.get(instrument_name)


async def deribit_ws_loop() -> None:
    """Maintain a persistent Deribit public WebSocket for sub-second live prices."""
    global _ws_ref
    while True:
        try:
            async with websockets.connect(DERIBIT_WS_URL, ping_interval=20, ping_timeout=10) as ws:
                _ws_ref = ws
                channels = [f"ticker.{inst}.100ms" for inst in sorted(_subscribed_instruments)]
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "public/subscribe",
                            "params": {"channels": channels},
                        }
                    )
                )
                active_set = set(_subscribed_instruments)
                async for raw in ws:
                    if _subscribed_instruments != active_set:
                        new_ch = [f"ticker.{i}.100ms" for i in sorted(_subscribed_instruments - active_set)]
                        if new_ch:
                            await ws.send(
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": 2,
                                        "method": "public/subscribe",
                                        "params": {"channels": new_ch},
                                    }
                                )
                            )
                        active_set = set(_subscribed_instruments)
                    msg = json.loads(raw)
                    params = msg.get("params")
                    if params and "data" in params:
                        data = params["data"]
                        inst = data.get("instrument_name")
                        mp = data.get("mark_price") or data.get("last_price")
                        if inst and mp:
                            _live_prices[inst] = float(mp)
        except Exception:
            _ws_ref = None
            await asyncio.sleep(3)


async def get_candles(
    instrument_name: str = "BTC-PERPETUAL",
    resolution: str = "15",
    lookback_bars: int = 80,
) -> List[Dict[str, float]]:
    """Fetch OHLCV candles from Deribit public TradingView endpoint (no auth required)."""
    now_ms = int(time.time() * 1000)
    res_minutes = int(resolution) if resolution.isdigit() else 60
    start_ms = now_ms - (lookback_bars + 5) * res_minutes * 60 * 1000
    params = {
        "instrument_name": instrument_name,
        "start_timestamp": start_ms,
        "end_timestamp": now_ms,
        "resolution": resolution,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(f"{DERIBIT_PUBLIC_BASE}/get_tradingview_chart_data", params=params)
        resp.raise_for_status()
        data = resp.json().get("result", {})

    if data.get("status") != "ok":
        return []

    ticks = data.get("ticks", [])
    opens = data.get("open", [])
    highs = data.get("high", [])
    lows = data.get("low", [])
    closes = data.get("close", [])
    volumes = data.get("volume", [])

    candles = []
    for i in range(len(ticks)):
        candles.append(
            {
                "ts": ticks[i],
                "open": float(opens[i]),
                "high": float(highs[i]),
                "low": float(lows[i]),
                "close": float(closes[i]),
                "volume": float(volumes[i]),
            }
        )
    return candles


async def get_ticker(instrument_name: str) -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{DERIBIT_PUBLIC_BASE}/ticker",
            params={"instrument_name": instrument_name},
        )
        resp.raise_for_status()
        return resp.json()["result"]


async def find_near_option(
    currency: str = "BTC",
    option_type: str = "call",
    spot_price: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Pick an active 2-10 DTE near-ATM/slightly-OTM option on Deribit."""
    now_ms = int(time.time() * 1000)
    min_exp = now_ms + 2 * 86400 * 1000
    max_exp = now_ms + 10 * 86400 * 1000

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            f"{DERIBIT_PUBLIC_BASE}/get_instruments",
            params={"currency": currency, "kind": "option", "expired": "false"},
        )
        resp.raise_for_status()
        instruments = resp.json().get("result", [])

    candidates = [
        inst
        for inst in instruments
        if inst.get("option_type") == option_type
        and min_exp <= inst.get("expiration_timestamp", 0) <= max_exp
    ]
    if not candidates:
        return None

    # Pick strike closest to 1-2% OTM (cheaper premium, good convexity)
    target_strike = spot_price * (1.015 if option_type == "call" else 0.985)
    best = min(candidates, key=lambda x: abs(float(x["strike"]) - target_strike))
    ticker = await get_ticker(best["instrument_name"])
    mark_btc = float(ticker.get("mark_price") or 0.0)
    if mark_btc <= 0:
        return None
    return {
        "instrument_name": best["instrument_name"],
        "strike": float(best["strike"]),
        "mark_price_usd": mark_btc * spot_price,
        "mark_iv": float(ticker.get("mark_iv") or 0.0),
    }
