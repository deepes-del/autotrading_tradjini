"""
Tradejini (CubePlus) instrument and order helpers.

Instrument master is stored in Supabase (instrument_master table) and refreshed
once daily at 08:45 AM IST.  During trading hours every ATM lookup queries
Supabase directly — no in-memory DataFrame, no per-trade downloads.
"""

import csv
import datetime
import io
import logging
import re
import threading
import time
import uuid
from urllib.parse import quote

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
import pytz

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

# ── Instrument refresh state ──────────────────────────────────────────────────
# Tracks daily refresh without caching the full DataFrame in RAM.
_INSTRUMENT_STATE = {
    "last_refresh_date": None,   # datetime.date of last successful refresh
    "refresh_lock":      threading.Lock(),
    "is_refreshing":     False,
}

MIN_NIFTY_RECORDS      = 50    # minimum valid NIFTY contracts expected
MIN_BANKNIFTY_RECORDS  = 50    # minimum valid BANKNIFTY contracts expected
INSERT_BATCH_SIZE      = 500   # rows per Supabase batch insert
IST                    = pytz.timezone("Asia/Kolkata")

# ── In-memory instrument map for O(1) ATM lookup ──────────────────────────────
# Key format: "{INDEX}_{STRIKE}_{OPTION_TYPE}"  e.g. "NIFTY_23200_PE"
# Value: {"token": str, "symbol": str, "expiry": str}
instrument_map: dict[str, dict] = {}
instrument_map_lock = threading.Lock()
_LOT_SIZE_CACHE: dict[str, int] = {}

# Metadata for logging / admin
INSTRUMENT_MAP_META = {
    "nearest_expiry":   None,   # str like "2026-06-12"
    "built_at":         None,   # datetime.datetime
    "contract_count":   0,
    "nifty_spot":       None,   # float — spot price used for strike range filter
    "banknifty_spot":   None,
}

# ─────────────────────────────────────────────────────────────
# Private: find any active broker session
# ─────────────────────────────────────────────────────────────

# Caching for active user sessions to avoid repeated Supabase calls
_ACTIVE_USER_CACHE = {
    "user_id": None,
    "cached_at": 0.0
}
_active_user_lock = threading.Lock()
_FAILED_INDEX_LTP_USERS: dict[str, float] = {}


def mark_active_user_session_failed(user_id: str, reason: str = "", cooldown_sec: float = 60.0) -> None:
    """Temporarily avoid selecting `user_id` for shared index LTP polling after auth/rate-limit/data failure."""
    if not user_id:
        return
    now = time.time()
    with _active_user_lock:
        _FAILED_INDEX_LTP_USERS[user_id] = now + max(1.0, float(cooldown_sec))
        if _ACTIVE_USER_CACHE.get("user_id") == user_id:
            _ACTIVE_USER_CACHE["user_id"] = None
            _ACTIVE_USER_CACHE["cached_at"] = 0.0
    logging.warning(f"[INDEX_SESSION_FAILOVER] Cooling down user={user_id} for {cooldown_sec:.0f}s (reason={reason})")


def clear_failed_active_user_session(user_id: str) -> None:
    """Clear any temporary index-LTP cooldown for `user_id` after a healthy response."""
    if not user_id:
        return
    with _active_user_lock:
        _FAILED_INDEX_LTP_USERS.pop(user_id, None)


def _is_eligible_active_session_user(uid: str, now: float, exclude_users: set[str] | None = None) -> bool:
    import session_manager
    if not uid:
        return False
    if exclude_users and uid in exclude_users:
        return False
    with _active_user_lock:
        if _FAILED_INDEX_LTP_USERS.get(uid, 0.0) > now:
            return False
    if not session_manager.is_account_approved(uid):
        return False
    return session_manager.get_user_session(uid) is not None


def _get_any_active_user_id(exclude_users: set[str] | None = None) -> str | None:
    """
    Return an approved user_id with a verified active broker session (cached for 15s),
    skipping blocked, disconnected, unauthorized, or recently-failed sessions.
    """
    now = time.time()
    with _active_user_lock:
        cached_uid = _ACTIVE_USER_CACHE["user_id"]
        cached_at = _ACTIVE_USER_CACHE["cached_at"]
    if cached_uid is not None and (now - cached_at) < 15.0:
        if _is_eligible_active_session_user(cached_uid, now, exclude_users):
            return cached_uid
        with _active_user_lock:
            if _ACTIVE_USER_CACHE.get("user_id") == cached_uid:
                _ACTIVE_USER_CACHE["user_id"] = None
                _ACTIVE_USER_CACHE["cached_at"] = 0.0

    try:
        from supabase_client import supabase
        res = (
            supabase.table("broker_sessions")
            .select("user_id")
            .eq("is_active", True)
            .order("token_created_at", desc=True)
            .limit(20)
            .execute()
        )
        for row in (res.data or []):
            uid = row.get("user_id")
            if _is_eligible_active_session_user(uid, now, exclude_users):
                with _active_user_lock:
                    _ACTIVE_USER_CACHE["user_id"] = uid
                    _ACTIVE_USER_CACHE["cached_at"] = now
                return uid
    except Exception as exc:
        logging.error(f"[INSTRUMENT] Could not find active broker session: {exc}")

    return None


# ─────────────────────────────────────────────────────────────
# Public: refresh_instrument_master
# ─────────────────────────────────────────────────────────────

def refresh_instrument_master(force: bool = False) -> bool:
    """
    Download NIFTY + BANKNIFTY option contracts from Tradejini and store
    them in the Supabase instrument_master table.

    Rules:
      - Runs at most once per calendar day (IST) unless force=True.
      - Thread-safe via a lock — concurrent calls are dropped, not stacked.
      - NEVER called during trade execution.

    Returns True on success, False on any failure.
    """
    today = datetime.datetime.now(IST).date()

    with _INSTRUMENT_STATE["refresh_lock"]:
        if not force and _INSTRUMENT_STATE["last_refresh_date"] == today:
            logging.info("[INSTRUMENT] Refresh already completed today — skipping.")
            return True
        if _INSTRUMENT_STATE["is_refreshing"]:
            logging.warning("[INSTRUMENT] Refresh already in progress — skipping duplicate call.")
            return False
        _INSTRUMENT_STATE["is_refreshing"] = True

    try:
        logging.info("[INFO] Refreshing instrument master")

        # 1. Get a broker session
        user_id = _get_any_active_user_id()
        if not user_id:
            logging.error("[ERROR] Instrument list empty — no active broker session found")
            return False

        # 2. Download raw NFO instrument list
        df = download_nfo_instruments(user_id)
        if df is None or df.empty:
            logging.error("[ERROR] Instrument list empty — broker API returned no data")
            return False

        logging.info(f"[INSTRUMENT] Downloaded {len(df)} raw instruments from broker API")

        # 3. Filter NIFTY + BANKNIFTY option contracts only
        records = _build_instrument_records(df, today)
        if not records:
            logging.error("[ERROR] Instrument list empty — no NIFTY/BANKNIFTY contracts after filtering")
            return False

        nifty_count     = sum(1 for r in records if r["symbol"] == "NIFTY")
        banknifty_count = sum(1 for r in records if r["symbol"] == "BANKNIFTY")
        logging.info(
            f"[INFO] Downloaded NIFTY and BANKNIFTY contracts | "
            f"NIFTY={nifty_count} BANKNIFTY={banknifty_count} Total={len(records)}"
        )

        # 4. Validate minimum counts before touching Supabase
        if nifty_count < MIN_NIFTY_RECORDS:
            logging.error(
                f"[ERROR] NIFTY contracts missing — only {nifty_count} found "
                f"(minimum required: {MIN_NIFTY_RECORDS})"
            )
            return False
        if banknifty_count < MIN_BANKNIFTY_RECORDS:
            logging.error(
                f"[ERROR] BANKNIFTY contracts missing — only {banknifty_count} found "
                f"(minimum required: {MIN_BANKNIFTY_RECORDS})"
            )
            return False

        # 5. Delete all previous records (clean slate)
        from supabase_client import supabase
        for attempt in range(1, 4):
            try:
                supabase.table("instrument_master").delete().neq("sym_id", "").execute()
                logging.info("[INSTRUMENT] Cleared previous instrument_master records")
                break
            except Exception as exc:
                logging.error(f"[INSTRUMENT] Delete attempt {attempt} failed: {exc}")
                if attempt == 3:
                    return False
                time.sleep(2)

        # 6. Batch insert
        inserted = _batch_insert_instruments(supabase, records)
        if inserted == 0:
            logging.error("[INSTRUMENT] Batch insert produced 0 rows — aborting")
            return False

        logging.info(f"[INFO] Inserted {inserted} records into Supabase")

        # 7. Rebuild in-memory map from live Tradejini API (not from Supabase)
        build_instrument_map(force=True)

        # 8. Mark as done for today
        with _INSTRUMENT_STATE["refresh_lock"]:
            _INSTRUMENT_STATE["last_refresh_date"] = today

        return True

    except Exception as exc:
        logging.error(f"[INSTRUMENT] refresh_instrument_master unexpected error: {exc}", exc_info=True)
        return False
    finally:
        with _INSTRUMENT_STATE["refresh_lock"]:
            _INSTRUMENT_STATE["is_refreshing"] = False


def clean_val(val) -> str:
    if val is None:
        return ""
    if hasattr(pd, "isna") and pd.isna(val):
        return ""
    val_str = str(val).strip()
    if val_str.lower() in ("nan", "null", "none"):
        return ""
    return val_str


def _classify_index_symbol(row, trad_sym: str = "", search_text: str = "") -> str | None:
    """
    Strictly classify an NFO instrument row as 'NIFTY' or 'BANKNIFTY'.
    Prevents unrelated indices/stocks (e.g. NIFTYNXT50, NIFTYIT, or stocks with 'NIFTY' in dispName)
    from being misclassified as NIFTY and poisoning lot_size or strike selection.
    """
    raw_sym = clean_val(row.get("symbol")).upper() if hasattr(row, "get") else ""
    if raw_sym:
        if raw_sym in ("NIFTY", "BANKNIFTY"):
            return raw_sym
        return None

    trad_up = (trad_sym or "").strip().upper()
    if trad_up:
        if re.match(r"^BANKNIFTY(?=\d|\s|-|$)", trad_up):
            return "BANKNIFTY"
        if re.match(r"^NIFTY(?=\d|\s|-|$)", trad_up):
            return "NIFTY"
        return None

    st_up = (search_text or "").upper()
    if re.search(r"\bBANKNIFTY\b", st_up):
        return "BANKNIFTY"
    if re.search(r"\bNIFTY\b", st_up) and not any(
        x in st_up for x in ("FINNIFTY", "MIDCPNIFTY", "BANKFINIFTY", "NIFTYNXT50", "NIFTYIT")
    ):
        return "NIFTY"
    return None


def _build_instrument_records(df: pd.DataFrame, today: datetime.date) -> list[dict]:
    """
    Convert raw broker DataFrame rows into instrument_master Supabase records,
    keeping only NIFTY and BANKNIFTY CE/PE contracts with a future expiry.
    """
    records = []
    today_str = today.isoformat()

    for _, row in df.iterrows():
        sym_id_val  = clean_val(row.get("symId"))
        opt_type    = clean_val(row.get("optType")).upper()
        search_text = clean_val(row.get("searchText")).upper()
        trad_sym    = clean_val(row.get("tradSymbol")) or clean_val(row.get("dispSymbol")) or clean_val(row.get("dispName"))
        expiry_raw  = row.get("expiry")
        strike_raw  = row.get("strike")
        lot_raw     = row.get("lot")

        if not sym_id_val or not trad_sym:
            continue
        if opt_type not in ("CE", "PE"):
            continue

        # Classify underlying strictly
        symbol = _classify_index_symbol(row, trad_sym=trad_sym, search_text=search_text)
        if not symbol:
            continue  # not NIFTY or BANKNIFTY

        # Parse expiry — skip expired contracts
        try:
            expiry_dt = pd.to_datetime(expiry_raw, errors="coerce")
            if pd.isna(expiry_dt) or expiry_dt.date() < today:
                continue
            expiry_str = expiry_dt.strftime("%Y-%m-%d")
        except Exception:
            continue

        # Parse strike — handle broker format where strike is stored ×100
        try:
            strike_num = float(str(strike_raw).replace(",", ""))
            if abs(strike_num) >= 100_000:
                strike_num = round(strike_num / 100.0, 2)
        except (ValueError, TypeError):
            continue

        # Parse lot size
        try:
            lot_size = int(float(str(lot_raw))) if lot_raw and clean_val(lot_raw) != "" else 0
        except (ValueError, TypeError):
            lot_size = 0

        records.append({
            "sym_id":       sym_id_val,
            "trad_symbol":  trad_sym,
            "symbol":       symbol,
            "strike":       strike_num,
            "expiry":       expiry_str,
            "option_type":  opt_type,
            "lot_size":     lot_size,
            "updated_date": today_str,
        })

    return records



def _batch_insert_instruments(supabase, records: list[dict], retries: int = 3) -> int:
    """Insert records in chunks of INSERT_BATCH_SIZE with exponential back-off on failure."""
    total_inserted = 0
    for chunk_start in range(0, len(records), INSERT_BATCH_SIZE):
        chunk = records[chunk_start: chunk_start + INSERT_BATCH_SIZE]
        chunk_num = chunk_start // INSERT_BATCH_SIZE + 1
        for attempt in range(1, retries + 1):
            try:
                supabase.table("instrument_master").insert(chunk).execute()
                total_inserted += len(chunk)
                break
            except Exception as exc:
                logging.error(
                    f"[INSTRUMENT] Batch insert chunk {chunk_num} attempt {attempt} failed: {exc}"
                )
                if attempt < retries:
                    time.sleep(2 ** attempt)
                else:
                    logging.error(
                        f"[INSTRUMENT] Batch insert chunk {chunk_num} permanently failed — "
                        f"{len(chunk)} records lost"
                    )
    return total_inserted


# ─────────────────────────────────────────────────────────────
# In-memory instrument map builder — downloads from Tradejini
# ─────────────────────────────────────────────────────────────

def _get_spot_yfinance(ticker_symbol: str) -> float | None:
    """Fetch current index spot via bounded-timeout safe_yf_download. Used at startup/build time only."""
    try:
        import data_fetcher
        df = data_fetcher.safe_yf_download(ticker_symbol, interval="1m", period="5d", retries=2, delay=1, timeout=10)
        if df is not None and not df.empty:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if "Close" in df.columns and not df["Close"].dropna().empty:
                return float(df["Close"].dropna().iloc[-1])
    except Exception as exc:
        logging.warning(f"[SPOT] yfinance fetch failed for {ticker_symbol}: {exc}")
    return None


def build_instrument_map(force: bool = False) -> bool:
    """
    Download NFO instruments from Tradejini API, filter to NIFTY/BANKNIFTY
    nearest-expiry CE/PE options within ±1500 of current spot, and populate
    instrument_map for O(1) ATM lookup.

    Rules:
      - Runs at most once per startup unless force=True.
      - Queries the broker API directly — NOT Supabase.
      - NEVER called during trade execution.
      - Thread-safe via instrument_map_lock.

    Returns True on success, False on any failure.
    """
    with instrument_map_lock:
        if not force and instrument_map:
            logging.info("[INSTRUMENT MAP] Already built — skipping")
            return True

    # 1. Get any active broker session
    user_id = _get_any_active_user_id()
    if not user_id:
        logging.error("[INSTRUMENT MAP] No active broker session — cannot download instruments")
        return False

    # 2. Download raw NFO instruments from Tradejini
    logging.info("[INSTRUMENT MAP] Downloading NFO instruments from Tradejini...")
    df = download_nfo_instruments(user_id)
    if df is None or df.empty:
        logging.error("[INSTRUMENT MAP] Download returned no data")
        return False

    # 3. Get current spot prices for strike range filter
    nifty_spot = _get_spot_yfinance("^NSEI")
    banknifty_spot = _get_spot_yfinance("^NSEBANK")
    if nifty_spot is None:
        nifty_spot = 23000.0
        logging.warning(f"[INSTRUMENT MAP] NIFTY spot unavailable — using default {nifty_spot}")
    if banknifty_spot is None:
        banknifty_spot = 48000.0
        logging.warning(f"[INSTRUMENT MAP] BANKNIFTY spot unavailable — using default {banknifty_spot}")

    today = datetime.datetime.now(IST).date()

    # 4. Parse & filter raw data
    records_raw = []
    for _, row in df.iterrows():
        try:
            sym_id_val = clean_val(row.get("symId"))
            opt_type   = clean_val(row.get("optType")).upper()
            search_txt = clean_val(row.get("searchText")).upper()
            trad_sym   = (clean_val(row.get("tradSymbol"))
                          or clean_val(row.get("dispSymbol"))
                          or clean_val(row.get("dispName")))
            expiry_raw = row.get("expiry")
            strike_raw = row.get("strike")
            lot_raw    = row.get("lot") or row.get("lotSize") or row.get("lot_size")

            if not sym_id_val or not trad_sym:
                continue
            if opt_type not in ("CE", "PE"):
                continue

            symbol = _classify_index_symbol(row, trad_sym=trad_sym, search_text=search_txt)
            if not symbol:
                continue

            expiry_dt = pd.to_datetime(expiry_raw, errors="coerce")
            if pd.isna(expiry_dt) or expiry_dt.date() < today:
                continue
            expiry_str = expiry_dt.strftime("%Y-%m-%d")

            strike_num = float(str(strike_raw).replace(",", ""))
            if abs(strike_num) >= 100_000:
                strike_num = round(strike_num / 100.0, 2)

            try:
                lot_size = int(float(str(lot_raw))) if lot_raw and clean_val(lot_raw) != "" else 0
            except (ValueError, TypeError):
                lot_size = 0

            records_raw.append({
                "sym_id":      sym_id_val,
                "trad_symbol": trad_sym,
                "symbol":      symbol,
                "strike":      strike_num,
                "expiry":      expiry_str,
                "option_type": opt_type,
                "lot_size":    lot_size,
            })
        except (ValueError, TypeError, AttributeError):
            continue

    if not records_raw:
        logging.error("[INSTRUMENT MAP] No valid NIFTY/BANKNIFTY contracts after parsing")
        return False

    # 5. Find expiries
    expiries = sorted(set(r["expiry"] for r in records_raw))
    nearest_expiry = expiries[0] if expiries else "None"

    # 6. Filter to nearest expiry per symbol (load all available strikes)
    new_map: dict[str, dict] = {}
    count = 0
    for sym in ("NIFTY", "BANKNIFTY"):
        sym_records = [r for r in records_raw if r["symbol"] == sym]
        if not sym_records:
            continue
        sym_expiries = sorted(set(r["expiry"] for r in sym_records))
        sym_nearest_expiry = sym_expiries[0]
        
        sym_expiry_records = [r for r in sym_records if r["expiry"] == sym_nearest_expiry]
        lot_counts: dict[int, int] = {}
        for r in sym_expiry_records:
            key = f"{r['symbol']}_{int(r['strike'])}_{r['option_type']}"
            ls_val = int(r.get("lot_size") or 0)
            new_map[key] = {
                "token":       r["sym_id"],
                "symbol":      r["trad_symbol"],
                "expiry":      r["expiry"],
                "lot_size":    ls_val,
                "exchange":    "NFO",
                "index":       r["symbol"],
                "strike":      int(r["strike"]),
                "option_type": r["option_type"],
            }
            if 0 < ls_val <= 500:
                lot_counts[ls_val] = lot_counts.get(ls_val, 0) + 1
            count += 1
        if lot_counts:
            _LOT_SIZE_CACHE[sym] = max(lot_counts.items(), key=lambda kv: kv[1])[0]
        logging.info(f"[INSTRUMENT CACHE] Loaded {len(sym_expiry_records)} contracts for {sym} (nearest expiry: {sym_nearest_expiry})")

    # 7. Atomic swap
    with instrument_map_lock:
        instrument_map.clear()
        instrument_map.update(new_map)
        INSTRUMENT_MAP_META["nearest_expiry"]  = nearest_expiry
        INSTRUMENT_MAP_META["built_at"]        = datetime.datetime.now(IST)
        INSTRUMENT_MAP_META["contract_count"]  = count
        INSTRUMENT_MAP_META["nifty_spot"]      = nifty_spot
        INSTRUMENT_MAP_META["banknifty_spot"]  = banknifty_spot

    logging.info(f"[INSTRUMENT CACHE] Total loaded {count} contracts across symbols")
    logging.info(f"[INSTRUMENT CACHE] NIFTY spot: {nifty_spot:.2f} | BANKNIFTY spot: {banknifty_spot:.2f}")

    # 7b. Also resolve NIFTY / BANKNIFTY index symIds from Tradejini INDICES Symbol Store
    try:
        resolve_index_instruments(user_id=user_id, force=True)
    except Exception as idx_exc:
        logging.warning(f"[INSTRUMENT MAP] Index symId resolution skipped: {idx_exc}")

    # 8. Also store in Supabase for admin dashboard (non-critical)
    try:
        from supabase_client import supabase, supabase_retry
        supabase_records = _build_instrument_records_for_db(df, today)
        if supabase_records:
            # Clear previous day's data
            try:
                supabase_retry(
                    lambda: supabase.table("instrument_master").delete().neq("sym_id", "").execute()
                )
            except Exception:
                pass
            _batch_insert_instruments(supabase, supabase_records)
            logging.info(f"[INSTRUMENT MAP] Synced {len(supabase_records)} records to Supabase for admin")
    except Exception as exc:
        logging.warning(f"[INSTRUMENT MAP] Supabase sync skipped: {exc}")

    return True


def _build_instrument_records_for_db(df: pd.DataFrame, today: datetime.date) -> list[dict]:
    """Build Supabase-ready records from raw broker DataFrame (subset of _build_instrument_records)."""
    records = []
    today_str = today.isoformat()
    for _, row in df.iterrows():
        sym_id_val  = clean_val(row.get("symId"))
        opt_type    = clean_val(row.get("optType")).upper()
        search_text = clean_val(row.get("searchText")).upper()
        trad_sym    = (clean_val(row.get("tradSymbol"))
                       or clean_val(row.get("dispSymbol"))
                       or clean_val(row.get("dispName")))
        expiry_raw  = row.get("expiry")
        strike_raw  = row.get("strike")
        lot_raw     = row.get("lot")

        if not sym_id_val or not trad_sym:
            continue
        if opt_type not in ("CE", "PE"):
            continue

        symbol = _classify_index_symbol(row, trad_sym=trad_sym, search_text=search_text)
        if not symbol:
            continue

        try:
            expiry_dt = pd.to_datetime(expiry_raw, errors="coerce")
            if pd.isna(expiry_dt) or expiry_dt.date() < today:
                continue
            expiry_str = expiry_dt.strftime("%Y-%m-%d")
        except Exception:
            continue

        try:
            strike_num = float(str(strike_raw).replace(",", ""))
            if abs(strike_num) >= 100_000:
                strike_num = round(strike_num / 100.0, 2)
        except (ValueError, TypeError):
            continue

        try:
            lot_size = int(float(str(lot_raw))) if lot_raw and clean_val(lot_raw) != "" else 0
        except (ValueError, TypeError):
            lot_size = 0

        records.append({
            "sym_id":       sym_id_val,
            "trad_symbol":  trad_sym,
            "symbol":       symbol,
            "strike":       strike_num,
            "expiry":       expiry_str,
            "option_type":  opt_type,
            "lot_size":     lot_size,
            "updated_date": today_str,
        })
    return records


# ── Backward-compatible alias ─────────────────────────────────
def load_instrument_cache():
    """Legacy entry point — delegates to build_instrument_map."""
    build_instrument_map(force=False)


# ─────────────────────────────────────────────────────────────
# Public: validate_instrument_master
# ─────────────────────────────────────────────────────────────

def validate_instrument_master() -> dict:
    """
    Verify that today's instrument data exists and meets minimum thresholds.

    Returns a dict:
        { "valid": bool, "total": int, "nifty": int,
          "banknifty": int, "reason": str | None }
    """
    today  = datetime.datetime.now(IST).date().isoformat()
    result = {"valid": False, "total": 0, "nifty": 0, "banknifty": 0, "reason": None}

    try:
        from supabase_client import supabase

        # Total records for today
        total_res = (
            supabase.table("instrument_master")
            .select("sym_id", count="exact")
            .eq("updated_date", today)
            .execute()
        )
        total = total_res.count or 0
        result["total"] = total

        if total == 0:
            result["reason"] = "No instrument records found for today"
            logging.error("[ERROR] Instrument list empty — no records found for today in Supabase")
            return result

        # NIFTY count
        nifty_res = (
            supabase.table("instrument_master")
            .select("sym_id", count="exact")
            .eq("updated_date", today)
            .eq("symbol", "NIFTY")
            .execute()
        )
        nifty_count = nifty_res.count or 0
        result["nifty"] = nifty_count

        # BANKNIFTY count
        bnf_res = (
            supabase.table("instrument_master")
            .select("sym_id", count="exact")
            .eq("updated_date", today)
            .eq("symbol", "BANKNIFTY")
            .execute()
        )
        banknifty_count = bnf_res.count or 0
        result["banknifty"] = banknifty_count

        if nifty_count < MIN_NIFTY_RECORDS:
            result["reason"] = f"NIFTY contracts missing — only {nifty_count} records (min {MIN_NIFTY_RECORDS})"
            logging.error(f"[ERROR] NIFTY contracts missing — {nifty_count} records found")
            return result

        if banknifty_count < MIN_BANKNIFTY_RECORDS:
            result["reason"] = f"BANKNIFTY contracts missing — only {banknifty_count} records (min {MIN_BANKNIFTY_RECORDS})"
            logging.error(f"[ERROR] BANKNIFTY contracts missing — {banknifty_count} records found")
            return result

        result["valid"] = True
        logging.info(
            f"[INFO] Instrument validation successful | "
            f"total={total} NIFTY={nifty_count} BANKNIFTY={banknifty_count}"
        )
        # Update in-memory state so scheduler knows a refresh happened
        with _INSTRUMENT_STATE["refresh_lock"]:
            _INSTRUMENT_STATE["last_refresh_date"] = datetime.datetime.now(IST).date()

    except Exception as exc:
        logging.error(f"[INSTRUMENT] validate_instrument_master error: {exc}")
        result["reason"] = str(exc)

    return result


# ─────────────────────────────────────────────────────────────
# Public: select_atm_option  (O(1) map lookup — no DB)
# ─────────────────────────────────────────────────────────────

def _find_closest_strike(key_prefix: str, atm_strike: int, step: int, opt_type: str) -> str | None:
    """Find the closest strike available in instrument_map for the given index and option type."""
    closest_key = None
    min_diff = float('inf')
    with instrument_map_lock:
        for key in instrument_map:
            parts = key.split('_')
            if len(parts) == 3 and parts[0] == key_prefix and parts[2] == opt_type:
                try:
                    strike_val = int(parts[1])
                    diff = abs(strike_val - atm_strike)
                    if diff < min_diff:
                        min_diff = diff
                        closest_key = key
                except ValueError:
                    continue
    return closest_key


OPTION_SCAN_GLOBAL_MAX_WORKERS = 6
from concurrent.futures import ThreadPoolExecutor as _OptThreadPoolExecutor, as_completed as _opt_as_completed
_GLOBAL_OPTION_SCAN_POOL = _OptThreadPoolExecutor(max_workers=OPTION_SCAN_GLOBAL_MAX_WORKERS, thread_name_prefix="opt-scan")
_option_scan_metrics_lock = threading.Lock()
_active_option_scans = 0
_active_option_broker_requests = 0
_queued_option_requests = 0


def get_option_scan_metrics() -> dict:
    with _option_scan_metrics_lock:
        return {
            "max_workers": OPTION_SCAN_GLOBAL_MAX_WORKERS,
            "active_scans": _active_option_scans,
            "active_requests": _active_option_broker_requests,
            "queued_requests": _queued_option_requests,
        }


def _parse_expiry_date(expiry_val) -> datetime.date | None:
    if not expiry_val:
        return None
    s = str(expiry_val).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d%b%Y", "%Y/%m/%d"):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    try:
        dt = pd.to_datetime(s, errors="coerce")
        if not pd.isna(dt):
            return dt.date()
    except Exception:
        pass
    return None


def select_option_by_premium_range(
    user_id: str,
    index_ltp: float,
    index_name: str = "NIFTY",
    option_type: str = "PE",
    min_premium: float = 180.0,
    max_premium: float = 250.0,
    max_candidates: int = 30,
) -> tuple[str | None, str | None, float | None, str | None]:
    """
    Select an eligible CE/PE contract (ATM, ITM, or OTM) for `index_name` whose LIVE
    option premium is strictly within [min_premium, max_premium] (₹180–₹250),
    picking the contract with the HIGHEST available premium in range.

    Uses a shared application-wide ThreadPoolExecutor (OPTION_SCAN_GLOBAL_MAX_WORKERS)
    and validates NFO exchange, CE/PE type, nearest valid expiry, and non-ambiguous tokens.
    Returns (sym_id, trad_symbol, live_ltp, expiry) or (None, None, None, None).
    """
    global _active_option_scans, _active_option_broker_requests, _queued_option_requests
    import data_fetcher

    index_upper = (index_name or "NIFTY").upper().strip()
    opt_upper = (option_type or "PE").upper().strip()
    if opt_upper not in ("CE", "PE"):
        data_fetcher.OPTION_SELECT_STATUS[user_id] = {
            "selected_symbol": None,
            "selected_ltp": None,
            "failure_reason": f"Invalid option type {opt_upper}",
            "updated_at": time.time(),
        }
        return None, None, None, None

    today_ist = datetime.datetime.now(IST).date()
    parsed_entries: list[tuple[int, datetime.date, str, dict]] = []
    seen_strike_exp_tokens: dict[tuple[int, str], set[str]] = {}
    with instrument_map_lock:
        for key, entry in instrument_map.items():
            parts = key.split("_")
            if len(parts) != 3 or parts[0] != index_upper or parts[2] != opt_upper:
                continue
            try:
                strike_val = int(parts[1])
            except ValueError:
                continue
            exch = str(entry.get("exchange") or "NFO").upper().strip()
            if exch != "NFO":
                continue
            entry_opt = str(entry.get("option_type") or opt_upper).upper().strip()
            if entry_opt != opt_upper:
                continue
            entry_idx = str(entry.get("index") or index_upper).upper().strip()
            if entry_idx != index_upper:
                continue
            tok = str(entry.get("token") or "").strip()
            sym = str(entry.get("symbol") or "").strip()
            if not tok or not sym:
                continue
            exp_date = _parse_expiry_date(entry.get("expiry"))
            if exp_date is None or exp_date < today_ist:
                continue
            exp_iso = exp_date.isoformat()
            seen_strike_exp_tokens.setdefault((strike_val, exp_iso), set()).add(tok)
            parsed_entries.append((strike_val, exp_date, exp_iso, dict(entry)))

    if not parsed_entries:
        err_msg = f"No valid non-expired NFO {index_upper} {opt_upper} contracts in instrument_map"
        logging.error(f"[OPTION_SCAN_FAILED] user={user_id} {err_msg}")
        data_fetcher.OPTION_SELECT_STATUS[user_id] = {
            "selected_symbol": None,
            "selected_ltp": None,
            "failure_reason": err_msg,
            "updated_at": time.time(),
        }
        return None, None, None, None

    nearest_exp_date = min(item[1] for item in parsed_entries)
    candidates: list[tuple[float, int, dict]] = []
    seen_tokens: set[str] = set()
    for strike_val, exp_date, exp_iso, entry in parsed_entries:
        if exp_date != nearest_exp_date:
            continue
        if len(seen_strike_exp_tokens.get((strike_val, exp_iso), set())) > 1:
            logging.warning(
                f"[OPTION_STRIKE_REJECTED] user={user_id} index={index_upper} strike={strike_val} "
                f"expiry={exp_iso} reason=ambiguous_duplicate_contract"
            )
            continue
        tok = str(entry.get("token") or "").strip()
        if tok in seen_tokens:
            continue
        seen_tokens.add(tok)
        candidates.append((abs(strike_val - float(index_ltp)), strike_val, entry))

    if not candidates:
        err_msg = f"No unambiguous nearest-expiry {index_upper} {opt_upper} contracts in instrument_map"
        logging.error(f"[OPTION_SCAN_FAILED] user={user_id} {err_msg}")
        data_fetcher.OPTION_SELECT_STATUS[user_id] = {
            "selected_symbol": None,
            "selected_ltp": None,
            "failure_reason": err_msg,
            "updated_at": time.time(),
        }
        return None, None, None, None

    candidates.sort(key=lambda item: item[0])
    scan_list = candidates[:max_candidates]
    scan_start = time.monotonic()
    scan_deadline = scan_start + 8.0
    scan_expired = threading.Event()

    with _option_scan_metrics_lock:
        _active_option_scans += 1
        _queued_option_requests += len(scan_list)
        act_scans = _active_option_scans
        act_reqs = _active_option_broker_requests
        q_reqs = _queued_option_requests

    logging.info(
        f"[OPTION_SCAN_STARTED] user={user_id} index={index_upper} type={opt_upper} "
        f"spot={float(index_ltp):.2f} range=₹{min_premium:.0f}-₹{max_premium:.0f} "
        f"candidates={len(scan_list)} nearest_expiry={nearest_exp_date.isoformat()} "
        f"active_scans={act_scans} active_requests={act_reqs} queued_requests={q_reqs}"
    )

    eligible: list[dict] = []
    timed_out = False
    timeout_count = 0
    ltp_failures = 0

    # Check warm OPTION_LTP_CACHE (age <= 2.5s) first to avoid redundant broker REST probes;
    # selected winner is always revalidated live before returning.
    probe_list: list[tuple[float, int, dict]] = []
    cache_now = time.time()
    cache_ttl = 2.5
    with data_fetcher.option_cache_lock:
        for item in scan_list:
            _, strike_val, entry = item
            tok = str(entry.get("token") or "").strip()
            sym = str(entry.get("symbol") or "").strip()
            exp = entry.get("expiry")
            cached = data_fetcher.OPTION_LTP_CACHE.get(tok) if tok else None
            if (
                cached is not None
                and cached.get("price") is not None
                and float(cached["price"]) > 0
                and (cache_now - float(cached.get("updated_at") or 0.0)) <= cache_ttl
            ):
                price = float(cached["price"])
                if min_premium <= price <= max_premium:
                    eligible.append({
                        "token": tok,
                        "symbol": sym,
                        "ltp": price,
                        "expiry": exp,
                        "strike": strike_val,
                        "from_cache": True,
                    })
            else:
                probe_list.append(item)

    def _probe_strike(item):
        global _active_option_broker_requests, _queued_option_requests
        _, strike_val, entry = item
        if scan_expired.is_set():
            with _option_scan_metrics_lock:
                _queued_option_requests = max(0, _queued_option_requests - 1)
            return ("expired", strike_val, "", "", entry.get("expiry"), None, 0.0)
        tok = str(entry.get("token") or "").strip()
        sym = str(entry.get("symbol") or "").strip()
        exp = entry.get("expiry")
        if not tok or not sym:
            with _option_scan_metrics_lock:
                _queued_option_requests = max(0, _queued_option_requests - 1)
            return ("invalid", strike_val, tok, sym, exp, None, 0.0)
        with _option_scan_metrics_lock:
            _queued_option_requests = max(0, _queued_option_requests - 1)
            _active_option_broker_requests += 1
        t0 = time.monotonic()
        try:
            with data_fetcher._fast_option_scan():
                ltp_val = data_fetcher._fetch_option_ltp_raw(user_id, tok, sym)
        finally:
            with _option_scan_metrics_lock:
                _active_option_broker_requests = max(0, _active_option_broker_requests - 1)
        dt_ms = round((time.monotonic() - t0) * 1000.0, 1)
        if scan_expired.is_set():
            return ("expired", strike_val, tok, sym, exp, None, dt_ms)
        return ("ok", strike_val, tok, sym, exp, ltp_val, dt_ms)

    futures = [_GLOBAL_OPTION_SCAN_POOL.submit(_probe_strike, item) for item in probe_list]
    try:
        if futures:
            for fut in _opt_as_completed(futures, timeout=max(0.5, scan_deadline - time.monotonic())):
                if scan_expired.is_set():
                    timed_out = True
                    break
                status_tag, strike_val, tok, sym, exp, live_ltp, dt_ms = fut.result()
                if status_tag == "expired":
                    timeout_count += 1
                elif status_tag == "invalid":
                    logging.debug(f"[OPTION_STRIKE_REJECTED] user={user_id} strike={strike_val} reason=missing_token_or_symbol")
                elif live_ltp is None or float(live_ltp) <= 0:
                    ltp_failures += 1
                    logging.debug(
                        f"[OPTION_STRIKE_REJECTED] user={user_id} sym={sym} strike={strike_val} "
                        f"ltp={live_ltp} duration_ms={dt_ms} reason=ltp_unavailable"
                    )
                else:
                    price = float(live_ltp)
                    with data_fetcher.option_cache_lock:
                        data_fetcher.OPTION_LTP_CACHE[tok] = {"price": price, "updated_at": time.time()}
                    logging.debug(
                        f"[OPTION_STRIKE_CHECK] user={user_id} sym={sym} strike={strike_val} "
                        f"ltp=₹{price:.2f} duration_ms={dt_ms}"
                    )
                    if min_premium <= price <= max_premium:
                        eligible.append({
                            "token": tok,
                            "symbol": sym,
                            "ltp": price,
                            "expiry": exp,
                            "strike": strike_val,
                            "from_cache": False,
                        })
                    else:
                        rej_reason = f"below_min_{min_premium:.0f}" if price < min_premium else f"above_max_{max_premium:.0f}"
                        logging.debug(
                            f"[OPTION_STRIKE_REJECTED] user={user_id} sym={sym} strike={strike_val} "
                            f"ltp=₹{price:.2f} duration_ms={dt_ms} reason={rej_reason}"
                        )
                if time.monotonic() >= scan_deadline:
                    timed_out = True
                    scan_expired.set()
                    break
    except Exception as scan_exc:
        timed_out = True
        timeout_count += 1
        scan_expired.set()
        logging.warning(
            f"[OPTION_SCAN_TIMEOUT] user={user_id} index={index_upper} type={opt_upper} "
            f"duration_s={round(time.monotonic() - scan_start, 2)} timeouts={timeout_count} error={scan_exc}"
        )
    finally:
        scan_expired.set()
        cancelled_unstarted = 0
        for f in futures:
            if not f.done() and f.cancel():
                cancelled_unstarted += 1
        with _option_scan_metrics_lock:
            _active_option_scans = max(0, _active_option_scans - 1)
            if cancelled_unstarted:
                _queued_option_requests = max(0, _queued_option_requests - cancelled_unstarted)
            rem_scans = _active_option_scans
            rem_reqs = _active_option_broker_requests
            rem_q = _queued_option_requests
        logging.debug(
            f"[OPTION_SCAN_METRICS] user={user_id} duration_s={round(time.monotonic() - scan_start, 2)} "
            f"timeouts={timeout_count} cancelled_queued={cancelled_unstarted} "
            f"active_scans={rem_scans} active_requests={rem_reqs} queued_requests={rem_q}"
        )

    if timed_out and not eligible:
        err_msg = f"Option scan timed out after {round(time.monotonic() - scan_start, 2)}s ({len(scan_list)} strikes)"
        logging.warning(f"[OPTION_SCAN_FAILED] user={user_id} {err_msg}")
        data_fetcher.OPTION_SELECT_STATUS[user_id] = {
            "selected_symbol": None,
            "selected_ltp": None,
            "failure_reason": err_msg,
            "updated_at": time.time(),
        }
        return None, None, None, None

    if not eligible:
        err_msg = (
            f"No {index_upper} {opt_upper} in ₹{min_premium:.0f}-₹{max_premium:.0f} "
            f"(spot={index_ltp:.2f}, scanned={len(scan_list)}, ltp_failures={ltp_failures})"
        )
        logging.warning(f"[OPTION_SCAN_FAILED] user={user_id} {err_msg}")
        data_fetcher.OPTION_SELECT_STATUS[user_id] = {
            "selected_symbol": None,
            "selected_ltp": None,
            "failure_reason": err_msg,
            "updated_at": time.time(),
        }
        return None, None, None, None

    # Live-revalidate any cached eligible candidates in parallel before final ranking
    # so the highest valid live premium in [min_premium, max_premium] is always selected.
    live_eligible = [c for c in eligible if not c.get("from_cache")]
    cached_eligible = [c for c in eligible if c.get("from_cache")]

    if cached_eligible:
        def _reval_cached(cand):
            with data_fetcher._fast_option_scan():
                ltp_val = data_fetcher._fetch_option_ltp_raw(user_id, cand["token"], cand["symbol"])
            return cand, ltp_val

        reval_futs = [_GLOBAL_OPTION_SCAN_POOL.submit(_reval_cached, c) for c in cached_eligible]
        for rf in _opt_as_completed(reval_futs, timeout=max(0.5, min(3.0, scan_deadline - time.monotonic()) if time.monotonic() < scan_deadline else 1.5)):
            try:
                cand, reval_ltp = rf.result()
                if reval_ltp is not None and min_premium <= float(reval_ltp) <= max_premium:
                    price = float(reval_ltp)
                    cand["ltp"] = price
                    cand["from_cache"] = False
                    with data_fetcher.option_cache_lock:
                        data_fetcher.OPTION_LTP_CACHE[cand["token"]] = {"price": price, "updated_at": time.time()}
                    live_eligible.append(cand)
            except Exception:
                pass

    if not live_eligible:
        err_msg = (
            f"No {index_upper} {opt_upper} in ₹{min_premium:.0f}-₹{max_premium:.0f} after live revalidation"
        )
        logging.warning(f"[OPTION_SCAN_FAILED] user={user_id} {err_msg}")
        data_fetcher.OPTION_SELECT_STATUS[user_id] = {
            "selected_symbol": None,
            "selected_ltp": None,
            "failure_reason": err_msg,
            "updated_at": time.time(),
        }
        return None, None, None, None

    best = max(live_eligible, key=lambda c: c["ltp"])
    sorted_cands = sorted(live_eligible, key=lambda c: c["ltp"], reverse=True)
    cands_summary = ", ".join(f"{c['symbol']}@₹{c['ltp']:.2f}" for c in sorted_cands[:5])
    data_fetcher.OPTION_SELECT_STATUS[user_id] = {
        "selected_symbol": best["symbol"],
        "selected_ltp": best["ltp"],
        "failure_reason": None,
        "updated_at": time.time(),
    }
    logging.info(
        f"[OPTION_SELECTED] user={user_id} sym={best['symbol']} token={best['token']} strike={best['strike']} "
        f"expiry={best['expiry']} ltp=₹{best['ltp']:.2f} "
        f"(highest of {len(live_eligible)} eligible in ₹{min_premium:.0f}-₹{max_premium:.0f}: {cands_summary}, "
        f"duration_s={round(time.monotonic() - scan_start, 2)}, timeouts={timeout_count})"
    )
    try:
        import main
        main.add_log(
            user_id,
            f"🎯 [OPTION_SELECTED] {best['symbol']} @ ₹{best['ltp']:.2f} "
            f"(highest live premium among {len(live_eligible)} eligible in ₹{min_premium:.0f}-₹{max_premium:.0f}: {cands_summary})",
            category="BROKER_ORDERS",
            level="ACCEPTED",
        )
    except Exception:
        pass
    return best["token"], best["symbol"], best["ltp"], best["expiry"]


def select_atm_option(
    user_id: str,
    index_ltp: float,
    index_name: str = "NIFTY",
    option_type: str = "PE",
) -> tuple:
    """
    Find ATM option via O(1) instrument_map lookup — zero database queries.

    Returns (sym_id, trad_symbol, ltp) or (None, None, None).
    """
    step        = 50 if index_name.upper() == "NIFTY" else 100
    atm_strike  = round(index_ltp / step) * step
    opt_type    = option_type.upper().strip()
    index_upper = index_name.upper()
    cache_key   = f"{index_upper}_{int(atm_strike)}_{opt_type}"

    logging.info(
        f"[ATM LOOKUP] {cache_key}  (spot={index_ltp:.2f})"
    )

    # ── O(1) map lookup — RAM only, zero network ──────────────
    with instrument_map_lock:
        entry = instrument_map.get(cache_key)

    if entry is None:
        # Fallback: scan closest match
        fallback_key = _find_closest_strike(index_upper, int(atm_strike), step, opt_type)
        if fallback_key is not None:
            with instrument_map_lock:
                entry = instrument_map[fallback_key]
            fallback_strike = fallback_key.split('_')[1]
            logging.info(
                f"\nRequested: {atm_strike} {opt_type}\n"
                f"Available: {fallback_strike} {opt_type}\n"
                f"Using nearest strike: {fallback_strike} {opt_type}\n"
            )
            cache_key = fallback_key

    if entry is not None:
        best_token  = entry["token"]
        best_symbol = entry["symbol"]
        logging.info(f"[ATM LOOKUP] {cache_key} → token found")

        # LTP fetch (only network call at trade time)
        import data_fetcher
        option_ltp = data_fetcher.get_ltp(user_id, "NFO", best_symbol, best_token)

        if option_ltp is not None:
            logging.info(f"[ATM FOUND] sym={best_symbol} tok={best_token} ltp={option_ltp}")
            return best_token, best_symbol, float(option_ltp)
        else:
            logging.error(f"[ATM FAILURE] LTP fetch failed for {cache_key} — check broker session")
            return best_token, best_symbol, None

    # ── Complete failure — nothing in cache for this strike ──
    with instrument_map_lock:
        total = len(instrument_map)
        meta = dict(INSTRUMENT_MAP_META)

    logging.error(
        f"[ATM FAILURE]\n\n"
        f"Reason: No matching strike in instrument_map\n\n"
        f"Key: {cache_key}\n"
        f"Index: {index_upper}\n"
        f"Spot LTP: {index_ltp:.2f}\n"
        f"ATM Strike: {atm_strike}\n"
        f"Option Type: {opt_type}\n\n"
        f"Instrument Map: {total} contracts\n"
        f"Nearest Expiry: {meta.get('nearest_expiry')}\n"
        f"Built At: {meta.get('built_at')}\n"
        f"NIFTY Spot (build): {meta.get('nifty_spot')}\n"
        f"BANKNIFTY Spot (build): {meta.get('banknifty_spot')}"
    )
    return None, None, None


# ─────────────────────────────────────────────────────────────
# Kept for compatibility: raw NFO download (used by refresh)
# ─────────────────────────────────────────────────────────────

def download_nfo_instruments(user_id: str) -> pd.DataFrame:
    """Fetch the full NFO instrument list from the Tradejini broker API."""
    logging.info(f"[INSTRUMENT] Downloading NFO instruments via user_id={user_id}")
    try:
        groups = _fetch_symbol_groups(user_id)
        if not groups:
            logging.error("[INSTRUMENT] No symbol groups returned from broker API")
            return pd.DataFrame()

        option_groups = [g for g in groups if _is_option_group(g)]
        logging.info(f"[INSTRUMENT] Found {len(option_groups)} option/NFO symbol groups")

        all_records = []
        for g in option_groups:
            name = g.get("name")
            if not name:
                continue
            scrips = _fetch_group_scrips(name, user_id)
            logging.info(f"[INSTRUMENT] {len(scrips)} scrips fetched for group '{name}'")
            all_records.extend(scrips)

        if not all_records:
            logging.error("[INSTRUMENT] Zero scrips fetched across all option groups")
            return pd.DataFrame()

        df = pd.DataFrame(all_records)
        logging.info(f"[INSTRUMENT] Raw download complete — {len(df)} total rows")
        if not df.empty and "optType" in df.columns:
            logging.info(f"[INSTRUMENT] Unique optTypes: {df['optType'].unique().tolist()[:10]}")
        return df
    except Exception as exc:
        logging.error(f"[INSTRUMENT] download_nfo_instruments error: {exc}")
        return pd.DataFrame()

BASE_URL = "https://api.tradejini.com/v2"

instrument_cache = {}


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


def _headers(user_id: str, content_type: str | None = None) -> dict:
    """
    Build per-user auth headers dynamically.
    Fetches the latest broker_ctx from Supabase.
    """
    from session_manager import get_user_session
    broker_ctx = get_user_session(user_id)
    if not broker_ctx:
        raise ValueError(f"No active broker session for user {user_id}")
    
    headers = {
        "Authorization": f"Bearer {broker_ctx['api_key']}:{broker_ctx['access_token']}",
        "Accept": "application/json",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _response_payload(response: requests.Response):
    try:
        return response.json()
    except ValueError:
        return response.text


def _public_get(url: str, params: dict | None = None, timeout: int = 30):
    try:
        response = requests.get(
            url,
            params=params,
            headers={"Accept": "application/json"},
            timeout=timeout,
        )
        if response.status_code == 200:
            return _response_payload(response)
        logging.error(
            f"[API FAIL] GET {url} | Status: {response.status_code} | Response: {response.text}"
        )
    except Exception as exc:
        logging.error(f"[API EXCEPTION] GET {url} | Error: {exc}")
    return None


def _get(path: str, user_id: str, params: dict | None = None):
    from session_manager import is_account_approved
    if not is_account_approved(user_id):
        logging.warning(f"[BROKER BLOCKED] Skipping GET {path} for non-approved user {user_id}")
        return None
    url = f"{BASE_URL}{path}"
    _log_auth_check(user_id, path)
    try:
        sess = _get_http_session()
        response = sess.get(url, headers=_headers(user_id), params=params, timeout=15)
        if response.status_code == 200 and not _is_auth_error(response):
            return _response_payload(response)
        elif _is_auth_error(response):
            logging.warning(
                f"[SESSION EXPIRED]\n\n"
                f"User: {user_id}"
            )
            print(f"[SESSION EXPIRED]\nUser: {user_id}", flush=True)
            from session_manager import attempt_broker_auto_login
            if attempt_broker_auto_login(user_id):
                response = sess.get(url, headers=_headers(user_id), params=params, timeout=15)
                if response.status_code == 200:
                    logging.info(
                        f"[REQUEST RETRY SUCCESS]\n\n"
                        f"User: {user_id}"
                    )
                    return _response_payload(response)
            _handle_401(user_id, url)
        else:
            logging.error(
                f"[API FAIL] GET {url} | Status: {response.status_code} | Response: {response.text}"
            )
    except Exception as exc:
        logging.error(f"[API EXCEPTION] GET {url} | Error: {exc}")
    return None


def _post_form(path: str, user_id: str, payload: dict):
    from session_manager import is_account_approved
    if not is_account_approved(user_id):
        logging.warning(f"[BROKER BLOCKED] Skipping POST {path} for non-approved user {user_id}")
        return None
    url = f"{BASE_URL}{path}"
    _log_auth_check(user_id, path)
    try:
        sess = _get_http_session()
        response = sess.post(
            url,
            headers=_headers(user_id, "application/x-www-form-urlencoded"),
            data=payload,
            timeout=15,
        )
        if response.status_code == 200 and not _is_auth_error(response):
            return _response_payload(response)
        elif _is_auth_error(response):
            logging.warning(
                f"[SESSION EXPIRED]\n\n"
                f"User: {user_id}"
            )
            print(f"[SESSION EXPIRED]\nUser: {user_id}", flush=True)
            from session_manager import attempt_broker_auto_login
            if attempt_broker_auto_login(user_id):
                response = sess.post(
                    url,
                    headers=_headers(user_id, "application/x-www-form-urlencoded"),
                    data=payload,
                    timeout=15,
                )
                if response.status_code == 200:
                    logging.info(
                        f"[REQUEST RETRY SUCCESS]\n\n"
                        f"User: {user_id}"
                    )
                    return _response_payload(response)
            _handle_401(user_id, url)
        else:
            logging.error(
                f"[API FAIL] POST {url} | Status: {response.status_code} | Response: {response.text}"
            )
    except Exception as exc:
        logging.error(f"[API EXCEPTION] POST {url} | Error: {exc}")
    return None


def _delete(path: str, user_id: str, params: dict):
    from session_manager import is_account_approved
    if not is_account_approved(user_id):
        logging.warning(f"[BROKER BLOCKED] Skipping DELETE {path} for non-approved user {user_id}")
        return None
    url = f"{BASE_URL}{path}"
    _log_auth_check(user_id, path)
    try:
        response = requests.delete(url, headers=_headers(user_id), params=params, timeout=15)
        if response.status_code == 200 and not _is_auth_error(response):
            return _response_payload(response)
        elif _is_auth_error(response):
            logging.warning(
                f"[SESSION EXPIRED]\n\n"
                f"User: {user_id}"
            )
            print(f"[SESSION EXPIRED]\nUser: {user_id}", flush=True)
            from session_manager import attempt_broker_auto_login
            if attempt_broker_auto_login(user_id):
                response = requests.delete(url, headers=_headers(user_id), params=params, timeout=15)
                if response.status_code == 200:
                    logging.info(
                        f"[REQUEST RETRY SUCCESS]\n\n"
                        f"User: {user_id}"
                    )
                    return _response_payload(response)
            _handle_401(user_id, url)
        else:
            logging.error(
                f"[API FAIL] DELETE {url} | Status: {response.status_code} | Response: {response.text}"
            )
    except Exception as exc:
        logging.error(f"[API EXCEPTION] DELETE {url} | Error: {exc}")
    return None


def _extract_rows(payload):
    if isinstance(payload, list):
        return payload

    if isinstance(payload, dict):
        data = payload.get("d")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("rows", "scripts", "scrips", "items", "symbolStore"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
            return [data]

        data = payload.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("rows", "scripts", "scrips", "items"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
            return [data]

    return []


def _parse_csv_rows(csv_text: str) -> list[dict]:
    if not csv_text or not csv_text.strip():
        return []

    reader = csv.DictReader(io.StringIO(csv_text))
    if not reader.fieldnames:
        return []

    return [row for row in reader]


def _normalize_instrument_record(record: dict) -> dict:
    item = dict(record)
    lookup = {str(key).lower(): key for key in record.keys()}

    def pick(*aliases):
        for alias in aliases:
            source_key = lookup.get(alias.lower())
            if source_key is not None:
                return record.get(source_key)
        return None

    item["symId"] = pick("symId", "id", "symbolId") or item.get("symId")
    item["exchange"] = pick("exchange", "exch") or item.get("exchange")
    item["instrument"] = pick("instrument", "inst") or item.get("instrument")
    item["symbol"] = pick("symbol", "underlying", "name") or item.get("symbol")
    item["tradSymbol"] = pick("tradSymbol", "tradingSymbol") or item.get("tradSymbol")
    item["dispSymbol"] = pick("dispSymbol", "displaySymbol") or item.get("dispSymbol")
    item["dispName"] = pick("dispName", "displayname", "dispname") or item.get("dispName")
    item["optType"] = pick("optType", "optionType", "option_type", "opt_type") or item.get("optType")
    item["expiry"] = pick("expiry", "expDate", "expiryDate") or item.get("expiry")
    item["strike"] = pick("strike", "strikePrice") or item.get("strike")
    item["lot"] = pick("lot", "lotsize", "lotSize") or item.get("lot")

    search_parts = [
        item.get("symbol"),
        item.get("tradSymbol"),
        item.get("dispSymbol"),
        item.get("dispName"),
    ]
    item["searchText"] = " ".join(
        str(value).upper() for value in search_parts if value not in (None, "", "nan")
    )
    return item


def _fetch_symbol_groups(user_id: str) -> list[dict]:
    payload = _get("/api/mkt-data/scrips/symbol-store", user_id, params={"version": 0})
    rows = _extract_rows(payload)
    return [row for row in rows if isinstance(row, dict)]


def _is_option_group(group: dict) -> bool:
    name = str(group.get("name", ""))
    id_format = str(group.get("idFormat", ""))
    marker = f"{name} {id_format}".lower()
    return any(token in marker for token in ("strike", "option", "opt", "deriv", "nfo", "fo"))


def _is_indices_group(group: dict) -> bool:
    name = str(group.get("name", "")).strip().lower()
    id_format = str(group.get("idFormat", "")).strip().lower()
    if _is_option_group(group):
        return False
    return "indices" in name or "index" in name or "indices" in id_format


_INDEX_EXCLUDED_TOKENS = (
    "NXT", "NEXT", "FIN", "MID", "SML", "SMALL", "IT", "100", "200", "500",
    "PSE", "FMCG", "PHARMA", "AUTO", "METAL", "REALTY", "ENERGY", "INFRA",
    "MEDIA", "PVT", "PSU", "CPSE", "MNC", "SERV", "COMMOD", "CONSUM",
    "GROWTH", "VALUE", "VIX", "ALPHA", "BETA", "DIV", "SHARIAH", "MICRO",
    "LARGEMID", "ENERGY", "OIL", "GAS", "HEALTH", "MOBILITY", "DEFENCE",
)
_DISALLOWED_INDEX_IDS = {"99926000", "99926009"}
_index_resolve_lock = threading.Lock()
_INDEX_RESOLVE_STATE = {
    "last_attempt_ts": 0.0,
    "last_success_ts": 0.0,
    "consecutive_failures": 0,
    "backoff_until": 0.0,
    "last_error": None,
}


def _match_index_instrument(row: dict) -> str | None:
    """
    Strictly match Tradejini INDICES scrip-master rows to 'NIFTY' (Nifty 50)
    or 'BANKNIFTY' (Nifty Bank). Rejects NIFTYNXT50, FINNIFTY, MIDCPNIFTY, etc.
    """
    if not isinstance(row, dict):
        return None
    sym_id = clean_val(row.get("symId"))
    if not sym_id or sym_id in _DISALLOWED_INDEX_IDS:
        return None

    exch = clean_val(row.get("exchange")).upper()
    if exch and exch not in ("NSE", "INDICES", "NSE_INDICES", "IDX"):
        return None

    labels = [
        re.sub(r"\s+", " ", clean_val(row.get(k)).upper()).strip()
        for k in ("symbol", "tradSymbol", "dispSymbol", "dispName")
        if clean_val(row.get(k))
    ]
    if not labels:
        return None

    joined = " ".join(labels)
    for bad in _INDEX_EXCLUDED_TOKENS:
        if re.search(rf"(?<![A-Z0-9]){re.escape(bad)}(?![A-Z0-9])", joined) or bad in joined.replace(" ", ""):
            return None

    for lbl in labels:
        if lbl in ("NIFTY 50", "NIFTY50", "NIFTY"):
            return "NIFTY"
        if lbl in ("NIFTY BANK", "NIFTYBANK", "BANKNIFTY", "BANK NIFTY"):
            return "BANKNIFTY"
    return None


def resolve_index_instruments(user_id: str | None = None, force: bool = False) -> dict[str, dict]:
    """
    Resolve NIFTY (Nifty 50) and BANKNIFTY (Nifty Bank) Tradejini `symId`s once
    from the authenticated Symbol Store INDICES group and update data_fetcher.INDEX_MAP.
    """
    import data_fetcher

    now = time.time()
    with _index_resolve_lock:
        if not force and float(_INDEX_RESOLVE_STATE.get("backoff_until") or 0.0) > now:
            return {}
        _INDEX_RESOLVE_STATE["last_attempt_ts"] = now

    uid = user_id or _get_any_active_user_id()
    if not uid:
        with _index_resolve_lock:
            _INDEX_RESOLVE_STATE["consecutive_failures"] += 1
            fails = _INDEX_RESOLVE_STATE["consecutive_failures"]
            _INDEX_RESOLVE_STATE["last_error"] = "No active approved broker session for INDICES Symbol Store"
            _INDEX_RESOLVE_STATE["backoff_until"] = now + min(60.0, 5.0 * (2 ** min(3, fails - 1)))
        logging.warning("[INDEX_RESOLVE] Skipped INDICES Symbol Store lookup — no active approved broker session")
        return {}

    try:
        groups = _fetch_symbol_groups(uid)
        indices_groups = [g for g in groups if _is_indices_group(g)]
        # Prioritize exact 'INDICES' group name first
        indices_groups.sort(key=lambda g: (0 if str(g.get("name", "")).strip().upper() == "INDICES" else 1, str(g.get("name", ""))))

        candidates_by_idx: dict[str, dict[str, dict]] = {"NIFTY": {}, "BANKNIFTY": {}}
        for grp in indices_groups:
            gname = grp.get("name")
            if not gname:
                continue
            scrips = _fetch_group_scrips(gname, uid)
            for row in scrips:
                matched_idx = _match_index_instrument(row)
                if not matched_idx:
                    continue
                sid = clean_val(row.get("symId"))
                if not sid or sid in _DISALLOWED_INDEX_IDS:
                    continue
                candidates_by_idx[matched_idx][sid] = {
                    "sym_id": sid,
                    "exchange": clean_val(row.get("exchange")).upper() or "NSE",
                    "segment": str(gname),
                    "trad_symbol": clean_val(row.get("dispName")) or clean_val(row.get("tradSymbol")) or clean_val(row.get("symbol")) or matched_idx,
                }

        resolved: dict[str, dict] = {}
        for idx_name in ("NIFTY", "BANKNIFTY"):
            matches = candidates_by_idx[idx_name]
            if len(matches) == 1:
                sid, info = next(iter(matches.items()))
                resolved[idx_name] = info
                logging.info(
                    f"[INDEX_RESOLVED] index={idx_name} symId={sid} exchange={info['exchange']} "
                    f"segment={info['segment']} trad_symbol={info['trad_symbol']!r}"
                )
            elif len(matches) > 1:
                logging.error(
                    f"[INDEX_RESOLVE_AMBIGUOUS] index={idx_name} matched multiple symIds={list(matches.keys())} — rejecting ambiguous mapping"
                )
            else:
                logging.warning(f"[INDEX_RESOLVE_MISSING] index={idx_name} not found in INDICES Symbol Store")

        if resolved:
            data_fetcher.update_index_mapping(resolved)

        with _index_resolve_lock:
            if len(resolved) >= 1:
                _INDEX_RESOLVE_STATE["consecutive_failures"] = 0
                _INDEX_RESOLVE_STATE["last_success_ts"] = time.time()
                _INDEX_RESOLVE_STATE["last_error"] = None
                _INDEX_RESOLVE_STATE["backoff_until"] = 0.0
            else:
                _INDEX_RESOLVE_STATE["consecutive_failures"] += 1
                fails = _INDEX_RESOLVE_STATE["consecutive_failures"]
                _INDEX_RESOLVE_STATE["last_error"] = "INDICES Symbol Store returned no valid NIFTY/BANKNIFTY symIds"
                _INDEX_RESOLVE_STATE["backoff_until"] = time.time() + min(60.0, 5.0 * (2 ** min(3, fails - 1)))

        return resolved
    except Exception as exc:
        with _index_resolve_lock:
            _INDEX_RESOLVE_STATE["consecutive_failures"] += 1
            fails = _INDEX_RESOLVE_STATE["consecutive_failures"]
            _INDEX_RESOLVE_STATE["last_error"] = str(exc)
            _INDEX_RESOLVE_STATE["backoff_until"] = time.time() + min(60.0, 5.0 * (2 ** min(3, fails - 1)))
        logging.warning(f"[INDEX_RESOLVE_ERROR] INDICES Symbol Store resolution failed: {exc}")
        return {}


def _fetch_group_scrips(group_name: str, user_id: str) -> list[dict]:
    url = f"{BASE_URL}/api/mkt-data/scrips/symbol-store/{quote(group_name, safe='')}"
    _log_auth_check(user_id, f"scrips/{group_name}")
    try:
        from session_manager import get_user_session
        broker_ctx = get_user_session(user_id)
        if not broker_ctx:
            return []

        headers = {
            "Authorization": f"Bearer {broker_ctx['api_key']}:{broker_ctx['access_token']}",
            "Accept": "application/json"
        }
        response = requests.get(url, headers=headers, timeout=45)
        if response.status_code == 200:
            payload = _response_payload(response)
            if isinstance(payload, str):
                rows = _parse_csv_rows(payload)
            else:
                rows = _extract_rows(payload)

            return [
                _normalize_instrument_record(row)
                for row in rows
                if isinstance(row, dict)
            ]
        elif response.status_code == 401:
            logging.warning(
                f"[SESSION EXPIRED]\n\n"
                f"User: {user_id}"
            )
            print(f"[SESSION EXPIRED]\nUser: {user_id}", flush=True)
            from session_manager import attempt_broker_auto_login
            if attempt_broker_auto_login(user_id):
                # rebuild headers for retry
                broker_ctx = get_user_session(user_id)
                if broker_ctx:
                    retry_headers = {
                        "Authorization": f"Bearer {broker_ctx['api_key']}:{broker_ctx['access_token']}",
                        "Accept": "application/json"
                    }
                    response = requests.get(url, headers=retry_headers, timeout=45)
                    if response.status_code == 200:
                        logging.info(
                            f"[REQUEST RETRY SUCCESS]\n\n"
                            f"User: {user_id}"
                        )
                        payload = _response_payload(response)
                        if isinstance(payload, str):
                            rows = _parse_csv_rows(payload)
                        else:
                            rows = _extract_rows(payload)
                        return [
                            _normalize_instrument_record(row)
                            for row in rows
                            if isinstance(row, dict)
                        ]
            _handle_401(user_id, url)
        else:
            logging.error(
                f"[SCRIP FAIL] GET {group_name} | Status: {response.status_code} | Response: {response.text}"
            )
    except Exception as exc:
        logging.error(f"[SCRIP EXCEPTION] {group_name} | Error: {exc}")
    return []


# ─────────────────────────────────────────────────────────────
# Instrument status helper (for admin endpoint)
# ─────────────────────────────────────────────────────────────

def get_instrument_status() -> dict:
    """Return a summary of the current instrument_master state."""
    today = datetime.datetime.now(IST).date().isoformat()
    status = {
        "last_refresh_date": str(_INSTRUMENT_STATE.get("last_refresh_date") or "never"),
        "is_refreshing":     _INSTRUMENT_STATE["is_refreshing"],
        "today":             today,
        "total":             0,
        "nifty":             0,
        "banknifty":         0,
    }
    try:
        from supabase_client import supabase
        total_res = (
            supabase.table("instrument_master")
            .select("sym_id", count="exact")
            .eq("updated_date", today)
            .execute()
        )
        status["total"] = total_res.count or 0

        nifty_res = (
            supabase.table("instrument_master")
            .select("sym_id", count="exact")
            .eq("updated_date", today)
            .eq("symbol", "NIFTY")
            .execute()
        )
        status["nifty"] = nifty_res.count or 0

        bnf_res = (
            supabase.table("instrument_master")
            .select("sym_id", count="exact")
            .eq("updated_date", today)
            .eq("symbol", "BANKNIFTY")
            .execute()
        )
        status["banknifty"] = bnf_res.count or 0
    except Exception as exc:
        status["error"] = str(exc)
    return status


def _extract_order_id(payload) -> str | None:
    if not isinstance(payload, dict):
        return None

    for container_key in ("d", "data"):
        container = payload.get(container_key)
        if isinstance(container, dict):
            order_id = container.get("orderId") or container.get("orderid")
            if order_id:
                return str(order_id)

    order_id = payload.get("orderId") or payload.get("orderid")
    return str(order_id) if order_id else None


def _request_strict(
    method: str,
    path: str,
    user_id: str,
    params: dict | None = None,
    data: dict | None = None,
    timeout: int = 15,
) -> dict:
    """
    Execute a Tradejini API request and distinguish success from API failure / auth failure.
    Returns {"ok": bool, "data": any, "auth_error": bool, "error": str | None, "status_code": int | None}.
    """
    from session_manager import is_account_approved, get_account_status
    if not is_account_approved(user_id):
        acct_status = get_account_status(user_id)
        logging.warning(f"[BROKER BLOCKED] Skipping {method.upper()} {path} for user {user_id} (status={acct_status})")
        return {
            "ok": False,
            "data": None,
            "auth_error": True,
            "error": f"Account is {acct_status} — broker API access disabled",
            "status_code": None,
        }
    url = f"{BASE_URL}{path}"
    _log_auth_check(user_id, path)

    def _call():
        m = method.upper()
        sess = _get_http_session()
        if m == "GET":
            return sess.get(url, headers=_headers(user_id), params=params, timeout=timeout)
        if m == "POST":
            return sess.post(
                url,
                headers=_headers(user_id, "application/x-www-form-urlencoded"),
                data=data,
                timeout=timeout,
            )
        if m == "PUT":
            return sess.put(
                url,
                headers=_headers(user_id, "application/x-www-form-urlencoded"),
                data=data,
                timeout=timeout,
            )
        if m == "DELETE":
            return sess.delete(url, headers=_headers(user_id), params=params, timeout=timeout)
        raise ValueError(f"Unsupported HTTP method: {method}")

    try:
        response = _call()
        if response.status_code == 200 and not _is_auth_error(response):
            payload = _response_payload(response)
            if isinstance(payload, dict) and str(payload.get("s", "")).lower() == "error":
                msg = payload.get("msg") or payload.get("message") or payload.get("errmsg") or "Broker API error"
                return {"ok": False, "data": payload, "auth_error": False, "error": str(msg), "status_code": 200}
            return {"ok": True, "data": payload, "auth_error": False, "error": None, "status_code": 200}

        if _is_auth_error(response):
            logging.warning(f"[SESSION EXPIRED]\n\nUser: {user_id}")
            from session_manager import attempt_broker_auto_login
            if attempt_broker_auto_login(user_id):
                response = _call()
                if response.status_code == 200 and not _is_auth_error(response):
                    payload = _response_payload(response)
                    return {"ok": True, "data": payload, "auth_error": False, "error": None, "status_code": 200}
            _handle_401(user_id, url)
            return {
                "ok": False,
                "data": None,
                "auth_error": True,
                "error": "Broker session expired or unauthorized",
                "status_code": response.status_code,
            }

        logging.error(
            f"[API FAIL] {method.upper()} {url} | Status: {response.status_code} | Response: {response.text}"
        )
        return {
            "ok": False,
            "data": _response_payload(response),
            "auth_error": False,
            "error": f"HTTP {response.status_code}: {response.text[:200]}",
            "status_code": response.status_code,
        }
    except Exception as exc:
        logging.error(f"[API EXCEPTION] {method.upper()} {url} | Error: {exc}")
        return {"ok": False, "data": None, "auth_error": False, "error": str(exc), "status_code": None}


def _put_form(path: str, user_id: str, payload: dict):
    res = _request_strict("PUT", path, user_id, data=payload)
    return res["data"] if res["ok"] else None


def get_broker_positions(user_id: str) -> dict:
    """
    Fetch actual broker positions via GET /api/oms/positions.
    Returns {"ok": bool, "positions": list[dict], "auth_error": bool, "error": str | None}.
    Distinguishes Tradejini HTTP 200 {"s":"error","msg":"No Data Available"} (empty position book)
    from genuine broker API failures, and NEVER returns ok=True on HTTP/network/auth failure.
    """
    res = _request_strict("GET", "/api/oms/positions", user_id, timeout=15)
    if not res["ok"]:
        err_low = str(res.get("error") or "").strip().lower()
        if (
            res.get("status_code") == 200
            and not res.get("auth_error")
            and "no data available" in err_low
        ):
            logging.info(f"[POSITIONS EMPTY] user={user_id}: Tradejini returned 'No Data Available' (0 open positions)")
            return {"ok": True, "positions": [], "auth_error": False, "error": None}
        return {
            "ok": False,
            "positions": [],
            "auth_error": res["auth_error"],
            "error": res["error"],
        }

    payload = res["data"]
    if not isinstance(payload, (dict, list)):
        return {
            "ok": False,
            "positions": [],
            "auth_error": False,
            "error": "Invalid positions payload format",
        }
    if isinstance(payload, dict) and str(payload.get("s", "")).lower() not in ("ok", ""):
        return {
            "ok": False,
            "positions": [],
            "auth_error": False,
            "error": str(payload.get("msg") or payload.get("message") or "Positions error"),
        }

    rows = [r for r in _extract_rows(payload) if isinstance(r, dict)]
    return {"ok": True, "positions": rows, "auth_error": False, "error": None}


def get_broker_orders(user_id: str) -> dict:
    """
    Fetch today's broker order book via GET /api/oms/orders.
    Returns {"ok": bool, "orders": list[dict], "auth_error": bool, "error": str | None}.
    """
    res = _request_strict("GET", "/api/oms/orders", user_id, timeout=15)
    if not res["ok"]:
        return {
            "ok": False,
            "orders": [],
            "auth_error": res["auth_error"],
            "error": res["error"],
        }
    rows = [r for r in _extract_rows(res["data"]) if isinstance(r, dict)]
    return {"ok": True, "orders": rows, "auth_error": False, "error": None}


def get_broker_trades(user_id: str) -> dict:
    """
    Fetch today's executed fills via GET /api/oms/trades.
    Returns {"ok": bool, "trades": list[dict], "auth_error": bool, "error": str | None}.
    """
    res = _request_strict("GET", "/api/oms/trades", user_id, timeout=15)
    if not res["ok"]:
        return {
            "ok": False,
            "trades": [],
            "auth_error": res["auth_error"],
            "error": res["error"],
        }
    rows = [r for r in _extract_rows(res["data"]) if isinstance(r, dict)]
    return {"ok": True, "trades": rows, "auth_error": False, "error": None}


def get_broker_limits(user_id: str) -> dict:
    """
    Fetch account cash/margin limits via GET /api/oms/limits.
    Returns {"ok": bool, "limits": list[dict], "available_margin": float | None, "available_cash": float | None, "error": str | None}.
    """
    res = _request_strict("GET", "/api/oms/limits", user_id, timeout=15)
    if not res["ok"]:
        return {
            "ok": False,
            "limits": [],
            "available_margin": None,
            "available_cash": None,
            "auth_error": res["auth_error"],
            "error": res["error"],
        }
    rows = [r for r in _extract_rows(res["data"]) if isinstance(r, dict)]
    avail_margin = None
    avail_cash = None
    for row in rows:
        m = row.get("availMargin") or row.get("availableMargin") or row.get("netMargin")
        c = row.get("availCash") or row.get("availableCash") or row.get("cash")
        if m is not None:
            try:
                avail_margin = (avail_margin or 0.0) + float(m)
            except (TypeError, ValueError):
                pass
        if c is not None:
            try:
                avail_cash = (avail_cash or 0.0) + float(c)
            except (TypeError, ValueError):
                pass
    return {
        "ok": True,
        "limits": rows,
        "available_margin": avail_margin,
        "available_cash": avail_cash,
        "auth_error": False,
        "error": None,
    }


def check_order_margin(
    user_id: str,
    sym_id: str,
    qty: int,
    side: str,
    order_type: str = "market",
    product: str = "intraday",
) -> dict:
    """
    Validate margin & available funds via POST /api/oms/margin (and fallback GET /api/oms/limits).
    Returns {"ok": bool, "sufficient": bool, "required_margin": float | None,
             "available_margin": float | None, "shortfall": float, "reason": str | None, "raw": any}.
    """
    payload = {
        "symId": str(sym_id),
        "qty": int(qty),
        "side": str(side).lower(),
        "type": str(order_type).lower(),
        "product": str(product).lower(),
    }
    res = _request_strict("POST", "/api/oms/margin", user_id, data=payload, timeout=15)
    if res["ok"] and isinstance(res["data"], dict):
        d = res["data"].get("d") if isinstance(res["data"].get("d"), dict) else res["data"].get("data")
        if not isinstance(d, dict):
            d = res["data"]
        try:
            req_m = float(d.get("requiredMargin") or d.get("marginRequired") or 0.0)
        except (TypeError, ValueError):
            req_m = 0.0
        try:
            avail_m = float(d.get("availableMargin") or d.get("availMargin") or 0.0)
        except (TypeError, ValueError):
            avail_m = 0.0
        try:
            shortfall = float(d.get("shortfall") or 0.0)
        except (TypeError, ValueError):
            shortfall = 0.0

        # If API explicitly reported shortfall or available < required
        if shortfall > 0 or (req_m > 0 and avail_m < req_m):
            deficit = shortfall if shortfall > 0 else round(req_m - avail_m, 2)
            return {
                "ok": True,
                "sufficient": False,
                "required_margin": req_m,
                "available_margin": avail_m,
                "shortfall": deficit,
                "reason": f"Insufficient margin: required ₹{req_m:.2f}, available ₹{avail_m:.2f}, shortfall ₹{deficit:.2f}",
                "raw": res["data"],
            }
        return {
            "ok": True,
            "sufficient": True,
            "required_margin": req_m,
            "available_margin": avail_m,
            "shortfall": 0.0,
            "reason": None,
            "raw": res["data"],
        }

    # Margin endpoint failed — check limits so we don't blindly enter uncovered short trades
    limits = get_broker_limits(user_id)
    if limits["ok"] and limits["available_margin"] is not None:
        if limits["available_margin"] <= 0:
            return {
                "ok": False,
                "sufficient": False,
                "required_margin": None,
                "available_margin": limits["available_margin"],
                "shortfall": 0.0,
                "reason": f"Available margin is ₹{limits['available_margin']:.2f} (margin API error: {res['error']})",
                "raw": res["data"],
            }
        # Cannot verify exact required margin for short selling without margin endpoint
        return {
            "ok": False,
            "sufficient": False,
            "required_margin": None,
            "available_margin": limits["available_margin"],
            "shortfall": 0.0,
            "reason": f"Unable to verify required margin via broker API ({res['error']})",
            "raw": res["data"],
        }

    return {
        "ok": False,
        "sufficient": False,
        "required_margin": None,
        "available_margin": None,
        "shortfall": 0.0,
        "reason": f"Margin & funds check failed: {res['error'] or limits.get('error')}",
        "raw": res["data"],
    }


def get_lot_size_for_symbol(index_name: str, sym_id: str | None = None) -> int:
    """
    Dynamically retrieve exchange lot size for NIFTY/BANKNIFTY from instrument_map
    or Supabase instrument_master; falls back safely only if instrument data is unavailable.
    """
    idx = (index_name or "NIFTY").upper().strip()

    with instrument_map_lock:
        if sym_id:
            for entry in instrument_map.values():
                if str(entry.get("token")) == str(sym_id) and int(entry.get("lot_size") or 0) > 0:
                    ls = int(entry["lot_size"])
                    _LOT_SIZE_CACHE[idx] = ls
                    return ls
        prefix = f"{idx}_"
        lot_counts: dict[int, int] = {}
        for key, entry in instrument_map.items():
            if key.startswith(prefix):
                ls_val = int(entry.get("lot_size") or 0)
                if 0 < ls_val <= 500:
                    lot_counts[ls_val] = lot_counts.get(ls_val, 0) + 1
        if lot_counts:
            ls = max(lot_counts.items(), key=lambda kv: kv[1])[0]
            _LOT_SIZE_CACHE[idx] = ls
            return ls
        cached = _LOT_SIZE_CACHE.get(idx)
        if cached and 0 < cached <= 500:
            return cached

    try:
        from supabase_client import supabase, supabase_retry
        res = supabase_retry(
            lambda: supabase.table("instrument_master")
            .select("lot_size")
            .eq("symbol", idx)
            .gt("lot_size", 0)
            .order("updated_date", desc=True)
            .limit(50)
            .execute()
        )
        if res and res.data:
            db_counts: dict[int, int] = {}
            for r in res.data:
                ls_val = int(r.get("lot_size") or 0)
                if 0 < ls_val <= 500:
                    db_counts[ls_val] = db_counts.get(ls_val, 0) + 1
            if db_counts:
                ls = max(db_counts.items(), key=lambda kv: kv[1])[0]
                with instrument_map_lock:
                    _LOT_SIZE_CACHE[idx] = ls
                return ls
    except Exception as exc:
        logging.warning(f"[LOT SIZE] Supabase lookup failed for {idx}: {exc}")

    fallback = 30 if idx == "BANKNIFTY" else 65
    logging.warning(f"[LOT SIZE] Dynamic lot size unavailable for {idx} — using fallback {fallback}")
    return fallback


def validate_order_quantity(index_name: str, qty: int, sym_id: str | None = None) -> tuple[bool, int, str]:
    """Validate quantity is positive and a clean multiple of lot size."""
    try:
        qty_int = int(qty)
    except (TypeError, ValueError):
        return False, 0, f"Invalid quantity: {qty!r}"

    lot_size = get_lot_size_for_symbol(index_name, sym_id=sym_id)
    if qty_int <= 0:
        return False, 0, f"Quantity must be positive, got {qty_int}"
    if qty_int % lot_size != 0:
        return False, 0, f"Quantity {qty_int} is not a multiple of {index_name} lot size ({lot_size})"
    return True, qty_int, "ok"


def _unique_remarks(prefix: str) -> str:
    """Generate an alphanumeric per-order remark tag <= 16 chars."""
    clean = "".join(ch for ch in str(prefix).upper() if ch.isalnum())[:8]
    return f"{clean}{uuid.uuid4().hex[:6].upper()}"


def verify_broker_order_placed(
    user_id: str,
    symboltoken: str,
    qty: int,
    side: str,
    remarks: str,
    exclude_order_ids: set[str] | None = None,
) -> str | None:
    """
    Check the broker's order book AND trade book for a matching order to prevent
    duplicate execution after an API timeout or connection error.
    Returns the order ID if found, otherwise None.
    """
    excluded = {str(x) for x in (exclude_order_ids or set())}
    try:
        logging.info(f"[ORDER SAFETY] Checking order book for duplicate check... user={user_id} token={symboltoken} side={side} remarks={remarks}")
        orders_res = get_broker_orders(user_id)
        if orders_res.get("ok"):
            for order in orders_res.get("orders", []):
                ord_tok = order.get("symId")
                try:
                    ord_qty = int(float(order.get("qty") or 0))
                except (TypeError, ValueError):
                    ord_qty = 0

                ord_side = str(order.get("side", "")).lower()
                ord_remarks = str(order.get("remarks", ""))
                order_id = str(order.get("orderId") or order.get("orderid") or "")

                if order_id and order_id in excluded:
                    continue

                if (
                    str(ord_tok) == str(symboltoken)
                    and int(ord_qty) == int(qty)
                    and ord_side == side.lower()
                    and ord_remarks == remarks
                ):
                    status = str(order.get("status", "")).lower()
                    if status not in ("rejected", "cancelled", "canceled") and order_id:
                        logging.info(f"[ORDER SAFETY] Duplicate order verified in orderbook! ID={order_id} status={status}")
                        return order_id

        # Fallback: check Tradejini trade book (executed fills) in case orderbook omitted remarks or lagged
        trades_res = get_broker_trades(user_id)
        if trades_res.get("ok"):
            for tr in trades_res.get("trades", []):
                tr_tok = tr.get("symId") or tr.get("symboltoken")
                tr_side = str(tr.get("side") or tr.get("transactionType") or "").lower()
                tr_remarks = str(tr.get("remarks") or "")
                tr_oid = str(tr.get("orderId") or tr.get("orderid") or "")
                try:
                    tr_qty = int(float(tr.get("qty") or tr.get("fillQty") or 0))
                except (TypeError, ValueError):
                    tr_qty = 0
                if tr_oid and tr_oid in excluded:
                    continue
                if (
                    str(tr_tok) == str(symboltoken)
                    and tr_side == side.lower()
                    and tr_qty > 0
                    and (not remarks or not tr_remarks or tr_remarks == remarks)
                ):
                    logging.info(f"[ORDER SAFETY] Duplicate order verified in tradebook! ID={tr_oid} qty={tr_qty}")
                    return tr_oid
    except Exception as exc:
        logging.error(f"[ORDER SAFETY] Error verifying broker state: {exc}")
    return None


def place_order_tradejini(user_id: str, payload: dict) -> dict:
    """
    Central function to place orders with Tradejini.
    Returns structured result: {success, order_id, message, raw, uncertain}
    NEVER retries order placement.
    If the response is unclear, verifies broker state to prevent duplicate trades.
    """
    def _fail(msg: str, raw=None, uncertain: bool = False) -> dict:
        return {"success": False, "order_id": None, "message": msg, "raw": raw, "uncertain": uncertain}

    payload = dict(payload)
    if not payload.get("remarks"):
        payload["remarks"] = _unique_remarks("BOTORD")

    # 1. Dynamic Market Protection (mktProt) for MARKET / STOPMARKET orders
    if str(payload.get("type")).lower() in ("market", "stopmarket"):
        try:
            import data_fetcher
            sym_id = payload.get("symId")
            ltp = data_fetcher.get_ltp(user_id, "NFO", "", sym_id)
            if ltp is not None:
                payload["mktProt"] = 10 if float(ltp) < 100 else 5
                logging.info(f"[ORDER] mktProt={payload['mktProt']} for LTP {ltp}")
            else:
                payload["mktProt"] = 5
                logging.warning(f"[ORDER] LTP unavailable for {sym_id} — using mktProt=5")
        except Exception as e:
            payload["mktProt"] = 5
            logging.error(f"[ORDER] mktProt error: {e}")

    # Single attempt placement
    unclear = False
    last_msg = "Unknown error"
    last_raw = None

    try:
        res = _post_form("/api/oms/place-order", user_id, payload)
        logging.info(f"[ORDER RESPONSE] remarks={payload.get('remarks')} | raw={res}")

        if not isinstance(res, dict):
            last_msg = f"Non-dict response: {res}"
            last_raw = res
            unclear = True
        else:
            status = str(res.get("s", "")).lower()
            broker_msg = res.get("msg") or res.get("message") or res.get("errmsg") or "No message from broker"

            if status == "ok":
                order_id = _extract_order_id(res)
                if order_id:
                    logging.info(f"[ORDER SUCCESS] {payload.get('remarks')} | ID: {order_id}")
                    return {"success": True, "order_id": order_id, "message": broker_msg, "raw": res, "uncertain": False}
                else:
                    last_msg = "Broker returned ok but no order ID"
                    last_raw = res
                    unclear = True
            else:
                last_msg = str(broker_msg)
                last_raw = res
    except Exception as exc:
        last_msg = str(exc)
        last_raw = None
        logging.error(f"[ORDER EXCEPTION] {payload.get('remarks')} | {exc}")
        unclear = True

    # If the outcome was unclear, verify if it actually succeeded on the broker side.
    if unclear:
        existing_order_id = verify_broker_order_placed(
            user_id=user_id,
            symboltoken=payload.get("symId", ""),
            qty=payload.get("qty", 0),
            side=payload.get("side", ""),
            remarks=payload.get("remarks", "")
        )
        if existing_order_id:
            logging.info(f"[ORDER SAFETY] Unclear placement verified as SUCCESS with ID: {existing_order_id}")
            return {"success": True, "order_id": existing_order_id, "message": "Verified from order book", "raw": last_raw, "uncertain": False}

    logging.error(f"[ORDER FATAL] Placement failed for {payload.get('remarks')} | msg={last_msg}")
    return _fail(last_msg, last_raw, uncertain=unclear)


def place_buy_order(user_id: str, symboltoken: str, symbol: str, qty: int, remarks: str | None = None) -> dict:
    """Buyer entry (BUY MARKET). Returns structured result dict from place_order_tradejini."""
    payload = {
        "symId": str(symboltoken),
        "qty": int(qty),
        "side": "buy",
        "type": "market",
        "product": "intraday",
        "validity": "day",
        "remarks": remarks or _unique_remarks("BOTBUY"),
    }
    return place_order_tradejini(user_id, payload)


def place_sell_entry_order(user_id: str, symboltoken: str, symbol: str, qty: int, remarks: str | None = None) -> dict:
    """Seller entry (SELL MARKET). Returns structured result dict from place_order_tradejini."""
    payload = {
        "symId": str(symboltoken),
        "qty": int(qty),
        "side": "sell",
        "type": "market",
        "product": "intraday",
        "validity": "day",
        "remarks": remarks or _unique_remarks("BOTSELL"),
    }
    return place_order_tradejini(user_id, payload)


def place_buy_exit_order(user_id: str, symboltoken: str, symbol: str, qty: int) -> dict:
    """Seller exit (BUY MARKET). Returns structured result dict from place_order_tradejini."""
    payload = {
        "symId": str(symboltoken),
        "qty": int(qty),
        "side": "buy",
        "type": "market",
        "product": "intraday",
        "validity": "day",
        "remarks": _unique_remarks("BOTBEXIT"),
    }
    return place_order_tradejini(user_id, payload)


def place_sl_order(
    user_id: str,
    symboltoken: str,
    symbol: str,
    qty: int,
    trigger_price: float,
    side: str = "sell",
) -> dict:
    """Place a protective stop-loss order (side='sell' for Buyer, side='buy' for Seller)."""
    payload = {
        "symId": str(symboltoken),
        "qty": int(qty),
        "side": str(side).lower(),
        "type": "stopmarket",
        "product": "intraday",
        "trigPrice": round(float(trigger_price), 2),
        "validity": "day",
        "remarks": _unique_remarks("BOTSL"),
    }
    return place_order_tradejini(user_id, payload)


def place_sell_order(user_id: str, symboltoken: str, symbol: str, qty: int) -> dict:
    """Buyer exit (SELL MARKET). Returns structured result dict from place_order_tradejini."""
    payload = {
        "symId": str(symboltoken),
        "qty": int(qty),
        "side": "sell",
        "type": "market",
        "product": "intraday",
        "validity": "day",
        "remarks": _unique_remarks("BOTEXIT"),
    }
    return place_order_tradejini(user_id, payload)


def modify_sl_order_qty(
    user_id: str,
    sl_order_id: str,
    symboltoken: str,
    symbol: str,
    new_qty: int,
    trigger_price: float,
    side: str = "sell",
) -> str | None:
    """
    Adjust an active broker SL order when partial exit reduces open quantity.
    Tries PUT /api/oms/modify-order first; falls back to cancel + re-place SL for `new_qty`.
    Returns the active SL order ID (or "UNKNOWN" if none could be maintained).
    """
    if new_qty <= 0:
        if sl_order_id and sl_order_id != "UNKNOWN":
            cancel_order(user_id, sl_order_id)
        return "UNKNOWN"

    if sl_order_id and sl_order_id != "UNKNOWN":
        mod_payload = {
            "orderId": str(sl_order_id),
            "symId": str(symboltoken),
            "qty": int(new_qty),
            "side": str(side).lower(),
            "type": "stopmarket",
            "product": "intraday",
            "trigPrice": round(float(trigger_price), 2),
            "validity": "day",
        }
        mod_res = _put_form("/api/oms/modify-order", user_id, mod_payload)
        if isinstance(mod_res, dict) and str(mod_res.get("s", "")).lower() == "ok":
            logging.info(f"[SL MODIFY] Modified SL order {sl_order_id} to qty={new_qty}")
            return str(sl_order_id)

        # Fallback: cancel old SL and place a fresh SL for remaining qty
        cancel_order(user_id, sl_order_id)

    sl_res = place_sl_order(user_id, symboltoken, symbol, int(new_qty), trigger_price, side=side)
    if sl_res.get("success") and sl_res.get("order_id"):
        return str(sl_res["order_id"])
    return "UNKNOWN"


def wait_and_get_order_execution(
    user_id: str,
    order_id: str,
    fallback_price: float | None = None,
    timeout_polls: int = 4,
    poll_interval: float = 0.4,
) -> dict:
    """
    Inspect order status and actual fills from /api/oms/orders and /api/oms/trades.
    Handles full fills, partial fills, pending orders, and rejections accurately.
    """
    order_details = None
    order_status = "unknown"
    filled_qty = 0
    pending_qty = 0
    avg_price = None
    trade_ids: list[str] = []

    for attempt in range(max(1, timeout_polls)):
        order_details = get_order_status(user_id, order_id)
        if order_details:
            order_status = str(order_details.get("status", "")).lower()
            try:
                total_qty = int(float(order_details.get("qty") or 0))
            except (TypeError, ValueError):
                total_qty = 0
            try:
                filled_qty = int(float(order_details.get("fillQty") or order_details.get("filledQty") or 0))
            except (TypeError, ValueError):
                filled_qty = 0
            try:
                pending_qty = int(float(order_details.get("pendingQty") or 0))
            except (TypeError, ValueError):
                pending_qty = max(0, total_qty - filled_qty)

            if order_status in ("complete", "completed", "executed") and filled_qty == 0 and total_qty > 0:
                filled_qty = total_qty
                pending_qty = 0

            raw_avg = order_details.get("avgPrice") or order_details.get("fillPrice") or order_details.get("price")
            try:
                if raw_avg is not None and float(raw_avg) > 0:
                    avg_price = float(raw_avg)
            except (TypeError, ValueError):
                pass

            if order_status in ("complete", "completed", "executed", "rejected", "cancelled", "canceled"):
                break

        if attempt < timeout_polls - 1:
            time.sleep(poll_interval)

    # Cross-check /api/oms/trades for exact fill price and trade IDs
    trades_res = get_broker_trades(user_id)
    if trades_res["ok"]:
        matching_fills = [
            t for t in trades_res["trades"]
            if str(t.get("orderId") or t.get("orderid") or "") == str(order_id)
        ]
        if matching_fills:
            tot_val = 0.0
            tot_q = 0
            for t in matching_fills:
                tid = t.get("tradeId") or t.get("fillId") or t.get("id")
                if tid:
                    trade_ids.append(str(tid))
                try:
                    q = int(float(t.get("qty") or t.get("fillQty") or 0))
                    p = float(t.get("price") or t.get("fillPrice") or 0.0)
                    if q > 0 and p > 0:
                        tot_q += q
                        tot_val += q * p
                except (TypeError, ValueError):
                    continue
            if tot_q > 0:
                filled_qty = max(filled_qty, tot_q)
                avg_price = round(tot_val / tot_q, 2)

    if avg_price is None and fallback_price is not None:
        avg_price = float(fallback_price)

    is_complete = order_status in ("complete", "completed", "executed")
    is_rejected = order_status in ("rejected", "cancelled", "canceled")
    is_partial = (filled_qty > 0 and not is_complete and pending_qty > 0)

    return {
        "status": order_status,
        "filled_qty": filled_qty,
        "pending_qty": pending_qty,
        "avg_price": avg_price,
        "trade_ids": trade_ids,
        "order": order_details,
        "is_filled": is_complete or filled_qty > 0,
        "is_complete": is_complete,
        "is_partial": is_partial,
        "is_rejected": is_rejected and filled_qty == 0,
    }



def cancel_order(user_id: str, order_id: str) -> bool:
    for attempt in range(1, 4):
        res = _delete("/api/oms/cancel-order", user_id, {"orderId": str(order_id)})
        if isinstance(res, dict) and str(res.get("s", "")).lower() == "ok":
            logging.info(f"[CANCEL] Order {order_id} cancelled (attempt {attempt})")
            return True
        logging.warning(f"[CANCEL] Attempt {attempt} failed | Response: {res}")
        time.sleep(0.5)

    logging.error(f"[CANCEL] Failed after 3 attempts for order {order_id}")
    return False


def is_sl_order_active(user_id: str, order_id: str) -> bool:
    """
    Return True if the SL order is still open or pending in the order list.
    """
    try:
        res = _get("/api/oms/orders", user_id)
        orders = _extract_rows(res)

        for order in orders:
            current_order_id = order.get("orderId") or order.get("orderid")
            if str(current_order_id) != str(order_id):
                continue

            status = str(order.get("status", "")).lower()
            active = status in {"open", "pending", "trigger pending", "open pending"}
            logging.info(f"[SL CHECK] Order {order_id} | status: {status} | active: {active}")
            return active
    except Exception as exc:
        logging.error(f"[SL CHECK] Exception: {exc}")

    return False


def get_order_status(user_id: str, order_id: str) -> dict | None:
    """
    Fetch the full order details for a given order_id.
    """
    try:
        res = _get("/api/oms/orders", user_id)
        orders = _extract_rows(res)

        for order in orders:
            current_order_id = order.get("orderId") or order.get("orderid")
            if str(current_order_id) == str(order_id):
                return order
    except Exception as exc:
        logging.error(f"[ORDER FETCH] Exception: {exc}")

    return None

def find_manual_exit_order(user_id: str, symbol: str, entry_order_id: str, bot_exit_order_ids: list[str]) -> dict | None:
    """
    Search the broker's order book for any completed SELL order for the given symbol
    that was placed after the entry_order_id and is not one of the bot's own exit order IDs.
    """
    try:
        res = _get("/api/oms/orders", user_id)
        orders = _extract_rows(res)
        if not orders:
            return None

        # Filter orders
        for order in orders:
            ord_sym = order.get("symbol") or order.get("symbolName") or order.get("symName")
            if not ord_sym or ord_sym != symbol:
                continue
            
            side = str(order.get("side") or order.get("transactionType") or "").lower()
            if side != "sell":
                continue
            
            status = str(order.get("status") or "").lower()
            if status not in ["complete", "completed", "executed"]:
                continue
            
            ord_id = str(order.get("orderId") or order.get("orderid") or "")
            if ord_id in bot_exit_order_ids:
                continue
                
            entry_id = str(entry_order_id)
            if entry_id and ord_id <= entry_id:
                continue
                
            return order
    except Exception as exc:
        logging.error(f"[MANUAL EXIT CHECK] Error: {exc}")
    return None
