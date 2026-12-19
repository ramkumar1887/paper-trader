import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    db_path: str = os.getenv("DB_PATH", "paper_trades.db")
    database_url: str = os.getenv("DATABASE_URL", "").strip()
    poll_interval_seconds: int = int(os.getenv("POLL_INTERVAL_SECONDS", "60"))
    initial_capital_inr: float = float(os.getenv("INITIAL_CAPITAL_INR", "10000"))
    usd_inr_rate: float = float(os.getenv("USD_INR_RATE", "85.0"))
    crypto_futures_leverage: float = float(os.getenv("CRYPTO_FUTURES_LEVERAGE", "3.0"))
    india_broker: str = os.getenv("INDIA_BROKER", "none").lower().strip()
    upstox_access_token: str = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip()
    dhan_client_id: str = os.getenv("DHAN_CLIENT_ID", "")
    dhan_access_token: str = os.getenv("DHAN_ACCESS_TOKEN", "")
    shoonya_user_id: str = os.getenv("SHOONYA_USER_ID", "")
    shoonya_password: str = os.getenv("SHOONYA_PASSWORD", "")
    shoonya_totp_secret: str = os.getenv("SHOONYA_TOTP_SECRET", "")
    angel_api_key: str = os.getenv("ANGEL_API_KEY", "")
    angel_client_id: str = os.getenv("ANGEL_CLIENT_ID", "")
    angel_pin: str = os.getenv("ANGEL_PIN", "")
    angel_totp_secret: str = os.getenv("ANGEL_TOTP_SECRET", "")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()


settings = Settings()
