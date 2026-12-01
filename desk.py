import os
import json
import time
import base58
import requests
from solders.keypair import Keypair

try:
    from google import genai
except Exception:
    genai = None

TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY", "").strip()

TG_BASE = f"https://api.telegram.org/bot{TG_TOKEN}" if TG_TOKEN else ""

ai = None
if GEMINI_API_KEY and genai is not None:
    try:
        ai = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e:
        print(f"AI Init Err: {e}", flush=True)

kp = None
if SOLANA_PRIVATE_KEY:
    try:
        kp = Keypair.from_bytes(base58.b58decode(SOLANA_PRIVATE_KEY))
    except Exception as e:
        print(f"Keypair Err: {e}", flush=True)

DESK = {
    "bank": 100.0,
    "run": True,
    "paper": True,
    "tilt": 0.0,
    "scanned": 0,
    "last_chat_id": TG_CHAT_ID,
}

LOG = []
positions = {}
today_pnl = 0.0


def add_log(msg: str):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    LOG.append(line)
    if len(LOG) > 100:
        del LOG[:-100]
    print(line, flush=True)


def tg(text: str, chat_id: str = ""):
    target = (chat_id or DESK.get("last_chat_id") or TG_CHAT_ID or "").strip()
    if not TG_TOKEN or not target:
        print(f"TG Skip (no token/chat_id): {text}", flush=True)
        return
    try:
        r = requests.post(
            f"{TG_BASE}/sendMessage",
            json={"chat_id": target, "text": text},
            timeout=10,
        )
        if not r.ok:
            print(f"TG Send Err: {r.status_code} {r.text}", flush=True)
    except Exception as e:
        print(f"TG Send Exc: {e}", flush=True)


def get_sol_usd() -> float:
    try:
        r = requests.get(
            "https://api.dexscreener.com/latest/dex/tokens/So11111111111111111111111111111111111111112",
            timeout=10,
        )
        if r.ok:
            data = r.json()
            pairs = data.get("pairs") or []
            for p in pairs:
                if p.get("chainId") == "solana" and p.get("priceUsd"):
                    return float(p["priceUsd"])
    except Exception as e:
        add_log(f"SOL Price Err: {e}")
    return 150.0
    
