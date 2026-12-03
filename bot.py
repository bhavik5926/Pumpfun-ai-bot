import asyncio
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base58
import requests
import websockets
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
from marketing_agent import (
    generate_marketing_drafts,
    schedule_x_post,
    list_x_schedule,
    clear_x_schedule,
    load_schedule,
    save_schedule,
    run_due_x_slots,
)

PUMP_WS_URL = "wss://pumpportal.fun/api/data"
DEX_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEX_TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens"
GSHEET_WEBHOOK_URL = (os.getenv("GSHEET_WEBHOOK_URL") or "").strip()

PAPER_TRADE_SIZE_USD = 10.0
MIN_LIQUIDITY_USD = 5000.0
MIN_VOLUME_H1_USD = 2000.0
TP_PCT = 15.0
SL_PCT = -10.0
TRAIL_START_PCT = 8.0
TRAIL_GAP_PCT = 5.0
MAX_HOLD_SEC = 600
MAX_OPEN_POS = 3

watchlist = deque(maxlen=200)
seen_mints = set()
open_positions = []
closed_trades = []
pending_mkt_draft = None
tg_offset = 0
last_sync_ts = 0.0

DESK.setdefault("bank", 100.0)
DESK.setdefault("scanned", 0)
DESK.setdefault("paper", True)
DESK.setdefault("run", True)
DESK.setdefault("tilt", 0.0)
DESK.setdefault("wins", 0)
DESK.setdefault("losses", 0)
DESK.setdefault("killed", 0)
DESK.setdefault("skipped", 0)
DESK.setdefault("last_kill", None)


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    add_log(f"Health server listening on 0.0.0.0:{port}")


def get_current_today_pnl() -> float:
    try:
        val = today_pnl() if callable(today_pnl) else today_pnl
        return float(val or 0.0)
    except Exception:
        return 0.0


def sync_state_to_gsheet(force: bool = False):
    global last_sync_ts
    if not GSHEET_WEBHOOK_URL:
        return
    now = time.time()
    if not force and (now - last_sync_ts) < 30:
        return
    last_sync_ts = now
    payload = {
        "ok": True,
        "updated_ts": int(now),
        "state": {
            "bank": DESK.get("bank", 100.0),
            "scanned": DESK.get("scanned", 0),
            "wins": DESK.get("wins", 0),
            "losses": DESK.get("losses", 0),
            "killed": DESK.get("killed", 0),
            "skipped": DESK.get("skipped", 0),
            "last_kill": DESK.get("last_kill"),
            "tilt": DESK.get("tilt", 0.0),
            "today_pnl": get_current_today_pnl(),
            "open_positions": open_positions,
            "closed_trades": closed_trades[-100:],
            "x_schedule": load_schedule(),
        },
    }
    try:
        requests.post(GSHEET_WEBHOOK_URL, json=payload, timeout=12)
    except Exception:
        pass


def load_state_from_gsheet() -> bool:
    global today_pnl
    if not GSHEET_WEBHOOK_URL:
        return False
    try:
        r = requests.get(GSHEET_WEBHOOK_URL, timeout=12)
        if not r.ok:
            return False
        data = r.json()
        st = data.get("state") if isinstance(data, dict) else None
        if not st or not isinstance(st, dict):
            return False

        DESK["bank"] = float(st.get("bank", 100.0))
        DESK["scanned"] = int(st.get("scanned", 0))
        DESK["wins"] = int(st.get("wins", 0))
        DESK["losses"] = int(st.get("losses", 0))
        DESK["killed"] = int(st.get("killed", 0))
        DESK["skipped"] = int(st.get("skipped", 0))
        DESK["last_kill"] = st.get("last_kill")
        DESK["tilt"] = float(st.get("tilt", 0.0))

        if not callable(today_pnl):
            today_pnl = round(float(st.get("today_pnl", 0.0)), 2)

        loaded_open = st.get("open_positions")
        if isinstance(loaded_open, list):
            for p in loaded_open:
                p.setdefault("max_pnl_pct", 0.0)
            open_positions[:] = loaded_open

        loaded_closed = st.get("closed_trades")
        if isinstance(loaded_closed, list):
            closed_trades[:] = loaded_closed[-100:]

        loaded_sched = st.get("x_schedule")
        if isinstance(loaded_sched, list):
            save_schedule(loaded_sched)

        add_log(f"State restored from GSheet | Scan: {DESK['scanned']} | Bank: ${DESK['bank']:.2f}")
        return True
    except Exception:
        return False


def format_status() -> str:
    return (
        f"Bank: ${DESK['bank']:.2f} | Pos: {len(open_positions)} | "
        f"Watch: {len(watchlist)} | Scan: {DESK['scanned']} | "
        f"Paper: {DESK['paper']} | Run: {DESK['run']}"
    )


def format_open_positions() -> str:
    if not open_positions:
        return "Running Trades: None"
    now = time.time()
    lines = [f"Running Trades ({len(open_positions)}):"]
    for idx, pos in enumerate(open_positions, 1):
        entry = pos["entry_price"]
        cur = pos.get("last_price", entry)
        size = pos["size_usd"]
        pnl_pct = ((cur - entry) / entry * 100.0) if entry > 0 else 0.0
        pnl_usd = size * (pnl_pct / 100.0)
        peak_pct = pos.get("max_pnl_pct", 0.0)
        age = int(now - pos.get("opened_ts", now))
        lines.append(
            f"{idx}. {pos['symbol']} | Size:${size:.2f} | "
            f"In:${entry:.6f} -> Now:${cur:.6f} | "
            f"Live PnL:{pnl_usd:+.2f}$ ({pnl_pct:+.1f}%, Peak:{peak_pct:+.1f}%) | {age}s"
        )
    return "\n".join(lines)


def format_closed_list(limit: int = 10) -> str:
    if not closed_trades:
        return "Closed Trades: None yet."
    recent_closed = closed_trades[-limit:]
    lines = [f"Closed Trades (last {len(recent_closed)} of {len(closed_trades)}):"]
    for idx, tr in enumerate(reversed(recent_closed), 1):
        lines.append(
            f"{idx}. {tr['symbol']} | In:${tr['entry']:.6f} -> Out:${tr['exit']:.6f} | "
            f"PnL:{tr['pnl']:+.2f}$ ({tr['pnl_pct']:+.1f}%) | {tr['reason']} | {tr['ts']}"
        )
    return "\n".join(lines)


def record_closed_trade(pos: dict, exit_price: float, reason: str):
    global today_pnl
    entry_price = pos["entry_price"]
    size_usd = pos["size_usd"]
    pnl_pct = ((exit_price - entry_price) / entry_price * 100.0) if entry_price > 0 else 0.0
    pnl_usd = round(size_usd * (pnl_pct / 100.0), 2)

    DESK["bank"] = round(DESK["bank"] + size_usd + pnl_usd, 2)
    if pnl_usd >= 0:
        DESK["wins"] = DESK.get("wins", 0) + 1
    else:
        DESK["losses"] = DESK.get("losses", 0) + 1
        DESK["last_kill"] = f"{pos['symbol']} ({pnl_usd:+.2f}$)"

    if not callable(today_pnl):
        try:
            today_pnl = round(float(today_pnl or 0.0) + pnl_usd, 2)
        except Exception:
            pass

    ts_str = time.strftime("%H:%M:%S")
    trade_rec = {
        "mint": pos["mint"],
        "symbol": pos["symbol"],
        "entry": entry_price,
        "exit": exit_price,
        "size_usd": size_usd,
        "pnl": pnl_usd,
        "pnl_pct": pnl_pct,
        "reason": reason,
        "ts": ts_str,
    }
    closed_trades.append(trade_rec)
    if len(closed_trades) > 100:
        del closed_trades[:-100]

    add_log(f"Closed {pos['symbol']} ({reason}) PnL: {pnl_usd:+.2f}$ ({pnl_pct:+.1f}%)")


def evaluate_positions(price_map: dict):
    if not open_positions:
        return
    now = time.time()
    still_open = []
    any_closed = False
    for pos in open_positions:
        mint = pos["mint"]
        cur_price = price_map.get(mint, pos.get("last_price", pos["entry_price"]))
        pos["last_price"] = cur_price
        pnl_pct = (
            ((cur_price - pos["entry_price"]) / pos["entry_price"]) * 100.0
            if pos["entry_price"] > 0
            else 0.0
        )
        if pnl_pct > pos.get("max_pnl_pct", 0.0):
            pos["max_pnl_pct"] = pnl_pct

        age_sec = now - pos.get("opened_ts", now)
        peak_pnl = pos.get("max_pnl_pct", 0.0)
        trail_stop_pct = peak_pnl - TRAIL_GAP_PCT

        close_reason = None
        if pnl_pct >= TP_PCT:
            close_reason = "TP"
        elif peak_pnl >= TRAIL_START_PCT and pnl_pct <= trail_stop_pct:
            close_reason = "TSL"
        elif pnl_pct <= SL_PCT:
            close_reason = "SL"
        elif age_sec >= MAX_HOLD_SEC:
            close_reason = "TIME"

        if close_reason:
            any_closed = True
            record_closed_trade(pos, cur_price, close_reason)
            tg(
                f"CLOSED: {pos['symbol']} ({close_reason})\n"
                f"In: ${pos['entry_price']:.6f} -> Out: ${cur_price:.6f}\n"
                f"PnL: {pnl_pct:+.1f}% (Peak: {peak_pnl:+.1f}%) | Bank: ${DESK['bank']:.2f}"
            )
        else:
            still_open.append(pos)

    open_positions[:] = still_open
    if any_closed:
        sync_state_to_gsheet(force=True)


def maybe_open_paper_trade(pair: dict):
    if not DESK.get("paper", True) or not DESK.get("run", True):
        return
    if len(open_positions) >= MAX_OPEN_POS:
        return

    base = pair.get("baseToken") or {}
    mint = str(base.get("address") or "")
    symbol = str(base.get("symbol") or (mint[:6] if mint else "TKN"))
    if not mint or any(p.get("mint") == mint for p in open_positions):
        return

    try:
        price_usd = float(pair.get("priceUsd") or 0)
        liq_usd = float(((pair.get("liquidity") or {}).get("usd")) or 0)
        vol_h1 = float(((pair.get("volume") or {}).get("h1")) or 0)
    except Exception:
        return

    if price_usd <= 0:
        return
    if liq_usd < MIN_LIQUIDITY_USD or vol_h1 < MIN_VOLUME_H1_USD:
        DESK["skipped"] = DESK.get("skipped", 0) + 1
        return

    size_usd = min(PAPER_TRADE_SIZE_USD, float(DESK.get("bank", 0.0)))
    if size_usd < 1.0:
        return

    DESK["bank"] = round(DESK["bank"] - size_usd, 2)
    open_positions.append(
        {
            "mint": mint,
            "symbol": symbol,
            "entry_price": price_usd,
            "last_price": price_usd,
            "max_pnl_pct": 0.0,
            "size_usd": size_usd,
            "opened_ts": time.time(),
        }
    )
    msg = f"OPENED: {symbol} | Size: ${size_usd:.2f} @ ${price_usd:.6f}"
    add_log(msg)
    tg(msg)
    sync_state_to_gsheet(force=True)


def handle_tg_command(text: str, chat_id: str):
    global today_pnl, pending_mkt_draft
    if chat_id:
        DESK["last_chat_id"] = str(chat_id)
    cmd = (text or "").strip().split()[0].lower() if text else ""

    if cmd == "/status":
        tg(format_status(), chat_id)
    elif cmd in ("/open", "/pos"):
        tg(f"{format_status()}\n\n{format_open_positions()}", chat_id)
    elif cmd == "/closed":
        tg(format_closed_list(10), chat_id)
    elif cmd == "/review":
        try:
            killed = DESK.get("killed", 0)
            skipped = DESK.get("skipped", 0)
            wins = DESK.get("wins", 0)
            losses = DESK.get("losses", 0)
            pnl = get_current_today_pnl()
            last_kill = DESK.get("last_kill") or "None"
            recent = "\n".join(LOG[-5:]) if LOG else "No recent logs"
            tg(
                f"{format_status()}\n\n"
                f"REVIEW\n"
                f"Scanned:{DESK['scanned']} | Killed:{killed} | Skipped:{skipped} | "
                f"Closed:{wins}W/{losses}L ({pnl:+.2f})\n"
                f"Last Kill: {last_kill}\n\n"
                f"{format_open_positions()}\n\n"
                f"{format_closed_list(5)}\n\n"
                f"Recent:\n{recent}",
                chat_id,
            )
        except Exception as e:
            tg(f"{format_status()}\nReview err: {e}", chat_id)
    elif cmd in ("/pnl", "/setpnl"):
        parts = (text or "").strip().split()
        if len(parts) < 2:
            cur_pnl = get_current_today_pnl()
            tg(f"Today PnL: {cur_pnl:+.2f} | {format_status()}", chat_id)
            return
        try:
            val = float(parts[1].replace("$", "").strip())
            if callable(today_pnl):
                tg("today_pnl is callable; cannot overwrite.", chat_id)
                return
            today_pnl = round(val, 2)
            DESK["today_pnl"] = today_pnl
            sync_state_to_gsheet(force=True)
            tg(f"Today PnL updated to {today_pnl:+.2f} | {format_status()}", chat_id)
        except ValueError:
            tg("Usage: /pnl +12.50 or /pnl -4.20", chat_id)
    elif cmd == "/mktdraft":
        parts = (text or "").strip().split(maxsplit=1)
        topic = parts[1].strip() if len(parts) > 1 else "RICKSHAW"
        drafts = generate_marketing_drafts(topic=topic, style="street-funny")
        pending_mkt_draft = drafts
        tg(
            "X Draft Ready:\n\n"
            f"{drafts['x']}\n\n"
            "Schedule karne ke liye bhejein:\n"
            "/xsched 14:30 (ya apna HH:MM time)",
            chat_id,
        )
    elif cmd == "/xsched":
        parts = (text or "").strip().split(maxsplit=2)
        if len(parts) < 2:
            tg("Usage:\n/xsched 14:30 (last draft)\n/xsched 20:00 Your X post text", chat_id)
            return
        slot_time = parts[1].strip()
        post_txt = parts[2].strip() if len(parts) >= 3 else (
            pending_mkt_draft["x"] if pending_mkt_draft else ""
        )
        if not post_txt:
            tg("Pehle /mktdraft banayein ya /xsched HH:MM Post text likhein.", chat_id)
            return
        try:
            entry = schedule_x_post(slot_time, post_txt, repeat_daily=True)
            sync_state_to_gsheet(force=True)
            tg(
                f"X Slot Saved [{entry['time']} IST]:\n{entry['text']}",
                chat_id,
            )
        except ValueError as ve:
            tg(str(ve), chat_id)
    elif cmd == "/xlist":
        slots = list_x_schedule()
        if not slots:
            tg("Koi X schedule set nahi hai. /xsched HH:MM text bhejein.", chat_id)
            return
        lines = ["Scheduled X Slots (IST):"]
        for i, s in enumerate(slots, 1):
            lines.append(f"{i}. [{s['time']}] {s['text'][:70]}...")
        tg("\n".join(lines), chat_id)
    elif cmd == "/xclear":
        clear_x_schedule()
        sync_state_to_gsheet(force=True)
        tg("Saare X scheduled slots clear kar diye gaye.", chat_id)
    elif cmd == "/sync":
        sync_state_to_gsheet(force=True)
        tg(f"Synced to Google Sheet. {format_status()}", chat_id)
    elif cmd == "/start":
        DESK["run"] = True
        tg("Desk is running.", chat_id)
    elif cmd == "/stop":
        DESK["run"] = False
        tg("Desk paused.", chat_id)
    elif cmd == "/resetbank":
        DESK["bank"] = 100.0
        DESK["scanned"] = 0
        DESK["wins"] = 0
        DESK["losses"] = 0
        DESK["skipped"] = 0
        DESK["last_kill"] = None
        if not callable(today_pnl):
            today_pnl = 0.0
        if isinstance(positions, list):
            positions.clear()
        open_positions.clear()
        closed_trades.clear()
        watchlist.clear()
        seen_mints.clear()
        sync_state_to_gsheet(force=True)
        tg(f"Reset done & synced. {format_status()}", chat_id)
    elif cmd == "/tilt":
        DESK["tilt"] = round(DESK["tilt"] + 0.1, 2)
        tg(f"Tilt updated: {DESK['tilt']}", chat_id)
    elif cmd:
        tg(f"Unknown cmd. {format_status()}", chat_id)


async def tg_cmd_loop():
    global tg_offset
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("TG_LOOP: TELEGRAM_BOT_TOKEN is empty!", flush=True)
        return

    base_url = f"https://api.telegram.org/bot{token}"
    try:
        await asyncio.to_thread(
            requests.get,
            f"{base_url}/deleteWebhook",
            params={"drop_pending_updates": False},
            timeout=10,
        )
    except Exception as e:
        print(f"TG_LOOP deleteWebhook err: {e}", flush=True)

    print("TG_LOOP: Polling started.", flush=True)
    while True:
        try:
            resp = await asyncio.to_thread(
                requests.get,
                f"{base_url}/getUpdates",
                params={"offset": tg_offset, "timeout": 15},
                timeout=20,
            )
            if resp.status_code == 409:
                print("TG_LOOP: 409 Conflict (another bot instance is polling this token!)", flush=True)
                await asyncio.sleep(10)
                continue

            if not resp.ok:
                print(f"TG_LOOP HTTP {resp.status_code}: {resp.text[:120]}", flush=True)
                await asyncio.sleep(5)
                continue

            data = resp.json()
            if not data.get("ok"):
                print(f"TG_LOOP not ok: {data}", flush=True)
                await asyncio.sleep(5)
                continue

            results = data.get("result", [])
            for upd in results:
                tg_offset = upd["update_id"] + 1
                msg = upd.get("message") or upd.get("edited_message") or {}
                txt = msg.get("text", "")
                cid = str((msg.get("chat") or {}).get("id", ""))
                if txt:
                    print(f"TG_CMD [{cid}]: {txt}", flush=True)
                    handle_tg_command(txt, cid)
        except Exception as e:
            print(f"TG_LOOP exception: {e}", flush=True)
            await asyncio.sleep(5)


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
            async with websockets.connect(
                PUMP_WS_URL,
                ping_interval=20,
                ping_timeout=20,
                open_timeout=10,
            ) as ws:
                await ws.send(sub_payload)
                add_log("Pump WS connected.")
                async for raw in ws:
                    if not DESK["run"]:
                        continue
                    try:
                        payload = json.loads(raw)
                        mint = payload.get("mint") or payload.get("tokenAddress") or ""
                        sym = payload.get("symbol") or ""
                        if mint:
                            add_to_watchlist(str(mint), str(sym))
                    except Exception:
                        pass
        except Exception:
            await asyncio.sleep(30)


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
        except Exception:
            pass

    if not mints:
        return 0

    joined = ",".join(mints[:15])
    found = 0
    price_map = {}
    try:
        r = requests.get(f"{DEX_TOKENS_URL}/{joined}", timeout=12)
        if r.ok:
            pairs = (r.json() or {}).get("pairs") or []
            seen_in_batch = set()
            for p in pairs:
                base = p.get("baseToken") or {}
                addr = str(base.get("address") or "")
                if addr:
                    try:
                        px = float(p.get("priceUsd") or 0)
                        if px > 0 and addr not in price_map:
                            price_map[addr] = px
                    except Exception:
                        pass
                if addr and addr not in seen_in_batch:
                    seen_in_batch.add(addr)
                    found += 1
                    maybe_open_paper_trade(p)

            evaluate_positions(price_map)

            count_inc = len(seen_in_batch) if seen_in_batch else len(mints)
            DESK["scanned"] += count_inc
            add_log(
                f"Scan +{count_inc} | Total: {DESK['scanned']} | "
                f"Watch: {len(watchlist)} | SOL: ${sol_usd:.2f}"
            )
            sync_state_to_gsheet(force=False)
    except Exception:
        pass
    return found


async def dex_and_timer_loop():
    while True:
        try:
            if DESK["run"]:
                await asyncio.to_thread(scan_dex_batch)
            changed = await asyncio.to_thread(
                run_due_x_slots, DESK.get("last_chat_id", "")
            )
            if changed:
                await asyncio.to_thread(sync_state_to_gsheet, True)
        except Exception:
            pass
        await asyncio.sleep(10)


async def main():
    start_health_server()
    restored = await asyncio.to_thread(load_state_from_gsheet)
    status_prefix = "Restored from Sheet!" if restored else "Fresh Start!"
    tg(
        f"Hybrid Desk Online ({status_prefix})\n"
        f"{format_status()}\n"
        f"Cmds: /open /closed /review /pnl /mktdraft /xsched /xlist /xclear /sync /resetbank"
    )
    add_log(f"Hybrid Desk Online ({status_prefix})")
    await asyncio.gather(
        tg_cmd_loop(),
        pump_stream(),
        dex_and_timer_loop(),
    )


if __name__ == "__main__":
    asyncio.run(main())
