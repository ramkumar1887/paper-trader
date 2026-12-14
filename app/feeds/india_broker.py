import gzip
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote
import httpx

from app.config import settings

UPSTOX_BASE = "https://api.upstox.com/v2"
MCX_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/MCX.json.gz"
NSE_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"

_mcx_cache: Dict[str, Any] = {"loaded_date": None, "instruments": []}
_nse_symbol_cache: Dict[str, Any] = {"loaded_date": None, "map": {}}


def is_india_broker_configured() -> bool:
    if settings.upstox_access_token and settings.india_broker in ("upstox", "none", ""):
        return True
    if settings.india_broker == "dhan":
        return bool(settings.dhan_client_id and settings.dhan_access_token)
    if settings.india_broker == "shoonya":
        return bool(settings.shoonya_user_id and settings.shoonya_password and settings.shoonya_totp_secret)
    if settings.india_broker == "angelone":
        return bool(settings.angel_api_key and settings.angel_client_id and settings.angel_pin)
    return False


def _upstox_headers() -> Dict[str, str]:
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {settings.upstox_access_token}",
    }


async def upstox_intraday_candles(instrument_key: str, interval: str = "15minute") -> List[Dict[str, float]]:
    """Fetch 1-minute intraday candles from Upstox v2 and aggregate to 15-min bars if requested."""
    encoded = quote(instrument_key, safe="")
    url = f"{UPSTOX_BASE}/historical-candle/intraday/{encoded}/1minute"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=_upstox_headers())
        resp.raise_for_status()
        raw = resp.json().get("data", {}).get("candles", [])
    candles_1m = [
        {
            "ts": c[0],
            "open": float(c[1]),
            "high": float(c[2]),
            "low": float(c[3]),
            "close": float(c[4]),
            "volume": float(c[5]),
        }
        for c in raw
    ]
    candles_1m.sort(key=lambda x: x["ts"])
    if interval == "1minute" or not candles_1m:
        return candles_1m

    # Aggregate 1-minute candles into 5-minute or 15-minute buckets
    bucket_size = 5 if interval == "5minute" else 15
    buckets: Dict[str, Dict[str, float]] = {}
    for c in candles_1m:
        dt = datetime.fromisoformat(c["ts"])
        bucket_min = (dt.minute // bucket_size) * bucket_size
        bucket_dt = dt.replace(minute=bucket_min, second=0, microsecond=0)
        key = bucket_dt.isoformat()
        if key not in buckets:
            buckets[key] = {
                "ts": key,
                "open": c["open"],
                "high": c["high"],
                "low": c["low"],
                "close": c["close"],
                "volume": c["volume"],
            }
        else:
            b = buckets[key]
            b["high"] = max(b["high"], c["high"])
            b["low"] = min(b["low"], c["low"])
            b["close"] = c["close"]
            b["volume"] += c["volume"]
    return [buckets[k] for k in sorted(buckets.keys())]


async def upstox_ltp(instrument_key: str) -> Optional[float]:
    url = f"{UPSTOX_BASE}/market-quote/ltp"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, params={"instrument_key": instrument_key}, headers=_upstox_headers())
        resp.raise_for_status()
        data = resp.json().get("data", {})
    for val in data.values():
        if "last_price" in val:
            return float(val["last_price"])
    return None


async def upstox_nearest_option_expiry(underlying_key: str) -> Optional[str]:
    url = f"{UPSTOX_BASE}/option/contract"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, params={"instrument_key": underlying_key}, headers=_upstox_headers())
        resp.raise_for_status()
        contracts = resp.json().get("data", [])
    expiries = sorted({c.get("expiry") for c in contracts if c.get("expiry")})
    return expiries[0] if expiries else None


async def upstox_option_chain(underlying_key: str, expiry_date: str) -> List[Dict[str, Any]]:
    url = f"{UPSTOX_BASE}/option/chain"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(
            url,
            params={"instrument_key": underlying_key, "expiry_date": expiry_date},
            headers=_upstox_headers(),
        )
        resp.raise_for_status()
        return resp.json().get("data", [])


async def upstox_find_atm_option(
    underlying_key: str,
    spot_price: float,
    option_side: str,  # "CE" or "PE"
) -> Optional[Dict[str, Any]]:
    expiry = await upstox_nearest_option_expiry(underlying_key)
    if not expiry:
        return None
    chain = await upstox_option_chain(underlying_key, expiry)
    if not chain:
        return None
    atm_row = min(chain, key=lambda r: abs(float(r.get("strike_price", 0)) - spot_price))
    node = atm_row.get("call_options" if option_side == "CE" else "put_options") or {}
    ltp = float((node.get("market_data") or {}).get("ltp") or 0.0)
    inst_key = node.get("instrument_key")
    if not inst_key or ltp <= 0:
        return None
    return {
        "instrument_key": inst_key,
        "display_symbol": f"NIFTY {int(atm_row['strike_price'])} {option_side} ({expiry})",
        "strike": float(atm_row["strike_price"]),
        "expiry": expiry,
        "ltp": ltp,
    }


async def upstox_resolve_nse_symbol(instrument_key: str) -> Optional[str]:
    today = datetime.now(timezone.utc).date().isoformat()
    if _nse_symbol_cache["loaded_date"] != today or not _nse_symbol_cache["map"]:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(NSE_INSTRUMENTS_URL)
            resp.raise_for_status()
            decompressed = gzip.decompress(resp.content).decode("utf-8")
            items = json.loads(decompressed)
            _nse_symbol_cache["map"] = {
                x["instrument_key"]: x.get("trading_symbol", "")
                for x in items
                if x.get("instrument_key")
            }
            _nse_symbol_cache["loaded_date"] = today
    return _nse_symbol_cache["map"].get(instrument_key) or None


async def upstox_find_mcx_crude_mini() -> Optional[Dict[str, Any]]:
    """Find nearest active MCX CRUDEOILM futures instrument_key from Upstox master."""
    today = datetime.now(timezone.utc).date().isoformat()
    if _mcx_cache["loaded_date"] != today or not _mcx_cache["instruments"]:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(MCX_INSTRUMENTS_URL)
            resp.raise_for_status()
            decompressed = gzip.decompress(resp.content).decode("utf-8")
            _mcx_cache["instruments"] = json.loads(decompressed)
            _mcx_cache["loaded_date"] = today

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    futs = [
        inst
        for inst in _mcx_cache["instruments"]
        if inst.get("asset_symbol") == "CRUDEOILM"
        and inst.get("instrument_type") == "FUT"
        and int(inst.get("expiry", 0)) > now_ms
    ]
    if not futs:
        return None
    nearest = min(futs, key=lambda x: int(x["expiry"]))
    return {
        "instrument_key": nearest["instrument_key"],
        "trading_symbol": nearest.get("trading_symbol", "CRUDEOILM"),
    }


async def upstox_find_mcx_atm_option(
    spot_price: float,
    option_side: str,  # "CE" or "PE"
) -> Optional[Dict[str, Any]]:
    """Find nearest-expiry ATM CRUDEOILM option directly from MCX.json.gz and fetch live LTP."""
    if not _mcx_cache["instruments"]:
        await upstox_find_mcx_crude_mini()
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    opts = [
        inst
        for inst in _mcx_cache["instruments"]
        if inst.get("asset_symbol") == "CRUDEOILM"
        and inst.get("instrument_type") == option_side
        and int(inst.get("expiry", 0)) > now_ms
        and inst.get("strike_price") is not None
    ]
    if not opts:
        return None
    nearest_exp = min(int(inst["expiry"]) for inst in opts)
    exp_opts = [inst for inst in opts if int(inst["expiry"]) == nearest_exp]
    atm = min(exp_opts, key=lambda x: abs(float(x["strike_price"]) - spot_price))
    ltp = await upstox_ltp(atm["instrument_key"])
    if not ltp or ltp <= 0:
        return None
    return {
        "instrument_key": atm["instrument_key"],
        "display_symbol": atm.get("trading_symbol") or f"CRUDEOILM {int(atm['strike_price'])} {option_side}",
        "trading_symbol": atm.get("trading_symbol", ""),
        "strike": float(atm["strike_price"]),
        "ltp": float(ltp),
    }
