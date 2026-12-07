import os, time, requests, logging, threading
from datetime import datetime, timezone
from typing import Dict, Any
import streamlit as st
import pandas as pd
import config, database, market_data, smc_engine, trade_manager

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("Dashboard")

st.set_page_config(page_title="SR QuantX — Institutional Algo Terminal", page_icon="⚡", layout="wide", initial_sidebar_state="collapsed")
USD_INR = float(getattr(config, "USD_INR_RATE", 86.0))

def _fmt_p(val: float) -> str:
    v = float(val or 0.0)
    if v == 0:
        return "$0.00"
    if v < 0.005:
        return f"${v:,.6f}"
    return f"${v:,.5f}" if v < 1.0 else (f"${v:,.4f}" if v < 10.0 else (f"${v:,.3f}" if v < 100.0 else f"${v:,.2f}"))

DEFAULT_RENDER_URL = "https://btc-live-terminal.onrender.com"
_LOCAL_LOCK = threading.Lock()
_LOCAL_STRUCT: Dict[str, Dict[str, Any]] = {}
_LAST_FETCH_TS = 0.0
_CACHED_PAYLOAD: Dict[str, Any] = {}

def _is_event_trade(tr: Dict[str, Any]) -> bool:
    return "event level" in str(tr.get("setup_name") or "").lower()

def _get_backend_candidates() -> list:
    candidates = []
    for raw in [os.getenv("BACKEND_URL", "").strip(), DEFAULT_RENDER_URL, f"http://127.0.0.1:{config.PORT}"]:
        if raw and "aapka-render" not in raw and "your-render" not in raw:
            u = raw.rstrip("/")
            if u not in candidates:
                candidates.append(u)
    try:
        sec_u = str(st.secrets.get("BACKEND_URL", "")).strip().rstrip("/")
        if sec_u and "aapka-render" not in sec_u and sec_u not in candidates:
            candidates.insert(0, sec_u)
    except Exception:
        pass
    return candidates

def _calc_mover_heat_score(sym: str, m: Dict[str, Any], active_syms: set, recent_closed_syms: set) -> tuple:
    is_open = sym in active_syms
    was_just_closed = (sym in recent_closed_syms) and (not is_open)
    adx = float(m.get("adx") or 20.0)
    cvd = float(m.get("cvd_pct") or 50.0)
    bias = str(m.get("macro_bias") or "NEUTRAL")
    choch = str(m.get("choch_status") or "NONE")
    p = float(m.get("price") or 0.0)
    pdh, pdl = float(m.get("pdh") or 0.0), float(m.get("pdl") or 0.0)

    cvd_strength = abs(cvd - 50.0) * 1.5
    trend_bonus = 18.0 if bias in ("BULLISH", "BEARISH") else 0.0
    choch_bonus = 25.0 if choch != "NONE" else 0.0
    sweep_bonus = 0.0
    if p > 0 and pdh > pdl > 0:
        dist_hi = abs(p - pdh) / p
        dist_lo = abs(p - pdl) / p
        if min(dist_hi, dist_lo) <= 0.008:
            sweep_bonus = 22.0

    heat = adx + cvd_strength + trend_bonus + choch_bonus + sweep_bonus
    if is_open:
        return (2, round(min(99.0, max(92.0, heat)), 0), "⚡ IN-TRADE")
    if was_just_closed:
        return (0, round(min(75.0, heat * 0.5), 0), "⏳ COOLDOWN")
    badge = "🔥 BREAKOUT" if (choch != "NONE" or sweep_bonus > 0) else ("🎯 HOT MOVE" if heat >= 52 else "📡 ACTIVE MOVE")
    return (1, round(min(98.0, max(65.0, heat)), 0), badge)

def _enrich_remote_payload(data: Dict[str, Any]) -> Dict[str, Any]:
    mkts = data.get("markets", {})
    if len(mkts) < 30:
        try:
            r = requests.get("https://data-api.binance.vision/api/v3/ticker/24hr", timeout=4)
            b_map = {it["symbol"]: it for it in r.json()} if r.status_code == 200 else {}
        except Exception:
            b_map = {}
        for sym in config.SYMBOLS:
            if sym not in mkts:
                params = config.get_asset_params(sym)
                b_it = b_map.get(params["bin_symbol"], {})
                p_cur = float(b_it.get("lastPrice") or params["default_price"])
                pdh = float(b_it.get("highPrice") or p_cur * 1.02)
                pdl = float(b_it.get("lowPrice") or p_cur * 0.98)
                chg = float(b_it.get("priceChangePercent") or 0.0)
                rel_pos = (p_cur - pdl) / max(1e-6, pdh - pdl) if p_cur > 0 else 0.5
                mkts[sym] = {
                    "symbol": sym, "display_name": params["display_name"], "price": p_cur,
                    "session": data.get("session", "ACTIVE"), "pdh": pdh, "pdl": pdl,
                    "macro_bias": "BULLISH" if chg > 0.6 else ("BEARISH" if chg < -0.6 else "NEUTRAL"),
                    "adx": round(min(45.0, 18.0 + abs(chg) * 2.2), 1),
                    "rsi": round(max(25.0, min(75.0, 50.0 + chg * 2.5)), 1),
                    "cvd_pct": round(max(30.0, min(70.0, 50.0 + chg * 1.8)), 1),
                    "zone_name": "DISCOUNT" if rel_pos < 0.45 else ("PREMIUM" if rel_pos > 0.55 else "EQUILIBRIUM"),
                }

    for sym, m in mkts.items():
        p_cur = float(m.get("price") or 0.0)
        pdh, pdl = float(m.get("pdh") or p_cur * 1.015), float(m.get("pdl") or p_cur * 0.985)
        if not m.get("zone_name"):
            rel_pos = (p_cur - pdl) / max(1e-6, pdh - pdl) if p_cur > 0 else 0.5
            m["zone_name"] = "DISCOUNT" if rel_pos < 0.45 else ("PREMIUM" if rel_pos > 0.55 else "EQUILIBRIUM")
        m["adx"] = float(m.get("adx") or 24.5)
        m["rsi"] = float(m.get("rsi") or 50.0)
        m["cvd_pct"] = float(m.get("cvd_pct") or 50.0)
    vault = data.get("vault", [])
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data.setdefault("day_trades", sum(1 for t in vault if str(t.get("opened_at_utc", "")).startswith(today_prefix)))
    data.setdefault("day_pnl_usd", round(sum(float(t.get("realized_pnl_usd") or 0.0) for t in vault if str(t.get("closed_at_utc", "")).startswith(today_prefix)), 2))
    if "compounding" not in data:
        net_pnl = float(data.get("realized_pnl_usd") or 0.0)
        tot_fee = round(sum(float(t.get("total_fee_usd") or 0.0) for t in vault), 2)
        w_usd = round(max(0.0, net_pnl * 0.70), 2)
        r_usd = round(net_pnl * 0.30 if net_pnl > 0 else net_pnl, 2)
        act_eq = round(max(6.0, float(config.START_EQUITY) + r_usd), 2)
        data["compounding"] = {
            "base_capital_usd": float(config.START_EQUITY),
            "cycle_15d_net_pnl_usd": round(net_pnl, 2), "total_gross_pnl_usd": round(net_pnl + tot_fee, 2),
            "total_brokerage_usd": tot_fee, "withdrawable_usd": w_usd, "active_trading_equity_usd": act_eq,
            "lot_multiplier": round(max(0.75, min(10.0, act_eq / 58.0)), 2),
            "scaling_status": "SCALING UP (PROFIT)" if net_pnl > 0 else ("RECOVERY MODE (TIGHT SL)" if net_pnl < 0 else "BASE LOT SIZE"),
        }
    return data

def _run_local_step():
    is_leader, token = database.lease_tick()
    market_data.refresh_all_market_data(_LOCAL_LOCK)
    if is_leader and token is not None:
        trade_manager.manage_all_positions(token, _LOCAL_LOCK)
    auto_enabled = database.get_setting("auto_trade_enabled", "1") == "1"
    for sym in list(config.SYMBOLS):
        with _LOCAL_LOCK:
            m = dict(market_data.get_market(sym))
        st_info = smc_engine.get_structure(m, sym)
        if st_info:
            with _LOCAL_LOCK:
                _LOCAL_STRUCT[sym] = st_info
            if is_leader and token is not None and auto_enabled:
                sig = smc_engine.evaluate_signal(st_info, m.get("klines", {}).get("15m", []), m.get("price"), m.get("session"), m.get("poc"), sym)
                if sig:
                    trade_manager.open_paper_trade(sig, token)

def _bg_worker_loop():
    while True:
        try:
            _run_local_step()
        except Exception:
            pass
        time.sleep(12)

@st.cache_resource
def _start_background_engine():
    database.init_db()
    _run_local_step()
    threading.Thread(target=_bg_worker_loop, daemon=True).start()
    return True

def _build_local_payload() -> Dict[str, Any]:
    _start_background_engine()
    c = database.db()
    try:
        ts = [dict(r) for r in c.execute("SELECT * FROM trades ORDER BY id DESC LIMIT 50").fetchall()]
        active_rows = [dict(r) for r in c.execute("SELECT * FROM trades WHERE stage != 'CLOSED' ORDER BY id DESC LIMIT 10").fetchall()]
        pnl = float(c.execute("SELECT COALESCE(SUM(realized_pnl_usd),0) p FROM trades").fetchone()["p"] or 0.0)
        unrealized = float(c.execute("SELECT COALESCE(SUM(unrealized_pnl_usd),0) u FROM trades WHERE stage != 'CLOSED'").fetchone()["u"] or 0.0)
        compounding = trade_manager.get_15d_compounding_state(c)
        base_cap = compounding["base_capital_usd"]
        today_start = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00")
        day_trades = int(c.execute("SELECT COUNT(*) as c FROM trades WHERE opened_at_utc >= ?", (today_start,)).fetchone()["c"] or 0)
        day_pnl = float(c.execute("SELECT COALESCE(SUM(realized_pnl_usd), 0.0) as s FROM trades WHERE closed_at_utc >= ?", (today_start,)).fetchone()["s"] or 0.0)
        closed_asc = c.execute("SELECT symbol, realized_pnl_usd, closed_at_utc FROM trades WHERE stage = 'CLOSED' OR realized_pnl_usd != 0 ORDER BY id ASC").fetchall()
        wins = [float(r["realized_pnl_usd"] or 0.0) for r in closed_asc if float(r["realized_pnl_usd"] or 0.0) > 0]
        losses = [float(r["realized_pnl_usd"] or 0.0) for r in closed_asc if float(r["realized_pnl_usd"] or 0.0) < 0]
        tot = len(wins) + len(losses)
        win_rate = round((len(wins) / tot) * 100.0, 1) if tot > 0 else 0.0
        gw, gl = sum(wins), abs(sum(losses))
        pf = round(gw / gl, 2) if gl > 0 else (round(gw, 2) if gw > 0 else 0.0)
        eq, peak, max_dd = float(base_cap), float(base_cap), 0.0
        equity_curve = [{"trade": 0, "equity": round(eq, 2), "drawdown": 0.0}]
        for idx, r in enumerate(closed_asc, start=1):
            eq += float(r["realized_pnl_usd"] or 0.0)
            peak = max(peak, eq)
            dd = round(((peak - eq) / peak) * 100.0, 2) if peak > 0 else 0.0
            max_dd = max(max_dd, dd)
            equity_curve.append({"trade": idx, "equity": round(eq, 2), "drawdown": -dd})
        markets_info = {}
        for sym in list(config.SYMBOLS):
            with _LOCAL_LOCK:
                m, st_info = dict(market_data.get_market(sym)), dict(_LOCAL_STRUCT.get(sym, {}))
            params = config.get_asset_params(sym, m.get("price"))
            p_cur = float(m.get("price") or params["default_price"])
            pdh, pdl = float(m.get("pdh") or m.get("day_high_24h") or p_cur * 1.015), float(m.get("pdl") or m.get("day_low_24h") or p_cur * 0.985)
            rel_pos = (p_cur - pdl) / max(1e-6, pdh - pdl) if p_cur > 0 else 0.5
            markets_info[sym] = {
                "symbol": sym, "display_name": params["display_name"], "price": p_cur, "session": m.get("session", "ACTIVE"),
                "pdh": pdh, "pdl": pdl, "macro_bias": st_info.get("macro_bias", "NEUTRAL"),
                "adx": round(float(st_info.get("adx") or 24.0), 1), "rsi": round(float(st_info.get("rsi") or 50.0), 1),
                "cvd_pct": round(float(m.get("cvd_ratio") or 0.5) * 100.0, 1),
                "choch_status": st_info.get("choch_status", "NONE"),
                "zone_name": "DISCOUNT" if rel_pos < 0.45 else ("PREMIUM" if rel_pos > 0.55 else "EQUILIBRIUM"),
            }
        btc_m = market_data.get_market("BTCUSDT")
        bal = round(base_cap + pnl, 2)
        return {
            "mode": config.MODE, "auto_trade_enabled": database.get_setting("auto_trade_enabled", "1") == "1",
            "symbols": config.SYMBOLS, "markets": markets_info, "compounding": compounding,
            "wallet": {"balance_usd": bal, "available_usd": bal, "is_live_synced": False},
            "session": btc_m.get("session", "ACTIVE"), "killzone_name": btc_m.get("killzone_name", "OFF_HOURS"),
            "is_dead_hour": btc_m.get("is_dead_hour", False), "news_blackout": btc_m.get("news_blackout", False),
            "realized_pnl_usd": round(pnl, 2), "unrealized_pnl_usd": round(unrealized, 2),
            "day_trades": day_trades, "day_pnl_usd": round(day_pnl, 2),
            "stats": {"wins": len(wins), "losses": len(losses), "total_trades": tot, "win_rate": win_rate, "profit_factor": pf, "max_drawdown_pct": round(max_dd, 2), "expectancy_usd": round(pnl / tot, 2) if tot > 0 else 0.0},
            "equity_curve": equity_curve, "vault": ts, "active": active_rows,
        }
    finally:
        c.close()

def fetch_vault_payload() -> Dict[str, Any]:
    global _LAST_FETCH_TS, _CACHED_PAYLOAD
    now = time.time()
    if _CACHED_PAYLOAD and (now - _LAST_FETCH_TS) < 20.0:
        return _CACHED_PAYLOAD
    for base_url in _get_backend_candidates():
        try:
            resp = requests.get(f"{base_url}/vault-data", timeout=5)
            if resp.status_code == 200:
                _CACHED_PAYLOAD = _enrich_remote_payload(resp.json())
                _LAST_FETCH_TS = now
                return _CACHED_PAYLOAD
        except Exception:
            continue
    _CACHED_PAYLOAD = _build_local_payload()
    _LAST_FETCH_TS = now
    return _CACHED_PAYLOAD

def toggle_bot_state() -> None:
    global _LAST_FETCH_TS
    _LAST_FETCH_TS = 0.0
    for base_url in _get_backend_candidates():
        try:
            if requests.post(f"{base_url}/toggle-bot", timeout=4).status_code == 200:
                return
        except Exception:
            continue
    cur = database.get_setting("auto_trade_enabled", "1")
    database.set_setting("auto_trade_enabled", "0" if cur == "1" else "1")

def add_capital_step(amount_usd: float = 58.0) -> None:
    global _LAST_FETCH_TS
    _LAST_FETCH_TS = 0.0
    for base_url in _get_backend_candidates():
        try:
            if requests.post(f"{base_url}/add-capital", json={"amount_usd": amount_usd}, timeout=4).status_code == 200:
                return
        except Exception:
            continue
    cur_added = float(database.get_setting("added_capital_usd", "0.0") or 0.0)
    database.set_setting("added_capital_usd", str(max(0.0, round(cur_added + amount_usd, 2))))

st.markdown("""<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700;800&family=JetBrains+Mono:wght@500;700;800&display=swap');
[data-stale="true"], .stApp [data-stale="true"], div[data-testid="stAppViewBlockContainer"] * { opacity: 1 !important; transition: none !important; filter: none !important; }
div[data-testid="stStatusWidget"] { display: none !important; }
body, .stApp { background: radial-gradient(circle at top right, #0c1428 0%, #040711 55%); color: #f8fafc; font-family: 'Inter', sans-serif; }
section[data-testid="stSidebar"] { background: #070c18 !important; border-right: 1px solid #1e293b; }
section[data-testid="stSidebar"] * { color: #e2e8f0; }
.block-container { padding-top: 2.8rem !important; padding-bottom: 2.4rem !important; max-width: 1200px; }

/* TOP HEADER & LIVE TICKER SLIDE */
.top-bar { background: linear-gradient(135deg, rgba(15,23,42,0.95) 0%, rgba(9,13,22,0.98) 100%); border: 1px solid rgba(56,189,248,0.22); border-radius: 14px; padding: 14px 18px; margin-bottom: 10px; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; box-shadow: 0 8px 24px rgba(0,0,0,0.35); }
.brand-title { font-size: 1.10rem; font-weight: 800; letter-spacing: 0.06em; color: #f8fafc; font-family: 'JetBrains Mono', monospace; }
.brand-sub { font-size: 0.72rem; color: #94a3b8; margin-top: 4px; }
.status-pill { padding: 6px 12px; border-radius: 999px; font-size: 0.70rem; font-weight: 800; letter-spacing: 0.04em; font-family: 'JetBrains Mono', monospace; }

.ticker-wrap { overflow: hidden; background: rgba(10,15,29,0.92); border: 1px solid #1e293b; border-radius: 10px; padding: 7px 0; margin-bottom: 14px; white-space: nowrap; }
.ticker-track { display: inline-block; animation: sr-marquee 34s linear infinite; }
.ticker-wrap:hover .ticker-track { animation-play-state: paused; }
@keyframes sr-marquee { 0% { transform: translateX(0); } 100% { transform: translateX(-50%); } }
.tick-item { display: inline-flex; align-items: center; gap: 6px; margin: 0 14px; font-family: 'JetBrains Mono', monospace; font-size: 0.72rem; }
.tick-sym { color: #cbd5e1; font-weight: 700; }
.tick-px { color: #f8fafc; font-weight: 800; }

/* KPI & CARD GRIDS */
.kpi-grid, .market-grid, .guard-grid, .spec-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; margin-bottom: 14px; }
@media (min-width: 768px) { .kpi-grid, .guard-grid { grid-template-columns: repeat(4, 1fr); } .spec-grid { grid-template-columns: repeat(2, 1fr); } }
@media (min-width: 960px) { .market-grid { grid-template-columns: repeat(4, 1fr); } }
.kpi-box { background: linear-gradient(180deg, rgba(13,20,38,0.96) 0%, rgba(8,13,24,0.98) 100%); border: 1px solid #1e293b; border-top: 2px solid #38bdf8; border-radius: 11px; padding: 12px 14px; box-shadow: 0 4px 14px rgba(0,0,0,0.22); }
.kpi-box.green { border-top-color: #10b981; }
.kpi-box.amber { border-top-color: #f59e0b; }
.kpi-box.violet { border-top-color: #a855f7; }
.kpi-title { color: #94a3b8; font-size: 0.65rem; font-weight: 700; text-transform: uppercase; letter-spacing: 0.07em; margin-bottom: 5px; }
.kpi-val { font-size: 1.28rem; font-weight: 800; font-family: 'JetBrains Mono', monospace; color: #38bdf8; }
.kpi-sub { color: #64748b; font-size: 0.70rem; margin-top: 4px; }

.sec-title { font-size: 0.82rem; font-weight: 800; text-transform: uppercase; letter-spacing: 0.07em; color: #e2e8f0; margin: 16px 0 9px 0; display: flex; align-items: center; gap: 6px; }
.mkt-card { background: rgba(10,15,29,0.94); border: 1px solid #1e293b; border-radius: 11px; padding: 12px 14px; transition: border-color 0.2s ease; }
.mkt-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 3px; }
.mkt-name { font-size: 0.75rem; font-weight: 700; color: #f1f5f9; }
.mkt-price { font-size: 1.18rem; font-weight: 800; font-family: 'JetBrains Mono', monospace; margin: 3px 0 6px 0; }
.tag-bull { background: rgba(16,185,129,0.14); color: #10b981; border: 1px solid rgba(16,185,129,0.4); padding: 2px 7px; border-radius: 5px; font-size: 0.61rem; font-weight: 700; }
.tag-bear { background: rgba(239,68,68,0.14); color: #ef4444; border: 1px solid rgba(239,68,68,0.4); padding: 2px 7px; border-radius: 5px; font-size: 0.61rem; font-weight: 700; }
.tag-neut { background: rgba(245,158,11,0.14); color: #f59e0b; border: 1px solid rgba(245,158,11,0.4); padding: 2px 7px; border-radius: 5px; font-size: 0.61rem; font-weight: 700; }
.mkt-row { display: flex; justify-content: space-between; font-size: 0.68rem; color: #94a3b8; border-top: 1px solid #131c31; padding-top: 4px; margin-top: 4px; }

.guard-box { background: rgba(8,13,24,0.92); border: 1px solid #172238; border-radius: 9px; padding: 9px 12px; font-size: 0.70rem; color: #94a3b8; }
.prog-bg { width: 100%; height: 5px; background: #1e293b; border-radius: 99px; margin-top: 6px; overflow: hidden; }
.prog-fill { height: 100%; border-radius: 99px; background: linear-gradient(90deg, #38bdf8, #10b981); }

/* POSITIONS & EVENT DESK */
.pos-card { background: rgba(13,21,39,0.95); border-left: 4px solid #38bdf8; border-radius: 10px; padding: 12px 14px; margin-bottom: 9px; border-top: 1px solid #1e293b; border-right: 1px solid #1e293b; border-bottom: 1px solid #1e293b; }
.rr-pill { display: inline-block; padding: 2px 7px; border-radius: 5px; font-size: 0.66rem; font-weight: 700; font-family: 'JetBrains Mono', monospace; margin-left: 4px; }
.rr-sl { background: rgba(239,68,68,0.15); color: #f87171; border: 1px solid rgba(239,68,68,0.35); }
.rr-tp { background: rgba(16,185,129,0.15); color: #34d399; border: 1px solid rgba(16,185,129,0.35); }

.event-desk { background: linear-gradient(135deg, rgba(28,20,48,0.96) 0%, rgba(12,17,34,0.98) 100%); border: 1px solid rgba(251,191,36,0.42); border-radius: 13px; padding: 14px 16px; margin: 12px 0 14px 0; box-shadow: 0 6px 20px rgba(245,158,11,0.08); }
.event-head { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 6px; margin-bottom: 9px; }
.event-title { font-size: 0.85rem; font-weight: 800; letter-spacing: 0.06em; color: #fbbf24; text-transform: uppercase; font-family: 'JetBrains Mono', monospace; }
.event-badge { background: rgba(245,158,11,0.16); color: #fbbf24; border: 1px solid rgba(245,158,11,0.45); padding: 3px 9px; border-radius: 999px; font-size: 0.66rem; font-weight: 700; font-family: 'JetBrains Mono', monospace; }
.event-card { background: rgba(15,23,42,0.90); border-left: 4px solid #fbbf24; border-top: 1px solid rgba(245,158,11,0.28); border-right: 1px solid rgba(245,158,11,0.28); border-bottom: 1px solid rgba(245,158,11,0.28); border-radius: 9px; padding: 12px 14px; margin-bottom: 8px; }
.event-empty { font-size: 0.74rem; color: #cbd5e1; background: rgba(15,23,42,0.58); border: 1px dashed rgba(245,158,11,0.35); border-radius: 9px; padding: 11px 13px; line-height: 1.45; }

/* STRATEGY SPEC CARDS */
.spec-card { background: rgba(10,15,29,0.95); border: 1px solid #1e293b; border-left: 3px solid #38bdf8; border-radius: 10px; padding: 12px 14px; }
.spec-card.gold { border-left-color: #fbbf24; }
.spec-card.green { border-left-color: #10b981; }
.spec-card.violet { border-left-color: #a855f7; }
.spec-h { font-size: 0.78rem; font-weight: 800; color: #f8fafc; margin-bottom: 5px; }
.spec-p { font-size: 0.72rem; color: #94a3b8; line-height: 1.48; }
</style>""", unsafe_allow_html=True)

def _render_sidebar(payload: Dict[str, Any]):
    mode = payload.get("mode", "PAPER")
    auto_on = payload.get("auto_trade_enabled", True)
    comp = payload.get("compounding", {})
    c_mult = float(comp.get("lot_multiplier", 1.0))
    c_act_eq = float(comp.get("active_trading_equity_usd", config.START_EQUITY))

    with st.sidebar:
        st.markdown("### ⚡ SR QuantX Command")
        st.caption(f"Mode: **{mode}** • Status: **{'ONLINE' if auto_on else 'PAUSED'}**")
        st.markdown("---")

        st.markdown("#### 🎛️ Radar Display Controls")
        disp_n = st.slider("Spotlight Coins", min_value=4, max_value=16, value=int(getattr(config, "DISPLAY_SCANNER_CARDS", 8)), step=2)
        bias_filter = st.selectbox("Filter Radar Bias", ["All Assets", "Bullish Only", "Bearish Only", "Breakouts Only"], index=0)
        show_ticker = st.toggle("Show Live Ticker Slide", value=True)

        st.markdown("---")
        st.markdown("#### ⚙️ Engine Actions")
        if st.button("⏯ Pause / Resume Engine", use_container_width=True, key="sb_toggle"):
            toggle_bot_state()
            st.rerun()
        if st.button("➕ Add ₹5,000 ($58) Capital", use_container_width=True, key="sb_cap"):
            add_capital_step(58.0)
            st.rerun()
        if st.button("🔄 Force Sync Now", use_container_width=True, key="sb_sync"):
            global _LAST_FETCH_TS
            _LAST_FETCH_TS = 0.0
            st.rerun()

        st.markdown("---")
        st.markdown("#### 🛡️ Active Risk Desk")
        st.caption(f"• Active Risk: **{config.RISK_PCT*100:.1f}% – {config.A_PLUS_RISK_PCT*100:.1f}%** (~${c_act_eq*config.RISK_PCT:.2f})")
        st.caption(f"• Lot Multiplier: **{c_mult:.2f}x**")
        st.caption(f"• Daily Profit Lock: **+${config.DAILY_PROFIT_TARGET * max(1.0, c_mult):.2f}**")
        st.caption(f"• Daily Max Loss: **-${config.MAX_DAILY_LOSS * max(1.0, c_mult):.2f}**")
        st.caption("• Exit Engine: **Pure Direct SL / Direct TP**")

    return disp_n, bias_filter, show_ticker

def _render_dashboard_body(disp_n: int, bias_filter: str, show_ticker: bool, payload: Dict[str, Any]):
    mode, auto_on = payload.get("mode", "PAPER"), payload.get("auto_trade_enabled", True)
    wallet = payload.get("wallet", {})
    bal_usd = float(wallet.get("balance_usd") or config.START_EQUITY)
    avail_usd = float(wallet.get("available_usd") or bal_usd)
    used_margin = max(0.0, round(bal_usd - avail_usd, 2))
    realized_pnl, unrealized_pnl = float(payload.get("realized_pnl_usd", 0.0)), float(payload.get("unrealized_pnl_usd", 0.0))
    day_trades, day_pnl = int(payload.get("day_trades", 0)), float(payload.get("day_pnl_usd", 0.0))
    stats, comp = payload.get("stats", {}), payload.get("compounding", {})
    markets, active_list, vault_trades, eq_curve = payload.get("markets", {}), payload.get("active", []), payload.get("vault", []), payload.get("equity_curve", [])

    event_active = [tr for tr in active_list if _is_event_trade(tr)]
    regular_active = [tr for tr in active_list if not _is_event_trade(tr)]
    event_history = [tr for tr in vault_trades if _is_event_trade(tr)]
    ev_closed = [tr for tr in event_history if tr.get("stage") == "CLOSED"]
    ev_wins = sum(1 for tr in ev_closed if float(tr.get("realized_pnl_usd") or 0.0) > 0)
    ev_pnl = round(sum(float(tr.get("realized_pnl_usd") or 0.0) for tr in event_history), 2)
    ev_wr = round((ev_wins / len(ev_closed)) * 100.0, 1) if ev_closed else 0.0

    # 1. INSTITUTIONAL HEADER BAR
    s_bg = "rgba(16,185,129,0.14)" if auto_on else "rgba(239,68,68,0.14)"
    s_bd = "#10b981" if auto_on else "#ef4444"
    s_tx = f"● {mode} ENGINE ONLINE" if auto_on else "⏸ ENGINE PAUSED"
    st.markdown(f'<div class="top-bar"><div><div class="brand-title">⚡ SR QUANTX — INSTITUTIONAL TERMINAL</div><div class="brand-sub">{payload.get("session", "ACTIVE")} • {payload.get("killzone_name", "OFF_HOURS").replace("_", " ")} • 25x Leverage • Pure Direct SL/TP • {len(markets)} Deep-Scanned Assets</div></div><div class="status-pill" style="background:{s_bg};border:1px solid {s_bd};color:{s_bd};">{s_tx}</div></div>', unsafe_allow_html=True)

    # 2. LIVE SCROLLING TICKER SLIDE
    if show_ticker and markets:
        priority_syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "PAXGUSDT", "XRPUSDT", "BNBUSDT", "AVAXUSDT", "DOGEUSDT", "SUIUSDT", "LINKUSDT"]
        tick_syms = [s for s in priority_syms if s in markets] + [s for s in list(markets.keys()) if s not in priority_syms][:6]
        tick_chunks = []
        for s in tick_syms[:12]:
            m = markets[s]
            short_s = s.replace("USDT", "")
            bias = m.get("macro_bias", "NEUTRAL")
            b_clr = "#10b981" if bias == "BULLISH" else ("#ef4444" if bias == "BEARISH" else "#f59e0b")
            arrow = "▲" if bias == "BULLISH" else ("▼" if bias == "BEARISH" else "•")
            tick_chunks.append(f'<span class="tick-item"><span class="tick-sym">{short_s}</span><span class="tick-px">{_fmt_p(float(m.get("price") or 0))}</span><span style="color:{b_clr};font-weight:700;">{arrow} {float(m.get("cvd_pct") or 50):.0f}%</span></span>')
        strip_html = "".join(tick_chunks)
        st.markdown(f'<div class="ticker-wrap"><div class="ticker-track">{strip_html}{strip_html}</div></div>', unsafe_allow_html=True)

    # 3. PRIMARY PORTFOLIO KPI GRID
    pnl_clr, upnl_clr = ("#10b981" if realized_pnl >= 0 else "#ef4444"), ("#10b981" if unrealized_pnl >= 0 else "#ef4444")
    st.markdown(f'<div class="kpi-grid"><div class="kpi-box"><div class="kpi-title">PORTFOLIO EQUITY</div><div class="kpi-val">${bal_usd:,.2f}</div><div class="kpi-sub">₹{bal_usd*USD_INR:,.0f} • Free: ${avail_usd:,.2f}</div></div><div class="kpi-box green"><div class="kpi-title">NET REALIZED PNL</div><div class="kpi-val" style="color:{pnl_clr};">${realized_pnl:+.2f}</div><div class="kpi-sub">₹{realized_pnl*USD_INR:+,.0f} • Expectancy: ${stats.get("expectancy_usd",0.0):+.2f}</div></div><div class="kpi-box amber"><div class="kpi-title">OPEN FLOATING PNL</div><div class="kpi-val" style="color:{upnl_clr};">${unrealized_pnl:+.2f}</div><div class="kpi-sub">Active: {len(active_list)}/{config.MAX_OPEN_TRADES} • Margin: ${used_margin:.2f}</div></div><div class="kpi-box violet"><div class="kpi-title">WIN RATE &amp; PROFIT FACTOR</div><div class="kpi-val">{stats.get("win_rate",0.0):.1f}%</div><div class="kpi-sub">{stats.get("wins",0)}W / {stats.get("losses",0)}L • PF: {stats.get("profit_factor",0.0):.2f} • DD: -{stats.get("max_drawdown_pct",0.0):.1f}%</div></div></div>', unsafe_allow_html=True)

    # 4. 15-DAY COMPOUNDING & WITHDRAWAL VAULT
    c_15d = float(comp.get("cycle_15d_net_pnl_usd", realized_pnl))
    c_gross = float(comp.get("total_gross_pnl_usd", realized_pnl))
    c_fees = float(comp.get("total_brokerage_usd", 0.0))
    c_with = float(comp.get("withdrawable_usd", max(0.0, realized_pnl * 0.70)))
    c_act_eq = float(comp.get("active_trading_equity_usd", bal_usd))
    c_mult = float(comp.get("lot_multiplier", 1.0))
    c_stat = comp.get("scaling_status", "BASE LOT SIZE")
    c_clr = "#10b981" if c_15d >= 0 else "#ef4444"

    st.markdown('<div class="sec-title">🏛️ 15-Day Compounding, Lot Scaling &amp; Withdrawal Vault</div>', unsafe_allow_html=True)
    st.markdown(f'<div class="kpi-grid"><div class="kpi-box"><div class="kpi-title">15-DAY NET PNL (AFTER FEES)</div><div class="kpi-val" style="color:{c_clr};">${c_15d:+.2f}</div><div class="kpi-sub">₹{c_15d*USD_INR:+,.0f} • Gross: ${c_gross:+.2f}</div></div><div class="kpi-box green"><div class="kpi-title">FREE FOR WITHDRAWAL (70%)</div><div class="kpi-val" style="color:#10b981;">${c_with:.2f}</div><div class="kpi-sub">₹{c_with*USD_INR:,.0f} Safe to Withdraw</div></div><div class="kpi-box violet"><div class="kpi-title">COMPOUNDED TRADING CAP (30%)</div><div class="kpi-val">${c_act_eq:.2f}</div><div class="kpi-sub">Lot Scale: {c_mult:.2f}x ({c_stat})</div></div><div class="kpi-box amber"><div class="kpi-title">TOTAL BROKERAGE DEDUCTED</div><div class="kpi-val" style="color:#f59e0b;">-${c_fees:.2f}</div><div class="kpi-sub">-₹{c_fees*USD_INR:,.0f} (Delta Fee + GST)</div></div></div>', unsafe_allow_html=True)

    # 5. DAILY GUARDRAILS & PROFIT-TARGET PROGRESS BAR
    dead_ok = "BLOCKED" if payload.get("is_dead_hour") else "ACTIVE"
    news_ok = "BLACKOUT" if payload.get("news_blackout") else "CLEAR"
    day_target = float(getattr(config, "DAILY_PROFIT_TARGET", 10.0)) * max(1.0, c_mult)
    target_pct = max(0.0, min(100.0, (day_pnl / max(1e-6, day_target)) * 100.0))
    st.markdown(f'<div class="guard-grid"><div class="guard-box"><b>DAILY TRADES:</b> <span style="color:#f8fafc;">{day_trades} / {config.MAX_DAILY_TRADES}</span><div class="prog-bg"><div class="prog-fill" style="width:{min(100.0, (day_trades/max(1,config.MAX_DAILY_TRADES))*100):.0f}%;"></div></div></div><div class="guard-box"><b>DAILY TARGET LOCK:</b> <span style="color:#10b981;">${day_pnl:+.2f} / +${day_target:.2f}</span><div class="prog-bg"><div class="prog-fill" style="width:{target_pct:.0f}%;"></div></div></div><div class="guard-box"><b>ACTIVE LOT RISK:</b> <span style="color:#38bdf8;">{config.RISK_PCT*100:.1f}% (~${c_act_eq*config.RISK_PCT:.2f})</span><div style="font-size:0.64rem;color:#64748b;margin-top:4px;">Max Loss: -${config.MAX_DAILY_LOSS * max(1.0, c_mult):.2f}</div></div><div class="guard-box"><b>LIQUIDITY / NEWS:</b> <span style="color:#10b981;">{dead_ok} / {news_ok}</span><div style="font-size:0.64rem;color:#64748b;margin-top:4px;">Open Slide Menu (☰) for Controls</div></div></div>', unsafe_allow_html=True)

    # 6. DEDICATED 4H EVENT LEVEL SIGNAL DESK
    ev_pnl_clr = "#10b981" if ev_pnl >= 0 else "#ef4444"
    ev_status_txt = f"🔥 {len(event_active)} LIVE EVENT TRADE" if event_active else f"📡 WATCHING 4H LEVELS • {len(event_history)} TOTAL"
    ev_html = (
        f'<div class="event-desk">'
        f'<div class="event-head">'
        f'<span class="event-title">⚡ EVENT LEVEL SIGNAL DESK (4H MAJOR LIQUIDITY REVERSAL)</span>'
        f'<span class="event-badge">{ev_status_txt} | WR: {ev_wr:.0f}% | Net: <span style="color:{ev_pnl_clr};">${ev_pnl:+.2f}</span></span>'
        f'</div>'
    )
    if event_active:
        for tr in event_active:
            upnl = float(tr.get("unrealized_pnl_usd") or 0.0)
            u_clr = "#10b981" if upnl >= 0 else "#ef4444"
            side = tr.get("direction", "LONG")
            side_clr = "#10b981" if side == "LONG" else "#ef4444"
            rr_val = abs(float(tr["tp1_price"]) - float(tr["entry_price"])) / max(1e-9, abs(float(tr["entry_price"]) - float(tr["stop_price"])))
            ev_html += (
                f'<div class="event-card" style="border-left-color:{side_clr};">'
                f'<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;">'
                f'<b style="font-size:0.90rem;color:#fef08a;">⚡ {tr.get("symbol")} • <span style="color:{side_clr};">{side}</span> ({tr.get("setup_name")})</b>'
                f'<span style="color:{u_clr};font-weight:800;font-size:0.96rem;font-family:\'JetBrains Mono\',monospace;">${upnl:+.2f} (₹{upnl*USD_INR:+,.0f})</span>'
                f'</div>'
                f'<div style="font-size:0.74rem;color:#cbd5e1;margin-top:7px;">'
                f'Entry: <b>{_fmt_p(float(tr["entry_price"]))}</b> '
                f'<span class="rr-pill rr-sl">SL {_fmt_p(float(tr["stop_price"]))} (-1R)</span>'
                f'<span class="rr-pill rr-tp">TP {_fmt_p(float(tr["tp1_price"]))} (+{rr_val:.2f}R)</span>'
                f'</div></div>'
            )
    else:
        ev_html += (
            f'<div class="event-empty">'
            f'Abhi koi <b>4H Event Level Signal</b> active nahi hai — Engine <b>{len(markets)} institutional coins</b> par <b>4H Major Liquidity Sweep Reversals</b> (Score 99.8 • Real Institutional Buyers/Sellers ≥60% • Direct 1:2R–1:4R Liquidity TP) scan kar raha hai.'
            f'</div>'
        )
    ev_html += '</div>'
    st.markdown(ev_html, unsafe_allow_html=True)

    # 7. LIVE SPOTLIGHT RADAR (FILTERABLE FROM SLIDE SIDEBAR)
    st.markdown(f'<div class="sec-title">🔥 Live Spotlight Radar (Top {disp_n} Movers • Filter: {bias_filter})</div>', unsafe_allow_html=True)
    if markets:
        active_syms = {t.get("symbol") for t in active_list if t.get("symbol")}
        recent_closed_syms = {t.get("symbol") for t in vault_trades[:6] if t.get("stage") == "CLOSED" and t.get("symbol")}
        scored_mkts = []
        for sym, m in markets.items():
            bias = m.get("macro_bias", "NEUTRAL")
            tier, heat, badge = _calc_mover_heat_score(sym, m, active_syms, recent_closed_syms)
            if bias_filter == "Bullish Only" and bias != "BULLISH":
                continue
            if bias_filter == "Bearish Only" and bias != "BEARISH":
                continue
            if bias_filter == "Breakouts Only" and "BREAKOUT" not in badge and tier < 2:
                continue
            scored_mkts.append((tier, heat, badge, sym, m))
        scored_mkts.sort(key=lambda x: (x[0], x[1]), reverse=True)

        if scored_mkts:
            cards_html = '<div class="market-grid">'
            for tier, heat, badge, sym, m in scored_mkts[:disp_n]:
                p, bias, adx, cvd, rsi = float(m.get("price") or 0.0), m.get("macro_bias", "NEUTRAL"), float(m.get("adx") or 22.0), float(m.get("cvd_pct") or 50.0), float(m.get("rsi") or 50.0)
                pdh, pdl, zone = float(m.get("pdh") or 0.0), float(m.get("pdl") or 0.0), m.get("zone_name", "EQUILIBRIUM")
                t_cls, t_txt = ("tag-bull", "▲ BULLISH") if bias == "BULLISH" else (("tag-bear", "▼ BEARISH") if bias == "BEARISH" else ("tag-neut", "• NEUTRAL"))
                p_clr = "#fbbf24" if "PAXG" in sym else ("#38bdf8" if tier == 2 else "#f8fafc")
                card_border = "border: 1px solid #38bdf8; box-shadow: 0 0 12px rgba(56,189,248,0.18);" if tier == 2 else ""
                short_name = m.get("display_name", sym).split("(")[0].strip()
                flow_txt = f"Buy {cvd:.0f}%" if cvd >= 50 else f"Sell {100-cvd:.0f}%"
                flow_clr = "#10b981" if cvd >= 52 else ("#ef4444" if cvd <= 48 else "#94a3b8")
                cards_html += f'<div class="mkt-card" style="{card_border}"><div class="mkt-head"><span class="mkt-name">{short_name}</span><span class="{t_cls}">{t_txt}</span></div><div class="mkt-price" style="color:{p_clr};">{_fmt_p(p)}</div><div class="mkt-row"><span>Radar Status:</span><b style="color:#38bdf8;">{badge} ({heat:.0f}%)</b></div><div class="mkt-row"><span>SMC / ADX / RSI:</span><b style="color:#e2e8f0;">{zone[:4]} • {adx:.0f} / {rsi:.0f}</b></div><div class="mkt-row"><span>CVD Delta:</span><b style="color:{flow_clr};">{flow_txt}</b></div><div class="mkt-row"><span>PDH / PDL:</span><b>{_fmt_p(pdh)} / {_fmt_p(pdl)}</b></div></div>'
            cards_html += '</div>'
            st.markdown(cards_html, unsafe_allow_html=True)
        else:
            st.caption(f"No coins currently match the '{bias_filter}' filter.")

    # 8. REGULAR OPEN POSITIONS
    st.markdown(f'<div class="sec-title">⚡ Regular Open Positions ({len(regular_active)} • Total Active: {len(active_list)}/{config.MAX_OPEN_TRADES})</div>', unsafe_allow_html=True)
    if regular_active:
        for tr in regular_active:
            upnl = float(tr.get("unrealized_pnl_usd") or 0.0)
            u_clr, side = ("#10b981" if upnl >= 0 else "#ef4444"), tr.get("direction", "LONG")
            b_clr = "#10b981" if side == "LONG" else "#ef4444"
            rr_val = abs(float(tr["tp1_price"]) - float(tr["entry_price"])) / max(1e-9, abs(float(tr["entry_price"]) - float(tr["stop_price"])))
            st.markdown(f'<div class="pos-card" style="border-left-color:{b_clr};"><div style="display:flex;justify-content:space-between;align-items:center;"><b style="font-size:0.88rem;">{tr.get("symbol")} • {side} ({tr.get("setup_name")})</b><span style="color:{u_clr};font-weight:800;font-size:0.94rem;font-family:\'JetBrains Mono\',monospace;">${upnl:+.2f} (₹{upnl*USD_INR:+,.0f})</span></div><div style="font-size:0.74rem;color:#94a3b8;margin-top:7px;">Entry: <b>{_fmt_p(float(tr["entry_price"]))}</b> <span class="rr-pill rr-sl">SL {_fmt_p(float(tr["stop_price"]))} (-1R)</span><span class="rr-pill rr-tp">TP {_fmt_p(float(tr["tp1_price"]))} (+{rr_val:.2f}R)</span></div></div>', unsafe_allow_html=True)
    else:
        st.caption(f"No regular open positions — Background Radar sweeping 120+ Delta assets ({len(markets)} deep-scanned) & waiting for institutional buyer/seller confirmation.")

    # 9. ANALYTICS & EXECUTION TABS
    tab1, tab2, tab3, tab4 = st.tabs(["⚡ Event Signal Log", "📜 All Execution Log", "📈 Equity Curve", "📊 Strategy & Risk Specs"])
    with tab1:
        if event_history:
            df_ev = pd.DataFrame([{
                "Time (UTC)": str(t.get("opened_at_utc", ""))[11:19], "Asset": str(t.get("symbol", "")).replace("USDT", ""),
                "Side": t.get("direction"), "Event Setup": t.get("setup_name"), "Entry": _fmt_p(float(t.get("entry_price") or 0)),
                "SL": _fmt_p(float(t.get("stop_price") or 0)), "Direct TP": _fmt_p(float(t.get("tp1_price") or 0)),
                "Status": t.get("close_reason") or "ACTIVE",
                "Fee ($)": f"-${float(t.get('total_fee_usd') or 0.0):.2f}", "Net PnL ($)": f"${float(t.get('realized_pnl_usd') or 0.0):+.2f}",
            } for t in event_history])
            st.dataframe(df_ev, use_container_width=True, hide_index=True)
        else:
            st.caption("Abhi tak koi 4H Event Level Signal trade record nahi hua hai. Jaise hi 4H Event Signal aayega, uska pura history log yahan dikhega.")
    with tab2:
        if vault_trades:
            df_log = pd.DataFrame([{
                "Time (UTC)": str(t.get("opened_at_utc", ""))[11:19], "Asset": str(t.get("symbol", "")).replace("USDT", ""),
                "Side": t.get("direction"), "Strategy": t.get("setup_name"), "Entry": _fmt_p(float(t.get("entry_price") or 0)),
                "SL": _fmt_p(float(t.get("stop_price") or 0)), "Exit Reason": t.get("close_reason") or "ACTIVE",
                "Gross ($)": f"${(float(t.get('realized_pnl_usd') or 0.0) + float(t.get('total_fee_usd') or 0.0)):+.2f}",
                "Fee ($)": f"-${float(t.get('total_fee_usd') or 0.0):.2f}", "Net PnL ($)": f"${float(t.get('realized_pnl_usd') or 0.0):+.2f}",
            } for t in vault_trades])
            st.dataframe(df_log, use_container_width=True, hide_index=True)
        else:
            st.caption("No historical trades recorded yet.")
    with tab3:
        if len(eq_curve) > 1:
            st.line_chart(pd.DataFrame(eq_curve).set_index("trade")[["equity"]], height=220)
        else:
            st.caption("Equity curve will render automatically after the first closed trade.")
    with tab4:
        st.markdown(
            f'<div class="spec-grid">'
            f'<div class="spec-card gold"><div class="spec-h">⚡ 4H Event Level Reversal (Score 99.8)</div><div class="spec-p">Rare high-payoff sniper — fires ONLY on major <b>4H liquidity sweeps</b> with <b>≥60% institutional taker dominance</b>, <b>1.35x volume surge</b>, and candle High/Low takeover. Direct opposite-4H liquidity TP (<b>2.0R–4.0R</b>) with full A+ sizing.</div></div>'
            f'<div class="spec-card"><div class="spec-h">🎯 Panic Point &amp; Structural Setups (95.5–99.5)</div><div class="spec-p">Enters ONLY when real buyers/sellers are confirmed (<b>≥57% / ≤43% taker flow + CVD aligned</b>) and opposite party SL is intact. Targets exact opposite liquidity (<b>1.5R–2.8R</b>) and auto-skips any trade <b>&lt; 1.50R</b>.</div></div>'
            f'<div class="spec-card green"><div class="spec-h">🛑 Pure Direct SL / Direct TP (Zero Emotion)</div><div class="spec-p">Zero Break-Even, zero partial booking, zero early invalidation cuts. 100% quantity exits strictly on <b>Direct Structural SL</b> (protected wick + 0.35x ATR pad) or <b>Direct Opposite-Liquidity TP</b>.</div></div>'
            f'<div class="spec-card violet"><div class="spec-h">🏛️ Proportional Scaling &amp; 70/30 Vault</div><div class="spec-p">Base <b>₹5,000 ($58)</b> scales lot sizes &amp; daily targets automatically on every +$58 deposit (<b>{c_mult:.2f}x</b> active multiplier). <b>70% profit withdrawal wall</b> + <b>30% compounding</b> + 2-SL chop pause.</div></div>'
            f'</div>',
            unsafe_allow_html=True,
        )

def main() -> None:
    payload = fetch_vault_payload()
    disp_n, bias_filter, show_ticker = _render_sidebar(payload)

    if hasattr(st, "fragment"):
        @st.fragment(run_every="30s")
        def _live_fragment():
            live_payload = fetch_vault_payload()
            _render_dashboard_body(disp_n, bias_filter, show_ticker, live_payload)
        _live_fragment()
    else:
        _render_dashboard_body(disp_n, bias_filter, show_ticker, payload)

if __name__ == "__main__":
    main()
