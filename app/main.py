import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.responses import FileResponse

from app import db
from app.config import settings
from app.strategies import (
    crypto_futures,
    crypto_options,
    india_commodity,
    india_index,
)

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"
scheduler = AsyncIOScheduler()


async def run_all_strategies() -> None:
    await asyncio.gather(
        crypto_futures.run(),
        crypto_options.run(),
        india_index.run(),
        india_commodity.run(),
        return_exceptions=True,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    await run_all_strategies()
    scheduler.add_job(
        run_all_strategies,
        "interval",
        seconds=settings.poll_interval_seconds,
        id="strategy_loop",
        replace_existing=True,
    )
    scheduler.start()
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)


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
