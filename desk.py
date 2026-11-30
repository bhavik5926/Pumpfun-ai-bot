import os, json, time, requests, base58
from datetime import datetime, timezone
from google import genai
from google.genai import types
from solders.keypair import Keypair

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", ""))
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY")
RPC_URL = os.getenv("RPC_URL", "https://solana.com")

TG_BASE = "https://telegram.org" + "bot" + TELEGRAM_BOT_TOKEN

DESK = {
    "paper": True, "running": True,
    "start_bank": 100.0, "bank": 100.0, "daily_start": 100.0,
    "day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "max_pos": 3, "size_pct": 0.20, "daily_limit": -20.0,
    "min_liq": 6000.0, "min_age": 3.0,
    "tp1": 60.0, "tp2": 150.0, "trail": 25.0, "sl": -30.0, "time_hrs": 6.0
}

LOG = {"scanned": 0, "killed": [], "skipped": [], "closed": []}
ai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
positions = {}
kp = Keypair.from_bytes(base58.b58decode(SOLANA_PRIVATE_KEY)) if SOLANA_PRIVATE_KEY else None

def tg(msg):
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            requests.post(TG_BASE + "/sendMessage", json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=5)
        except Exception as e:
            print("TG Error:", e)

def today_pnl():
    d = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if DESK["day"] != d:
        DESK["day"] = d
        DESK["daily_start"] = DESK["bank"]
        LOG.update({"scanned": 0, "killed": [], "skipped": [], "closed": []})
    return ((DESK["bank"] - DESK["daily_start"]) / DESK["daily_start"]) * 100

def get_sol_usd():
    try:
        r = requests.get("https://dexscreener.com", timeout=3).json()
        return float(r["pairs"]["priceUsd"])
    except Exception:
        return 150.0

def run_killer(mint, d, age_min, sol_usd):
    mcap_sol = float(d.get("marketCapSol", 0))
    liq_usd = (mcap_sol * 0.35) * sol_usd
    dev_pct = (float(d.get("initialBuy", 0)) / 85.0) * 100
    if age_min < DESK["min_age"]:
        return False, f"Rule 7: age {age_min:.1f}m"
    if liq_usd < DESK["min_liq"]:
        return False, f"Rule 1: liq ${liq_usd:,.0f}"
    if dev_pct >= 5.0:
        return False, f"Rule 4: dev {dev_pct:.1f}%"
    try:
        rug = requests.get(f"https://rugcheck.xyz{mint}/report/summary", timeout=4).json()
        if not rug or "score" not in rug:
            return False, "Missing data (DEAD)"
        if rug.get("score", 1000) > 500:
            return False, f"Rule 5: score {rug.get('score')}"
        top10 = sum(h.get("pct", 0) for h in rug.get("topHolders", [])[:10])
        if top10 >= 30.0:
            return False, f"Rule 3: top10 {top10:.1f}%"
    except Exception:
        return False, "Missing rug data (DEAD)"
    return True, "PASS"

def run_scorer(sym, mcap_usd, liq_usd, pos_usd, buys, sells, age_min):
    if not ai:
        return {"score": 0, "A": 0, "B": 0, "C": 0, "D": 0, "weakest": "No API key"}
    q = (
        f"Score token 1-10 using ONLY data. Never use gem, bullish, moon, promising. "
        f"Ticker={sym}, Age={age_min:.1f}m, MCap=${mcap_usd:,.0f}, Liq=${liq_usd:,.0f}, Size=${pos_usd:.2f}, Buys={buys}, Sells={sells}. "
        f"Checks (0-2.5 each): A=organic flow, B=MCap<$45k, C=Size<2% of Liq, D=Buys>Sells. "
        f'Return JSON: {{"score":0.0,"A":0.0,"B":0.0,"C":0.0,"D":0.0,"weakest":"short"}}'
    )
    try:
        r = ai.models.generate_content(model="gemini-2.5-flash", contents=q, config=types.GenerateContentConfig(response_mime_type="application/json"))
        return json.loads(r.text)
    except Exception:
        return {"score": 0, "A": 0, "B": 0, "C": 0, "D": 0, "weakest": "AI err"}

def entry_check(score_res):
    sc = float(score_res.get("score", 0))
    low = min(float(score_res.get(k, 0)) for k in ["A", "B", "C", "D"])
    pos_usd = DESK["bank"] * DESK["size_pct"]
    if today_pnl() <= DESK["daily_limit"]:
        return False, pos_usd, "NO: Daily -20% limit hit"
    if len(positions) >= DESK["max_pos"]:
        return False, pos_usd, "NO: Max 3 positions"
    if sc < 7.0 or low <= 0.0:
        return False, pos_usd, f"NO: Score {sc}/10 (low {low})"
    return True, pos_usd, f"YES: Score {sc}/10 | Size ${pos_usd:.2f}"
return True, pos_usd, f"YES: Score {sc}/10 | Size ${pos_usd:.2f}"
    
