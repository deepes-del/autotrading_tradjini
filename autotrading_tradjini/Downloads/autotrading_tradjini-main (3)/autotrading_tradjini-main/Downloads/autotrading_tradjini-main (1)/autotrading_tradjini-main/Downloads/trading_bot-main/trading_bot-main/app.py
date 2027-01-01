"""
app.py  –  FastAPI backend for the Tradejini multi-user trading platform.
"""

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from auth import (
    register_user, 
    login_user, 
    create_app_session, 
    validate_app_session, 
    deactivate_app_session
)
from tradejini_login import login_tradejini
from session_manager import (
    create_user_session,
    get_user_session,
    delete_user_session,
    invalidate_user_session,
    has_session,
    can_attempt_login,
    record_login_attempt,
    get_user_trading_mode,
    set_user_trading_mode,
    normalize_trading_mode,
    get_account_status,
    is_account_approved,
    clear_login_failure_state,
    evict_user_session_cache,
    trigger_broker_login_for_approved_user,
)
import os
import time
import logging
import threading
from datetime import datetime, timezone
from supabase_client import supabase, supabase_retry, safe_write_row

# Suppress noisy access logs for the /logs polling endpoint
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

app = FastAPI()

# Admin sessions are now persisted in app_sessions table as well.

# ──────────────────────────────────────────────────────────────
# Static page
# ──────────────────────────────────────────────────────────────

@app.get("/")
def home():
    file_path = os.path.join(os.path.dirname(__file__), "index.html")
    return FileResponse(file_path)

@app.get("/admin")
def admin_page():
    file_path = os.path.join(os.path.dirname(__file__), "admin.html")
    return FileResponse(file_path)


@app.get("/manifest.json")
def pwa_manifest():
    file_path = os.path.join(os.path.dirname(__file__), "manifest.json")
    return FileResponse(file_path, media_type="application/manifest+json")


@app.get("/admin-manifest.json")
def admin_pwa_manifest():
    file_path = os.path.join(os.path.dirname(__file__), "admin-manifest.json")
    return FileResponse(file_path, media_type="application/manifest+json")


@app.get("/sw.js")
def pwa_service_worker():
    file_path = os.path.join(os.path.dirname(__file__), "sw.js")
    return FileResponse(file_path, media_type="application/javascript")


@app.get("/static/icons/{icon_name}")
def pwa_icon(icon_name: str):
    safe_name = os.path.basename(icon_name)
    file_path = os.path.join(os.path.dirname(__file__), "static", "icons", safe_name)
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Icon not found")
    return FileResponse(file_path, media_type="image/png")


# ──────────────────────────────────────────────────────────────
# Platform auth  (Supabase)
# ──────────────────────────────────────────────────────────────

class RegisterRequest(BaseModel):
    name: str
    age: int
    occupation: str
    phone: str
    password: str

class LoginRequest(BaseModel):
    user_id: str
    password: str

class BrokerCredentials(BaseModel):
    session_token: str
    password: str | None = None       # Trading PIN — backend only, never logged
    api_key: str | None = None
    client_id: str | None = None
    totp_secret: str | None = None

class BrokerConfigRequest(BaseModel):
    session_token: str
    api_key: str | None = None
    client_id: str | None = None
    totp_secret: str | None = None
    trading_pin: str | None = None

class BotConfig(BaseModel):
    session_token: str
    strategy: str = "strategy_one"
    mode: str = "default"
    trading_mode: str | None = None
    risk_reward_ratio: str = "1:2"
    sl_protection_mode: str = "INDEX_ONLY"
    sl: int = 25
    target: int = 50
    index: str = "NIFTY"
    lots: int = 1

class TradingModeRequest(BaseModel):
    session_token: str
    trading_mode: str

class StopBotRequest(BaseModel):
    session_token: str

class AdminLoginReq(BaseModel):
    username: str
    password: str

class AdminActionReq(BaseModel):
    admin_token: str
    user_id: str


class AdminExitReq(BaseModel):
    admin_token: str
    user_id: str
    trade_id: str | int | None = None


class AdminExitAllReq(BaseModel):
    admin_token: str


class AdminUpdateUserConfigReq(BaseModel):
    admin_token: str
    user_id: str
    password: str | None = None
    api_key: str | None = None
    client_id: str | None = None
    totp_secret: str | None = None
    trading_pin: str | None = None

@app.post("/register")
def register(req: RegisterRequest):
    return register_user(
        req.name,
        req.age,
        req.occupation,
        req.phone,
        req.password
    )


@app.post("/login")
def login(req: LoginRequest):
    user = login_user(req.user_id, req.password)

    if user:
        # Create a persistent session in Supabase
        session_token = create_app_session(user["user_id"])
        if session_token:
            logging.info(f"[AUTH] Login successful for {user['user_id']}")
            return {"status": "success", "session_token": session_token}
        else:
            return {"error": "Failed to create session"}

    return {"error": "Invalid credentials"}


@app.post("/logout")
def logout(req: StopBotRequest):
    deactivate_app_session(req.session_token)
    return {"status": "success"}


# ──────────────────────────────────────────────────────────────
# Broker connection  (Tradejini)
# ──────────────────────────────────────────────────────────────

@app.get("/broker-config")
def get_broker_config(session_token: str):
    """Fetch masked broker configuration (Persistent BYOK details)."""
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid session"}
    
    try:
        logging.info(f"[BROKER_CONFIG_FETCH] Fetching config for user_id={user_id}")
        res = supabase.table("broker_configs").select("*").eq("user_id", user_id).execute()
        if not res.data:
            return {"configured": False}
        
        cfg = res.data[0]
        
        def mask_api(val):
            if not val or len(val) < 8: return "****"
            return f"{val[:4]}****{val[-3:]}"

        def mask_client(val):
            if not val or len(val) < 4: return "***"
            return f"{val[:3]}***"

        return {
            "configured": True,
            "api_key": mask_api(cfg["api_key"]),
            "client_id": mask_client(cfg["client_id"]),
            "totp_secret": "****", # Masked for UI
            "trading_pin": "****", # Masked for UI
            "totp_configured": True,
            "updated_at": cfg["updated_at"]
        }
    except Exception as e:
        logging.error(f"[CONFIG] Fetch error: {e}")
        return {"error": str(e)}

@app.post("/api/broker/save")
def update_broker_config(req: BrokerConfigRequest):
    """Update/Insert persistent broker credentials (BYOK)."""
    user_id = validate_app_session(req.session_token)
    if not user_id:
        return {"error": "Invalid session"}
    
    try:
        # Fetch existing config to allow partial updates
        existing = supabase.table("broker_configs").select("*").eq("user_id", user_id).execute()
        cfg = existing.data[0] if existing.data else {}

        api_key = req.api_key.strip() if req.api_key else cfg.get("api_key")
        client_id = req.client_id.strip().upper() if req.client_id else cfg.get("client_id")
        totp_secret = req.totp_secret.strip() if req.totp_secret else cfg.get("totp_secret")
        trading_pin = req.trading_pin.strip() if req.trading_pin else cfg.get("trading_pin")

        if not (api_key and client_id and totp_secret and trading_pin):
            return {"error": "All fields are required for initial setup."}

        data = {
            "user_id":     user_id,
            "broker_name": "tradejini",
            "api_key":     api_key,
            "client_id":   client_id,
            "totp_secret": totp_secret,
            "trading_pin": trading_pin,
            "updated_at":  datetime.now(timezone.utc).isoformat()
        }
        
        # Explicit on_conflict for clarity, using dict as requested
        res = supabase.table("broker_configs").upsert(data, on_conflict="user_id").execute()
        
        # Security: Invalidate current broker session
        invalidate_user_session(user_id, reason="CREDENTIALS_UPDATED")
        
        if existing.data:
            logging.info(f"[BROKER_CONFIG_UPDATE] Successfully updated broker config for user_id={user_id}")
        else:
            logging.info(f"[BROKER_CONFIG_SAVE] Successfully inserted broker config for user_id={user_id}")
            
        return {"status": "success", "message": "Broker settings saved successfully."}
    except Exception as e:
        logging.error(f"[CONFIG] Update error for {user_id}: {str(e)}")
        return {"error": f"Database error: {str(e)}"}

@app.post("/connect-broker")
def connect_broker(creds: BrokerCredentials):
    """
    Connect to broker using either provided or stored credentials.
    """
    from error_logger import log_error

    user_id = validate_app_session(creds.session_token)
    if not user_id:
        return {"error": "Invalid or expired platform session."}

    acct_status = get_account_status(user_id, force_refresh=True)
    if acct_status != "approved":
        return {"error": f"Account is {acct_status}. Admin approval is required before connecting broker."}

    allowed, wait_secs = can_attempt_login(user_id)
    if not allowed:
        return {"error": f"Please wait {wait_secs} seconds."}

    record_login_attempt(user_id)

    # ── Fetch stored credentials if missing ────────────────────────────
    api_key = creds.api_key
    client_id = creds.client_id
    totp_secret = creds.totp_secret
    trading_pin = creds.password.strip() if creds.password else None

    if not (api_key and client_id and totp_secret and trading_pin):
        try:
            res = supabase.table("broker_configs").select("*").eq("user_id", user_id).execute()
            if not res.data:
                return {"error": "Broker not configured. Please save settings first."}
            cfg = res.data[0]
            api_key = api_key or cfg.get("api_key")
            client_id = client_id or cfg.get("client_id")
            totp_secret = totp_secret or cfg.get("totp_secret")
            trading_pin = trading_pin or cfg.get("trading_pin")
        except Exception as e:
            return {"error": f"Failed to fetch stored config: {e}"}

    if not trading_pin:
        return {"error": "Trading PIN is missing. Please save settings first."}

    logging.info(f"[BROKER_LOGIN] Connect request | user={user_id} | client={client_id}")

    # ── Call Tradejini login ───────────────────────────────────────────────
    token, err_msg, is_blocked = login_tradejini(
        api_key,
        client_id,
        trading_pin,
        totp_secret,
        should_continue_fn=lambda: is_account_approved(user_id, force_refresh=True),
    )

    if is_blocked:
        invalidate_user_session(user_id, reason="ACCOUNT_BLOCKED")
        log_error(user_id, "ACCOUNT_BLOCKED", err_msg or "Blocked", severity="CRITICAL")
        return {"error": "Account blocked. Contact support."}

    if not token:
        log_error(user_id, "BROKER_LOGIN_FAILED", err_msg or "Unknown", severity="ERROR")
        return {"error": f"Login failed: {err_msg}"}

    # ── Success ──────────────────────────────────────────────────────────
    clear_login_failure_state(user_id)
    normalized_client_id = client_id.strip().upper()
    create_user_session(user_id, api_key.strip(), normalized_client_id, token)

    # Store all credentials securely in broker_configs
    try:
        data = {
            "user_id":     user_id,
            "broker_name": "tradejini",
            "api_key":     api_key.strip(),
            "client_id":   normalized_client_id,
            "totp_secret": totp_secret.strip(),
            "trading_pin": trading_pin.strip(),
            "updated_at":  datetime.now(timezone.utc).isoformat()
        }
        supabase.table("broker_configs").upsert(data, on_conflict="user_id").execute()
        # Custom required log message
        print(f"[BROKER CONNECTED]\nUser: {user_id}\nTrading PIN Stored: YES", flush=True)
    except Exception as e:
        logging.error(f"Failed to persist broker credentials in broker_configs: {e}")


    return {"status": "Broker connected successfully", "user_id": user_id}


# ──────────────────────────────────────────────────────────────
# Broker login diagnostic  (auth test only — no strategy)
# ──────────────────────────────────────────────────────────────

class TestBrokerLoginRequest(BaseModel):
    session_token: str
    api_key: str         # User's own Tradejini API key (BYOK)
    client_id: str
    password: str        # Trading PIN
    totp_secret: str     # TOTP secret

@app.post("/test-broker-login")
def test_broker_login(req: TestBrokerLoginRequest):
    """
    Diagnostic endpoint: test Tradejini credentials safely.

    - Does NOT start the strategy.
    - Does NOT place orders.
    - Does NOT store a broker session.
    - Does NOT start LTP or candle polling.
    - Rate-limited: 60 seconds between attempts per user.

    Use this to verify credentials before using /connect-broker.
    """
    from error_logger import log_error

    user_id = validate_app_session(req.session_token)
    if not user_id:
        return {"error": "Invalid or expired platform session. Please log in again."}

    acct_status = get_account_status(user_id, force_refresh=True)
    if acct_status != "approved":
        return {
            "success": False,
            "blocked": (acct_status == "blocked"),
            "message": f"Account is {acct_status}. Broker login is disabled.",
        }

    # Rate-limit check (same pool as /connect-broker to prevent abuse)
    allowed, wait_secs = can_attempt_login(user_id)
    if not allowed:
        return {"error": f"Please wait {wait_secs}s before testing again."}

    record_login_attempt(user_id)

    logging.info(f"[TEST_BROKER_LOGIN] user={user_id} | client={req.client_id.strip().upper()}")

    token, err_msg, is_blocked = login_tradejini(
        req.api_key, req.client_id, req.password, req.totp_secret
    )

    if is_blocked:
        log_error(user_id, "ACCOUNT_BLOCKED", err_msg or "Blocked", severity="CRITICAL")
        return {
            "success": False,
            "blocked": True,
            "message": "Account temporarily blocked due to incorrect attempts.",
        }

    if not token:
        return {
            "success": False,
            "blocked": False,
            "message": f"Login test failed: {err_msg}",
        }

    # Do NOT store the session here — this is a test only
    logging.info(f"[TEST_BROKER_LOGIN] SUCCESS for user={user_id} | credentials are valid")
    return {
        "success": True,
        "blocked": False,
        "message": "Credentials valid. Use /connect-broker to connect.",
    }



# ──────────────────────────────────────────────────────────────
# Bot control
# ──────────────────────────────────────────────────────────────

def update_bot_status(user_id: str, is_running: bool):
    from supabase_client import supabase_retry
    try:
        supabase_retry(
            lambda: supabase.table("users").update({"bot_running": is_running}).eq("user_id", user_id).execute()
        )
        import session_manager
        session_manager.update_cached_user_status(user_id, bot_running=is_running)
    except Exception as e:
        logging.error(f"Error updating bot status: {e}")

@app.get("/bot/status")
def bot_status(session_token: str):
    # 1. Validate app session from app_sessions table
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"status": "disconnected", "bot_running": False, "error": "Invalid session"}

    # 2. Fetch broker session from broker_sessions
    session = get_user_session(user_id)

    # 3. Fetch bot_running state and persisted trading_mode
    res = supabase_retry(
        lambda: supabase.table("users").select("bot_running").eq("user_id", user_id).execute()
    )
    bot_running = False
    if res and res.data:
        bot_running = res.data[0].get("bot_running", False)

    trading_mode = get_user_trading_mode(user_id)
    import broker_sync
    import data_fetcher
    import pending_orders
    sync_status = broker_sync.get_user_sync_status(user_id)
    md_health = data_fetcher.get_market_data_health()
    opt_select = data_fetcher.OPTION_SELECT_STATUS.get(user_id)
    pending_vis = pending_orders.format_pending_order_visibility(
        pending_orders.get_unresolved_pending_order(user_id)
    )

    if session:
        return {
            "status": "connected",
            "bot_running": bot_running,
            "client_id": session.get("client_id", "Unknown"),
            "trading_mode": trading_mode,
            "sync_status": sync_status,
            "market_data_health": md_health,
            "option_selection": opt_select,
            "pending_order": pending_vis,
        }

    return {
        "status": "disconnected",
        "bot_running": bot_running,
        "trading_mode": trading_mode,
        "sync_status": sync_status,
        "market_data_health": md_health,
        "option_selection": opt_select,
        "pending_order": pending_vis,
    }

@app.post("/start-bot")
def start_bot_api(config: BotConfig):
    from main import start_bot, parse_risk_reward_ratio, normalize_sl_protection_mode, normalize_strategy_selection
    import broker_sync
    import order_manager

    user_id = validate_app_session(config.session_token)
    if not user_id:
        return {"error": "Invalid platform session"}

    # Check if approved
    try:
        user_res = supabase.table("users").select("status").eq("user_id", user_id).execute()
        if not user_res.data or user_res.data[0]["status"] != "approved":
            return {"error": "User is not approved by admin. Cannot start bot."}
    except Exception:
        return {"error": "Failed to verify user status"}

    if not broker_sync.is_startup_recovery_ready():
        return {"error": "Startup recovery is in progress or database is unavailable. Trading entries are temporarily blocked."}

    if not has_session(user_id):
        return {"error": "Broker not connected. Call /connect-broker first."}

    trading_mode = (
        set_user_trading_mode(user_id, config.trading_mode)
        if config.trading_mode
        else get_user_trading_mode(user_id)
    )

    # Reconcile any existing open trades before starting so we recover rather than duplicate
    recovered_active = None
    try:
        broker_sync.reconcile_user_trades(user_id)
        open_res = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("*")
            .eq("user_id", user_id)
            .eq("status", "OPEN")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if open_res and open_res.data:
            recovered_active = broker_sync.build_active_trade_from_db_row(user_id, open_res.data[0])
    except Exception as exc:
        logging.warning(f"[START BOT] Pre-start reconcile warning for {user_id}: {exc}")

    rr_label, _ = parse_risk_reward_ratio(config.risk_reward_ratio)
    prot_mode = normalize_sl_protection_mode(config.sl_protection_mode)
    lot_size_used = order_manager.get_lot_size_for_symbol(config.index)
    total_qty = int(config.lots) * lot_size_used

    user_config = {
        "user_id": user_id,
        "strategy": normalize_strategy_selection(config.strategy),
        "mode": config.mode,
        "trading_mode": trading_mode,
        "risk_reward_ratio": rr_label,
        "sl_protection_mode": prot_mode,
        "sl": config.sl,
        "target": config.target,
        "index": config.index,
        "lots": config.lots,
        "lot_size_used": lot_size_used,
        "is_running": True,
        "stop_requested": False,
    }

    session = get_user_session(user_id)
    if not session:
        raise HTTPException(status_code=400, detail="Broker not connected. Please connect first.")

    # Synchronously update bot status to True in DB and cache BEFORE starting the thread
    update_bot_status(user_id, True)

    started = start_bot(user_id, user_config, recovered_active_trade=recovered_active)

    if started:
        return {
            "status": "Bot started",
            "user_id": user_id,
            "trading_mode": trading_mode,
            "risk_reward_ratio": rr_label,
            "sl_protection_mode": prot_mode,
            "lot_size": lot_size_used,
            "total_qty": total_qty,
        }
    else:
        # Revert status if bot failed to start
        update_bot_status(user_id, False)
        return {"error": "Bot is already running for this user"}


@app.post("/stop-bot")
def stop_bot_api(req: StopBotRequest):
    from main import running_bots

    user_id = validate_app_session(req.session_token)
    if not user_id:
        return {"error": "Invalid platform session"}

    if user_id in running_bots:
        running_bots[user_id]["config"]["stop_requested"] = True
        update_bot_status(user_id, False)
        return {"status": "Stop signal sent"}

    return {"error": "No running bot found for this user"}


# ──────────────────────────────────────────────────────────────
# Trading Mode (BUYER / SELLER) & Bot Config Persistence
# ──────────────────────────────────────────────────────────────

@app.get("/api/trading-mode")
def get_trading_mode_api(session_token: str):
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid session"}
    return {"status": "success", "trading_mode": get_user_trading_mode(user_id)}


@app.post("/api/trading-mode")
def save_trading_mode_api(req: TradingModeRequest):
    user_id = validate_app_session(req.session_token)
    if not user_id:
        return {"error": "Invalid session"}
    mode = set_user_trading_mode(user_id, req.trading_mode)
    # Also update live bot config if running
    from main import running_bots, bot_lock
    with bot_lock:
        if user_id in running_bots:
            running_bots[user_id]["config"]["trading_mode"] = mode
    return {"status": "success", "trading_mode": mode}


@app.get("/api/lot-size")
def get_lot_size_api(session_token: str, index: str = "NIFTY"):
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid session"}
    import order_manager
    idx = (index or "NIFTY").strip().upper()
    if idx not in ("NIFTY", "BANKNIFTY"):
        idx = "NIFTY"
    return {"status": "success", "index": idx, "lot_size": order_manager.get_lot_size_for_symbol(idx)}


@app.post("/api/bot-config/save")
def save_bot_config(config: BotConfig):
    user_id = validate_app_session(config.session_token)
    if not user_id:
        return {"error": "Invalid session"}

    try:
        from main import parse_risk_reward_ratio, normalize_sl_protection_mode, normalize_strategy_selection
        import order_manager
        trading_mode = (
            set_user_trading_mode(user_id, config.trading_mode)
            if config.trading_mode
            else get_user_trading_mode(user_id)
        )
        rr_label, _ = parse_risk_reward_ratio(config.risk_reward_ratio)
        prot_mode = normalize_sl_protection_mode(config.sl_protection_mode)
        lot_size_used = order_manager.get_lot_size_for_symbol(config.index)
        data = {
            "user_id": user_id,
            "index_name": config.index,
            "strategy_name": normalize_strategy_selection(config.strategy),
            "mode": config.mode,
            "trading_mode": trading_mode,
            "risk_reward_ratio": rr_label,
            "sl_protection_mode": prot_mode,
            "lot_size_used": lot_size_used,
            "sl_points": config.sl,
            "target_points": config.target,
            "lots": config.lots,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        safe_write_row(
            "bot_configs",
            lambda p: supabase.table("bot_configs").upsert(p, on_conflict="user_id,index_name").execute(),
            data,
        )
        return {
            "status": "success",
            "message": "Bot configuration saved.",
            "trading_mode": trading_mode,
            "risk_reward_ratio": rr_label,
            "sl_protection_mode": prot_mode,
            "lot_size": lot_size_used,
        }
    except Exception as e:
        logging.error(f"[BOT_CONFIG] Save error: {e}")
        return {"error": str(e)}

@app.get("/api/bot-config")
def get_bot_config(session_token: str, index: str):
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid session"}

    try:
        from main import parse_risk_reward_ratio, normalize_sl_protection_mode
        import order_manager
        trading_mode = get_user_trading_mode(user_id)
        lot_size = order_manager.get_lot_size_for_symbol(index)
        res = supabase.table("bot_configs").select("*").eq("user_id", user_id).eq("index_name", index).execute()
        if res.data:
            cfg = dict(res.data[0])
            cfg["trading_mode"] = normalize_trading_mode(cfg.get("trading_mode") or trading_mode)
            cfg["risk_reward_ratio"] = parse_risk_reward_ratio(cfg.get("risk_reward_ratio"))[0]
            cfg["sl_protection_mode"] = normalize_sl_protection_mode(cfg.get("sl_protection_mode"))
            cfg["lot_size_used"] = int(cfg.get("lot_size_used") or lot_size)
            return {"status": "success", "config": cfg, "trading_mode": trading_mode, "lot_size": lot_size}
        return {
            "status": "not_found",
            "trading_mode": trading_mode,
            "lot_size": lot_size,
            "risk_reward_ratio": "1:2",
            "sl_protection_mode": "INDEX_ONLY",
        }
    except Exception as e:
        logging.error(f"[BOT_CONFIG] Fetch error: {e}")
        return {"error": str(e)}


# ──────────────────────────────────────────────────────────────
# Live User Trades & Broker Synchronization API (user_id isolated)
# ──────────────────────────────────────────────────────────────

@app.post("/api/trades/sync")
def sync_user_trades_api(req: StopBotRequest):
    user_id = validate_app_session(req.session_token)
    if not user_id:
        return {"error": "Invalid platform session"}
    acct_status = get_account_status(user_id, force_refresh=True)
    if acct_status != "approved":
        return {"status": "error", "error": f"Account is {acct_status} — broker synchronization disabled"}
    import broker_sync
    res = broker_sync.reconcile_user_trades(user_id)
    return {
        "status": "success" if res.get("ok") else "error",
        "sync_status": broker_sync.get_user_sync_status(user_id),
        "result": res,
    }


@app.get("/api/trades")
def get_user_trades_api(session_token: str, sync: bool = False):
    """
    Return the authenticated user's open trades and trade history (strictly isolated by user_id).
    """
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid platform session"}

    import broker_sync
    import data_fetcher

    sync_status = broker_sync.get_user_sync_status(user_id)
    if (
        sync
        and is_account_approved(user_id)
        and (time.time() - float(sync_status.get("last_sync_epoch") or 0.0)) >= broker_sync.SYNC_INTERVAL_SECONDS
    ):
        broker_sync.reconcile_user_trades(user_id)
        sync_status = broker_sync.get_user_sync_status(user_id)

    try:
        res = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(100)
            .execute()
        )
        rows = res.data or []
    except Exception as exc:
        logging.error(f"[TRADES API] Failed querying broker_trades for {user_id}: {exc}")
        return {"error": f"Database error: {exc}"}

    open_trades = []
    trade_history = []
    total_realized_pnl = 0.0
    total_unrealized_pnl = 0.0

    for raw_t in rows:
        status_up = str(raw_t.get("status") or "OPEN").upper()
        rem_raw = raw_t.get("remaining_bot_qty") if raw_t.get("remaining_bot_qty") is not None else raw_t.get("remaining_qty")
        rem_qty = int(rem_raw) if rem_raw is not None else (0 if status_up == "CLOSED" else int(raw_t.get("executed_entry_qty") or raw_t.get("qty") or 0))

        # Live LTP for open trades (approved accounts only)
        current_ltp = None
        if status_up == "OPEN" and rem_qty > 0 and is_account_approved(user_id):
            sym_id = raw_t.get("sym_id") or broker_sync._resolve_sym_id(raw_t.get("symbol"), None)
            if sym_id:
                try:
                    ltp_val = data_fetcher.get_ltp(user_id, "NFO", raw_t.get("symbol", ""), str(sym_id))
                    if ltp_val is not None:
                        current_ltp = float(ltp_val)
                except Exception:
                    pass

        normalized = broker_sync.normalize_trade_for_display(
            raw_t,
            user_id=user_id,
            current_ltp=current_ltp,
            last_sync_at=sync_status.get("last_sync_at"),
        )

        if status_up == "OPEN":
            open_trades.append(normalized)
            total_unrealized_pnl += normalized["unrealized_pnl"]
            total_realized_pnl += normalized["realized_pnl"]
        else:
            trade_history.append(normalized)
            total_realized_pnl += normalized["realized_pnl"]

    return {
        "status": "success",
        "user_id": user_id,
        "trading_mode": get_user_trading_mode(user_id),
        "open_trades": open_trades,
        "trade_history": trade_history,
        "summary": {
            "open_count": len(open_trades),
            "closed_count": len(trade_history),
            "total_realized_pnl": round(total_realized_pnl, 2),
            "total_unrealized_pnl": round(total_unrealized_pnl, 2),
            "total_gross_pnl": round(total_realized_pnl + total_unrealized_pnl, 2),
        },
        "analytics": broker_sync.build_pnl_analytics(rows),
        "market_data_health": data_fetcher.get_market_data_health(),
        "option_selection": data_fetcher.OPTION_SELECT_STATUS.get(user_id),
        "sync_status": sync_status,
    }


@app.get("/api/user-errors")
def get_client_user_errors(session_token: str, limit: int = 50, offset: int = 0):
    """Return the authenticated client's own account/broker errors, newest first."""
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid platform session"}
    try:
        res = supabase_retry(
            lambda: (
                supabase.table("user_errors")
                .select("id, error_type, error_message, severity, created_at")
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .range(offset, offset + limit - 1)
                .execute()
            )
        )
        return {
            "status": "success",
            "user_id": user_id,
            "errors": (res.data or []) if res else [],
        }
    except Exception as exc:
        logging.error(f"[CLIENT ERRORS] fetch failed for {user_id}: {exc}")
        return {"error": str(exc)}


@app.get("/api/strategy-trades")
def get_client_strategy_trades(session_token: str, limit: int = 50, offset: int = 0):
    """Return the authenticated client's own strategy signals, newest first."""
    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid platform session"}
    try:
        res = supabase_retry(
            lambda: (
                supabase.table("strategy_trades")
                .select("id, symbol, side, qty, entry_price, sl, target, strategy_name, trading_mode, index_name, created_at")
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .range(offset, offset + limit - 1)
                .execute()
            )
        )
        return {
            "status": "success",
            "user_id": user_id,
            "trades": (res.data or []) if res else [],
        }
    except Exception as exc:
        logging.error(f"[CLIENT SIGNALS] fetch failed for {user_id}: {exc}")
        return {"error": str(exc)}


# ──────────────────────────────────────────────────────────────
# Log streaming
# ──────────────────────────────────────────────────────────────

@app.get("/logs")
def get_logs(session_token: str):
    from main import user_logs

    user_id = validate_app_session(session_token)
    if not user_id:
        return {"error": "Invalid platform session"}
    return {"logs": user_logs.get(user_id, [])}


# ──────────────────────────────────────────────────────────────
# Admin API
# ──────────────────────────────────────────────────────────────

@app.post("/admin/login")
def admin_login(req: AdminLoginReq):
    try:
        res = supabase.table("admin").select("*").eq("username", req.username).execute()
        if res.data and res.data[0]["password"] == req.password:
            # Create a persistent session for admin
            admin_user_id = f"admin:{req.username}"
            admin_token = create_app_session(admin_user_id)
            if admin_token:
                return {"status": "success", "admin_token": admin_token}
    except Exception as e:
        logging.error(f"Admin login error: {e}")
    return {"error": "Invalid admin credentials"}

@app.get("/admin/dashboard")
def admin_dashboard(admin_token: str, strategy: str | None = None):
    from supabase_client import supabase_retry
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    try:
        # 1. Fetch users
        users_res = supabase_retry(
            lambda: supabase.table("users").select("user_id, name, phone, status, bot_running, created_at").execute()
        )

        # 2. Fetch broker configs status
        configs_res = supabase_retry(
            lambda: supabase.table("broker_configs").select("user_id, updated_at").execute()
        )
        configs_map = {c["user_id"]: c["updated_at"] for c in configs_res.data} if configs_res and configs_res.data else {}

        # 3. Fetch broker sessions status
        sessions_res = supabase_retry(
            lambda: supabase.table("broker_sessions").select("user_id, client_id, is_active, token_created_at").execute()
        )
        sessions_map = {s["user_id"]: s for s in sessions_res.data} if sessions_res and sessions_res.data else {}

        # 4. Fetch stored bot_configs per user (latest updated_at wins)
        bot_cfg_map = {}
        try:
            bc_res = supabase_retry(lambda: supabase.table("bot_configs").select("*").execute())
            for bc in (bc_res.data or []) if bc_res else []:
                uid = bc.get("user_id")
                if not uid:
                    continue
                prev = bot_cfg_map.get(uid)
                if not prev or str(bc.get("updated_at") or "") >= str(prev.get("updated_at") or ""):
                    bot_cfg_map[uid] = bc
        except Exception:
            pass

        # 5. Fetch trades across all users for OPEN positions + overall per-user & global P&L
        open_trades_map = {}
        all_trade_rows = []
        user_pnl_map: dict[str, dict] = {}
        try:
            all_t_res = supabase_retry(
                lambda: supabase.table("broker_trades").select("*").order("created_at", desc=True).execute()
            )
            all_trade_rows = (all_t_res.data or []) if all_t_res else []
            # Dedicated query for OPEN trades so >1000 historical rows can never hide an active position
            open_t_res = supabase_retry(
                lambda: supabase.table("broker_trades").select("*").eq("status", "OPEN").order("created_at", desc=True).execute()
            )
            open_only_rows = (open_t_res.data or []) if open_t_res else []
            seen_ids = {str(r.get("id")) for r in all_trade_rows if r.get("id") is not None}
            for orow in open_only_rows:
                oid_key = str(orow.get("id"))
                if oid_key not in seen_ids:
                    all_trade_rows.append(orow)
                    seen_ids.add(oid_key)
            import broker_sync
            for raw_t in all_trade_rows:
                uid = raw_t.get("user_id")
                if not uid:
                    continue
                up = user_pnl_map.setdefault(uid, {"realized_pnl": 0.0, "closed_count": 0, "total_count": 0})
                up["total_count"] += 1
                up["realized_pnl"] = round(up["realized_pnl"] + float(raw_t.get("realized_pnl") or 0.0), 2)
                status_up = str(raw_t.get("status") or "OPEN").upper()
                if status_up == "CLOSED":
                    up["closed_count"] += 1
                if status_up == "OPEN":
                    rem_q = broker_sync._safe_int(
                        raw_t.get("remaining_bot_qty") if raw_t.get("remaining_bot_qty") is not None else raw_t.get("remaining_qty"),
                        broker_sync._safe_int(raw_t.get("entry_filled_qty") or raw_t.get("executed_entry_qty") or raw_t.get("qty"), 0),
                    )
                    if rem_q > 0:
                        open_trades_map.setdefault(uid, []).append((raw_t, rem_q))
        except Exception:
            pass

        # 6. Fetch active bot info & live index LTP
        from main import running_bots, bot_lock, _inflight_exit_lock, _inflight_exit_trade_ids
        import data_fetcher

        strat_filter = str(strategy or "").strip().lower()
        if strat_filter in ("", "all"):
            strat_filter = ""

        with _inflight_exit_lock:
            inflight_exit_ids = set(_inflight_exit_trade_ids)

        # 7. Combine
        results = []
        for u in (users_res.data if users_res and users_res.data else []):
            u_id = u["user_id"]
            u["broker_configured"] = u_id in configs_map
            u["broker_updated_at"] = configs_map.get(u_id)

            session_info = sessions_map.get(u_id, {})
            u["broker_client_id"] = session_info.get("client_id")
            u["session_active"] = session_info.get("is_active", False)
            u["token_created_at"] = session_info.get("token_created_at")

            u["trading_mode"] = get_user_trading_mode(u_id)
            stored_cfg = bot_cfg_map.get(u_id, {})
            configured_strategy = stored_cfg.get("strategy_name")
            u["configured_strategy"] = configured_strategy
            u["configured_index"] = stored_cfg.get("index_name")
            u["configured_mode"] = stored_cfg.get("mode")
            u["configured_trading_mode"] = stored_cfg.get("trading_mode")

            mem_active_trade = None
            if u_id in running_bots:
                cfg = running_bots[u_id].get("config", {})
                u["active_strategy"] = cfg.get("strategy")
                u["active_mode"] = cfg.get("mode")
                u["active_trading_mode"] = cfg.get("trading_mode", u["trading_mode"])
                u["active_sl"] = cfg.get("sl")
                u["active_target"] = cfg.get("target")
                u["active_index"] = cfg.get("index")
                mem_active_trade = running_bots[u_id].get("active_trade")

            effective_strategy = u.get("active_strategy") or configured_strategy or ""
            u["strategy"] = effective_strategy
            u["configured_strategy_mode"] = configured_strategy or effective_strategy

            # Attach all open positions for this client (authoritative broker_trades)
            user_open = open_trades_map.get(u_id, [])
            open_trades_list = []
            for raw_t, rem_q in user_open:
                idx_name = str(raw_t.get("index_name") or u.get("active_index") or u.get("configured_index") or "NIFTY").upper()
                cur_idx_ltp = data_fetcher.MARKET_LTP_CACHE.get(idx_name)

                # Fast non-blocking option LTP lookup from cache first, then fallback to get_ltp
                current_opt_ltp = None
                sym_str = str(raw_t.get("symbol") or "")
                sym_id = raw_t.get("sym_id") or broker_sync._resolve_sym_id(sym_str, None)
                if sym_id:
                    with data_fetcher.option_cache_lock:
                        cached_opt = data_fetcher.OPTION_LTP_CACHE.get(str(sym_id))
                    if cached_opt and cached_opt.get("price") is not None:
                        current_opt_ltp = float(cached_opt["price"])
                    elif is_account_approved(u_id):
                        try:
                            ltp_val = data_fetcher.get_ltp(u_id, "NFO", sym_str, str(sym_id))
                            if ltp_val is not None:
                                current_opt_ltp = float(ltp_val)
                        except Exception:
                            pass

                norm = broker_sync.normalize_trade_for_display(
                    raw_t,
                    user_id=u_id,
                    current_ltp=current_opt_ltp,
                )
                t_id_str = str(raw_t.get("id") or "")
                t_uuid_str = str(raw_t.get("bot_trade_uuid") or t_id_str)
                is_exiting = (
                    (t_id_str in inflight_exit_ids)
                    or (t_uuid_str in inflight_exit_ids)
                    or (
                        mem_active_trade is not None
                        and bool(mem_active_trade.get("exit_in_progress"))
                        and (
                            str(mem_active_trade.get("db_trade_id") or "") == t_id_str
                            or str(mem_active_trade.get("bot_trade_uuid") or "") == t_uuid_str
                        )
                    )
                )
                exit_filled_q = int(norm.get("exit_filled_qty") or 0)
                if is_exiting:
                    display_status = "EXITING"
                elif exit_filled_q > 0 and rem_q > 0:
                    display_status = "PARTIALLY EXITED"
                else:
                    display_status = str(norm.get("status") or "OPEN").upper()

                opt_type = str(raw_t.get("option_type") or "").upper()
                if opt_type not in ("CE", "PE"):
                    if sym_str.upper().endswith("CE") or " CE" in sym_str.upper():
                        opt_type = "CE"
                    elif sym_str.upper().endswith("PE") or " PE" in sym_str.upper():
                        opt_type = "PE"

                open_trades_list.append({
                    "trade_id": raw_t.get("id"),
                    "bot_trade_uuid": t_uuid_str,
                    "user_id": u_id,
                    "client_name": u.get("name") or u_id,
                    "symbol": sym_str,
                    "option_type": opt_type,
                    "strategy_name": raw_t.get("strategy_name") or effective_strategy,
                    "index_name": idx_name,
                    "trading_mode": norm.get("trading_mode") or u.get("active_trading_mode") or u["trading_mode"],
                    "entry_side": norm.get("entry_order_side") or "BUY",
                    "entry_price": norm.get("executed_price"),
                    "executed_qty": norm.get("entry_filled_qty") or norm.get("executed_entry_qty") or rem_q,
                    "exit_filled_qty": exit_filled_q,
                    "remaining_qty": rem_q,
                    "entry_time_ist": norm.get("entry_time_ist"),
                    "entry_date_ist": norm.get("entry_date_ist"),
                    "index_entry_price": raw_t.get("index_entry_price"),
                    "index_sl": raw_t.get("index_sl"),
                    "index_target": raw_t.get("index_target"),
                    "current_index_ltp": cur_idx_ltp,
                    "current_ltp": current_opt_ltp,
                    "unrealized_pnl": norm.get("unrealized_pnl"),
                    "realized_pnl": norm.get("realized_pnl"),
                    "total_gross_pnl": norm.get("total_gross_pnl"),
                    "status": raw_t.get("status") or "OPEN",
                    "trade_status": display_status,
                    "entry_order_id": norm.get("entry_order_id"),
                    "exit_order_id": raw_t.get("exit_order_id"),
                })

            if open_trades_list:
                u["has_open_position"] = True
                u["open_positions_count"] = len(open_trades_list)
                u["open_trades"] = open_trades_list
                u["open_trade"] = open_trades_list[0]
            else:
                u["has_open_position"] = False
                u["open_positions_count"] = 0
                u["open_trades"] = []
                u["open_trade"] = None

            try:
                import pending_orders
                u["pending_order"] = pending_orders.format_pending_order_visibility(
                    pending_orders.get_unresolved_pending_order(u_id)
                )
            except Exception:
                u["pending_order"] = None

            if strat_filter:
                from main import get_enabled_strategies
                enabled_for_user = [s.lower() for s in get_enabled_strategies(effective_strategy)] if effective_strategy else []
                open_strats = [str(ot.get("strategy_name") or "").lower() for ot in open_trades_list]
                if (
                    effective_strategy.lower() != strat_filter
                    and strat_filter not in enabled_for_user
                    and strat_filter not in open_strats
                ):
                    continue

            u_pnl_info = user_pnl_map.get(u_id, {"realized_pnl": 0.0, "closed_count": 0, "total_count": 0})
            u["overall_realized_pnl"] = u_pnl_info["realized_pnl"]
            u["closed_trades_count"] = u_pnl_info["closed_count"]
            u["total_trades_count"] = u_pnl_info["total_count"]
            u["option_selection"] = data_fetcher.OPTION_SELECT_STATUS.get(u_id)

            results.append(u)

        import broker_sync
        return {
            "users": results,
            "analytics": broker_sync.build_pnl_analytics(all_trade_rows),
            "market_data_health": data_fetcher.get_market_data_health(),
        }
    except Exception as e:
        return {"error": str(e)}

@app.post("/admin/approve")
def admin_approve(req: AdminActionReq):
    from supabase_client import supabase_retry
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    try:
        supabase_retry(
            lambda: supabase.table("users").update({"status": "approved"}).eq("user_id", req.user_id).execute()
        )
        import session_manager
        session_manager.update_cached_user_status(req.user_id, status="approved")
        # Initiate broker login in background if no valid session exists
        threading.Thread(
            target=trigger_broker_login_for_approved_user,
            args=(req.user_id,),
            daemon=True,
            name=f"approve-login-{req.user_id}",
        ).start()
        return {"status": f"User {req.user_id} approved"}
    except Exception as e:
        return {"error": str(e)}

@app.post("/admin/start-bot")
def admin_start_bot(req: AdminActionReq):
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    
    from main import start_bot
    import broker_sync
    if not is_account_approved(req.user_id, force_refresh=True):
        return {"error": "User is not approved. Cannot start bot."}
    if not has_session(req.user_id):
        return {"error": "Broker not connected for this user"}

    trading_mode = get_user_trading_mode(req.user_id)
    recovered_active = None
    try:
        broker_sync.reconcile_user_trades(req.user_id)
        open_res = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("*")
            .eq("user_id", req.user_id)
            .eq("status", "OPEN")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        )
        if open_res and open_res.data:
            recovered_active = broker_sync.build_active_trade_from_db_row(req.user_id, open_res.data[0])
    except Exception:
        pass

    user_config = {
        "user_id": req.user_id,
        "strategy": "strategy_one",
        "mode": "default",
        "trading_mode": trading_mode,
        "risk_reward_ratio": "1:2",
        "sl_protection_mode": "INDEX_ONLY",
        "sl": 25,
        "target": 50,
        "index": "NIFTY",
        "lots": 1,
        "is_running": True,
        "stop_requested": False,
    }

    # Synchronously update bot status to True in DB and cache BEFORE starting the thread
    update_bot_status(req.user_id, True)

    started = start_bot(req.user_id, user_config, recovered_active_trade=recovered_active)
    if started:
        return {"status": f"Bot started for {req.user_id}"}
    else:
        update_bot_status(req.user_id, False)
        return {"error": "Bot already running"}


# ── Admin helpers ──────────────────────────────────────────

def _stop_user_bot(user_id: str) -> bool:
    """
    Signal the bot thread to stop and sync state to Supabase.
    Returns True if a running bot was found and signalled.
    Thread-safe: only sets a flag; the thread exits on its own loop iteration.
    """
    from supabase_client import supabase_retry
    from main import running_bots
    bot = running_bots.get(user_id)
    import session_manager
    if bot:
        bot["config"]["stop_requested"] = True
        try:
            supabase_retry(
                lambda: supabase.table("users").update({"bot_running": False}).eq("user_id", user_id).execute()
            )
            session_manager.update_cached_user_status(user_id, bot_running=False)
        except Exception as e:
            logging.error(f"[ADMIN] Supabase update failed on stop-bot for {user_id}: {e}")
        logging.info(f"[ADMIN] Stop signal sent to bot for user {user_id}")
        return True
    # Bot not running — still ensure DB is consistent
    try:
        supabase_retry(
            lambda: supabase.table("users").update({"bot_running": False}).eq("user_id", user_id).execute()
        )
        session_manager.update_cached_user_status(user_id, bot_running=False)
    except Exception:
        pass
    return False


@app.post("/admin/stop-bot")
def admin_stop_bot(req: AdminActionReq):
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    
    # Also disconnect broker session
    session = get_user_session(req.user_id)
    if session:
        delete_user_session(req.user_id)
    
    stopped = _stop_user_bot(req.user_id)
    if stopped:
        return {"status": f"Bot stopped and session disconnected for {req.user_id}"}
    return {"info": f"No running bot found for {req.user_id}, session disconnected if existed"}


@app.post("/admin/exit-trade")
def admin_exit_trade(req: AdminExitReq):
    """
    Individual client position exit initiated by Admin.
    - Always permitted regardless of daily 5-trade limit.
    - Uses client's existing broker connection & strict order-ID ownership.
    - Does NOT stop or restart the client's bot.
    """
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    from main import admin_exit_user_trade
    res = admin_exit_user_trade(req.user_id, trade_id=req.trade_id)
    return res


@app.post("/admin/exit-all-trades")
def admin_exit_all_trades(req: AdminExitAllReq):
    """
    Bulk EXIT ALL TRADES initiated by Admin across ALL clients with open positions
    (independent of any strategy filter in the UI).
    - Continues processing remaining clients if one client's exit fails.
    - Never automatically stops or restarts any client bot.
    """
    from supabase_client import supabase_retry
    import broker_sync
    from main import admin_exit_user_trade

    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    try:
        open_res = supabase_retry(
            lambda: supabase.table("broker_trades").select("*").eq("status", "OPEN").execute()
        )
        open_rows = (open_res.data or []) if open_res else []
        users_res = supabase_retry(
            lambda: supabase.table("users").select("user_id, name").execute()
        )
        user_names = {
            u["user_id"]: u.get("name") or u["user_id"]
            for u in ((users_res.data or []) if users_res else [])
        }
    except Exception as exc:
        return {"error": f"Failed fetching open trades: {exc}"}

    eligible = []
    for r in open_rows:
        rem_q = broker_sync._safe_int(
            r.get("remaining_bot_qty") if r.get("remaining_bot_qty") is not None else r.get("remaining_qty"),
            broker_sync._safe_int(r.get("entry_filled_qty") or r.get("executed_entry_qty") or r.get("qty"), 0),
        )
        if rem_q > 0 and r.get("user_id"):
            eligible.append(r)

    clients_with_open = set(r["user_id"] for r in eligible)
    closed_count = 0
    already_closed_count = 0
    failed_count = 0
    failed_details = []
    results = []

    for r in eligible:
        uid = r["user_id"]
        uname = user_names.get(uid, uid)
        sym = r.get("symbol") or ""
        try:
            res = admin_exit_user_trade(uid, trade_id=r.get("id"))
        except Exception as exc:
            res = {"ok": False, "user_id": uid, "symbol": sym, "error": str(exc)}

        res["name"] = uname
        results.append(res)
        if res.get("ok"):
            if res.get("already_closed"):
                already_closed_count += 1
            else:
                closed_count += 1
        else:
            failed_count += 1
            failed_details.append({
                "user_id": uid,
                "name": uname,
                "symbol": sym,
                "error": res.get("error") or "Exit failed",
            })

    return {
        "ok": failed_count == 0,
        "total_clients_with_open_positions": len(clients_with_open),
        "total_open_trades": len(eligible),
        "closed_count": closed_count,
        "already_closed_count": already_closed_count,
        "pending_count": failed_count,
        "failed_count": failed_count,
        "failed_details": failed_details,
        "results": results,
    }


# ── Admin: Disapprove / Block user ────────────────────────────

@app.post("/admin/disapprove-user")
def admin_disapprove_user(req: AdminActionReq):
    """Block a user: stop their bot and set status='blocked' in Supabase."""
    from supabase_client import supabase_retry
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    # 1. Stop running bot (if any)
    _stop_user_bot(req.user_id)

    # 2. Update Supabase
    try:
        supabase_retry(
            lambda: supabase.table("users").update(
                {"status": "blocked", "bot_running": False}
            ).eq("user_id", req.user_id).execute()
        )
        import session_manager
        import broker_sync
        session_manager.update_cached_user_status(req.user_id, status="blocked", bot_running=False)
        evict_user_session_cache(req.user_id)
        clear_login_failure_state(req.user_id)
        broker_sync._set_user_sync_status(req.user_id, False, "Account blocked by admin")
        logging.info(f"[ADMIN] User {req.user_id} blocked.")
        return {"status": f"User {req.user_id} blocked", "bot": "stopped"}
    except Exception as e:
        logging.error(f"[ADMIN] Disapprove error for {req.user_id}: {e}")
        return {"error": f"Supabase update failed: {e}"}

@app.delete("/admin/delete-user")
def admin_delete_user(req: AdminActionReq):
    """Permanently delete a user: stop their bot and remove from Supabase."""
    from supabase_client import supabase_retry
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    # 1. Stop running bot (if any)
    _stop_user_bot(req.user_id)

    # 2. Delete from Supabase
    try:
        supabase_retry(
            lambda: supabase.table("users").delete().eq("user_id", req.user_id).execute()
        )
        import session_manager
        with session_manager.user_status_lock:
            session_manager.USER_STATUS_CACHE.pop(req.user_id, None)
        logging.info(f"[ADMIN] User {req.user_id} deleted.")
        return {"status": f"User {req.user_id} deleted successfully"}
    except Exception as e:
        logging.error(f"[ADMIN] Delete error for {req.user_id}: {e}")
        return {"error": f"Supabase delete failed: {e}"}


@app.get("/admin/user-config")
def admin_get_user_config(admin_token: str, user_id: str):
    """Return a client's account password and Tradejini broker config for Admin view/edit."""
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    try:
        u_res = supabase_retry(
            lambda: supabase.table("users")
            .select("user_id, name, phone, password, status, trading_mode")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if not u_res or not u_res.data:
            return {"error": f"User {user_id} not found"}
        u_row = u_res.data[0]

        bc_res = supabase_retry(
            lambda: supabase.table("broker_configs")
            .select("api_key, client_id, totp_secret, trading_pin, updated_at")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        bc_row = bc_res.data[0] if (bc_res and bc_res.data) else {}
        return {
            "status": "success",
            "user_id": user_id,
            "name": u_row.get("name"),
            "phone": u_row.get("phone"),
            "user_status": u_row.get("status"),
            "password": u_row.get("password") or "",
            "configured": bool(bc_row),
            "api_key": bc_row.get("api_key") or "",
            "client_id": bc_row.get("client_id") or "",
            "totp_secret": bc_row.get("totp_secret") or "",
            "trading_pin": bc_row.get("trading_pin") or "",
            "updated_at": bc_row.get("updated_at"),
        }
    except Exception as exc:
        logging.error(f"[ADMIN] user-config fetch failed for {user_id}: {exc}")
        return {"error": str(exc)}


@app.post("/admin/user-config/update")
def admin_update_user_config(req: AdminUpdateUserConfigReq):
    """Update a client's platform password and/or Tradejini broker config from Admin."""
    admin_id = validate_app_session(req.admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
    try:
        u_res = supabase_retry(
            lambda: supabase.table("users")
            .select("user_id, password")
            .eq("user_id", req.user_id)
            .limit(1)
            .execute()
        )
        if not u_res or not u_res.data:
            return {"error": f"User {req.user_id} not found"}

        updated_parts = []
        new_pwd = req.password.strip() if req.password is not None else None
        if new_pwd:
            supabase_retry(
                lambda: supabase.table("users").update({"password": new_pwd}).eq("user_id", req.user_id).execute()
            )
            updated_parts.append("password")

        any_broker_field = any(
            v is not None and str(v).strip() != ""
            for v in (req.api_key, req.client_id, req.totp_secret, req.trading_pin)
        )
        if any_broker_field:
            existing_bc = supabase_retry(
                lambda: supabase.table("broker_configs").select("*").eq("user_id", req.user_id).limit(1).execute()
            )
            prev_cfg = existing_bc.data[0] if (existing_bc and existing_bc.data) else {}
            api_key = req.api_key.strip() if (req.api_key is not None and req.api_key.strip()) else prev_cfg.get("api_key", "")
            client_id = req.client_id.strip().upper() if (req.client_id is not None and req.client_id.strip()) else prev_cfg.get("client_id", "")
            totp_secret = req.totp_secret.strip() if (req.totp_secret is not None and req.totp_secret.strip()) else prev_cfg.get("totp_secret", "")
            trading_pin = req.trading_pin.strip() if (req.trading_pin is not None and req.trading_pin.strip()) else prev_cfg.get("trading_pin", "")

            if not (api_key and client_id and totp_secret and trading_pin):
                return {"error": "All broker fields (API Key, Client ID, TOTP Secret, Trading PIN) are required when configuring broker."}

            bc_payload = {
                "user_id": req.user_id,
                "broker_name": "tradejini",
                "api_key": api_key,
                "client_id": client_id,
                "totp_secret": totp_secret,
                "trading_pin": trading_pin,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            supabase_retry(
                lambda: supabase.table("broker_configs").upsert(bc_payload, on_conflict="user_id").execute()
            )
            invalidate_user_session(req.user_id, reason="CREDENTIALS_UPDATED")
            updated_parts.append("broker_config")

        if not updated_parts:
            return {"error": "No fields provided to update."}

        logging.info(f"[ADMIN] Updated {', '.join(updated_parts)} for user={req.user_id}")
        return {"status": "success", "message": f"Updated {', '.join(updated_parts)} for {req.user_id}."}
    except Exception as exc:
        logging.error(f"[ADMIN] user-config update failed for {req.user_id}: {exc}")
        return {"error": str(exc)}


# ── Admin: Error logs per user ────────────────────────────────

@app.get("/admin/user-errors")
def admin_user_errors(
    admin_token: str,
    user_id: str,
    limit: int = 100,
    offset: int = 0,
):
    """
    Return the latest errors for a specific user, newest first.
    Optional query params: limit (default 100) and offset (default 0)
    for cursor-style pagination.
    """
    from supabase_client import supabase_retry
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    try:
        res = supabase_retry(
            lambda: (
                supabase.table("user_errors")
                .select("id, error_type, error_message, severity, raw_response, created_at")
                .eq("user_id", user_id)
                .order("created_at", desc=True)
                .range(offset, offset + limit - 1)
                .execute()
            )
        )
        return {
            "user_id": user_id,
            "total":   len(res.data) if res and res.data else 0,
            "offset":  offset,
            "limit":   limit,
            "errors":  res.data if res and res.data else [],
        }
    except Exception as e:
        logging.error(f"[ADMIN] user-errors fetch failed for {user_id}: {e}")
        return {"error": str(e)}


# ── Admin: Strategy Trades ───────────────────────────────────

@app.get("/admin/strategy-trades")
def admin_strategy_trades(
    admin_token: str,
    user_id: str,
    limit: int = 200,
    offset: int = 0,
):
    """
    Return all strategy signals for a specific user.
    """
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    try:
        query = (
            supabase.table("strategy_trades")
            .select("id, symbol, side, qty, entry_price, sl, target, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
        )
        res = query.range(offset, offset + limit - 1).execute()
        import data_fetcher, broker_sync
        from main import running_bots, bot_lock
        health = data_fetcher.get_market_data_health()
        sync_info = broker_sync.get_user_sync_status(user_id)
        with bot_lock:
            bot_entry = running_bots.get(user_id)
            bot_active_trade = bot_entry.get("active_trade") if bot_entry else None
            bot_is_running = bot_entry is not None

        enriched = []
        for raw in (res.data or []):
            t_idx = str(raw.get("index_name") or "NIFTY").upper()
            idx_health = health.get(t_idx, {})
            status_up = str(raw.get("status") or "OPEN").upper()
            t_uuid = str(raw.get("bot_trade_uuid") or raw.get("id") or "")
            entry_oid = str(raw.get("entry_order_id") or raw.get("broker_order_id") or "")
            is_monitored = (
                status_up == "OPEN"
                and bot_is_running
                and bot_active_trade is not None
                and (
                    str(bot_active_trade.get("bot_trade_uuid") or "") == t_uuid
                    or str(bot_active_trade.get("buy_order_id") or "") == entry_oid
                )
            )
            mon_str = "ACTIVE" if is_monitored else ("CLOSED" if status_up == "CLOSED" else "IDLE")
            current_ltp = None
            rem_raw = raw.get("remaining_bot_qty") if raw.get("remaining_bot_qty") is not None else raw.get("remaining_qty")
            rem_q = int(rem_raw) if rem_raw is not None else (0 if status_up == "CLOSED" else int(raw.get("executed_entry_qty") or raw.get("qty") or 0))
            if status_up == "OPEN" and rem_q > 0 and is_account_approved(user_id):
                sym_id = raw.get("sym_id") or broker_sync._resolve_sym_id(raw.get("symbol"), None)
                if sym_id:
                    try:
                        ltp_val = data_fetcher.get_ltp(user_id, "NFO", raw.get("symbol", ""), str(sym_id))
                        if ltp_val is not None:
                            current_ltp = float(ltp_val)
                    except Exception:
                        pass
            enriched.append(
                broker_sync.normalize_trade_for_display(
                    raw,
                    user_id=user_id,
                    current_ltp=current_ltp,
                    monitoring_status=mon_str,
                    last_index_ltp_update=idx_health.get("last_success_age"),
                    last_sync_at=sync_info.get("last_sync_at"),
                )
            )

        return {
            "user_id": user_id,
            "total":   len(enriched),
            "offset":  offset,
            "limit":   limit,
            "trades":  enriched,
        }
    except Exception as e:
        logging.error(f"[ADMIN] strategy-trades fetch failed for {user_id}: {e}")
        return {"error": str(e)}


# ── Admin: Broker Trades (Real Executions) ───────────────────

@app.get("/admin/broker-trades")
def admin_broker_trades(
    admin_token: str,
    user_id: str,
    status: str | None = None,   # optional filter: OPEN / CLOSED
    limit: int = 200,
    offset: int = 0,
):
    """
    Return all real executed broker trades for a specific user.
    """
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    try:
        query = (
            supabase.table("broker_trades")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
        )

        if status and status.upper() in ("OPEN", "CLOSED"):
            query = query.eq("status", status.upper())

        res = query.range(offset, offset + limit - 1).execute()
        import data_fetcher, broker_sync
        from main import running_bots, bot_lock
        health = data_fetcher.get_market_data_health()
        sync_info = broker_sync.get_user_sync_status(user_id)
        with bot_lock:
            bot_entry = running_bots.get(user_id)
            bot_active_trade = bot_entry.get("active_trade") if bot_entry else None
            bot_is_running = bot_entry is not None

        enriched = []
        for raw in (res.data or []):
            t_idx = str(raw.get("index_name") or "NIFTY").upper()
            idx_health = health.get(t_idx, {})
            status_up = str(raw.get("status") or "OPEN").upper()
            t_uuid = str(raw.get("bot_trade_uuid") or raw.get("id") or "")
            entry_oid = str(raw.get("entry_order_id") or raw.get("broker_order_id") or "")
            is_monitored = (
                status_up == "OPEN"
                and bot_is_running
                and bot_active_trade is not None
                and (
                    str(bot_active_trade.get("bot_trade_uuid") or "") == t_uuid
                    or str(bot_active_trade.get("buy_order_id") or "") == entry_oid
                )
            )
            mon_str = "ACTIVE" if is_monitored else ("CLOSED" if status_up == "CLOSED" else "IDLE")
            current_ltp = None
            rem_raw = raw.get("remaining_bot_qty") if raw.get("remaining_bot_qty") is not None else raw.get("remaining_qty")
            rem_q = int(rem_raw) if rem_raw is not None else (0 if status_up == "CLOSED" else int(raw.get("executed_entry_qty") or raw.get("qty") or 0))
            if status_up == "OPEN" and rem_q > 0 and is_account_approved(user_id):
                sym_id = raw.get("sym_id") or broker_sync._resolve_sym_id(raw.get("symbol"), None)
                if sym_id:
                    try:
                        ltp_val = data_fetcher.get_ltp(user_id, "NFO", raw.get("symbol", ""), str(sym_id))
                        if ltp_val is not None:
                            current_ltp = float(ltp_val)
                    except Exception:
                        pass
            enriched.append(
                broker_sync.normalize_trade_for_display(
                    raw,
                    user_id=user_id,
                    current_ltp=current_ltp,
                    monitoring_status=mon_str,
                    last_index_ltp_update=idx_health.get("last_success_age"),
                    last_sync_at=sync_info.get("last_sync_at"),
                )
            )

        return {
            "user_id": user_id,
            "total":   len(enriched),
            "offset":  offset,
            "limit":   limit,
            "trades":  enriched,
        }
    except Exception as e:
        logging.error(f"[ADMIN] broker-trades fetch failed for {user_id}: {e}")
        return {"error": str(e)}


@app.get("/admin/pnl-analytics")
def admin_pnl_analytics(admin_token: str, user_id: str | None = None):
    """
    Return Daily / Weekly / Monthly P&L analytics for either all users combined
    or a specific `user_id`.
    """
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}

    try:
        import broker_sync
        def _run_q():
            q = supabase.table("broker_trades").select("*").order("created_at", desc=True)
            if user_id:
                q = q.eq("user_id", user_id)
            return q.execute()

        res = supabase_retry(_run_q)
        rows = (res.data or []) if res else []
        return {
            "status": "success",
            "user_id": user_id,
            "analytics": broker_sync.build_pnl_analytics(rows),
        }
    except Exception as e:
        logging.error(f"[ADMIN] pnl-analytics failed: {e}")
        return {"error": str(e)}


# ── Admin: Instrument Status ────────────────────────────────────

@app.get("/admin/instrument-status")
def admin_instrument_status(admin_token: str):
    """
    Return the status of the instrument master data.
    """
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return {"error": "Unauthorized"}
        
    from order_manager import get_instrument_status
    return get_instrument_status()


# ──────────────────────────────────────────────────────────────
# Startup Event: Instrument Validation & Background Scheduler
# ──────────────────────────────────────────────────────────────

def _daily_instrument_scheduler():
    """
    Background thread that runs forever, waking up periodically to check
    if it's time (08:00 AM IST) to refresh instruments or if 30 minutes have passed.
    """
    import time
    from order_manager import IST, build_instrument_map
    import datetime

    logging.info("[SCHEDULER] Daily and periodic 30-minute instrument refresh scheduler started.")
    last_periodic_refresh = time.time()
    
    while True:
        try:
            now = datetime.datetime.now(IST)
            # Run at 08:00 AM IST
            if now.hour == 8 and now.minute == 0:
                logging.info("[SCHEDULER] Running daily morning refresh...")
                build_instrument_map(force=True)
                last_periodic_refresh = time.time()
                time.sleep(60) # avoid running multiple times in the same minute
                continue
                
            # Run every 30 minutes
            if time.time() - last_periodic_refresh >= 1800:
                logging.info("[SCHEDULER] Running periodic 30-minute refresh...")
                build_instrument_map(force=True)
                last_periodic_refresh = time.time()
        except Exception as exc:
            logging.error(f"[SCHEDULER] Error in scheduler loop: {exc}")
        
        time.sleep(10)


def validate_active_sessions_startup():
    """
    Validate session integrity for all users who have bot_running = True.
    """
    from supabase_client import supabase_retry
    logging.info("[SESSION VALIDATION] Checking active bot user sessions...")
    try:
        users_res = supabase_retry(
            lambda: supabase.table("users").select("user_id").eq("bot_running", True).execute()
        )
        if users_res and users_res.data:
            for u in users_res.data:
                uid = u["user_id"]
                try:
                    sess_res = supabase_retry(
                        lambda uid=uid: supabase.table("broker_sessions")
                        .select("api_key, access_token, client_id, is_active")
                        .eq("user_id", uid)
                        .execute()
                    )
                except Exception:
                    sess_res = None
                if not sess_res or not sess_res.data:
                    logging.warning(f"[SESSION INVALID]\nuser={uid}\nreason=missing_broker_session_record")
                    try:
                        supabase_retry(
                            lambda: supabase.table("users").update({"bot_running": False}).eq("user_id", uid).execute()
                        )
                    except Exception:
                        pass
                    continue
                sess = sess_res.data[0]
                reasons = []
                if not sess.get("is_active"):
                    reasons.append("session_inactive")
                if not sess.get("access_token"):
                    reasons.append("missing_access_token")
                if not sess.get("api_key"):
                    reasons.append("missing_api_key")
                if not sess.get("client_id"):
                    reasons.append("missing_client_id")
                
                if reasons:
                    reason_str = ",".join(reasons)
                    logging.warning(f"[SESSION INVALID]\nuser={uid}\nreason={reason_str}")
                    try:
                        supabase_retry(
                            lambda: supabase.table("users").update({"bot_running": False}).eq("user_id", uid).execute()
                        )
                    except Exception:
                        pass
                else:
                    logging.info(f"[SESSION VALID]\nuser={uid}")
        else:
            logging.info("[SESSION VALIDATION] No users with bot_running=True found.")
    except Exception as exc:
        logging.error(f"[SESSION VALIDATION] Error during startup validation: {exc}")


@app.get("/admin/logs")
def admin_get_logs(
    admin_token: str,
    after_id: int = 0,
    limit: int = 300,
    category: str | None = None,
    level: str | None = None,
    user_id: str | None = None,
    search: str | None = None,
):
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    from main import get_system_logs
    import config
    logs_list, last_id = get_system_logs(
        after_id=after_id,
        limit=max(1, min(int(limit), 1000)),
        category=category,
        level=level,
        user_id=user_id,
        search=search,
    )
    return {
        "status": "success",
        "logs": logs_list,
        "last_id": last_id,
        "server_time_ist": config.format_ist_timestamp(),
    }


@app.get("/admin/logs/stream")
def admin_stream_logs(admin_token: str, after_id: int = 0):
    admin_id = validate_app_session(admin_token)
    if not admin_id or not admin_id.startswith("admin:"):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    import json
    from main import get_system_logs, wait_for_log_event

    def _event_gen():
        cursor = int(after_id or 0)
        initial, latest = get_system_logs(after_id=cursor, limit=300)
        if initial:
            cursor = initial[-1]["id"]
            yield f"data: {json.dumps({'logs': initial, 'last_id': latest})}\n\n"
        else:
            cursor = max(cursor, latest)
            yield f"data: {json.dumps({'logs': [], 'last_id': latest})}\n\n"

        while True:
            new_seq = wait_for_log_event(cursor, timeout=12.0)
            if new_seq > cursor:
                batch, latest = get_system_logs(after_id=cursor, limit=200)
                if batch:
                    cursor = batch[-1]["id"]
                    yield f"data: {json.dumps({'logs': batch, 'last_id': latest})}\n\n"
                else:
                    cursor = latest
            else:
                yield ": keepalive\n\n"

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.on_event("startup")
def startup_event():
    # Validate active sessions
    validate_active_sessions_startup()

    logging.info("[STARTUP] Building instrument map from Tradejini API...")
    from order_manager import build_instrument_map
    build_instrument_map(force=True)

    # 2. Start the daily scheduler thread
    scheduler_thread = threading.Thread(target=_daily_instrument_scheduler, daemon=True, name="instrument-scheduler")
    scheduler_thread.start()

    # 3. Start the Central Market Data Engine
    from data_fetcher import start_market_data_engine
    start_market_data_engine()

    # 4. Start the independent Broker Synchronization Engine & recover open trades/bots
    import broker_sync
    broker_sync.start_broker_sync_engine()
    recovery_thread = threading.Thread(target=broker_sync.recover_state_on_startup, daemon=True, name="startup-recovery")
    recovery_thread.start()

