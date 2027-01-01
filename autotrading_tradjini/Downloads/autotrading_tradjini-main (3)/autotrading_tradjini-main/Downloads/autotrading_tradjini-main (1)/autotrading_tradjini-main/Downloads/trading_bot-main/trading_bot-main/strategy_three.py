"""
strategy_three.py — 9:15 First Candle Breakout + 10:00 AM Direction + Pine Script Candlestick Patterns.

Pine Script Pattern Definitions (exact):
  - Bullish Hammer:
      close > open and lowerWick >= max(body, mintick) * 2 and upperWick <= max(body, mintick)
  - Bullish Engulfing:
      close > open and prev_close < prev_open and open <= prev_close and close >= prev_open
  - Bullish Harami:
      close > open and prev_close < prev_open and currentBodyHigh <= prevBodyHigh and currentBodyLow >= prevBodyLow
  - Bearish Shooting Star:
      close < open and upperWick >= max(body, mintick) * 2 and lowerWick <= max(body, mintick)
  - Bearish Engulfing:
      close < open and prev_close > prev_open and open >= prev_close and close <= prev_open
  - Bearish Harami:
      close < open and prev_close > prev_open and currentBodyHigh <= prevBodyHigh and currentBodyLow >= prevBodyLow

Execution & Risk Overrides:
  - Entry trigger: Do NOT enter at pattern candle close.
      * CALL (direction == 1): monitor only the immediately following 5m candle; enter when live_ltp > pattern_high.
      * PUT (direction == -1): monitor only the immediately following 5m candle; enter when live_ltp < pattern_low.
      * Expire setup if breakout does not occur within the immediately following 5m candle.
  - Stop Loss: 1-point buffer ONLY (no 3-point buffer):
      * CALL SL = pattern_low - 1.0
      * PUT  SL = pattern_high + 1.0
      * Global max SL validation: risk <= 20.0 points.
  - Target: Index RR (1:1, 1:2, 1:3) using Entry Index Price and Final SL.
"""
from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING
import config

if TYPE_CHECKING:
    import pandas as pd

MINTICK = 0.05
STRATEGY_THREE_SL_BUFFER = 1.0
STRATEGY_THREE_MAX_SL_POINTS = 20.0


# ── Exact Pine Script Candlestick Pattern Detectors ───────────

def detect_bullish_hammer(
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    mintick: float = MINTICK,
) -> bool:
    if close_p <= open_p:
        return False
    body = abs(close_p - open_p)
    upper_wick = high_p - max(open_p, close_p)
    lower_wick = min(open_p, close_p) - low_p
    ref_body = max(body, mintick)
    return (lower_wick >= ref_body * 2.0) and (upper_wick <= ref_body)


def detect_bullish_engulfing(
    open_p: float,
    close_p: float,
    prev_open: float,
    prev_close: float,
) -> bool:
    return (
        close_p > open_p
        and prev_close < prev_open
        and open_p <= prev_close
        and close_p >= prev_open
    )


def detect_bullish_harami(
    open_p: float,
    close_p: float,
    prev_open: float,
    prev_close: float,
) -> bool:
    prev_body_high = max(prev_open, prev_close)
    prev_body_low = min(prev_open, prev_close)
    curr_body_high = max(open_p, close_p)
    curr_body_low = min(open_p, close_p)
    return (
        close_p > open_p
        and prev_close < prev_open
        and curr_body_high <= prev_body_high
        and curr_body_low >= prev_body_low
    )


def detect_bearish_shooting_star(
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    mintick: float = MINTICK,
) -> bool:
    if close_p >= open_p:
        return False
    body = abs(close_p - open_p)
    upper_wick = high_p - max(open_p, close_p)
    lower_wick = min(open_p, close_p) - low_p
    ref_body = max(body, mintick)
    return (upper_wick >= ref_body * 2.0) and (lower_wick <= ref_body)


def detect_bearish_engulfing(
    open_p: float,
    close_p: float,
    prev_open: float,
    prev_close: float,
) -> bool:
    return (
        close_p < open_p
        and prev_close > prev_open
        and open_p >= prev_close
        and close_p <= prev_open
    )


def detect_bearish_harami(
    open_p: float,
    close_p: float,
    prev_open: float,
    prev_close: float,
) -> bool:
    prev_body_high = max(prev_open, prev_close)
    prev_body_low = min(prev_open, prev_close)
    curr_body_high = max(open_p, close_p)
    curr_body_low = min(open_p, close_p)
    return (
        close_p < open_p
        and prev_close > prev_open
        and curr_body_high <= prev_body_high
        and curr_body_low >= prev_body_low
    )


def detect_patterns(
    curr: dict,
    prev: dict,
    direction: int,
    mintick: float = MINTICK,
) -> list[str]:
    """
    Detect matching candlestick patterns on completed candle `curr` vs `prev`
    for confirmed `direction` (1 = Bullish/CALL, -1 = Bearish/PUT).
    """
    o = float(curr["open"])
    h = float(curr["high"])
    l = float(curr["low"])
    c = float(curr["close"])
    po = float(prev["open"])
    pc = float(prev["close"])

    matched: list[str] = []
    if direction == 1:
        if detect_bullish_hammer(o, h, l, c, mintick=mintick):
            matched.append("Bullish Hammer")
        if detect_bullish_engulfing(o, c, po, pc):
            matched.append("Bullish Engulfing")
        if detect_bullish_harami(o, c, po, pc):
            matched.append("Bullish Harami")
    elif direction == -1:
        if detect_bearish_shooting_star(o, h, l, c, mintick=mintick):
            matched.append("Bearish Shooting Star")
        if detect_bearish_engulfing(o, c, po, pc):
            matched.append("Bearish Engulfing")
        if detect_bearish_harami(o, c, po, pc):
            matched.append("Bearish Harami")
    return matched


# ── SL & Target Calculation (1-Point Buffer, Max 20pt Risk, RR) ──

def calculate_strategy_three_sl_and_target(
    signal_direction: str,
    entry_index_price: float,
    pattern_high: float,
    pattern_low: float,
    risk_reward_ratio: str = "1:2",
    max_sl_points: float | None = None,
    sl_high: float | None = None,
    sl_low: float | None = None,
) -> tuple[float | None, float | None, float | None, float | None, str | None]:
    """
    Compute Strategy 3 SL (previous two candles' low/high + 1-point buffer, no 20pt cap)
    and RR target.
    Returns (index_sl, index_target, risk_points, target_distance, error_reason).
    """
    sig_up = str(signal_direction or "").upper()
    rr_str = str(risk_reward_ratio or "1:2").strip()
    rr_mult = 1.0 if rr_str == "1:1" else (3.0 if rr_str == "1:3" else 2.0)

    entry = float(entry_index_price)
    if sig_up == "CE":
        ref_low = float(sl_low) if sl_low is not None else float(pattern_low)
        final_sl = round(ref_low - STRATEGY_THREE_SL_BUFFER, 2)
        risk = round(entry - final_sl, 2)
        if risk <= 0:
            return None, None, None, None, f"Invalid CALL risk ({risk:.2f} <= 0)"
        if max_sl_points is not None and risk > float(max_sl_points):
            return None, None, risk, None, f"CALL SL risk {risk:.2f} exceeds max {float(max_sl_points):.2f} points"
        target_dist = round(risk * rr_mult, 2)
        final_target = round(entry + target_dist, 2)
        return final_sl, final_target, risk, target_dist, None

    ref_high = float(sl_high) if sl_high is not None else float(pattern_high)
    final_sl = round(ref_high + STRATEGY_THREE_SL_BUFFER, 2)
    risk = round(final_sl - entry, 2)
    if risk <= 0:
        return None, None, None, None, f"Invalid PUT risk ({risk:.2f} <= 0)"
    if max_sl_points is not None and risk > float(max_sl_points):
        return None, None, risk, None, f"PUT SL risk {risk:.2f} exceeds max {float(max_sl_points):.2f} points"
    target_dist = round(risk * rr_mult, 2)
    final_target = round(entry - target_dist, 2)
    return final_sl, final_target, risk, target_dist, None


# ── State Machine Helpers ─────────────────────────────────────

def make_empty_state() -> dict:
    return {
        "trade_date": None,
        "first_open": None,
        "first_high": None,
        "first_low": None,
        "first_close": None,
        "first_ts": None,
        "opening_high": None,
        "opening_low": None,
        "direction": 0,           # 1 = CALL (Bullish), -1 = PUT (Bearish), 0 = NEUTRAL
        "direction_label": "NEUTRAL",
        "direction_epoch": 0,
        "signal_invalidated": False,
        "direction_bar_ts": None,
        "last_direction_ts": None,
        "last_logged_direction": None,
        "last_evaluated_ts": None,
        "last_pattern_ts": None,
        "last_published_pattern_ts": None,
        "active_setup": None,     # dict when waiting for next-candle breakout
    }


def _to_ist_dt(ts_val) -> datetime.datetime | None:
    if ts_val is None:
        return None
    if hasattr(ts_val, "to_pydatetime"):
        return ts_val.to_pydatetime()
    if isinstance(ts_val, datetime.datetime):
        return ts_val
    return None


def reset_if_new_day(state: dict, current_date: datetime.date) -> bool:
    if state.get("trade_date") != current_date:
        fresh = make_empty_state()
        fresh["trade_date"] = current_date
        state.clear()
        state.update(fresh)
        return True
    return False


def process_completed_candles(
    index_name: str,
    state: dict,
    df: pd.DataFrame,
    now_ist: datetime.datetime | None = None,
    log_fn=None,
) -> None:
    """
    Evaluate completed 5m IST candles in `df` for `index_name`:
      1. Reset state on new trading day.
      2. Capture 9:15 AM candle (fixed for the day).
      3. Confirm direction on 10:00 AM candle (low > first_high -> +1; high < first_low -> -1; else 0).
      4. After 10:00 AM confirmation, expire any prior-candle setup if its follow-up 5m candle ended,
         then check the latest completed candle for a matching Pine Script pattern.
    """
    if df is None or df.empty:
        return

    log_cb = log_fn or (lambda msg: logging.info(f"[STRATEGY THREE][{index_name}] {msg}"))

    latest_row = df.iloc[-1]
    latest_ts = _to_ist_dt(latest_row["timestamp_ist"] if "timestamp_ist" in df.columns else df.index[-1])
    if latest_ts is None:
        return

    trade_date = latest_ts.date()
    if reset_if_new_day(state, trade_date):
        log_cb(f"Daily reference reset for {trade_date}.")

    # Filter today's completed 5m candles
    today_rows: list[dict] = []
    for idx_i in range(len(df)):
        r = df.iloc[idx_i]
        ts = _to_ist_dt(r["timestamp_ist"] if "timestamp_ist" in df.columns else df.index[idx_i])
        if ts is None or ts.date() != trade_date:
            continue
        today_rows.append({
            "ts": ts,
            "open": float(r["open"]),
            "high": float(r["high"]),
            "low": float(r["low"]),
            "close": float(r["close"]),
        })

    if not today_rows:
        return

    # 1. Capture 9:15 AM reference candle (keep fixed throughout the day)
    if state["first_high"] is None:
        for c in today_rows:
            if c["ts"].hour == 9 and c["ts"].minute == 15:
                state["first_open"] = c["open"]
                state["first_high"] = c["high"]
                state["first_low"] = c["low"]
                state["first_close"] = c["close"]
                state["first_ts"] = c["ts"]
                state["opening_high"] = c["high"]
                state["opening_low"] = c["low"]
                c_win = config.format_candle_window_ist(c["ts"], 5)
                log_cb(
                    f"[STRATEGY 3] CANDLE DATA\n"
                    f"Index: {index_name}\n"
                    f"Candle Time: {c_win}\n"
                    f"Timeframe: 5 Minutes\n"
                    f"Status: COMPLETED\n"
                    f"Open: {c['open']:.2f} | High: {c['high']:.2f} | Low: {c['low']:.2f} | Close: {c['close']:.2f}"
                )
                log_cb(
                    f"[STRATEGY 3] Opening Range ({c_win})\n"
                    f"Opening Range Established: YES\n"
                    f"High: {c['high']:.2f}\n"
                    f"Low: {c['low']:.2f}"
                )
                break

    # 2. Continuously evaluate market direction starting from 10:00 AM IST using completed 5m candle CLOSE
    if state["first_high"] is not None and state["first_low"] is not None:
        opening_high = float(state["first_high"])
        opening_low = float(state["first_low"])
        last_dir_ts = state.get("last_direction_ts")
        for c in today_rows:
            if (c["ts"].hour, c["ts"].minute) < (10, 0):
                continue
            if last_dir_ts is not None and c["ts"] <= last_dir_ts:
                continue

            close_val = float(c["close"])
            if close_val > opening_high:
                new_dir = 1
                new_label = "BULLISH"
            elif close_val < opening_low:
                new_dir = -1
                new_label = "BEARISH"
            else:
                new_dir = 0
                new_label = "NEUTRAL"

            prev_dir = state.get("direction", 0)
            state["direction"] = new_dir
            state["direction_label"] = new_label
            state["direction_bar_ts"] = c["ts"]
            state["last_direction_ts"] = c["ts"]
            last_dir_ts = c["ts"]
            dir_win = config.format_candle_window_ist(c["ts"], 5)
            log_cb(
                f"[STRATEGY_3][DIRECTION_EVALUATION] Candle: {dir_win} | Close: {close_val:.2f} | "
                f"Opening Range: [{opening_low:.2f} - {opening_high:.2f}] | "
                f"Direction: {new_label} | Changed: {'YES' if new_dir != prev_dir else 'NO'}"
            )

            if new_dir != prev_dir:
                state["direction_epoch"] = int(state.get("direction_epoch", 0)) + 1
                state["signal_invalidated"] = True
                if state.get("active_setup") is not None:
                    old_setup = state["active_setup"]
                    old_setup["invalidated"] = True
                    state["active_setup"] = None
                    log_cb(
                        f"[STRATEGY 3] Pending setup invalidated ({old_setup['pattern_name']}) — "
                        f"direction changed to {new_label}."
                    )

            if state.get("last_logged_direction") != new_dir:
                state["last_logged_direction"] = new_dir
                if new_dir == 1:
                    log_cb(
                        "[STRATEGY 3] Direction Confirmed: BULLISH\n"
                        "Reason: Completed 5m candle closed above opening high."
                    )
                elif new_dir == -1:
                    log_cb(
                        "[STRATEGY 3] Direction Confirmed: BEARISH\n"
                        "Reason: Completed 5m candle closed below opening low."
                    )
                else:
                    log_cb(
                        "[STRATEGY 3] NEUTRAL\n"
                        "Reason: Completed 5m candle closed inside opening range.\n"
                        "New Strategy 3 entries disabled."
                    )

    # 3. Expire active setup if the immediately following 5m candle has already closed
    setup = state.get("active_setup")
    if setup is not None:
        pat_ts = setup["pattern_ts"]
        next_candle_ts = pat_ts + datetime.timedelta(minutes=5)
        # If a candle strictly newer than pat_ts has closed, OR wall-clock passed pattern_ts + 10m
        wall_expired = False
        if now_ist is not None:
            pat_naive = pat_ts.replace(tzinfo=None)
            now_naive = now_ist.replace(tzinfo=None)
            wall_expired = (now_naive >= pat_naive + datetime.timedelta(minutes=10))
        if latest_ts > pat_ts or wall_expired:
            if latest_ts >= next_candle_ts or wall_expired:
                log_cb(
                    f"Setup expired without breakout on follow-up candle "
                    f"(pattern={setup['pattern_name']} @ {pat_ts.strftime('%H:%M')})."
                )
                state["active_setup"] = None

    # 4. Only detect patterns AFTER 10:00 AM direction evaluation
    if state["first_high"] is None or state["direction_bar_ts"] is None:
        state["last_evaluated_ts"] = latest_ts
        return

    if (latest_ts.hour, latest_ts.minute) < (10, 0):
        state["last_evaluated_ts"] = latest_ts
        return

    # Evaluate only once per completed candle
    if state.get("last_evaluated_ts") == latest_ts:
        return
    state["last_evaluated_ts"] = latest_ts

    # Prevent duplicate pattern setup on the same candle
    if state.get("last_pattern_ts") == latest_ts:
        return

    if len(today_rows) < 2:
        return

    curr_c = today_rows[-1]
    prev_c = today_rows[-2]
    curr_dir = state.get("direction", 0)
    curr_win = config.format_candle_window_ist(latest_ts, 5)
    conf_dir_label = state.get("direction_label") or ("BULLISH" if curr_dir == 1 else ("BEARISH" if curr_dir == -1 else "NEUTRAL"))

    if curr_dir == 0:
        bull_pats = detect_patterns(curr_c, prev_c, 1)
        bear_pats = detect_patterns(curr_c, prev_c, -1)
        if bull_pats or bear_pats:
            rej_pats = ", ".join(bull_pats or bear_pats)
            rej_dir = "BULLISH" if bull_pats else "BEARISH"
            log_cb(
                f"[STRATEGY 3] SETUP REJECTED\n"
                f"Candle Time: {curr_win}\n"
                f"Pattern: {rej_pats}\n"
                f"Pattern Direction: {rej_dir}\n"
                f"Confirmed Market Direction: {conf_dir_label}\n"
                f"Reason: Pattern direction does not match confirmed market direction."
            )
        return

    opp_dir = -1 if curr_dir == 1 else 1
    opp_pats = detect_patterns(curr_c, prev_c, opp_dir)
    if opp_pats:
        opp_label = "BULLISH" if opp_dir == 1 else "BEARISH"
        log_cb(
            f"[STRATEGY 3] SETUP REJECTED\n"
            f"Candle Time: {curr_win}\n"
            f"Pattern: {', '.join(opp_pats)}\n"
            f"Pattern Direction: {opp_label}\n"
            f"Confirmed Market Direction: {conf_dir_label}\n"
            f"Reason: Pattern direction does not match confirmed market direction."
        )

    matched = detect_patterns(curr_c, prev_c, curr_dir)
    if not matched:
        expected_side = "bullish" if curr_dir == 1 else "bearish"
        log_cb(
            f"[STRATEGY_3][PATTERN_REJECTED]\n"
            f"Candle Time: {curr_win}\n"
            f"Confirmed Market Direction: {conf_dir_label}\n"
            f"O={curr_c['open']:.2f} H={curr_c['high']:.2f} L={curr_c['low']:.2f} C={curr_c['close']:.2f}\n"
            f"Reason: No valid {expected_side} pattern detected."
        )
        return

    sig_dir = "CE" if state["direction"] == 1 else "PE"
    trigger_level = curr_c["high"] if sig_dir == "CE" else curr_c["low"]
    two_candle_high = max(curr_c["high"], prev_c["high"])
    two_candle_low = min(curr_c["low"], prev_c["low"])
    sl_level = round(two_candle_low - STRATEGY_THREE_SL_BUFFER, 2) if sig_dir == "CE" else round(two_candle_high + STRATEGY_THREE_SL_BUFFER, 2)

    state["last_pattern_ts"] = latest_ts
    state["active_setup"] = {
        "index_name": index_name,
        "trade_date": state.get("trade_date"),
        "signal_direction": sig_dir,
        "direction": state["direction"],
        "direction_epoch": int(state.get("direction_epoch", 0)),
        "invalidated": False,
        "published": False,
        "pattern_name": ", ".join(matched),
        "pattern_ts": latest_ts,
        "pattern_open": curr_c["open"],
        "pattern_high": curr_c["high"],
        "pattern_low": curr_c["low"],
        "pattern_close": curr_c["close"],
        "sl_high": two_candle_high,
        "sl_low": two_candle_low,
        "trigger_level": trigger_level,
        "sl_level": sl_level,
        "next_candle_ts": latest_ts + datetime.timedelta(minutes=5),
        "expires_at_ts": latest_ts + datetime.timedelta(minutes=10),
    }
    log_cb(
        f"[STRATEGY_3][PATTERN_ACCEPTED] [STRATEGY 3] PATTERN DETECTED\n"
        f"Candle Time: {curr_win}\n"
        f"Pattern: {state['active_setup']['pattern_name']}\n"
        f"Pattern Direction: {conf_dir_label}\n"
        f"Confirmed Market Direction: {conf_dir_label}\n"
        f"Pattern High: {curr_c['high']:.2f} | Pattern Low: {curr_c['low']:.2f} | SL: {sl_level:.2f}\n"
        f"Next-Candle Window: {state['active_setup']['next_candle_ts'].strftime('%H:%M')} - {state['active_setup']['expires_at_ts'].strftime('%H:%M')} IST\n"
        f"Result: ACCEPTED | Monitoring next-candle breakout {'above' if sig_dir == 'CE' else 'below'} {trigger_level:.2f}"
    )


def check_next_candle_breakout(
    index_name: str,
    state: dict,
    live_ltp: float | None,
    now_ist: datetime.datetime | None = None,
    log_fn=None,
) -> dict | None:
    """
    Check whether live index LTP breaks the pending pattern candle level
    during the immediately following 5-minute candle.
    Returns a signal dict on breakout and clears `active_setup`, else None.
    """
    setup = state.get("active_setup")
    if setup is None or live_ltp is None:
        return None

    pat_ts = setup.get("pattern_ts")
    trade_date = state.get("trade_date")
    if (
        state.get("direction", 0) not in (1, -1)
        or setup.get("direction") != state.get("direction")
        or setup.get("invalidated")
        or setup.get("published")
        or setup.get("direction_epoch") != state.get("direction_epoch", 0)
        or pat_ts is None
        or (trade_date is not None and (setup.get("trade_date") != trade_date or pat_ts.date() != trade_date))
        or (now_ist is not None and pat_ts.date() != now_ist.date())
        or state.get("last_published_pattern_ts") == pat_ts
    ):
        state["active_setup"] = None
        return None

    log_cb = log_fn or (lambda msg: logging.info(f"[STRATEGY THREE][{index_name}] {msg}"))

    if now_ist is not None:
        pat_naive = pat_ts.replace(tzinfo=None)
        now_naive = now_ist.replace(tzinfo=None)
        next_open = pat_naive + datetime.timedelta(minutes=5)
        next_close = pat_naive + datetime.timedelta(minutes=10)
        # Do NOT enter at pattern candle close or before the next 5m candle opens
        if now_naive < next_open:
            return None
        if now_naive >= next_close:
            log_cb(
                f"Setup expired (next 5m candle window ended for {setup['pattern_name']} @ {pat_ts.strftime('%H:%M')})."
            )
            state["active_setup"] = None
            return None

    sig_dir = setup["signal_direction"]
    ltp = float(live_ltp)
    triggered = (ltp > setup["pattern_high"]) if sig_dir == "CE" else (ltp < setup["pattern_low"])
    if not triggered:
        import time as _time
        now_mono = _time.monotonic()
        last_w = float(state.get("_last_wait_log_ts") or 0.0)
        if now_mono - last_w >= 15.0:
            state["_last_wait_log_ts"] = now_mono
            pat_close_str = (pat_ts + datetime.timedelta(minutes=5)).strftime("%H:%M")
            win_end_str = (pat_ts + datetime.timedelta(minutes=10)).strftime("%H:%M")
            lvl_label = "Breakout Level" if sig_dir == "CE" else "Breakdown Level"
            reason_txt = (
                "Price has not crossed the pattern high."
                if sig_dir == "CE"
                else "Price has not crossed below the pattern low."
            )
            log_cb(
                f"[STRATEGY_3][BREAKOUT_MONITOR]\n"
                f"Pattern: {setup['pattern_name']} (closed {pat_close_str}, window {pat_close_str}-{win_end_str})\n"
                f"Pattern High: {setup['pattern_high']:.2f} | Pattern Low: {setup['pattern_low']:.2f}\n"
                f"{lvl_label}: {setup['trigger_level']:.2f}\n"
                f"Current {index_name} LTP: {ltp:.2f}\n"
                f"Status: WAITING\n"
                f"Reason: {reason_txt}"
            )
        return None

    setup["published"] = True
    state["last_published_pattern_ts"] = pat_ts
    state["active_setup"] = None
    log_cb(
        f"Next-candle breakout triggered ({sig_dir})! LTP={ltp:.2f} "
        f"{'>' if sig_dir == 'CE' else '<'} {setup['trigger_level']:.2f} "
        f"(Pattern: {setup['pattern_name']} @ {pat_ts.strftime('%H:%M')})"
    )
    return {
        "symbol": index_name,
        "strategy": "strategy_three",
        "strategy_name": "strategy_three",
        "direction": sig_dir,
        "signal_type": sig_dir,
        "direction_epoch": int(state.get("direction_epoch", 0)),
        "trade_date": str(trade_date or ""),
        "entry_price": ltp,
        "pattern_name": setup["pattern_name"],
        "pattern_ts": pat_ts,
        "pattern_high": setup["pattern_high"],
        "pattern_low": setup["pattern_low"],
        "sl_high": setup.get("sl_high", setup["pattern_high"]),
        "sl_low": setup.get("sl_low", setup["pattern_low"]),
        "sl_level": setup["sl_level"],
        "setup": {
            "high": setup["pattern_high"],
            "low": setup["pattern_low"],
            "sl_high": setup.get("sl_high", setup["pattern_high"]),
            "sl_low": setup.get("sl_low", setup["pattern_low"]),
            "time": pat_ts,
            "pattern_name": setup["pattern_name"],
        },
        "timestamp": datetime.datetime.now(datetime.timezone.utc).timestamp(),
    }
