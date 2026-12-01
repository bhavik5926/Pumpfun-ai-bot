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
    run_killer,
    run_scorer,
    entry_check,
    save_state,
    load_state,
    RPC_URL,
    TELEGRAM_CHAT_ID,
)

watchlist = {}
seen_dex = set()
seen_dex_order = deque(maxlen=5000)


def mark_seen_dex(addr):
    if addr in seen_dex:
        return
    if len(seen_dex_order) == seen_dex_order.maxlen:
        oldest = seen_dex_order[0]
        seen_dex.discard(oldest)
    seen_dex_order.append(addr)
    seen_dex.add(addr)


async def web_server():
    async def handle(r, w):
        await r.read(1024)
        body = b"Desk is Active (v2)"
        w.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        await w.drain()
        w.close()

    srv = await asyncio.start_server(handle, "0.0.0.0", int(os.environ.get("PORT", 10000)))
    async with srv:
        await srv.serve_forever()


async def exec_order(act, mint, sym, mc_usd, usd_amt, sell_pct=100, rsn="", src="PUMP"):
    sol_usd = get_sol_usd()
    sol_amt = usd_amt / sol_usd if sol_usd > 0 else 0.0

    if DESK["paper"]:
        if act == "buy":
            if DESK["bank"] < usd_amt or usd_amt <= 0 or mc_usd <= 0:
                return False
            DESK["bank"] -= usd_amt
            positions[mint] = {
                "sym": sym,
                "entry": mc_usd,
                "cur": mc_usd,
                "high": mc_usd,
                "rem": usd_amt,
                "tp1": False,
                "sl": DESK["sl"],
                "t": time.time(),
                "src": src,
            }
            save_state()
            tg(f"ENTRY [{src} PAPER] | {sym} | ${usd_amt:.2f} | Bank: ${DESK['bank']:.2f} | {rsn}")
            return True

        if act == "sell" and mint in positions:
            p = positions[mint]
            pnl = ((mc_usd - p["entry"]) / p["entry"]) * 100.0 if p["entry"] > 0 and mc_usd > 0 else 0.0
            cost = p["rem"] * (sell_pct / 100.0)
            ret = max(0.0, cost * (1.0 + pnl / 100.0))
            prof = ret - cost
            DESK["bank"] += ret
            p["rem"] = max(0.0, p["rem"] - cost)
            if sell_pct >= 100 or p["rem"] <= 0.01:
                positions.pop(mint, None)
                LOG["closed"].append({"sym": sym, "pnl": round(prof, 4), "pct": round(pnl, 2), "rsn": rsn})
            save_state()
            tg(f"EXIT [{p['src']}] | {sym} | SELL {sell_pct}% | P&L: ${prof:+.2f} ({pnl:+.1f}%) | Bank: ${DESK['bank']:.2f} | {rsn}")
            return True

        return False

    if not kp:
        tg("Tx Err: Missing SOLANA_PRIVATE_KEY")
        return False

    try:
        pl = {
            "publicKey": str(kp.pubkey()),
            "action": act,
            "mint": mint,
            "amount": round(sol_amt, 4) if act == "buy" else f"{sell_pct}%",
            "denominatedInSol": "true" if act == "buy" else "false",
            "slippage": 15,
            "priorityFee": 0.0005,
            "pool": "auto",
        }
        res = await asyncio.to_thread(
            requests.post,
            "[https://pumpportal.fun/api/trade-local](https://pumpportal.fun/api/trade-local)",
            json=pl,
            timeout=10,
        )
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            stx = VersionedTransaction(tx.message, [kp])
            enc = base58.b58encode(bytes(stx)).decode("utf-8")
            rpc_res = await asyncio.to_thread(
                requests.post,
                RPC_URL,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "sendTransaction",
                    "params": [enc, {"skipPreflight": True}],
                },
                timeout=10,
            )
            sig = rpc_res.json().get("result")
            if act == "buy":
                positions[mint] = {
                    "sym": sym,
                    "entry": mc_usd,
                    "cur": mc_usd,
                    "high": mc_usd,
                    "rem": usd_amt,
                    "tp1": False,
                    "sl": DESK["sl"],
                    "t": time.time(),
                    "src": src,
                }
            elif sell_pct >= 100 and mint in positions:
                p = positions.pop(mint)
                LOG["closed"].append({"sym": sym, "pnl": 0.0, "pct": 0.0, "rsn": rsn or "LIVE_SELL"})
            save_state()
            tg(f"REAL {act.upper()} [{src}] | {sym} | [https://solscan.io/tx/](https://solscan.io/tx/){sig}")
            return True
        tg(f"PumpPortal HTTP {res.status_code}: {res.text[:120]}")
    except Exception as e:
        tg(f"Tx Err: {e}")
    return False


async def tg_cmd():
    uid = 0
    while True:
        try:
            res = await asyncio.to_thread(
                requests.get,
                f"{TG_BASE}/getUpdates",
                params={"offset": uid + 1, "timeout": 10},
                timeout=15,
            )
            data = res.json()
            if not data.get("ok"):
                print("TG getUpdates Error:", data)
            for u in data.get("result", []):
                uid = u["update_id"]
                m = u.get("message", {})
                chat_id = str(m.get("chat", {}).get("id", "")).strip()
                if chat_id != str(TELEGRAM_CHAT_ID).strip():
                    continue
                raw = m.get("text", "").strip()
                if not raw.startswith("/"):
                    continue
                parts = raw.split(" ", 1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""

                if cmd in ["/status", "/pnl"]:
                    tg(
                        f"Bank: ${DESK['bank']:.2f} ({today_pnl():+.1f}%) | "
                        f"Pos: {len(positions)}/{DESK['max_pos']} | Watch: {len(watchlist)} | "
                        f"Paper: {DESK['paper']} | Run: {DESK['running']}"
                    )
                elif cmd == "/review":
                    w = sum(1 for c in LOG["closed"] if c.get("pnl", 0) >= 0)
                    l = len(LOG["closed"]) - w
                    net = sum(float(c.get("pnl", 0) or 0) for c in LOG["closed"])
                    last_k = LOG["killed"][-1]["rsn"] if LOG["killed"] else "None"
                    tg(
                        f"REVIEW\nScanned:{LOG['scanned']} | Killed:{len(LOG['killed'])} | "
                        f"Skipped:{len(LOG['skipped'])} | Closed:{w}W/{l}L (${net:+.2f})\n"
                        f"Last Kill: {last_k}"
                    )
                elif cmd == "/tilt" and arg and ai:
                    q = (
                        f"Blunt TILT CHECK. User wants: {arg}. "
                        f"Rules: max {DESK['max_pos']} pos, {int(DESK['size_pct']*100)}% size, {DESK['daily_limit']}% daily limit. "
                        f"Last trade: {LOG['closed'][-1] if LOG['closed'] else 'None'}. Give 3 short numbered lines."
                    )
                    r = await asyncio.to_thread(
                        ai.models.generate_content,
                        model="gemini-2.5-flash",
                        contents=q,
                    )
                    tg(r.text)
                elif cmd == "/resetbank":
                    DESK["bank"] = DESK["daily_start"] = DESK["start_bank"]
                    positions.clear()
                    save_state()
                    tg(f"Bank reset to ${DESK['start_bank']:.2f}")
                elif cmd == "/mode":
                    DESK["paper"] = arg.lower() != "live"
                    save_state()
                    tg(f"Paper Mode: {DESK['paper']}")
                elif cmd == "/stop":
                    DESK["running"] = False
                    save_state()
                    tg("Desk paused")
                elif cmd == "/start":
                    DESK["running"] = True
                    save_state()
                    tg("Desk running")
                elif cmd == "/sellall":
                    for m_id in list(positions.keys()):
                        p = positions[m_id]
                        await exec_order("sell", m_id, p["sym"], p.get("cur", p["entry"]), 0, 100, "SellAll")
        except Exception as e:
            print("TG Cmd Loop Error:", e)
            await asyncio.sleep(3)
        await asyncio.sleep(1)


async def pump_stream():
    while True:
        try:
            async with websockets.connect("wss://pumpportal.fun/api/data") as ws:
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
                while True:
                    d = json.loads(await ws.recv())
                    tx, mint = d.get("txType"), d.get("mint")
                    if not mint:
                        continue
                    if tx == "create" and DESK["running"]:
                        LOG["scanned"] += 1
                        sol_usd = get_sol_usd()
                        mc_sol = float(d.get("marketCapSol", 30) or 30)
                        now = time.time()
                        watchlist[mint] = {
                            "sym": d.get("symbol", "UNK"),
                            "src": "PUMP",
                            "t": now,
                            "recheck_until": now + DESK["recheck_window_min"] * 60.0,
                            "rechecked": False,
                            "b": 1,
                            "s": 0,
                            "mc_usd": mc_sol * sol_usd,
                            "liq_usd": mc_sol * 0.35 * sol_usd,
                            "dev": (float(d.get("initialBuy", 0) or 0) / 85.0) * 100.0,
                        }
                        await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": [mint]}))
                    elif tx in ["buy", "sell"]:
                        mc_sol = float(d.get("marketCapSol", 0) or 0)
                        sol_usd = get_sol_usd()
                        mc_usd = mc_sol * sol_usd if mc_sol > 0 else 0.0
                        if mint in watchlist:
                            w = watchlist[mint]
                            w["b" if tx == "buy" else "s"] += 1
                            if mc_usd > 0:
                                w["mc_usd"] = mc_usd
                                w["liq_usd"] = mc_usd * 0.35
                        if mint in positions and mc_usd > 0:
                            positions[mint]["cur"] = mc_usd
        except Exception:
            await asyncio.sleep(2)


async def dex_and_timer_loop():
    load_state()
    tg(f"Hybrid Desk Online v2! Bank: ${DESK['bank']:.2f} | Commands: /status /review /tilt /resetbank")
    while True:
        try:
            now = time.time()
            if DESK["running"]:
                # A) Fetch latest Solana tokens from DexScreener
                res = await asyncio.to_thread(
                    requests.get,
                    "[https://api.dexscreener.com/token-profiles/latest/v1](https://api.dexscreener.com/token-profiles/latest/v1)",
                    timeout=6,
                )
                if res.status_code == 200 and isinstance(res.json(), list):
                    sol_tokens = []
                    for x in res.json():
                        addr = x.get("tokenAddress")
                        if x.get("chainId") == "solana" and addr and addr not in seen_dex:
                            mark_seen_dex(addr)
                            sol_tokens.append(addr)
                            if len(sol_tokens) >= 10:
                                break
                    if sol_tokens:
                        p_res = await asyncio.to_thread(
                            requests.get,
                            f"[https://api.dexscreener.com/latest/dex/tokens/](https://api.dexscreener.com/latest/dex/tokens/){','.join(sol_tokens)}",
                            timeout=6,
                        )
                        if p_res.status_code == 200:
                            for pair in p_res.json().get("pairs") or []:
                                mint = (pair.get("baseToken") or {}).get("address")
                                if not mint or mint in watchlist or mint in positions:
                                    continue
                                LOG["scanned"] += 1
                                created_ms = float(pair.get("pairCreatedAt") or (now * 1000))
                                age_min = max(0.0, (now * 1000 - created_ms) / 60000.0)
                                txns = ((pair.get("txns") or {}).get("h1")) or {}
                                mc_val = float(pair.get("fdv") or pair.get("marketCap") or 0)
                                liq_val = float(((pair.get("liquidity") or {}).get("usd")) or 0)
                                watchlist[mint] = {
                                    "sym": (pair.get("baseToken") or {}).get("symbol", "DEX"),
                                    "src": "DEX",
                                    "t": created_ms / 1000.0,
                                    "recheck_until": now + DESK["recheck_window_min"] * 60.0,
                                    "rechecked": False,
                                    "b": int(txns.get("buys", 0) or 0),
                                    "s": int(txns.get("sells", 0) or 0),
                                    "mc_usd": mc_val,
                                    "liq_usd": liq_val,
                                    "dev": 0.0,
                                }

                # B) Evaluate tokens in watchlist once min_age is met
                for mint in list(watchlist.keys()):
                    w = watchlist.get(mint)
                    if not w:
                        continue
                    age_min = (now - w["t"]) / 60.0
                    min_age = DESK["dex_min_age"] if w["src"] == "DEX" else DESK["pump_min_age"]
                    if age_min < min_age:
                        continue

                    ok, rsn = await asyncio.to_thread(
                        run_killer, mint, w["src"], w["liq_usd"], age_min, w["dev"]
                    )
                    if not ok:
                        # Allow one 2nd-chance recheck within window if liquidity was just below min_liq
                        if (not w.get("rechecked")) and now < w.get("recheck_until", 0) and "Rule 1:" in rsn:
                            w["rechecked"] = True
                            continue
                        watchlist.pop(mint, None)
                        LOG["killed"].append({"sym": w["sym"], "rsn": rsn})
                        save_state()
                        continue

                    watchlist.pop(mint, None)
                    sc_res = await asyncio.to_thread(
                        run_scorer,
                        w["sym"],
                        w["src"],
                        w["mc_usd"],
                        w["liq_usd"],
                        DESK["bank"] * DESK["size_pct"],
                        w["b"],
                        w["s"],
                        age_min,
                    )
                    can, sz, emsg = entry_check(sc_res, w["liq_usd"])
                    sc_val = float(sc_res.get("score", 0) or 0)
                    if can:
                        await exec_order("buy", mint, w["sym"], w["mc_usd"], sz, 100, emsg, w["src"])
                    elif 5.0 <= sc_val < 6.5:
                        LOG["skipped"].append({"sym": w["sym"], "sc": sc_val})
                        save_state()

            # C) Manage open positions (TP1, TP2, Trailing Stop, Hard SL, Time Stop)
            if positions:
                pos_mints = list(positions.keys())
                try:
                    p_res = await asyncio.to_thread(
                        requests.get,
                        f"[https://api.dexscreener.com/latest/dex/tokens/](https://api.dexscreener.com/latest/dex/tokens/){','.join(pos_mints)}",
                        timeout=6,
                    )
                    if p_res.status_code == 200:
                        for pair in p_res.json().get("pairs") or []:
                            addr = (pair.get("baseToken") or {}).get("address")
                            mc = float(pair.get("fdv") or pair.get("marketCap") or 0)
                            if addr in positions and mc > 0:
                                positions[addr]["cur"] = mc
                except Exception:
                    pass

                for mint in list(positions.keys()):
                    p = positions.get(mint)
                    if not p:
                        continue
                    mc = float(p.get("cur") or p.get("entry") or 0)
                    if mc <= 0 or p["entry"] <= 0:
                        continue

                    p["high"] = max(float(p.get("high") or p["entry"]), mc)
                    pnl = ((mc - p["entry"]) / p["entry"]) * 100.0
                    drop = ((p["high"] - mc) / p["high"]) * 100.0 if p["high"] > 0 else 0.0
                    hrs = (now - float(p.get("t", now))) / 3600.0

                    if not p.get("tp1") and pnl >= DESK["tp1"]:
                        p["tp1"] = True
                        p["sl"] = 0.0
                        save_state()
                        await exec_order("sell", mint, p["sym"], mc, 0, 50, "TP1 +60% (SL->Entry)")
                    elif (
                        pnl >= DESK["tp2"]
                        or (p.get("tp1") and drop >= DESK["trail"])
                        or pnl <= float(p.get("sl", DESK["sl"]))
                        or (hrs >= DESK["time_hrs"] and -10.0 <= pnl <= 10.0)
                    ):
                        await exec_order("sell", mint, p["sym"], mc, 0, 100, f"Exit {pnl:+.1f}%")

        except Exception as e:
            print("Timer Loop Err:", e)

        await asyncio.sleep(20)


async def main():
    await asyncio.gather(web_server(), tg_cmd(), pump_stream(), dex_and_timer_loop())


if __name__ == "__main__":
    asyncio.run(main())
