import json
import os
import time
import base58
import requests
from datetime import datetime, timezone
from google import genai
from google.genai import types
from solders.keypair import Keypair

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", ""))
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY")
RPC_URL = os.getenv("RPC_URL", "https://api.mainnet-beta.solana.com")
STATE_FILE = os.getenv("STATE_FILE", "desk_state.json")

TG_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
WSOL_MINT = "So11111111111111111111111111111111111111112"

DESK = {
    "paper": True,
    "running": True,
    "start_bank": 100.0,
    "bank": 100.0,
    "daily_start": 100.0,
    "day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "max_pos": 3,
    "size_pct": 0.20,
    "daily_limit": -20.0,
    "pump_min_liq": 3500.0,
    "pump_min_age": 3.0,
    "dex_min_liq": 15000.0,
    "dex_min_age": 10.0,
    "recheck_window_min": 30.0,
    "tp1": 60.0,
    "tp2": 150.0,
    "trail": 25.0,
    "sl": -30.0,
    "time_hrs": 6.0,
}

LOG = {"scanned": 0, "killed": [], "skipped": [], "closed": []}
positions = {}
_last_sol_usd = 150.0

ai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
kp = Keypair.from_bytes(base58.b58decode(SOLANA_PRIVATE_KEY)) if SOLANA_PRIVATE_KEY else None


def save_state():
    try:
        payload = {
            "desk": DESK,
            "log": LOG,
            "positions": positions,
        }
        tmp_file = f"{STATE_FILE}.tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_file, STATE_FILE)
    except Exception as e:
        print("State Save Err:", e)


def load_state():
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data.get("desk"), dict):
            DESK.update(data["desk"])
        if isinstance(data.get("log"), dict):
            LOG.update(data["log"])
        if isinstance(data.get("positions"), dict):
            positions.clear()
            positions.update(data["positions"])
    except Exception as e:
        print("State Load Err:", e)


def tg(msg):
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        try:
            requests.post(
                f"{TG_BASE}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": msg},
                timeout=6,
            )
        except Exception as e:
            print("TG Error:", e)


def today_pnl():
    d = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if DESK["day"] != d:
        DESK["day"] = d
        DESK["daily_start"] = DESK["bank"]
        LOG.update({"scanned": 0, "killed": [], "skipped": [], "closed": []})
        save_state()
    if DESK["daily_start"] <= 0:
        return 0.0
    return ((DESK["bank"] - DESK["daily_start"]) / DESK["daily_start"]) * 100.0


def get_sol_usd():
    global _last_sol_usd
    try:
        r = requests.get(
            f"https://api.dexscreener.com/latest/dex/tokens/{WSOL_MINT}",
            timeout=4,
        )
        if r.status_code == 200:
            pairs = r.json().get("pairs") or []
            for p in pairs:
                if p.get("chainId") == "solana" and p.get("priceUsd"):
                    val = float(p["priceUsd"])
                    if val > 0:
                        _last_sol_usd = val
                        return val
    except Exception:
        pass
    return _last_sol_usd


def run_killer(mint, source, liq_usd, age_min, dev_pct=0.0):
    min_liq = DESK["dex_min_liq"] if source == "DEX" else DESK["pump_min_liq"]
    min_age = DESK["dex_min_age"] if source == "DEX" else DESK["pump_min_age"]

    if age_min < min_age:
        return False, f"Rule 7: age {age_min:.1f}m < {min_age}m"
    if liq_usd < min_liq:
        return False, f"Rule 1: liq ${liq_usd:,.0f} <${min_liq:,.0f}"
    if dev_pct >= 5.0:
        return False, f"Rule 4: dev {dev_pct:.1f}% >= 5%"

    try:
        r = requests.get(
            f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary",
            timeout=5,
        )
        if r.status_code != 200:
            return False, f"RugCheck HTTP {r.status_code}"
        rug = r.json() or {}
        if "score" not in rug:
            return False, "Missing rug data (DEAD)"
        score = float(rug.get("score", 1000))
        if score > 500:
            return False, f"Rule 5: score {score:.0f}"
        top_holders = rug.get("topHolders") or []
        top10 = sum(float(h.get("pct", 0) or 0) for h in top_holders[:10])
        if top10 >= 30.0:
            return False, f"Rule 3: top10 {top10:.1f}% >= 30%"
    except Exception:
        return False, "RugCheck API fail (DEAD)"

    return True, "PASS"


def _parse_json_loose(text):
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return json.loads(cleaned)


def run_scorer(sym, source, mcap_usd, liq_usd, pos_usd, buys, sells, age_min):
    if not ai:
        return {"score": 0.0, "A": 0.0, "B": 0.0, "C": 0.0, "D": 0.0, "weakest": "No API key"}
    q = (
        f"Score Solana token 1-10 using ONLY data. Never use gem, bullish, moon, promising. "
        f"Source={source}, Ticker={sym}, Age={age_min:.1f}m, MCap=${mcap_usd:,.0f}, Liq=${liq_usd:,.0f}, "
        f"Size=${pos_usd:.2f}, Buys={buys}, Sells={sells}. "
        f"Checks (0-2.5 each): A=organic flow, B=not late (MCap<$80k), C=Size<2% of Liq, D=Buys>Sells. "
        f'Return JSON: {{"score":0.0,"A":0.0,"B":0.0,"C":0.0,"D":0.0,"weakest":"short"}}'
    )
    try:
        r = ai.models.generate_content(
            model="gemini-2.5-flash",
            contents=q,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        parsed = _parse_json_loose(r.text)
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"score": 0.0, "A": 0.0, "B": 0.0, "C": 0.0, "D": 0.0, "weakest": "AI err"}


def entry_check(score_res, liq_usd=0.0):
    sc = float(score_res.get("score", 0) or 0)
    low = min(float(score_res.get(k, 0) or 0) for k in ["A", "B", "C", "D"])
    pos_usd = DESK["bank"] * DESK["size_pct"]
    if liq_usd > 0:
        max_2pct_liq = liq_usd * 0.02
        if pos_usd > max_2pct_liq:
            pos_usd = round(max_2pct_liq, 2)

    if pos_usd <= 0:
        return False, 0.0, "NO: Zero position size"
    if today_pnl() <= DESK["daily_limit"]:
        return False, pos_usd, "NO: Daily -20% limit"
    if len(positions) >= DESK["max_pos"]:
        return False, pos_usd, f"NO: Max {DESK['max_pos']} positions"
    if sc < 6.5 or low <= 0.0:
        return False, pos_usd, f"NO: Score {sc:.1f}/10 (low {low:.1f})"
    return True, pos_usd, f"YES: Score {sc:.1f}/10 | Size ${pos_usd:.2f}"
