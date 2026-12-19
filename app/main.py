import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse

from app import db
from app.feeds.deribit import deribit_ws_loop
from app.strategies import (
    ai_trader,
    crypto_futures,
    crypto_options,
    india_commodity,
    india_index,
)

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"

STRATEGY_MAP = {
    crypto_futures.STRATEGY_ID: crypto_futures.run,
    crypto_options.STRATEGY_ID: crypto_options.run,
    india_index.STRATEGY_ID: india_index.run,
    india_commodity.STRATEGY_ID: india_commodity.run,
    "ai_crypto_futures_btc": ai_trader.run_ai_crypto_futures,
    "ai_crypto_options_btc": ai_trader.run_ai_crypto_options,
    "ai_india_index_nifty": ai_trader.run_ai_india_index,
    "ai_india_commodity_mcx": ai_trader.run_ai_india_commodity,
}


async def run_all_strategies() -> None:
    await asyncio.gather(
        crypto_futures.run(),
        crypto_options.run(),
        india_index.run(),
        india_commodity.run(),
        ai_trader.run_all_ai(),
        return_exceptions=True,
    )


async def engine_loop() -> None:
    """
    2-second fast loop:
    - Immediately checks open positions (SL/TP/MTM) every 2s (sub-second WS for Deribit, 2s LTP for Upstox).
    - Fires full strategy evaluation right at :00 of every 5-minute candle close (zero 15s drift)
      and every 60s for dashboard heartbeat.
    """
    last_5m_bucket = None
    last_heartbeat_min = None
    while True:
        try:
            now = datetime.now(timezone.utc)
            bucket_5m = (now.year, now.month, now.day, now.hour, now.minute // 5)
            is_5m_boundary = (now.minute % 5 == 0 and now.second < 4 and bucket_5m != last_5m_bucket)
            is_heartbeat = (last_heartbeat_min != (now.hour, now.minute))

            if is_5m_boundary:
                last_5m_bucket = bucket_5m
                last_heartbeat_min = (now.hour, now.minute)
                await run_all_strategies()
            elif is_heartbeat:
                last_heartbeat_min = (now.hour, now.minute)
                await run_all_strategies()
            else:
                snap = db.fetch_dashboard_snapshot()
                open_strats = [p["strategy_id"] for p in snap["open_positions"]]
                if open_strats:
                    await asyncio.gather(
                        *(STRATEGY_MAP[sid]() for sid in set(open_strats) if sid in STRATEGY_MAP),
                        return_exceptions=True,
                    )
        except Exception:
            pass
        await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    ws_task = asyncio.create_task(deribit_ws_loop())
    await run_all_strategies()
    loop_task = asyncio.create_task(engine_loop())
    try:
        yield
    finally:
        ws_task.cancel()
        loop_task.cancel()


app = FastAPI(title="4-Market Paper Trader", lifespan=lifespan)


@app.get("/")
async def home():
    return FileResponse(STATIC_INDEX)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/snapshot")
async def snapshot():
    return db.fetch_dashboard_snapshot()


@app.post("/api/run-now")
async def run_now():
    await run_all_strategies()
    return db.fetch_dashboard_snapshot()
