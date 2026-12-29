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
        self.assertTrue(any("Setup Ignored" in m for m in logs))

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
        self.assertTrue(any("Setup Ignored" in m for m in logs))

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


if __name__ == "__main__":
    unittest.main()
