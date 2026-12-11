import logging
import config, market_data

log = logging.getLogger("SMCEngine")

def _parse_candle(c):
    if isinstance(c, dict):
        v = float(c.get("vol", 1.0))
        bv = c.get("buy_vol")
        if bv is None:
            rng = max(1e-6, float(c.get("high", 0.0)) - float(c.get("low", 0.0)))
            bv = v * ((float(c.get("close", 0.0)) - float(c.get("low", 0.0))) / rng)
        return float(c.get("open", 0.0)), float(c.get("high", 0.0)), float(c.get("low", 0.0)), float(c.get("close", 0.0)), v, int(c.get("time", 0)), float(bv)
    v = float(c[5]) if len(c) > 5 else 1.0
    bv = float(c[9]) if len(c) > 9 else (v * 0.5)
    return float(c[1]), float(c[2]), float(c[3]), float(c[4]), v, (int(c[0]) if len(c) > 0 else 0), bv

def _calc_ema(values: list, period: int) -> float:
    if not values:
        return 0.0
    if len(values) < period:
        return sum(values) / len(values)
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = (v * k) + (ema * (1.0 - k))
    return ema

def _calc_rsi(closes: list, period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    avg_gain, avg_loss = sum(gains[:period]) / period, sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    return 100.0 if avg_loss <= 1e-9 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))

def _calc_atr(parsed_candles: list, period: int = 14, default_atr: float = 220.0) -> float:
    if len(parsed_candles) < 2:
        return default_atr
    trs = [max(parsed_candles[i][1] - parsed_candles[i][2], abs(parsed_candles[i][1] - parsed_candles[i - 1][3]), abs(parsed_candles[i][2] - parsed_candles[i - 1][3])) for i in range(1, len(parsed_candles))]
    recent = trs[-period:] if len(trs) >= period else trs
    return sum(recent) / len(recent)

def _calc_adx(highs: list, lows: list, closes: list, period: int = 14) -> float:
    n = len(closes)
    if n < period * 2:
        return 25.0
    tr, plus_dm, minus_dm = [], [], []
    for i in range(1, n):
        hd, ld = highs[i] - highs[i - 1], lows[i - 1] - lows[i]
        tr.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
        plus_dm.append(hd if (hd > ld and hd > 0) else 0.0)
        minus_dm.append(ld if (ld > hd and ld > 0) else 0.0)
    tr_s, p_s, m_s, dx = sum(tr[:period]), sum(plus_dm[:period]), sum(minus_dm[:period]), []
    for i in range(period, len(tr)):
        tr_s = tr_s - (tr_s / period) + tr[i]
        p_s = p_s - (p_s / period) + plus_dm[i]
        m_s = m_s - (m_s / period) + minus_dm[i]
        dip, dim = (p_s / (tr_s + 1e-9)) * 100.0, (m_s / (tr_s + 1e-9)) * 100.0
        dx.append((abs(dip - dim) / (dip + dim + 1e-9)) * 100.0)
    if len(dx) < period:
        return sum(dx) / max(1, len(dx))
    adx = sum(dx[:period]) / period
    for d in dx[period:]:
        adx = (adx * (period - 1) + d) / period
    return round(float(adx), 1)

def _calc_vwap(closed_15: list, lookback: int = 48) -> float:
    bars = closed_15[-lookback:] if len(closed_15) >= lookback else closed_15
    if not bars:
        return 0.0
    pv = sum(((b[1] + b[2] + b[3]) / 3.0) * max(1e-6, b[4]) for b in bars)
    vv = sum(max(1e-6, b[4]) for b in bars)
    return pv / max(1e-6, vv)

def _detect_order_blocks(closed_15: list, atr: float) -> tuple:
    if len(closed_15) < 12:
        return None, None
    bull_ob, bear_ob = None, None
    recent = closed_15[-18:-1]
    for i in range(len(recent) - 2):
        c0, c1, c2 = recent[i], recent[i + 1], recent[i + 2]
        if c0[3] < c0[0] and c1[3] > c1[0] and (c2[3] - c0[2]) >= (atr * 0.80) and c1[3] > c0[1]:
            bull_ob = (c0[2], c0[1])
        if c0[3] > c0[0] and c1[3] < c1[0] and (c0[1] - c2[3]) >= (atr * 0.80) and c1[3] < c0[2]:
            bear_ob = (c0[2], c0[1])
    return bull_ob, bear_ob

def _detect_fvg_and_displacement(closed_15: list, atr: float, min_gap: float) -> tuple:
    if len(closed_15) < 6:
        return False, False
    bull_fvg, bear_fvg = False, False
    gap_thresh = max(min_gap * 0.30, atr * 0.10)
    for i in range(len(closed_15) - 4, len(closed_15)):
        c_m2, c_m1, c_cur = closed_15[i - 2], closed_15[i - 1], closed_15[i]
        if (c_cur[2] - c_m2[1]) >= gap_thresh and (c_m1[3] > c_m1[0]):
            bull_fvg = True
        if (c_m2[2] - c_cur[1]) >= gap_thresh and (c_m1[3] < c_m1[0]):
            bear_fvg = True
    lb = closed_15[-1]
    if lb[3] > lb[0] and abs(lb[3] - lb[0]) >= (atr * 0.55):
        bull_fvg = True
    if lb[3] < lb[0] and abs(lb[3] - lb[0]) >= (atr * 0.55):
        bear_fvg = True
    return bull_fvg, bear_fvg

def _detect_event_level_signal(structure: dict, closed_15: list, atr: float) -> tuple:
    """
    Gautam Jha Masterclass 1.0 — Strict 4H Event Level Reversal Signal (Zero Falling-Knife):
    1. ONLY major established 4H Liquidity High/Low (no noisy 1H levels).
    2. Price sweeps/hunts that 4H level in the last 4 bars and closes back inside.
    3. STRICT Real Buyer/Seller Takeover (Candle High/Low Break + Clean Body):
       - LONG: Strong green candle closing ABOVE previous candle's HIGH (cl > prev_h) & above 4H low.
       - SHORT: Strong red candle closing BELOW previous candle's LOW (cl < prev_l) & below 4H high.
    Returns (direction, raw_sl, tf_label, swept_level) or (None, None, None, None).
    """
    if len(closed_15) < 6 or atr <= 0:
        return None, None, None, None
    c, prev = closed_15[-1], closed_15[-2]
    o, h, l, cl = c[0], c[1], c[2], c[3]
    prev_h, prev_l = prev[1], prev[2]
    rng = max(1e-6, h - l)
    body_ratio = abs(cl - o) / rng
    lower_wick_ratio = (min(o, cl) - l) / rng
    upper_wick_ratio = (h - max(o, cl)) / rng

    sweep_low = min(x[2] for x in closed_15[-4:])
    sweep_high = max(x[1] for x in closed_15[-4:])

    lvl_high = structure.get("event_4h_high")
    lvl_low = structure.get("event_4h_low")

    # BULLISH 4H EVENT REVERSAL: Swept 4H Major Low -> Real Buyer Takeover
    if lvl_low and lvl_low > 0:
        if (sweep_low <= lvl_low + atr * 0.05) and (cl > lvl_low) and (cl > o) and (cl > prev_h):
            if (body_ratio >= 0.45) and (upper_wick_ratio <= 0.25):
                return "LONG", sweep_low, "4H", lvl_low

    # BEARISH 4H EVENT REVERSAL: Swept 4H Major High -> Real Seller Takeover
    if lvl_high and lvl_high > 0:
        if (sweep_high >= lvl_high - atr * 0.05) and (cl < lvl_high) and (cl < o) and (cl < prev_l):
            if (body_ratio >= 0.45) and (lower_wick_ratio <= 0.25):
                return "SHORT", sweep_high, "4H", lvl_high

    return None, None, None, None

def _detect_panic_point_setup(closed_15: list, atr: float) -> tuple:
    """
    Gautam Jha Masterclass 1.0 — 5-Rule Panic Point (PP) + Unswept Other-Party Liquidity Detector:
    1. Strong prior impulse (>= 2.2x ATR) in last 36 bars
    2. Clear retracement to Panic Point (35%–80% pullback)
    3. CRITICAL: Opposite swing high/low NOT broken yet (Other Party's SL is STILL INTACT as target magnet!)
    4. Recent bars test/sweep the Panic Point and close back with strong buyer/seller protection
    Returns (direction, raw_sl, intact_target) or (None, None, None).
    """
    if len(closed_15) < 28 or atr <= 0:
        return None, None, None
    win = closed_15[-36:]
    highs = [x[1] for x in win]
    lows = [x[2] for x in win]
    cur = win[-1]
    cl = cur[3]

    # Check BULLISH Panic Point (Uptrend -> Retracement -> Unswept High -> Buyer Protection)
    hi_idx = max(range(4, len(win) - 4), key=lambda i: highs[i])
    imp_high = highs[hi_idx]
    base_low = min(lows[:hi_idx])
    imp_size = imp_high - base_low
    if imp_size >= atr * 2.2:
        after_hi = win[hi_idx + 1:]
        if max(x[1] for x in after_hi) <= imp_high + atr * 0.05:
            pp_low = min(x[2] for x in after_hi)
            retrace_pct = (imp_high - pp_low) / max(1e-9, imp_size)
            if 0.35 <= retrace_pct <= 0.80:
                recent_low = min(x[2] for x in win[-4:])
                if (recent_low <= pp_low + atr * 0.25) and (cl > pp_low + atr * 0.15) and ((imp_high - cl) >= atr * 1.40):
                    return "LONG", recent_low, imp_high

    # Check BEARISH Panic Point (Downtrend -> Retracement -> Unswept Low -> Seller Protection)
    lo_idx = min(range(4, len(win) - 4), key=lambda i: lows[i])
    imp_low = lows[lo_idx]
    base_high = max(highs[:lo_idx])
    imp_size = base_high - imp_low
    if imp_size >= atr * 2.2:
        after_lo = win[lo_idx + 1:]
        if min(x[2] for x in after_lo) >= imp_low - atr * 0.05:
            pp_high = max(x[1] for x in after_lo)
            retrace_pct = (pp_high - imp_low) / max(1e-9, imp_size)
            if 0.35 <= retrace_pct <= 0.80:
                recent_high = max(x[1] for x in win[-4:])
                if (recent_high >= pp_high - atr * 0.25) and (cl < pp_high - atr * 0.15) and ((cl - imp_low) >= atr * 1.40):
                    return "SHORT", recent_high, imp_low

    return None, None, None

def get_structure(market_dict: dict, symbol: str = "BTCUSDT") -> dict:
    klines = market_dict.get("klines", {})
    k15, k1h, k4h = klines.get("15m", []), klines.get("1h", []), klines.get("4h", [])
    if len(k15) < 35:
        return {}
    p15 = [_parse_candle(c) for c in k15]
    closed_15 = p15[:-1]
    highs, lows, closes, vols = [p[1] for p in closed_15], [p[2] for p in closed_15], [p[3] for p in closed_15], [p[4] for p in closed_15]
    cur_close = closes[-1]
    asset_params = config.get_asset_params(symbol, market_dict.get("price") or cur_close)
    atr_15m = _calc_atr(closed_15, 14, default_atr=asset_params["default_atr"])
    rsi_15m = _calc_rsi(closes, 14)
    adx_15m = _calc_adx(highs, lows, closes, 14)
    vol_sma20 = sum(vols[-20:]) / min(len(vols), 20)
    ema9, ema20, ema50, ema200 = _calc_ema(closes, 9), _calc_ema(closes, 20), _calc_ema(closes, 50), _calc_ema(closes, min(len(closes), 200))
    bb_mid = sum(closes[-20:]) / 20.0
    bb_std = (sum((x - bb_mid) ** 2 for x in closes[-20:]) / 20.0) ** 0.5
    bb_bandwidth = (4.0 * bb_std) / (bb_mid + 1e-9)

    swing_lookback = min(len(closed_15) - 4, getattr(config, "SWING_LOOKBACK_BARS", 96))
    swing_high, swing_low = max(highs[-swing_lookback - 3 : -3]), min(lows[-swing_lookback - 3 : -3])
    pdh, pdl, daily_open = market_dict.get("pdh"), market_dict.get("pdl"), market_dict.get("daily_open")
    day_high_24h, day_low_24h = market_dict.get("day_high_24h"), market_dict.get("day_low_24h")
    asian_high, asian_low = market_dict.get("asian_high"), market_dict.get("asian_low")

    choch_status, choch_level = "NONE", None
    if len(highs) >= 20:
        s_floor, s_ceil = min(lows[-17:-2]), max(highs[-17:-2])
        if cur_close < s_floor and closes[-1] < closes[-2]:
            choch_status, choch_level = "BEARISH_CHOCH", s_floor
        elif cur_close > s_ceil and closes[-1] > closes[-2]:
            choch_status, choch_level = "BULLISH_CHOCH", s_ceil

    bull_score = 1 if cur_close > ema200 else 0
    bear_score = 0 if cur_close > ema200 else 1
    htf_1h_bias = "NEUTRAL"
    event_1h_high, event_1h_low = None, None
    if len(k1h) >= 15:
        p1h = [_parse_candle(c) for c in k1h[:-1]]
        c1h = [p[3] for p in p1h]
        e20_1h, e50_1h, e200_1h = _calc_ema(c1h, 20), _calc_ema(c1h, 50), _calc_ema(c1h, min(len(c1h), 200))
        if c1h[-1] > e200_1h:
            bull_score += 2
        else:
            bear_score += 2
        if c1h[-1] >= e20_1h and e50_1h >= e200_1h * 0.996:
            bull_score += 1
            htf_1h_bias = "BULLISH"
        elif c1h[-1] <= e20_1h and e50_1h <= e200_1h * 1.004:
            bear_score += 1
            htf_1h_bias = "BEARISH"
        if len(p1h) >= 12:
            ev1_win = p1h[-51:-3] if len(p1h) >= 51 else p1h[:-3]
            if ev1_win:
                event_1h_high = max(p[1] for p in ev1_win)
                event_1h_low = min(p[2] for p in ev1_win)

    htf_4h_bias = "NEUTRAL"
    event_4h_high, event_4h_low = None, None
    if len(k4h) >= 10:
        p4h = [_parse_candle(c) for c in k4h[:-1]]
        c4h = [p[3] for p in p4h]
        e50_4h, e200_4h = _calc_ema(c4h, min(len(c4h), 50)), _calc_ema(c4h, min(len(c4h), 200))
        if c4h[-1] > e50_4h and e50_4h >= e200_4h * 0.995:
            bull_score += 2
            htf_4h_bias = "BULLISH"
        elif c4h[-1] < e50_4h and e50_4h <= e200_4h * 1.005:
            bear_score += 2
            htf_4h_bias = "BEARISH"
        # Established 4H Major Event Liquidity High/Low (last ~6.5 days excluding most recent 2 bars)
        if len(p4h) >= 8:
            ev4_win = p4h[-42:-2] if len(p4h) >= 42 else p4h[:-2]
            if ev4_win:
                event_4h_high = max(p[1] for p in ev4_win)
                event_4h_low = min(p[2] for p in ev4_win)

    if daily_open and daily_open > 0:
        if cur_close > daily_open:
            bull_score += 2
        else:
            bear_score += 2

    if (bull_score >= 5 and bull_score > bear_score) or (bull_score >= 4 and bear_score <= 2):
        macro_bias = "BULLISH"
    elif (bear_score >= 5 and bear_score > bull_score) or (bear_score >= 4 and bull_score <= 2):
        macro_bias = "BEARISH"
    else:
        macro_bias = "NEUTRAL"

    bull_fvg, bear_fvg = _detect_fvg_and_displacement(closed_15, atr_15m, asset_params["min_gap"])
    vwap_15m = _calc_vwap(closed_15, 48)
    bull_ob, bear_ob = _detect_order_blocks(closed_15, atr_15m)
    is_choppy = (adx_15m < 18.0) and ((bb_bandwidth < 0.0038) or (abs(ema20 - ema50) / max(1e-9, ema50) < 0.0014))

    return {
        "symbol": symbol, "swing_high": swing_high, "swing_low": swing_low, "pdh": pdh, "pdl": pdl,
        "daily_open": daily_open, "day_high_24h": day_high_24h, "day_low_24h": day_low_24h,
        "asian_high": asian_high, "asian_low": asian_low, "current_close": cur_close,
        "event_4h_high": event_4h_high, "event_4h_low": event_4h_low,
        "event_1h_high": event_1h_high, "event_1h_low": event_1h_low,
        "ema9": ema9, "ema20": ema20, "ema50": ema50, "ema200": ema200, "rsi": rsi_15m,
        "adx": adx_15m, "bb_bandwidth": bb_bandwidth, "vol_sma20": vol_sma20, "atr": atr_15m,
        "choch_status": choch_status, "choch_level": choch_level, "macro_bias": macro_bias,
        "htf_bias": macro_bias, "htf_1h_bias": htf_1h_bias, "htf_4h_bias": htf_4h_bias,
        "bull_fvg": bull_fvg, "bear_fvg": bear_fvg, "vwap": vwap_15m, "bull_ob": bull_ob,
        "bear_ob": bear_ob, "is_choppy": is_choppy, "funding_rate": market_dict.get("funding_rate", 0.0001),
        "in_killzone": market_dict.get("in_killzone", False), "killzone_name": market_dict.get("killzone_name", "OFF_HOURS"),
        "is_dead_hour": market_dict.get("is_dead_hour", False), "news_blackout": market_dict.get("news_blackout", False),
        "cvd_ratio": market_dict.get("cvd_ratio", 0.50),
    }

def _btc_leader_allows(symbol: str, direction: str) -> bool:
    if symbol.strip().upper() in ("BTCUSDT", "PAXGUSDT", "XAUUSD"):
        return True
    try:
        btc_m = market_data.get_market("BTCUSDT")
        if not btc_m or not btc_m.get("klines"):
            return True
        btc_cvd, btc_p, btc_open = float(btc_m.get("cvd_ratio") or 0.50), float(btc_m.get("price") or 0.0), float(btc_m.get("daily_open") or 0.0)
        if direction == "LONG" and btc_cvd < 0.46 and btc_open > 0 and btc_p < btc_open:
            return False
        if direction == "SHORT" and btc_cvd > 0.54 and btc_open > 0 and btc_p > btc_open:
            return False
    except Exception:
        pass
    return True

def _build_trade_levels(direction: str, entry: float, raw_sl: float, atr: float, setup_name: str, score: float, candle_time: int, symbol: str = "BTCUSDT", tp_mults: tuple = (1.85, 1.85, 1.85), sl_atr_floor: float = 1.35, structural_tp: float = None, min_rr: float = 1.35, max_rr: float = 3.00, strict_liq_reject: bool = True) -> dict:
    """
    Gautam Jha Masterclass 1.0 Pure Structural SL / TP Engine (Zero Emotion, Pure Liquidity Logic):
    - SL: Exact behind protected swing / Panic Point / 4H Event Wick + 0.25x ATR wick pad.
    - TP: Exact Opposite Party Liquidity Pool (front-run slightly for clean fill).
          Rejects reversals where opposite liquidity < min_rr; trend continuations use 1.85R direct expansion.
    """
    params = config.get_asset_params(symbol, entry)
    dec = int(params.get("decimals", 2))
    wick_pad = max(params["sl_buffer"], atr * 0.25)
    m1 = tp_mults[0]
    if direction == "LONG":
        sl_dist = max(params["min_stop"], min(params["max_stop"], max((entry - raw_sl) + wick_pad, atr * sl_atr_floor)))
        sl = round(entry - sl_dist, dec)
        if structural_tp and structural_tp > entry:
            liq_dist = (structural_tp - entry) - (atr * 0.08)
            if liq_dist < (sl_dist * min_rr):
                if strict_liq_reject:
                    return None
                tp_dist = sl_dist * m1
            else:
                tp_dist = min(liq_dist, sl_dist * max_rr)
        else:
            tp_dist = sl_dist * m1
        tp = round(entry + tp_dist, dec)
    else:
        sl_dist = max(params["min_stop"], min(params["max_stop"], max((raw_sl - entry) + wick_pad, atr * sl_atr_floor)))
        sl = round(entry + sl_dist, dec)
        if structural_tp and structural_tp < entry:
            liq_dist = (entry - structural_tp) - (atr * 0.08)
            if liq_dist < (sl_dist * min_rr):
                if strict_liq_reject:
                    return None
                tp_dist = sl_dist * m1
            else:
                tp_dist = min(liq_dist, sl_dist * max_rr)
        else:
            tp_dist = sl_dist * m1
        tp = round(entry - tp_dist, dec)
    return {"symbol": symbol, "direction": direction, "setup_name": setup_name, "score": round(score, 1), "entry": round(entry, dec), "sl": sl, "tp1": tp, "tp2": tp, "tp3": tp, "candle_time": candle_time}

def evaluate_signal(structure: dict, candles_15m: list, current_price: float, session: str, poc: float, symbol: str = "BTCUSDT") -> dict:
    if len(candles_15m) < 35 or not structure or structure.get("news_blackout", False):
        return None
    if getattr(config, "FILTER_DEAD_HOURS", True) and structure.get("is_dead_hour", False):
        return None
    if getattr(config, "STRICT_KILLZONE_ONLY", False) and not structure.get("in_killzone", False):
        return None
    # Gold (PAXG/XAU) ONLY during London/NY Killzones (blocks 6:30 AM IST Asian whipsaw SLs!)
    if any(g in symbol.upper() for g in ("PAXG", "XAU", "GOLD")) and not structure.get("in_killzone", False):
        return None

    params = config.get_asset_params(symbol, current_price or structure.get("current_close"))
    funding = structure.get("funding_rate", 0.0001)
    max_long_f, min_short_f = getattr(config, "MAX_FUNDING_FOR_LONG", 0.00035), getattr(config, "MIN_FUNDING_FOR_SHORT", -0.00020)
    is_choppy, adx = structure.get("is_choppy", False), structure.get("adx", 20.0)
    macro_bias = structure.get("macro_bias", "NEUTRAL")
    htf_1h_bias = structure.get("htf_1h_bias", "NEUTRAL")
    htf_4h_bias = structure.get("htf_4h_bias", "NEUTRAL")
    bull_fvg, bear_fvg = structure.get("bull_fvg", False), structure.get("bear_fvg", False)
    vwap = float(structure.get("vwap") or 0.0)
    bull_ob, bear_ob = structure.get("bull_ob"), structure.get("bear_ob")
    cvd_ratio = structure.get("cvd_ratio", 0.50)

    parsed = [_parse_candle(c) for c in candles_15m]
    closed_15 = parsed[:-1]
    c, prev = parsed[-2], parsed[-3]
    o, h, l, cl, vol, c_time = c[0], c[1], c[2], c[3], c[4], c[5]
    prev_o, prev_h, prev_l, prev_cl = prev[0], prev[1], prev[2], prev[3]
    atr = structure.get("atr", params["default_atr"])
    sh, sl = structure["swing_high"], structure["swing_low"]
    pdh, pdl = structure.get("pdh"), structure.get("pdl")
    day_high_24h, day_low_24h = structure.get("day_high_24h"), structure.get("day_low_24h")
    ema9, ema20, ema50, ema200 = structure["ema9"], structure["ema20"], structure["ema50"], structure["ema200"]
    rsi, vol_sma20 = structure["rsi"], structure.get("vol_sma20", 1.0)
    choch_status, choch_level = structure.get("choch_status", "NONE"), structure.get("choch_level")

    if current_price and abs(current_price - cl) > (atr * 1.35):
        return None
    live_long_ok = (not current_price) or (current_price >= cl - atr * 0.15)
    live_short_ok = (not current_price) or (current_price <= cl + atr * 0.15)

    candle_range = max(1e-6, h - l)
    body_ratio = abs(cl - o) / candle_range
    lower_wick_ratio, upper_wick_ratio = (min(o, cl) - l) / candle_range, (h - max(o, cl)) / candle_range
    recent_closed = parsed[-7:-1]
    lowest_recent, highest_recent = min(x[2] for x in recent_closed), max(x[1] for x in recent_closed)

    range_ceil = max([x for x in [pdh, day_high_24h, sh] if x and x > 0] or [cl + atr * 3.0])
    range_floor = min([x for x in [pdl, day_low_24h, sl] if x and x > 0] or [cl - atr * 3.0])
    rel_pos = (cl - range_floor) / max(atr * 2.0, range_ceil - range_floor)
    in_discount, in_premium = rel_pos < 0.50, rel_pos > 0.50

    # GLOBAL TRAP FILTER (Masterclass 1.0 Rule 3): Never buy if price ALREADY swept PDH/swing high in last 6 bars and is falling back!
    already_swept_high_trap = bool(pdh and highest_recent >= pdh and cl < pdh - atr * 0.10)
    already_swept_low_trap = bool(pdl and lowest_recent <= pdl and cl > pdl + atr * 0.10)

    # STRICT INSTITUTIONAL BUYER/SELLER ORDERFLOW GATE (Only enter when real big buyers/sellers are active!)
    c_buy_pct = (c[6] / max(1e-6, vol)) if vol > 0 else 0.50
    prev_buy_pct = (prev[6] / max(1e-6, prev[4])) if prev[4] > 0 else 0.50
    inst_vol_surge = vol >= (vol_sma20 * 1.15)
    inst_buyers_active = (c_buy_pct >= 0.55) and (cvd_ratio >= 0.52) and (inst_vol_surge or prev_buy_pct >= 0.53)
    inst_sellers_active = (c_buy_pct <= 0.45) and (cvd_ratio <= 0.48) and (inst_vol_surge or prev_buy_pct <= 0.47)
    allow_long_cvd = inst_buyers_active if getattr(config, "ENABLE_CVD_FILTER", True) else True
    allow_short_cvd = inst_sellers_active if getattr(config, "ENABLE_CVD_FILTER", True) else True

    not_chased_long = (cl - ema20) <= (atr * 1.65)
    not_chased_short = (ema20 - cl) <= (atr * 1.65)

    vwap_long_ok = (cl >= vwap * 0.9985) if vwap > 0 else True
    vwap_short_ok = (cl <= vwap * 1.0015) if vwap > 0 else True
    long_shift_ok = (htf_1h_bias == "BULLISH") and (adx >= 24.0) and (cvd_ratio >= 0.56) and vwap_long_ok and (cl > ema20)
    short_shift_ok = (htf_1h_bias == "BEARISH") and (adx >= 24.0) and (cvd_ratio <= 0.44) and vwap_short_ok and (cl < ema20)

    long_bias_ok = (macro_bias == "BULLISH") or (macro_bias == "NEUTRAL" and long_shift_ok)
    short_bias_ok = (macro_bias == "BEARISH") or (macro_bias == "NEUTRAL" and short_shift_ok)

    three_bar_run = abs(cl - parsed[-4][0]) if len(parsed) >= 5 else 0.0
    long_htf_ok = live_long_ok and (not already_swept_high_trap) and ((htf_4h_bias != "BEARISH") or long_shift_ok) and (htf_1h_bias != "BEARISH") and _btc_leader_allows(symbol, "LONG") and (38.0 <= rsi <= 70.0) and not_chased_long and not (cl > parsed[-4][0] and three_bar_run > atr * 2.1)
    short_htf_ok = live_short_ok and (not already_swept_low_trap) and ((htf_4h_bias != "BULLISH") or short_shift_ok) and (htf_1h_bias != "BULLISH") and _btc_leader_allows(symbol, "SHORT") and (30.0 <= rsi <= 62.0) and not_chased_short and not (cl < parsed[-4][0] and three_bar_run > atr * 2.1)

    long_room_ok = (range_ceil - cl) >= (atr * 1.45)
    short_room_ok = (cl - range_floor) >= (atr * 1.45)

    bull_confirm = (cl > o) and (cl >= ema9) and (cl > prev_cl) and (upper_wick_ratio <= 0.28)
    bear_confirm = (cl < o) and (cl <= ema9) and (cl < prev_cl) and (lower_wick_ratio <= 0.28)

    vol_spike_ok = vol >= vol_sma20 * 1.12
    ev_vol_surge = vol >= vol_sma20 * 1.18
    touched_bull_ob = bool(bull_ob and (l <= bull_ob[1] + atr * 0.15) and (cl >= bull_ob[0]))
    touched_bear_ob = bool(bear_ob and (h >= bear_ob[0] - atr * 0.15) and (cl <= bear_ob[1]))
    min_adx = 20.0

    # STRATEGY 00 (TOP PRIORITY — SCORE 99.8): GAUTAM JHA 4H EVENT LEVEL REVERSAL (RARE HIGH-PAYOFF SNIPER)
    ev_dir, ev_sl, ev_tf, _ = _detect_event_level_signal(structure, closed_15, atr)
    strong_bear_crash = (htf_4h_bias == "BEARISH" and htf_1h_bias == "BEARISH" and adx >= 26.0)
    strong_bull_pump = (htf_4h_bias == "BULLISH" and htf_1h_bias == "BULLISH" and adx >= 26.0)
    ev_buyers_ok = (c_buy_pct >= 0.57) and (cvd_ratio >= 0.52) and ev_vol_surge
    ev_sellers_ok = (c_buy_pct <= 0.43) and (cvd_ratio <= 0.48) and ev_vol_surge
    ev_long_tp = structure.get("event_4h_high") or range_ceil
    ev_short_tp = structure.get("event_4h_low") or range_floor
    if ev_dir == "LONG" and live_long_ok and (not strong_bear_crash) and _btc_leader_allows(symbol, "LONG") and ev_buyers_ok and (rsi <= 64.0) and funding <= max_long_f and not (cl > parsed[-4][0] and three_bar_run > atr * 2.5):
        return _build_trade_levels("LONG", current_price or cl, ev_sl, atr, f"Event Level Reversal ({ev_tf} Liquidity)", 99.8, c_time, symbol, tp_mults=(2.80, 2.80, 2.80), sl_atr_floor=1.25, structural_tp=ev_long_tp, min_rr=1.65, max_rr=3.80)
    if ev_dir == "SHORT" and live_short_ok and (not strong_bull_pump) and _btc_leader_allows(symbol, "SHORT") and ev_sellers_ok and (rsi >= 36.0) and funding >= min_short_f and not (cl < parsed[-4][0] and three_bar_run > atr * 2.5):
        return _build_trade_levels("SHORT", current_price or cl, ev_sl, atr, f"Event Level Reversal ({ev_tf} Liquidity)", 99.8, c_time, symbol, tp_mults=(2.80, 2.80, 2.80), sl_atr_floor=1.25, structural_tp=ev_short_tp, min_rr=1.65, max_rr=3.80)

    # STRATEGY 0 (SCORE 99.5): GAUTAM JHA PANIC POINT + UNSWEPT OTHER-PARTY LIQUIDITY (Direct TP = Intact Opposite Party SL!)
    pp_dir, pp_sl, pp_target = _detect_panic_point_setup(closed_15, atr)
    if pp_dir == "LONG" and (not is_choppy) and (adx >= min_adx) and long_bias_ok and long_htf_ok and bull_confirm and allow_long_cvd and funding <= max_long_f:
        return _build_trade_levels("LONG", current_price or cl, pp_sl, atr, "Operator Panic Point (Unswept High)", 99.5, c_time, symbol, sl_atr_floor=1.25, structural_tp=pp_target, min_rr=1.35, max_rr=2.80)
    if pp_dir == "SHORT" and (not is_choppy) and (adx >= min_adx) and short_bias_ok and short_htf_ok and bear_confirm and allow_short_cvd and funding >= min_short_f:
        return _build_trade_levels("SHORT", current_price or cl, pp_sl, atr, "Operator Panic Point (Unswept Low)", 99.5, c_time, symbol, sl_atr_floor=1.25, structural_tp=pp_target, min_rr=1.35, max_rr=2.80)

    # STRATEGY 1: PDH/PDL & ASIAN LIQUIDITY SWEEP REVERSAL
    d_low = pdl or day_low_24h or structure.get("asian_low")
    if d_low and long_bias_ok and long_htf_ok and long_room_ok and funding <= max_long_f and allow_long_cvd:
        if (lowest_recent <= d_low + atr * 0.08) and (cl > d_low) and bull_confirm and (lower_wick_ratio >= 0.30 or body_ratio >= 0.46):
            return _build_trade_levels("LONG", current_price or cl, lowest_recent, atr, "Sniper PDH/PDL Liquidity Sweep", 98.5, c_time, symbol, structural_tp=range_ceil, min_rr=1.35, max_rr=2.50)
    d_high = pdh or day_high_24h or structure.get("asian_high")
    if d_high and short_bias_ok and short_htf_ok and short_room_ok and funding >= min_short_f and allow_short_cvd:
        if (highest_recent >= d_high - atr * 0.08) and (cl < d_high) and bear_confirm and (upper_wick_ratio >= 0.30 or body_ratio >= 0.46):
            return _build_trade_levels("SHORT", current_price or cl, highest_recent, atr, "Sniper PDH/PDL Liquidity Sweep", 98.5, c_time, symbol, structural_tp=range_floor, min_rr=1.35, max_rr=2.50)

    # STRATEGY 2: CHoCH + FVG + VOLUME DISPLACEMENT BREAK (Structural Opposite Liquidity TP)
    if getattr(config, "ENABLE_CHOCH_STRATEGY", True) and (not is_choppy) and (adx >= 24.0) and choch_status != "NONE" and choch_level:
        strong_disp_vol = vol >= (vol_sma20 * 1.35)
        if choch_status == "BEARISH_CHOCH" and short_bias_ok and short_htf_ok and short_room_ok and vwap_short_ok and (not in_discount) and allow_short_cvd and funding >= min_short_f:
            if bear_confirm and (cl < choch_level) and ((choch_level - cl) <= atr * 0.55) and (body_ratio >= 0.52) and strong_disp_vol and bear_fvg:
                return _build_trade_levels("SHORT", current_price or cl, max(highest_recent, choch_level + atr * 0.35), atr, "Sniper CHoCH + FVG Breakdown", 99.0, c_time, symbol, structural_tp=range_floor, min_rr=1.35, max_rr=2.50, strict_liq_reject=False)
        if choch_status == "BULLISH_CHOCH" and long_bias_ok and long_htf_ok and long_room_ok and vwap_long_ok and (not in_premium) and allow_long_cvd and funding <= max_long_f:
            if bull_confirm and (cl > choch_level) and ((cl - choch_level) <= atr * 0.55) and (body_ratio >= 0.52) and strong_disp_vol and bull_fvg:
                return _build_trade_levels("LONG", current_price or cl, min(lowest_recent, choch_level - atr * 0.35), atr, "Sniper CHoCH + FVG Breakout", 99.0, c_time, symbol, structural_tp=range_ceil, min_rr=1.35, max_rr=2.50, strict_liq_reject=False)

    # STRATEGY 3: DAILY EXPANSION BREAKOUT (Open-air breakout beyond PDH/PDL -> 1.85R structural expansion)
    if getattr(config, "ENABLE_DAILY_BREAKOUT", True) and (not is_choppy) and (adx >= 22.0):
        bh = pdh or day_high_24h
        if bh and long_bias_ok and long_htf_ok and vwap_long_ok and funding <= max_long_f and allow_long_cvd:
            if (cl > bh) and ((cl - bh) <= atr * 0.38) and (prev_cl <= bh + atr * 0.12) and bull_confirm and (body_ratio >= 0.52) and (vol_spike_ok or bull_fvg):
                return _build_trade_levels("LONG", current_price or cl, min(l, prev_l, ema20), atr, "Sniper Daily High Expansion", 98.0, c_time, symbol)
        bl = pdl or day_low_24h
        if bl and short_bias_ok and short_htf_ok and vwap_short_ok and funding >= min_short_f and allow_short_cvd:
            if (cl < bl) and ((bl - cl) <= atr * 0.38) and (prev_cl >= bl - atr * 0.12) and bear_confirm and (body_ratio >= 0.52) and (vol_spike_ok or bear_fvg):
                return _build_trade_levels("SHORT", current_price or cl, max(h, prev_h, ema20), atr, "Sniper Daily Low Breakdown", 98.0, c_time, symbol)

    # STRATEGY 4: 24H MACRO SWING LIQUIDITY TRAP (Structural Opposite Liquidity TP)
    if long_bias_ok and long_htf_ok and long_room_ok and funding <= max_long_f and in_discount and allow_long_cvd:
        if (lowest_recent <= sl - atr * 0.05) and (cl > sl) and bull_confirm and (lower_wick_ratio >= 0.32 or body_ratio >= 0.48) and (vol_spike_ok or bull_fvg):
            return _build_trade_levels("LONG", current_price or cl, lowest_recent, atr, "24H Macro Swing Liquidity Trap", 97.0, c_time, symbol, structural_tp=range_ceil, min_rr=1.35, max_rr=2.50)
    if short_bias_ok and short_htf_ok and short_room_ok and funding >= min_short_f and in_premium and allow_short_cvd:
        if (highest_recent >= sh + atr * 0.05) and (cl < sh) and bear_confirm and (upper_wick_ratio >= 0.32 or body_ratio >= 0.48) and (vol_spike_ok or bear_fvg):
            return _build_trade_levels("SHORT", current_price or cl, highest_recent, atr, "24H Macro Swing Liquidity Trap", 97.0, c_time, symbol, structural_tp=range_floor, min_rr=1.35, max_rr=2.50)

    # STRATEGY 5: EMA20 + ORDER BLOCK + VWAP TREND PULLBACK (Structural Opposite Liquidity TP)
    if not is_choppy and adx >= min_adx:
        ec = current_price or cl
        if long_bias_ok and long_htf_ok and long_room_ok and vwap_long_ok and (ema9 > ema20 > ema50) and (((l <= ema20 * 1.003) and (cl >= ema20)) or touched_bull_ob):
            if bull_confirm and (body_ratio >= 0.48) and (bull_fvg or vol_spike_ok) and funding <= max_long_f and allow_long_cvd and (not in_premium):
                return _build_trade_levels("LONG", ec, min(l, prev_l, lowest_recent), atr, "Sniper EMA + OB Trend Pullback", 96.5, c_time, symbol, structural_tp=range_ceil, min_rr=1.35, max_rr=2.50, strict_liq_reject=False)
        if short_bias_ok and short_htf_ok and short_room_ok and vwap_short_ok and (ema9 < ema20 < ema50) and (((h >= ema20 * 0.997) and (cl <= ema20)) or touched_bear_ob):
            if bear_confirm and (body_ratio >= 0.48) and (bear_fvg or vol_spike_ok) and funding >= min_short_f and allow_short_cvd and (not in_discount):
                return _build_trade_levels("SHORT", ec, max(h, prev_h, highest_recent), atr, "Sniper EMA + OB Trend Pullback", 96.5, c_time, symbol, structural_tp=range_floor, min_rr=1.35, max_rr=2.50, strict_liq_reject=False)

    # STRATEGY 6: STRONG MOMENTUM VWAP + CVD TREND CONTINUATION (Structural Opposite Liquidity TP)
    if not is_choppy and adx >= 24.0:
        ec = current_price or cl
        if long_bias_ok and long_htf_ok and long_room_ok and vwap_long_ok and (ema9 > ema20 > ema50) and bull_confirm and allow_long_cvd and (body_ratio >= 0.54) and (bull_fvg or vol_spike_ok) and (cvd_ratio >= 0.57) and funding <= max_long_f and (not in_premium):
            return _build_trade_levels("LONG", ec, min(l, prev_l, ema20), atr, "Momentum VWAP + CVD Continuation", 95.5, c_time, symbol, structural_tp=range_ceil, min_rr=1.35, max_rr=2.50, strict_liq_reject=False)
        if short_bias_ok and short_htf_ok and short_room_ok and vwap_short_ok and (ema9 < ema20 < ema50) and bear_confirm and allow_short_cvd and (body_ratio >= 0.54) and (bear_fvg or vol_spike_ok) and (cvd_ratio <= 0.43) and funding >= min_short_f and (not in_discount):
            return _build_trade_levels("SHORT", ec, max(h, prev_h, ema20), atr, "Momentum VWAP + CVD Continuation", 95.5, c_time, symbol, structural_tp=range_floor, min_rr=1.35, max_rr=2.50, strict_liq_reject=False)

    return None
