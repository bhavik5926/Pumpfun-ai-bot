import asyncio, json, os, time, requests, websockets, base58
from solders.transaction import VersionedTransaction
from desk import DESK, LOG, ai, positions, kp, TG_BASE, tg, today_pnl, get_sol_usd, run_killer, run_scorer, entry_check, RPC_URL, TELEGRAM_CHAT_ID

watchlist = {}
seen_dex = set()

async def web_server():
    async def handle(r, w):
        await r.read(1024)
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 14\r\n\r\nDesk is Active")
        await w.drain()
        w.close()
    srv = await asyncio.start_server(handle, "0.0.0.0", int(os.environ.get("PORT", 10000)))
    async with srv:
        await srv.serve_forever()

async def exec_order(act, mint, sym, price_usd, usd_amt, sell_pct=100, rsn="", src="PUMP"):
    sol_usd = get_sol_usd()
    sol_amt = usd_amt / sol_usd
    if DESK["paper"]:
        if act == "buy":
            if DESK["bank"] < usd_amt:
                return False
            DESK["bank"] -= usd_amt
            positions[mint] = {"sym": sym, "entry": price_usd, "high": price_usd, "rem": usd_amt, "tp1": False, "sl": DESK["sl"], "t": time.time(), "src": src}
            tg(f"ENTRY [{src} PAPER] | {sym} | ${usd_amt:.2f} | Bank: ${DESK['bank']:.2f} | {rsn}")
        elif act == "sell" and mint in positions:
            p = positions[mint]
            pnl = ((price_usd - p["entry"]) / p["entry"]) * 100 if price_usd > 0 else 0
            cost = p["rem"] * (sell_pct / 100.0)
            ret = cost * (1 + pnl / 100.0)
            prof = ret - cost
            DESK["bank"] += ret
            p["rem"] -= cost
            if sell_pct >= 100 or p["rem"] <= 0.01:
                positions.pop(mint, None)
                LOG["closed"].append({"sym": sym, "pnl": prof, "pct": pnl, "rsn": rsn})
            tg(f"EXIT [{p['src']}] | {sym} | SELL {sell_pct}% | P&L: ${prof:+.2f} ({pnl:+.1f}%) | Bank: ${DESK['bank']:.2f} | {rsn}")
        return True

    if not kp:
        return False
    try:
        pl = {"publicKey": str(kp.pubkey()), "action": act, "mint": mint, "amount": round(sol_amt, 4) if act == "buy" else f"{sell_pct}%",
              "denominatedInSol": "true" if act == "buy" else "false", "slippage": 15, "priorityFee": 0.0005, "pool": "auto"}
        res = await asyncio.to_thread(requests.post, "https://pumpportal.fun", json=pl, timeout=10)
        if res.status_code == 200:
            tx = VersionedTransaction.from_bytes(res.content)
            stx = VersionedTransaction(tx.message, [kp])
            enc = base58.b58encode(bytes(stx)).decode("utf-8")
            r = requests.post(RPC_URL, json={"jsonrpc": "2.0", "id": 1, "method": "sendTransaction", "params": [enc, {"skipPreflight": True}]}, timeout=10).json()
            if act == "buy":
                positions[mint] = {"sym": sym, "entry": price_usd, "high": price_usd, "rem": usd_amt, "tp1": False, "sl": DESK["sl"], "t": time.time(), "src": src}
            elif sell_pct >= 100:
                positions.pop(mint, None)
            tg(f"REAL {act.upper()} [{src}] | {sym} | https://solscan.io{r.get('result')}")
            return True
    except Exception as e:
        tg(f"Tx Err: {e}")
    return False

async def tg_cmd():
    uid = 0
    while True:
        try:
            res = await asyncio.to_thread(requests.get, TG_BASE + "/getUpdates", params={"offset": uid + 1, "timeout": 10}, timeout=15)
            data = res.json()
            if not data.get("ok"):
                print("TG getUpdates Error:", data)
            for u in data.get("result", []):
                uid = u["update_id"]
                m = u.get("message", {})
                chat_id = str(m.get("chat", {}).get("id", "")).strip()
                if chat_id != str(TELEGRAM_CHAT_ID).strip():
                    print("Ignored Chat ID:", chat_id)
                    continue
                raw = m.get("text", "").strip()
                if not raw.startswith("/"):
                    continue
                parts = raw.split(" ", 1)
                cmd = parts[0].lower()
                arg = parts[1].strip() if len(parts) > 1 else ""
                if cmd in ["/status", "/pnl"]:
                    tg(f"Bank: ${DESK['bank']:.2f} ({today_pnl():+.1f}%) | Pos: {len(positions)}/3 | Watch: {len(watchlist)} | Paper: {DESK['paper']} | Run: {DESK['running']}")
                elif cmd == "/review":
                    w = sum(1 for c in LOG["closed"] if c["pnl"] >= 0)
                    l = len(LOG["closed"]) - w
                    net = sum(c["pnl"] for c in LOG["closed"])
                    last_k = LOG["killed"][-1]["rsn"] if LOG["killed"] else "None"
                    tg(f"REVIEW\nScanned:{LOG['scanned']} | Killed:{len(LOG['killed'])} | Skipped:{len(LOG['skipped'])} | Closed:{w}W/{l}L (${net:+.2f})\nLast Kill: {last_k}")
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
        except Exception as e:
            print("TG Cmd Loop Error:", e)
            await asyncio.sleep(3)
        await asyncio.sleep(1)

# --- 1. PUMP.FUN STREAM LISTENER ---
async def pump_stream():
    async with websockets.connect("wss://pumpportal.fun/api/data") as ws:
        await ws.send(json.dumps({"method": "subscribeNewToken"}))
        while True:
            try:
                d = json.loads(await ws.recv())
                tx, mint = d.get("txType"), d.get("mint")
                if tx == "create" and DESK["running"]:
                    LOG["scanned"] += 1
                    sol_usd = get_sol_usd()
                    mc_sol = float(d.get("marketCapSol", 30))
                    watchlist[mint] = {
                        "sym": d.get("symbol", "UNK"), "src": "PUMP", "t": time.time(),
                        "b": 1, "s": 0, "mc_usd": mc_sol * sol_usd, "liq_usd": mc_sol * 0.35 * sol_usd,
                        "dev": (float(d.get("initialBuy", 0)) / 85.0) * 100
                    }
                    await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": [mint]}))
                elif tx in ["buy", "sell"] and mint in watchlist:
                    w = watchlist[mint]
                    w["b" if tx == "buy" else "s"] += 1
                    sol_usd = get_sol_usd()
                    mc_sol = float(d.get("marketCapSol", 0))
                    if mc_sol > 0:
                        w["mc_usd"] = mc_sol * sol_usd
                        w["liq_usd"] = mc_sol * 0.35 * sol_usd
            except Exception:
                await asyncio.sleep(2)

# --- 2. DEXSCREENER SOLANA SCANNER + BACKGROUND TIMER (FIXES KILLED=0 BUG) ---
async def dex_and_timer_loop():
    tg("Hybrid Desk Online (Pump.fun + DexScreener)! Bank: $100 | Commands: /status /review /tilt /resetbank")
    while True:
        try:
            if DESK["running"]:
                # A) Fetch latest Solana tokens from DexScreener
                res = await asyncio.to_thread(requests.get, "https://dexscreener.com", timeout=6)
                if res.status_code == 200:
                    sol_tokens = [x["tokenAddress"] for x in res.json() if x.get("chainId") == "solana" and x.get("tokenAddress") not in seen_dex][:10]
                    if sol_tokens:
                        seen_dex.update(sol_tokens)
                        p_res = await asyncio.to_thread(requests.get, f"https://dexscreener.com{','.join(sol_tokens)}", timeout=6)
                        for pair in p_res.json().get("pairs", []) or []:
                            mint = pair.get("baseToken", {}).get("address")
                            if not mint or mint in watchlist or mint in positions:
                                continue
                            LOG["scanned"] += 1
                            created_ms = pair.get("pairCreatedAt", time.time() * 1000)
                            age_min = max(0.0, (time.time() * 1000 - created_ms) / 60000.0)
                            txns = pair.get("txns", {}).get("h1", {})
                            watchlist[mint] = {
                                "sym": pair.get("baseToken", {}).get("symbol", "DEX"), "src": "DEX",
                                "t": created_ms / 1000.0, "b": txns.get("buys", 0), "s": txns.get("sells", 0),
                                "mc_usd": float(pair.get("fdv", 0)), "liq_usd": float(pair.get("liquidity", {}).get("usd", 0)), "dev": 0.0
                            }

                # B) Background Timer: Evaluate all ready tokens in watchlist
                now = time.time()
                for mint in list(watchlist.keys()):
                    w = watchlist[mint]
                    age_min = (now - w["t"]) / 60.0
                    min_age = DESK["dex_min_age"] if w["src"] == "DEX" else DESK["pump_min_age"]
                    if age_min < min_age:
                        continue
                    watchlist.pop(mint, None)
                    ok, rsn = await asyncio.to_thread(run_killer, mint, w["src"], w["liq_usd"], age_min, w["dev"])
                    if not ok:
                        LOG["killed"].append({"sym": w["sym"], "rsn": rsn})
                        continue
                    watchlist.pop(mint, None)
                    ok, rsn = await asyncio.to_thread(run_killer, mint, w["src"], w["liq_usd"], age_min, w["dev"])
                    if not ok:
                        LOG["killed"].append({"sym": w["sym"], "rsn": rsn})
                        continue
                    sc_res = await asyncio.to_thread(run_scorer, w["sym"], w["src"], w["mc_usd"], w["liq_usd"], DESK["bank"] * 0.2, w["b"], w["s"], age_min)
                    can, sz, emsg = entry_check(sc_res)
                    if can:
                        await exec_order("buy", mint, w["sym"], w["mc_usd"], sz, 100, emsg, w["src"])
                    elif 5.0 <= float(sc_res.get("score", 0)) < 7.0:
                        LOG["skipped"].append({"sym": w["sym"], "sc": sc_res.get("score")})

                if positions:
                    pos_mints = ",".join(positions.keys())
                    p_res = await asyncio.to_thread(requests.get, f"https://dexscreener.com{pos_mints}", timeout=6)
                    prices = {p["baseToken"]["address"]: float(p.get("fdv", 0)) for p in (p_res.json().get("pairs", []) or [])}
                    for mint in list(positions.keys()):
                        mc = prices.get(mint, 0)
                        if mc <= 0:
                            continue
                        p = positions[mint]
                        p["high"] = max(p["high"], mc)
                        pnl = ((mc - p["entry"]) / p["entry"]) * 100
                        drop = ((p["high"] - mc) / p["high"]) * 100
                        hrs = (now - p["t"]) / 3600.0
                        if not p["tp1"] and pnl >= DESK["tp1"]:
                            p["tp1"] = True
                            p["sl"] = 0.0
                            await exec_order("sell", mint, p["sym"], mc, 0, 50, "TP1 +60% (SL->Entry)")
                        elif pnl >= DESK["tp2"] or (p["tp1"] and drop >= DESK["trail"]) or pnl <= p["sl"] or (hrs >= DESK["time_hrs"] and -10 <= pnl <= 10):
                            await exec_order("sell", mint, p["sym"], mc, 0, 100, f"Exit {pnl:+.1f}%")
        except Exception as e:
            print("Timer Loop Err:", e)
        await asyncio.sleep(20)

async def main():
    await asyncio.gather(web_server(), tg_cmd(), pump_stream(), dex_and_timer_loop())

if __name__ == "__main__":
    asyncio.run(main())  
