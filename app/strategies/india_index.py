from app import db
from app.config import settings
from app.feeds.india_broker import is_india_broker_configured

STRATEGY_ID = "india_index_nifty"
STRATEGY_NAME = "Nifty 50 15m ORB + EMA (Option Buy)"
MARKET = "Indian Index Options (NSE)"
STYLE = "Intraday Option Buying"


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
            note="Set INDIA_BROKER (dhan/shoonya/angelone) + free API keys in .env to stream live NSE Nifty options.",
        )
        return

    # Hook for live NSE broker feed once credentials are configured
    db.upsert_strategy_state(
        STRATEGY_ID,
        STRATEGY_NAME,
        MARKET,
        STYLE,
        status="READY",
        capital_inr=settings.initial_capital_inr,
        last_signal="ACTIVE_IN_MARKET_HOURS",
        note="Broker configured; runs 09:15-15:15 IST.",
    )
