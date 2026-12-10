from app import db
from app.config import settings
from app.feeds.india_broker import is_india_broker_configured

STRATEGY_ID = "india_commodity_mcx"
STRATEGY_NAME = "MCX Crude Oil Mini EMA + ATR (Option Buy)"
MARKET = "Indian Commodity Options (MCX)"
STYLE = "Evening Session Option Buying"


async def run() -> None:
    if not is_india_broker_configured():
        db.upsert_strategy_state(
            STRATEGY_ID,
            STRATEGY_NAME,
            MARKET,
            STYLE,
            status="WAITING_FOR_BROKER_CREDS",
            capital_inr=settings.initial_capital_inr,
            last_signal="NEEDS_FREE_BROKER_API",
            note="Set INDIA_BROKER (dhan/shoonya/angelone) + free API keys in .env to stream live MCX Crude Oil Mini options.",
        )
        return

    db.upsert_strategy_state(
        STRATEGY_ID,
        STRATEGY_NAME,
        MARKET,
        STYLE,
        status="READY",
        capital_inr=settings.initial_capital_inr,
        last_signal="ACTIVE_EVENING_SESSION",
        note="Broker configured; runs 18:00-22:30 IST.",
    )
