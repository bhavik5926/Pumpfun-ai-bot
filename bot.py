import asyncio, json, os, time, requests, websockets, base58
from solders.transaction import VersionedTransaction
from desk import DESK, LOG, ai, positions, kp, TG_BASE, tg, today_pnl, get_sol_usd, run_killer, run_scorer, entry_check, RPC_URL

watchlist = {}

async def web_server():
    async def handle(r, w):
        await r.read(1024)
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 14\r\n\r\nDesk is Active")
        await w.drain()
        w.close()
    srv = await asyncio.start_server(handle, "0.0.0.0", int(os.environ.get("PORT", 10000)))
    async with srv:
        await srv.serve_forever()

async def exec_order(act, mint, sym, mcap_sol, usd_amt, sell_pct=100, rsn=""):
    sol_usd = get_sol_usd()
    sol_amt = usd_amt / sol_usd
    if DESK["paper"]:
        if act == "buy":
            if DESK["bank"] < usd_amt:
                return False
            DESK["bank"] -= usd_amt
            positions[mint] = {"sym": sym, "entry": mcap_sol, "high": mcap_sol, "rem": usd_amt, "tp1": False, "sl": DESK["sl"], "t": time.time()}
            tg(f"ENTRY [PAPER] | {sym} | ${usd_amt:.2f} | Bank: ${DESK['bank']:.2f} | {rsn}")
        elif act == "sell" and mint in positions:
            p = positions[mint]
            pnl = ((mcap_sol - p["entry"]) / p["entry"]) * 100 if mcap_sol > 0 else 0
            cost = p["rem"] * (sell_pct / 100.0)
            ret = cost * (1 + pnl / 100.0)
            prof = ret - cost
            DESK["bank"] += ret
            p["rem"] -= cost
            if sell_pct >= 100 or p["rem"] <= 0.01:
                positions.pop(mint, None)
                LOG["closed"].append({"sym": sym, "pnl": prof, "pct": pnl, "rsn": rsn})
            tg(f"EXIT | {sym} | SELL {sell_pct}% | P&L: ${prof:+.2f} ({pnl:+.1f}%) | Bank: ${DESK['bank']:.2f} | {rsn}")
        return True

    if not kp:
        return False
    try:
        pl = {"publicKey": str(kp.pubkey()), "action": act, "mint": mint, "amount": round(sol_amt, 4) if act == "buy" else f"{sell_pct}%",
              "denominatedInSol": "true" if act == "buy" else "false", "slippage": 15, "priorityFee": 0.0005, "pool": "pump"}
        res = await asyncio.to_thread(requests.post, "https://pumpportal.fun", json=pl, timeout=10)
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            stx = VersionedTransaction(tx.message, [kp])
            enc = base58.b58encode(bytes(stx)).decode("utf-8")
            r = requests.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [enc, {"skipPreflight": True}]}, timeout=10).json()
            if act == "buy":
                positions[mint] = {"sym": sym, "entry": mcap_sol, "high": mcap_sol, "rem": usd_amt, "tp1": False, "sl": DESK["sl"], "t": time.time()}
            elif sell_pct >= 100:
                positions.pop(mint, None)
            tg(f"REAL {act.upper()} | {sym} | https://solscan.io{r.get('result')}")
            return True
    except Exception as e:
        tg(f"Tx Err: {e}")
    return False

async def tg_cmd():
    uid = 0
    while True:
        try:
            res = await asyncio.to_thread(requests.get, TG_BASE + "/getUpdates", params={"offset": uid + 1, "timeout": 10}, timeout=15)
            for u in res.json().get("result", []):
                uid = u["update_id"]
                m = u.get("message", {})
                if str(m.get("chat", {}).get("id")) != os.getenv("TELEGRAM_CHAT_ID", ""):
                    continue
                raw = m.get("text", "").strip()
                if not raw.startswith("/"):
                    continue
                parts = raw.split(" ", 1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""
                if cmd in ["/status", "/pnl"]:

                if cmd == "/status":
                    tg(f"Bank: ${DESK['bank']:.2f} ({today_pnl():+.1f}%) | Pos: {len(positions)}/3 | Paper: {DESK['paper']} | Run: {DESK['running']}")
                elif cmd == "/review":
                    w = sum(1 for c in LOG["closed"] if c["pnl"] >= 0)
                    l = len(LOG["closed"]) - w
                    net = sum(c["pnl"] for c in LOG["closed"])
                    tg(f"REVIEW\nScanned:{LOG['scanned']} | Killed:{len(LOG['killed'])} | Skipped:{len(LOG['skipped'])} | Closed:{w}W/{l}L (${net:+.2f})")
                elif cmd == "/tilt" and arg and ai:
                    q = f"Blunt TILT CHECK. User wants: {arg}. Rules: max 3 pos, 20% size, -20% daily limit. Last trade: {LOG['closed'][-1] if LOG['closed'] else 'None'}. Give 3 short numbered lines."
                    r = await asyncio.to_thread(ai.models.generate_content, model="gemini-2.5-flash", contents=q)
                    tg(r.text)
                elif cmd == "/resetbank":
                    DESK["bank"] = DESK["daily_start"] = 100.0
                    positions.clear()
                    tg("Bank reset to $100.00")
                elif cmd == "/mode":
                    DESK["paper"] = (arg.lower() != "live")
                    tg(f"Paper Mode: {DESK['paper']}")
                elif cmd == "/stop":
                    DESK["running"] = False
                    tg("Desk paused")
                elif cmd == "/start":
                    DESK["running"] = True
                    tg("Desk running")
                elif cmd == "/sellall":
                    for m_id in list(positions.keys()):
                        await exec_order("sell", m_id, positions[m_id]["sym"], positions[m_id]["entry"], 0, 100, "SellAll")
        except Exception:
            await asyncio.sleep(3)
        await asyncio.sleep(1)

async def desk_loop():
    tg("6-Role Trading Desk Online! Bank: $100 | Commands: /status /review /tilt /resetbank")
    async with websockets.connect("wss://pumpportal.fun/api/data") as ws:
        await ws.send(json.dumps({"method": "subscribeNewToken"}))
        while True:
            try:
                d = json.loads(await ws.recv())
                tx, mint = d.get("txType"), d.get("mint")
                if tx == "create" and DESK["running"]:
                    LOG["scanned"] += 1
                    watchlist[mint] = {"sym": d.get("symbol", "UNK"), "data": d, "t": time.time(), "b": 1, "s": 0, "done": False}
                    await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": [mint]}))
                elif tx in ["buy", "sell"] and mint in watchlist:
                    w = watchlist[mint]
                    w["b" if tx == "buy" else "s"] += 1
                    age = (time.time() - w["t"]) / 60.0
                    if not w["done"] and age >= DESK["min_age"]:
                        w["done"] = True
                        sol_usd = get_sol_usd()
                        ok, rsn = await asyncio.to_thread(run_killer, mint, w["data"], age, sol_usd)
                        if not ok:
                            LOG["killed"].append({"sym": w["sym"], "rsn": rsn})
                            if mint not in positions:
                                await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": [mint]}))
                                watchlist.pop(mint, None)
                            continue
                        mc = float(d.get("marketCapSol", 30))
                        sc_res = await asyncio.to_thread(run_scorer, w["sym"], mc * sol_usd, mc * 0.35 * sol_usd, DESK["bank"] * 0.2, w["b"], w["s"], age)
                        can, sz, emsg = entry_check(sc_res)
                        if can:
                            await exec_order("buy", mint, w["sym"], mc, sz, 100, emsg)
                        else:
                            if 5.0 <= float(sc_res.get("score", 0)) < 7.0:
                                LOG["skipped"].append({"sym": w["sym"], "sc": sc_res.get("score")})
                            if mint not in positions:
                                await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": [mint]}))
                                watchlist.pop(mint, None)
                if tx in ["buy", "sell"] and mint in positions:
                    mc = float(d.get("marketCapSol", 0))
                    if mc <= 0:
                        continue
                    p = positions[mint]
                    p["high"] = max(p["high"], mc)
                    pnl = ((mc - p["entry"]) / p["entry"]) * 100
                    drop = ((p["high"] - mc) / p["high"]) * 100
                    hrs = (time.time() - p["t"]) / 3600.0
                    if not p["tp1"] and pnl >= DESK["tp1"]:
                        p["tp1"] = True
                        p["sl"] = 0.0
                        await exec_order("sell", mint, p["sym"], mc, 0, 50, "TP1 +60% (SL->Entry)")
                    elif pnl >= DESK["tp2"] or (p["tp1"] and drop >= DESK["trail"]) or pnl <= p["sl"] or (hrs >= DESK["time_hrs"] and -10 <= pnl <= 10):
                        await exec_order("sell", mint, p["sym"], mc, 0, 100, f"Exit {pnl:+.1f}%")
                        await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": [mint]}))
            except Exception:
                await asyncio.sleep(2)

async def main():
    await asyncio.gather(web_server(), tg_cmd(), desk_loop())

if __name__ == "__main__":
    asyncio.run(main())
