"""
main.py  –  Multi-user bot orchestrator (Tradejini / CubePlus)

Each call to start_bot() launches an independent daemon thread for that user.
The bot fetches the user's Tradejini access_token from session_manager and
passes it into every data_fetcher / order_manager call via a lightweight
'broker_ctx' dict — no global credentials anywhere.
"""

import os
import time
import uuid
import logging
import datetime
import threading
from collections import deque
import pytz
import config
import data_fetcher
import strategy_one
import strategy_two
import order_manager
from session_manager import (
    get_user_session,
    has_session,
    set_setup,
    get_setup,
    clear_setup,
    get_user_trading_mode,
    normalize_trading_mode,
)
from error_logger import log_error
import broker_sync

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(message)s')

# ── Shared state ─────────────────────────────────────────────
running_bots: dict = {}   # user_id -> {"thread": Thread, "config": dict}
bot_lock = threading.Lock()
user_logs: dict = {}       # user_id -> [str, ...]
system_logs: deque = deque(maxlen=2000)
_system_log_lock = threading.Lock()
_system_log_cond = threading.Condition(_system_log_lock)
_system_log_seq = 0



# ── Logging helpers ──────────────────────────────────────────

def safe_log(message: str) -> str:
    blocked = ["password", "api_key", "totp", "access_token", "trading_pin", "secret_key"]
    for word in blocked:
        if word in message.lower():
            return "[SENSITIVE DATA HIDDEN]"
    return message


def _infer_log_metadata(
    message: str,
    level: str | None = None,
    category: str | None = None,
    strategy: str | None = None,
) -> tuple[str, str, str]:
    up = str(message or "").upper()
    inferred_strategy = strategy or ""
    if not inferred_strategy:
        if "[STRATEGY_2]" in up or "[STRATEGY 2]" in up or "[STRATEGY TWO]" in up or "STRATEGY_TWO" in up:
            inferred_strategy = "strategy_two"
        elif "[STRATEGY_3]" in up or "[STRATEGY 3]" in up or "[STRATEGY THREE]" in up or "STRATEGY_THREE" in up:
            inferred_strategy = "strategy_three"
        elif "[STRATEGY 1]" in up or "STRATEGY_ONE" in up:
            inferred_strategy = "strategy_one"

    inferred_cat = category or ""
    if not inferred_cat:
        if "PENDING" in up or "ORDER_PENDING" in up or "RECONCIL" in up:
            inferred_cat = "PENDING_ORDERS"
        elif "SUPABASE" in up or "DATABASE" in up or "BROKER_TRADES" in up:
            inferred_cat = "DATABASE"
        elif (
            "ORDER SUBMITTED" in up
            or "BROKER ACKNOWLEDGED" in up
            or "OPTION" in up
            or "BROKER" in up
            or "TRADEJINI" in up
        ):
            inferred_cat = "BROKER_ORDERS"
        elif (
            "ENTRY" in up
            or "EXIT" in up
            or "SL HIT" in up
            or "TARGET HIT" in up
            or "TRADE CLOSED" in up
            or "EXECUTED" in up
        ):
            inferred_cat = "ENTRY_EXIT"
        elif inferred_strategy == "strategy_two":
            inferred_cat = "STRATEGY_2"
        elif inferred_strategy == "strategy_three":
            inferred_cat = "STRATEGY_3"
        else:
            inferred_cat = "SYSTEM"

    inferred_lvl = level or ""
    if not inferred_lvl:
        if "[ERROR]" in up or "❌" in message or "🚨" in message or "FAILED" in up or "EXCEPTION" in up:
            inferred_lvl = "ERROR"
        elif "[WARNING]" in up or "⚠️" in message or "STALE" in up or "EXPIRED" in up or "TIMEOUT" in up:
            inferred_lvl = "WARNING"
        elif "REJECTED" in up or "IGNORED" in up:
            inferred_lvl = "REJECTED"
        elif "ACCEPTED" in up or "DETECTED" in up or "CONFIRMED" in up:
            inferred_lvl = "ACCEPTED"
        elif "✅" in message or "SUCCESS" in up or "EXECUTED" in up or "CLOSED" in up:
            inferred_lvl = "SUCCESS"
        else:
            inferred_lvl = "INFO"

    return inferred_lvl, inferred_cat, inferred_strategy


def add_system_log(
    message: str,
    user_id: str | None = None,
    level: str | None = None,
    category: str | None = None,
    strategy: str | None = None,
    event_dt=None,
) -> dict | None:
    global _system_log_seq
    sanitized = safe_log(str(message or ""))
    if sanitized != "[SENSITIVE DATA HIDDEN]":
        sanitized = config.ensure_ist_timestamp(sanitized, event_dt=event_dt)
    lvl, cat, strat = _infer_log_metadata(sanitized, level=level, category=category, strategy=strategy)
    ts_str = config.format_ist_timestamp(event_dt)
    with _system_log_cond:
        _system_log_seq += 1
        entry = {
            "id": _system_log_seq,
            "timestamp": ts_str,
            "epoch": time.time(),
            "level": lvl,
            "category": cat,
            "user_id": user_id or "SYSTEM",
            "strategy": strat,
            "message": sanitized,
        }
        system_logs.append(entry)
        _system_log_cond.notify_all()
    return entry


def get_system_logs(
    after_id: int = 0,
    limit: int = 300,
    category: str | None = None,
    level: str | None = None,
    user_id: str | None = None,
    search: str | None = None,
) -> tuple[list[dict], int]:
    cat_f = str(category or "").strip().upper()
    lvl_f = str(level or "").strip().upper()
    uid_f = str(user_id or "").strip().upper()
    q_f = str(search or "").strip().lower()
    with _system_log_lock:
        snapshot = list(system_logs)
        latest_id = _system_log_seq

    filtered: list[dict] = []
    for item in snapshot:
        if item["id"] <= after_id:
            continue
        if cat_f and cat_f != "ALL" and item["category"] != cat_f:
            continue
        if lvl_f and lvl_f != "ALL" and item["level"] != lvl_f:
            continue
        if uid_f and item["user_id"].upper() != uid_f:
            continue
        if q_f:
            hay = f"{item['timestamp']} {item['level']} {item['category']} {item['user_id']} {item['strategy']} {item['message']}".lower()
            if q_f not in hay:
                continue
        filtered.append(item)

    if limit > 0 and len(filtered) > limit:
        filtered = filtered[-limit:]
    return filtered, latest_id


def wait_for_log_event(last_id: int, timeout: float = 15.0) -> int:
    with _system_log_cond:
        if _system_log_seq <= last_id:
            _system_log_cond.wait(timeout=timeout)
        return _system_log_seq


def add_log(
    user_id: str,
    message: str,
    event_dt=None,
    level: str | None = None,
    category: str | None = None,
    strategy: str | None = None,
    mirror_to_system: bool = True,
) -> None:
    if not user_id:
        return
    # Sanitise before storing — never persist sensitive data in user_logs
    message = safe_log(message)
    if message != "[SENSITIVE DATA HIDDEN]":
        message = config.ensure_ist_timestamp(message, event_dt=event_dt)
    if user_id not in user_logs:
        user_logs[user_id] = []
    if len(user_logs[user_id]) > 200:
        user_logs[user_id].pop(0)
    user_logs[user_id].append(message)
    if mirror_to_system:
        add_system_log(
            message=message,
            user_id=user_id,
            level=level,
            category=category,
            strategy=strategy,
            event_dt=event_dt,
        )
    try:
        print(f"[LOG][{user_id}] {message}")
    except UnicodeEncodeError:
        print(f"[LOG][{user_id}] {message.encode('ascii', 'ignore').decode('ascii')}")


# ── Trade persistence helpers ────────────────────────────────

def store_strategy_trade(
    user_id: str,
    symbol: str,
    qty: int,
    entry_price: float,
    sl: float,
    target: float,
    side: str = "BUY",
    strategy_name: str | None = None,
    trading_mode: str = "BUYER",
    option_type: str | None = None,
    exchange: str = "NFO",
    index_name: str | None = None,
) -> str | None:
    """
    Insert a strategy signal into Supabase.
    Returns the generated strategy_trade_id or None on failure.
    """
    try:
        from supabase_client import supabase, safe_write_row
        payload = {
            "user_id": user_id,
            "symbol": symbol,
            "side": str(side).upper(),
            "qty": int(qty),
            "entry_price": round(float(entry_price), 2),
            "sl": round(float(sl), 2),
            "target": round(float(target), 2),
            "strategy_name": strategy_name,
            "trading_mode": normalize_trading_mode(trading_mode),
            "option_type": option_type,
            "exchange": exchange,
            "index_name": index_name,
        }
        res = safe_write_row(
            "strategy_trades",
            lambda p: supabase.table("strategy_trades").insert(p).execute(),
            payload,
        )
        logging.info(f"[STRATEGY STORED] user={user_id} sym={symbol} mode={trading_mode}")
        if res and res.data and len(res.data) > 0:
            return res.data[0]["id"]
    except Exception as exc:
        logging.error(f"[STRATEGY STORE FAIL] user={user_id}: {exc}")
        log_error(user_id, "STRATEGY_STORE_FAILED", str(exc), severity="ERROR")
    return None


def store_broker_trade(
    user_id: str,
    strategy_trade_id: str | None,
    symbol: str,
    qty: int,
    executed_price: float,
    sl: float,
    target: float,
    broker_order_id: str,
    side: str = "BUY",
    sym_id: str | None = None,
    exchange: str = "NFO",
    option_type: str | None = None,
    index_name: str | None = None,
    strategy_name: str | None = None,
    trading_mode: str = "BUYER",
    executed_entry_qty: int | None = None,
    sl_order_id: str | None = None,
    broker_trade_id: str | None = None,
    broker_trade_ids: list[str] | None = None,
    signal_direction: str | None = None,
    expiry: str | None = None,
    lots: int | None = None,
    lot_size_used: int | None = None,
    index_entry_price: float | None = None,
    index_sl: float | None = None,
    index_target: float | None = None,
    risk_reward_ratio: str | None = None,
    sl_protection_mode: str = "INDEX_ONLY",
    protective_option_sl: float | None = None,
    bot_trade_uuid: str | None = None,
    baseline_net_qty: int | None = None,
) -> str | None:
    """
    Idempotently insert a confirmed (broker-acknowledged and executed) trade into Supabase.
    Never creates duplicate records for the same (user_id, broker_order_id).
    Returns the broker_trades row ID.
    """
    try:
        from supabase_client import supabase, supabase_retry, safe_write_row
        # Idempotency check
        existing = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("id, executed_entry_qty, entry_filled_qty, executed_exit_qty, exit_filled_qty, broker_trade_ids")
            .eq("user_id", user_id)
            .eq("broker_order_id", str(broker_order_id))
            .limit(1)
            .execute()
        )
        if existing and existing.data:
            ex_row = existing.data[0]
            ex_id = ex_row["id"]
            prev_entry_q = int(ex_row.get("entry_filled_qty") or ex_row.get("executed_entry_qty") or 0)
            new_entry_q = int(executed_entry_qty if executed_entry_qty is not None else qty)
            if new_entry_q > prev_entry_q:
                prev_exit_q = int(ex_row.get("exit_filled_qty") or ex_row.get("executed_exit_qty") or 0)
                new_rem_q = max(0, new_entry_q - prev_exit_q)
                merged_tids = list(ex_row.get("broker_trade_ids") or [])
                for tid in (broker_trade_ids or []):
                    if str(tid) not in merged_tids:
                        merged_tids.append(str(tid))
                upd_payload = {
                    "executed_entry_qty": new_entry_q,
                    "entry_filled_qty": new_entry_q,
                    "remaining_qty": new_rem_q,
                    "remaining_bot_qty": new_rem_q,
                    "executed_price": round(float(executed_price), 2),
                    "broker_trade_ids": merged_tids,
                    "last_synced_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
                if broker_trade_id:
                    upd_payload["broker_trade_id"] = broker_trade_id
                safe_write_row(
                    "broker_trades",
                    lambda p: supabase.table("broker_trades").update(p).eq("id", ex_id).execute(),
                    upd_payload,
                )
                logging.info(f"[BROKER TRADE CUMULATIVE UPDATE] order={broker_order_id} user={user_id} {prev_entry_q}->{new_entry_q}")
            else:
                logging.info(f"[BROKER TRADE IDEMPOTENT] Already stored order={broker_order_id} for user={user_id}")
            return ex_id

        mode_norm = normalize_trading_mode(trading_mode)
        entry_side_norm = str(side).upper()
        exit_side_norm = "BUY" if entry_side_norm == "SELL" else "SELL"
        exec_qty = int(executed_entry_qty if executed_entry_qty is not None else qty)
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        trade_uuid = str(bot_trade_uuid or uuid.uuid4())

        payload = {
            "user_id": user_id,
            "bot_trade_uuid": trade_uuid,
            "strategy_trade_id": strategy_trade_id,
            "symbol": symbol,
            "sym_id": sym_id,
            "exchange": exchange,
            "option_type": option_type,
            "index_name": index_name,
            "strategy_name": strategy_name,
            "trading_mode": mode_norm,
            "side": entry_side_norm,
            "entry_side": entry_side_norm,
            "entry_order_side": entry_side_norm,
            "exit_side": exit_side_norm,
            "exit_order_side": exit_side_norm,
            "qty": int(qty),
            "entry_requested_qty": int(qty),
            "executed_entry_qty": exec_qty,
            "entry_filled_qty": exec_qty,
            "executed_exit_qty": 0,
            "exit_filled_qty": 0,
            "remaining_qty": exec_qty,
            "remaining_bot_qty": exec_qty,
            "executed_price": round(float(executed_price), 2),
            "sl": round(float(sl), 2),
            "target": round(float(target), 2),
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "status": "OPEN",
            "baseline_net_qty": int(baseline_net_qty) if baseline_net_qty is not None else None,
            "reconciliation_status": "VERIFIED",
            "signal_direction": str(signal_direction).upper() if signal_direction else None,
            "expiry": expiry,
            "lots": int(lots) if lots is not None else None,
            "lot_size_used": int(lot_size_used) if lot_size_used is not None else None,
            "index_entry_price": round(float(index_entry_price), 2) if index_entry_price is not None else None,
            "index_sl": round(float(index_sl), 2) if index_sl is not None else None,
            "index_target": round(float(index_target), 2) if index_target is not None else None,
            "risk_reward_ratio": risk_reward_ratio,
            "sl_protection_mode": normalize_sl_protection_mode(sl_protection_mode),
            "protective_option_sl": round(float(protective_option_sl), 2) if protective_option_sl is not None else None,
            "broker_order_id": str(broker_order_id),
            "entry_order_id": str(broker_order_id),
            "broker_trade_id": broker_trade_id,
            "broker_trade_ids": broker_trade_ids or [],
            "exit_order_ids": [],
            "exit_order_records": [],
            "sl_order_id": sl_order_id,
            "entry_timestamp": now_iso,
            "entry_order_timestamp": now_iso,
            "last_synced_at": now_iso,
        }
        res = safe_write_row(
            "broker_trades",
            lambda p: supabase.table("broker_trades").insert(p).execute(),
            payload,
        )
        logging.info(f"[BROKER TRADE STORED] user={user_id} sym={symbol} side={entry_side_norm} order={broker_order_id}")
        if res and res.data:
            return res.data[0]["id"]
    except Exception as exc:
        logging.error(f"[BROKER TRADE STORE FAIL] user={user_id}: {exc}")
        log_error(user_id, "BROKER_TRADE_STORE_FAILED", str(exc), severity="ERROR")
    return None


def record_bot_exit_order_on_trade(
    user_id: str,
    trade_id: str | None,
    broker_order_id: str | None,
    exit_order_id: str,
) -> None:
    """Persist a bot-submitted exit order ID onto its exact broker_trades row."""
    if not exit_order_id:
        return
    try:
        from supabase_client import supabase, supabase_retry, safe_write_row
        q = supabase.table("broker_trades").select("id, exit_order_ids").eq("user_id", user_id)
        if trade_id:
            q = q.eq("id", trade_id)
        elif broker_order_id:
            q = q.eq("broker_order_id", str(broker_order_id))
        else:
            return
        res = supabase_retry(lambda: q.limit(1).execute())
        if not res or not res.data:
            return
        row = res.data[0]
        existing = [str(x) for x in (row.get("exit_order_ids") or [])]
        if str(exit_order_id) not in existing:
            existing.append(str(exit_order_id))
        safe_write_row(
            "broker_trades",
            lambda p, rid=row["id"]: supabase.table("broker_trades").update(p).eq("id", rid).eq("user_id", user_id).execute(),
            {"exit_order_id": str(exit_order_id), "exit_order_ids": existing},
        )
    except Exception as exc:
        logging.warning(f"[BOT EXIT ORDER RECORD FAIL] user={user_id}: {exc}")


def update_broker_trade_sl_order(user_id: str, trade_id: str | None, broker_order_id: str, sl_order_id: str) -> None:
    try:
        from supabase_client import supabase, safe_write_row
        if trade_id:
            safe_write_row(
                "broker_trades",
                lambda p: supabase.table("broker_trades").update(p).eq("id", trade_id).eq("user_id", user_id).execute(),
                {"sl_order_id": str(sl_order_id)},
            )
        else:
            safe_write_row(
                "broker_trades",
                lambda p: supabase.table("broker_trades").update(p).eq("broker_order_id", str(broker_order_id)).eq("user_id", user_id).execute(),
                {"sl_order_id": str(sl_order_id)},
            )
    except Exception as exc:
        logging.warning(f"[BROKER TRADE SL UPDATE FAIL] user={user_id}: {exc}")


def close_broker_trade(
    user_id: str,
    exit_price: float,
    reason: str = "CLOSED",
    trade_id: str | None = None,
    broker_order_id: str | None = None,
    executed_exit_qty: int | None = None,
    exit_order_id: str | None = None,
    broker_trade_ids: list[str] | None = None,
    entry_price: float | None = None,
    trading_mode: str = "BUYER",
    entry_side: str = "BUY",
) -> None:
    """
    Mark a specific trade CLOSED in Supabase with actual executed exit price, P&L, and timestamp.
    """
    try:
        from supabase_client import supabase, supabase_retry, safe_write_row
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        # Fetch existing row so we preserve any already-closed partial exit totals
        q = supabase.table("broker_trades").select("*").eq("user_id", user_id)
        if trade_id:
            q = q.eq("id", trade_id)
        elif broker_order_id:
            q = q.eq("broker_order_id", str(broker_order_id))
        else:
            q = q.eq("status", "OPEN")
        existing_res = supabase_retry(lambda: q.execute())
        rows = existing_res.data or []
        if not rows:
            logging.warning(f"[BROKER TRADE CLOSE] No matching open row for user={user_id}")
            return

        for row in rows:
            row_id = row["id"]
            row_entry_price = float(entry_price if entry_price is not None else (row.get("executed_price") or 0.0))
            row_mode = normalize_trading_mode(row.get("trading_mode") or trading_mode)
            row_side = str(row.get("entry_order_side") or row.get("entry_side") or row.get("side") or entry_side).upper()
            row_entry_qty = int(row.get("entry_filled_qty") if row.get("entry_filled_qty") is not None else (row.get("executed_entry_qty") or row.get("qty") or 0))
            prev_exit_qty = int(row.get("exit_filled_qty") if row.get("exit_filled_qty") is not None else (row.get("executed_exit_qty") or 0))

            existing_exit_ids = list(row.get("exit_order_ids") or [])
            if exit_order_id and str(exit_order_id) not in existing_exit_ids:
                existing_exit_ids.append(str(exit_order_id))

            existing_records = list(row.get("exit_order_records") or [])
            already_recorded = bool(
                exit_order_id
                and any(str(r.get("order_id")) == str(exit_order_id) for r in existing_records if isinstance(r, dict))
            )

            if already_recorded:
                total_exit_qty = prev_exit_qty
                delta_qty = 0
            elif executed_exit_qty is None:
                total_exit_qty = row_entry_qty
                delta_qty = max(0, total_exit_qty - prev_exit_qty)
            else:
                total_exit_qty = min(row_entry_qty, prev_exit_qty + int(executed_exit_qty))
                delta_qty = max(0, total_exit_qty - prev_exit_qty)

            remaining_qty = max(0, row_entry_qty - total_exit_qty)
            is_fully_closed = (remaining_qty == 0)

            prev_realized = float(row.get("realized_pnl") or 0.0)
            is_seller = (row_mode == "SELLER") or (row_side == "SELL")
            if already_recorded:
                realized_pnl = prev_realized
            elif executed_exit_qty is not None and prev_exit_qty > 0:
                delta_pnl = ((row_entry_price - float(exit_price)) if is_seller else (float(exit_price) - row_entry_price)) * delta_qty
                realized_pnl = round(prev_realized + delta_pnl, 2)
            else:
                realized_pnl = round(
                    ((row_entry_price - float(exit_price)) if is_seller else (float(exit_price) - row_entry_price)) * total_exit_qty,
                    2,
                )

            if exit_order_id and not already_recorded and delta_qty > 0:
                rec = {
                    "order_id": str(exit_order_id),
                    "side": "BUY" if is_seller else "SELL",
                    "filled_qty": int(delta_qty),
                    "avg_price": round(float(exit_price), 2),
                    "timestamp": now_iso,
                    "reason": reason,
                }
                existing_records.append(rec)

            # Compute weighted-average exit price across recorded exit fills when available
            rec_qty_sum = sum(int(r.get("filled_qty") or 0) for r in existing_records if isinstance(r, dict))
            rec_val_sum = sum(
                int(r.get("filled_qty") or 0) * float(r.get("avg_price") or 0.0)
                for r in existing_records
                if isinstance(r, dict) and r.get("avg_price") is not None
            )
            effective_exit_price = round(rec_val_sum / rec_qty_sum, 2) if rec_qty_sum > 0 else round(float(exit_price), 2)

            existing_tids = list(row.get("broker_trade_ids") or [])
            for tid in (broker_trade_ids or []):
                if str(tid) not in existing_tids:
                    existing_tids.append(str(tid))

            update_payload = {
                "exit_price": effective_exit_price,
                "status": "CLOSED" if is_fully_closed else "OPEN",
                "reconciliation_status": "CLOSED" if is_fully_closed else "VERIFIED",
                "executed_exit_qty": total_exit_qty,
                "exit_filled_qty": total_exit_qty,
                "remaining_qty": remaining_qty,
                "remaining_bot_qty": remaining_qty,
                "realized_pnl": realized_pnl,
                "last_synced_at": now_iso,
                "exit_order_id": str(exit_order_id) if exit_order_id else row.get("exit_order_id"),
                "exit_order_ids": existing_exit_ids,
                "exit_order_records": existing_records,
                "broker_trade_ids": existing_tids,
            }
            if is_fully_closed:
                update_payload["exit_reason"] = reason
                update_payload["unrealized_pnl"] = 0.0
                update_payload["closed_at"] = now_iso
            if existing_tids:
                update_payload["broker_trade_id"] = existing_tids[-1]

            safe_write_row(
                "broker_trades",
                lambda p, rid=row_id: supabase.table("broker_trades").update(p).eq("id", rid).eq("user_id", user_id).execute(),
                update_payload,
            )

            # Sync in-memory active_trade remaining qty if partial exit occurred, or record closure timestamp
            if not is_fully_closed:
                with bot_lock:
                    bot_entry = running_bots.get(user_id)
                    mem_active = bot_entry.get("active_trade") if bot_entry else None
                    if mem_active and str(mem_active.get("db_trade_id") or "") == str(row_id):
                        mem_active["trade_qty"] = remaining_qty
                        mem_active["remaining_bot_qty"] = remaining_qty
                        mem_active["exit_in_progress"] = False
            else:
                with bot_lock:
                    bot_entry = running_bots.get(user_id)
                    if bot_entry is not None:
                        bot_entry["last_trade_closed_at"] = time.time()

        logging.info(
            f"[BROKER TRADE {'CLOSED' if is_fully_closed else 'PARTIAL EXIT'}] user={user_id} "
            f"exit={exit_price} reason={reason} rem={remaining_qty}"
        )
    except Exception as exc:
        logging.error(f"[BROKER TRADE CLOSE FAIL] user={user_id}: {exc}")
        log_error(user_id, "BROKER_TRADE_CLOSE_FAILED", str(exc), severity="ERROR")


# ── Public API ───────────────────────────────────────────────

def start_bot(user_id: str, user_config: dict, recovered_active_trade: dict | None = None) -> bool:
    """
    Launch an independent bot thread for user_id.
    Returns False if a bot is already running for that user.
    """
    print(f"[START] Bot triggered for user: {user_id}")
    # Ensure Central Market Data Engine and Broker Sync Engine are running
    data_fetcher.start_market_data_engine()
    broker_sync.start_broker_sync_engine()

    with bot_lock:
        if user_id in running_bots:
            print(f"[BLOCKED] Bot already running for {user_id}")
            return False

        if recovered_active_trade is None:
            user_logs[user_id] = []
        elif user_id not in user_logs:
            user_logs[user_id] = []

        user_config["is_running"] = True
        user_config["stop_requested"] = False
        user_config["trading_mode"] = normalize_trading_mode(
            user_config.get("trading_mode") or get_user_trading_mode(user_id)
        )
        if recovered_active_trade is not None:
            user_config["recovered_active_trade"] = recovered_active_trade

        thread = threading.Thread(
            target=_run_bot_wrapper, args=(user_config,), daemon=True, name=f"bot-{user_id}"
        )
        thread.start()

        running_bots[user_id] = {
            "thread": thread,
            "config": user_config,
            "active_trade": recovered_active_trade,
        }
    return True


# ── Internal bot runner ──────────────────────────────────────

def _run_bot_wrapper(user_config: dict) -> None:
    """Top-level wrapper: ensures cleanup even on crash."""
    try:
        _run_bot_logic(user_config)
    except Exception as e:
        logging.error(f"[BOT] Execution crashed: {e}")
    finally:
        user_id = user_config.get("user_id")
        with bot_lock:
            running_bots.pop(user_id, None)
        try:
            from supabase_client import supabase, supabase_retry
            supabase_retry(
                lambda: supabase.table("users").update({"bot_running": False}).eq("user_id", user_id).execute()
            )
            import session_manager
            session_manager.update_cached_user_status(user_id, bot_running=False)
        except Exception as db_e:
            logging.error(f"[BOT] DB update failed on exit: {db_e}")
        print(f"[BOT] Thread exited for user: {user_id}")


def parse_risk_reward_ratio(val: str | None) -> tuple[str, float]:
    """Normalize risk-reward selection ('1:1', '1:2', '1:3') -> (label, multiplier)."""
    raw = str(val or "1:2").strip()
    if raw == "1:1":
        return "1:1", 1.0
    if raw == "1:3":
        return "1:3", 3.0
    return "1:2", 2.0


def normalize_sl_protection_mode(val: str | None) -> str:
    """Normalize SL protection mode ('INDEX_ONLY' or 'OPTION_SL_PROTECTION'). Default INDEX_ONLY."""
    raw = str(val or "INDEX_ONLY").strip().upper()
    if raw in ("OPTION_SL_PROTECTION", "OPTION_SL", "OPTION"):
        return "OPTION_SL_PROTECTION"
    return "INDEX_ONLY"


def normalize_strategy_selection(val: str | None) -> str:
    """Normalize client strategy mode ('strategy_one', 'strategy_two', 'strategy_three', 'strategy_two_and_three')."""
    raw = str(val or "strategy_two").strip().lower()
    if raw in ("strategy_two_and_three", "strategy_2_and_3", "both", "s2_s3"):
        return "strategy_two_and_three"
    if raw in ("strategy_three", "strategy_3", "s3"):
        return "strategy_three"
    if raw in ("strategy_one", "strategy_1", "s1"):
        return "strategy_one"
    return "strategy_two"


def get_enabled_strategies(selected_strategy: str | None) -> list[str]:
    norm = normalize_strategy_selection(selected_strategy)
    if norm == "strategy_two_and_three":
        return ["strategy_two", "strategy_three"]
    if norm == "strategy_three":
        return ["strategy_three"]
    if norm == "strategy_one":
        return ["strategy_one"]
    return ["strategy_two"]


_entry_perm_lock = threading.Lock()
_inflight_entry_users: set[str] = set()


def acquire_client_entry_permission(
    user_id: str,
    strategy_name: str,
    selected_strategy: str | None = None,
) -> tuple[bool, str | None]:
    """
    Simple one-open-trade check per client across Strategy 2 and Strategy 3:
      1. Verify strategy is enabled by client configuration.
      2. Verify daily 5-trade limit has not been reached.
      3. Verify no OPEN trade exists in `broker_trades` (including partial fills).
      4. Prevent simultaneous in-flight entries for the same client.
    """
    if selected_strategy is not None:
        enabled = get_enabled_strategies(selected_strategy)
        if strategy_name not in enabled:
            return False, f"Strategy {strategy_name} disabled by client configuration ({selected_strategy})"

    with _entry_perm_lock:
        if user_id in _inflight_entry_users:
            return False, f"Entry already in progress for client {user_id}"
        _inflight_entry_users.add(user_id)

    try:
        if get_trades_count_today(user_id) >= config.MAX_TRADES_PER_DAY:
            with _entry_perm_lock:
                _inflight_entry_users.discard(user_id)
            return False, f"Max daily trades ({config.MAX_TRADES_PER_DAY}) reached"

        import broker_sync
        if not broker_sync.is_startup_recovery_ready():
            with _entry_perm_lock:
                _inflight_entry_users.discard(user_id)
            return False, "Startup recovery is still in progress or database is unavailable. New entries are temporarily blocked."

        import pending_orders
        pending_row = pending_orders.get_unresolved_pending_order(user_id, raise_on_db_error=True)
        if pending_row is not None:
            with _entry_perm_lock:
                _inflight_entry_users.discard(user_id)
            return (
                False,
                f"Previous order is still being verified with the broker ({pending_row.get('order_status')}, order_id={pending_row.get('order_id') or 'pending'}). New entries are temporarily blocked for your account.",
            )

        from supabase_client import supabase, supabase_retry
        open_res = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("id, strategy_name, status, remaining_bot_qty, remaining_qty, entry_filled_qty, executed_entry_qty, qty")
            .eq("user_id", user_id)
            .eq("status", "OPEN")
            .execute()
        )
        open_rows = (open_res.data or []) if open_res else []
        for r in open_rows:
            rem = broker_sync._safe_int(
                r.get("remaining_bot_qty") if r.get("remaining_bot_qty") is not None else r.get("remaining_qty"),
                broker_sync._safe_int(r.get("entry_filled_qty") or r.get("executed_entry_qty") or r.get("qty"), 0),
            )
            if rem > 0 or str(r.get("status") or "").upper() == "OPEN":
                existing_strat = r.get("strategy_name") or "existing trade"
                with _entry_perm_lock:
                    _inflight_entry_users.discard(user_id)
                return False, f"Client {user_id} already has an OPEN trade ({existing_strat}, rem_qty={rem})"

        return True, None
    except Exception as exc:
        with _entry_perm_lock:
            _inflight_entry_users.discard(user_id)
        return False, f"Entry permission check failed: {exc}"


def release_client_entry_permission(user_id: str) -> None:
    """Release the in-flight entry guard once entry completes or fails."""
    with _entry_perm_lock:
        _inflight_entry_users.discard(user_id)


INDEX_SL_BUFFER_POINTS = 1.0


def calculate_index_sl_and_target(
    user_strategy: str,
    setup: dict,
    entry_price: float,
    risk_reward_ratio: str = "1:2",
    signal_direction: str = "PE",
) -> tuple[float, float, float, float]:
    """
    Calculate index-based SL and target using existing strategy candle SL rules
    and the user's selected risk-reward ratio (1:1, 1:2, 1:3).
    Adds a 1-point index buffer to SL (farther from entry) while keeping target unchanged.
    Returns (index_sl, index_target, sl_points, target_distance).
    """
    candle_range = float(setup["high"] - setup["low"])
    if user_strategy == "strategy_two":
        if setup.get("sl_high") is not None:
            sl_candle_range = max(0.0, float(setup["sl_high"]) - float(setup["low"]))
        else:
            sl_candle_range = float(setup.get("candle_size", candle_range))
        sl_points = min(sl_candle_range, 20.0)
    else:
        sl_points = min(candle_range, 20.0)

    _, rr_mult = parse_risk_reward_ratio(risk_reward_ratio)
    sig_up = str(signal_direction or "PE").upper()
    if sig_up == "CE":
        base_sl = round(entry_price - sl_points, 2)
        risk = abs(entry_price - base_sl)
        target_distance = round(risk * rr_mult, 2)
        index_target = round(entry_price + target_distance, 2)
        index_sl = round(base_sl - INDEX_SL_BUFFER_POINTS, 2)
    else:
        base_sl = round(entry_price + sl_points, 2)
        risk = abs(entry_price - base_sl)
        target_distance = round(risk * rr_mult, 2)
        index_target = round(entry_price - target_distance, 2)
        index_sl = round(base_sl + INDEX_SL_BUFFER_POINTS, 2)
    return index_sl, index_target, sl_points, target_distance


def calculate_protective_option_sl(
    trading_mode: str,
    entry_fill_price: float,
    setup: dict | None = None,
    fallback_candle_range: float | None = None,
) -> tuple[float, float]:
    """
    Calculate Option Protective SL using the existing strategy's capped SL points:
      SL Points = min(Previous Strategy Candle High - Previous Strategy Candle Low, 20)
    Returns (protective_option_sl, sl_points).
    """
    mode = normalize_trading_mode(trading_mode)
    if setup and "high" in setup and "low" in setup:
        if setup.get("sl_high") is not None:
            candle_range = max(0.0, float(setup["sl_high"]) - float(setup["low"]))
        else:
            candle_range = float(setup.get("candle_size", float(setup["high"]) - float(setup["low"])))
    else:
        candle_range = float(fallback_candle_range if fallback_candle_range is not None else 20.0)
    sl_points = round(min(max(0.0, candle_range), 20.0), 2)

    if mode == "SELLER":
        protective_sl = round(float(entry_fill_price) + sl_points, 2)
    else:
        protective_sl = round(max(0.05, float(entry_fill_price) - sl_points), 2)
    return protective_sl, sl_points


def resolve_option_for_mode(
    user_id: str,
    signal: dict,
    index_name: str,
    trading_mode: str,
    min_premium: float | None = None,
    max_premium: float | None = None,
) -> tuple[str | None, str | None, float | None, str, str, str | None]:
    """
    Resolve the option contract based on trading_mode (BUYER vs SELLER) and select
    the highest-premium contract strictly within [min_premium, max_premium] (default ₹180–₹250)
    using live option prices.

    Buyer Mode:
      - Bullish ('CE') -> BUY CE (₹180–₹250)
      - Bearish ('PE') -> BUY PE (₹180–₹250)
    Seller Mode:
      - Bullish ('CE') -> SELL PE (₹180–₹250)
      - Bearish ('PE') -> SELL CE (₹180–₹250)

    Returns (opt_tok, opt_sym, option_ltp, target_opt_type, signal_direction, expiry).
    """
    min_p = float(min_premium if min_premium is not None else getattr(config, "OPTION_MIN_PREMIUM", 180.0))
    max_p = float(max_premium if max_premium is not None else getattr(config, "OPTION_MAX_PREMIUM", 250.0))
    mode = normalize_trading_mode(trading_mode)
    signal_direction = str(signal.get("signal_type") or signal.get("direction") or "PE").upper()
    if signal_direction not in ("CE", "PE"):
        signal_direction = "PE"

    if mode == "SELLER":
        target_opt_type = "PE" if signal_direction == "CE" else "CE"
    else:
        target_opt_type = signal_direction

    index_ltp = signal.get("entry_price") or data_fetcher.MARKET_LTP_CACHE.get(index_name)
    if index_ltp is None:
        return None, None, None, target_opt_type, signal_direction, None

    opt_tok, opt_sym, option_ltp, expiry = order_manager.select_option_by_premium_range(
        user_id=user_id,
        index_ltp=float(index_ltp),
        index_name=index_name,
        option_type=target_opt_type,
        min_premium=min_p,
        max_premium=max_p,
    )
    return opt_tok, opt_sym, option_ltp, target_opt_type, signal_direction, expiry


def calculate_option_sl_target(
    trading_mode: str,
    user_strategy: str,
    user_mode: str,
    user_sl: int,
    user_target: int,
    executed_price: float,
    setup: dict | None = None,
) -> tuple[float, float, float, float]:
    """
    Calculate premium-based SL and Target prices for BUYER vs SELLER mode.
    Returns (opt_sl_price, opt_target_price, opt_sl_pts, opt_tgt_pts).
    """
    mode = normalize_trading_mode(trading_mode)

    if user_mode == "custom":
        opt_sl_pts = float(user_sl)
        opt_tgt_pts = float(user_target)
    else:
        if user_strategy == "strategy_two" and setup:
            candle_size_val = float(setup.get("candle_size", setup["high"] - setup["low"]))
            opt_sl_pts = min(candle_size_val, 20.0)
            opt_tgt_pts = opt_sl_pts * 2.0
        else:
            opt_sl_pts = 20.0
            opt_tgt_pts = 40.0

    if mode == "SELLER":
        # Option seller loses when premium rises and profits when premium falls
        opt_sl_price = round(executed_price + opt_sl_pts, 2)
        opt_target_price = round(max(0.05, executed_price - opt_tgt_pts), 2)
    else:
        # Preserve existing Buyer calculations identically
        opt_sl_price = round(executed_price - opt_sl_pts, 2)
        opt_target_price = round(executed_price + opt_tgt_pts, 2)

    return opt_sl_price, opt_target_price, opt_sl_pts, opt_tgt_pts


def _has_open_position_at_broker(
    user_id: str,
    opt_tok: str,
    opt_sym: str,
    pre_pos_res: dict | None = None,
    skip_db_check: bool = False,
) -> tuple[bool, str | None]:
    """Check Supabase and broker positions to prevent duplicate open positions."""
    if not skip_db_check:
        try:
            from supabase_client import supabase, supabase_retry
            db_open = supabase_retry(
                lambda: supabase.table("broker_trades")
                .select("id, symbol")
                .eq("user_id", user_id)
                .eq("status", "OPEN")
                .limit(1)
                .execute()
            )
            if db_open and db_open.data:
                return True, f"Existing OPEN trade in database ({db_open.data[0].get('symbol')})"
        except Exception as exc:
            logging.warning(f"[PRE-ENTRY CHECK] DB check warning for {user_id}: {exc}")

    pos_res = pre_pos_res if pre_pos_res is not None else order_manager.get_broker_positions(user_id)
    if pos_res["ok"]:
        for pos in pos_res["positions"]:
            pos_id = str(pos.get("symId") or "")
            pos_sym = str(pos.get("trdSym") or pos.get("tradSymbol") or pos.get("symbol") or "").upper()
            net_qty = int(float(pos.get("netQty") or pos.get("netqty") or 0))
            if net_qty != 0 and ((opt_tok and pos_id == str(opt_tok)) or (opt_sym and pos_sym == opt_sym.upper())):
                return True, f"Existing non-zero broker position for {opt_sym} (netQty={net_qty})"
    return False, None


def validate_pre_entry_index_ltp(
    user_id: str,
    user_index: str,
    signal_direction: str,
    strat_sl_price: float,
    strat_target_price: float,
    ltp_snapshot: dict | None = None,
) -> tuple[bool, str | None]:
    """
    Validate latest live index LTP immediately before broker entry order submission:
      - Must exist, be positive, from a trusted source, and within LIVE_LTP_MAX_AGE_SECONDS.
      - Must NOT have already crossed strat_target_price or strat_sl_price.
    """
    snap = ltp_snapshot if ltp_snapshot is not None else data_fetcher.get_live_index_ltp_snapshot(user_index)
    ltp_val = snap.get("ltp")
    recv_ts = float(snap.get("received_ts") or 0.0)
    source = str(snap.get("source") or "none")
    fresh_status = str(snap.get("freshness_status") or "UNAVAILABLE")
    age_ms = snap.get("age_ms")
    max_age_sec = float(getattr(config, "LIVE_LTP_MAX_AGE_SECONDS", 5.0))

    if (
        ltp_val is None
        or float(ltp_val) <= 0
        or recv_ts <= 0
        or fresh_status == "STALE"
        or source not in getattr(data_fetcher, "TRUSTED_LIVE_LTP_SOURCES", {"tradejini_broker"})
        or (age_ms is not None and float(age_ms) > max_age_sec * 1000.0)
    ):
        logging.warning(
            f"[ENTRY_REJECTED_STALE_LTP] user={user_id} index={user_index} ltp={ltp_val} "
            f"received_ts={recv_ts:.3f} age_ms={age_ms} source={source} freshness={fresh_status}"
        )
        return False, f"Live {user_index} LTP unavailable or stale (status={fresh_status}, age_ms={age_ms})"

    cur_ltp = float(ltp_val)
    sig_dir = str(signal_direction or "PE").upper()
    if sig_dir == "CE":
        if cur_ltp >= float(strat_target_price):
            logging.warning(
                f"[ENTRY_REJECTED_TARGET_CROSSED] user={user_id} index={user_index} dir=CE "
                f"ltp={cur_ltp:.2f} >= target={float(strat_target_price):.2f} received_ts={recv_ts:.3f} age_ms={age_ms} source={source}"
            )
            return False, f"Index {cur_ltp:.2f} already crossed bullish target {float(strat_target_price):.2f}"
        if cur_ltp <= float(strat_sl_price):
            logging.warning(
                f"[ENTRY_REJECTED_SL_CROSSED] user={user_id} index={user_index} dir=CE "
                f"ltp={cur_ltp:.2f} <= sl={float(strat_sl_price):.2f} received_ts={recv_ts:.3f} age_ms={age_ms} source={source}"
            )
            return False, f"Index {cur_ltp:.2f} already crossed bullish SL {float(strat_sl_price):.2f}"
    else:
        if cur_ltp <= float(strat_target_price):
            logging.warning(
                f"[ENTRY_REJECTED_TARGET_CROSSED] user={user_id} index={user_index} dir=PE "
                f"ltp={cur_ltp:.2f} <= target={float(strat_target_price):.2f} received_ts={recv_ts:.3f} age_ms={age_ms} source={source}"
            )
            return False, f"Index {cur_ltp:.2f} already crossed bearish target {float(strat_target_price):.2f}"
        if cur_ltp >= float(strat_sl_price):
            logging.warning(
                f"[ENTRY_REJECTED_SL_CROSSED] user={user_id} index={user_index} dir=PE "
                f"ltp={cur_ltp:.2f} >= sl={float(strat_sl_price):.2f} received_ts={recv_ts:.3f} age_ms={age_ms} source={source}"
            )
            return False, f"Index {cur_ltp:.2f} already crossed bearish SL {float(strat_sl_price):.2f}"

    logging.info(
        f"[ENTRY_LTP_VALIDATION] PASSED user={user_id} index={user_index} dir={sig_dir} "
        f"ltp={cur_ltp:.2f} sl={float(strat_sl_price):.2f} target={float(strat_target_price):.2f} "
        f"received_ts={recv_ts:.3f} age_ms={age_ms} source={source} freshness={fresh_status}"
    )
    return True, None


def _execute_entry_trade(
    user_id: str,
    user_index: str,
    user_strategy: str,
    user_mode: str,
    trading_mode: str,
    user_sl: int,
    user_target: int,
    trade_qty: int,
    opt_tok: str,
    opt_sym: str,
    option_ltp: float,
    target_opt_type: str,
    signal_direction: str,
    strat_entry_price: float,
    strat_sl_price: float,
    strat_target_price: float,
    setup: dict | None = None,
    place_broker_sl: bool = True,
    expiry: str | None = None,
    lots: int = 1,
    lot_size_used: int | None = None,
    risk_reward_ratio: str = "1:2",
    sl_protection_mode: str = "INDEX_ONLY",
    fallback_candle_range: float | None = None,
    latency_ctx: dict | None = None,
) -> dict | None:
    """
    Validate and execute an entry order (BUY in Buyer mode, SELL in Seller mode).
    Handles market-data freshness, qty validation, Seller margin check, partial fills,
    broker SL placement, and idempotent Supabase storage.
    """
    mode = normalize_trading_mode(trading_mode)
    entry_side = "SELL" if mode == "SELLER" else "BUY"
    exit_side = "BUY" if mode == "SELLER" else "SELL"
    lctx = dict(latency_ctx or {})
    lctx.setdefault("val_start_ist", config.format_ist_hms_ms())
    t_val_start = time.perf_counter()

    # 1. Stale market-data guard + pre-entry index target/SL guard
    fresh, fresh_reason = data_fetcher.is_market_data_fresh(user_index)
    if not fresh:
        add_log(user_id, f"⚠️ Entry blocked — stale market data: {fresh_reason}")
        logging.warning(f"[ENTRY_REJECTED_STALE_LTP] user={user_id} strat={user_strategy} reason={fresh_reason}")
        return None

    ltp_ok, ltp_err = validate_pre_entry_index_ltp(
        user_id=user_id,
        user_index=user_index,
        signal_direction=signal_direction,
        strat_sl_price=strat_sl_price,
        strat_target_price=strat_target_price,
    )
    if not ltp_ok:
        add_log(user_id, f"⚠️ Entry rejected: {ltp_err}")
        return None

    # 2. Quantity validation
    qty_ok, valid_qty, qty_err = order_manager.validate_order_quantity(user_index, trade_qty, opt_tok)
    if not qty_ok:
        add_log(user_id, f"❌ Quantity validation failed: {qty_err}")
        logging.warning(f"[ENTRY_VALIDATION] REJECTED user={user_id} strat={user_strategy} reason=qty_validation ({qty_err})")
        log_error(user_id, "QTY_VALIDATION_FAILED", qty_err, severity="ERROR")
        return None

    # 3. Seller Margin & Available-Funds validation
    if mode == "SELLER":
        add_log(user_id, f"🔍 Validating Seller margin for SELL {opt_sym} qty={valid_qty}...")
        margin_res = order_manager.check_order_margin(
            user_id=user_id,
            sym_id=opt_tok,
            qty=valid_qty,
            side="sell",
            order_type="market",
            product="intraday",
        )
        if not margin_res.get("sufficient"):
            reason = margin_res.get("reason") or "Insufficient margin for Seller order"
            add_log(user_id, f"🚫 Seller order blocked — {reason}")
            logging.warning(f"[ENTRY_VALIDATION] REJECTED user={user_id} strat={user_strategy} reason=margin_insufficient ({reason})")
            log_error(user_id, "MARGIN_INSUFFICIENT", reason, raw=margin_res.get("raw"), severity="ERROR")
            return None
        if margin_res.get("required_margin") is not None:
            add_log(
                user_id,
                f"✅ Margin verified: Required ₹{margin_res['required_margin']:.2f} | "
                f"Available ₹{(margin_res.get('available_margin') or 0.0):.2f}",
            )

    logging.info(
        f"[ENTRY_VALIDATION] PASSED user={user_id} strat={user_strategy} sym={opt_sym} "
        f"mode={mode} qty={valid_qty}"
    )

    # 4. Place Entry Order under per-user sync lock + single-query one-open-trade & broker position check
    sync_lock = broker_sync._get_user_sync_lock(user_id)
    with sync_lock:
        perm_ok, perm_reason = acquire_client_entry_permission(user_id, user_strategy)
        if not perm_ok:
            add_log(user_id, f"🚫 Entry blocked ({user_strategy}): {perm_reason}")
            logging.warning(f"[ENTRY PERM BLOCKED] user={user_id} strat={user_strategy} reason={perm_reason}")
            return None
        try:
            pre_pos_res = order_manager.get_broker_positions(user_id)
            dup_open, dup_reason = _has_open_position_at_broker(
                user_id, opt_tok, opt_sym, pre_pos_res=pre_pos_res, skip_db_check=True
            )
            if dup_open:
                add_log(user_id, f"⚠️ Entry skipped to prevent duplicate trade: {dup_reason}")
                logging.warning(f"[ENTRY_VALIDATION] REJECTED user={user_id} strat={user_strategy} reason=duplicate_position ({dup_reason})")
                return None
            lctx["val_end_ist"] = config.format_ist_hms_ms()
            lctx["val_ms"] = round((time.perf_counter() - t_val_start) * 1000.0, 1)
            return _execute_entry_under_lock(
                user_id=user_id,
                user_index=user_index,
                user_strategy=user_strategy,
                mode=mode,
                entry_side=entry_side,
                exit_side=exit_side,
                valid_qty=valid_qty,
                opt_tok=opt_tok,
                opt_sym=opt_sym,
                option_ltp=option_ltp,
                target_opt_type=target_opt_type,
                signal_direction=signal_direction,
                strat_id=None,
                strat_entry_price=strat_entry_price,
                strat_sl_price=strat_sl_price,
                strat_target_price=strat_target_price,
                setup=setup,
                place_broker_sl=place_broker_sl,
                expiry=expiry,
                lots=lots,
                resolved_lot_size=int(lot_size_used or order_manager.get_lot_size_for_symbol(user_index)),
                rr_label=parse_risk_reward_ratio(risk_reward_ratio)[0],
                prot_mode=normalize_sl_protection_mode(sl_protection_mode),
                fallback_candle_range=fallback_candle_range,
                pre_pos_res=pre_pos_res,
                latency_ctx=lctx,
            )
        finally:
            release_client_entry_permission(user_id)


def _execute_entry_under_lock(
    user_id: str,
    user_index: str,
    user_strategy: str,
    mode: str,
    entry_side: str,
    exit_side: str,
    valid_qty: int,
    opt_tok: str,
    opt_sym: str,
    option_ltp: float,
    target_opt_type: str,
    signal_direction: str,
    strat_id: str | None,
    strat_entry_price: float,
    strat_sl_price: float,
    strat_target_price: float,
    setup: dict | None,
    place_broker_sl: bool,
    expiry: str | None,
    lots: int,
    resolved_lot_size: int,
    rr_label: str,
    prot_mode: str,
    fallback_candle_range: float | None,
    pre_pos_res: dict | None = None,
    latency_ctx: dict | None = None,
) -> dict | None:
    if True:
        lctx = dict(latency_ctx or {})
        baseline_net_qty = None
        try:
            pos_res = pre_pos_res if pre_pos_res is not None else order_manager.get_broker_positions(user_id)
            if pos_res.get("ok"):
                pre_pos = broker_sync._match_position(pos_res.get("positions", []), opt_sym, opt_tok)
                baseline_net_qty = broker_sync._safe_int(
                    (pre_pos.get("netQty") if pre_pos.get("netQty") is not None else pre_pos.get("netqty")) if pre_pos else 0,
                    0,
                )
        except Exception:
            baseline_net_qty = None

        # Final pre-submission LTP validation immediately before placing broker order
        ltp_ok_final, ltp_err_final = validate_pre_entry_index_ltp(
            user_id=user_id,
            user_index=user_index,
            signal_direction=signal_direction,
            strat_sl_price=strat_sl_price,
            strat_target_price=strat_target_price,
        )
        if not ltp_ok_final:
            add_log(user_id, f"⚠️ Entry rejected right before order submission: {ltp_err_final}")
            return None

        import pending_orders
        entry_remarks = order_manager._unique_remarks("BOTSELL" if mode == "SELLER" else "BOTBUY")
        pending_ok, pending_row, pending_err = pending_orders.create_submitting_pending_order(
            user_id,
            {
                "strategy_id": user_strategy,
                "index_name": user_index,
                "symbol": opt_sym,
                "sym_id": opt_tok,
                "option_type": target_opt_type,
                "trading_mode": mode,
                "transaction_type": entry_side,
                "quantity": valid_qty,
                "remarks": entry_remarks,
                "signal_direction": signal_direction,
                "expiry": expiry,
                "lots": lots,
                "lot_size_used": resolved_lot_size,
                "index_entry_price": strat_entry_price,
                "index_sl": strat_sl_price,
                "index_target": strat_target_price,
                "risk_reward_ratio": rr_label,
                "sl_protection_mode": prot_mode,
                "protective_option_sl": None,
                "baseline_net_qty": baseline_net_qty,
            },
        )
        if not pending_ok or pending_row is None:
            add_log(user_id, f"🚫 {pending_err or 'Previous order is still being verified with the broker.'}")
            return None
        pending_id = pending_row.get("id")

        order_sub_ist = config.format_ist_hms_ms()
        t_order_sub = time.perf_counter()
        add_log(user_id, f"📤 Order Submitted: {entry_side} {opt_sym} qty={valid_qty} ({mode})")
        logging.info(
            f"[ORDER_SUBMISSION_STARTED] user={user_id} strat={user_strategy} side={entry_side} "
            f"sym={opt_sym} token={opt_tok} qty={valid_qty} remarks={entry_remarks}"
        )
        if mode == "SELLER":
            entry_res = order_manager.place_sell_entry_order(user_id, opt_tok, opt_sym, valid_qty, remarks=entry_remarks)
        else:
            entry_res = order_manager.place_buy_order(user_id, opt_tok, opt_sym, valid_qty, remarks=entry_remarks)
        broker_ack_ist = config.format_ist_hms_ms()
        t_broker_ack = time.perf_counter()

        if not entry_res.get("success"):
            err_msg = entry_res.get("message", "Unknown broker error")
            is_uncertain = bool(entry_res.get("uncertain"))
            err_type = "ORDER_UNCERTAIN" if is_uncertain else "ORDER_FAILED"
            if is_uncertain:
                # Never treat timeout/unclear outcome as FAILED_CONFIRMED — keep client blocked
                pending_orders.update_pending_order(
                    pending_id,
                    user_id,
                    {
                        "order_status": "PENDING",
                        "broker_status": "UNCERTAIN_TIMEOUT",
                        "last_error": err_msg,
                    },
                )
            else:
                pending_orders.update_pending_order(
                    pending_id,
                    user_id,
                    {
                        "order_status": "FAILED_CONFIRMED",
                        "broker_status": "REJECTED_ON_SUBMIT",
                        "last_error": err_msg,
                    },
                )
            add_log(user_id, f"❌ {entry_side} order failed: {err_msg}")
            logging.error(f"[ORDER_REJECTED] user={user_id} side={entry_side} sym={opt_sym} reason={err_msg} | raw={entry_res.get('raw')}")
            log_error(user_id, err_type, err_msg, raw=entry_res.get("raw"), severity="ERROR")
            return None

        entry_order_id = str(entry_res["order_id"])
        pending_orders.update_pending_order(
            pending_id,
            user_id,
            {
                "order_id": entry_order_id,
                "order_status": "ACKNOWLEDGED",
                "broker_status": "ACKNOWLEDGED",
            },
        )
        add_log(user_id, f"📥 Broker Acknowledged: Order ID={entry_order_id} ({entry_side} {opt_sym})")
        logging.info(
            f"[ORDER_SUBMITTED] user={user_id} strat={user_strategy} side={entry_side} "
            f"sym={opt_sym} order_id={entry_order_id} qty={valid_qty}"
        )

        # Persist strategy_trades record after order acknowledgement so DB write never delays submission
        if strat_id is None:
            strat_id = store_strategy_trade(
                user_id=user_id,
                symbol=opt_sym,
                qty=valid_qty,
                entry_price=strat_entry_price,
                sl=strat_sl_price,
                target=strat_target_price,
                side=entry_side,
                strategy_name=user_strategy,
                trading_mode=mode,
                option_type=target_opt_type,
                exchange="NFO",
                index_name=user_index,
            )
        exec_info = order_manager.wait_and_get_order_execution(
            user_id=user_id,
            order_id=entry_order_id,
            fallback_price=option_ltp,
        )

        # Bounded cancel + fill-race polling for accepted-but-still-unfilled orders
        if not exec_info["is_rejected"] and int(exec_info.get("filled_qty") or 0) <= 0:
            add_log(
                user_id,
                f"⏳ Order {entry_order_id} accepted but unfilled/pending (status={exec_info.get('status')}). Cancelling pending order...",
            )
            order_manager.cancel_order(user_id, entry_order_id)
            pending_orders.update_pending_order(
                pending_id,
                user_id,
                {
                    "order_status": "CANCEL_REQUESTED",
                    "cancel_requested": True,
                    "broker_status": str(exec_info.get("status") or "pending"),
                },
            )
            for _delay in (0.3, 0.5, 0.8):
                post_cancel_exec = order_manager.wait_and_get_order_execution(
                    user_id=user_id,
                    order_id=entry_order_id,
                    fallback_price=option_ltp,
                    timeout_polls=1,
                )
                exec_info = post_cancel_exec
                if int(exec_info.get("filled_qty") or 0) > 0 or exec_info.get("is_rejected"):
                    break
                time.sleep(_delay)

        if exec_info["is_rejected"] and int(exec_info.get("filled_qty") or 0) <= 0:
            ord_status = str(exec_info.get("status") or "rejected").lower()
            term_state = "CANCELLED" if ord_status in ("cancelled", "canceled") else "REJECTED"
            msg = f"Order {entry_order_id} {term_state.lower()}. Status: {exec_info['status']}"
            pending_orders.update_pending_order(
                pending_id,
                user_id,
                {
                    "order_status": term_state,
                    "broker_status": ord_status,
                    "filled_quantity": 0,
                    "last_reconciled_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "last_error": msg,
                },
            )
            add_log(user_id, f"❌ {msg}")
            logging.error(f"[ORDER_NOT_FILLED] user={user_id} order_id={entry_order_id} terminal={term_state} reason={msg}")
            log_error(user_id, "ORDER_NOT_FILLED", msg, raw=exec_info.get("order"), severity="ERROR")
            return None

        if int(exec_info.get("filled_qty") or 0) <= 0:
            # Unresolved / still pending after bounded cancel polling — KEEP CLIENT BLOCKED
            ord_status = str(exec_info.get("status") or "pending").lower()
            msg = f"Order {entry_order_id} still pending verification (status={ord_status}). New entries blocked."
            pending_orders.update_pending_order(
                pending_id,
                user_id,
                {
                    "order_status": "CANCEL_REQUESTED" if pending_row.get("cancel_requested") else "PENDING",
                    "broker_status": ord_status,
                    "filled_quantity": 0,
                    "last_reconciled_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    "last_error": msg,
                },
            )
            add_log(user_id, f"⏳ Previous order is still being verified with the broker. New entries are temporarily blocked for your account. ({msg})")
            logging.error(f"[ORDER_PENDING_UNRESOLVED] user={user_id} order_id={entry_order_id} status={ord_status}")
            log_error(user_id, "ORDER_PENDING_UNRESOLVED", msg, raw=exec_info.get("order"), severity="ERROR")
            return None

        actual_qty = int(exec_info["filled_qty"])
        if exec_info["is_partial"]:
            add_log(
                user_id,
                f"⚠️ Partial entry fill for {opt_sym}: filled {actual_qty}/{valid_qty}. Cancelling pending remainder...",
            )
            order_manager.cancel_order(user_id, entry_order_id)
            pending_orders.update_pending_order(
                pending_id,
                user_id,
                {
                    "order_status": "PARTIALLY_FILLED",
                    "cancel_requested": True,
                    "filled_quantity": actual_qty,
                },
            )
            for _pdelay in (0.3, 0.5):
                post_cancel_exec = order_manager.wait_and_get_order_execution(
                    user_id=user_id,
                    order_id=entry_order_id,
                    fallback_price=option_ltp,
                    timeout_polls=1,
                )
                if int(post_cancel_exec.get("filled_qty") or 0) > actual_qty:
                    actual_qty = int(post_cancel_exec["filled_qty"])
                    exec_info = post_cancel_exec
                elif post_cancel_exec.get("is_rejected") or str(post_cancel_exec.get("status") or "").lower() in (
                    "complete", "completed", "executed", "cancelled", "canceled"
                ):
                    exec_info = post_cancel_exec
                    break
                time.sleep(_pdelay)

        fill_ist = config.format_ist_hms_ms()
        t_fill_perf = time.perf_counter()
        t0_perf = lctx.get("t0_perf")
        if t0_perf is not None:
            sub_ms = round((t_order_sub - t0_perf) * 1000.0, 1)
            ack_ms = round((t_broker_ack - t0_perf) * 1000.0, 1)
            fill_ms = round((t_fill_perf - t0_perf) * 1000.0, 1)
            add_log(
                user_id,
                f"[ENTRY LATENCY]\n"
                f"Strategy: {user_strategy.upper()}\n"
                f"Breakout-to-Signal: {lctx.get('breakout_to_signal_ms', '—')} ms\n"
                f"Signal Generated: {lctx.get('signal_ts_ist', '—')}\n"
                f"Client Processing Started: {lctx.get('client_start_ist', '—')}\n"
                f"Option Selection Started: {lctx.get('opt_start_ist', '—')}\n"
                f"Option Selection Completed: {lctx.get('opt_end_ist', '—')}\n"
                f"Validation Completed: {lctx.get('val_end_ist', '—')}\n"
                f"Order Submission Started: {order_sub_ist}\n"
                f"Broker Acknowledgement: {broker_ack_ist}\n"
                f"Actual Fill Confirmation: {fill_ist}\n"
                f"Trigger-to-Submission: {sub_ms} ms | Trigger-to-Acknowledgement: {ack_ms} ms | Trigger-to-Actual-Fill: {fill_ms} ms",
            )

        executed_price = float(exec_info["avg_price"] or option_ltp)
        add_log(user_id, f"✅ {entry_side} executed ({mode}) at ₹{executed_price:.2f} | Qty: {actual_qty} | Order: {entry_order_id}")

        protective_option_sl = None
        if prot_mode == "OPTION_SL_PROTECTION" and place_broker_sl:
            protective_option_sl, opt_sl_pts = calculate_protective_option_sl(
                trading_mode=mode,
                entry_fill_price=executed_price,
                setup=setup,
                fallback_candle_range=fallback_candle_range,
            )
            add_log(
                user_id,
                f"🛡️ Option SL Protection enabled: SL Points={opt_sl_pts:.2f} | "
                f"Protective Option SL=₹{protective_option_sl:.2f} ({mode})",
            )
        else:
            add_log(
                user_id,
                f"📌 Index-Only SL/Target: Index Entry={strat_entry_price:.2f} | "
                f"Index SL={strat_sl_price:.2f} | Index Target={strat_target_price:.2f} ({rr_label})",
            )

        trade_ids = exec_info.get("trade_ids") or []
        bot_trade_uuid = str(uuid.uuid4())
        db_trade_id = store_broker_trade(
            user_id=user_id,
            strategy_trade_id=strat_id,
            symbol=opt_sym,
            qty=valid_qty,
            executed_price=executed_price,
            sl=protective_option_sl if protective_option_sl is not None else strat_sl_price,
            target=strat_target_price,
            broker_order_id=entry_order_id,
            side=entry_side,
            sym_id=opt_tok,
            exchange="NFO",
            option_type=target_opt_type,
            index_name=user_index,
            strategy_name=user_strategy,
            trading_mode=mode,
            executed_entry_qty=actual_qty,
            broker_trade_id=trade_ids[-1] if trade_ids else None,
            broker_trade_ids=trade_ids,
            signal_direction=signal_direction,
            expiry=expiry,
            lots=lots,
            lot_size_used=resolved_lot_size,
            index_entry_price=strat_entry_price,
            index_sl=strat_sl_price,
            index_target=strat_target_price,
            risk_reward_ratio=rr_label,
            sl_protection_mode=prot_mode,
            protective_option_sl=protective_option_sl,
            bot_trade_uuid=bot_trade_uuid,
            baseline_net_qty=baseline_net_qty,
        )
        final_b_status = str(exec_info.get("status") or "complete").lower()
        is_term_complete = (actual_qty >= valid_qty > 0) or final_b_status in ("complete", "completed", "executed")
        is_term_cancelled = final_b_status in ("cancelled", "canceled") and int(exec_info.get("pending_qty") or 0) == 0
        if not db_trade_id:
            next_pend_status = "OPEN"
        elif is_term_complete:
            next_pend_status = "COMPLETED"
        elif is_term_cancelled:
            next_pend_status = "CANCELLED"
        else:
            next_pend_status = "PARTIALLY_FILLED"

        pending_orders.update_pending_order(
            pending_id,
            user_id,
            {
                "order_id": entry_order_id,
                "filled_quantity": actual_qty,
                "avg_fill_price": executed_price,
                "protective_option_sl": protective_option_sl,
                "order_status": next_pend_status,
                "broker_status": final_b_status,
                "last_reconciled_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        )

        sl_order_id = "NONE"
        protective_sl_active = False
        if prot_mode == "OPTION_SL_PROTECTION" and place_broker_sl and protective_option_sl is not None:
            add_log(user_id, f"📤 Placing {exit_side} Protective Option SL at broker for ₹{protective_option_sl:.2f} (qty={actual_qty})...")
            sl_res = order_manager.place_sl_order(
                user_id, opt_tok, opt_sym, actual_qty, protective_option_sl, side=exit_side.lower()
            )
            sl_accepted = False
            sl_filled_immediately = False
            sl_immediate_fill_price = protective_option_sl
            sl_fail_reason = sl_res.get("message") or "Unknown SL order error"

            if sl_res.get("success") and sl_res.get("order_id"):
                candidate_sl_id = str(sl_res["order_id"])
                # Confirm with Tradejini order book that protective SL is accepted (not rejected/cancelled)
                sl_details = None
                for _ in range(3):
                    sl_details = order_manager.get_order_status(user_id, candidate_sl_id)
                    if sl_details:
                        break
                    time.sleep(0.3)

                if sl_details:
                    sl_st = str(sl_details.get("status", "")).lower()
                    if sl_st in ("open", "pending", "trigger pending", "open pending"):
                        sl_order_id = candidate_sl_id
                        sl_accepted = True
                        protective_sl_active = True
                    elif sl_st in ("complete", "completed", "executed"):
                        sl_order_id = candidate_sl_id
                        sl_filled_immediately = True
                        sl_immediate_fill_price = float(
                            sl_details.get("avgPrice") or sl_details.get("price") or protective_option_sl
                        )
                    else:
                        sl_fail_reason = f"Protective SL order {candidate_sl_id} status='{sl_st}'"
                else:
                    sl_fail_reason = f"Protective SL order {candidate_sl_id} could not be confirmed in Tradejini order book"

            if sl_filled_immediately:
                add_log(user_id, f"🛑 Protective Option SL filled immediately at ₹{sl_immediate_fill_price:.2f}!")
                update_broker_trade_sl_order(user_id, db_trade_id, entry_order_id, sl_order_id)
                close_broker_trade(
                    user_id=user_id,
                    exit_price=sl_immediate_fill_price,
                    reason="OPTION_SL_HIT",
                    trade_id=db_trade_id,
                    broker_order_id=entry_order_id,
                    executed_exit_qty=actual_qty,
                    exit_order_id=sl_order_id,
                    entry_price=executed_price,
                    trading_mode=mode,
                    entry_side=entry_side,
                )
                return None

            if not sl_accepted:
                err_msg = f"Protective Option SL NOT accepted by Tradejini ({sl_fail_reason}) — flattening position immediately!"
                add_log(user_id, f"🚨 {err_msg}")
                logging.critical(f"[PROTECTIVE SL FAILED] user={user_id} sym={opt_sym} | {err_msg}")
                log_error(user_id, "PROTECTIVE_SL_FAILED", err_msg, raw=sl_res.get("raw"), severity="CRITICAL")

                # Flatten entry position immediately so we never leave an unprotected position running
                if exit_side == "BUY":
                    em_res = order_manager.place_buy_exit_order(user_id, opt_tok, opt_sym, actual_qty)
                else:
                    em_res = order_manager.place_sell_order(user_id, opt_tok, opt_sym, actual_qty)

                flatten_closed = False
                if em_res.get("success") and em_res.get("order_id"):
                    em_oid = em_res["order_id"]
                    broker_sync.register_bot_exit_order(user_id, em_oid, "PROTECTIVE_SL_FAILED", bot_trade_uuid=bot_trade_uuid)
                    record_bot_exit_order_on_trade(user_id, db_trade_id, entry_order_id, em_oid)
                    em_exec = order_manager.wait_and_get_order_execution(
                        user_id=user_id,
                        order_id=em_oid,
                        fallback_price=executed_price,
                    )
                    if not em_exec.get("is_rejected") and int(em_exec.get("filled_qty") or 0) > 0:
                        em_exit_price = float(em_exec.get("avg_price") or executed_price)
                        close_broker_trade(
                            user_id=user_id,
                            exit_price=em_exit_price,
                            reason="PROTECTIVE_SL_FAILED",
                            trade_id=db_trade_id,
                            broker_order_id=entry_order_id,
                            executed_exit_qty=int(em_exec.get("filled_qty") or actual_qty),
                            exit_order_id=em_oid,
                            broker_trade_ids=em_exec.get("trade_ids"),
                            entry_price=executed_price,
                            trading_mode=mode,
                            entry_side=entry_side,
                        )
                        add_log(user_id, f"✅ Unprotected position flattened at ₹{em_exit_price:.2f} (Order: {em_oid}).")
                        flatten_closed = True
                    else:
                        add_log(
                            user_id,
                            f"🚨 Emergency flatten order {em_oid} rejected/unfilled ({em_exec.get('status')}) — retaining trade OPEN for retry!",
                        )
                else:
                    add_log(user_id, f"🚨 Emergency flatten FAILED: {em_res.get('message')} — retaining trade OPEN for retry!")

                if flatten_closed:
                    return None

                # Retain trade as OPEN and return active_trade flagged for immediate retry in bot loop
                return {
                    "bot_trade_uuid": bot_trade_uuid,
                    "db_trade_id": db_trade_id,
                    "opt_tok": opt_tok,
                    "opt_sym": opt_sym,
                    "expiry": expiry,
                    "lots": lots,
                    "lot_size_used": resolved_lot_size,
                    "trade_qty": actual_qty,
                    "remaining_bot_qty": actual_qty,
                    "original_qty": valid_qty,
                    "entry_price": executed_price,
                    "index_name": user_index,
                    "index_entry_price": strat_entry_price,
                    "index_sl": strat_sl_price,
                    "index_target": strat_target_price,
                    "risk_reward_ratio": rr_label,
                    "sl_protection_mode": prot_mode,
                    "protective_option_sl": protective_option_sl,
                    "protective_sl_active": False,
                    "needs_emergency_flatten": True,
                    "option_sl": protective_option_sl or 0.0,
                    "option_target": strat_target_price,
                    "buy_order_id": entry_order_id,
                    "sl_order_id": "UNKNOWN",
                    "baseline_net_qty": baseline_net_qty,
                    "entry_epoch": time.time(),
                    "trading_mode": mode,
                    "entry_side": entry_side,
                    "exit_side": exit_side,
                    "opt_type": target_opt_type,
                    "signal_direction": signal_direction,
                    "strategy_name": user_strategy,
                }

            add_log(user_id, f"✅ Protective Option SL confirmed by Tradejini | Order ID: {sl_order_id}")
            update_broker_trade_sl_order(user_id, db_trade_id, entry_order_id, sl_order_id)

        return {
            "bot_trade_uuid": bot_trade_uuid,
            "db_trade_id": db_trade_id,
            "opt_tok": opt_tok,
            "opt_sym": opt_sym,
            "expiry": expiry,
            "lots": lots,
            "lot_size_used": resolved_lot_size,
            "trade_qty": actual_qty,
            "remaining_bot_qty": actual_qty,
            "original_qty": valid_qty,
            "entry_price": executed_price,
            "index_name": user_index,
            "index_entry_price": strat_entry_price,
            "index_sl": strat_sl_price,
            "index_target": strat_target_price,
            "risk_reward_ratio": rr_label,
            "sl_protection_mode": prot_mode,
            "protective_option_sl": protective_option_sl,
            "protective_sl_active": protective_sl_active,
            "option_sl": protective_option_sl or 0.0,
            "option_target": strat_target_price,
            "buy_order_id": entry_order_id,
            "sl_order_id": sl_order_id,
            "baseline_net_qty": baseline_net_qty,
            "entry_epoch": time.time(),
            "trading_mode": mode,
            "entry_side": entry_side,
            "exit_side": exit_side,
            "opt_type": target_opt_type,
            "signal_direction": signal_direction,
            "strategy_name": user_strategy,
        }


def _execute_exit_trade(
    user_id: str,
    active_trade: dict,
    reason: str,
    fallback_ltp: float | None = None,
) -> bool | str:
    """
    Safely exit an open position (SELL for Buyer, BUY for Seller).
    - Checks live broker position first so already-exited or partially-exited positions
      are never over-exited or flipped.
    - Cancels pending protective SL order.
    - Uses actual broker execution fill price to close in Supabase.
    - Returns True ONLY if position is confirmed closed or exited; False if exit failed.
    """
    opt_tok = active_trade["opt_tok"]
    opt_sym = active_trade["opt_sym"]
    trading_mode = normalize_trading_mode(active_trade.get("trading_mode") or "BUYER")
    entry_side = str(active_trade.get("entry_side") or ("SELL" if trading_mode == "SELLER" else "BUY")).upper()
    exit_side = str(active_trade.get("exit_side") or ("BUY" if entry_side == "SELL" else "SELL")).upper()
    requested_qty = int(active_trade.get("remaining_bot_qty") or active_trade.get("trade_qty") or 0)

    sync_lock = broker_sync._get_user_sync_lock(user_id)
    with sync_lock:
        # 1. Verify actual broker open qty & baseline allocation before placing exit order
        pos_res = order_manager.get_broker_positions(user_id)
        if not pos_res.get("ok"):
            err_msg = pos_res.get("error") or "Positions API failed"
            add_log(user_id, f"⚠️ Cannot verify broker position for {opt_sym} ({err_msg}) — deferring exit safely.")
            logging.warning(f"[EXIT DEFERRED POSITIONS FAIL] user={user_id} sym={opt_sym}: {err_msg}")
            return False

        exit_qty = requested_qty
        sl_order_id = active_trade.get("sl_order_id")
        if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
            sl_details = order_manager.get_order_status(user_id, sl_order_id)
            if sl_details and str(sl_details.get("status", "")).lower() in ("complete", "completed", "executed"):
                sl_fill_price = float(sl_details.get("avgPrice") or sl_details.get("price") or active_trade.get("protective_option_sl") or active_trade["option_sl"])
                add_log(user_id, f"🛑 Broker SL already filled at ₹{sl_fill_price:.2f}!")
                close_broker_trade(
                    user_id=user_id,
                    exit_price=sl_fill_price,
                    reason="OPTION_SL_HIT",
                    trade_id=active_trade.get("db_trade_id"),
                    broker_order_id=active_trade.get("buy_order_id"),
                    executed_exit_qty=requested_qty,
                    exit_order_id=sl_order_id,
                    entry_price=active_trade.get("entry_price"),
                    trading_mode=trading_mode,
                    entry_side=entry_side,
                )
                return True

        pos = broker_sync._match_position(pos_res["positions"], opt_sym, opt_tok)
        net_qty = broker_sync._safe_int(
            (pos.get("netQty") if pos.get("netQty") is not None else pos.get("netqty")) if pos else 0,
            0,
        )
        actual_open = max(0, net_qty) if entry_side == "BUY" else max(0, -net_qty)
        exit_signed_delta = -requested_qty if exit_side == "SELL" else requested_qty
        projected_net_qty = net_qty + exit_signed_delta
        baseline_net_qty = active_trade.get("baseline_net_qty")

        if actual_open >= requested_qty and requested_qty > 0:
            exit_qty = requested_qty
        elif baseline_net_qty is not None and requested_qty > 0 and projected_net_qty == int(baseline_net_qty):
            # Baseline + allocation verified (e.g., Manual BUY +65 + Bot SELL -65 -> netQty=0;
            # closing bot -65 via BUY +65 restores Manual +65 baseline without reversing).
            exit_qty = requested_qty
            add_log(
                user_id,
                f"🛡️ Verified bot allocation exit: netQty={net_qty}, baseline={int(baseline_net_qty)}, "
                f"projected={projected_net_qty} -> submitting {exit_side} {exit_qty}.",
            )
        elif actual_open > 0 and requested_qty > 0:
            exit_qty = min(requested_qty, actual_open)
            add_log(
                user_id,
                f"ℹ️ Adjusting exit qty for {opt_sym} to broker open qty {exit_qty} (requested {requested_qty}).",
            )
        else:
            add_log(
                user_id,
                f"ℹ️ Position {opt_sym} already closed at broker (open={actual_open}). Syncing record.",
            )
            return "ALREADY_CLOSED"

        if exit_qty <= 0:
            return "ALREADY_CLOSED"

        # 2. Cancel protective SL order first (only bot-owned sl_order_id)
        sl_order_id = active_trade.get("sl_order_id")
        if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
            if order_manager.is_sl_order_active(user_id, sl_order_id):
                cancel_ok = order_manager.cancel_order(user_id, sl_order_id)
                if cancel_ok:
                    add_log(user_id, "✅ Broker SL order cancelled successfully.")
                else:
                    add_log(user_id, "⚠️ SL order cancel failed (it might have already been filled).")

        # Re-check if SL actually filled right before cancel
        if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
            sl_details = order_manager.get_order_status(user_id, sl_order_id)
            if sl_details and str(sl_details.get("status", "")).lower() in ("complete", "completed", "executed"):
                sl_fill_price = float(sl_details.get("avgPrice") or sl_details.get("price") or active_trade.get("protective_option_sl") or active_trade["option_sl"])
                add_log(user_id, f"🛑 Broker SL filled during exit check at ₹{sl_fill_price:.2f}!")
                close_broker_trade(
                    user_id=user_id,
                    exit_price=sl_fill_price,
                    reason="OPTION_SL_HIT",
                    trade_id=active_trade.get("db_trade_id"),
                    broker_order_id=active_trade.get("buy_order_id"),
                    executed_exit_qty=exit_qty,
                    exit_order_id=sl_order_id,
                    entry_price=active_trade.get("entry_price"),
                    trading_mode=trading_mode,
                    entry_side=entry_side,
                )
                return True

        # 3. Place exit order
        if exit_side == "BUY":
            exit_res = order_manager.place_buy_exit_order(user_id, opt_tok, opt_sym, exit_qty)
        else:
            exit_res = order_manager.place_sell_order(user_id, opt_tok, opt_sym, exit_qty)

        if not exit_res.get("success"):
            err_msg = exit_res.get("message", "Unknown")
            add_log(user_id, f"🚨 {reason} {exit_side} exit FAILED: {err_msg} — MANUAL ACTION NEEDED!")
            log_error(user_id, f"{reason}_EXIT_FAILED", err_msg, raw=exit_res.get("raw"), severity="CRITICAL")
            return False

        exit_order_id = exit_res["order_id"]
        broker_sync.register_bot_exit_order(
            user_id, exit_order_id, reason, bot_trade_uuid=active_trade.get("bot_trade_uuid")
        )
        record_bot_exit_order_on_trade(
            user_id, active_trade.get("db_trade_id"), active_trade.get("buy_order_id"), exit_order_id
        )

        exec_info = order_manager.wait_and_get_order_execution(
            user_id=user_id,
            order_id=exit_order_id,
            fallback_price=fallback_ltp or active_trade.get("entry_price"),
        )
        if exec_info["is_rejected"]:
            msg = f"Exit order {exit_order_id} rejected/cancelled by broker ({exec_info['status']})"
            add_log(user_id, f"🚨 {msg} — MANUAL ACTION NEEDED!")
            log_error(user_id, "EXIT_ORDER_REJECTED", msg, raw=exec_info.get("order"), severity="CRITICAL")
            return False

        confirmed_exit_qty = int(exec_info.get("filled_qty") or 0)
        if confirmed_exit_qty <= 0:
            active_trade["exit_order_id"] = exit_order_id
            active_trade["exit_pending"] = True
            try:
                from supabase_client import supabase, safe_write_row
                db_tid = active_trade.get("db_trade_id")
                if db_tid is not None:
                    safe_write_row(
                        "broker_trades",
                        lambda p: supabase.table("broker_trades").update(p).eq("id", db_tid).eq("user_id", user_id).execute(),
                        {"reconciliation_status": "EXITING", "exit_order_id": str(exit_order_id)},
                    )
            except Exception:
                pass
            add_log(
                user_id,
                f"⏳ {reason} {exit_side} order {exit_order_id} acknowledged by broker "
                f"(status={exec_info.get('status')}) — awaiting fill confirmation via reconciliation.",
            )
            return "EXIT_PENDING"

        actual_exit_price = float(exec_info["avg_price"] or fallback_ltp or active_trade.get("entry_price") or 0.0)
        filled_exit_qty = confirmed_exit_qty
        add_log(
            user_id,
            f"✅ {reason} {exit_side} executed at ₹{actual_exit_price:.2f} | Qty: {filled_exit_qty} | Order: {exit_order_id}",
        )

        close_broker_trade(
            user_id=user_id,
            exit_price=actual_exit_price,
            reason=reason,
            trade_id=active_trade.get("db_trade_id"),
            broker_order_id=active_trade.get("buy_order_id"),
            executed_exit_qty=filled_exit_qty,
            exit_order_id=exit_order_id,
            broker_trade_ids=exec_info.get("trade_ids"),
            entry_price=active_trade.get("entry_price"),
            trading_mode=trading_mode,
            entry_side=entry_side,
        )
        return True


_inflight_exit_lock = threading.Lock()
_inflight_exit_trade_ids: set[str] = set()


def admin_exit_user_trade(user_id: str, trade_id: str | int | None = None) -> dict:
    """
    Close an open bot trade for `user_id` via Admin Exit.
    - Thread-safe duplicate-exit prevention via `_inflight_exit_trade_ids` + `sync_lock` + DB re-verification.
    - Works even when the client's bot is stopped or when a client has multiple open positions.
    - Always permitted regardless of daily 5-trade limit.
    - Never stops or restarts the client's bot.
    """
    from supabase_client import supabase, supabase_retry
    import broker_sync
    import data_fetcher

    req_tid_str = str(trade_id) if trade_id is not None else None
    if req_tid_str is not None:
        with _inflight_exit_lock:
            if req_tid_str in _inflight_exit_trade_ids:
                return {
                    "ok": False,
                    "user_id": user_id,
                    "trade_id": trade_id,
                    "error": "Exit already in progress for this position.",
                }

    sync_lock = broker_sync._get_user_sync_lock(user_id)
    registered_keys: list[str] = []

    try:
        with sync_lock:
            try:
                query = (
                    supabase.table("broker_trades")
                    .select("*")
                    .eq("user_id", user_id)
                    .eq("status", "OPEN")
                    .order("created_at", desc=True)
                )
                res = supabase_retry(lambda: query.execute())
                rows = (res.data or []) if res else []
            except Exception as exc:
                return {"ok": False, "user_id": user_id, "error": f"Failed querying open trades: {exc}"}

            if trade_id is not None:
                tid_str = str(trade_id)
                rows = [
                    r for r in rows
                    if str(r.get("id") or "") == tid_str or str(r.get("bot_trade_uuid") or "") == tid_str
                ]

            open_rows = [
                r for r in rows
                if broker_sync._safe_int(
                    r.get("remaining_bot_qty") if r.get("remaining_bot_qty") is not None else r.get("remaining_qty"),
                    broker_sync._safe_int(r.get("entry_filled_qty") or r.get("executed_entry_qty") or r.get("qty"), 0),
                ) > 0
            ]
            if not open_rows:
                if trade_id is not None:
                    # Verify trade_id does not belong to a different client (security check)
                    try:
                        tid_str = str(trade_id)
                        other_rows = []
                        r_uuid = supabase_retry(
                            lambda: supabase.table("broker_trades").select("id,user_id,bot_trade_uuid,status").eq("bot_trade_uuid", tid_str).execute()
                        )
                        other_rows.extend((r_uuid.data or []) if r_uuid else [])
                        if not other_rows:
                            r_id = supabase_retry(
                                lambda: supabase.table("broker_trades").select("id,user_id,bot_trade_uuid,status").eq("id", tid_str).execute()
                            )
                            other_rows.extend((r_id.data or []) if r_id else [])
                        if any(str(orow.get("user_id") or "") != str(user_id) for orow in other_rows):
                            return {
                                "ok": False,
                                "user_id": user_id,
                                "trade_id": trade_id,
                                "error": "Unauthorized: trade does not belong to specified client.",
                            }
                    except Exception:
                        pass
                return {
                    "ok": True,
                    "already_closed": True,
                    "user_id": user_id,
                    "message": "No open position found (already closed).",
                }

            target_row = open_rows[0]
            target_id = str(target_row.get("id") or "")
            target_uuid = str(target_row.get("bot_trade_uuid") or target_id)
            opt_sym = target_row.get("symbol") or ""

            existing_exit_oid = str(target_row.get("exit_order_id") or "").strip()
            existing_recon = str(target_row.get("reconciliation_status") or "").upper()
            if existing_exit_oid and existing_exit_oid.lower() not in ("none", "null") and existing_recon == "EXITING":
                st_info = None
                try:
                    st_info = order_manager.get_order_status(user_id, existing_exit_oid)
                except Exception:
                    st_info = None
                st_str = str((st_info or {}).get("status") or "").lower()
                if st_str not in ("rejected", "cancelled", "canceled"):
                    try:
                        broker_sync.reconcile_user_trades(user_id)
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "pending_exit": True,
                        "user_id": user_id,
                        "trade_id": target_row.get("id"),
                        "symbol": opt_sym,
                        "exit_order_id": existing_exit_oid,
                        "error": f"Exit order {existing_exit_oid} already pending broker confirmation — duplicate exit blocked.",
                    }

            with _inflight_exit_lock:
                if (target_id and target_id in _inflight_exit_trade_ids) or (
                    target_uuid and target_uuid in _inflight_exit_trade_ids
                ):
                    return {
                        "ok": False,
                        "user_id": user_id,
                        "trade_id": target_row.get("id"),
                        "symbol": opt_sym,
                        "error": "Exit already in progress for this position.",
                    }
                if target_id:
                    _inflight_exit_trade_ids.add(target_id)
                    registered_keys.append(target_id)
                if target_uuid and target_uuid != target_id:
                    _inflight_exit_trade_ids.add(target_uuid)
                    registered_keys.append(target_uuid)

            with bot_lock:
                bot_entry = running_bots.get(user_id)
                mem_active = bot_entry.get("active_trade") if bot_entry else None
                if mem_active and (
                    (target_uuid and str(mem_active.get("bot_trade_uuid") or "") == target_uuid)
                    or (target_id and str(mem_active.get("db_trade_id") or "") == target_id)
                ):
                    if mem_active.get("exit_in_progress"):
                        return {
                            "ok": False,
                            "user_id": user_id,
                            "trade_id": target_row.get("id"),
                            "symbol": opt_sym,
                            "error": "Exit already in progress for this position.",
                        }
                    mem_active["exit_in_progress"] = True

            t_obj = broker_sync.build_active_trade_from_db_row(user_id, target_row)
            opt_sym = t_obj.get("opt_sym") or opt_sym
            opt_tok = t_obj.get("opt_tok") or ""

        fallback_ltp = None
        try:
            if opt_tok:
                ltp_val = data_fetcher.get_ltp(user_id, "NFO", opt_sym, opt_tok)
                if ltp_val is not None:
                    fallback_ltp = float(ltp_val)
        except Exception:
            pass

        outcome = _execute_exit_trade(
            user_id=user_id,
            active_trade=t_obj,
            reason="ADMIN_EXIT",
            fallback_ltp=fallback_ltp,
        )

        if outcome is True or outcome == "ALREADY_CLOSED":
            try:
                broker_sync.reconcile_user_trades(user_id)
            except Exception:
                pass

            # Re-check DB status (handles partial exit vs full close accurately)
            final_status = "CLOSED"
            final_rem_qty = 0
            try:
                chk_res = supabase_retry(
                    lambda: supabase.table("broker_trades").select("*").eq("id", target_row.get("id")).eq("user_id", user_id).execute()
                )
                if chk_res and chk_res.data:
                    chk_row = chk_res.data[0]
                    final_status = str(chk_row.get("status") or "CLOSED").upper()
                    final_rem_qty = broker_sync._safe_int(
                        chk_row.get("remaining_bot_qty") if chk_row.get("remaining_bot_qty") is not None else chk_row.get("remaining_qty"),
                        0,
                    )
            except Exception:
                pass

            with bot_lock:
                bot_entry = running_bots.get(user_id)
                mem_active = bot_entry.get("active_trade") if bot_entry else None
                if mem_active and (
                    (target_uuid and str(mem_active.get("bot_trade_uuid") or "") == target_uuid)
                    or (target_id and str(mem_active.get("db_trade_id") or "") == target_id)
                ):
                    if final_status == "CLOSED" or final_rem_qty == 0:
                        bot_entry["active_trade"] = None
                        bot_entry["last_trade_closed_at"] = time.time()
                    else:
                        mem_active["trade_qty"] = final_rem_qty
                        mem_active["remaining_bot_qty"] = final_rem_qty
                        mem_active["exit_in_progress"] = False

            add_log(user_id, f"👤 Admin exited position {opt_sym} (status={final_status}, rem={final_rem_qty}; bot remains client-controlled).")
            return {
                "ok": True,
                "already_closed": (outcome == "ALREADY_CLOSED"),
                "partial": (final_status == "OPEN" and final_rem_qty > 0),
                "remaining_qty": final_rem_qty,
                "user_id": user_id,
                "trade_id": target_row.get("id"),
                "symbol": opt_sym,
                "status": final_status,
            }

        with bot_lock:
            bot_entry = running_bots.get(user_id)
            mem_active = bot_entry.get("active_trade") if bot_entry else None
            if mem_active and (
                (target_uuid and str(mem_active.get("bot_trade_uuid") or "") == target_uuid)
                or (target_id and str(mem_active.get("db_trade_id") or "") == target_id)
            ):
                mem_active["exit_in_progress"] = False

        if outcome == "EXIT_PENDING":
            with bot_lock:
                bot_entry = running_bots.get(user_id)
                mem_active = bot_entry.get("active_trade") if bot_entry else None
                if mem_active and (
                    (target_uuid and str(mem_active.get("bot_trade_uuid") or "") == target_uuid)
                    or (target_id and str(mem_active.get("db_trade_id") or "") == target_id)
                ):
                    mem_active["exit_in_progress"] = False
            return {
                "ok": False,
                "pending_exit": True,
                "user_id": user_id,
                "trade_id": target_row.get("id"),
                "symbol": opt_sym,
                "status": "OPEN",
                "reconciliation_status": "EXITING",
                "error": f"Exit order acknowledged by broker for {opt_sym} — awaiting fill confirmation and reconciliation.",
            }

        return {
            "ok": False,
            "user_id": user_id,
            "trade_id": target_row.get("id"),
            "symbol": opt_sym,
            "error": f"Admin exit failed for {opt_sym} — position remains OPEN.",
        }
    finally:
        if registered_keys:
            with _inflight_exit_lock:
                for k in registered_keys:
                    _inflight_exit_trade_ids.discard(k)


def evaluate_index_exit_condition(
    active_trade: dict,
    live_index_ltp: float | None,
    bar_info: dict | None = None,
    ltp_meta: dict | None = None,
    now_ts: float | None = None,
) -> tuple[bool, bool, float | None]:
    """
    Evaluate whether an active trade's Index SL or Index Target has been hit using:
      - live_index_ltp (only when valid, positive, trusted source, received_ts > entry_epoch,
        and age <= LIVE_LTP_MAX_AGE_SECONDS), AND
      - post-entry 1-minute intrabar high/low (only when bar_ts > entry_epoch).
    Returns (index_sl_hit, index_target_hit, trigger_price).
    """
    if not active_trade or str(active_trade.get("status") or "OPEN").upper() != "OPEN":
        return False, False, None

    idx_sl = active_trade.get("index_sl")
    idx_tgt = active_trade.get("index_target")
    if idx_sl is None or idx_tgt is None:
        return False, False, None

    sig_dir = str(active_trade.get("signal_direction") or "PE").upper()
    entry_epoch = float(active_trade.get("entry_epoch") or 0.0)
    cur_ts = float(now_ts if now_ts is not None else time.time())
    max_age_sec = float(getattr(config, "LIVE_LTP_MAX_AGE_SECONDS", 5.0))

    live_idx: float | None = None
    if live_index_ltp is not None and float(live_index_ltp) > 0:
        if ltp_meta is None:
            live_idx = float(live_index_ltp)
        else:
            recv_ts = float(ltp_meta.get("received_ts") or 0.0)
            source = str(ltp_meta.get("source") or "none")
            fresh_status = str(ltp_meta.get("freshness_status") or "UNAVAILABLE")
            idx_name = str(active_trade.get("index_name") or ltp_meta.get("index") or "NIFTY")
            age_sec = (cur_ts - recv_ts) if recv_ts > 0 else float("inf")
            if source not in getattr(data_fetcher, "TRUSTED_LIVE_LTP_SOURCES", {"tradejini_broker"}):
                logging.warning(
                    f"[EXIT_REJECTED_STALE_LTP] index={idx_name} ltp={live_index_ltp} "
                    f"reason=untrusted_source source={source}"
                )
            elif recv_ts <= entry_epoch:
                logging.warning(
                    f"[EXIT_REJECTED_PRE_ENTRY_LTP] index={idx_name} ltp={live_index_ltp} "
                    f"received_ts={recv_ts:.3f} <= entry_epoch={entry_epoch:.3f}"
                )
            elif fresh_status == "STALE" or age_sec > max_age_sec:
                logging.warning(
                    f"[EXIT_REJECTED_STALE_LTP] index={idx_name} ltp={live_index_ltp} "
                    f"received_ts={recv_ts:.3f} age_ms={round(age_sec * 1000.0, 1)} "
                    f"freshness={fresh_status} limit_s={max_age_sec}"
                )
            else:
                live_idx = float(live_index_ltp)

    post_high = None
    post_low = None
    if isinstance(bar_info, dict) and float(bar_info.get("bar_ts") or 0.0) > entry_epoch:
        trade_idx_up = str(active_trade.get("index_name") or "").upper().strip()
        bar_idx_up = str(bar_info.get("index") or "").upper().strip()
        bar_updated_at = bar_info.get("updated_at")
        bar_age_sec = (cur_ts - float(bar_updated_at)) if bar_updated_at is not None else None
        feed_is_stale = (
            ltp_meta is not None
            and (
                str(ltp_meta.get("freshness_status") or "UNAVAILABLE") == "STALE"
                or str(ltp_meta.get("source") or "none") not in getattr(data_fetcher, "TRUSTED_LIVE_LTP_SOURCES", {"tradejini_broker"})
            )
        )
        if bar_idx_up and trade_idx_up and bar_idx_up != trade_idx_up:
            logging.warning(f"[EXIT_REJECTED_BAR_INDEX_MISMATCH] trade_idx={trade_idx_up} bar_idx={bar_idx_up}")
        elif feed_is_stale:
            logging.warning(f"[EXIT_REJECTED_STALE_BAR] index={trade_idx_up or 'UNKNOWN'} reason=feed_stale_or_untrusted")
        elif bar_age_sec is not None and bar_age_sec > max_age_sec:
            logging.warning(
                f"[EXIT_REJECTED_STALE_BAR] index={trade_idx_up or 'UNKNOWN'} age_ms={round(bar_age_sec * 1000.0, 1)} limit_s={max_age_sec}"
            )
        else:
            post_high = float(bar_info["high"]) if bar_info.get("high") is not None else None
            post_low = float(bar_info["low"]) if bar_info.get("low") is not None else None

    if live_idx is None and post_high is None and post_low is None:
        return False, False, None

    if sig_dir == "CE":
        sl_hit = (live_idx is not None and live_idx <= float(idx_sl)) or (
            post_low is not None and post_low <= float(idx_sl)
        )
        tgt_hit = (live_idx is not None and live_idx >= float(idx_tgt)) or (
            post_high is not None and post_high >= float(idx_tgt)
        )
        ref_px = post_low if (sl_hit and post_low is not None and post_low <= float(idx_sl)) else (
            post_high if (tgt_hit and post_high is not None and post_high >= float(idx_tgt)) else live_idx
        )
    else:
        sl_hit = (live_idx is not None and live_idx >= float(idx_sl)) or (
            post_high is not None and post_high >= float(idx_sl)
        )
        tgt_hit = (live_idx is not None and live_idx <= float(idx_tgt)) or (
            post_low is not None and post_low <= float(idx_tgt)
        )
        ref_px = post_high if (sl_hit and post_high is not None and post_high >= float(idx_sl)) else (
            post_low if (tgt_hit and post_low is not None and post_low <= float(idx_tgt)) else live_idx
        )

    if sl_hit or tgt_hit:
        tag = "INDEX_TARGET_HIT" if tgt_hit else "INDEX_SL_HIT"
        recv_ts = float(ltp_meta.get("received_ts") or 0.0) if ltp_meta else 0.0
        age_ms = round((cur_ts - recv_ts) * 1000.0, 1) if recv_ts > 0 else None
        src = str(ltp_meta.get("source") or "bar") if ltp_meta else "direct"
        logging.info(
            f"[{tag}] dir={sig_dir} ref_px={ref_px} sl={idx_sl} tgt={idx_tgt} "
            f"received_ts={recv_ts:.3f} age_ms={age_ms} source={src}"
        )

    return sl_hit, tgt_hit, ref_px


def _check_and_handle_option_protective_sl(user_id: str, active_trade: dict, trade_mode: str) -> bool:
    """
    Monitor independent Option Protective SL when sl_protection_mode == 'OPTION_SL_PROTECTION'.
    Returns True if the position was closed/exited by the protective SL, False otherwise.
    """
    prot_mode = normalize_sl_protection_mode(active_trade.get("sl_protection_mode"))
    prot_opt_sl = active_trade.get("protective_option_sl") or active_trade.get("option_sl")
    if prot_mode != "OPTION_SL_PROTECTION" or not prot_opt_sl or float(prot_opt_sl) <= 0:
        return False

    sl_order_id = active_trade.get("sl_order_id")
    current_opt_ltp_raw = data_fetcher.get_ltp(
        user_id, "NFO", active_trade["opt_sym"], active_trade["opt_tok"]
    )
    current_opt_ltp = float(current_opt_ltp_raw) if current_opt_ltp_raw is not None else None
    sl_breached = (
        (current_opt_ltp >= float(prot_opt_sl) if trade_mode == "SELLER" else current_opt_ltp <= float(prot_opt_sl))
        if current_opt_ltp is not None else False
    )

    if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
        sl_order_details = order_manager.get_order_status(user_id, sl_order_id)
        if sl_order_details:
            status = str(sl_order_details.get("status", "")).lower()
            if status in ("complete", "completed", "executed"):
                broker_sync.register_bot_exit_order(user_id, sl_order_id, "OPTION_SL_HIT")
                sync_res = broker_sync.reconcile_user_trades(user_id)
                if sync_res.get("ok"):
                    sl_fill_price = float(sl_order_details.get("avgPrice") or sl_order_details.get("price") or prot_opt_sl)
                    add_log(user_id, f"🛑 Protective Option SL filled at ₹{sl_fill_price:.2f}!")
                    return True
            elif status in ("rejected", "cancelled", "canceled") and sl_breached:
                add_log(user_id, f"⚠️ Protective SL order was {status.upper()}! Placing emergency market exit at ₹{current_opt_ltp:.2f}...")
                exit_outcome = _execute_exit_trade(
                    user_id=user_id,
                    active_trade=active_trade,
                    reason="OPTION_SL_HIT",
                    fallback_ltp=current_opt_ltp,
                )
                if exit_outcome == "ALREADY_CLOSED":
                    broker_sync.reconcile_user_trades(user_id)
                    return True
                return bool(exit_outcome)
    elif sl_breached:
        add_log(user_id, f"🛑 Option price hit Protective SL ₹{current_opt_ltp:.2f} (SL: ₹{float(prot_opt_sl):.2f}). Placing market exit...")
        exit_outcome = _execute_exit_trade(
            user_id=user_id,
            active_trade=active_trade,
            reason="OPTION_SL_HIT",
            fallback_ltp=current_opt_ltp,
        )
        if exit_outcome == "ALREADY_CLOSED":
            broker_sync.reconcile_user_trades(user_id)
            return True
        return bool(exit_outcome)

    return False


def get_trades_count_today(user_id: str) -> int:
    """
    Count today's (IST) executed trades for `user_id` from Supabase `broker_trades`
    so MAX_TRADES_PER_DAY persists across bot/server restarts.
    """
    try:
        from supabase_client import supabase, supabase_retry
        ist_now = datetime.datetime.now(config.TIMEZONE)
        ist_midnight = ist_now.replace(hour=0, minute=0, second=0, microsecond=0)
        utc_start_iso = ist_midnight.astimezone(datetime.timezone.utc).isoformat()
        res = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("id, exit_reason")
            .eq("user_id", user_id)
            .gte("created_at", utc_start_iso)
            .execute()
        )
        rows = (res.data or []) if res else []
        return sum(
            1 for r in rows
            if str(r.get("exit_reason") or "").upper() != "ENTRY_REJECTED"
        )
    except Exception as exc:
        logging.warning(f"[DAILY LIMIT] Failed querying today's trade count for {user_id}: {exc}")
        return 0


def discard_open_trade_signals(
    user_index: str,
    enabled_strategies: list[str],
    last_processed_signal_times: dict[str, float],
    max_signal_ts: float | None = None,
) -> None:
    """
    Mark any central signal generated before or during an OPEN trade as already processed
    for each enabled strategy so it cannot execute late after the trade closes.
    When `max_signal_ts` is provided, signals generated strictly after `max_signal_ts`
    (i.e. genuinely fresh post-closure signals) are preserved.
    """
    index_signals = data_fetcher.SHARED_SIGNALS.get(user_index, {})
    if not isinstance(index_signals, dict):
        return
    for sig_strat in enabled_strategies:
        sig = index_signals.get(sig_strat)
        if not isinstance(sig, dict) or sig.get("timestamp") is None:
            continue
        sig_ts = float(sig["timestamp"])
        if max_signal_ts is not None and sig_ts > float(max_signal_ts):
            continue
        prev_ts = float(last_processed_signal_times.get(sig_strat, 0.0))
        if sig_ts > prev_ts:
            last_processed_signal_times[sig_strat] = sig_ts


def is_signal_eligible_for_entry(
    sig_strat: str,
    signal: dict | None,
    last_processed_signal_times: dict[str, float],
    now_ts: float | None = None,
) -> tuple[bool, str | None]:
    """
    Check whether a central signal for `sig_strat` is newer than the last
    processed/discarded timestamp for that strategy and within the 60s freshness window.
    """
    if not isinstance(signal, dict) or signal.get("timestamp") is None:
        return False, None
    sig_ts = float(signal["timestamp"])
    prev_ts = float(last_processed_signal_times.get(sig_strat, 0.0))
    if sig_ts <= prev_ts:
        return False, None
    cur_ts = float(now_ts if now_ts is not None else time.time())
    if cur_ts - sig_ts >= 60:
        return False, "stale"
    return True, None


def _run_bot_logic(user_config: dict) -> None:
    user_id     = user_config.get("user_id")
    user_index  = user_config.get("index", "NIFTY")
    user_strategy = normalize_strategy_selection(user_config.get("strategy", "strategy_two"))
    enabled_strategies = get_enabled_strategies(user_strategy)
    user_mode   = user_config.get("mode", "default")
    trading_mode = normalize_trading_mode(user_config.get("trading_mode") or get_user_trading_mode(user_id))
    user_sl     = int(user_config.get("sl", 10))
    user_target = int(user_config.get("target", 20))
    user_lots   = int(user_config.get("lots", 1))
    risk_reward_ratio, _ = parse_risk_reward_ratio(user_config.get("risk_reward_ratio"))
    sl_protection_mode = normalize_sl_protection_mode(user_config.get("sl_protection_mode"))
    lot_size_used = order_manager.get_lot_size_for_symbol(user_index)
    trade_qty   = user_lots * lot_size_used

    if user_strategy == "strategy_one":
        strat_display_name = "Strategy One"
    elif user_strategy == "strategy_two":
        strat_display_name = "Strategy Two"
    elif user_strategy == "strategy_three":
        strat_display_name = "Strategy Three"
    elif user_strategy == "strategy_two_and_three":
        strat_display_name = "Strategy 2 + Strategy 3"
    else:
        strat_display_name = user_strategy

    print(f"[RUNNING] Bot active for user: {user_id} | index: {user_index} | strat: {strat_display_name} | mode: {trading_mode} | lots: {user_lots}")
    logging.info(f"Initiating {user_index} {strat_display_name} ({trading_mode}) Bot for user {user_id}...")

    # ── Fetch broker session ──────────────────────────────────
    add_log(user_id, "Fetching broker session...")
    broker_ctx = get_user_session(user_id)
    if not broker_ctx:
        add_log(user_id, "ERROR: No active broker session found. Please reconnect broker.")
        return

    # Ensure engines are started
    data_fetcher.start_market_data_engine()
    broker_sync.start_broker_sync_engine()

    # ── Wait for Central Market Data Engine to initialize cache ────────────────
    add_log(user_id, "Connecting to Central Market Data cache...")
    while True:
        if user_config.get("stop_requested"):
            return

        global_df = data_fetcher.MARKET_DATA_CACHE.get(user_index)
        if global_df is not None and len(global_df) > 0:
            break
        # If there is a recovered active trade, proceed immediately to monitor it even if yfinance is initializing
        if user_config.get("recovered_active_trade") is not None:
            break
        add_log(user_id, "Waiting for central cache initialization...")
        time.sleep(2)

    active_trade = user_config.get("recovered_active_trade")
    if active_trade is not None:
        add_log(
            user_id,
            f"🔄 Recovered open {active_trade.get('trading_mode', trading_mode)} trade: "
            f"{active_trade['opt_sym']} qty={active_trade['trade_qty']} entry=₹{active_trade['entry_price']:.2f}",
        )
    else:
        add_log(user_id, f"[BOT] Started for user {user_id} ({trading_mode} MODE)")
        add_log(user_id, "[BOT] Waiting for market conditions...")

    startup_signal_ts = time.time()
    last_processed_signal_times: dict[str, float] = {
        s: startup_signal_ts for s in enabled_strategies
    }
    trades_date          = datetime.datetime.now(config.TIMEZONE).date()
    trades_today         = get_trades_count_today(user_id)
    if trades_today > 0:
        add_log(user_id, f"📊 Restored daily trade count: {trades_today}/{config.MAX_TRADES_PER_DAY} used today.")
    last_log_time        = 0
    last_candle_time     = None
    eod_squared_off      = False   # Prevents duplicate EOD exits
    max_trades_logged    = False

    EOD_SQUAREOFF_TIME = datetime.time(15, 10)  # 3:10 PM IST

    while True:
        # ── Stop check (user-initiated) ──────────────────────────────────
        if user_config.get("stop_requested"):
            add_log(user_id, "Bot stopped by user request.")
            break

        # ── Centralized user safety status check (non-blocking while active_trade is open) ──
        import session_manager
        status_row = session_manager.get_cached_user_status(user_id)
        if active_trade is not None and status_row is not None and status_row.get("status"):
            acct_status = str(status_row.get("status")).strip().lower()
        else:
            acct_status = session_manager.get_account_status(user_id)
            status_row = session_manager.get_cached_user_status(user_id)
        if acct_status != "approved":
            add_log(user_id, f"🚫 Account status is '{acct_status}' — bot terminating.")
            break
        if status_row is not None and not status_row.get("bot_running", True):
            add_log(user_id, "⏹️ bot_running=False detected in DB — stopping.")
            break

        ist_now      = datetime.datetime.now(config.TIMEZONE)
        market_start = ist_now.replace(hour=9,  minute=15, second=0, microsecond=0)
        market_end   = ist_now.replace(hour=15, minute=30, second=0, microsecond=0)

        if ist_now < market_start or ist_now > market_end:
            if ist_now > market_end:
                add_log(user_id, "Market closed. Waiting for next session...")
                time.sleep(60)
                continue
            if ist_now < market_start:
                eod_squared_off = False
            time.sleep(30)
            continue

        # Sync local active_trade reference with broker_sync updates (manual/partial exits)
        with bot_lock:
            if user_id in running_bots:
                synced_active = running_bots[user_id].get("active_trade")
                closed_at_ts = running_bots[user_id].get("last_trade_closed_at")
                if synced_active is None and active_trade is not None:
                    active_trade = None
                    clear_setup(user_id)
                    discard_open_trade_signals(
                        user_index,
                        enabled_strategies,
                        last_processed_signal_times,
                        max_signal_ts=closed_at_ts,
                    )
                elif synced_active is not None:
                    active_trade = synced_active

        # ── EOD Square-off at 3:10 PM IST (Persistent + In-Memory) ────
        if ist_now.time() >= EOD_SQUAREOFF_TIME and not eod_squared_off:
            eod_trades: list[dict] = []
            seen_ids: set[str] = set()
            if active_trade is not None:
                eod_trades.append(active_trade)
                if active_trade.get("db_trade_id"):
                    seen_ids.add(str(active_trade["db_trade_id"]))

            try:
                from supabase_client import supabase, supabase_retry
                open_res = supabase_retry(
                    lambda: supabase.table("broker_trades")
                    .select("*")
                    .eq("user_id", user_id)
                    .eq("status", "OPEN")
                    .execute()
                )
                for row in (open_res.data or []) if open_res else []:
                    rem_b = broker_sync._safe_int(
                        row.get("remaining_bot_qty") if row.get("remaining_bot_qty") is not None else row.get("remaining_qty"),
                        0,
                    )
                    if rem_b <= 0:
                        continue
                    rid = str(row.get("id") or "")
                    if rid and rid in seen_ids:
                        continue
                    built = broker_sync.build_active_trade_from_db_row(user_id, row)
                    eod_trades.append(built)
                    if rid:
                        seen_ids.add(rid)
            except Exception as eod_exc:
                logging.error(f"[EOD] Failed querying persistent open trades for {user_id}: {eod_exc}")

            if eod_trades:
                add_log(user_id, f"⏰ 3:10 PM Auto Exit Triggered ({len(eod_trades)} open bot trade(s))")
                all_closed = True
                for t_eod in eod_trades:
                    current_ltp = data_fetcher.get_ltp(
                        user_id, "NFO", t_eod["opt_sym"], t_eod["opt_tok"]
                    )
                    exit_outcome = _execute_exit_trade(
                        user_id=user_id,
                        active_trade=t_eod,
                        reason="AUTO_310_EXIT",
                        fallback_ltp=float(current_ltp) if current_ltp else None,
                    )
                    if exit_outcome == "ALREADY_CLOSED":
                        broker_sync.reconcile_user_trades(user_id)
                        exit_outcome = True
                    if exit_outcome is not True:
                        all_closed = False

                if all_closed:
                    eod_squared_off = True
                    if active_trade is not None:
                        closed_at_ts = time.time()
                        active_trade = None
                        with bot_lock:
                            if user_id in running_bots:
                                running_bots[user_id]["active_trade"] = None
                                running_bots[user_id]["last_trade_closed_at"] = closed_at_ts
                        discard_open_trade_signals(
                            user_index,
                            enabled_strategies,
                            last_processed_signal_times,
                            max_signal_ts=closed_at_ts,
                        )
                    add_log(user_id, "🛑 Trade Exited (EOD Square-off)")
                    clear_setup(user_id)
                else:
                    time.sleep(5)
                    continue
            else:
                eod_squared_off = True
                add_log(user_id, "⏰ 3:10 PM — No open position. EOD check done.")

        if ist_now.date() != trades_date:
            trades_date = ist_now.date()
            trades_today = get_trades_count_today(user_id)
            max_trades_logged = False

        if trades_today >= config.MAX_TRADES_PER_DAY and active_trade is None:
            if not max_trades_logged:
                add_log(
                    user_id,
                    f"Max trades ({config.MAX_TRADES_PER_DAY}) reached for today. New entries paused until next trading day.",
                )
                max_trades_logged = True
            time.sleep(2)
            continue

        # ── Update Candle Data ──────
        global_df = data_fetcher.MARKET_DATA_CACHE.get(user_index)
        s2_like_strat = "strategy_two" if user_strategy in ("strategy_two", "strategy_two_and_three") else user_strategy
        setup = data_fetcher.SHARED_SETUPS.get(user_index, {}).get(s2_like_strat)

        if user_strategy in ["strategy_one", "strategy_two", "strategy_two_and_three"] and global_df is not None and not global_df.empty:
            latest = global_df.iloc[-1]
            s_time = setup['time'] if setup else (latest['timestamp_ist'] if 'timestamp_ist' in latest else global_df.index[-1])

            if s_time != last_candle_time:
                last_candle_time = s_time
                t_str = s_time.strftime('%H:%M') if hasattr(s_time, 'strftime') else str(s_time)

                had_old_setup = get_setup(user_id) is not None
                if had_old_setup:
                    add_log(user_id, f"♻️ Previous setup invalidated — new candle formed", category="STRATEGY_2" if s2_like_strat == "strategy_two" else "SYSTEM", strategy=s2_like_strat)

                clear_setup(user_id)

                c_win = config.format_candle_window_ist(s_time, 5)
                c_open = float(latest['open'])
                c_high = float(latest['high'])
                c_low = float(latest['low'])
                c_close = float(latest['close'])
                c_ema = float(latest['EMA5'])
                c_range = round(c_high - c_low, 2)
                max_rng = float(getattr(strategy_two, "MAX_CANDLE_SIZE", 25.0))
                ema_ok = c_low > c_ema
                size_ok = c_range <= max_rng

                if s2_like_strat == "strategy_two":
                    reasons_list = []
                    if not ema_ok:
                        reasons_list.append(f"Candle low {c_low:.2f} <= EMA5 {c_ema:.2f}")
                    if not size_ok:
                        reasons_list.append(f"Candle range {c_range:.2f} exceeds maximum allowed range {max_rng:.2f}")
                    eval_res = "ACCEPTED" if (ema_ok and size_ok and setup is not None) else "REJECTED"
                    reason_str = (
                        f"Low {c_low:.2f} > EMA5 {c_ema:.2f} and range {c_range:.2f} <= {max_rng:.2f}"
                        if eval_res == "ACCEPTED"
                        else ("; ".join(reasons_list) if reasons_list else "Setup expired or unavailable")
                    )
                    add_log(
                        user_id,
                        f"[STRATEGY_2][CANDLE_EVALUATION]\n"
                        f"Client: {user_id}\n"
                        f"Index: {user_index}\n"
                        f"Candle Time: {c_win}\n"
                        f"Open: {c_open:.2f} | High: {c_high:.2f} | Low: {c_low:.2f} | Close: {c_close:.2f}\n"
                        f"Candle Range: {c_range:.2f} | Maximum Allowed Range: {max_rng:.2f}\n"
                        f"EMA5: {c_ema:.2f}\n"
                        f"EMA Condition: {'PASSED' if ema_ok else 'FAILED'}\n"
                        f"Candle Size Condition: {'PASSED' if size_ok else 'FAILED'}\n"
                        f"RESULT: {eval_res}\n"
                        f"REASON: {reason_str}",
                        level=eval_res,
                        category="STRATEGY_2",
                        strategy="strategy_two",
                    )
                    if setup:
                        set_setup(user_id, setup)
                        add_log(
                            user_id,
                            f"[STRATEGY_2][ACCEPTED] Valid setup detected ({c_win}) — Waiting for breakdown below {setup['low']:.2f}",
                            level="ACCEPTED",
                            category="STRATEGY_2",
                            strategy="strategy_two",
                        )
                else:
                    add_log(
                        user_id,
                        f"[{strat_display_name.upper()}] CANDLE DATA\n"
                        f"Index: {user_index}\n"
                        f"Candle Time: {c_win}\n"
                        f"Timeframe: 5 Minutes | Status: COMPLETED\n"
                        f"Open: {c_open:.2f} | High: {c_high:.2f} | Low: {c_low:.2f} | Close: {c_close:.2f}\n"
                        f"EMA5: {c_ema:.2f}",
                    )
                    if setup:
                        set_setup(user_id, setup)
                        add_log(user_id, f"🧠 Setup detected ({c_win}) — Waiting for breakdown below {setup['low']:.2f}")
                    else:
                        rej_reason = "Low <= EMA5" if not ema_ok else "Candle size > 25.00 pts"
                        add_log(user_id, f"❌ [{strat_display_name.upper()}] Setup Rejected ({c_win}) — Reason: {rej_reason}")

        setup = get_setup(user_id)

        # ── Expire stale setup (next 5m candle window = 605s) ───
        if setup and user_strategy in ["strategy_one", "strategy_two", "strategy_two_and_three"]:
            s_time_dt = setup['time']
            time_diff = (ist_now.replace(tzinfo=None) - s_time_dt.replace(tzinfo=None)).total_seconds()
            if time_diff > 605:
                add_log(user_id, "♻️ Setup expired — trigger candle ended without breakdown", level="WARNING", category="STRATEGY_2" if s2_like_strat == "strategy_two" else "SYSTEM", strategy=s2_like_strat)
                clear_setup(user_id)
                setup = None
            elif s2_like_strat == "strategy_two" and active_trade is None:
                now_mono = time.monotonic()
                last_s2_wait = float(running_bots.get(user_id, {}).get("_last_s2_wait_log_ts") or 0.0)
                if now_mono - last_s2_wait >= 15.0:
                    if user_id in running_bots:
                        running_bots[user_id]["_last_s2_wait_log_ts"] = now_mono
                    snap = data_fetcher.get_live_index_ltp_snapshot(user_index)
                    cur_ltp = snap.get("ltp")
                    is_fresh, fresh_msg = data_fetcher.is_market_data_fresh(user_index)
                    ltp_txt = f"{float(cur_ltp):.2f}" if cur_ltp is not None else "UNAVAILABLE"
                    add_log(
                        user_id,
                        f"[STRATEGY_2][WAITING] Setup High={setup['high']:.2f} | Setup Low={setup['low']:.2f} | "
                        f"EMA5={setup['ema']:.2f} | Breakdown Level=<{setup['low']:.2f} | "
                        f"Latest LTP={ltp_txt} | Fresh={'YES' if is_fresh else f'NO ({fresh_msg})'} | Triggered=NO",
                        level="INFO" if is_fresh else "WARNING",
                        category="STRATEGY_2",
                        strategy="strategy_two",
                    )

        # ── Open trade monitoring ──────────────────────────────
        if active_trade is not None:
            discard_open_trade_signals(
                user_index,
                enabled_strategies,
                last_processed_signal_times,
            )
            if active_trade.get("needs_emergency_flatten"):
                add_log(user_id, f"🚨 Retrying emergency flatten for unprotected position {active_trade['opt_sym']}...")
                opt_ltp_now = data_fetcher.get_ltp(user_id, "NFO", active_trade["opt_sym"], active_trade["opt_tok"])
                exit_outcome = _execute_exit_trade(
                    user_id=user_id,
                    active_trade=active_trade,
                    reason="PROTECTIVE_SL_FAILED",
                    fallback_ltp=float(opt_ltp_now) if opt_ltp_now else None,
                )
                if exit_outcome == "ALREADY_CLOSED":
                    broker_sync.reconcile_user_trades(user_id)
                    exit_outcome = True
                if exit_outcome:
                    closed_at_ts = time.time()
                    active_trade = None
                    with bot_lock:
                        if user_id in running_bots:
                            running_bots[user_id]["active_trade"] = None
                            running_bots[user_id]["last_trade_closed_at"] = closed_at_ts
                    discard_open_trade_signals(
                        user_index,
                        enabled_strategies,
                        last_processed_signal_times,
                        max_signal_ts=closed_at_ts,
                    )
                    clear_setup(user_id)
                else:
                    time.sleep(2)
                continue

            trade_mode = normalize_trading_mode(active_trade.get("trading_mode") or trading_mode)

            # Common Index-Based Exit Monitoring (Index SL + Index Target + Post-Entry Intrabar High/Low)
            # + Optional Independent Option Protective SL Monitoring (applies to Strategy 1, 2 & 3)
            ltp_snap = data_fetcher.get_live_index_ltp_snapshot(user_index)
            live_index_ltp = ltp_snap.get("ltp")
            bar_info = data_fetcher.MARKET_BAR_CACHE.get(user_index)
            idx_sl = active_trade.get("index_sl")
            idx_tgt = active_trade.get("index_target")

            index_sl_hit, index_target_hit, live_idx = evaluate_index_exit_condition(
                active_trade, live_index_ltp, bar_info, ltp_meta=ltp_snap
            )
            if idx_sl is not None and idx_tgt is not None and (index_target_hit or index_sl_hit):
                exit_reason = "INDEX_TARGET_HIT" if index_target_hit else "INDEX_SL_HIT"
                emoji = "🎯" if index_target_hit else "🛑"
                ref_val = float(live_idx) if live_idx is not None else 0.0
                add_log(
                    user_id,
                    f"{emoji} {exit_reason}: {user_index} LTP/Bar={ref_val:.2f} "
                    f"(SL={float(idx_sl):.2f}, Target={float(idx_tgt):.2f}). Closing option {active_trade['opt_sym']}...",
                )
                opt_ltp_now = data_fetcher.get_ltp(user_id, "NFO", active_trade["opt_sym"], active_trade["opt_tok"])
                exit_outcome = _execute_exit_trade(
                    user_id=user_id,
                    active_trade=active_trade,
                    reason=exit_reason,
                    fallback_ltp=float(opt_ltp_now) if opt_ltp_now else None,
                )
                if exit_outcome == "ALREADY_CLOSED":
                    broker_sync.reconcile_user_trades(user_id)
                    exit_outcome = True
                if exit_outcome:
                    closed_at_ts = time.time()
                    active_trade = None
                    with bot_lock:
                        if user_id in running_bots:
                            running_bots[user_id]["active_trade"] = None
                            running_bots[user_id]["last_trade_closed_at"] = closed_at_ts
                    discard_open_trade_signals(
                        user_index,
                        enabled_strategies,
                        last_processed_signal_times,
                        max_signal_ts=closed_at_ts,
                    )
                    add_log(user_id, "🛑 Trade Exited")
                    clear_setup(user_id)
                continue

            if _check_and_handle_option_protective_sl(user_id, active_trade, trade_mode):
                closed_at_ts = time.time()
                active_trade = None
                with bot_lock:
                    if user_id in running_bots:
                        running_bots[user_id]["active_trade"] = None
                        running_bots[user_id]["last_trade_closed_at"] = closed_at_ts
                discard_open_trade_signals(
                    user_index,
                    enabled_strategies,
                    last_processed_signal_times,
                    max_signal_ts=closed_at_ts,
                )
                add_log(user_id, "🛑 Trade Exited")
                clear_setup(user_id)
                continue

            time.sleep(1)
            continue

        # ── Entry phase (triggered by central signals across enabled strategies) ──
        if active_trade is None:
            for sig_strat in enabled_strategies:
                signal = data_fetcher.SHARED_SIGNALS.get(user_index, {}).get(sig_strat)
                if sig_strat in ("strategy_one", "strategy_two") and setup:
                    shared_setup = data_fetcher.SHARED_SETUPS.get(user_index, {}).get(sig_strat)
                    s_time_dt = setup['time']
                    setup_age = (ist_now.replace(tzinfo=None) - s_time_dt.replace(tzinfo=None)).total_seconds()
                    has_pending_signal = (
                        signal is not None
                        and signal.get("timestamp") is not None
                        and float(signal["timestamp"]) > last_processed_signal_times.get(sig_strat, startup_signal_ts)
                    )
                    if (shared_setup is None and not has_pending_signal) or setup_age > 605:
                        clear_setup(user_id)
                        setup = None
                        add_log(user_id, "♻️ Setup expired — trigger candle ended without breakdown")
                    elif time.time() - last_log_time > 300:
                        add_log(user_id, f"🧠 Active Setup:\nWatching breakdown below {setup['low']:.2f}")
                        add_log(user_id, "⏳ Monitoring price...")
                        last_log_time = time.time()
                elif (time.time() - last_log_time > 300):
                    fresh, fresh_reason = data_fetcher.is_market_data_fresh(user_index)
                    if not fresh:
                        add_log(user_id, f"⚠️ Market data stale ({fresh_reason}) — waiting for fresh candles...")
                    else:
                        add_log(user_id, f"⏳ Monitoring {strat_display_name} — waiting for next completed 5m candle...")
                    last_log_time = time.time()

                sig_ok, sig_reason = is_signal_eligible_for_entry(
                    sig_strat, signal, last_processed_signal_times
                )
                if not sig_ok:
                    continue

                ist_now = datetime.datetime.now(config.TIMEZONE)
                if not (datetime.time(9, 40) <= ist_now.time() < datetime.time(15, 0)):
                    add_log(user_id, f"⚠️ Ignored {sig_strat} signal at {ist_now.strftime('%H:%M:%S')} - outside 9:40 AM - 3:00 PM trading window.")
                    last_processed_signal_times[sig_strat] = float(signal["timestamp"])
                    continue

                last_processed_signal_times[sig_strat] = float(signal["timestamp"])
                t0_perf = time.perf_counter()
                client_start_ist = config.format_ist_hms_ms()
                sig_ts_ist = config.format_ist_hms_ms(signal.get("timestamp"))

                # Always re-read latest user config values
                trading_mode = normalize_trading_mode(user_config.get("trading_mode") or get_user_trading_mode(user_id))
                risk_reward_ratio, _ = parse_risk_reward_ratio(user_config.get("risk_reward_ratio"))
                sl_protection_mode = normalize_sl_protection_mode(user_config.get("sl_protection_mode"))
                lot_size_used = order_manager.get_lot_size_for_symbol(user_index)
                trade_qty = user_lots * lot_size_used

                if sig_strat == "strategy_three":
                    import strategy_three
                    index_ltp = float(signal["entry_price"])
                    sig_dir = str(signal.get("signal_type") or signal.get("direction") or "CE").upper()
                    pat_high = float(signal["pattern_high"])
                    pat_low = float(signal["pattern_low"])
                    pat_name = signal.get("pattern_name") or "Pattern"

                    sl_price, target_price, sl_points, target_points, s3_err = strategy_three.calculate_strategy_three_sl_and_target(
                        signal_direction=sig_dir,
                        entry_index_price=index_ltp,
                        pattern_high=pat_high,
                        pattern_low=pat_low,
                        risk_reward_ratio=risk_reward_ratio,
                        sl_high=signal.get("sl_high"),
                        sl_low=signal.get("sl_low"),
                    )
                    if s3_err:
                        add_log(user_id, f"⚠️ Strategy Three ({pat_name}) rejected: {s3_err}")
                        clear_setup(user_id)
                        continue

                    add_log(
                        user_id,
                        f"🔥 Strategy Three {pat_name} ({sig_dir}) breakout at {index_ltp:.2f} | "
                        f"SL={sl_price:.2f} (1pt buffer) | Target={target_price:.2f} ({risk_reward_ratio})",
                    )
                    opt_start_ist = config.format_ist_hms_ms()
                    logging.info(f"[OPTION_SELECTION_STARTED] user={user_id} index={user_index} strat=strategy_three mode={trading_mode}")
                    opt_tok, opt_sym, option_ltp, target_opt_type, sig_dir, expiry = resolve_option_for_mode(
                        user_id, signal, user_index, trading_mode, min_premium=180.0, max_premium=250.0
                    )
                    opt_end_ist = config.format_ist_hms_ms()
                    logging.info(f"[OPTION_SELECTED] User={user_id} Mode={trading_mode} Token={opt_tok} Symbol={opt_sym} LTP={option_ltp} Expiry={expiry}")
                    s3_setup = {
                        "high": pat_high,
                        "low": pat_low,
                        "sl_high": signal.get("sl_high", pat_high),
                        "sl_low": signal.get("sl_low", pat_low),
                        "candle_size": abs(pat_high - pat_low),
                    }
                    if opt_tok and option_ltp:
                        new_trade = _execute_entry_trade(
                            user_id=user_id,
                            user_index=user_index,
                            user_strategy="strategy_three",
                            user_mode=user_mode,
                            trading_mode=trading_mode,
                            user_sl=user_sl,
                            user_target=user_target,
                            trade_qty=trade_qty,
                            opt_tok=opt_tok,
                            opt_sym=opt_sym,
                            option_ltp=float(option_ltp),
                            target_opt_type=target_opt_type,
                            signal_direction=sig_dir,
                            strat_entry_price=index_ltp,
                            strat_sl_price=sl_price,
                            strat_target_price=target_price,
                            setup=s3_setup,
                            place_broker_sl=False,
                            expiry=expiry,
                            lots=user_lots,
                            lot_size_used=lot_size_used,
                            risk_reward_ratio=risk_reward_ratio,
                            sl_protection_mode="INDEX_ONLY",
                            fallback_candle_range=abs(pat_high - pat_low),
                            latency_ctx={
                                "t0_perf": t0_perf,
                                "breakout_to_signal_ms": signal.get("breakout_to_signal_ms", "—"),
                                "signal_ts_ist": sig_ts_ist,
                                "client_start_ist": client_start_ist,
                                "opt_start_ist": opt_start_ist,
                                "opt_end_ist": opt_end_ist,
                            },
                        )
                        if new_trade:
                            active_trade = new_trade
                            with bot_lock:
                                if user_id in running_bots:
                                    running_bots[user_id]["active_trade"] = active_trade
                            add_log(user_id, "✅ Strategy Three Trade Entered")
                            trades_today += 1
                            clear_setup(user_id)
                            break
                        else:
                            clear_setup(user_id)
                    else:
                        add_log(user_id, f"❌ No eligible {target_opt_type} option contract in ₹180–₹250 for Strategy Three — skipping trade")
                        clear_setup(user_id)
                else:
                    setup = signal["setup"]
                    index_ltp = signal["entry_price"]
                    add_log(user_id, f"🔥 Breakdown triggered at {index_ltp:.2f} ({trading_mode} MODE)")

                    candle_range = setup["high"] - setup["low"]
                    if candle_range <= 0:
                        add_log(user_id, "⚠️ Warning: invalid candle range. Skipping.")
                        clear_setup(user_id)
                    else:
                        entry_price = setup["low"]
                        sl_price, target_price, sl_points, target_points = calculate_index_sl_and_target(
                            user_strategy=sig_strat,
                            setup=setup,
                            entry_price=entry_price,
                            risk_reward_ratio=risk_reward_ratio,
                            signal_direction="PE",
                        )
                        add_log(
                            user_id,
                            f"📊 Strategy Signal Detected (INDEX): candle_range={candle_range:.2f} | "
                            f"Entry={entry_price:.2f} | SL={sl_price:.2f} | Target={target_price:.2f} ({risk_reward_ratio})",
                        )

                        opt_start_ist = config.format_ist_hms_ms()
                        logging.info(f"[OPTION_SELECTION_STARTED] user={user_id} index={user_index} strat={sig_strat} mode={trading_mode}")
                        opt_tok, opt_sym, option_ltp, target_opt_type, sig_dir, expiry = resolve_option_for_mode(
                            user_id, signal, user_index, trading_mode
                        )
                        opt_end_ist = config.format_ist_hms_ms()
                        logging.info(f"[OPTION_SELECTED] User={user_id} Mode={trading_mode} Token={opt_tok} Symbol={opt_sym} LTP={option_ltp} Expiry={expiry}")
                        add_log(user_id, f"🔍 Instrument selected ({trading_mode}): tok={opt_tok} sym={opt_sym} ltp={option_ltp}")

                        if opt_tok and option_ltp:
                            new_trade = _execute_entry_trade(
                                user_id=user_id,
                                user_index=user_index,
                                user_strategy=sig_strat,
                                user_mode=user_mode,
                                trading_mode=trading_mode,
                                user_sl=user_sl,
                                user_target=user_target,
                                trade_qty=trade_qty,
                                opt_tok=opt_tok,
                                opt_sym=opt_sym,
                                option_ltp=float(option_ltp),
                                target_opt_type=target_opt_type,
                                signal_direction=sig_dir,
                                strat_entry_price=entry_price,
                                strat_sl_price=sl_price,
                                strat_target_price=target_price,
                                setup=setup,
                                place_broker_sl=(sl_protection_mode == "OPTION_SL_PROTECTION"),
                                expiry=expiry,
                                lots=user_lots,
                                lot_size_used=lot_size_used,
                                risk_reward_ratio=risk_reward_ratio,
                                sl_protection_mode=sl_protection_mode,
                                fallback_candle_range=candle_range,
                                latency_ctx={
                                    "t0_perf": t0_perf,
                                    "breakout_to_signal_ms": signal.get("breakout_to_signal_ms", "—"),
                                    "signal_ts_ist": sig_ts_ist,
                                    "client_start_ist": client_start_ist,
                                    "opt_start_ist": opt_start_ist,
                                    "opt_end_ist": opt_end_ist,
                                },
                            )
                            if new_trade:
                                active_trade = new_trade
                                with bot_lock:
                                    if user_id in running_bots:
                                        running_bots[user_id]["active_trade"] = active_trade
                                add_log(user_id, "✅ Trade Entered")
                                trades_today += 1
                                clear_setup(user_id)
                                break
                            else:
                                clear_setup(user_id)
                        else:
                            opt_err = (data_fetcher.OPTION_SELECT_STATUS.get(user_id) or {}).get("failure_reason")
                            err_suffix = f" ({opt_err})" if opt_err else ""
                            add_log(
                                user_id,
                                f"❌ No eligible {target_opt_type} option contract found within ₹180–₹250 for {user_index}{err_suffix} — trade skipped.",
                            )
                            clear_setup(user_id)

        if active_trade is None:
            last_sig_seq = data_fetcher.wait_for_signal_event(
                user_index,
                locals().get("last_sig_seq", data_fetcher.get_signal_seq(user_index)),
                timeout=1.0,
            )
        else:
            time.sleep(1)

