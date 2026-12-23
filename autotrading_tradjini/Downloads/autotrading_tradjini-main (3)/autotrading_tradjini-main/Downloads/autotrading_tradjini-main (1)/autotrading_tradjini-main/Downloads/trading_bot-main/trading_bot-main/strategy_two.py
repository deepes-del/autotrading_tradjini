import logging

MAX_CANDLE_SIZE = 25.0


def get_setup_levels(df):
    """
    Returns: (setup_valid, setup_low, setup_high, setup_ema, candle_timestamp, candle_size)
    """
    if df is None or len(df) < 1:
        return False, None, None, None, None, None

    # The forming candle is safely removed inside data_fetcher.py.
    # Therefore, [-1] is the most recently CLOSED candle.
    setup_candle = df.iloc[-1]

    setup_high = float(setup_candle['high'])
    setup_low = float(setup_candle['low'])
    setup_ema = float(setup_candle['EMA5'])

    candle_time = setup_candle['timestamp_ist'] if 'timestamp_ist' in setup_candle else setup_candle.name

    # Complete High-Low range including upper and lower wicks
    candle_size = round(setup_high - setup_low, 6)

    # Strategy Two Conditions:
    # 1. setup_low > setup_ema
    # 2. candle_size <= 25 points
    ema_ok = setup_low > setup_ema
    size_ok = candle_size <= MAX_CANDLE_SIZE
    setup_valid = ema_ok and size_ok

    if setup_valid:
        status_msg = f"ACCEPTED (Low {setup_low:.2f} > EMA5 {setup_ema:.2f} and Size {candle_size:.2f} <= {MAX_CANDLE_SIZE:.2f})"
    else:
        reasons = []
        if not ema_ok:
            reasons.append(f"Low {setup_low:.2f} <= EMA5 {setup_ema:.2f}")
        if not size_ok:
            reasons.append(f"Size {candle_size:.2f} > {MAX_CANDLE_SIZE:.2f} max")
        status_msg = f"REJECTED ({'; '.join(reasons)})"

    log_line = (
        f"[STRATEGY TWO] High={setup_high:.2f} | Low={setup_low:.2f} | "
        f"EMA5={setup_ema:.2f} | Size={candle_size:.2f} | {status_msg}"
    )
    logging.info(log_line)
    print(log_line)

    return setup_valid, setup_low, setup_high, setup_ema, candle_time, candle_size


def get_two_candle_sl_high(df) -> float | None:
    """
    Return the higher high across the setup candle (df.iloc[-1]) and the candle
    immediately preceding it (df.iloc[-2], if available) for Strategy Two SL.
    """
    if df is None or len(df) < 1:
        return None
    h1 = float(df.iloc[-1]["high"])
    if len(df) >= 2:
        h2 = float(df.iloc[-2]["high"])
        return max(h1, h2)
    return h1
