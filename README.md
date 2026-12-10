# 4-Market Paper Trader

A ₹0-cost paper-trading engine and live web dashboard covering:
1. **Crypto Perpetual Futures (Deribit `BTC-PERPETUAL`, 3x isolated):** 9/21 EMA + RSI(14) momentum pullback (live out of the box, no API keys required).
2. **Crypto Options (Deribit `BTC` Options):** Bollinger Band Width volatility-squeeze breakout (live out of the box, no API keys required).
3. **Indian Index Options (NSE Nifty 50):** 15-min Opening Range Breakout + EMA filter (ready for free Dhan / Shoonya / Angel One API keys).
4. **Indian Commodity Options (MCX Crude Oil Mini):** Evening-session EMA + ATR breakout (ready for free Dhan / Shoonya / Angel One API keys).

## Run Locally
```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```
Open `http://127.0.0.1:8000` in your browser.

## Host Online for Free (₹0/month)
1. Push this folder to a free GitHub repository.
2. On **Render.com** (free tier), click **New → Blueprint** and select your repo (`render.yaml` is included).
3. *(Optional)* Render's free web tier sleeps after 15 minutes of inactivity; add a free **UptimeRobot** HTTP monitor pinging `/health` every 5 minutes to keep it awake, or run on an **Oracle Cloud Always-Free** VM.
4. When you open a free **Dhan**, **Shoonya**, or **Angel One** account, add your credentials to Render's Environment Variables to activate NSE & MCX live feeds.
