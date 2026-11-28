import asyncio
import json
import os
import requests
import websockets
import base58
from openai import OpenAI
from dotenv import load_dotenv
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction
from solana.rpc.api import Client as SolanaClient

load_dotenv()

# --- ENVIRONMENT VARIABLES ---
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID"))
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY") # Base58 format (Phantom se export kiya hua)
RPC_URL = os.getenv("RPC_URL", "https://solana.com")

# --- DYNAMIC SETTINGS (Telegram se change ho sakti hain) ---
CONFIG = {
    "paper_trading": True,      # /mode live ya /mode paper se badlein
    "bot_running": True,        # /start ya /stop se control karein
    "buy_amount_sol": 0.05,     # /amount 0.1 se badlein
    "take_profit": 100.0,       # /tp 150 (150% profit par sell)
    "stop_loss": -25.0,         # /sl -20 (-20% loss par sell)
    "trailing_stop": 15.0       # Peak se 15% neeche aane par sell
}

ai_client = OpenAI(api_key=OPENAI_API_KEY)
solana_client = SolanaClient(RPC_URL)
active_trades = {} # {mint: {"symbol": str, "entry": float, "peak": float, "tokens": float}}

# Wallet Setup (Agar Private Key di gayi hai)
wallet_keypair = None
if SOLANA_PRIVATE_KEY:
    try:
        wallet_keypair = Keypair.from_bytes(base58.b58decode(SOLANA_PRIVATE_KEY))
    except Exception as e:
        print("Wallet Key Error:", e)

# --- 1. TELEGRAM MESSAGING & REMOTE COMMANDS ---
def send_tg(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(msg)
        return
    url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg, "parse_mode": "Markdown"}, timeout=5)
    except Exception as e:
        print("TG Send Error:", e)

async def telegram_command_listener():
    """Telegram se commands receive karke settings badalne wala loop"""
    last_update_id = 0
    url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/getUpdates"
    
    while True:
        try:
            res = await asyncio.to_thread(requests.get, url, params={"offset": last_update_id + 1, "timeout": 10}, timeout=15)
            data = res.json()
            for update in data.get("result", []):
                last_update_id = update["update_id"]
                msg = update.get("message", {})
                chat_id = str(msg.get("chat", {}).get("id"))
                text = msg.get("text", "").strip()

                # Sirf aapke Chat ID ki commands accept karega (Security)
                if chat_id != TELEGRAM_CHAT_ID or not text.startswith("/"):
                    continue

                parts = text.split()
                cmd = parts[0].lower()

                if cmd == "/status":
                    mode = "🟡 PAPER" if CONFIG["paper_trading"] else "🟢 LIVE REAL"
                    state = "▶️ RUNNING" if CONFIG["bot_running"] else "⏸ STOPPED"
                    status_msg = (
                        f"📊 *BOT STATUS*\n"
                        f"State: {state} | Mode: {mode}\n"
                        f"Buy Amount: `{CONFIG['buy_amount_sol']} SOL`\n"
                        f"Take Profit: `+{CONFIG['take_profit']}%`\n"
                        f"Stop Loss: `{CONFIG['stop_loss']}%`\n"
                        f"Trailing SL: `{CONFIG['trailing_stop']}%`\n"
                        f"Active Trades: `{len(active_trades)}`"
                    )
                    send_tg(status_msg)

                elif cmd == "/tp" and len(parts) > 1:
                    CONFIG["take_profit"] = float(parts[1])
                    send_tg(f"✅ Take Profit updated to *+{CONFIG['take_profit']}%*")

                elif cmd == "/sl" and len(parts) > 1:
                    val = float(parts[1])
                    CONFIG["stop_loss"] = -abs(val) # Hamesha negative rahega
                    send_tg(f"✅ Stop Loss updated to *{CONFIG['stop_loss']}%*")

                elif cmd == "/amount" and len(parts) > 1:
                    CONFIG["buy_amount_sol"] = float(parts[1])
                    send_tg(f"✅ Buy Amount updated to *{CONFIG['buy_amount_sol']} SOL*")

                elif cmd == "/mode" and len(parts) > 1:
                    if parts[1].lower() == "live":
                        if not wallet_keypair:
                            send_tg("❌ Error: `SOLANA_PRIVATE_KEY` set nahi hai!")
                        else:
                            CONFIG["paper_trading"] = False
                            send_tg("🚨 *LIVE TRADING ACTIVATED!* Real SOL use hoga.")
                    else:
                        CONFIG["paper_trading"] = True
                        send_tg("🟡 *PAPER TRADING ACTIVATED!* Safe simulation mode.")

                elif cmd == "/stop":
                    CONFIG["bot_running"] = False
                    send_tg("⏸ Bot scanning paused. Active trades monitor hote rahenge.")

                elif cmd == "/start":
                    CONFIG["bot_running"] = True
                    send_tg("▶️ Bot scanning resumed!")

                elif cmd == "/sellall":
                    send_tg("🚨 Emergency Selling all active positions...")
                    for mint in list(active_trades.keys()):
                        await execute_trade("sell", mint, active_trades[mint]["symbol"], 0, "Manual /sellall")

        except Exception as e:
            await asyncio.sleep(3)
        await asyncio.sleep(1)

# --- 2. REAL & PAPER TRADE EXECUTION (PumpPortal Local API) ---
async def execute_trade(action, mint, symbol, current_mcap, reason=""):
    if CONFIG["paper_trading"]:
        if action == "buy":
            active_trades[mint] = {"symbol": symbol, "entry": current_mcap, "peak": current_mcap}
            send_tg(f"🟡 *[PAPER BUY]* {symbol}\nMCap: `{current_mcap:.2f} SOL`\nReason: {reason}")
        elif action == "sell" and mint in active_trades:
            entry = active_trades[mint]["entry"]
            pnl = ((current_mcap - entry) / entry) * 100 if current_mcap > 0 else 0
            del active_trades[mint]
            send_tg(f"🟡 *[PAPER SELL]* {symbol}\nPnL: *{pnl:.2f}%*\nReason: {reason}")
        return True

    # REAL BLOCKCHAIN EXECUTION
    if not wallet_keypair:
        send_tg("❌ Real Trade Failed: Wallet key missing.")
        return False

    try:
        payload = {
            "publicKey": str(wallet_keypair.pubkey()),
            "action": action, # "buy" ya "sell"
            "mint": mint,
            "amount": CONFIG["buy_amount_sol"] if action == "buy" else "100%", # Sell par 100% tokens bechega
            "denominatedInSol": "true" if action == "buy" else "false",
            "slippage": 15,      # Meme coins ke liye 15% slippage
            "priorityFee": 0.0005, # Fast execution ke liye priority fee
            "pool": "pump"
        }
        res = await asyncio.to_thread(requests.post, "https://pumpportal.fun", json=payload, timeout=10)
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            signed_tx = VersionedTransaction(tx.message, [wallet_keypair])
            tx_sig = solana_client.send_raw_transaction(bytes(signed_tx)).value
            
            if action == "buy":
                active_trades[mint] = {"symbol": symbol, "entry": current_mcap, "peak": current_mcap}
                send_tg(f"🟢 *[REAL BUY]* {symbol}\nTx: [Solscan](https://solscan.io{tx_sig})\nReason: {reason}")
            else:
                if mint in active_trades:
                    del active_trades[mint]
                send_tg(f"🔴 *[REAL SELL]* {symbol}\nTx: [Solscan](https://solscan.io{tx_sig})\nReason: {reason}")
            return True
        else:
            send_tg(f"❌ Trade API Error ({symbol}): {res.text}")
            return False
    except Exception as e:
        send_tg(f"❌ Blockchain Tx Error ({symbol}): {str(e)}")
        return False

# --- 3. SECURITY & AI ANALYSIS ---
def analyze_token(data):
    mint = data.get("mint")
    try:
        rug = requests.get(f"https://rugcheck.xyz{mint}/report/summary", timeout=4).json()
        risk_score = rug.get("score", 1000)
        if risk_score > 500:
            return {"action": "SKIP", "confidence": 0, "reason": "High RugCheck Risk"}
    except:
        return {"action": "SKIP", "confidence": 0, "reason": "RugCheck Failed"}

    prompt = f"""
    Analyze this Pump.fun token for a quick momentum trade.
    Name: {data.get('name')} ({data.get('symbol')})
    MarketCap (SOL): {data.get('marketCapSol')}
    Dev Initial Buy (SOL): {data.get('initialBuy')}
    Twitter: {bool(data.get('twitter'))}, Telegram: {bool(data.get('telegram'))}
    
    Skip if Dev bought > 4 SOL. Respond ONLY in JSON:
    {{"action": "BUY" or "SKIP", "confidence": 0-100, "reason": "max 10 words"}}
    """
    try:
        res = ai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"}
        )
        return json.loads(res.choices.message.content)
    except:
        return {"action": "SKIP", "confidence": 0, "reason": "AI Error"}

# --- 4. MAIN WEBSOCKET LISTENER (New Tokens + Live Price Monitor) ---
async def pumpfun_stream():
    uri = "wss://pumpportal.fun/api/data"
    send_tg("🤖 *AI Bot Online!* Commands: `/status`, `/tp`, `/sl`, `/mode live`, `/sellall`")

    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"method": "subscribeNewToken"}))

        while True:
            try:
                msg = await ws.recv()
                data = json.loads(msg)
                tx_type = data.get("txType")
                mint = data.get("mint")

                # A. Naya Token Launch Hua
