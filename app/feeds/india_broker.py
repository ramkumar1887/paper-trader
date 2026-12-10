from typing import Any, Dict, Optional
import httpx

from app.config import settings


def is_india_broker_configured() -> bool:
    if settings.india_broker == "dhan":
        return bool(settings.dhan_client_id and settings.dhan_access_token)
    if settings.india_broker == "shoonya":
        return bool(settings.shoonya_user_id and settings.shoonya_password and settings.shoonya_totp_secret)
    if settings.india_broker == "angelone":
        return bool(settings.angel_api_key and settings.angel_client_id and settings.angel_pin)
    return False


async def fetch_dhan_option_chain(
    underlying_scrip: int,
    underlying_seg: str,
    expiry: str,
) -> Optional[Dict[str, Any]]:
    """Fetch live NSE/MCX option chain from DhanHQ v2 API (free with Dhan account)."""
    if not (settings.dhan_client_id and settings.dhan_access_token):
        return None
    headers = {
        "access-token": settings.dhan_access_token,
        "client-id": settings.dhan_client_id,
        "Content-Type": "application/json",
    }
    payload = {
        "UnderlyingScrip": underlying_scrip,
        "UnderlyingSeg": underlying_seg,
        "Expiry": expiry,
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post("https://api.dhan.co/v2/optionchain", json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()
