import asyncio
import json
import os
import time
import base58
import requests
import websockets
from collections import deque
from solders.transaction import VersionedTransaction
from desk import (
    DESK,
    LOG,
    ai,
    positions,
    kp,
    TG_BASE,
    tg,
    today_pnl,
    get_sol_usd,
    add_log,
)

PUMP_WS_URL = "wss://pumpportal.fun/api/data"
DEX_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEX_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens"

watchlist = deque(maxlen=200)
seen_mints = set()
tg_offset = 0


def format_status() -> str:
    return (
        f"Bank: ${DESK['bank']:.2f} | Pos: {len(positions)} | "
        f"Watch: {len(watchlist)} | Scan: {DESK['scanned']} | "
        f"Paper: {DESK['paper']} | Run: {DESK['run']}"
    )


def handle_tg_command(text: str, chat_id: str):
    if chat_id:
        DESK["last_chat_id"] = str(chat_id)
    cmd = (text or "").strip().split()[0].lower() if text else ""

    if cmd == "/status":
        tg(format_status(), chat_id)
    elif cmd == "/review":
        recent = "\n".join(LOG[-5:]) if LOG else "No recent logs"
        tg(f"{format_status()}\n\nRecent:\n{recent}", chat_id)
    elif cmd == "/start":
        DESK["run"] = True
        tg("Desk is running.", chat_id)
    elif cmd == "/stop":
        DESK["run"] = False
        tg("Desk paused.", chat_id)
    elif cmd == "/resetbank":
        DESK["bank"] = 100.0
        DESK["scanned"] = 0
        positions.clear()
        watchlist.clear()
        seen_mints.clear()
        tg(f"Reset done. {format_status()}", chat_id)
    elif cmd == "/tilt":
        DESK["tilt"] = round(DESK["tilt"] + 0.1, 2)
        tg(f"Tilt updated: {DESK['tilt']}", chat_id)
    elif cmd:
        tg(f"Unknown cmd. {format_status()}", chat_id)


async def tg_cmd_loop():
    global tg_offset
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        add_log("TELEGRAM_BOT_TOKEN missing; TG polling skipped.")
        return

    base_url = f"https://api.telegram.org/bot{token}"
    while True:
        try:
            resp = await asyncio.to_thread(
                requests.get,
                f"{base_url}/getUpdates",
                params={"offset": tg_offset, "timeout": 15},
                timeout=25,
            )
            if not resp.ok:
                add_log(f"TG getUpdates Error: {resp.status_code} {resp.text[:160]}")
                await asyncio.sleep(5)
                continue

            data = resp.json()
            if not data.get("ok"):
                add_log(f"TG getUpdates Error: {data}")
                await asyncio.sleep(5)
                continue

            for upd in data.get("result", []):
                tg_offset = upd["update_id"] + 1
                msg = upd.get("message") or upd.get("edited_message") or {}
                txt = msg.get("text", "")
                cid = str((msg.get("chat") or {}).get("id", ""))
                if txt:
                    handle_tg_command(txt, cid)
        except Exception as e:
            add_log(f"TG Loop Err: {e}")
            await asyncio.sleep(4)


def add_to_watchlist(mint: str, symbol: str = ""):
    if not mint or mint in seen_mints:
        return
    seen_mints.add(mint)
    if len(seen_mints) > 2000:
        seen_mints.clear()
        seen_mints.add(mint)
    watchlist.append({"mint": mint, "symbol": symbol, "ts": time.time()})


async def pump_stream():
    sub_payload = json.dumps({"method": "subscribeNewToken"})
    while True:
        try:
            async with websockets.connect(PUMP_WS_URL, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(sub_payload)
                add_log("Pump WS connected & subscribed.")
                async for raw in ws:
                    if not DESK["run"]:
                        continue
                    try:
                        payload = json.loads(raw)
                        mint = payload.get("mint") or payload.get("tokenAddress") or ""
                        sym = payload.get("symbol") or ""
                        if mint:
                            add_to_watchlist(str(mint), str(sym))
                    except Exception as e:
                        add_log(f"WS Parse Err: {e}")
        except Exception as e:
            add_log(f"Pump WS Err: {e}")
            await asyncio.sleep(4)


def scan_dex_batch():
    sol_usd = get_sol_usd()
    mints = [item["mint"] for item in list(watchlist)[-15:]]

    if not mints:
        try:
            r = requests.get(DEX_PROFILES_URL, timeout=10)
            if r.ok and isinstance(r.json(), list):
                for item in r.json():
                    if item.get("chainId") == "solana" and item.get("tokenAddress"):
                        add_to_watchlist(item["tokenAddress"], "")
                mints = [item["mint"] for item in list(watchlist)[-15:]]
        except Exception as e:
            add_log(f"Dex Profiles Err: {e}")

    if not mints:
        return 0

    joined = ",".join(mints[:15])
    found = 0
    try:
        r = requests.get(f"{DEX_TOKENS_URL}/{joined}", timeout=12)
        if r.ok:
            pairs = (r.json() or {}).get("pairs") or []
            seen_in_batch = set()
            for p in pairs:
                base = p.get("baseToken") or {}
                addr = base.get("address") or ""
                if addr and addr not in seen_in_batch:
                    seen_in_batch.add(addr)
                    found += 1
            DESK["scanned"] += len(seen_in_batch) if seen_in_batch else len(mints)
            add_log(
                f"Scanned +{len(seen_in_batch) if seen_in_batch else len(mints)} "
                f"(Total Scan: {DESK['scanned']}, Watch: {len(watchlist)}, SOL: ${sol_usd:.2f})"
            )
    except Exception as e:
        add_log(f"Dex Tokens Err: {e}")
    return found


async def dex_and_timer_loop():
    while True:
        try:
            if DESK["run"]:
                await asyncio.to_thread(scan_dex_batch)
        except Exception as e:
            add_log(f"Timer Loop Err: {e}")
        await asyncio.sleep(10)


async def main():
    tg(f"Hybrid Desk Online v2! Bank: ${DESK['bank']:.2f} | Commands: /status /review /tilt /resetbank")
    add_log("Hybrid Desk Online v2!")
    await asyncio.gather(
        tg_cmd_loop(),
        pump_stream(),
        dex_and_timer_loop(),
    )


if __name__ == "__main__":
    asyncio.run(main())
