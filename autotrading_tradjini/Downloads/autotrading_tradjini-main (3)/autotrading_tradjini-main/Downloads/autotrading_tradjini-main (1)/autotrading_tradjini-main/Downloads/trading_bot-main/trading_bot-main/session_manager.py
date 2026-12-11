"""
session_manager.py
------------------
Production-grade broker session manager backed by Supabase — BYOK model.

Each user's broker session stores their own api_key, client_id, and
access_token independently.  No global shared state.

broker_sessions table columns required:
    user_id, broker_name, api_key, client_id, access_token,
    token_created_at, is_active
"""

import json
import os
import threading
import logging
import time
from supabase_client import supabase, supabase_retry, safe_write_row

local_runtime_state: dict = {}
_lock = threading.Lock()

_last_login_attempt: dict[str, float] = {}
_rate_lock = threading.Lock()

_auto_login_locks: dict[str, threading.Lock] = {}
_auto_login_locks_guard = threading.Lock()
_auto_login_last_result: dict[str, dict] = {}
AUTO_LOGIN_COOLDOWN_SECONDS = 30

_TRADING_MODE_CACHE: dict[str, str] = {}
_trading_mode_lock = threading.Lock()
_TRADING_MODE_FALLBACK_FILE = os.path.join(os.path.dirname(__file__), ".trading_modes_cache.json")

LOGIN_COOLDOWN_SECONDS = 60

# ── In-memory session cache ─────────────────────────────────
SESSION_CACHE: dict[str, dict] = {}
SESSION_CACHE_TTL = 300  # 5 minutes
_session_cache_lock = threading.Lock()


def _mask(value: str) -> str:
    if not value or len(value) < 9:
        return "****"
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


# ── Rate limiter ──────────────────────────────────────────────────────────────

def can_attempt_login(user_id: str) -> tuple[bool, float]:
    with _rate_lock:
        last = _last_login_attempt.get(user_id, 0.0)
        elapsed = time.time() - last
        if elapsed >= LOGIN_COOLDOWN_SECONDS:
            return True, 0.0
        return False, round(LOGIN_COOLDOWN_SECONDS - elapsed, 1)


def record_login_attempt(user_id: str) -> None:
    with _rate_lock:
        _last_login_attempt[user_id] = time.time()


def clear_login_failure_state(user_id: str) -> None:
    """Clear previous failure/cooldown state (e.g. after manual login or admin approval)."""
    with _rate_lock:
        _last_login_attempt.pop(user_id, None)
    _auto_login_last_result.pop(user_id, None)


def evict_user_session_cache(user_id: str) -> None:
    """Immediately drop in-memory cached broker session for user_id."""
    with _session_cache_lock:
        SESSION_CACHE.pop(user_id, None)


# ── Broker session CRUD ───────────────────────────────────────────────────────

def create_user_session(
    user_id: str,
    api_key: str,
    client_id: str,
    access_token: str,
) -> None:
    """
    Upsert the user's broker session in Supabase.
    Stores api_key, client_id, and access_token per user.
    """
    try:
        data = {
            "user_id":          user_id,
            "broker_name":      "tradejini",
            "api_key":          api_key,
            "client_id":        client_id,
            "access_token":     access_token,
            "is_active":        True,
            "token_created_at": "now()",
        }

        # Check if exists
        existing = (
            supabase.table("broker_sessions")
            .select("id")
            .eq("user_id", user_id)
            .execute()
        )

        if existing.data:
            supabase.table("broker_sessions").update(data).eq("user_id", user_id).execute()
        else:
            supabase.table("broker_sessions").insert(data).execute()

        # Populate in-memory cache
        with _session_cache_lock:
            SESSION_CACHE[user_id] = {
                "api_key":       api_key,
                "access_token":  access_token,
                "client_id":     client_id,
                "_cached_at":    time.time(),
            }

        logging.info(
            f"[SESSION] Session created/updated | User: {user_id} | Client: {client_id} | Session Status: Active"
        )

    except Exception as exc:
        logging.error(f"[SESSION_MANAGER] Failed to create session for {user_id}: {exc}")


def get_user_session(user_id: str) -> dict | None:
    """
    Retrieve the active broker session — checks account approval first,
    then SESSION_CACHE, then falls back to Supabase (with retry).
    Returns {api_key, access_token, client_id} or None.
    """
    if not is_account_approved(user_id):
        evict_user_session_cache(user_id)
        return None

    now = time.time()

    # ── Check in-memory cache ─────────────────────────────────
    with _session_cache_lock:
        cached = SESSION_CACHE.get(user_id)
        if cached is not None:
            age = now - cached.get("_cached_at", 0)
            if age < SESSION_CACHE_TTL:
                logging.info(f"[CACHE HIT] Session for user {user_id} (age={age:.0f}s)")
                return {
                    "api_key":       cached["api_key"],
                    "access_token":  cached["access_token"],
                    "client_id":     cached.get("client_id", ""),
                }
            else:
                logging.info(f"[CACHE EXPIRED] Session for user {user_id} (age={age:.0f}s)")

    # ── Fallback to Supabase with retry ────────────────────────
    from supabase_client import supabase_retry
    try:
        res = supabase_retry(
            lambda: supabase.table("broker_sessions")
            .select("api_key, access_token, client_id")
            .eq("user_id", user_id)
            .eq("is_active", True)
            .execute()
        )
        if res and res.data:
            session = res.data[0]
            if session.get("api_key") and session.get("access_token"):
                # Populate cache
                with _session_cache_lock:
                    SESSION_CACHE[user_id] = {
                        "api_key":       session["api_key"],
                        "access_token":  session["access_token"],
                        "client_id":     session.get("client_id", ""),
                        "_cached_at":    now,
                    }
                logging.info(f"[CACHE MISS] Session loaded from Supabase for user {user_id}")
                return {
                    "api_key":       session["api_key"],
                    "access_token":  session["access_token"],
                    "client_id":     session.get("client_id", ""),
                }
            else:
                logging.warning(f"[SESSION] Incomplete session for User: {user_id}")
        return None
    except Exception as exc:
        logging.error(f"[SESSION_MANAGER] Failed to get session for {user_id}: {exc}")
        return None


def invalidate_user_session(user_id: str, reason: str = "MANUAL") -> None:
    """Mark a user's broker session as inactive."""
    try:
        supabase.table("broker_sessions").update({"is_active": False}).eq("user_id", user_id).execute()
    except Exception as exc:
        logging.error(f"[SESSION_MANAGER] Failed to invalidate session in Supabase for {user_id}: {exc}")
    # Always clear cache regardless of DB success
    with _session_cache_lock:
        SESSION_CACHE.pop(user_id, None)
    with _lock:
        local_runtime_state.pop(user_id, None)
    logging.info(f"[SESSION] Session invalidated | User: {user_id} | Reason: {reason}")


def delete_user_session(user_id: str) -> None:
    invalidate_user_session(user_id, reason="DELETE")


def has_session(user_id: str) -> bool:
    return get_user_session(user_id) is not None


# ── Runtime State (setup candle — local only) ─────────────────────────────────

def set_setup(user_id: str, setup_data: dict) -> None:
    with _lock:
        if user_id not in local_runtime_state:
            local_runtime_state[user_id] = {}
        local_runtime_state[user_id]["setup"] = setup_data


def get_setup(user_id: str) -> dict | None:
    with _lock:
        state = local_runtime_state.get(user_id)
        return state.get("setup") if state else None


def clear_setup(user_id: str) -> None:
    with _lock:
        if user_id in local_runtime_state:
            local_runtime_state[user_id]["setup"] = None


def _get_auto_login_lock(user_id: str) -> threading.Lock:
    with _auto_login_locks_guard:
        if user_id not in _auto_login_locks:
            _auto_login_locks[user_id] = threading.Lock()
        return _auto_login_locks[user_id]


def attempt_broker_auto_login(user_id: str) -> bool:
    """
    Load credentials from database, perform complete Tradejini login flow,
    save new broker session to DB, and return success status.
    If login fails or credentials missing, disable trading for that user.
    Protected by a per-user lock and cooldown to prevent concurrent TOTP logins.
    """
    from tradejini_login import login_tradejini

    user_lock = _get_auto_login_lock(user_id)
    with user_lock:
        acct_status = get_account_status(user_id, force_refresh=True)
        if acct_status != "approved":
            evict_user_session_cache(user_id)
            logging.warning(
                f"[AUTO LOGIN BLOCKED] Account status is '{acct_status}' for user {user_id} — skipping broker login."
            )
            return False

        now = time.time()
        last_info = _auto_login_last_result.get(user_id)
        if last_info:
            age = now - last_info.get("ts", 0.0)
            if last_info.get("ok") and age < 15.0:
                # Another thread just refreshed the token moments ago
                if get_user_session(user_id) is not None:
                    return True
            elif not last_info.get("ok") and last_info.get("exhausted"):
                logging.warning(
                    f"[AUTO LOGIN STOPPED] Auto-login exhausted for {user_id} "
                    f"(last failure {age:.1f}s ago) — waiting for manual login or admin re-approval."
                )
                return False
            elif not last_info.get("ok") and age < AUTO_LOGIN_COOLDOWN_SECONDS:
                logging.warning(
                    f"[AUTO LOGIN COOLDOWN] Skipping auto-login for {user_id} "
                    f"(last failure {age:.1f}s ago)"
                )
                return False

        try:
            # Load from broker_configs
            res = supabase_retry(
                lambda: supabase.table("broker_configs").select("*").eq("user_id", user_id).execute()
            )
            if not res.data:
                logging.error(
                    f"[AUTO LOGIN FAILED]\n\n"
                    f"User: {user_id}\n\n"
                    f"Reason:\n"
                    f"Broker configuration missing"
                )
                _auto_login_last_result[user_id] = {"ok": False, "ts": time.time(), "exhausted": True}
                _disable_trading(user_id)
                return False

            cfg = res.data[0]
            client_id = cfg.get("client_id")
            api_key = cfg.get("api_key")
            totp_secret = cfg.get("totp_secret")
            trading_pin = cfg.get("trading_pin")

            # Validation checks
            missing = []
            if not client_id:
                missing.append("client_id")
            if not api_key:
                missing.append("api_key")
            if not totp_secret:
                missing.append("totp_secret")
            if not trading_pin:
                missing.append("trading_pin")

            if missing:
                name_map = {
                    "client_id": "Client ID",
                    "api_key": "API Key",
                    "totp_secret": "TOTP",
                    "trading_pin": "Trading PIN"
                }
                logging.error(
                    f"[AUTO LOGIN FAILED]\n\n"
                    f"Missing credential:\n"
                    f"{missing[0]}"
                )
                logging.error(
                    f"[AUTO LOGIN FAILED]\n\n"
                    f"User: {user_id}\n\n"
                    f"Reason:\n"
                    f"{name_map[missing[0]]} missing"
                )
                _auto_login_last_result[user_id] = {"ok": False, "ts": time.time(), "exhausted": True}
                _disable_trading(user_id)
                return False

            logging.info(
                f"[AUTO LOGIN]\n\n"
                f"User: {user_id}\n\n"
                f"Using stored credentials:\n"
                f"Client ID ✔\n"
                f"API Key ✔\n"
                f"TOTP ✔\n"
                f"Trading PIN ✔"
            )

            print(f"[AUTO LOGIN]\nUser: {user_id}\nUsing Stored Broker Credentials", flush=True)

            # Login (max 3 attempts for network/5xx, 0 retries for 401/4xx/block)
            token, err_msg, is_blocked = login_tradejini(
                api_key,
                client_id,
                trading_pin,
                totp_secret,
                should_continue_fn=lambda: is_account_approved(user_id, force_refresh=True),
            )

            if is_blocked:
                logging.critical(f"[AUTO LOGIN BLOCKED] Account blocked for User: {user_id} | Reason: {err_msg}")
                _auto_login_last_result[user_id] = {"ok": False, "ts": time.time(), "exhausted": True}
                _disable_trading(user_id)
                return False

            if not token:
                logging.error(
                    f"[AUTO LOGIN FAILED]\n\n"
                    f"User: {user_id}\n\n"
                    f"Reason:\n"
                    f"{err_msg or 'Unknown login error'}"
                )
                _auto_login_last_result[user_id] = {"ok": False, "ts": time.time(), "exhausted": True}
                _disable_trading(user_id)
                return False

            # Invalidate stale cache entry and clear prior failure state
            with _session_cache_lock:
                SESSION_CACHE.pop(user_id, None)
            clear_login_failure_state(user_id)

            # Save session
            normalized_client_id = client_id.strip().upper()
            create_user_session(user_id, api_key.strip(), normalized_client_id, token)
            _auto_login_last_result[user_id] = {"ok": True, "ts": time.time(), "exhausted": False}

            logging.info(
                f"[SESSION REFRESH SUCCESS]\n\n"
                f"User: {user_id}\n\n"
                f"New broker session created"
            )

            print(f"[SESSION REFRESH SUCCESS]\nUser: {user_id}", flush=True)
            return True

        except Exception as exc:
            logging.error(
                f"[AUTO LOGIN FAILED]\n\n"
                f"User: {user_id}\n\n"
                f"Reason:\n"
                f"{exc}"
            )
            _auto_login_last_result[user_id] = {"ok": False, "ts": time.time(), "exhausted": True}
            _disable_trading(user_id)
            return False


def trigger_broker_login_for_approved_user(user_id: str) -> bool:
    """
    Called when admin approves/unblocks an account:
    clears prior login failure/cooldown state and initiates broker login
    if no valid session exists and credentials are configured.
    """
    clear_login_failure_state(user_id)
    if not is_account_approved(user_id, force_refresh=True):
        return False
    if get_user_session(user_id) is not None:
        return True
    try:
        res = supabase_retry(
            lambda: supabase.table("broker_configs").select("user_id").eq("user_id", user_id).limit(1).execute()
        )
        if not res or not res.data:
            return False
    except Exception:
        return False
    return attempt_broker_auto_login(user_id)


def _disable_trading(user_id: str):
    """
    Disable trading for the user: stop their bot thread and set bot_running = False in DB.
    """
    from main import running_bots
    bot = running_bots.get(user_id)
    if bot:
        bot["config"]["stop_requested"] = True
        
    try:
        supabase.table("users").update({"bot_running": False}).eq("user_id", user_id).execute()
        update_cached_user_status(user_id, bot_running=False)
        logging.info(f"[AUTO LOGIN] Trading disabled and bot stopped for User: {user_id}")
    except Exception as exc:
        logging.error(f"[AUTO LOGIN] Failed to update users table to stop bot: {exc}")

# ── Central User Status Caching ─────────────────────────────────────────────

USER_STATUS_CACHE: dict[str, dict] = {}
user_status_lock = threading.Lock()
ACCOUNT_STATUS_CACHE_TTL = 10.0
_status_sync_started = False
_status_sync_lock = threading.Lock()


def get_account_status(
    user_id: str,
    force_refresh: bool = False,
    ttl: float = ACCOUNT_STATUS_CACHE_TTL,
) -> str:
    """
    Centralized account-status validation.
    Reads from a short-lived cache (10s) and refreshes from Supabase `users.status`.
    Returns 'approved', 'pending', 'blocked', or 'unknown'.
    """
    if not user_id:
        return "unknown"

    now = time.time()
    if not force_refresh:
        with user_status_lock:
            cached = USER_STATUS_CACHE.get(user_id)
            if cached and (now - float(cached.get("_fetched_at", 0.0))) < ttl:
                return str(cached.get("status") or "unknown").strip().lower()

    try:
        res = supabase_retry(
            lambda: supabase.table("users")
            .select("status, bot_running")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if res and res.data:
            row = res.data[0]
            st = str(row.get("status") or "pending").strip().lower()
            bot_running = bool(row.get("bot_running", False))
            with user_status_lock:
                USER_STATUS_CACHE[user_id] = {
                    "status": st,
                    "bot_running": bot_running,
                    "local_update_time": USER_STATUS_CACHE.get(user_id, {}).get("local_update_time", 0.0),
                    "_fetched_at": now,
                }
            return st
        return "unknown"
    except Exception as exc:
        logging.warning(f"[ACCOUNT STATUS] Supabase check failed for {user_id}: {exc}")
        with user_status_lock:
            cached = USER_STATUS_CACHE.get(user_id)
            if cached and cached.get("status"):
                return str(cached["status"]).strip().lower()
        return "unknown"


def is_account_approved(user_id: str, force_refresh: bool = False) -> bool:
    """Return True ONLY when the user's account status is 'approved'."""
    return get_account_status(user_id, force_refresh=force_refresh) == "approved"


def get_cached_user_status(user_id: str) -> dict | None:
    with user_status_lock:
        return USER_STATUS_CACHE.get(user_id)


def update_cached_user_status(user_id: str, status: str | None = None, bot_running: bool | None = None) -> None:
    now = time.time()
    with user_status_lock:
        if user_id not in USER_STATUS_CACHE:
            USER_STATUS_CACHE[user_id] = {
                "status": "pending",
                "bot_running": False,
                "local_update_time": 0.0,
                "_fetched_at": 0.0,
            }
        if status is not None:
            USER_STATUS_CACHE[user_id]["status"] = str(status).strip().lower()
        if bot_running is not None:
            USER_STATUS_CACHE[user_id]["bot_running"] = bot_running
        USER_STATUS_CACHE[user_id]["local_update_time"] = now
        USER_STATUS_CACHE[user_id]["_fetched_at"] = now

def start_user_status_sync_loop():
    global _status_sync_started
    with _status_sync_lock:
        if not _status_sync_started:
            t = threading.Thread(target=_user_status_sync_loop, daemon=True)
            t.start()
            _status_sync_started = True
            logging.info("[USER_STATUS_SYNC] Started user status sync background thread.")

def _user_status_sync_loop():
    from supabase_client import supabase_retry
    while True:
        try:
            res = supabase_retry(
                lambda: supabase.table("users").select("user_id, status, bot_running").execute()
            )
            if res and res.data:
                new_cache = {}
                for row in res.data:
                    u_id = row.get("user_id")
                    if u_id:
                        new_cache[u_id] = {
                            "status": row.get("status"),
                            "bot_running": row.get("bot_running", False)
                        }
                with user_status_lock:
                    # Remove deleted users from cache
                    keys_to_remove = [uid for uid in USER_STATUS_CACHE if uid not in new_cache]
                    for uid in keys_to_remove:
                        USER_STATUS_CACHE.pop(uid, None)
                    
                    # Update cache selectively, respecting recent local updates
                    now = time.time()
                    for uid, db_val in new_cache.items():
                        cached_val = USER_STATUS_CACHE.get(uid)
                        if cached_val is not None:
                            # Only overwrite status and bot_running if no local update occurred in the last 15 seconds
                            if now - cached_val.get("local_update_time", 0.0) > 15.0:
                                USER_STATUS_CACHE[uid]["status"] = str(db_val["status"] or "pending").strip().lower()
                                USER_STATUS_CACHE[uid]["bot_running"] = db_val["bot_running"]
                                USER_STATUS_CACHE[uid]["_fetched_at"] = now
                        else:
                            # New user
                            USER_STATUS_CACHE[uid] = {
                                "status": str(db_val["status"] or "pending").strip().lower(),
                                "bot_running": db_val["bot_running"],
                                "local_update_time": 0.0,
                                "_fetched_at": now,
                            }
                        if USER_STATUS_CACHE[uid]["status"] != "approved":
                            evict_user_session_cache(uid)
        except Exception as e:
            logging.error(f"[USER_STATUS_SYNC] Error in user status sync: {e}")
        time.sleep(20)


# ── Per-User Trading Mode (BUYER / SELLER) Persistence ──────────────────────

def normalize_trading_mode(mode: str | None) -> str:
    val = str(mode or "BUYER").strip().upper()
    return "SELLER" if val == "SELLER" else "BUYER"


def _read_trading_mode_fallback(user_id: str) -> str | None:
    try:
        if os.path.exists(_TRADING_MODE_FALLBACK_FILE):
            with open(_TRADING_MODE_FALLBACK_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and user_id in data:
                    return normalize_trading_mode(data[user_id])
    except Exception:
        pass
    return None


def _write_trading_mode_fallback(user_id: str, mode: str) -> None:
    try:
        data = {}
        if os.path.exists(_TRADING_MODE_FALLBACK_FILE):
            with open(_TRADING_MODE_FALLBACK_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
        data[user_id] = mode
        with open(_TRADING_MODE_FALLBACK_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as exc:
        logging.warning(f"[TRADING_MODE] Fallback file write failed: {exc}")


def get_user_trading_mode(user_id: str) -> str:
    """
    Fetch user's persisted trading mode ('BUYER' or 'SELLER').
    Reads from Supabase `users` / `bot_configs` and falls back safely.
    """
    if not user_id:
        return "BUYER"

    with _trading_mode_lock:
        if user_id in _TRADING_MODE_CACHE:
            return _TRADING_MODE_CACHE[user_id]

    mode = None
    try:
        res = supabase_retry(
            lambda: supabase.table("users").select("*").eq("user_id", user_id).limit(1).execute()
        )
        if res and res.data and "trading_mode" in res.data[0] and res.data[0].get("trading_mode"):
            mode = normalize_trading_mode(res.data[0]["trading_mode"])
    except Exception as exc:
        logging.warning(f"[TRADING_MODE] Error reading users.trading_mode for {user_id}: {exc}")

    if mode is None:
        try:
            res_cfg = supabase_retry(
                lambda: supabase.table("bot_configs").select("*").eq("user_id", user_id).limit(1).execute()
            )
            if res_cfg and res_cfg.data and "trading_mode" in res_cfg.data[0] and res_cfg.data[0].get("trading_mode"):
                mode = normalize_trading_mode(res_cfg.data[0]["trading_mode"])
        except Exception:
            pass

    if mode is None:
        mode = _read_trading_mode_fallback(user_id) or "BUYER"

    with _trading_mode_lock:
        _TRADING_MODE_CACHE[user_id] = mode
    return mode


def set_user_trading_mode(user_id: str, trading_mode: str) -> str:
    """
    Persist user's trading mode ('BUYER' or 'SELLER') across Supabase and local cache.
    """
    mode = normalize_trading_mode(trading_mode)
    with _trading_mode_lock:
        _TRADING_MODE_CACHE[user_id] = mode

    _write_trading_mode_fallback(user_id, mode)

    try:
        safe_write_row(
            "users",
            lambda p: supabase.table("users").update(p).eq("user_id", user_id).execute() if p else None,
            {"trading_mode": mode},
        )
    except Exception as exc:
        logging.warning(f"[TRADING_MODE] Failed updating users.trading_mode for {user_id}: {exc}")

    try:
        safe_write_row(
            "bot_configs",
            lambda p: supabase.table("bot_configs").update(p).eq("user_id", user_id).execute() if p else None,
            {"trading_mode": mode},
        )
    except Exception as exc:
        logging.warning(f"[TRADING_MODE] Failed updating bot_configs.trading_mode for {user_id}: {exc}")

    logging.info(f"[TRADING_MODE] Saved trading_mode={mode} for user={user_id}")
    return mode


