import asyncio
import json
import os
import requests
import websockets
import base58
from google import genai
from google.genai import types
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

# --- ENVIRONMENT VARIABLES ---
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID"))
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY")
RPC_URL = os.getenv("RPC_URL", "https://solana.com")

# --- DYNAMIC SETTINGS ---
CONFIG = {
    "paper_trading": True,      # /mode live ya /mode paper
    "bot_running": True,        # /start ya /stop
    "buy_amount_sol": 0.05,     # /amount 0.1
    "take_profit": 100.0,       # /tp 150
    "stop_loss": -25.0,         # /sl 20
    "trailing_stop": 15.0       # Peak se 15% neeche aane par sell
}

# --- VIRTUAL DEMO WALLET STATS ---
DEMO_WALLET = {
    "starting_balance": 10.0,
    "balance": 10.0,
    "wins": 0,
    "losses": 0,
    "total_trades": 0
}

ai_client = genai.Client(api_key=GEMINI_API_KEY)
active_trades = {}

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
                        f"Active Trades: `{len(active_trades)}`"
                    )
                    send_tg(status_msg)

                elif cmd == "/pnl":
                    net_profit = DEMO_WALLET["balance"] - DEMO_WALLET["starting_balance"]
                    win_rate = (DEMO_WALLET["wins"] / DEMO_WALLET["total_trades"] * 100) if DEMO_WALLET["total_trades"] > 0 else 0
                    pnl_msg = (
                        f"💰 *DEMO WALLET REPORT*\n"
                        f"Starting Balance: `{DEMO_WALLET['starting_balance']:.2f} SOL`\n"
                        f"Current Balance: `{DEMO_WALLET['balance']:.4f} SOL`\n"
                        f"Net Profit/Loss: `{net_profit:+.4f} SOL`\n"
                        f"Total Trades: `{DEMO_WALLET['total_trades']}` (Wins: {DEMO_WALLET['wins']} | Losses: {DEMO_WALLET['losses']})\n"
                        f"Win Rate: `{win_rate:.1f}%`"
                    )
                    send_tg(pnl_msg)

                elif cmd == "/resetdemo":
                    DEMO_WALLET.update({"balance": 10.0, "wins": 0, "losses": 0, "total_trades": 0})
                    active_trades.clear()
                    send_tg("🔄 Demo Wallet reset to *10.00 SOL*!")

                elif cmd == "/tp" and len(parts) > 1:
                    CONFIG["take_profit"] = float(parts[1])
                    send_tg(f"✅ Take Profit updated to *+{CONFIG['take_profit']}%*")

                elif cmd == "/sl" and len(parts) > 1:
                    CONFIG["stop_loss"] = -abs(float(parts[1]))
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
                    send_tg("⏸ Bot scanning paused.")

                elif cmd == "/start":
                    CONFIG["bot_running"] = True
                    send_tg("▶️ Bot scanning resumed!")

                elif cmd == "/sellall":
                    send_tg("🚨 Emergency Selling all active positions...")
                    for mint in list(active_trades.keys()):
                        await execute_trade("sell", mint, active_trades[mint]["symbol"], active_trades[mint]["entry"], "Manual /sellall")

        except Exception:
            await asyncio.sleep(3)
        await asyncio.sleep(1)

# --- 2. DIRECT RPC TRANSACTION HELPER (No solana-py needed) ---
def send_solana_tx(tx_bytes):
    encoded_tx = base58.b58encode(tx_bytes).decode("utf-8")
    rpc_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "sendTransaction",
        "params": [encoded_tx, {"skipPreflight": True, "maxRetries": 3}]
    }
    res = requests.post(RPC_URL, json=rpc_payload, timeout=10).json()
    if "result" in res:
        return res["result"]
    raise Exception(res.get("error", "Unknown RPC Error"))

# --- 3. REAL & PAPER TRADE EXECUTION ---
async def execute_trade(action, mint, symbol, current_mcap, reason=""):
    buy_amt = CONFIG["buy_amount_sol"]

    if CONFIG["paper_trading"]:
        if action == "buy":
            if DEMO_WALLET["balance"] < buy_amt:
                send_tg("⚠️ *Demo Balance Low!* Trade skipped. `/resetdemo` use karein.")
                return False
            DEMO_WALLET["balance"] -= buy_amt
            active_trades[mint] = {"symbol": symbol, "entry": current_mcap, "peak": current_mcap, "invested": buy_amt}
            send_tg(f"🟡 *[PAPER BUY]* {symbol}\nInvested: `{buy_amt} SOL`\nDemo Balance: `{DEMO_WALLET['balance']:.4f} SOL`\nReason: {reason}")
        
        elif action == "sell" and mint in active_trades:
            trade = active_trades.pop(mint)
            entry = trade["entry"]
            invested = trade["invested"]
            pnl_pct = ((current_mcap - entry) / entry) * 100 if current_mcap > 0 else 0
            returned_sol = invested * (1 + (pnl_pct / 100))
            profit_sol = returned_sol - invested

            DEMO_WALLET["balance"] += returned_sol
            DEMO_WALLET["total_trades"] += 1
            if profit_sol >= 0:
                DEMO_WALLET["wins"] += 1
            else:
                DEMO_WALLET["losses"] += 1

            send_tg(
                f"🟡 *[PAPER SELL]* {symbol}\n"
                f"PnL: *{pnl_pct:+.2f}%* (`{profit_sol:+.4f} SOL`)\n"
                f"New Balance: `{DEMO_WALLET['balance']:.4f} SOL`\n"
                f"Reason: {reason}"
            )
        return True

    # REAL BLOCKCHAIN EXECUTION
    if not wallet_keypair:
        send_tg("❌ Real Trade Failed: Wallet key missing.")
        return False

    try:
        payload = {
            "publicKey": str(wallet_keypair.pubkey()),
            "action": action,
            "mint": mint,
            "amount": buy_amt if action == "buy" else "100%",
            "denominatedInSol": "true" if action == "buy" else "false",
            "slippage": 15,
            "priorityFee": 0.0005,
            "pool": "pump"
        }
        res = await asyncio.to_thread(requests.post, "https://pumpportal.fun", json=payload, timeout=10)
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            signed_tx = VersionedTransaction(tx.message, [wallet_keypair])
            tx_sig = await asyncio.to_thread(send_solana_tx, bytes(signed_tx))
            
            if action == "buy":
                active_trades[mint] = {"symbol": symbol, "entry": current_mcap, "peak": current_mcap, "invested": buy_amt}
                send_tg(f"🟢 *[REAL BUY]* {symbol}\nTx: [Solscan](https://solscan.io{tx_sig})\nReason: {reason}")
            else:
                active_trades.pop(mint, None)
                send_tg(f"🔴 *[REAL SELL]* {symbol}\nTx: [Solscan](https://solscan.io{tx_sig})\nReason: {reason}")
            return True
        else:
            send_tg(f"❌ Trade API Error ({symbol}): {res.text}")
            return False
    except Exception as e:
        send_tg(f"❌ Blockchain Tx Error ({symbol}): {str(e)}")
        return False

# --- 4. SECURITY & FREE GEMINI AI ANALYSIS ---
def analyze_token(data):
    mint = data.get("mint")
    try:


