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

# Dono naam support karega (GEMINI_API_KEY ya GOOGLE_API_KEY)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("9029019542:AAF049dA7lgUFZ-AVh-AdDZAiphI2HYelX0")
TELEGRAM_CHAT_ID = str(os.getenv("8466057689", ""))
SOLANA_PRIVATE_KEY = os.getenv("SOLANA_PRIVATE_KEY")
RPC_URL = os.getenv("RPC_URL", "https://solana.com")

CONFIG = {
    "paper": True, "running": True, "amount": 0.05,
    "tp": 100.0, "sl": -25.0, "trail": 15.0
}
DEMO = {"start": 10.0, "bal": 10.0, "w": 0, "l": 0}

ai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
trades = {}
kp = Keypair.from_bytes(base58.b58decode(SOLANA_PRIVATE_KEY)) if SOLANA_PRIVATE_KEY else None

async def web_server():
    async def handle(reader, writer):
        await reader.read(1024)
        response = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 14\r\n\r\nBot is Running"
        writer.write(response)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    port = int(os.environ.get("PORT", 10000))
    server = await asyncio.start_server(handle, "0.0.0.0", port)
    async with server:
        await server.serve_forever()

def tg(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("MISSING TG TOKEN OR CHAT ID!")
        return
    try:
        r = requests.post(
            f"https://telegram.org{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": msg},
            timeout=5
        )
        print("TG API Response:", r.status_code, r.text)
    except Exception as e:
        print("TG Send Error:", e)

async def tg_cmd():
    uid = 0
    url = f"https://telegram.org{TELEGRAM_BOT_TOKEN}/getUpdates"
    while True:
        try:
            res = await asyncio.to_thread(requests.get, url, params={"offset": uid + 1, "timeout": 10}, timeout=15)
            for u in res.json().get("result", []):
                uid = u["update_id"]
                m = u.get("message", {})
                if str(m.get("chat", {}).get("id")) != TELEGRAM_CHAT_ID:
                    continue
                t = m.get("text", "").strip().split()
                if not t:
                    continue
                c = t.lower()
                if c == "/status":
                    tg(f"Run:{CONFIG['running']} | Paper:{CONFIG['paper']} | Amt:{CONFIG['amount']} | TP:+{CONFIG['tp']}% | SL:{CONFIG['sl']}% | Open:{len(trades)}")
                elif c == "/pnl":
                    tg(f"Bal: {DEMO['bal']:.4f} SOL (Net: {DEMO['bal']-10:+.4f}) | W:{DEMO['w']} L:{DEMO['l']}")
                elif c == "/resetdemo":
                    DEMO.update({"bal": 10.0, "w": 0, "l": 0})
                    trades.clear()
                    tg("Demo reset to 10.0 SOL")
                elif c == "/tp" and len(t) > 1:
                    CONFIG["tp"] = float(t)
                    tg(f"TP set to +{CONFIG['tp']}%")
                elif c == "/sl" and len(t) > 1:
                    CONFIG["sl"] = -abs(float(t))
                    tg(f"SL set to {CONFIG['sl']}%")
                elif c == "/amount" and len(t) > 1:
                    CONFIG["amount"] = float(t)
                    tg(f"Amount set to {CONFIG['amount']} SOL")
                elif c == "/mode" and len(t) > 1:
                    CONFIG["paper"] = (t.lower() != "live")
                    tg(f"Paper Mode: {CONFIG['paper']}")
                elif c == "/stop":
                    CONFIG["running"] = False
                    tg("Bot Paused")
                elif c == "/start":
                    CONFIG["running"] = True
                    tg("Bot Running")
                elif c == "/sellall":
                    for mint in list(trades.keys()):
                        await trade_exec("sell", mint, trades[mint]["sym"], trades[mint]["entry"], "SellAll")
        except Exception:
            await asyncio.sleep(3)
        await asyncio.sleep(1)

def send_tx(tx_bytes):
    enc = base58.b58encode(tx_bytes).decode("utf-8")
    r = requests.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [enc, {"skipPreflight": True}]}, timeout=10).json()
    return r["result"]

async def trade_exec(act, mint, sym, mcap, rsn=""):
    amt = CONFIG["amount"]
    if CONFIG["paper"]:
        if act == "buy":
            if DEMO["bal"] < amt:
                return False
            DEMO["bal"] -= amt
            trades[mint] = {"sym": sym, "entry": mcap, "peak": mcap, "inv": amt}
            tg(f"[PAPER BUY] {sym} | Bal: {DEMO['bal']:.3f} SOL | {rsn}")
        elif act == "sell" and mint in trades:
            tr = trades.pop(mint)
            pnl = ((mcap - tr["entry"]) / tr["entry"]) * 100 if mcap > 0 else 0
            ret = tr["inv"] * (1 + pnl / 100)
            DEMO["bal"] += ret
            DEMO["w" if ret >= tr["inv"] else "l"] += 1
            tg(f"[PAPER SELL] {sym} | PnL: {pnl:+.1f}% | Bal: {DEMO['bal']:.3f} SOL | {rsn}")
        return True

    if not kp:
        return False
    try:
        p = {"publicKey": str(kp.pubkey()), "action": act, "mint": mint, "amount": amt if act == "buy" else "100%",
             "denominatedInSol": "true" if act == "buy" else "false", "slippage": 15, "priorityFee": 0.0005, "pool": "pump"}
        res = await asyncio.to_thread(requests.post, "https://pumpportal.fun", json=p, timeout=10)
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            stx = VersionedTransaction(tx.message, [kp])
            sig = await asyncio.to_thread(send_tx, bytes(stx))
            if act == "buy":
                trades[mint] = {"sym": sym, "entry": mcap, "peak": mcap, "inv": amt}
                tg(f"[REAL BUY] {sym} | https://solscan.io{sig}")
            else:
                trades.pop(mint, None)
                tg(f"[REAL SELL] {sym} | {rsn} | https://solscan.io{sig}")
            return True
    except Exception as e:
        tg(f"Tx Error: {e}")
    return False

def ai_check(d):
    if not ai:
        return {"action": "SKIP", "conf": 0, "reason": "No API Key"}
    try:
        rug = requests.get(f"https://rugcheck.xyz{d.get('mint')}/report/summary", timeout=4).json()
        if rug.get("score", 1000) > 500:
            return {"action": "SKIP", "conf": 0, "reason": "Rug Risk"}
    except Exception:
        return {"action": "SKIP", "conf": 0, "reason": "Rug Fail"}

    q = f"Analyze Pump.fun token: {d.get('name')} ({d.get('symbol')}), MCap:{d.get('marketCapSol')}, DevBuy:{d.get('initialBuy')}. Skip if DevBuy>4. Reply JSON: {{\"action\":\"BUY\" or \"SKIP\", \"conf\":0-100, \"reason\":\"short\"}}"
    try:
        r = ai.models.generate_content(model="gemini-2.5-flash", contents=q, config=types.GenerateContentConfig(response_mime_type="application/json"))
        return json.loads(r.text)
    except Exception:
        return {"action": "SKIP", "conf": 0, "reason": "AI Err"}

async def stream():
    status = "AI Ready" if ai else "WARNING: GEMINI_API_KEY Missing in Render!"
    tg(f"Bot Online! ({status}) | Demo: 10.0 SOL | Commands: /pnl /status /tp /sl /resetdemo")
    async with websockets.connect("wss://pumpportal.fun/api/data") as ws:
        await ws.send(json.dumps({"method": "subscribeNewToken"}))
        while True:
            try:
                d = json.loads(await ws.recv())
                tx, mint = d.get("txType"), d.get("mint")
                if tx == "create" and CONFIG["running"] and len(trades) < 3:
                    dec = await asyncio.to_thread(ai_check, d)
                    if dec.get("action") == "BUY" and dec.get("conf", 0) >= 75:
                        if await trade_exec("buy", mint, d.get("symbol"), float(d.get("marketCapSol", 30)), dec.get("reason", "")):
                            await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": [mint]}))
                    await asyncio.sleep(4)
                elif tx in ["buy", "sell"] and mint in trades:
                    mc = float(d.get("marketCapSol", 0))
                    if mc <= 0:
                        continue
                    tr = trades[mint]
                    tr["peak"] = max(tr["peak"], mc)
                    pnl = ((mc - tr["entry"]) / tr["entry"]) * 100
                    drop = ((tr["peak"] - mc) / tr["peak"]) * 100
                    if pnl >= CONFIG["tp"] or pnl <= CONFIG["sl"] or (pnl > 20 and drop >= CONFIG["trail"]):
                        await trade_exec("sell", mint, tr["sym"], mc, f"Exit {pnl:+.1f}%")
                        await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": [mint]}))
            except Exception:
                await asyncio.sleep(2)

async def main():
    await asyncio.gather(web_server(), tg_cmd(), stream())

if __name__ == "__main__":
    asyncio.run(main())
