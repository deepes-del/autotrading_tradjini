"""
data_fetcher.py  –  Market data via Tradejini (CubePlus) v2 API & yfinance.

Verified Endpoint:
    Candle Data : GET /v2/api/mkt-data/chart/interval-data
    LTP         : Derived from latest candle close (no dedicated REST LTP endpoint)

Auth header:
    Authorization: Bearer <API_KEY>:<access_token>

broker_ctx = {"access_token": str, "client_id": str}
"""

import requests
from requests.adapters import HTTPAdapter
import pandas as pd
import datetime
import logging
import pytz
import time
import yfinance as yf
import config
import threading
import strategy_three
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError

MARKET_DATA_HEALTH = {
    "NIFTY": {
        "last_success_ts": 0.0,
        "last_ltp_ts": 0.0,
        "last_candle_ts": None,
        "consecutive_failures": 0,
        "last_error": None,
        "source": "none",
        "freshness_status": "UNAVAILABLE",
        "last_duration_ms": 0.0,
        "backoff_until": 0.0,
        "candle_last_success_ts": 0.0,
        "candle_consecutive_failures": 0,
        "candle_last_error": None,
    },
    "BANKNIFTY": {
        "last_success_ts": 0.0,
        "last_ltp_ts": 0.0,
        "last_candle_ts": None,
        "consecutive_failures": 0,
        "last_error": None,
        "source": "none",
        "freshness_status": "UNAVAILABLE",
        "last_duration_ms": 0.0,
        "backoff_until": 0.0,
        "candle_last_success_ts": 0.0,
        "candle_consecutive_failures": 0,
        "candle_last_error": None,
    },
    "engine_heartbeat": 0.0,
    "index_ltp_engine_heartbeat": 0.0,
    "option_engine_heartbeat": 0.0,
}

OPTION_SELECT_STATUS: dict[str, dict] = {}

INDEX_LTP_POLL_INTERVAL = 1.0
TRUSTED_LIVE_LTP_SOURCES = {"tradejini_broker"}

_http_tls = threading.local()


def _get_http_session() -> requests.Session:
    """Return a thread-local persistent requests.Session with connection pooling."""
    sess = getattr(_http_tls, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _http_tls.session = sess
    return sess

BASE_URL = "https://api.tradejini.com/v2"

INTERVAL_MAP = {
    "FIVE_MINUTE": "5",
    "ONE_MINUTE":  "1",
    "15_MINUTE":   "15",
    "ONE_HOUR":    "60",
    "ONE_DAY":     "1D",
}

DISALLOWED_LEGACY_INDEX_TOKENS = {"99926000", "99926009"}

INDEX_MAP = {
    "NIFTY":     {"yf": "^NSEI",    "sym_id": None, "exchange": "NSE", "segment": "INDICES", "trad_symbol": "Nifty 50"},
    "BANKNIFTY": {"yf": "^NSEBANK", "sym_id": None, "exchange": "NSE", "segment": "INDICES", "trad_symbol": "Nifty Bank"},
}

INDEX_YF_MAP = {
    "^NSEI": "^NSEI",
    "^NSEBANK": "^NSEBANK",
}


def get_resolved_index_sym_id(index_name: str) -> str | None:
    """Return the dynamically resolved Tradejini `symId` for NIFTY/BANKNIFTY, never legacy Angel One tokens."""
    idx = (index_name or "").upper().strip()
    with market_cache_lock:
        entry = INDEX_MAP.get(idx) or {}
        sid = entry.get("sym_id") or entry.get("token")
    if not sid or str(sid).strip() in DISALLOWED_LEGACY_INDEX_TOKENS:
        return None
    return str(sid).strip()


def update_index_mapping(resolved: dict[str, dict]) -> None:
    """Update Tradejini index `sym_id` and metadata while preserving Yahoo Finance tickers."""
    if not isinstance(resolved, dict):
        return
    with market_cache_lock:
        for idx_name, info in resolved.items():
            idx = str(idx_name or "").upper().strip()
            if idx not in INDEX_MAP or not isinstance(info, dict):
                continue
            sid = str(info.get("sym_id") or "").strip()
            if not sid or sid in DISALLOWED_LEGACY_INDEX_TOKENS:
                continue
            yf_ticker = INDEX_MAP[idx]["yf"]
            INDEX_MAP[idx]["sym_id"] = sid
            if info.get("exchange"):
                INDEX_MAP[idx]["exchange"] = str(info["exchange"]).upper().strip()
            if info.get("segment"):
                INDEX_MAP[idx]["segment"] = str(info["segment"]).strip()
            if info.get("trad_symbol"):
                INDEX_MAP[idx]["trad_symbol"] = str(info["trad_symbol"]).strip()
            INDEX_YF_MAP[sid] = yf_ticker


def invalidate_index_mapping(index_name: str, reason: str = "") -> None:
    """Clear an invalid Tradejini `sym_id` for `index_name` and mark the feed UNAVAILABLE."""
    idx = (index_name or "").upper().strip()
    with market_cache_lock:
        if idx in INDEX_MAP:
            old_sid = INDEX_MAP[idx].get("sym_id")
            if old_sid and old_sid in INDEX_YF_MAP:
                INDEX_YF_MAP.pop(old_sid, None)
            INDEX_MAP[idx]["sym_id"] = None
        MARKET_LTP_CACHE[idx] = None
        MARKET_BAR_CACHE[idx] = None
        if idx in MARKET_DATA_HEALTH:
            MARKET_DATA_HEALTH[idx]["freshness_status"] = "UNAVAILABLE"
            MARKET_DATA_HEALTH[idx]["last_ltp_ts"] = 0.0
            if reason:
                MARKET_DATA_HEALTH[idx]["last_error"] = reason

# Simple cache dictionary to avoid redundant yfinance calls within the same cycle
_yf_cache = {}

# Last known-good yfinance DataFrames keyed by ticker – used as fallback
_yf_last_valid: dict = {}

# Centralized caches for Market Data Engine
MARKET_DATA_CACHE = {
    "NIFTY": None,
    "BANKNIFTY": None,
    "updated_at": None
}

MARKET_LTP_CACHE = {
    "NIFTY": None,
    "BANKNIFTY": None
}

MARKET_BAR_CACHE = {
    "NIFTY": None,
    "BANKNIFTY": None,
}

SHARED_SETUPS = {
    "NIFTY": {
        "strategy_one": None,
        "strategy_two": None,
        "strategy_three": None
    },
    "BANKNIFTY": {
        "strategy_one": None,
        "strategy_two": None,
        "strategy_three": None
    }
}

SHARED_SIGNALS = {
    "NIFTY": {
        "strategy_one": None,
        "strategy_two": None,
        "strategy_three": None
    },
    "BANKNIFTY": {
        "strategy_one": None,
        "strategy_two": None,
        "strategy_three": None
    }
}

STRATEGY_THREE_STATE = {
    "NIFTY": strategy_three.make_empty_state(),
    "BANKNIFTY": strategy_three.make_empty_state(),
}

market_cache_lock = threading.RLock()
_index_ltp_fetch_locks = {
    "NIFTY": threading.Lock(),
    "BANKNIFTY": threading.Lock(),
}
_engine_started = False
_engine_lock = threading.Lock()

# Event-driven signal wake-up (per-index monotonic sequence + Condition)
_signal_cond = threading.Condition()
_SIGNAL_SEQ = {"NIFTY": 0, "BANKNIFTY": 0}


def get_signal_seq(index_name: str) -> int:
    idx = (index_name or "NIFTY").upper()
    with _signal_cond:
        return int(_SIGNAL_SEQ.get(idx, 0))


def notify_signal_event(index_name: str) -> int:
    idx = (index_name or "NIFTY").upper()
    with _signal_cond:
        _SIGNAL_SEQ[idx] = int(_SIGNAL_SEQ.get(idx, 0)) + 1
        seq = _SIGNAL_SEQ[idx]
        _signal_cond.notify_all()
        return seq


def wait_for_signal_event(index_name: str, last_seen_seq: int, timeout: float = 1.0) -> int:
    """Block until a new signal is published for `index_name` or `timeout` elapses."""
    idx = (index_name or "NIFTY").upper()
    with _signal_cond:
        cur = int(_SIGNAL_SEQ.get(idx, 0))
        if cur == last_seen_seq:
            _signal_cond.wait(timeout=max(0.05, float(timeout)))
            cur = int(_SIGNAL_SEQ.get(idx, 0))
        return cur


_last_prewarm_ts = {"NIFTY": 0.0, "BANKNIFTY": 0.0}
_prewarm_lock = threading.Lock()


def prewarm_option_chain_for_setup(index_name: str, spot_price: float | None, option_types=("CE", "PE")) -> None:
    """
    When a Strategy 2 or Strategy 3 setup becomes active, register the nearest strikes
    around spot in ACTIVE_OPTION_TOKENS so the background option engine keeps OPTION_LTP_CACHE warm.
    """
    if spot_price is None or float(spot_price) <= 0:
        return
    idx = (index_name or "NIFTY").upper().strip()
    now = time.time()
    with _prewarm_lock:
        if now - _last_prewarm_ts.get(idx, 0.0) < 2.0:
            return
        _last_prewarm_ts[idx] = now

    try:
        import order_manager
        owner_uid = order_manager._get_any_active_user_id()
        if not owner_uid:
            return
        today_ist = config.now_ist().date()
        candidates = []
        with order_manager.instrument_map_lock:
            for key, entry in order_manager.instrument_map.items():
                parts = key.split("_")
                if len(parts) != 3 or parts[0] != idx or parts[2] not in option_types:
                    continue
                try:
                    strike_val = int(parts[1])
                except ValueError:
                    continue
                exp_date = order_manager._parse_expiry_date(entry.get("expiry"))
                if exp_date is None or exp_date < today_ist:
                    continue
                candidates.append((exp_date, abs(strike_val - float(spot_price)), entry))
        if not candidates:
            return
        nearest_exp = min(c[0] for c in candidates)
        near_strikes = [c for c in candidates if c[0] == nearest_exp]
        near_strikes.sort(key=lambda c: c[1])
        with option_cache_lock:
            for _, _, entry in near_strikes[:16]:
                tok = str(entry.get("token") or "").strip()
                sym = str(entry.get("symbol") or "").strip()
                if not tok or not sym:
                    continue
                existing = ACTIVE_OPTION_TOKENS.get(tok)
                if existing:
                    existing["last_requested"] = now
                    users = existing.setdefault("user_ids", [])
                    if owner_uid not in users:
                        users.append(owner_uid)
                else:
                    ACTIVE_OPTION_TOKENS[tok] = {
                        "symbol": sym,
                        "user_id": owner_uid,
                        "user_ids": [owner_uid],
                        "last_requested": now,
                    }
    except Exception:
        pass

# Centralized Option LTP Cache and Active Set
OPTION_LTP_CACHE = {}         # token -> {"price": float, "updated_at": float}
ACTIVE_OPTION_TOKENS = {}     # token -> {"symbol": str, "last_requested": float}
option_cache_lock = threading.Lock()

OPTION_CANDLE_CACHE = {}      # token -> {"index_candle_ts": datetime, "df": DataFrame}
option_candle_cache_lock = threading.Lock()


def get_cached_option_candles(user_id: str, token: str, index_latest_ts) -> pd.DataFrame:
    with option_candle_cache_lock:
        cached = OPTION_CANDLE_CACHE.get(token)
        if cached is not None and cached.get("index_candle_ts") == index_latest_ts:
            return cached["df"]
    
    df = fetch_option_candles(user_id, token)
    if df is not None and not df.empty:
        with option_candle_cache_lock:
            OPTION_CANDLE_CACHE[token] = {
                "index_candle_ts": index_latest_ts,
                "df": df
            }
    return df


def reset_strategy_three_state(index_name: str, opt_type: str = None):
    """
    Clear any pending Strategy 3 breakout setup for `index_name` while preserving
    the daily 9:15 reference candle and 10:00 direction confirmation.
    """
    with market_cache_lock:
        if index_name in STRATEGY_THREE_STATE:
            STRATEGY_THREE_STATE[index_name]["active_setup"] = None



def get_live_index_ltp_snapshot(index_name: str) -> dict:
    """Return a thread-safe snapshot of the latest live index LTP and metadata."""
    idx = (index_name or "NIFTY").upper().strip()
    now_ts = time.time()
    with market_cache_lock:
        ltp = MARKET_LTP_CACHE.get(idx)
        h = dict(MARKET_DATA_HEALTH.get(idx, {}))
    ltp_ts = float(h.get("last_ltp_ts") or 0.0)
    age_ms = round((now_ts - ltp_ts) * 1000.0, 1) if ltp_ts > 0 else None
    return {
        "index": idx,
        "ltp": float(ltp) if ltp is not None else None,
        "received_ts": ltp_ts,
        "last_success_ts": float(h.get("last_success_ts") or 0.0),
        "age_ms": age_ms,
        "source": str(h.get("source") or "none"),
        "consecutive_failures": int(h.get("consecutive_failures") or 0),
        "freshness_status": str(h.get("freshness_status") or "UNAVAILABLE"),
        "last_error": h.get("last_error"),
        "last_duration_ms": float(h.get("last_duration_ms") or 0.0),
    }


def is_market_data_fresh(index_name: str, max_ltp_age: float | None = None) -> tuple[bool, str]:
    """
    Verify that market data and LTP for `index_name` are populated, trusted, and recently updated.
    Returns (is_fresh, reason).
    """
    idx = (index_name or "NIFTY").upper()
    limit_sec = float(max_ltp_age if max_ltp_age is not None else getattr(config, "LIVE_LTP_MAX_AGE_SECONDS", 5.0))
    now_ts = time.time()
    with market_cache_lock:
        df = MARKET_DATA_CACHE.get(idx)
        ltp = MARKET_LTP_CACHE.get(idx)
        health = dict(MARKET_DATA_HEALTH.get(idx, {}))

    if df is None or (hasattr(df, "empty") and df.empty):
        return False, f"{idx} candle cache is empty"
    if ltp is None or float(ltp) <= 0:
        return False, f"{idx} live LTP is unavailable"
    if int(health.get("consecutive_failures") or 0) >= 3 or str(health.get("freshness_status") or "") == "STALE":
        return False, f"{idx} live LTP is STALE ({health.get('last_error') or 'broker failures'})"

    last_ltp_ts = float(health.get("last_ltp_ts") or 0.0)
    last_success_ts = float(health.get("last_success_ts") or 0.0)
    if last_ltp_ts <= 0 or last_success_ts <= 0:
        return False, f"{idx} has no verified market data timestamp"

    age = now_ts - last_ltp_ts
    if age > limit_sec:
        return False, f"{idx} market data is stale ({age:.1f}s old > {limit_sec:.1f}s limit)"

    return True, "fresh"


def get_market_data_health() -> dict:
    """Return a thread-safe snapshot of market-data engine health."""
    now_ts = time.time()
    limit_sec = float(getattr(config, "LIVE_LTP_MAX_AGE_SECONDS", 5.0))
    with market_cache_lock:
        snapshot = {
            "engine_heartbeat_age": round(now_ts - MARKET_DATA_HEALTH["engine_heartbeat"], 2)
            if MARKET_DATA_HEALTH["engine_heartbeat"] else None,
            "index_ltp_engine_heartbeat_age": round(now_ts - MARKET_DATA_HEALTH["index_ltp_engine_heartbeat"], 2)
            if MARKET_DATA_HEALTH["index_ltp_engine_heartbeat"] else None,
            "option_engine_heartbeat_age": round(now_ts - MARKET_DATA_HEALTH["option_engine_heartbeat"], 2)
            if MARKET_DATA_HEALTH["option_engine_heartbeat"] else None,
            "updated_at": MARKET_DATA_CACHE["updated_at"].isoformat() if MARKET_DATA_CACHE.get("updated_at") else None,
        }
        for idx in ("NIFTY", "BANKNIFTY"):
            h = MARKET_DATA_HEALTH[idx]
            ltp_val = MARKET_LTP_CACHE.get(idx)
            fresh, reason = False, "uninitialized"
            status_label = "UNAVAILABLE"
            if h["last_ltp_ts"] > 0 and ltp_val is not None:
                age = now_ts - h["last_ltp_ts"]
                if int(h.get("consecutive_failures") or 0) >= 3 or age > limit_sec:
                    fresh = False
                    status_label = "STALE"
                    reason = f"stale ({age:.1f}s)"
                else:
                    fresh = True
                    status_label = "LIVE"
                    reason = "fresh"
            elif int(h.get("consecutive_failures") or 0) >= 3:
                status_label = "STALE"
                reason = str(h.get("last_error") or "broker LTP failed")
            snapshot[idx] = {
                "ltp": float(ltp_val) if ltp_val is not None else None,
                "status": status_label,
                "fresh": fresh,
                "reason": reason,
                "source": h.get("source") or "none",
                "last_ltp_ts": float(h.get("last_ltp_ts") or 0.0),
                "consecutive_failures": h["consecutive_failures"],
                "last_error": h["last_error"],
                "last_duration_ms": h.get("last_duration_ms", 0.0),
                "last_success_age": round(now_ts - h["last_success_ts"], 2) if h["last_success_ts"] else None,
                "candle_last_success_age": round(now_ts - h["candle_last_success_ts"], 2) if h.get("candle_last_success_ts") else None,
                "candle_consecutive_failures": int(h.get("candle_consecutive_failures") or 0),
                "candle_last_error": h.get("candle_last_error"),
            }
        return snapshot


def start_market_data_engine():
    global _engine_started
    with _engine_lock:
        if not _engine_started:
            import session_manager
            import order_manager
            # Resolve Tradejini INDICES symIds before starting the 2s Index LTP loop (non-fatal if unavailable)
            try:
                order_manager.resolve_index_instruments(force=False)
            except Exception as idx_err:
                logging.warning(f"[MARKET ENGINE] Initial index symId resolution failed (will retry): {idx_err}")
            # Start Market data loop (5m candles + EMA)
            t1 = threading.Thread(target=_market_data_engine_loop, daemon=True, name="market-data-engine")
            t1.start()
            # Start Dedicated 2-second Index LTP & Intrabar High/Low loop (independent of yfinance)
            t_idx = threading.Thread(target=_index_ltp_engine_loop, daemon=True, name="index-ltp-engine")
            t_idx.start()
            # Start Option LTP polling loop
            t2 = threading.Thread(target=_option_ltp_engine_loop, daemon=True, name="option-ltp-engine")
            t2.start()
            # Start Central User Status Sync loop
            session_manager.start_user_status_sync_loop()

            _engine_started = True
            logging.info("[MARKET ENGINE] Central Market Data, Option, and User Status Engines started.")


def _select_token_owner_user_id(owner_user_ids: list[str]) -> str | None:
    """
    Pick an approved user with an active broker session strictly from the users
    who requested this option token — never borrowing an unrelated user's session.
    """
    import session_manager
    for uid in owner_user_ids:
        if not uid:
            continue
        if session_manager.is_account_approved(uid) and session_manager.get_user_session(uid) is not None:
            return uid
    return None


def _poll_active_option_tokens_once() -> None:
    MARKET_DATA_HEALTH["option_engine_heartbeat"] = time.time()
    now = time.time()
    active_tokens = []
    with option_cache_lock:
        for tok, info in list(ACTIVE_OPTION_TOKENS.items()):
            if now - info["last_requested"] < 10:
                owners = list(info.get("user_ids") or [])
                if not owners and info.get("user_id"):
                    owners = [info["user_id"]]
                active_tokens.append((tok, info["symbol"], owners))
            else:
                ACTIVE_OPTION_TOKENS.pop(tok, None)

    for tok, sym, owners in active_tokens:
        owner_uid = _select_token_owner_user_id(owners)
        if not owner_uid:
            logging.warning(f"[OPTION ENGINE] No active approved owner session for token {tok} ({sym}) — skipping poll.")
            continue
        try:
            ltp = _fetch_option_ltp_raw(owner_uid, tok, sym)
            if ltp is not None:
                with option_cache_lock:
                    OPTION_LTP_CACHE[tok] = {
                        "price": float(ltp),
                        "updated_at": time.time(),
                    }
        except Exception as e:
            logging.error(f"[OPTION ENGINE] Error fetching LTP for token {tok} (user={owner_uid}): {e}")


def _option_ltp_engine_loop():
    logging.info("[OPTION ENGINE] Central Option LTP Engine loop started.")
    while True:
        try:
            _poll_active_option_tokens_once()
        except Exception as err:
            logging.error(f"[OPTION ENGINE] Error in loop: {err}", exc_info=True)
        time.sleep(1)


from contextlib import contextmanager

_option_scan_tls = threading.local()


@contextmanager
def _fast_option_scan():
    """Temporarily use fast single-attempt 2.5s timeout during 30-strike option scanning."""
    prev = getattr(_option_scan_tls, "fast", False)
    _option_scan_tls.fast = True
    try:
        yield
    finally:
        _option_scan_tls.fast = prev


def _fetch_option_ltp_raw(user_id: str, symboltoken: str, symbol: str) -> float | None:
    from session_manager import is_account_approved
    if not is_account_approved(user_id):
        return None
    now_ts = int(time.time())
    from_ts = now_ts - 600  # last 10 minutes
    symbol_id = symboltoken

    url = f"{BASE_URL}/api/mkt-data/chart/interval-data"
    params = {
        "id": symbol_id,
        "interval": "1",
        "from": from_ts,
        "to": now_ts,
    }

    fast_scan = bool(getattr(_option_scan_tls, "fast", False))
    req_timeout = 2.5 if fast_scan else 5
    max_attempts = 1 if fast_scan else 3

    # Bounded retry delays: 0.5s after 1st attempt, 1.0s after 2nd attempt.
    delays = [0.5, 1.0]
    for attempt in range(1, max_attempts + 1):
        try:
            _log_auth_check(user_id, "market_data")
            sess = _get_http_session()
            response = sess.get(
                url, headers=_headers(user_id), params=params, timeout=req_timeout
            )
            if response.status_code == 200:
                res = response.json()
                bars = res.get("d", {}).get("bars", [])
                if bars:
                    return float(bars[-1][4])
            elif _is_auth_error(response):
                logging.warning(f"[SESSION EXPIRED] User: {user_id} in option raw fetch")
                from session_manager import attempt_broker_auto_login
                if attempt_broker_auto_login(user_id):
                    # Retry once with fresh token
                    response = sess.get(
                        url, headers=_headers(user_id), params=params, timeout=req_timeout
                    )
                    if response.status_code == 200:
                        res = response.json()
                        bars = res.get("d", {}).get("bars", [])
                        if bars:
                            return float(bars[-1][4])
                _handle_401(user_id, url)
                break
            else:
                logging.error(f"[FETCH ERROR] Status: {response.status_code} | Token: {symbol_id}")
        except Exception as e:
            logging.error(f"[FETCH EXCEPTION] token={symbol_id} | attempt={attempt} | {e}")

        if attempt < max_attempts:
            time.sleep(delays[attempt - 1])
    return None


def _fetch_index_ltp_broker(index_name: str) -> float | None:
    """
    Fetch real-time index LTP from Tradejini /api/mkt-data/chart/interval-data (1m bars).
    Serialized per index via _index_ltp_fetch_locks so duplicate concurrent requests cannot run.
    Supports safe session failover across verified approved sessions without triggering blind logins.
    Returns float(bars[-1][4]) or None on failure/no active session.
    """
    idx = (index_name or "").upper().strip()
    token = get_resolved_index_sym_id(idx)
    if not token:
        return None

    import order_manager
    from session_manager import is_account_approved

    fetch_lock = _index_ltp_fetch_locks.get(idx) or market_cache_lock
    with fetch_lock:
        attempted_users: set[str] = set()
        max_sessions = 2
        replaced_sym_id_retried = False
        for session_idx in range(max_sessions):
            token = get_resolved_index_sym_id(idx)
            if not token:
                return None
            try:
                user_id = (
                    order_manager._get_any_active_user_id(exclude_users=attempted_users)
                    if session_idx > 0
                    else order_manager._get_any_active_user_id()
                )
            except TypeError:
                user_id = order_manager._get_any_active_user_id()

            if not user_id or user_id in attempted_users:
                break
            attempted_users.add(user_id)

            if not is_account_approved(user_id):
                continue

            now_ts = int(time.time())
            url = f"{BASE_URL}/api/mkt-data/chart/interval-data"
            params = {
                "id": token,
                "interval": "1",
                "from": now_ts - 600,
                "to": now_ts,
            }

            failover_needed = False
            for attempt in range(2):
                req_start = time.monotonic()
                try:
                    logging.debug(
                        f"[INDEX_LTP_REQUEST] index={idx} user={user_id} token={token} attempt={attempt + 1}/2"
                    )
                    response = _get_http_session().get(
                        url, headers=_headers(user_id), params=params, timeout=5
                    )
                    dur_ms = round((time.monotonic() - req_start) * 1000.0, 1)
                    status_code = getattr(response, "status_code", None)
                    if status_code == 200:
                        try:
                            res = response.json()
                        except Exception as json_exc:
                            logging.warning(
                                f"[INDEX_LTP_FAILED] status=200 user={user_id} index={idx} token={token} "
                                f"duration_ms={dur_ms} invalid_json={json_exc}"
                            )
                            with market_cache_lock:
                                MARKET_DATA_HEALTH[idx]["last_error"] = f"Invalid JSON response: {json_exc}"
                                MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                            res = None

                        if isinstance(res, dict):
                            resp_s = res.get("s")
                            resp_msg = res.get("msg") or res.get("message") or res.get("errmsg") or ""
                            msg_low = str(resp_msg or "").lower()
                            is_cache_key_missing = "not found in cache for key id" in msg_low
                            is_invalid_inst = is_cache_key_missing or any(
                                k in msg_low for k in ("invalid symbol", "invalid instrument", "invalid token", "symbol not found")
                            )
                            d_obj = res.get("d") if isinstance(res.get("d"), dict) else {}
                            bars = d_obj.get("bars", []) if isinstance(d_obj, dict) else []
                            bars_count = len(bars) if isinstance(bars, list) else 0

                            if is_invalid_inst:
                                logging.error(
                                    f"[INDEX_LTP_FAILED] status=200 user={user_id} index={idx} token={token} "
                                    f"s={resp_s} msg={resp_msg!r} bars={bars_count} duration_ms={dur_ms} failure_type=invalid_instrument"
                                )
                                invalidate_index_mapping(idx, reason=f"invalid_instrument: {resp_msg or 'Unknown'}")
                                with market_cache_lock:
                                    MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                                if not replaced_sym_id_retried and hasattr(order_manager, "resolve_index_instruments"):
                                    replaced_sym_id_retried = True
                                    order_manager.resolve_index_instruments(user_id=user_id, force=False)
                                    new_tok = get_resolved_index_sym_id(idx)
                                    if new_tok and new_tok != token:
                                        logging.info(f"[INDEX_LTP_SYM_ID_REPLACED] index={idx} old={token} new={new_tok}")
                                        token = new_tok
                                        params["id"] = new_tok
                                        continue
                                return None

                            if str(resp_s or "").lower() == "error":
                                logging.warning(
                                    f"[INDEX_LTP_FAILED] status=200 user={user_id} index={idx} token={token} "
                                    f"s={resp_s} msg={resp_msg!r} bars={bars_count} duration_ms={dur_ms} failure_type=empty_data"
                                )
                                with market_cache_lock:
                                    MARKET_DATA_HEALTH[idx]["last_error"] = f"Broker s=error (empty_data): {resp_msg or 'Unknown'}"
                                    MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                            elif bars_count > 0:
                                last_bar = bars[-1]
                                try:
                                    raw_ts = float(last_bar[0]) if len(last_bar) > 0 and last_bar[0] is not None else float(now_ts)
                                    bar_ts = raw_ts / 1000.0 if raw_ts > 1e11 else raw_ts
                                    close_px = float(last_bar[4])
                                    if close_px <= 0:
                                        raise ValueError(f"non-positive LTP {close_px}")
                                    high_px = float(last_bar[2]) if len(last_bar) > 2 and last_bar[2] is not None else close_px
                                    low_px = float(last_bar[3]) if len(last_bar) > 3 and last_bar[3] is not None else close_px
                                except (ValueError, TypeError, IndexError) as parse_exc:
                                    logging.warning(
                                        f"[INDEX_LTP_FAILED] status=200 user={user_id} index={idx} token={token} "
                                        f"s={resp_s} bars={bars_count} duration_ms={dur_ms} invalid_ltp={parse_exc}"
                                    )
                                    with market_cache_lock:
                                        MARKET_DATA_HEALTH[idx]["last_error"] = f"Invalid LTP bar: {parse_exc}"
                                        MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                                else:
                                    recv_ts = time.time()
                                    with market_cache_lock:
                                        MARKET_BAR_CACHE[idx] = {
                                            "index": idx,
                                            "close": close_px,
                                            "high": high_px,
                                            "low": low_px,
                                            "bar_ts": bar_ts,
                                            "updated_at": recv_ts,
                                        }
                                        MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                                        has_setup = bool(
                                            SHARED_SETUPS.get(idx, {}).get("strategy_two")
                                            or SHARED_SETUPS.get(idx, {}).get("strategy_three")
                                        )
                                    if hasattr(order_manager, "clear_failed_active_user_session"):
                                        order_manager.clear_failed_active_user_session(user_id)
                                    if has_setup:
                                        logging.info(
                                            f"[INDEX_LTP_RECEIVED] index={idx} user={user_id} token={token} "
                                            f"ltp={close_px:.2f} received_ts={recv_ts:.3f} age_ms=0.0 source=tradejini_broker "
                                            f"duration_ms={dur_ms} freshness=LIVE"
                                        )
                                    return close_px
                            else:
                                logging.warning(
                                    f"[INDEX_LTP_FAILED] status=200 user={user_id} index={idx} token={token} "
                                    f"s={resp_s} msg={resp_msg!r} bars=0 duration_ms={dur_ms} failure_type=empty_data"
                                )
                                with market_cache_lock:
                                    MARKET_DATA_HEALTH[idx]["last_error"] = f"Empty bars (s={resp_s}, msg={resp_msg})"
                                    MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                                failover_needed = True
                        elif res is not None:
                            logging.warning(
                                f"[INDEX_LTP_FAILED] status=200 user={user_id} index={idx} token={token} "
                                f"duration_ms={dur_ms} unexpected_payload_type={type(res).__name__}"
                            )
                            with market_cache_lock:
                                MARKET_DATA_HEALTH[idx]["last_error"] = "Unexpected JSON payload type"
                                MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                    elif _is_auth_error(response):
                        logging.warning(
                            f"[INDEX_LTP_FAILED] status={status_code} user={user_id} index={idx} token={token} "
                            f"duration_ms={dur_ms} auth_error=True failure_type=auth_failure"
                        )
                        if hasattr(order_manager, "mark_active_user_session_failed"):
                            order_manager.mark_active_user_session_failed(user_id, f"HTTP {status_code}", cooldown_sec=60.0)
                        from session_manager import attempt_broker_auto_login
                        if attempt_broker_auto_login(user_id):
                            req2_start = time.monotonic()
                            response = requests.get(
                                url, headers=_headers(user_id), params=params, timeout=5
                            )
                            dur2_ms = round((time.monotonic() - req2_start) * 1000.0, 1)
                            if response.status_code == 200:
                                try:
                                    res = response.json()
                                except Exception:
                                    res = None
                                bars = res.get("d", {}).get("bars", []) if isinstance(res, dict) and isinstance(res.get("d"), dict) else []
                                if bars:
                                    last_bar = bars[-1]
                                    raw_ts = float(last_bar[0]) if len(last_bar) > 0 and last_bar[0] is not None else float(now_ts)
                                    bar_ts = raw_ts / 1000.0 if raw_ts > 1e11 else raw_ts
                                    close_px = float(last_bar[4])
                                    high_px = float(last_bar[2]) if len(last_bar) > 2 and last_bar[2] is not None else close_px
                                    low_px = float(last_bar[3]) if len(last_bar) > 3 and last_bar[3] is not None else close_px
                                    recv_ts = time.time()
                                    with market_cache_lock:
                                        MARKET_BAR_CACHE[idx] = {
                                            "index": idx,
                                            "close": close_px,
                                            "high": high_px,
                                            "low": low_px,
                                            "bar_ts": bar_ts,
                                            "updated_at": recv_ts,
                                        }
                                        MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur2_ms
                                    if hasattr(order_manager, "clear_failed_active_user_session"):
                                        order_manager.clear_failed_active_user_session(user_id)
                                    logging.info(
                                        f"[INDEX_LTP_RECEIVED] index={idx} user={user_id} token={token} "
                                        f"ltp={close_px:.2f} received_ts={recv_ts:.3f} age_ms=0.0 source=tradejini_broker "
                                        f"duration_ms={dur2_ms} freshness=LIVE (relogin)"
                                    )
                                    return close_px
                        with market_cache_lock:
                            MARKET_DATA_HEALTH[idx]["last_error"] = f"HTTP {status_code} auth failure"
                            MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                        _handle_401(user_id, url)
                        failover_needed = True
                        break
                    elif status_code == 429:
                        logging.warning(
                            f"[INDEX_LTP_FAILED] status=429 user={user_id} index={idx} token={token} "
                            f"duration_ms={dur_ms} failure_type=rate_limit"
                        )
                        if hasattr(order_manager, "mark_active_user_session_failed"):
                            order_manager.mark_active_user_session_failed(user_id, "HTTP 429 rate_limit", cooldown_sec=15.0)
                        with market_cache_lock:
                            MARKET_DATA_HEALTH[idx]["last_error"] = "HTTP 429 rate_limit"
                            MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                        failover_needed = True
                        break
                    else:
                        body_snip = (getattr(response, "text", "") or "")[:160]
                        logging.warning(
                            f"[INDEX_LTP_FAILED] status={status_code} user={user_id} index={idx} token={token} "
                            f"duration_ms={dur_ms} body={body_snip!r}"
                        )
                        with market_cache_lock:
                            MARKET_DATA_HEALTH[idx]["last_error"] = f"HTTP {status_code}"
                            MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms
                except Exception as e:
                    dur_ms = round((time.monotonic() - req_start) * 1000.0, 1)
                    logging.warning(
                        f"[INDEX_LTP_FAILED] user={user_id} index={idx} token={token} "
                        f"attempt={attempt + 1}/2 duration_ms={dur_ms} exception={e} failure_type=network_timeout"
                    )
                    with market_cache_lock:
                        MARKET_DATA_HEALTH[idx]["last_error"] = f"Exception: {e}"
                        MARKET_DATA_HEALTH[idx]["last_duration_ms"] = dur_ms

                if attempt == 0:
                    time.sleep(0.3)

            if not failover_needed:
                break

    return None


def _poll_active_index_ltp_once() -> None:
    """
    Poll Tradejini index LTP & 1m bar high/low once for indices with active bots/trades.
    Completely independent of yfinance 5m candle downloads.
    """
    now_epoch = time.time()
    MARKET_DATA_HEALTH["index_ltp_engine_heartbeat"] = now_epoch
    active_indices: set[str] = set()
    try:
        import main
        with main.bot_lock:
            for _uid, bot_info in list(main.running_bots.items()):
                cfg = bot_info.get("config", {})
                idx = cfg.get("index")
                if idx:
                    active_indices.add(str(idx).upper())
                at = bot_info.get("active_trade")
                if at and at.get("index_name"):
                    active_indices.add(str(at["index_name"]).upper())
    except Exception as exc:
        logging.error(f"[INDEX LTP ENGINE] Error reading active bots: {exc}")

    for index_name in sorted(active_indices):
        if index_name not in ("NIFTY", "BANKNIFTY"):
            continue
        if not get_resolved_index_sym_id(index_name):
            with market_cache_lock:
                MARKET_DATA_HEALTH[index_name]["freshness_status"] = "UNAVAILABLE"
                if not MARKET_DATA_HEALTH[index_name].get("last_error"):
                    MARKET_DATA_HEALTH[index_name]["last_error"] = f"{index_name} Tradejini symId unresolved — waiting for Symbol Store"
            try:
                import order_manager
                if hasattr(order_manager, "resolve_index_instruments"):
                    order_manager.resolve_index_instruments(force=False)
            except Exception as res_exc:
                logging.warning(f"[INDEX_RESOLVE] Poll-time resolution failed for {index_name}: {res_exc}")
            if not get_resolved_index_sym_id(index_name):
                continue
        with market_cache_lock:
            backoff_until = float(MARKET_DATA_HEALTH[index_name].get("backoff_until") or 0.0)
        if backoff_until > now_epoch:
            continue

        live_ltp = _fetch_index_ltp_broker(index_name)
        poll_ts = time.time()
        should_check_s2 = False
        if live_ltp is not None and float(live_ltp) > 0:
            with market_cache_lock:
                prev_fails = int(MARKET_DATA_HEALTH[index_name].get("consecutive_failures") or 0)
                prev_status = str(MARKET_DATA_HEALTH[index_name].get("freshness_status") or "UNAVAILABLE")
                MARKET_LTP_CACHE[index_name] = float(live_ltp)
                MARKET_DATA_HEALTH[index_name]["last_ltp_ts"] = poll_ts
                MARKET_DATA_HEALTH[index_name]["last_success_ts"] = poll_ts
                MARKET_DATA_HEALTH[index_name]["consecutive_failures"] = 0
                MARKET_DATA_HEALTH[index_name]["last_error"] = None
                MARKET_DATA_HEALTH[index_name]["source"] = "tradejini_broker"
                MARKET_DATA_HEALTH[index_name]["freshness_status"] = "LIVE"
                MARKET_DATA_HEALTH[index_name]["backoff_until"] = 0.0
                if prev_fails >= 3 or prev_status == "STALE":
                    logging.info(
                        f"[INDEX_LTP_RECOVERED] index={index_name} ltp={float(live_ltp):.2f} "
                        f"received_ts={poll_ts:.3f} source=tradejini_broker prev_failures={prev_fails}"
                    )
                should_check_s2 = SHARED_SETUPS.get(index_name, {}).get("strategy_two") is not None

            # Atomic intrabar breakout evaluation for Strategy Three (logs flushed outside lock)
            evaluate_strategy_three_intrabar(index_name, float(live_ltp))
        else:
            with market_cache_lock:
                MARKET_DATA_HEALTH[index_name]["consecutive_failures"] += 1
                if not MARKET_DATA_HEALTH[index_name].get("last_error"):
                    MARKET_DATA_HEALTH[index_name]["last_error"] = "Tradejini index LTP unavailable"
                fails = MARKET_DATA_HEALTH[index_name]["consecutive_failures"]
                err_msg = MARKET_DATA_HEALTH[index_name].get("last_error")
                if fails >= 3:
                    was_stale = (MARKET_DATA_HEALTH[index_name].get("freshness_status") == "STALE")
                    MARKET_DATA_HEALTH[index_name]["freshness_status"] = "STALE"
                    old_cached = MARKET_LTP_CACHE.get(index_name)
                    if old_cached is not None or not was_stale:
                        MARKET_LTP_CACHE[index_name] = None
                        MARKET_BAR_CACHE[index_name] = None
                        MARKET_DATA_HEALTH[index_name]["last_ltp_ts"] = 0.0
                        logging.warning(
                            f"[INDEX_LTP_CACHE_INVALIDATED] index={index_name} prev_ltp={old_cached} "
                            f"failures={fails} reason={err_msg}"
                        )
                    # Controlled backoff: 4s after 3 failures, capped at 10s
                    backoff_sec = min(10.0, 2.0 * (2 ** min(2, fails - 3)))
                    MARKET_DATA_HEALTH[index_name]["backoff_until"] = poll_ts + backoff_sec
                if fails == 3 or (fails > 3 and fails % 15 == 0):
                    logging.warning(
                        f"[INDEX_LTP_STALE] index={index_name} failures={fails} reason={err_msg}"
                    )

        if should_check_s2 and live_ltp is not None:
            _update_shared_setup_and_signals(
                index_name,
                "strategy_two",
                None,
                None,
                None,
                None,
                None,
                float(live_ltp),
                {"NIFTY": {"strategy_two": None}, "BANKNIFTY": {"strategy_two": None}},
                is_new_candle=False,
            )


def _index_ltp_engine_loop() -> None:
    logging.info(f"[INDEX LTP ENGINE] Dedicated {INDEX_LTP_POLL_INTERVAL:.1f}s Index LTP loop started.")
    while True:
        cycle_start = time.monotonic()
        try:
            _poll_active_index_ltp_once()
        except Exception as err:
            logging.exception(f"[INDEX LTP ENGINE ERROR] {err}")
        elapsed = time.monotonic() - cycle_start
        sleep_for = max(0.2, INDEX_LTP_POLL_INTERVAL - elapsed)
        time.sleep(sleep_for)


def _fetch_index_ltp_with_fallback(index_name: str, ticker: str) -> float | None:
    """
    Read the authoritative live LTP from the central 2s polling engine when fresh.
    Respects backoff_until and never falls back to delayed yfinance.
    """
    idx = (index_name or "").upper().strip()
    fresh, _ = is_market_data_fresh(idx)
    if fresh:
        with market_cache_lock:
            val = MARKET_LTP_CACHE.get(idx)
        if val is not None:
            return float(val)
    with market_cache_lock:
        backoff_until = float(MARKET_DATA_HEALTH.get(idx, {}).get("backoff_until") or 0.0)
    if backoff_until > time.time():
        return None
    return _fetch_index_ltp_broker(idx)


def _append_new_5m_candles(current_df: pd.DataFrame, new_candles: pd.DataFrame) -> pd.DataFrame:
    """
    Sequentially compute EMA5 and EMA21 for `new_candles` and append them to `current_df`
    using pd.concat (safe under Pandas 3.x CoW and strict dtype rules).
    """
    if new_candles is None or new_candles.empty:
        return current_df

    k5 = 2 / (5 + 1)
    k21 = 2 / (21 + 1)
    last_ema5 = float(current_df['EMA5'].iloc[-1])
    last_ema21 = float(current_df['EMA21'].iloc[-1]) if 'EMA21' in current_df.columns else None

    new_rows = []
    new_indices = []
    for idx, row in new_candles.iterrows():
        close_val = float(row['close'])
        new_ema5 = (close_val * k5) + (last_ema5 * (1 - k5))
        if last_ema21 is not None:
            new_ema21 = (close_val * k21) + (last_ema21 * (1 - k21))
        else:
            new_ema21 = close_val

        last_ema5 = new_ema5
        last_ema21 = new_ema21

        ts_ist = row['timestamp_ist'] if 'timestamp_ist' in row else idx
        new_indices.append(ts_ist)
        new_rows.append({
            'open': float(row['open']),
            'high': float(row['high']),
            'low': float(row['low']),
            'close': close_val,
            'volume': float(row['volume']) if 'volume' in row else 0.0,
            'timestamp_ist': ts_ist,
            'EMA5': new_ema5,
            'EMA21': new_ema21,
        })

    new_df_block = pd.DataFrame(new_rows, index=pd.Index(new_indices, name=current_df.index.name))
    new_df_block = new_df_block.reindex(columns=current_df.columns)
    return pd.concat([current_df, new_df_block])


def _market_data_engine_loop():
    import strategy_one
    import strategy_two

    logging.info("[MARKET ENGINE] Initializing historical data for NIFTY & BANKNIFTY...")
    nifty_df = initialize_hybrid_ema("NIFTY")
    banknifty_df = initialize_hybrid_ema("BANKNIFTY")

    init_ts = time.time()
    with market_cache_lock:
        MARKET_DATA_CACHE["NIFTY"] = nifty_df
        MARKET_DATA_CACHE["BANKNIFTY"] = banknifty_df
        MARKET_DATA_HEALTH["engine_heartbeat"] = init_ts
        if nifty_df is not None and not nifty_df.empty:
            MARKET_DATA_CACHE["updated_at"] = datetime.datetime.now()
            MARKET_DATA_HEALTH["NIFTY"]["candle_last_success_ts"] = init_ts
        if banknifty_df is not None and not banknifty_df.empty:
            MARKET_DATA_CACHE["updated_at"] = datetime.datetime.now()
            MARKET_DATA_HEALTH["BANKNIFTY"]["candle_last_success_ts"] = init_ts

    last_candle_time = {
        "NIFTY": {"strategy_one": None, "strategy_two": None},
        "BANKNIFTY": {"strategy_one": None, "strategy_two": None}
    }
    last_idle_heartbeat_log = 0.0

    while True:
        try:
            time.sleep(5)
            MARKET_DATA_HEALTH["engine_heartbeat"] = time.time()

            # Get active indices from running bots and ongoing strategy sequences
            active_indices = set()
            try:
                import main
                with main.bot_lock:
                    for u_id, bot_info in list(main.running_bots.items()):
                        cfg = bot_info.get("config", {})
                        idx = cfg.get("index")
                        if idx:
                            active_indices.add(idx.upper())
            except Exception as e:
                logging.error(f"Error checking active bot indices: {e}")

            for idx_name in ["NIFTY", "BANKNIFTY"]:
                if STRATEGY_THREE_STATE.get(idx_name, {}).get("active_setup") is not None:
                    active_indices.add(idx_name)

            if not active_indices:
                if time.time() - last_idle_heartbeat_log >= 60.0:
                    logging.info("[MARKET ENGINE] Heartbeat OK (no active bots — idle)")
                    last_idle_heartbeat_log = time.time()
                continue

            # Central fetch log
            logging.info(
                f"[YFINANCE FETCH]\n\n"
                f"Executed by:\n"
                f"Market Data Engine\n\n"
                f"Not by individual users."
            )

            ist = pytz.timezone('Asia/Kolkata')
            now = datetime.datetime.now(ist)

            # Fetch NIFTY & BANKNIFTY (active only)
            raw_dfs = {}
            any_index_updated = False
            for index_name, ticker in [("NIFTY", "^NSEI"), ("BANKNIFTY", "^NSEBANK")]:
                if index_name not in active_indices:
                    continue

                # Auto-recover if startup initialize_hybrid_ema failed or cache is None
                with market_cache_lock:
                    need_init = MARKET_DATA_CACHE.get(index_name) is None or (
                        hasattr(MARKET_DATA_CACHE.get(index_name), "empty") and MARKET_DATA_CACHE.get(index_name).empty
                    )
                if need_init:
                    logging.warning(f"[MARKET ENGINE] {index_name} cache uninitialized — attempting recovery init...")
                    reinit_df = initialize_hybrid_ema(index_name)
                    if reinit_df is not None and not reinit_df.empty:
                        now_epoch = time.time()
                        with market_cache_lock:
                            MARKET_DATA_CACHE[index_name] = reinit_df
                            MARKET_DATA_HEALTH[index_name]["candle_last_success_ts"] = now_epoch
                            MARKET_DATA_HEALTH[index_name]["candle_consecutive_failures"] = 0
                            MARKET_DATA_HEALTH[index_name]["candle_last_error"] = None
                        any_index_updated = True

                df_5m_new = safe_yf_download(ticker, interval="5m", period="5d")
                candle_fetch_succeeded = (df_5m_new is not None and not df_5m_new.empty)

                with market_cache_lock:
                    current_df = MARKET_DATA_CACHE[index_name]
                    now_epoch = time.time()

                    # Process 5m candles update
                    if df_5m_new is not None and not df_5m_new.empty:
                        if isinstance(df_5m_new.columns, pd.MultiIndex):
                            df_5m_new.columns = df_5m_new.columns.get_level_values(0)
                        df_5m_new = df_5m_new[['Open', 'High', 'Low', 'Close', 'Volume']].copy()
                        df_5m_new.columns = ['open', 'high', 'low', 'close', 'volume']

                        if df_5m_new.index.tz is None:
                            df_5m_new['timestamp_ist'] = df_5m_new.index.tz_localize('Asia/Kolkata')
                        else:
                            df_5m_new['timestamp_ist'] = df_5m_new.index.tz_convert('Asia/Kolkata')

                        last_ts = df_5m_new['timestamp_ist'].iloc[-1]
                        raw_dfs[index_name] = df_5m_new.copy()
                        if now < (last_ts + datetime.timedelta(minutes=5)):
                            df_5m_new = df_5m_new.iloc[:-1]

                        if not df_5m_new.empty and current_df is not None:
                            last_global_ts = current_df['timestamp_ist'].iloc[-1]
                            new_candles = df_5m_new[df_5m_new['timestamp_ist'] > last_global_ts]
                            if not new_candles.empty:
                                current_df = _append_new_5m_candles(current_df, new_candles)
                                MARKET_DATA_CACHE[index_name] = current_df
                                _yf_last_valid[ticker] = current_df
                                MARKET_DATA_HEALTH[index_name]["last_candle_ts"] = current_df['timestamp_ist'].iloc[-1]

                    # Update ONLY candle health — never reset broker live LTP health or refresh last_ltp_ts
                    if candle_fetch_succeeded:
                        MARKET_DATA_HEALTH[index_name]["candle_last_success_ts"] = now_epoch
                        MARKET_DATA_HEALTH[index_name]["candle_consecutive_failures"] = 0
                        MARKET_DATA_HEALTH[index_name]["candle_last_error"] = None
                        any_index_updated = True
                    else:
                        MARKET_DATA_HEALTH[index_name]["candle_consecutive_failures"] += 1
                        MARKET_DATA_HEALTH[index_name]["candle_last_error"] = "Empty 5m candle data from yfinance"
                        logging.warning(
                            f"[MARKET ENGINE CANDLE STALE] {index_name} 5m candle fetch returned no data "
                            f"(candle_consecutive_failures={MARKET_DATA_HEALTH[index_name]['candle_consecutive_failures']})"
                        )

            # Update cache timestamp ONLY when at least one active index succeeded
            with market_cache_lock:
                if any_index_updated:
                    MARKET_DATA_CACHE["updated_at"] = datetime.datetime.now()
                nifty_rows = len(MARKET_DATA_CACHE["NIFTY"]) if MARKET_DATA_CACHE["NIFTY"] is not None else 0
                banknifty_rows = len(MARKET_DATA_CACHE["BANKNIFTY"]) if MARKET_DATA_CACHE["BANKNIFTY"] is not None else 0

            logging.info(
                f"[MARKET CACHE UPDATE]\n\n"
                f"NIFTY Rows: {nifty_rows}\n\n"
                f"BANKNIFTY Rows: {banknifty_rows}\n\n"
                f"Updated: {MARKET_DATA_CACHE['updated_at']} | FreshData: {any_index_updated}"
            )

            # Central strategy check
            for index_name in ["NIFTY", "BANKNIFTY"]:
                if index_name not in active_indices:
                    continue
                with market_cache_lock:
                    df = MARKET_DATA_CACHE[index_name]
                    live_ltp = MARKET_LTP_CACHE[index_name]

                if df is None or len(df) < 5:
                    continue

                recent_df = df.tail(5)
                latest_candle = recent_df.iloc[-1]
                latest_ts = latest_candle['timestamp_ist'] if 'timestamp_ist' in latest_candle else recent_df.index[-1]

                # Strategy One
                last_t_s1 = last_candle_time[index_name]["strategy_one"]
                if latest_ts != last_t_s1:
                    is_setup_valid, s_low, s_high, s_ema, s_time = strategy_one.get_setup_levels(recent_df)
                    _update_shared_setup_and_signals(
                        index_name, "strategy_one", is_setup_valid, s_low, s_high, s_ema, s_time, live_ltp, last_candle_time, is_new_candle=True
                    )
                else:
                    _update_shared_setup_and_signals(
                        index_name, "strategy_one", None, None, None, None, latest_ts, live_ltp, last_candle_time, is_new_candle=False
                    )

                # Strategy Two
                last_t_s2 = last_candle_time[index_name]["strategy_two"]
                if latest_ts != last_t_s2:
                    is_setup_valid_s2, s_low_s2, s_high_s2, s_ema_s2, s_time_s2, candle_size = strategy_two.get_setup_levels(recent_df)
                    sl_high_s2 = strategy_two.get_two_candle_sl_high(recent_df) if is_setup_valid_s2 else None
                    _update_shared_setup_and_signals(
                        index_name, "strategy_two", is_setup_valid_s2, s_low_s2, s_high_s2, s_ema_s2, s_time_s2, live_ltp, last_candle_time, is_new_candle=True, candle_size=candle_size, sl_high=sl_high_s2
                    )
                else:
                    _update_shared_setup_and_signals(
                        index_name, "strategy_two", None, None, None, None, latest_ts, live_ltp, last_candle_time, is_new_candle=False
                    )

                # Strategy Three (9:15 First Candle + 10:00 Direction + Pine Script Patterns)
                is_s3_active = False
                try:
                    import main
                    with main.bot_lock:
                        for u_id, bot_info in list(main.running_bots.items()):
                            cfg = bot_info.get("config", {})
                            if cfg.get("strategy") in ("strategy_three", "strategy_two_and_three") and cfg.get("index", "").upper() == index_name:
                                is_s3_active = True
                                break
                except Exception:
                    pass

                if is_s3_active or STRATEGY_THREE_STATE[index_name].get("active_setup") is not None:
                    s3_logs_5s: list[str] = []
                    try:
                        ist_now = datetime.datetime.now(pytz.timezone("Asia/Kolkata"))
                        with market_cache_lock:
                            s3_state = STRATEGY_THREE_STATE[index_name]
                            strategy_three.process_completed_candles(
                                index_name,
                                s3_state,
                                df,
                                now_ist=ist_now,
                                log_fn=s3_logs_5s.append,
                            )
                            SHARED_SETUPS[index_name]["strategy_three"] = s3_state.get("active_setup")
                            cur_s3_dir = s3_state.get("direction", 0)
                            cur_s3_epoch = int(s3_state.get("direction_epoch", 0))
                            sig_invalidated = bool(s3_state.pop("signal_invalidated", False))
                            existing_s3_sig = SHARED_SIGNALS[index_name].get("strategy_three")
                            if existing_s3_sig is not None:
                                sig_dir_str = str(existing_s3_sig.get("direction") or "").upper()
                                expected_dir_str = "CE" if cur_s3_dir == 1 else ("PE" if cur_s3_dir == -1 else None)
                                sig_epoch = existing_s3_sig.get("direction_epoch")
                                if (
                                    sig_invalidated
                                    or expected_dir_str is None
                                    or sig_dir_str != expected_dir_str
                                    or (sig_epoch is not None and int(sig_epoch) != cur_s3_epoch)
                                ):
                                    SHARED_SIGNALS[index_name]["strategy_three"] = None

                            t_s3_b = time.perf_counter()
                            s3_sig = strategy_three.check_next_candle_breakout(
                                index_name,
                                s3_state,
                                live_ltp,
                                now_ist=ist_now,
                                log_fn=s3_logs_5s.append,
                            )
                            if s3_sig is not None:
                                data_fresh, fresh_reason = is_market_data_fresh(index_name)
                                if not data_fresh:
                                    s3_logs_5s.append(f"⚠️ Skipped Strategy Three entry — stale market data ({fresh_reason})")
                                else:
                                    s3_sig["signal_ts_ist"] = config.format_ist_timestamp()
                                    s3_sig["breakout_to_signal_ms"] = round((time.perf_counter() - t_s3_b) * 1000.0, 2)
                                    SHARED_SIGNALS[index_name]["strategy_three"] = s3_sig
                                    notify_signal_event(index_name)
                                SHARED_SETUPS[index_name]["strategy_three"] = None
                            elif s3_state.get("active_setup") is not None and live_ltp is not None:
                                prewarm_option_chain_for_setup(index_name, float(live_ltp))
                    except Exception as ex:
                        logging.error(f"[STRATEGY THREE ERROR] Exception: {ex}", exc_info=True)
                    for _s3m in s3_logs_5s:
                        broadcast_strategy_three_log(f"[{index_name}] {_s3m}")

        except Exception as err:
            logging.exception(f"[MARKET ENGINE ERROR] Error in loop: {err}")


def _update_shared_setup_and_signals(
    index_name: str,
    strategy: str,
    is_setup_valid: bool | None,
    s_low: float | None,
    s_high: float | None,
    s_ema: float | None,
    s_time,
    live_ltp: float | None,
    last_candle_time: dict,
    is_new_candle: bool = False,
    candle_size: float | None = None,
    sl_high: float | None = None,
):
    with market_cache_lock:
        if is_new_candle:
            last_candle_time[index_name][strategy] = s_time
            SHARED_SETUPS[index_name][strategy] = None
            if is_setup_valid:
                SHARED_SETUPS[index_name][strategy] = {
                    "low": s_low,
                    "high": s_high,
                    "ema": s_ema,
                    "time": s_time
                }
                if candle_size is not None:
                    SHARED_SETUPS[index_name][strategy]["candle_size"] = candle_size
                if sl_high is not None:
                    SHARED_SETUPS[index_name][strategy]["sl_high"] = sl_high
                logging.info(f"[MARKET ENGINE] Setup detected for {index_name} {strategy} at low {s_low}")
            else:
                logging.info(f"[MARKET ENGINE] No setup detected for {index_name} {strategy} on new candle")

        setup = SHARED_SETUPS[index_name][strategy]
        if setup:
            s_time_dt = setup['time']
            s_time_naive = s_time_dt.replace(tzinfo=None) if hasattr(s_time_dt, 'replace') else s_time_dt
            ist = pytz.timezone('Asia/Kolkata')
            now_ist = datetime.datetime.now(ist).replace(tzinfo=None)

            time_diff = (now_ist - s_time_naive).total_seconds()
            max_setup_age = 605 if strategy in ("strategy_one", "strategy_two") else 1800
            if time_diff > max_setup_age:
                logging.info(f"[MARKET ENGINE] Setup expired for {index_name} {strategy} (next candle window ended). Clearing.")
                try:
                    import main
                    main.add_system_log(
                        f"[{index_name}] [{strategy.upper()}][EXPIRED] Setup expired (next candle window ended).",
                        category="STRATEGY_2" if strategy == "strategy_two" else "SYSTEM",
                        strategy=strategy,
                        level="WARNING",
                    )
                except Exception:
                    pass
                SHARED_SETUPS[index_name][strategy] = None
                setup = None

        if setup and live_ltp is not None:
            if live_ltp < setup['low']:
                t_s2_b = time.perf_counter()
                data_fresh, fresh_reason = is_market_data_fresh(index_name)
                if not data_fresh:
                    logging.warning(f"[STALE DATA PROTECTION] Blocked {index_name} {strategy} entry signal: {fresh_reason}")
                    try:
                        import main
                        main.add_system_log(
                            f"[{index_name}] [{strategy.upper()}][REJECTED] Live index LTP unavailable or stale ({fresh_reason}).",
                            category="STRATEGY_2" if strategy == "strategy_two" else "SYSTEM",
                            strategy=strategy,
                            level="REJECTED",
                        )
                    except Exception:
                        pass
                    return

                logging.info(
                    f"[BREAKDOWN_CONFIRMED] index={index_name} strategy={strategy} "
                    f"ltp={live_ltp:.2f} < setup_low={setup['low']:.2f}"
                )

                # Do NOT make blocking broker/Supabase HTTP calls while holding market_cache_lock;
                # per-user option selection (₹180–₹250) runs in main.resolve_option_for_mode.
                SHARED_SIGNALS[index_name][strategy] = {
                    "symbol": index_name,
                    "direction": "PE",
                    "entry_price": live_ltp,
                    "strategy": strategy,
                    "timestamp": time.time(),
                    "signal_ts_ist": config.format_ist_timestamp(),
                    "breakout_to_signal_ms": round((time.perf_counter() - t_s2_b) * 1000.0, 2),
                    "setup": setup,
                    "opt_tok": None,
                    "opt_sym": None,
                    "option_ltp": None,
                    "options": {},
                }
                # Clear the setup once triggered so at most one signal is generated per setup
                SHARED_SETUPS[index_name][strategy] = None
                notify_signal_event(index_name)
                logging.info(
                    f"[ENTRY_SIGNAL_CREATED] index={index_name} strategy={strategy} "
                    f"entry_price={live_ltp:.2f} setup_low={setup['low']:.2f}"
                )
                try:
                    import main
                    main.add_system_log(
                        f"[{index_name}] [{strategy.upper()}][ACCEPTED] Breakdown confirmed: LTP {live_ltp:.2f} < Setup Low {setup['low']:.2f}. Entry signal created.",
                        category="STRATEGY_2" if strategy == "strategy_two" else "ENTRY_EXIT",
                        strategy=strategy,
                        level="ACCEPTED",
                    )
                except Exception:
                    pass
        elif setup and live_ltp is not None:
            prewarm_option_chain_for_setup(index_name, float(live_ltp), option_types=("CE", "PE"))


def safe_yf_download(
    ticker: str,
    interval: str,
    period: str,
    retries: int = 2,
    delay: int = 1,
    timeout: int = 10,
) -> pd.DataFrame:
    """
    Wrapper around yf.download with threads=False, per-attempt bounded executor,
    hard future timeout, and bounded retries so an external stall or nested
    multitasking lock can never deadlock or starve the market-data engine.
    """
    if period == "1d" and interval in ("1m", "2m", "5m", "15m"):
        period = "5d"

    def _do_download():
        try:
            return yf.download(
                ticker,
                interval=interval,
                period=period,
                progress=False,
                threads=False,
                timeout=timeout,
            )
        except TypeError:
            # Fallback if an older/mocked yf.download doesn't accept `threads` or `timeout`
            return yf.download(ticker, interval=interval, period=period, progress=False)

    for attempt in range(1, retries + 1):
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="yf-dl")
        try:
            future = executor.submit(_do_download)
            df = future.result(timeout=timeout + 3)
        except FuturesTimeoutError:
            logging.warning(
                f"[YFINANCE TIMEOUT] Ticker={ticker} interval={interval} "
                f"attempt={attempt}/{retries} exceeded {timeout + 3}s"
            )
            df = pd.DataFrame()
        except Exception as exc:
            logging.warning(
                f"[YFINANCE RETRY]\n"
                f"Ticker: {ticker}\n"
                f"Attempt: {attempt}/{retries}\n"
                f"Exception: {exc}"
            )
            df = pd.DataFrame()
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if df is not None and not df.empty:
            logging.info(
                f"[YFINANCE SUCCESS]\n"
                f"Ticker: {ticker}\n"
                f"Rows: {len(df)}"
            )
            return df

        if attempt < retries:
            logging.warning(
                f"[YFINANCE RETRY]\n"
                f"Ticker: {ticker}\n"
                f"Attempt: {attempt}/{retries}"
            )
            time.sleep(delay)
        else:
            logging.error(
                f"[YFINANCE FAILED]\n"
                f"Ticker: {ticker}\n"
                f"Attempts: {retries}\n"
                f"Reason: Empty or timed-out dataframe after retries"
            )

    return pd.DataFrame()

def _log_auth_check(user_id: str, endpoint: str):
    try:
        from session_manager import get_user_session
        broker_ctx = get_user_session(user_id)
        if broker_ctx:
            token = broker_ctx.get("access_token", "")
            token_prefix = f"{token[:6]}..." if token else "None"
            logging.info(
                f"[AUTH CHECK]\n"
                f"user_id={user_id}\n"
                f"client_id={broker_ctx.get('client_id', '')}\n"
                f"token_prefix={token_prefix}\n"
                f"endpoint={endpoint}"
            )
        else:
            logging.warning(
                f"[AUTH CHECK] FAILED - No active session found\n"
                f"user_id={user_id}\n"
                f"endpoint={endpoint}"
            )
    except Exception as e:
        logging.error(f"Error in auth logging helper: {e}")


def _handle_401(user_id: str, url: str):
    logging.error(
        f"[AUTH FAILURE]\n"
        f"user={user_id}\n"
        f"status=401"
    )
    try:
        from session_manager import invalidate_user_session
        invalidate_user_session(user_id, reason="EXPIRED_TOKEN")
        from error_logger import log_error
        log_error(
            user_id,
            "AUTH_FAILURE",
            "401 Authorization Required: Expired or invalid broker session token.",
            raw={"url": url, "status_code": 401},
            severity="CRITICAL"
        )
    except Exception as e:
        logging.error(f"Error handling 401: {e}")


def _is_auth_error(response: requests.Response) -> bool:
    """
    Return True if the response indicates an authentication or session failure.

    Detects:
      - HTTP 401 status
      - Known auth-failure phrases in the response body (e.g. a 200 response
        whose JSON payload carries AUTH_FAILURE / Invalid Session / Unauthorized).

    Credentials are NEVER read or logged here.
    """
    if response.status_code == 401:
        return True
    try:
        body = response.text.lower()
        return any(phrase in body for phrase in (
            "auth_failure",
            "no active broker session",
            "expired or invalid broker session",
            "invalid session token",
            "unauthorized",
        ))
    except Exception:
        return False


def _headers(user_id: str) -> dict:
    """
    Build per-user auth headers dynamically.
    Fetches isolated session.
    """
    from session_manager import get_user_session
    broker_ctx = get_user_session(user_id)
    if not broker_ctx:
        raise ValueError(f"No active broker session for user {user_id}")
        
    return {
        "Authorization": f"Bearer {broker_ctx['api_key']}:{broker_ctx['access_token']}",
        "Content-Type": "application/json",
    }

# ── EMA seed via yfinance (broker-agnostic, logic unchanged) ──

def initialize_hybrid_ema(index_name: str = "NIFTY"):
    logging.info(f"Initializing Hybrid EMA for {index_name} using yfinance...")
    try:
        ticker = INDEX_MAP.get(index_name, INDEX_MAP["NIFTY"])["yf"]
        df = safe_yf_download(ticker, interval="5m", period="5d")

        if df.empty:
            logging.error("Failed to download yfinance data.")
            return None

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        df = df[['Open', 'High', 'Low', 'Close', 'Volume']].copy()
        df.columns = ['open', 'high', 'low', 'close', 'volume']

        if df.index.tz is None:
            df.index = df.index.tz_localize('Asia/Kolkata')
        else:
            df.index = df.index.tz_convert('Asia/Kolkata')

        df['timestamp_ist'] = df.index
        ist = pytz.timezone('Asia/Kolkata')
        now = datetime.datetime.now(ist)
        last_ts = df['timestamp_ist'].iloc[-1]

        if now < (last_ts + datetime.timedelta(minutes=5)):
            df = df.iloc[:-1]   # remove still-forming candle

        if df.empty:
            logging.error("No completed 5-minute candles available for EMA seed.")
            return None

        df['EMA5'] = df['close'].ewm(span=5, adjust=False).mean()
        df['EMA21'] = df['close'].ewm(span=21, adjust=False).mean()
        logging.info("EMA5 and EMA21 initialized from yfinance.")
        return df

    except Exception as e:
        logging.error(f"yfinance init error: {e}")
        return None

# ── Live candle refresh ────────────────────────────────────────

def update_hybrid_ema(
    global_df: pd.DataFrame,
    user_id: str,
    exchange: str,
    symboltoken: str,
    interval: str = "FIVE_MINUTE",
):
    """Fetch latest 5-min candles, append to global_df, update EMA5."""
    ist = pytz.timezone('Asia/Kolkata')
    now = datetime.datetime.now(ist)
    now_ts = int(time.time())

    is_index = symboltoken in INDEX_YF_MAP

    if is_index:
        ticker = INDEX_YF_MAP[symboltoken]
        cache_key = f"{ticker}_5m"
        cached_data = _yf_cache.get(cache_key)
        
        if cached_data and (now_ts - cached_data['ts']) < 5:
            df_new = cached_data['df']
        else:
            try:
                df_new = safe_yf_download(ticker, interval="5m", period="5d")

                if df_new.empty:
                    # All retries exhausted – attempt fallback to last valid data
                    fallback = _yf_last_valid.get(ticker)
                    if fallback is not None:
                        logging.warning(
                            f"[YFINANCE FALLBACK]\n"
                            f"Ticker: {ticker}\n"
                            f"Using last valid cached dataframe ({len(fallback)} rows)"
                        )
                        df_new = fallback
                    else:
                        logging.error(
                            f"[DATA ERROR] yfinance empty for {ticker} and no fallback available"
                        )
                        return False, global_df

                if isinstance(df_new.columns, pd.MultiIndex):
                    df_new.columns = df_new.columns.get_level_values(0)

                df_new = df_new[['Open', 'High', 'Low', 'Close', 'Volume']].copy()
                df_new.columns = ['open', 'high', 'low', 'close', 'volume']

                if df_new.index.tz is None:
                    df_new['timestamp_ist'] = df_new.index.tz_localize('Asia/Kolkata')
                else:
                    df_new['timestamp_ist'] = df_new.index.tz_convert('Asia/Kolkata')

                # Trim forming candle
                last_ts = df_new['timestamp_ist'].iloc[-1]
                if now < (last_ts + datetime.timedelta(minutes=5)):
                    df_new = df_new.iloc[:-1]

                if df_new.empty:
                    return False, global_df

                # Persist as last-known-good before caching
                _yf_last_valid[ticker] = df_new
                _yf_cache[cache_key] = {'ts': now_ts, 'df': df_new}
            except Exception as e:
                logging.error(f"[DATA EXCEPTION] yfinance {ticker}: {e}")
                return False, global_df
            
    else:
        # Tradejini for options
        from_ts = now_ts - 86400 # Last 24 hours
        symbol_id = symboltoken

        url = f"{BASE_URL}/api/mkt-data/chart/interval-data"
        params = {
            "id": symbol_id, 
            "interval": "5", 
            "from": from_ts, 
            "to": now_ts
        }

        try:
            _log_auth_check(user_id, "market_data")
            response = requests.get(url, headers=_headers(user_id), params=params, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if not data or data.get("s") == "no-data":
                    return False, global_df

                res_d = data.get("d", {})
                bars = res_d.get("bars", [])

                if not bars:
                    return False, global_df

                df_new = pd.DataFrame(bars, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'oi'])
                df_new['timestamp_ist'] = pd.to_datetime(df_new['time'], unit='ms').dt.tz_localize('UTC').dt.tz_convert('Asia/Kolkata')
                df_new.set_index('timestamp_ist', inplace=True, drop=False)
                df_new = df_new[['timestamp_ist', 'open', 'high', 'low', 'close', 'volume']]
            elif _is_auth_error(response):
                logging.warning(
                    f"[SESSION EXPIRED]\n\n"
                    f"User: {user_id}"
                )
                print(f"[SESSION EXPIRED]\nUser: {user_id}", flush=True)
                from session_manager import attempt_broker_auto_login
                if attempt_broker_auto_login(user_id):
                    # Retry once with fresh token
                    response = requests.get(url, headers=_headers(user_id), params=params, timeout=10)
                    if response.status_code == 200:
                        logging.info(
                            f"[REQUEST RETRY SUCCESS]\n\n"
                            f"User: {user_id}"
                        )
                        data = response.json()
                        if not data or data.get("s") == "no-data":
                            return False, global_df
                        res_d = data.get("d", {})
                        bars = res_d.get("bars", [])
                        if not bars:
                            return False, global_df
                        df_new = pd.DataFrame(bars, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'oi'])
                        df_new['timestamp_ist'] = pd.to_datetime(df_new['time'], unit='ms').dt.tz_localize('UTC').dt.tz_convert('Asia/Kolkata')
                        df_new.set_index('timestamp_ist', inplace=True, drop=False)
                        df_new = df_new[['timestamp_ist', 'open', 'high', 'low', 'close', 'volume']]
                    else:
                        _handle_401(user_id, url)
                        return False, global_df
                else:
                    _handle_401(user_id, url)
                    return False, global_df
            else:
                logging.error(f"[DATA ERROR] Tradejini {symbol_id} | Status: {response.status_code} | Response: {response.text}")
                return False, global_df
        except Exception as e:
            logging.error(f"[DATA EXCEPTION] Tradejini {symbol_id}: {e}")
            return False, global_df
        
    # Merge and update EMA
    last_global_ts = global_df['timestamp_ist'].iloc[-1]
    new_candles = df_new[df_new['timestamp_ist'] > last_global_ts]
    
    if not new_candles.empty:
        k = 2 / (5 + 1)
        for idx, row in new_candles.iterrows():
            last_ema = global_df['EMA5'].iloc[-1]
            new_ema  = (row['close'] * k) + (last_ema * (1 - k))
            row = row.copy()
            row['EMA5'] = new_ema
            # Use .loc[idx] to append/update while preserving the DatetimeIndex
            global_df.loc[idx] = row
        
        logging.info(f"Successfully updated EMA5 for {symboltoken}")
        return True, global_df
    
    return False, global_df


# ── Live LTP ───────────────────────────────────────────────────

def get_ltp(
    user_id: str,
    exchange: str,
    symbol: str,
    symboltoken: str,
) -> float | None:
    """
    Return the live last-traded price.
    Uses yfinance for indices, central option LTP cache for option contracts.
    """
    is_index = symboltoken in INDEX_YF_MAP
    
    if is_index:
        ticker = INDEX_YF_MAP[symboltoken]
        index_name = "NIFTY" if ticker == "^NSEI" else "BANKNIFTY"
        with market_cache_lock:
            return MARKET_LTP_CACHE.get(index_name)
        
    else:
        # Check central Option LTP Cache
        now = time.time()
        with option_cache_lock:
            # Register/refresh in active set with requesting user_id ownership
            if symboltoken not in ACTIVE_OPTION_TOKENS:
                ACTIVE_OPTION_TOKENS[symboltoken] = {
                    "symbol": symbol,
                    "user_ids": [user_id] if user_id else [],
                    "last_requested": now
                }
            else:
                ACTIVE_OPTION_TOKENS[symboltoken]["last_requested"] = now
                owners = ACTIVE_OPTION_TOKENS[symboltoken].setdefault("user_ids", [])
                if user_id:
                    if user_id in owners:
                        owners.remove(user_id)
                    owners.insert(0, user_id)

            cached = OPTION_LTP_CACHE.get(symboltoken)
            if cached is not None:
                age = now - cached["updated_at"]
                if age < 2.0:
                    # Cache hit!
                    return cached["price"]
        
        # If cache miss or stale, fetch directly and update cache (fallback)
        ltp = _fetch_option_ltp_raw(user_id, symboltoken, symbol)
        if ltp is not None:
            with option_cache_lock:
                OPTION_LTP_CACHE[symboltoken] = {
                    "price": float(ltp),
                    "updated_at": time.time()
                }
            return float(ltp)
        return None


# ── Strategy Three helpers ────────────────────────────────────

def fetch_option_candles(user_id: str, symboltoken: str, interval: str = "5") -> pd.DataFrame:
    from session_manager import is_account_approved
    if not is_account_approved(user_id):
        return pd.DataFrame()
    now_ts = int(time.time())
    # 2 days of history to seed EMA21 correctly
    from_ts = now_ts - 172800 

    url = f"{BASE_URL}/api/mkt-data/chart/interval-data"
    params = {
        "id": symboltoken,
        "interval": interval,
        "from": from_ts,
        "to": now_ts
    }
    
    delays = [2, 5]
    for attempt in range(1, 4):
        try:
            _log_auth_check(user_id, "market_data")
            response = requests.get(url, headers=_headers(user_id), params=params, timeout=10)
            if response.status_code == 200:
                data = response.json()
                if not data or data.get("s") == "no-data":
                    return pd.DataFrame()
                res_d = data.get("d", {})
                bars = res_d.get("bars", [])
                if not bars:
                    return pd.DataFrame()
                
                df = pd.DataFrame(bars, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'oi'])
                df['timestamp_ist'] = pd.to_datetime(df['time'], unit='ms').dt.tz_localize('UTC').dt.tz_convert('Asia/Kolkata')
                df.set_index('timestamp_ist', inplace=True, drop=False)
                df = df[['timestamp_ist', 'open', 'high', 'low', 'close', 'volume']]
                return df
            elif _is_auth_error(response):
                logging.warning(f"[SESSION EXPIRED] User: {user_id} in option candle fetch")
                from session_manager import attempt_broker_auto_login
                if attempt_broker_auto_login(user_id):
                    # Retry once with fresh token
                    response = requests.get(url, headers=_headers(user_id), params=params, timeout=10)
                    if response.status_code == 200:
                        data = response.json()
                        if not data or data.get("s") == "no-data":
                            return pd.DataFrame()
                        res_d = data.get("d", {})
                        bars = res_d.get("bars", [])
                        if not bars:
                            return pd.DataFrame()
                        df = pd.DataFrame(bars, columns=['time', 'open', 'high', 'low', 'close', 'volume', 'oi'])
                        df['timestamp_ist'] = pd.to_datetime(df['time'], unit='ms').dt.tz_localize('UTC').dt.tz_convert('Asia/Kolkata')
                        df.set_index('timestamp_ist', inplace=True, drop=False)
                        df = df[['timestamp_ist', 'open', 'high', 'low', 'close', 'volume']]
                        return df
                _handle_401(user_id, url)
                break
        except Exception as e:
            logging.error(f"[OPTION CANDLES EXCEPTION] token={symboltoken} | attempt={attempt} | {e}")
        
        if attempt < 3:
            time.sleep(delays[attempt - 1])
            
    return pd.DataFrame()


def get_option_token_symbol(index_name: str, atm_strike: int, opt_type: str) -> tuple:
    import order_manager
    key = f"{index_name.upper()}_{int(atm_strike)}_{opt_type.upper()}"
    with order_manager.instrument_map_lock:
        entry = order_manager.instrument_map.get(key)
    if entry is None:
        step = 50 if index_name.upper() == "NIFTY" else 100
        fallback_key = order_manager._find_closest_strike(index_name.upper(), int(atm_strike), step, opt_type.upper())
        if fallback_key:
            with order_manager.instrument_map_lock:
                entry = order_manager.instrument_map.get(fallback_key)
    if entry:
        return entry["token"], entry["symbol"]
    return None, None


def evaluate_strategy_three_intrabar(
    index_name: str,
    live_ltp: float,
    ist_now: datetime.datetime | None = None,
) -> dict | None:
    """
    Atomically evaluate Strategy 3 intrabar breakout under `market_cache_lock`,
    publish/clear shared signals & setups, and flush logs after releasing the lock.
    """
    idx = (index_name or "NIFTY").upper()
    now_dt = ist_now or datetime.datetime.now(pytz.timezone("Asia/Kolkata"))
    buffered_logs: list[str] = []
    published_sig = None

    with market_cache_lock:
        s3_state = STRATEGY_THREE_STATE.get(idx)
        if s3_state and s3_state.get("active_setup") is not None:
            t_s3_b = time.perf_counter()
            s3_sig = strategy_three.check_next_candle_breakout(
                idx,
                s3_state,
                float(live_ltp),
                now_ist=now_dt,
                log_fn=buffered_logs.append,
            )
            if s3_sig is not None:
                data_fresh, fresh_reason = is_market_data_fresh(idx)
                if data_fresh:
                    s3_sig["signal_ts_ist"] = config.format_ist_timestamp()
                    s3_sig["breakout_to_signal_ms"] = round((time.perf_counter() - t_s3_b) * 1000.0, 2)
                    SHARED_SIGNALS[idx]["strategy_three"] = s3_sig
                    published_sig = s3_sig
                else:
                    buffered_logs.append(
                        f"⚠️ Skipped Strategy Three intrabar breakout — stale data ({fresh_reason})"
                    )
                SHARED_SETUPS[idx]["strategy_three"] = None
            elif s3_state.get("active_setup") is None:
                SHARED_SETUPS[idx]["strategy_three"] = None

    if published_sig is not None:
        notify_signal_event(idx)

    for msg in buffered_logs:
        broadcast_strategy_three_log(f"[{idx}] {msg}")
    return published_sig


def broadcast_strategy_three_log(message: str) -> None:
    ts_msg = config.ensure_ist_timestamp(message)
    logging.info(f"[STRATEGY THREE] {ts_msg}")
    try:
        import main
        main.add_system_log(
            ts_msg,
            user_id="SYSTEM",
            category="STRATEGY_3",
            strategy="strategy_three",
        )
        with main.bot_lock:
            for u_id, bot_info in list(main.running_bots.items()):
                cfg = bot_info.get("config", {})
                if cfg.get("strategy") in ("strategy_three", "strategy_two_and_three"):
                    main.add_log(
                        u_id,
                        ts_msg,
                        category="STRATEGY_3",
                        strategy="strategy_three",
                        mirror_to_system=False,
                    )
    except Exception:
        pass

