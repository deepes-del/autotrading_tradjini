import datetime
import unittest
import pytz

try:
    import pandas as pd
except Exception:
    pd = None

import strategy_two
import strategy_three

IST = pytz.timezone("Asia/Kolkata")


class _MiniIloc:
    def __init__(self, rows: list[dict]):
        self._rows = rows

    def __getitem__(self, idx: int) -> dict:
        return self._rows[idx]


class _MiniDataFrame:
    def __init__(self, rows: list[dict]):
        self._rows = rows
        self.columns = list(rows[0].keys()) if rows else []
        self.index = [r["timestamp_ist"] for r in rows]
        self.empty = len(rows) == 0
        self.iloc = _MiniIloc(rows)

    def __len__(self) -> int:
        return len(self._rows)


def _ts(hour: int, minute: int, day: int = 29, month: int = 12, year: int = 2026) -> datetime.datetime:
    return IST.localize(datetime.datetime(year, month, day, hour, minute, 0))


def _make_df(rows: list[dict]):
    if pd is not None:
        df = pd.DataFrame(rows)
        df.index = pd.DatetimeIndex([r["timestamp_ist"] for r in rows])
        return df
    return _MiniDataFrame(rows)


def _bullish_hammer_row(ts: datetime.datetime, base: float = 25130.0) -> dict:
    # close > open, lowerWick >= 2*body, upperWick <= body
    return {
        "timestamp_ist": ts,
        "open": base,
        "high": base + 3.0,
        "low": base - 10.0,
        "close": base + 2.0,
    }


def _bearish_shooting_star_row(ts: datetime.datetime, base: float = 25050.0) -> dict:
    # close < open, upperWick >= 2*body, lowerWick <= body
    return {
        "timestamp_ist": ts,
        "open": base,
        "high": base + 10.0,
        "low": base - 3.0,
        "close": base - 2.0,
    }


def _neutral_bar(ts: datetime.datetime, o: float, h: float, l: float, c: float) -> dict:
    return {"timestamp_ist": ts, "open": o, "high": h, "low": l, "close": c}


class TestStrategyThreeOpeningRangeDirection(unittest.TestCase):
    def setUp(self):
        self.opening_high = 25120.0
        self.opening_low = 25060.0
        self.bar_915 = _neutral_bar(_ts(9, 15), 25080.0, self.opening_high, self.opening_low, 25100.0)
        self.bar_955 = _neutral_bar(_ts(9, 55), 25090.0, 25110.0, 25070.0, 25095.0)

    def test_01_close_above_opening_high_activates_bullish(self):
        state = strategy_three.make_empty_state()
        logs = []
        df = _make_df([
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25100.0, 25135.0, 25095.0, 25125.0),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5), log_fn=logs.append)
        self.assertEqual(state["direction"], 1)
        self.assertEqual(state["direction_label"], "BULLISH")
        self.assertTrue(any("Opening Range" in m and "25120.00" in m and "25060.00" in m for m in logs))
        self.assertTrue(any("Direction Confirmed: BULLISH" in m for m in logs))

    def test_02_close_below_opening_low_activates_bearish(self):
        state = strategy_three.make_empty_state()
        logs = []
        df = _make_df([
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25080.0, 25085.0, 25045.0, 25055.0),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5), log_fn=logs.append)
        self.assertEqual(state["direction"], -1)
        self.assertEqual(state["direction_label"], "BEARISH")
        self.assertTrue(any("Direction Confirmed: BEARISH" in m for m in logs))

    def test_03_close_inside_opening_range_activates_neutral(self):
        state = strategy_three.make_empty_state()
        logs = []
        df = _make_df([
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25090.0, 25115.0, 25065.0, 25100.0),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5), log_fn=logs.append)
        self.assertEqual(state["direction"], 0)
        self.assertEqual(state["direction_label"], "NEUTRAL")
        self.assertTrue(any("[STRATEGY 3] NEUTRAL" in m and "New Strategy 3 entries disabled." in m for m in logs))

    def test_04_exact_opening_high_close_remains_neutral(self):
        state = strategy_three.make_empty_state()
        df = _make_df([
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25100.0, 25130.0, 25090.0, self.opening_high),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5))
        self.assertEqual(state["direction"], 0)
        self.assertEqual(state["direction_label"], "NEUTRAL")

    def test_05_exact_opening_low_close_remains_neutral(self):
        state = strategy_three.make_empty_state()
        df = _make_df([
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25080.0, 25090.0, 25050.0, self.opening_low),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5))
        self.assertEqual(state["direction"], 0)
        self.assertEqual(state["direction_label"], "NEUTRAL")

    def test_06_wick_breakout_without_close_does_not_activate_direction(self):
        state = strategy_three.make_empty_state()
        # High wicks above 25120 and low wicks below 25060, but close is 25110 (inside range)
        df = _make_df([
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25090.0, 25150.0, 25040.0, 25110.0),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5))
        self.assertEqual(state["direction"], 0)
        self.assertIsNone(state["active_setup"])

    def test_07_bullish_direction_rejects_bearish_patterns(self):
        state = strategy_three.make_empty_state()
        logs = []
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),  # Bullish close > 25120
            _bearish_shooting_star_row(_ts(10, 5), base=25132.0),           # Bearish pattern closing above 25120
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10), log_fn=logs.append)
        self.assertEqual(state["direction"], 1)
        self.assertIsNone(state["active_setup"])
        self.assertTrue(any("SETUP REJECTED" in m and "Pattern direction does not match confirmed market direction." in m for m in logs))

    def test_08_bearish_direction_rejects_bullish_patterns(self):
        state = strategy_three.make_empty_state()
        logs = []
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25070.0, 25075.0, 25045.0, 25050.0),  # Bearish close < 25060
            _bullish_hammer_row(_ts(10, 5), base=25048.0),                  # Bullish pattern closing below 25060
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10), log_fn=logs.append)
        self.assertEqual(state["direction"], -1)
        self.assertIsNone(state["active_setup"])
        self.assertTrue(any("SETUP REJECTED" in m and "Pattern direction does not match confirmed market direction." in m for m in logs))

    def test_09_returning_inside_opening_range_disables_new_entries(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 5))
        self.assertEqual(state["direction"], 1)

        # Next candle closes back inside opening range -> NEUTRAL, bullish hammer ignored
        rows.append(_bullish_hammer_row(_ts(10, 5), base=25100.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        self.assertEqual(state["direction"], 0)
        self.assertIsNone(state["active_setup"])

    def test_10_subsequent_bullish_breakout_reactivates_bullish_setups(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25090.0, 25110.0, 25075.0, 25100.0),  # NEUTRAL
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 5))
        self.assertEqual(state["direction"], 0)

        # Candle closes above opening_high and is also a bullish hammer -> reactivated & setup armed
        rows.append(_bullish_hammer_row(_ts(10, 5), base=25125.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        self.assertEqual(state["direction"], 1)
        self.assertIsNotNone(state["active_setup"])
        self.assertEqual(state["active_setup"]["signal_direction"], "CE")

        # Intrabar breakout on follow-up candle
        sig = strategy_three.check_next_candle_breakout("NIFTY", state, 25129.0, now_ist=_ts(10, 11))
        self.assertIsNotNone(sig)
        self.assertEqual(sig["direction"], "CE")

    def test_11_subsequent_bearish_breakout_reactivates_bearish_setups(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25090.0, 25110.0, 25075.0, 25100.0),  # NEUTRAL
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 5))
        self.assertEqual(state["direction"], 0)

        rows.append(_bearish_shooting_star_row(_ts(10, 5), base=25050.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        self.assertEqual(state["direction"], -1)
        self.assertIsNotNone(state["active_setup"])
        self.assertEqual(state["active_setup"]["signal_direction"], "PE")

        sig = strategy_three.check_next_candle_breakout("NIFTY", state, 25046.0, now_ist=_ts(10, 11))
        self.assertIsNotNone(sig)
        self.assertEqual(sig["direction"], "PE")

    def test_12_pending_setups_invalidated_when_direction_changes(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5), base=25128.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        self.assertIsNotNone(state["active_setup"])

        # Suppose direction flips to NEUTRAL before breakout -> active_setup must be cleared
        rows.append(_neutral_bar(_ts(10, 10), 25120.0, 25122.0, 25090.0, 25100.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 15))
        self.assertEqual(state["direction"], 0)
        self.assertIsNone(state["active_setup"])
        self.assertIsNone(strategy_three.check_next_candle_breakout("NIFTY", state, 25200.0, now_ist=_ts(10, 16)))

    def test_13_standalone_strategy_three_applies_filter_and_no_duplicate_logs(self):
        state = strategy_three.make_empty_state()
        logs = []
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25105.0, 25130.0, 25100.0, 25125.0),
        ]
        df = _make_df(rows)
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 5), log_fn=logs.append)
        first_log_count = len(logs)
        # Re-running on same candle must not duplicate logs
        strategy_three.process_completed_candles("NIFTY", state, df, now_ist=_ts(10, 6), log_fn=logs.append)
        self.assertEqual(len(logs), first_log_count)

    def test_14_and_15_combined_mode_s3_neutral_does_not_block_s2(self):
        # Strategy 3 is NEUTRAL (10:00 candle closed inside 9:15 range)
        s3_state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25090.0, 25110.0, 25075.0, 25100.0),
            _bullish_hammer_row(_ts(10, 5), base=25095.0),
        ]
        for r in rows:
            r["EMA5"] = 25080.0
        df = _make_df(rows)

        # S3 rejects setup because NEUTRAL
        strategy_three.process_completed_candles("NIFTY", s3_state, df, now_ist=_ts(10, 10))
        self.assertEqual(s3_state["direction"], 0)
        self.assertIsNone(s3_state["active_setup"])

        # S2 independently evaluates the same candle: Low=25085 > EMA5=25080 and size=13 <= 25
        s2_valid, s2_low, s2_high, s2_ema, _, s2_size = strategy_two.get_setup_levels(df)
        self.assertTrue(s2_valid)
        self.assertEqual(s2_low, 25085.0)
        self.assertLessEqual(s2_size, strategy_two.MAX_CANDLE_SIZE)

    def test_16_opening_range_resets_on_new_trading_day(self):
        state = strategy_three.make_empty_state()
        df_day1 = _make_df([
            _neutral_bar(_ts(9, 15, day=28), 25080.0, 25120.0, 25060.0, 25100.0),
            _neutral_bar(_ts(10, 0, day=28), 25110.0, 25140.0, 25105.0, 25135.0),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df_day1, now_ist=_ts(10, 5, day=28))
        self.assertEqual(state["direction"], 1)
        self.assertEqual(state["first_high"], 25120.0)

        # Next trading day: new 9:15 candle with different range, no 10:00 candle yet -> direction reset to 0
        df_day2 = _make_df([
            _neutral_bar(_ts(9, 15, day=29), 25200.0, 25250.0, 25180.0, 25210.0),
        ])
        strategy_three.process_completed_candles("NIFTY", state, df_day2, now_ist=_ts(9, 20, day=29))
        self.assertEqual(state["trade_date"], datetime.date(2026, 12, 29))
        self.assertEqual(state["first_high"], 25250.0)
        self.assertEqual(state["first_low"], 25180.0)
        self.assertEqual(state["direction"], 0)
        self.assertIsNone(state["active_setup"])


class TestStrategyThreeConcurrencyAndTransitions(unittest.TestCase):
    def setUp(self):
        self.opening_high = 25120.0
        self.opening_low = 25060.0
        self.bar_915 = _neutral_bar(_ts(9, 15), 25080.0, self.opening_high, self.opening_low, 25100.0)
        self.bar_955 = _neutral_bar(_ts(9, 55), 25090.0, 25110.0, 25070.0, 25095.0)

    def test_c1_intrabar_cannot_publish_after_neutral_invalidation(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5), base=25128.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        old_setup = state["active_setup"]
        self.assertIsNotNone(old_setup)

        # 5s loop processes a candle closing back inside opening range -> NEUTRAL
        rows.append(_neutral_bar(_ts(10, 10), 25120.0, 25122.0, 25090.0, 25100.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 15))
        self.assertTrue(old_setup["invalidated"])
        self.assertIsNone(state["active_setup"])
        # Even if a stale reference were passed back, check_next_candle_breakout refuses it
        state["active_setup"] = old_setup
        self.assertIsNone(strategy_three.check_next_candle_breakout("NIFTY", state, 25200.0, now_ist=_ts(10, 11)))
        self.assertIsNone(state["active_setup"])

    def test_c2_bullish_neutral_bullish_batch_invalidates_original_setup_and_signal(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5), base=25128.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        epoch_before = state["direction_epoch"]
        self.assertIsNotNone(state["active_setup"])

        # Batch arrives with 10:10 inside range (NEUTRAL) and 10:15 closing back above opening_high (BULLISH)
        rows.append(_neutral_bar(_ts(10, 10), 25115.0, 25118.0, 25090.0, 25100.0))
        rows.append(_neutral_bar(_ts(10, 15), 25102.0, 25140.0, 25100.0, 25135.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 20))
        self.assertEqual(state["direction"], 1)
        self.assertGreater(state["direction_epoch"], epoch_before)
        self.assertTrue(state["signal_invalidated"])
        self.assertIsNone(state["active_setup"])

    def test_c3_bearish_neutral_bearish_batch_invalidates_original_setup(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25070.0, 25075.0, 25045.0, 25050.0),
            _bearish_shooting_star_row(_ts(10, 5), base=25048.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        epoch_before = state["direction_epoch"]
        self.assertIsNotNone(state["active_setup"])

        rows.append(_neutral_bar(_ts(10, 10), 25065.0, 25090.0, 25062.0, 25080.0))
        rows.append(_neutral_bar(_ts(10, 15), 25078.0, 25080.0, 25040.0, 25045.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 20))
        self.assertEqual(state["direction"], -1)
        self.assertGreater(state["direction_epoch"], epoch_before)
        self.assertTrue(state["signal_invalidated"])
        self.assertIsNone(state["active_setup"])

    def test_c4_bullish_to_bearish_invalidates_bullish_setup(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5), base=25128.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        self.assertEqual(state["direction"], 1)
        self.assertIsNotNone(state["active_setup"])

        rows.append(_neutral_bar(_ts(10, 10), 25110.0, 25112.0, 25040.0, 25045.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 15))
        self.assertEqual(state["direction"], -1)
        self.assertTrue(state["signal_invalidated"])
        self.assertIsNone(state["active_setup"])

    def test_c5_and_c6_old_signal_not_republished_and_new_setup_executes(self):
        state = strategy_three.make_empty_state()
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5), base=25128.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10))
        sig1 = strategy_three.check_next_candle_breakout("NIFTY", state, 25135.0, now_ist=_ts(10, 11))
        self.assertIsNotNone(sig1)
        # Duplicate breakout check on same pattern must return None
        self.assertIsNone(strategy_three.check_next_candle_breakout("NIFTY", state, 25140.0, now_ist=_ts(10, 12)))

        # Transition NEUTRAL -> BULLISH with a brand new bullish hammer -> new setup executes
        rows.append(_neutral_bar(_ts(10, 10), 25110.0, 25115.0, 25085.0, 25100.0))
        rows.append(_bullish_hammer_row(_ts(10, 15), base=25126.0))
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 20))
        self.assertEqual(state["direction"], 1)
        self.assertIsNotNone(state["active_setup"])
        sig2 = strategy_three.check_next_candle_breakout("NIFTY", state, 25130.0, now_ist=_ts(10, 21))
        self.assertIsNotNone(sig2)
        self.assertEqual(sig2["direction"], "CE")

    def test_c7_to_c10_concurrent_2s_and_5s_loops_no_deadlock_and_s2_independent(self):
        import threading

        lock = threading.RLock()
        state = strategy_three.make_empty_state()
        shared_signals = {"strategy_three": None}
        rows = [
            self.bar_915,
            self.bar_955,
            _neutral_bar(_ts(10, 0), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5), base=25128.0),
        ]
        for r in rows:
            r["EMA5"] = 25080.0
        errors = []

        def loop_5s():
            try:
                for step in range(25):
                    with lock:
                        if step == 10:
                            rows.append(_neutral_bar(_ts(10, 10), 25102.0, 25105.0, 25085.0, 25100.0))
                            rows[-1]["EMA5"] = 25080.0
                        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 15))
                        if state.pop("signal_invalidated", False) or state.get("direction", 0) == 0:
                            shared_signals["strategy_three"] = None
            except Exception as exc:
                errors.append(exc)

        def loop_2s():
            try:
                for _ in range(50):
                    with lock:
                        sig = strategy_three.check_next_candle_breakout("NIFTY", state, 25140.0, now_ist=_ts(10, 11))
                        if sig is not None:
                            shared_signals["strategy_three"] = sig
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=loop_5s)
        t2 = threading.Thread(target=loop_2s)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        self.assertFalse(t1.is_alive())
        self.assertFalse(t2.is_alive())
        self.assertEqual(errors, [])
        # After NEUTRAL candle at step 10, shared_signals['strategy_three'] is invalidated
        self.assertIsNone(shared_signals["strategy_three"])
        # Strategy 2 remains independently usable
        s2_valid, _, _, _, _, _ = strategy_two.get_setup_levels(_make_df(rows))
        self.assertTrue(s2_valid)


class TestExecutionSpeedAndTimestampedLogs(unittest.TestCase):
    def test_t1_ist_millisecond_timestamp_formatting_and_no_duplicates(self):
        import config
        dt_utc = datetime.datetime(2026, 12, 30, 4, 45, 23, 456000, tzinfo=datetime.timezone.utc)
        ts_str = config.format_ist_timestamp(dt_utc)
        self.assertEqual(ts_str, "[30-12-2026 10:15:23.456 IST]")
        prefixed = config.ensure_ist_timestamp("Trade Entered", event_dt=dt_utc)
        self.assertEqual(prefixed, "[30-12-2026 10:15:23.456 IST] Trade Entered")
        # Calling ensure_ist_timestamp again must NOT add a duplicate timestamp
        self.assertEqual(config.ensure_ist_timestamp(prefixed), prefixed)

    def test_t2_candle_window_preserves_original_candle_timestamp(self):
        import config
        candle_start = IST.localize(datetime.datetime(2026, 12, 30, 10, 10, 0))
        self.assertEqual(config.format_candle_window_ist(candle_start, 5), "10:10:00 - 10:15:00 IST")

        state = strategy_three.make_empty_state()
        logs = []
        rows = [
            _neutral_bar(_ts(9, 15, day=30), 25080.0, 25120.0, 25060.0, 25100.0),
            _neutral_bar(_ts(9, 55, day=30), 25090.0, 25110.0, 25070.0, 25095.0),
            _neutral_bar(_ts(10, 0, day=30), 25110.0, 25135.0, 25105.0, 25130.0),
            _bullish_hammer_row(_ts(10, 5, day=30), base=25128.0),
        ]
        strategy_three.process_completed_candles("NIFTY", state, _make_df(rows), now_ist=_ts(10, 10, day=30), log_fn=logs.append)
        self.assertTrue(any("Candle Time: 09:15:00 - 09:20:00 IST" in m for m in logs))
        self.assertTrue(any("[STRATEGY 3] PATTERN DETECTED" in m and "Candle Time: 10:05:00 - 10:10:00 IST" in m for m in logs))

    def test_t3_event_driven_signal_wakeup_and_multi_client_delivery(self):
        import threading
        import time

        cond = threading.Condition()
        seq = {"NIFTY": 0}
        woke_times = []

        def wait_fn(last_seq, timeout=1.0):
            with cond:
                if seq["NIFTY"] == last_seq:
                    cond.wait(timeout=timeout)
                return seq["NIFTY"]

        def notify_fn():
            with cond:
                seq["NIFTY"] += 1
                cond.notify_all()

        def client_worker():
            t_start = time.perf_counter()
            new_seq = wait_fn(0, timeout=1.0)
            woke_times.append((new_seq, time.perf_counter() - t_start))

        t1 = threading.Thread(target=client_worker)
        t2 = threading.Thread(target=client_worker)
        t1.start()
        t2.start()
        time.sleep(0.03)
        notify_fn()
        t1.join(timeout=1.0)
        t2.join(timeout=1.0)

        self.assertEqual(len(woke_times), 2)
        for new_seq, dt in woke_times:
            self.assertEqual(new_seq, 1)
            self.assertLess(dt, 0.25)  # Woke immediately, not after 1.0s poll


class TestOptionRankingAndPendingOrderSafety(unittest.TestCase):
    def _ensure_import_shims(self):
        import types
        import sys
        if pd is None and "pandas" not in sys.modules:
            sys.modules["pandas"] = types.SimpleNamespace(DataFrame=object, DatetimeIndex=list, Timestamp=object)
        if "yfinance" not in sys.modules:
            try:
                import yfinance  # noqa: F401
            except Exception:
                sys.modules["yfinance"] = types.SimpleNamespace(download=lambda *a, **k: None)
        if "supabase_client" not in sys.modules:
            sys.modules["supabase_client"] = types.SimpleNamespace(
                supabase=None, supabase_retry=lambda fn: None, safe_write_row=lambda *a, **k: None
            )

    def _setup_option_env(self, cached_prices: dict, live_prices: dict):
        import time
        self._ensure_import_shims()
        import data_fetcher
        import order_manager

        exp_str = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        with order_manager.instrument_map_lock:
            order_manager.instrument_map.clear()
            order_manager.instrument_map["NIFTY_25100_CE"] = {
                "token": "T1", "symbol": "NIFTY 25100 CE", "exchange": "NFO", "option_type": "CE", "index": "NIFTY", "expiry": exp_str
            }
            order_manager.instrument_map["NIFTY_25150_CE"] = {
                "token": "T2", "symbol": "NIFTY 25150 CE", "exchange": "NFO", "option_type": "CE", "index": "NIFTY", "expiry": exp_str
            }
            order_manager.instrument_map["NIFTY_25200_CE"] = {
                "token": "T3", "symbol": "NIFTY 25200 CE", "exchange": "NFO", "option_type": "CE", "index": "NIFTY", "expiry": exp_str
            }

        now = time.time()
        with data_fetcher.option_cache_lock:
            data_fetcher.OPTION_LTP_CACHE.clear()
            for tok, (px, age) in cached_prices.items():
                data_fetcher.OPTION_LTP_CACHE[tok] = {"price": px, "updated_at": now - age}

        orig_fetch = data_fetcher._fetch_option_ltp_raw
        data_fetcher._fetch_option_ltp_raw = lambda uid, tok, sym: live_prices.get(tok)
        return data_fetcher, order_manager, orig_fetch

    def test_o1_cached_winner_remains_highest_live(self):
        df_mod, om, orig_fetch = self._setup_option_env(
            {"T1": (240.0, 0.5), "T2": (210.0, 0.5)},
            {"T1": 242.0, "T2": 212.0, "T3": 170.0},
        )
        try:
            tok, sym, ltp, _ = om.select_option_by_premium_range("U1", 25120.0, "NIFTY", "CE", 180.0, 250.0)
            self.assertEqual(tok, "T1")
            self.assertEqual(ltp, 242.0)
        finally:
            df_mod._fetch_option_ltp_raw = orig_fetch

    def test_o2_cached_winner_drops_below_runner_up_selects_runner_up(self):
        df_mod, om, orig_fetch = self._setup_option_env(
            {"T1": (248.0, 0.5), "T2": (235.0, 0.5)},
            {"T1": 225.0, "T2": 240.0, "T3": 195.0},
        )
        try:
            tok, sym, ltp, _ = om.select_option_by_premium_range("U1", 25120.0, "NIFTY", "CE", 180.0, 250.0)
            self.assertEqual(tok, "T2")
            self.assertEqual(ltp, 240.0)
        finally:
            df_mod._fetch_option_ltp_raw = orig_fetch

    def test_o3_to_o7_out_of_range_stale_failed_and_empty(self):
        # T1 falls below 180, T2 exceeds 250, T3 is stale (>2.5s) and re-probed to 198.0
        df_mod, om, orig_fetch = self._setup_option_env(
            {"T1": (200.0, 0.5), "T2": (245.0, 0.5), "T3": (249.0, 5.0)},
            {"T1": 175.0, "T2": 255.0, "T3": 198.0},
        )
        try:
            tok, sym, ltp, _ = om.select_option_by_premium_range("U1", 25120.0, "NIFTY", "CE", 180.0, 250.0)
            self.assertEqual(tok, "T3")
            self.assertEqual(ltp, 198.0)

            # Failed live revalidation & no eligible candidates
            df_mod._fetch_option_ltp_raw = lambda uid, tok, sym: None
            with df_mod.option_cache_lock:
                df_mod.OPTION_LTP_CACHE["T1"] = {"price": 210.0, "updated_at": __import__("time").time()}
                df_mod.OPTION_LTP_CACHE.pop("T2", None)
                df_mod.OPTION_LTP_CACHE.pop("T3", None)
            tok2, _, _, _ = om.select_option_by_premium_range("U1", 25120.0, "NIFTY", "CE", 180.0, 250.0)
            self.assertIsNone(tok2)
        finally:
            df_mod._fetch_option_ltp_raw = orig_fetch

    def test_p1_pending_order_lifecycle_and_actual_fill_latency(self):
        import time
        self._ensure_import_shims()
        import main
        import order_manager
        import data_fetcher

        uid = "TEST_U1"
        main.user_logs[uid] = []
        cancelled = []
        stored_trades = []

        orig_pos = order_manager.get_broker_positions
        orig_place = order_manager.place_buy_order
        orig_wait = order_manager.wait_and_get_order_execution
        orig_cancel = order_manager.cancel_order
        orig_val_ltp = main.validate_pre_entry_index_ltp
        orig_acq = main.acquire_client_entry_permission
        orig_rel = main.release_client_entry_permission
        orig_store_strat = main.store_strategy_trade
        orig_store_broker = main.store_broker_trade
        orig_log_err = main.log_error

        try:
            order_manager.get_broker_positions = lambda u: {"ok": True, "positions": []}
            order_manager.place_buy_order = lambda u, tok, sym, q, remarks=None: {"success": True, "order_id": "ORD-P1"}
            order_manager.cancel_order = lambda u, oid: cancelled.append(oid) or True
            main.validate_pre_entry_index_ltp = lambda **kw: (True, None)
            main.acquire_client_entry_permission = lambda u, s: (True, None)
            main.release_client_entry_permission = lambda u: None
            main.store_strategy_trade = lambda **kw: "STRAT-1"
            main.store_broker_trade = lambda **kw: stored_trades.append(kw) or "DB-1"
            main.log_error = lambda *a, **kw: None

            # Case 1: Accepted & still pending (filled_qty=0) -> must cancel_order, keep pending protection, and return None
            order_manager.wait_and_get_order_execution = lambda **kw: {
                "status": "open pending", "filled_qty": 0, "is_partial": False, "is_rejected": False, "avg_price": None, "trade_ids": []
            }
            import pending_orders
            pending_orders.set_in_memory_pending(uid, None)
            res1 = main._execute_entry_under_lock(
                uid, "NIFTY", "strategy_three", "BUYER", "BUY", "SELL", 65,
                "T1", "NIFTY 25100 CE", 210.0, "CE", "CE", None, 25130.0, 25100.0, 25190.0,
                None, False, "2026-12-31", 1, 65, "1:2", "INDEX_ONLY", 20.0,
                latency_ctx={"t0_perf": time.perf_counter(), "breakout_to_signal_ms": 1.2, "signal_ts_ist": "10:15:00.000", "client_start_ist": "10:15:00.005", "opt_start_ist": "10:15:00.006", "opt_end_ist": "10:15:00.120", "val_end_ist": "10:15:00.130"},
            )
            self.assertIsNone(res1)
            self.assertEqual(cancelled, ["ORD-P1"])
            self.assertEqual(stored_trades, [])
            self.assertIsNotNone(pending_orders.get_in_memory_pending(uid))
            pending_orders.set_in_memory_pending(uid, None)

            # Case 2: Initially pending, fills right before cancel -> recovered on post-cancel re-poll & latency logged
            calls = {"n": 0}
            def _wait_delayed(**kw):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"status": "open pending", "filled_qty": 0, "is_partial": False, "is_rejected": False, "avg_price": None, "trade_ids": []}
                return {"status": "complete", "filled_qty": 65, "is_partial": False, "is_rejected": False, "avg_price": 211.5, "trade_ids": ["TR1"]}

            order_manager.wait_and_get_order_execution = _wait_delayed
            res2 = main._execute_entry_under_lock(
                uid, "NIFTY", "strategy_three", "BUYER", "BUY", "SELL", 65,
                "T1", "NIFTY 25100 CE", 210.0, "CE", "CE", None, 25130.0, 25100.0, 25190.0,
                None, False, "2026-12-31", 1, 65, "1:2", "INDEX_ONLY", 20.0,
                latency_ctx={"t0_perf": time.perf_counter(), "breakout_to_signal_ms": 1.2, "signal_ts_ist": "10:15:00.000", "client_start_ist": "10:15:00.005", "opt_start_ist": "10:15:00.006", "opt_end_ist": "10:15:00.120", "val_end_ist": "10:15:00.130"},
            )
            self.assertIsNotNone(res2)
            self.assertEqual(res2["trade_qty"], 65)
            self.assertEqual(len(stored_trades), 1)
            self.assertTrue(any("[ENTRY LATENCY]" in m and "Trigger-to-Actual-Fill:" in m and "Breakout-to-Signal:" in m for m in main.user_logs[uid]))
        finally:
            pending_orders.set_in_memory_pending(uid, None)
            order_manager.get_broker_positions = orig_pos
            order_manager.place_buy_order = orig_place
            order_manager.wait_and_get_order_execution = orig_wait
            order_manager.cancel_order = orig_cancel
            main.validate_pre_entry_index_ltp = orig_val_ltp
            main.acquire_client_entry_permission = orig_acq
            main.release_client_entry_permission = orig_rel
            main.store_strategy_trade = orig_store_strat
            main.store_broker_trade = orig_store_broker
            main.log_error = orig_log_err


class TestPersistentPendingOrderLifecycle(unittest.TestCase):
    def _shims(self):
        import types
        import sys
        if pd is None and "pandas" not in sys.modules:
            sys.modules["pandas"] = types.SimpleNamespace(DataFrame=object, DatetimeIndex=list, Timestamp=object)
        if "yfinance" not in sys.modules:
            try:
                import yfinance  # noqa: F401
            except Exception:
                sys.modules["yfinance"] = types.SimpleNamespace(download=lambda *a, **k: None)
        if "supabase_client" not in sys.modules:
            sys.modules["supabase_client"] = types.SimpleNamespace(
                supabase=None, supabase_retry=lambda fn: None, safe_write_row=lambda *a, **k: None
            )

    def test_a_to_n_pending_order_state_machine_and_reconciliation(self):
        import types
        import threading
        self._shims()
        import pending_orders
        import main
        import order_manager
        import broker_sync

        uid = "PEND_U1"
        pending_orders.set_in_memory_pending(uid, None)
        main.user_logs[uid] = []
        with main.bot_lock:
            main.running_bots[uid] = {"config": {"strategy": "strategy_two_and_three"}, "active_trade": None}

        stored_broker = []
        orig_store_broker = main.store_broker_trade
        orig_get_trades_cnt = main.get_trades_count_today
        orig_build_active = broker_sync.build_active_trade_from_db_row
        main.store_broker_trade = lambda **kw: stored_broker.append(kw) or "DB-REC-1"
        main.get_trades_count_today = lambda u: 0
        broker_sync.build_active_trade_from_db_row = lambda u, t: {"db_trade_id": t["id"], "opt_sym": t["symbol"], "trade_qty": t["remaining_qty"]}

        try:
            # A & B: Create SUBMITTING -> CANCEL_REQUESTED while broker remains open pending
            ok, row, err = pending_orders.create_submitting_pending_order(uid, {
                "strategy_id": "strategy_two", "index_name": "NIFTY", "symbol": "NIFTY 25100 PE",
                "sym_id": "T1", "transaction_type": "BUY", "quantity": 65, "remarks": "BOTBUY_1",
                "index_entry_price": 25100.0, "index_sl": 25120.0, "index_target": 25060.0,
            })
            self.assertTrue(ok)
            self.assertEqual(row["order_status"], "SUBMITTING")

            # I: Simultaneous S2/S3 entry attempt must be blocked while unresolved pending order exists
            ok_dup, _, err_dup = pending_orders.create_submitting_pending_order(uid, {
                "strategy_id": "strategy_three", "quantity": 65,
            })
            self.assertFalse(ok_dup)
            self.assertIn("temporarily blocked", err_dup)

            # Update to CANCEL_REQUESTED with order_id
            row = pending_orders.update_pending_order(row["id"], uid, {
                "order_id": "ORD-901", "order_status": "CANCEL_REQUESTED", "cancel_requested": True
            })

            # J: Broker API unavailable -> keeps client blocked
            fake_om = types.SimpleNamespace(
                get_order_status=lambda u, oid: None,
                get_broker_trades=lambda u: {"ok": False, "trades": []},
            )
            r_unavail = pending_orders.reconcile_pending_order(row, order_manager_mod=fake_om, main_mod=main, broker_sync_mod=broker_sync)
            self.assertFalse(r_unavail["resolved"])
            self.assertIsNotNone(pending_orders.get_in_memory_pending(uid))

            # B: Broker acked cancel but order still open -> keeps client blocked
            fake_om_open = types.SimpleNamespace(
                get_order_status=lambda u, oid: {"status": "open pending", "fillQty": 0, "pendingQty": 65},
                get_broker_trades=lambda u: {"ok": True, "trades": []},
            )
            r_open = pending_orders.reconcile_pending_order(row, order_manager_mod=fake_om_open, main_mod=main, broker_sync_mod=broker_sync)
            self.assertFalse(r_open["resolved"])
            self.assertIsNotNone(pending_orders.get_in_memory_pending(uid))

            # C, E, G, H, M, N: Late fill arrives -> reconciles broker_trades, attaches active_trade, resolves COMPLETED
            fake_om_filled = types.SimpleNamespace(
                get_order_status=lambda u, oid: {"status": "complete", "fillQty": 65, "pendingQty": 0, "avgPrice": 205.5},
                get_broker_trades=lambda u: {"ok": True, "trades": [{"orderId": "ORD-901", "tradeId": "TR-901", "qty": 65, "price": 205.5}]},
            )
            r_fill = pending_orders.reconcile_pending_order(row, order_manager_mod=fake_om_filled, main_mod=main, broker_sync_mod=broker_sync)
            self.assertTrue(r_fill["resolved"])
            self.assertEqual(r_fill["order_status"], "COMPLETED")
            self.assertEqual(r_fill["filled_quantity"], 65)
            self.assertEqual(len(stored_broker), 1)
            self.assertIsNotNone(main.running_bots[uid]["active_trade"])
            self.assertIsNone(pending_orders.get_in_memory_pending(uid))

            # D: Partial fill (30/65) with remainder cancelled -> COMPLETED with actual 30 qty
            ok_d, row_d, _ = pending_orders.create_submitting_pending_order(uid, {
                "strategy_id": "strategy_three", "symbol": "NIFTY 25150 CE", "sym_id": "T2", "quantity": 65,
            })
            self.assertTrue(ok_d)
            row_d = pending_orders.update_pending_order(row_d["id"], uid, {"order_id": "ORD-902", "order_status": "PARTIALLY_FILLED"})
            fake_om_part = types.SimpleNamespace(
                get_order_status=lambda u, oid: {"status": "cancelled", "fillQty": 30, "pendingQty": 0, "avgPrice": 198.0},
                get_broker_trades=lambda u: {"ok": True, "trades": [{"orderId": "ORD-902", "tradeId": "TR-902", "qty": 30, "price": 198.0}]},
            )
            r_part = pending_orders.reconcile_pending_order(row_d, order_manager_mod=fake_om_part, main_mod=main, broker_sync_mod=broker_sync)
            self.assertTrue(r_part["resolved"])
            self.assertEqual(r_part["order_status"], "CANCELLED")
            self.assertEqual(r_part["filled_quantity"], 30)

            # K & L: Confirmed cancellation (0 filled) and confirmed rejection release protection
            for term_b_status, exp_state in [("cancelled", "CANCELLED"), ("rejected", "REJECTED")]:
                ok_k, row_k, _ = pending_orders.create_submitting_pending_order(uid, {
                    "strategy_id": "strategy_two", "symbol": "NIFTY 25100 PE", "sym_id": "T1", "quantity": 65,
                })
                self.assertTrue(ok_k)
                row_k = pending_orders.update_pending_order(row_k["id"], uid, {"order_id": f"ORD-{exp_state}", "order_status": "PENDING"})
                fake_om_term = types.SimpleNamespace(
                    get_order_status=lambda u, oid, st=term_b_status: {"status": st, "fillQty": 0, "pendingQty": 0},
                    get_broker_trades=lambda u: {"ok": True, "trades": []},
                )
                r_term = pending_orders.reconcile_pending_order(row_k, order_manager_mod=fake_om_term, main_mod=main, broker_sync_mod=broker_sync)
                self.assertTrue(r_term["resolved"])
                self.assertEqual(r_term["order_status"], exp_state)
                self.assertIsNone(pending_orders.get_in_memory_pending(uid))

            # Concurrency test: 2 threads racing create_submitting_pending_order -> exactly 1 succeeds
            results = []
            def _race(strat):
                res = pending_orders.create_submitting_pending_order(uid, {"strategy_id": strat, "quantity": 65})
                results.append(res[0])
            t1 = threading.Thread(target=_race, args=("strategy_two",))
            t2 = threading.Thread(target=_race, args=("strategy_three",))
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(results.count(True), 1)
            self.assertEqual(results.count(False), 1)
        finally:
            pending_orders.set_in_memory_pending(uid, None)
            with main.bot_lock:
                main.running_bots.pop(uid, None)
            main.store_broker_trade = orig_store_broker
            main.get_trades_count_today = orig_get_trades_cnt
            broker_sync.build_active_trade_from_db_row = orig_build_active


class TestProductionSafetyFixes(unittest.TestCase):
    def _shims(self):
        import types
        import sys
        if pd is None and "pandas" not in sys.modules:
            sys.modules["pandas"] = types.SimpleNamespace(DataFrame=object, DatetimeIndex=list, Timestamp=object)
        if "yfinance" not in sys.modules:
            try:
                import yfinance  # noqa: F401
            except Exception:
                sys.modules["yfinance"] = types.SimpleNamespace(download=lambda *a, **k: None)
        if "supabase_client" not in sys.modules:
            sys.modules["supabase_client"] = types.SimpleNamespace(
                supabase=None, supabase_retry=lambda fn: None, safe_write_row=lambda *a, **k: None
            )

    def test_s1_partial_fill_40_of_100_scenarios_a_b_c_d(self):
        import types
        self._shims()
        import pending_orders
        import main
        import broker_sync

        uid = "PART_U1"
        pending_orders.set_in_memory_pending(uid, None)
        with main.bot_lock:
            main.running_bots[uid] = {"config": {"strategy": "strategy_two"}, "active_trade": None}

        stored = {}
        orig_store = main.store_broker_trade
        orig_build = broker_sync.build_active_trade_from_db_row
        def _fake_store(**kw):
            stored["qty"] = kw["executed_entry_qty"]
            stored["order_id"] = kw["broker_order_id"]
            return "DB-PART-1"
        main.store_broker_trade = _fake_store
        broker_sync.build_active_trade_from_db_row = lambda u, t: {"db_trade_id": t["id"], "trade_qty": t["remaining_qty"], "opt_sym": t["symbol"]}

        try:
            ok, row, _ = pending_orders.create_submitting_pending_order(uid, {
                "strategy_id": "strategy_two", "symbol": "NIFTY 25100 PE", "sym_id": "T1", "quantity": 100
            })
            self.assertTrue(ok)
            row = pending_orders.update_pending_order(row["id"], uid, {"order_id": "ORD-100", "order_status": "PARTIALLY_FILLED", "cancel_requested": True, "filled_quantity": 40})

            # D: Broker API unavailable -> keep unresolved & preserve 40
            om_down = types.SimpleNamespace(get_order_status=lambda u, o: None, get_broker_trades=lambda u: {"ok": False, "trades": []})
            res_d = pending_orders.reconcile_pending_order(row, order_manager_mod=om_down, main_mod=main, broker_sync_mod=broker_sync)
            self.assertFalse(res_d["resolved"])
            self.assertIsNotNone(pending_orders.get_in_memory_pending(uid))

            # C: Broker still open pending (40 filled, 60 pending) -> stays PARTIALLY_FILLED
            om_open = types.SimpleNamespace(
                get_order_status=lambda u, o: {"status": "open pending", "fillQty": 40, "pendingQty": 60, "avgPrice": 200.0},
                get_broker_trades=lambda u: {"ok": True, "trades": [{"orderId": "ORD-100", "tradeId": "TR1", "qty": 40, "price": 200.0}]},
            )
            res_c = pending_orders.reconcile_pending_order(row, order_manager_mod=om_open, main_mod=main, broker_sync_mod=broker_sync)
            self.assertFalse(res_c["resolved"])
            self.assertEqual(res_c["order_status"], "PARTIALLY_FILLED")
            self.assertEqual(stored["qty"], 40)

            # A: Cancelled remaining 60 -> terminal CANCELLED, final qty=40
            om_can = types.SimpleNamespace(
                get_order_status=lambda u, o: {"status": "cancelled", "fillQty": 40, "pendingQty": 0, "avgPrice": 200.0},
                get_broker_trades=lambda u: {"ok": True, "trades": [{"orderId": "ORD-100", "tradeId": "TR1", "qty": 40, "price": 200.0}]},
            )
            res_a = pending_orders.reconcile_pending_order(row, order_manager_mod=om_can, main_mod=main, broker_sync_mod=broker_sync)
            self.assertTrue(res_a["resolved"])
            self.assertEqual(res_a["order_status"], "CANCELLED")
            self.assertEqual(res_a["filled_quantity"], 40)

            # B: Remaining 60 fills before cancel -> 100 units reconciled, COMPLETED
            ok2, row2, _ = pending_orders.create_submitting_pending_order(uid, {
                "strategy_id": "strategy_two", "symbol": "NIFTY 25100 PE", "sym_id": "T1", "quantity": 100
            })
            self.assertTrue(ok2)
            row2 = pending_orders.update_pending_order(row2["id"], uid, {"order_id": "ORD-101", "order_status": "PARTIALLY_FILLED", "filled_quantity": 40})
            om_full = types.SimpleNamespace(
                get_order_status=lambda u, o: {"status": "complete", "fillQty": 100, "pendingQty": 0, "avgPrice": 202.0},
                get_broker_trades=lambda u: {"ok": True, "trades": [{"orderId": "ORD-101", "tradeId": "TR2", "qty": 100, "price": 202.0}]},
            )
            res_b = pending_orders.reconcile_pending_order(row2, order_manager_mod=om_full, main_mod=main, broker_sync_mod=broker_sync)
            self.assertTrue(res_b["resolved"])
            self.assertEqual(res_b["order_status"], "COMPLETED")
            self.assertEqual(res_b["filled_quantity"], 100)
            self.assertEqual(stored["qty"], 100)
        finally:
            pending_orders.set_in_memory_pending(uid, None)
            with main.bot_lock:
                main.running_bots.pop(uid, None)
            main.store_broker_trade = orig_store
            broker_sync.build_active_trade_from_db_row = orig_build

    def test_s2_fast_sync_no_overlap_and_disconnected_session_autologin(self):
        import threading
        import time
        self._shims()
        import broker_sync
        import pending_orders
        import session_manager
        import order_manager

        self.assertLessEqual(broker_sync.PENDING_SYNC_INTERVAL_SECONDS, 5.0)

        # F: No overlapping reconciliation for same pending order
        entered = threading.Event()
        release = threading.Event()
        calls = []
        om_slow = __import__("types").SimpleNamespace(
            get_order_status=lambda u, o: (entered.set(), release.wait(2.0), calls.append(o), None)[-1],
            get_broker_trades=lambda u: {"ok": False, "trades": []},
        )
        row = {"id": "LOCK-1", "user_id": "U_LOCK", "order_id": "O1", "quantity": 65, "order_status": "PENDING"}
        res_list = []
        t1 = threading.Thread(target=lambda: res_list.append(pending_orders.reconcile_pending_order(row, order_manager_mod=om_slow)))
        t1.start()
        entered.wait(timeout=1.0)
        r_skip = pending_orders.reconcile_pending_order(row, order_manager_mod=om_slow)
        self.assertTrue(r_skip.get("skipped"))
        release.set()
        t1.join(timeout=2.0)

        # G & H: Disconnected session with pending order (no OPEN broker_trades) triggers auto-login
        uid = "DISC_U1"
        pending_orders.set_in_memory_pending(uid, {
            "id": "P_DISC", "user_id": uid, "order_id": "O_DISC", "quantity": 65, "order_status": "PENDING", "symbol": "NIFTY 25100 CE"
        })
        orig_acct = session_manager.get_account_status
        orig_sess = session_manager.get_user_session
        orig_auto = session_manager.attempt_broker_auto_login
        orig_pos = order_manager.get_broker_positions
        orig_rec = pending_orders.reconcile_pending_order
        orig_sb = broker_sync.supabase
        orig_retry = broker_sync.supabase_retry
        autologin_called = []
        reconciled_called = []
        try:
            class _FakeRes:
                data = []
            class _FakeSb:
                def table(self, name): return self
                def select(self, *a): return self
                def eq(self, *a): return self
                def execute(self): return _FakeRes()
            broker_sync.supabase = _FakeSb()
            broker_sync.supabase_retry = lambda fn: fn()
            session_manager.get_account_status = lambda u, force_refresh=False: "approved"
            session_manager.get_user_session = lambda u: None
            session_manager.attempt_broker_auto_login = lambda u: (autologin_called.append(u), True)[1]
            order_manager.get_broker_positions = lambda u: {"ok": True, "positions": []}
            pending_orders.reconcile_pending_order = lambda r: (reconciled_called.append(r["id"]), {"ok": True, "resolved": False})[1]

            broker_sync.reconcile_user_trades(uid)
            self.assertEqual(autologin_called, [uid])
            self.assertEqual(reconciled_called, ["P_DISC"])
        finally:
            pending_orders.set_in_memory_pending(uid, None)
            session_manager.get_account_status = orig_acct
            session_manager.get_user_session = orig_sess
            session_manager.attempt_broker_auto_login = orig_auto
            order_manager.get_broker_positions = orig_pos
            pending_orders.reconcile_pending_order = orig_rec
            broker_sync.supabase = orig_sb
            broker_sync.supabase_retry = orig_retry

    def test_s3_startup_gate_supabase_fail_closed_and_orphan_submitting(self):
        import types
        self._shims()
        import broker_sync
        import pending_orders
        import main

        # I & J: Startup recovery incomplete or Supabase unavailable -> trading blocked
        orig_ready = broker_sync.is_startup_recovery_ready()
        orig_retry = broker_sync.supabase_retry
        try:
            broker_sync.set_startup_recovery_ready(False)
            ok_gate, msg_gate = main.acquire_client_entry_permission("GATE_U1", "strategy_two")
            self.assertFalse(ok_gate)
            self.assertIn("Startup recovery", msg_gate)

            # Supabase unavailable during startup -> ready remains False
            broker_sync.supabase_retry = lambda fn: (_ for _ in ()).throw(RuntimeError("DB down"))
            rec_out = broker_sync.recover_state_on_startup()
            self.assertFalse(rec_out["ready"])
            self.assertFalse(broker_sync.is_startup_recovery_ready())

            # K: Supabase lookup failure during entry permission -> entry denied
            broker_sync.set_startup_recovery_ready(True)
            orig_get_pend = pending_orders.get_unresolved_pending_order
            pending_orders.get_unresolved_pending_order = lambda u, raise_on_db_error=False: (_ for _ in ()).throw(
                pending_orders.PendingOrderLookupError("DB error")
            )
            try:
                ok_db, msg_db = main.acquire_client_entry_permission("DB_FAIL_U1", "strategy_two")
                self.assertFalse(ok_db)
                self.assertIn("Entry permission check failed", msg_db)
            finally:
                pending_orders.get_unresolved_pending_order = orig_get_pend
        finally:
            broker_sync.supabase_retry = orig_retry
            broker_sync.set_startup_recovery_ready(orig_ready)

        # L & M: Orphan SUBMITTING recovery after 120s grace vs ambiguous remarks
        uid = "ORPH_U1"
        old_ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=180)).isoformat()
        orph_row = {
            "id": "ORPH-1", "user_id": uid, "order_id": None, "remarks": "BOTBUY_ABC",
            "sym_id": "T1", "symbol": "NIFTY 25100 CE", "quantity": 65,
            "order_status": "SUBMITTING", "created_at": old_ts,
        }
        # M: Ambiguous remarks (2 orders) -> stays unresolved
        om_amb = types.SimpleNamespace(
            get_broker_orders=lambda u: {"ok": True, "orders": [{"orderId": "1", "symId": "T1", "remarks": "BOTBUY_ABC"}, {"orderId": "2", "symId": "T1", "remarks": "BOTBUY_ABC"}]},
            get_broker_trades=lambda u: {"ok": True, "trades": []},
            get_broker_positions=lambda u: {"ok": True, "positions": []},
        )
        r_amb = pending_orders.reconcile_pending_order(orph_row, order_manager_mod=om_amb)
        self.assertFalse(r_amb["resolved"])

        # L: Healthy broker APIs, 0 matching orders, 0 positions, >=120s -> resolved FAILED_CONFIRMED
        om_clean = types.SimpleNamespace(
            get_broker_orders=lambda u: {"ok": True, "orders": []},
            get_broker_trades=lambda u: {"ok": True, "trades": []},
            get_broker_positions=lambda u: {"ok": True, "positions": []},
        )
        r_clean = pending_orders.reconcile_pending_order(orph_row, order_manager_mod=om_clean)
        self.assertTrue(r_clean["resolved"])
        self.assertEqual(r_clean["order_status"], "FAILED_CONFIRMED")
        pending_orders.set_in_memory_pending(uid, None)


class TestZAdminOpenTradesAndSystemLogs(unittest.TestCase):
    def _ensure_shims(self):
        import types
        import sys
        if pd is None and "pandas" not in sys.modules:
            sys.modules["pandas"] = types.SimpleNamespace(DataFrame=object, DatetimeIndex=list, Timestamp=object)
        if "yfinance" not in sys.modules:
            try:
                import yfinance  # noqa: F401
            except Exception:
                sys.modules["yfinance"] = types.SimpleNamespace(download=lambda *a, **k: None)

    def test_admin_dashboard_exposes_open_trades_with_pending_orders_ok(self):
        import types
        from unittest import mock
        self._ensure_shims()
        import app as app_mod
        import pending_orders

        fake_tables = {
            "users": [{"user_id": "CL1", "name": "Client One", "phone": "999", "status": "approved", "bot_running": True, "created_at": "2026-12-31T04:00:00Z"}],
            "broker_configs": [{"user_id": "CL1", "updated_at": "2026-12-31T04:00:00Z"}],
            "broker_sessions": [{"user_id": "CL1", "client_id": "C1", "is_active": True, "token_created_at": "2026-12-31T04:00:00Z"}],
            "user_bot_configs": [{"user_id": "CL1", "strategy_name": "strategy_two", "index_name": "NIFTY", "mode": "1:2", "trading_mode": "BUYER", "updated_at": "2026-12-31T04:00:00Z"}],
            "broker_trades": [{
                "id": 77,
                "bot_trade_uuid": "UUID-77",
                "user_id": "CL1",
                "symbol": "NIFTY 25000 PE",
                "option_type": "PE",
                "strategy_name": "strategy_two",
                "index_name": "NIFTY",
                "trading_mode": "BUYER",
                "entry_order_side": "BUY",
                "executed_price": 200.0,
                "entry_filled_qty": 65,
                "remaining_bot_qty": 65,
                "index_entry_price": 25050.0,
                "index_sl": 25070.0,
                "index_target": 25010.0,
                "status": "OPEN",
                "entry_order_id": "OID-77",
                "created_at": "2026-12-31T04:30:00Z",
            }],
        }

        class _FakeQuery:
            def __init__(self, tbl):
                self._tbl = tbl
            def select(self, *a, **kw): return self
            def order(self, *a, **kw): return self
            def eq(self, *a, **kw): return self
            def execute(self):
                return types.SimpleNamespace(data=fake_tables.get(self._tbl, []))

        import supabase_client
        fake_sb = types.SimpleNamespace(table=lambda name: _FakeQuery(name))
        with mock.patch.object(app_mod, "validate_app_session", return_value="admin:root"), \
             mock.patch.object(app_mod, "supabase", fake_sb), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(app_mod, "get_user_trading_mode", return_value="BUYER"), \
             mock.patch.object(app_mod, "is_account_approved", return_value=False), \
             mock.patch.object(pending_orders, "get_unresolved_pending_order", return_value=None):
            res = app_mod.admin_dashboard(admin_token="adm-tok")

        self.assertIn("users", res)
        self.assertEqual(len(res["users"]), 1)
        u = res["users"][0]
        self.assertTrue(u["has_open_position"])
        self.assertEqual(u["open_positions_count"], 1)
        self.assertEqual(len(u["open_trades"]), 1)
        self.assertEqual(u["open_trades"][0]["trade_id"], 77)
        self.assertEqual(u["open_trades"][0]["symbol"], "NIFTY 25000 PE")
        self.assertEqual(u["open_trades"][0]["remaining_qty"], 65)
        self.assertEqual(u["open_trades"][0]["trade_status"], "OPEN")

    def test_admin_logs_auth_and_filtering_and_redaction(self):
        from unittest import mock
        self._ensure_shims()
        import main
        import app as app_mod

        main.add_log("CL_LOG", "[STRATEGY_2][CANDLE_EVALUATION] Candle range 30.00 exceeds 25.00", level="REJECTED", category="STRATEGY_2", strategy="strategy_two")
        main.add_log("CL_LOG", "api_key=SECRET_KEY_123")

        with mock.patch.object(app_mod, "validate_app_session", return_value="CL_LOG"):
            unauth = app_mod.admin_get_logs(admin_token="client-tok")
        self.assertEqual(unauth.status_code, 401)

        with mock.patch.object(app_mod, "validate_app_session", return_value="admin:root"):
            ok = app_mod.admin_get_logs(admin_token="adm-tok", category="STRATEGY_2", search="exceeds 25.00")
            all_res = app_mod.admin_get_logs(admin_token="adm-tok", user_id="CL_LOG")
        self.assertEqual(ok["status"], "success")
        self.assertTrue(any("exceeds 25.00" in x["message"] for x in ok["logs"]))
        self.assertFalse(any("SECRET_KEY_123" in x["message"] for x in all_res["logs"]))

    def test_strategy_three_logs_pattern_rejection_and_breakout_wait(self):
        logs = []
        st = strategy_three.make_empty_state()
        st["first_high"] = 25100.0
        st["first_low"] = 25050.0
        st["direction"] = 1
        st["direction_label"] = "BULLISH"
        st["direction_bar_ts"] = datetime.datetime(2026, 12, 31, 10, 0)
        st["last_direction_ts"] = datetime.datetime(2026, 12, 31, 10, 0)
        st["trade_date"] = datetime.date(2026, 12, 31)

        df = _MiniDataFrame([
            {"timestamp_ist": datetime.datetime(2026, 12, 31, 9, 15), "open": 25060.0, "high": 25100.0, "low": 25050.0, "close": 25090.0},
            {"timestamp_ist": datetime.datetime(2026, 12, 31, 10, 0), "open": 25105.0, "high": 25120.0, "low": 25102.0, "close": 25115.0},
            {"timestamp_ist": datetime.datetime(2026, 12, 31, 10, 5), "open": 25115.0, "high": 25118.0, "low": 25105.0, "close": 25110.0},
        ])
        strategy_three.process_completed_candles("NIFTY", st, df, now_ist=datetime.datetime(2026, 12, 31, 10, 10), log_fn=logs.append)
        self.assertTrue(any("[STRATEGY_3][PATTERN_REJECTED]" in m for m in logs))

    def _make_fake_sb_for_trades(self, trade_rows: list[dict], user_id: str = "BHAR886198"):
        import types
        tables = {
            "users": [{"user_id": user_id, "name": "Bharath", "phone": "999", "status": "approved", "bot_running": False, "created_at": "2027-01-01T04:00:00Z"}],
            "broker_configs": [{"user_id": user_id, "updated_at": "2027-01-01T04:00:00Z"}],
            "broker_sessions": [{"user_id": user_id, "client_id": "C1", "is_active": True, "token_created_at": "2027-01-01T04:00:00Z"}],
            "user_bot_configs": [{"user_id": user_id, "strategy_name": "strategy_three", "index_name": "NIFTY", "mode": "1:2", "trading_mode": "BUYER", "updated_at": "2027-01-01T04:00:00Z"}],
            "broker_trades": trade_rows,
        }

        class _Q:
            def __init__(self, tbl):
                self._tbl = tbl
                self._filters = []
            def select(self, *a, **kw): return self
            def order(self, *a, **kw): return self
            def limit(self, *a, **kw): return self
            def range(self, *a, **kw): return self
            def eq(self, col, val):
                self._filters.append((col, val))
                return self
            def execute(self):
                rows = list(tables.get(self._tbl, []))
                for col, val in self._filters:
                    rows = [r for r in rows if str(r.get(col)) == str(val)]
                return types.SimpleNamespace(data=rows)

        return types.SimpleNamespace(table=lambda name: _Q(name))

    def test_1_to_3_open_partial_closed_consistency(self):
        from unittest import mock
        self._ensure_shims()
        import app as app_mod
        import supabase_client
        import pending_orders

        base_row = {
            "id": "b2a7a82d-22f5-4867-8993-29456d8fdb95",
            "bot_trade_uuid": "05f3135c-d813-4f3e-ba73-eb56c4a2d20b",
            "user_id": "BHAR886198",
            "symbol": "NIFTY 05JAN 25100 CE",
            "sym_id": "SYM25100CE",
            "option_type": "CE",
            "strategy_name": "strategy_three",
            "index_name": "NIFTY",
            "trading_mode": "BUYER",
            "entry_order_side": "BUY",
            "executed_price": 251.45,
            "entry_requested_qty": 65,
            "entry_filled_qty": 65,
            "executed_entry_qty": 65,
            "exit_filled_qty": 0,
            "remaining_bot_qty": 65,
            "remaining_qty": 65,
            "status": "OPEN",
            "reconciliation_status": "VERIFIED",
            "entry_order_id": "27010100004602",
            "exit_order_id": None,
            "created_at": "2027-01-01T04:41:05Z",
        }

        # TEST 1: 65 filled, 0 exited, 65 remaining, OPEN
        sb1 = self._make_fake_sb_for_trades([dict(base_row)])
        with mock.patch.object(app_mod, "validate_app_session", return_value="admin:root"), \
             mock.patch.object(app_mod, "supabase", sb1), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(app_mod, "get_user_trading_mode", return_value="BUYER"), \
             mock.patch.object(app_mod, "is_account_approved", return_value=False), \
             mock.patch.object(pending_orders, "get_unresolved_pending_order", return_value=None):
            dash1 = app_mod.admin_dashboard(admin_token="adm-tok")
            bt1 = app_mod.admin_broker_trades(admin_token="adm-tok", user_id="BHAR886198")
        self.assertEqual(dash1["users"][0]["open_positions_count"], 1)
        self.assertEqual(dash1["users"][0]["open_trades"][0]["remaining_qty"], 65)
        self.assertEqual(bt1["trades"][0]["status"], "OPEN")
        self.assertEqual(bt1["trades"][0]["remaining_bot_qty"], 65)

        # TEST 2: 65 filled, 25 exited, 40 remaining, OPEN
        part_row = dict(base_row, exit_filled_qty=25, executed_exit_qty=25, remaining_bot_qty=40, remaining_qty=40)
        sb2 = self._make_fake_sb_for_trades([part_row])
        with mock.patch.object(app_mod, "validate_app_session", return_value="admin:root"), \
             mock.patch.object(app_mod, "supabase", sb2), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(app_mod, "get_user_trading_mode", return_value="BUYER"), \
             mock.patch.object(app_mod, "is_account_approved", return_value=False), \
             mock.patch.object(pending_orders, "get_unresolved_pending_order", return_value=None):
            dash2 = app_mod.admin_dashboard(admin_token="adm-tok")
            bt2 = app_mod.admin_broker_trades(admin_token="adm-tok", user_id="BHAR886198")
        self.assertEqual(dash2["users"][0]["open_trades"][0]["remaining_qty"], 40)
        self.assertEqual(dash2["users"][0]["open_trades"][0]["trade_status"], "PARTIALLY EXITED")
        self.assertEqual(bt2["trades"][0]["remaining_bot_qty"], 40)

        # TEST 3: 65 filled, 65 exited, 0 remaining, CLOSED
        closed_row = dict(base_row, exit_filled_qty=65, executed_exit_qty=65, remaining_bot_qty=0, remaining_qty=0, status="CLOSED", reconciliation_status="CLOSED")
        sb3 = self._make_fake_sb_for_trades([closed_row])
        with mock.patch.object(app_mod, "validate_app_session", return_value="admin:root"), \
             mock.patch.object(app_mod, "supabase", sb3), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(app_mod, "get_user_trading_mode", return_value="BUYER"), \
             mock.patch.object(app_mod, "is_account_approved", return_value=False), \
             mock.patch.object(pending_orders, "get_unresolved_pending_order", return_value=None):
            dash3 = app_mod.admin_dashboard(admin_token="adm-tok")
            bt3 = app_mod.admin_broker_trades(admin_token="adm-tok", user_id="BHAR886198")
        self.assertFalse(dash3["users"][0]["has_open_position"])
        self.assertEqual(dash3["users"][0]["open_trades"], [])
        self.assertEqual(len(bt3["trades"]), 1)
        self.assertEqual(bt3["trades"][0]["status"], "CLOSED")

    def test_4_5_6_admin_exit_pending_cross_client_and_no_memory_pos(self):
        from unittest import mock
        self._ensure_shims()
        import main
        import order_manager
        import broker_sync
        import supabase_client

        row_bhar = {
            "id": "b2a7a82d-22f5-4867-8993-29456d8fdb95",
            "bot_trade_uuid": "05f3135c-d813-4f3e-ba73-eb56c4a2d20b",
            "user_id": "BHAR886198",
            "symbol": "NIFTY 05JAN 25100 CE",
            "sym_id": "SYM25100CE",
            "option_type": "CE",
            "strategy_name": "strategy_three",
            "index_name": "NIFTY",
            "trading_mode": "BUYER",
            "entry_order_side": "BUY",
            "executed_price": 251.45,
            "entry_requested_qty": 65,
            "entry_filled_qty": 65,
            "executed_entry_qty": 65,
            "exit_filled_qty": 0,
            "remaining_bot_qty": 65,
            "remaining_qty": 65,
            "status": "OPEN",
            "reconciliation_status": "VERIFIED",
            "entry_order_id": "27010100004602",
            "exit_order_id": None,
        }

        # TEST 5: Manipulated trade UUID belonging to another client must be rejected with 0 broker orders
        sb_cross = self._make_fake_sb_for_trades([row_bhar], user_id="OTHER_USER")
        placed_orders = []
        with mock.patch.object(supabase_client, "supabase", sb_cross), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(order_manager, "place_sell_order", side_effect=lambda *a, **k: placed_orders.append(a)):
            res_cross = main.admin_exit_user_trade("OTHER_USER", trade_id="05f3135c-d813-4f3e-ba73-eb56c4a2d20b")
        self.assertFalse(res_cross["ok"])
        self.assertIn("Unauthorized", res_cross["error"])
        self.assertEqual(placed_orders, [])

        # TEST 4: Broker exit acknowledged (open pending, filled_qty=0) -> NOT CLOSED, duplicate blocked
        sb_pend = self._make_fake_sb_for_trades([dict(row_bhar)], user_id="BHAR886198")
        with mock.patch.object(supabase_client, "supabase", sb_pend), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(supabase_client, "safe_write_row", return_value=None), \
             mock.patch.object(order_manager, "get_broker_positions", return_value={"ok": True, "positions": [{"tsym": "NIFTY 05JAN 25100 CE", "symId": "SYM25100CE", "netQty": 65}]}), \
             mock.patch.object(order_manager, "place_sell_order", return_value={"success": True, "order_id": "EXIT-ACK-1"}), \
             mock.patch.object(order_manager, "wait_and_get_order_execution", return_value={"status": "open pending", "filled_qty": 0, "is_partial": False, "is_rejected": False, "avg_price": None, "trade_ids": []}), \
             mock.patch.object(broker_sync, "register_bot_exit_order", return_value=None), \
             mock.patch.object(main, "record_bot_exit_order_on_trade", return_value=None):
            res_pend = main.admin_exit_user_trade("BHAR886198", trade_id="05f3135c-d813-4f3e-ba73-eb56c4a2d20b")
        self.assertFalse(res_pend["ok"])
        self.assertTrue(res_pend.get("pending_exit"))
        self.assertEqual(res_pend.get("status"), "OPEN")

        # Subsequent duplicate exit when DB shows EXITING + exit_order_id must block
        exiting_row = dict(row_bhar, reconciliation_status="EXITING", exit_order_id="EXIT-ACK-1")
        sb_dup = self._make_fake_sb_for_trades([exiting_row], user_id="BHAR886198")
        dup_orders = []
        with mock.patch.object(supabase_client, "supabase", sb_dup), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(order_manager, "get_order_status", return_value={"status": "open pending"}), \
             mock.patch.object(broker_sync, "reconcile_user_trades", return_value=None), \
             mock.patch.object(order_manager, "place_sell_order", side_effect=lambda *a, **k: dup_orders.append(a)):
            res_dup = main.admin_exit_user_trade("BHAR886198", trade_id="05f3135c-d813-4f3e-ba73-eb56c4a2d20b")
        self.assertFalse(res_dup["ok"])
        self.assertTrue(res_dup.get("pending_exit"))
        self.assertEqual(dup_orders, [])

        # TEST 6: No in-memory active_trade (bot stopped), admin exit via bot_trade_uuid succeeds with confirmed fill
        with main.bot_lock:
            main.running_bots.pop("BHAR886198", None)
        sb_ok = self._make_fake_sb_for_trades([dict(row_bhar)], user_id="BHAR886198")
        sell_calls = []
        with mock.patch.object(supabase_client, "supabase", sb_ok), \
             mock.patch.object(supabase_client, "supabase_retry", side_effect=lambda fn: fn()), \
             mock.patch.object(order_manager, "get_broker_positions", return_value={"ok": True, "positions": [{"tsym": "NIFTY 05JAN 25100 CE", "symId": "SYM25100CE", "netQty": 65}]}), \
             mock.patch.object(order_manager, "place_sell_order", side_effect=lambda u, t, s, q: sell_calls.append((u, s, q)) or {"success": True, "order_id": "EXIT-OK-1"}), \
             mock.patch.object(order_manager, "wait_and_get_order_execution", return_value={"status": "complete", "filled_qty": 65, "is_partial": False, "is_rejected": False, "avg_price": 260.0, "trade_ids": ["T1"]}), \
             mock.patch.object(broker_sync, "register_bot_exit_order", return_value=None), \
             mock.patch.object(main, "record_bot_exit_order_on_trade", return_value=None), \
             mock.patch.object(main, "close_broker_trade", return_value=None), \
             mock.patch.object(broker_sync, "reconcile_user_trades", return_value=None):
            res_ok = main.admin_exit_user_trade("BHAR886198", trade_id="05f3135c-d813-4f3e-ba73-eb56c4a2d20b")
        self.assertTrue(res_ok["ok"])
        self.assertEqual(sell_calls, [("BHAR886198", "NIFTY 05JAN 25100 CE", 65)])


if __name__ == "__main__":
    unittest.main()
