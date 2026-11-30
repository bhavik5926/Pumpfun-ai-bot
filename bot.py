import asyncio
import json
import os
import time
import requests
import websockets
import base58
from datetime import datetime, timezone
from google import genai
from google.genai import types
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

# --- ENVIRONMENT VARIABLES ---
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "YAHAN_APNA_TG_TOKEN_PASTE_KAREIN")
TELEGRAM_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "8466057689"))
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY")
RPC_URL = os.getenv("RPC_URL", "https://solana.com")

TG_BASE = "https://telegram.org" + "bot" + TELEGRAM_BOT_TOKEN

# --- TRADING DESK HARD RULES ($100 BANK) ---
DESK = {
    "paper": True,
    "running": True,
    "start_bank": 100.0,
    "bank": 100.0,
    "daily_start_bank": 100.0,
    "last_reset_day": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
    "max_positions": 3,
    "pos_size_pct": 0.20,      # Fixed 20% of bank per trade
    "daily_loss_limit": -20.0, # -20% daily limit -> halt until tomorrow
    "min_liq_usd": 6000.0,     # Pump.fun bonding curve adjusted liquidity
    "min_age_min": 3.0,        # Pump.fun adjusted age (3 mins)
    "tp1_pct": 60.0,           # Sell 50% at +60%, move SL to entry
    "tp2_pct": 150.0,          # Sell rest at +150%
    "trail_drop_pct": 25.0,    # Or 25% drop from high
    "hard_sl_pct": -30.0,      # Hard stop -30% from entry
    "time_stop_hrs": 6.0       # Flat (+/-10%) after 6 hours -> close
}

# --- DESK LOGS FOR REVIEWER ---
DESK_LOG = {
    "scanned": 0,
    "killed": [],   # [{"sym": str, "reason": str, "mint": str}]
    "skipped": [],  # [{"sym": str, "score": float, "mint": str}]
    "closed": []    # [{"sym": str, "pnl_usd": float, "pnl_pct": float, "reason": str}]
}

ai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
open_positions = {} # {mint: dict}
watchlist = {}      # {mint: {"sym": str, "created": float, "buys": int, "sells": int}}
kp = Keypair.from_bytes(base58.b58decode(SOLANA_PRIVATE_KEY)) if SOLANA_PRIVATE_KEY else None

# --- RENDER WEB SERVER ---
async def web_server():
    async def handle(reader, writer):
        await reader.read(1024)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 14\r\n\r\nDesk is Active")
        await writer.drain()
        writer.close()
        await writer.wait_closed()
    port = int(os.environ.get("PORT", 10000))
    server = await asyncio.start_server(handle, "0.0.0.0", port)
    async with server:
        await server.serve_forever()

def tg(msg):
    if not TELEGRAM_BOT_TOKEN or "YAHAN_APNA" in TELEGRAM_BOT_TOKEN:
        print(msg)
        return
    try:
        requests.post(TG_BASE + "/sendMessage", json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=5)
    except Exception as e:
        print("TG Error:", e)

def check_daily_reset():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if DESK["last_reset_day"] != today:
        DESK["last_reset_day"] = today
        DESK["daily_start_bank"] = DESK["bank"]
        DESK_LOG["scanned"] = 0
        DESK_LOG["killed"].clear()
        DESK_LOG["skipped"].clear()
        DESK_LOG["closed"].clear()

def get_today_pnl_pct():
    check_daily_reset()
    return ((DESK["bank"] - DESK["daily_start_bank"]) / DESK["daily_start_bank"]) * 100

def get_sol_price_usd():
    try:
        r = requests.get("https://dexscreener.com", timeout=3).json()
        return float(r["pairs"][0]["priceUsd"])
    except Exception:
        return 150.0 # Fallback SOL price

# --- ROLE 1 & 2: KILLER (Hard Rejection Rules) ---
def run_killer(mint, d, age_min, sol_usd):
    mcap_sol = float(d.get("marketCapSol", 0))
    # Pump.fun virtual liquidity is roughly proportional to bonding curve SOL
    est_liq_usd = (mcap_sol * 0.35) * sol_usd
    dev_buy_sol = float(d.get("initialBuy", 0))
    dev_pct = (dev_buy_sol / 85.0) * 100 if dev_buy_sol > 0 else 0

    if age_min < DESK["min_age_min"]:
        return False, f"Rule 7: age {age_min:.1f}m < {DESK['min_age_min']}m"
    if est_liq_usd < DESK["min_liq_usd"]:
        return False, f"Rule 1: liq ${est_liq_usd:,.0f} < ${DESK['min_liq_usd']:,.0f}"
    if dev_pct >= 5.0:
        return False, f"Rule 4: dev holds {dev_pct:.1f}% >= 5%"

    try:
        rug = requests.get(f"https://rugcheck.xyz{mint}/report/summary", timeout=4).json()
        if not rug or "score" not in rug:
            return False, "Missing RugCheck data (DEAD)"
        if rug.get("score", 1000) > 500:
            return False, f"Rule 5: contract/risk score {rug.get('score')}"
        top10 = sum(h.get("pct", 0) for h in rug.get("topHolders", [])[:10])
        if top10 >= 30.0:
            return False, f"Rule 3: top 10 own {top10:.1f}% >= 30%"
    except Exception:
        return False, "Missing on-chain safety data (DEAD)"

    return True, "PASS"

# --- ROLE 3: SCORER (Gemini AI Strict 1-10 Scoring) ---
def run_scorer(sym, mcap_usd, liq_usd, pos_usd, buys, sells, age_min):
    if not ai:
        return {"score": 0, "A": 0, "B": 0, "C": 0, "D": 0, "weakest": "AI key missing"}

    prompt = f"""
    You are SCORER. Score this token 1-10 using ONLY the data below. Never use "gem", "bullish", "moon", "promising".
    Data: Ticker={sym}, Age={age_min:.1f}min, MCap=${mcap_usd:,.0f}, Liq=${liq_usd:,.0f}, PositionSize=${pos_usd:.2f}, Buys={buys}, Sells={sells}.
    Four checks (0-2.5 each):
    A) organic: buys/sells ratio shows broad participation
    B) not late: MCap under $45,000
    C) exit room: PositionSize (${pos_usd:.2f}) is under 2% of Liq (${liq_usd:,.0f})
    D) flow: Buys ({buys}) > Sells ({sells})
    Return ONLY JSON: {{"score": 0.0, "A": 0.0, "B": 0.0, "C": 0.0, "D": 0.0, "weakest": "one short line on weakest check"}}
    """
    try:
        r = ai.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json")
        )
        return json.loads(r.text)
    except Exception:
        return {"score": 0, "A": 0, "B": 0, "C": 0, "D": 0, "weakest": "AI error"}

# --- ROLE 4: ENTRY CHECK (Strict Rule Gatekeeper) ---
def run_entry_check(sym, score_data):
    score = float(score_data.get("score", 0))
    checks = [float(score_data.get(k, 0)) for k in ["A", "B", "C", "D"]]
    lowest = min(checks)
    today_pnl = get_today_pnl_pct()
    pos_usd = DESK["bank"] * DESK["pos_size_pct"]

    if today_pnl <= DESK["daily_loss_limit"]:
        return False, pos_usd, f"NO: Daily loss limit hit ({today_pnl:.1f}% <= -20%). Halted until tomorrow."
    if len(open_positions) >= DESK["max_positions"]:
        return False, pos_usd, f"NO: Max {DESK['max_positions']} open positions reached."
    if score < 7.0:
        return False, pos_usd, f"NO: Score {score}/10 < 7.0."
    if lowest <= 0.0:
        return False, pos_usd, f"NO: At least one check scored 0 ({score_data.get('weakest')})."

    return True, pos_usd, f"YES: Score {score}/10, lowest {lowest}, size ${pos_usd:.2f} (20% bank)."

# --- EXECUTION (PAPER & REAL) ---
def send_tx(tx_bytes):
    enc = base58.b58encode(tx_bytes).decode("utf-8")
    r = requests.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [enc, {"skipPreflight": True}]}, timeout=10).json()
    return r["result"]

async def execute_order(action, mint, sym, mcap_sol, usd_amount, sell_pct=100, reason=""):
    sol_usd = get_sol_price_usd()
    sol_amount = usd_amount / sol_usd

    if DESK["paper"]:
        if action == "buy":
            if DESK["bank"] < usd_amount:
                return False
            DESK["bank"] -= usd_amount
            open_positions[mint] = {
                "sym": sym, "entry_mcap": mcap_sol, "high_mcap": mcap_sol,
                "invested_usd": usd_amount, "rem_usd": usd_amount,
                "tp1_done": False, "sl_pct": DESK["hard_sl_pct"], "opened_at": time.time()
            }
            tg(f"ENTRY [PAPER BUY] | {sym}\nSize: ${usd_amount:.2f} ({sol_amount:.3f} SOL)\nBank Left: ${DESK['bank']:.2f}\n{reason}")
        elif action == "sell" and mint in open_positions:
            pos = open_positions[mint]
            pnl_pct = ((mcap_sol - pos["entry_mcap"]) / pos["entry_mcap"]) * 100 if mcap_sol > 0 else 0
            sell_fraction = sell_pct / 100.0
            portion_cost = pos["rem_usd"] * sell_fraction
            returned_usd = portion_cost * (1 + pnl_pct / 100.0)
            profit_usd = returned_usd - portion_cost

            DESK["bank"] += returned_usd
            pos["rem_usd"] -= portion_cost

            if sell_pct >= 100 or pos["rem_usd"] <= 0.01:
                open_positions.pop(mint, None)
                DESK_LOG["closed"].append({"sym": sym, "pnl_usd": profit_usd, "pnl_pct": pnl_pct, "reason": reason})

            tg(f"EXIT REPORT | {sym} | SELL {sell_pct}% | MCap {mcap_sol:.1f} SOL | P&L: ${profit_usd:+.2f} ({pnl_pct:+.1f}%)\nReason: {reason} | Bank: ${DESK['bank']:.2f}")
        return True

    # REAL SOLANA EXECUTION
    if not kp:
        tg("Real trade blocked: SOLANA_PRIVATE_KEY missing.")
        return False
    try:
        p = {
            "publicKey": str(kp.pubkey()), "action": action, "mint": mint,
            "amount": round(sol_amount, 4) if action == "buy" else f"{sell_pct}%",
            "denominatedInSol": "true" if action == "buy" else "false",
            "slippage": 15, "priorityFee": 0.0005, "pool": "pump"
        }
        res = await asyncio.to_thread(requests.post, "https://pumpportal.fun", json=p, timeout=10)
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            stx = VersionedTransaction(tx.message, [kp])
            sig = await asyncio.to_thread(send_tx, bytes(stx))
w
