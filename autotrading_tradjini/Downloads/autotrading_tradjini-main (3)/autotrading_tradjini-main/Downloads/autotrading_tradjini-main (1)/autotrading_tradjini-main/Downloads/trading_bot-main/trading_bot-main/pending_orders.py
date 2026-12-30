"""
pending_orders.py — Persistent Broker Pending-Order State Machine & Reconciliation.

Prevents duplicate entries and unmanaged positions when Tradejini accepts an order
whose terminal fill/cancellation status is delayed, pending, or unconfirmed across
restarts or Supabase/network hiccups.
"""
from __future__ import annotations

import datetime
import logging
import threading
import uuid
import config

UNRESOLVED_PENDING_STATES = (
    "SUBMITTING",
    "ACKNOWLEDGED",
    "PENDING",
    "CANCEL_REQUESTED",
    "PARTIALLY_FILLED",
    "OPEN",
)

TERMINAL_PENDING_STATES = (
    "COMPLETED",
    "CANCELLED",
    "REJECTED",
    "FAILED_CONFIRMED",
)

ORPHAN_SUBMITTING_GRACE_SECONDS = 120.0

_pending_lock = threading.RLock()
_in_memory_pending_by_user: dict[str, dict] = {}
_pending_reconcile_locks: dict[str, threading.Lock] = {}


class PendingOrderLookupError(RuntimeError):
    """Raised when Supabase pending-order lookup fails so callers fail closed."""


def _get_pending_reconcile_lock(key: str) -> threading.Lock:
    with _pending_lock:
        if key not in _pending_reconcile_locks:
            _pending_reconcile_locks[key] = threading.Lock()
        return _pending_reconcile_locks[key]


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _is_unresolved_status(status: str | None) -> bool:
    return str(status or "").upper() in UNRESOLVED_PENDING_STATES


def _get_supabase():
    try:
        from supabase_client import supabase, supabase_retry
        return supabase, supabase_retry
    except Exception:
        return None, None


def set_in_memory_pending(user_id: str, row: dict | None) -> None:
    with _pending_lock:
        if row is None or not _is_unresolved_status(row.get("order_status")):
            _in_memory_pending_by_user.pop(user_id, None)
        else:
            _in_memory_pending_by_user[user_id] = dict(row)


def get_in_memory_pending(user_id: str) -> dict | None:
    with _pending_lock:
        row = _in_memory_pending_by_user.get(user_id)
        return dict(row) if row and _is_unresolved_status(row.get("order_status")) else None


def get_unresolved_pending_order(user_id: str, raise_on_db_error: bool = False) -> dict | None:
    """Return the active unresolved pending order for `user_id` from DB or memory."""
    mem = get_in_memory_pending(user_id)
    sb, sb_retry = _get_supabase()
    if sb is not None and sb_retry is not None:
        try:
            res = sb_retry(
                lambda: sb.table("broker_pending_orders")
                .select("*")
                .eq("user_id", user_id)
                .in_("order_status", list(UNRESOLVED_PENDING_STATES))
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            rows = (res.data or []) if res else []
            if rows:
                row = dict(rows[0])
                set_in_memory_pending(user_id, row)
                return row
        except Exception as exc:
            logging.warning(f"[PENDING_ORDER] DB lookup failed for user={user_id} op=get_unresolved_pending_order err={exc}")
            if mem is not None:
                return mem
            if raise_on_db_error:
                raise PendingOrderLookupError(f"Database unavailable while verifying pending orders for {user_id}: {exc}") from exc
    return mem


def get_all_unresolved_pending_orders(raise_on_db_error: bool = False) -> list[dict]:
    """Return all unresolved pending orders across Supabase and in-memory fallback."""
    by_user: dict[str, dict] = {}
    with _pending_lock:
        for uid, row in _in_memory_pending_by_user.items():
            if _is_unresolved_status(row.get("order_status")):
                by_user[uid] = dict(row)

    sb, sb_retry = _get_supabase()
    if sb is not None and sb_retry is not None:
        try:
            res = sb_retry(
                lambda: sb.table("broker_pending_orders")
                .select("*")
                .in_("order_status", list(UNRESOLVED_PENDING_STATES))
                .order("created_at", desc=True)
                .execute()
            )
            for row in (res.data or []) if res else []:
                uid = row.get("user_id")
                if uid:
                    by_user[uid] = dict(row)
                    set_in_memory_pending(uid, row)
        except Exception as exc:
            logging.warning(f"[PENDING_ORDER] DB lookup failed op=get_all_unresolved_pending_orders err={exc}")
            if raise_on_db_error:
                raise PendingOrderLookupError(f"Database unavailable loading unresolved pending orders: {exc}") from exc
    return list(by_user.values())


def create_submitting_pending_order(user_id: str, payload: dict) -> tuple[bool, dict | None, str | None]:
    """
    Atomically verify no unresolved pending order exists for `user_id` and persist
    a SUBMITTING record before sending the broker order request.
    """
    with _pending_lock:
        existing_mem = get_in_memory_pending(user_id)
        if existing_mem:
            return (
                False,
                existing_mem,
                "Previous order is still being verified with the broker. New entries are temporarily blocked for your account.",
            )

        now_iso = _now_utc_iso()
        row = {
            "id": str(payload.get("id") or uuid.uuid4()),
            "user_id": user_id,
            "order_id": payload.get("order_id"),
            "strategy_id": str(payload.get("strategy_id") or "unknown"),
            "index_name": payload.get("index_name"),
            "symbol": payload.get("symbol"),
            "sym_id": str(payload.get("sym_id") or ""),
            "option_type": payload.get("option_type"),
            "trading_mode": payload.get("trading_mode") or "BUYER",
            "transaction_type": str(payload.get("transaction_type") or "BUY").upper(),
            "quantity": int(payload.get("quantity") or 0),
            "filled_quantity": int(payload.get("filled_quantity") or 0),
            "avg_fill_price": payload.get("avg_fill_price"),
            "order_status": "SUBMITTING",
            "cancel_requested": False,
            "broker_status": payload.get("broker_status") or "SUBMITTING",
            "remarks": payload.get("remarks"),
            "signal_direction": payload.get("signal_direction"),
            "expiry": payload.get("expiry"),
            "lots": payload.get("lots"),
            "lot_size_used": payload.get("lot_size_used"),
            "index_entry_price": payload.get("index_entry_price"),
            "index_sl": payload.get("index_sl"),
            "index_target": payload.get("index_target"),
            "risk_reward_ratio": payload.get("risk_reward_ratio"),
            "sl_protection_mode": payload.get("sl_protection_mode") or "INDEX_ONLY",
            "protective_option_sl": payload.get("protective_option_sl"),
            "baseline_net_qty": payload.get("baseline_net_qty"),
            "created_at": now_iso,
            "updated_at": now_iso,
            "last_reconciled_at": None,
            "last_error": None,
        }

        sb, sb_retry = _get_supabase()
        if sb is not None and sb_retry is not None:
            try:
                existing_db = sb_retry(
                    lambda: sb.table("broker_pending_orders")
                    .select("*")
                    .eq("user_id", user_id)
                    .in_("order_status", list(UNRESOLVED_PENDING_STATES))
                    .limit(1)
                    .execute()
                )
                if existing_db and existing_db.data:
                    existing_row = dict(existing_db.data[0])
                    set_in_memory_pending(user_id, existing_row)
                    return (
                        False,
                        existing_row,
                        "Previous order is still being verified with the broker. New entries are temporarily blocked for your account.",
                    )
                res = sb.table("broker_pending_orders").insert(row).execute()
                if res and res.data:
                    row = dict(res.data[0])
            except Exception as exc:
                msg = str(exc)
                logging.error(f"[PENDING_ORDER] Failed inserting SUBMITTING row for {user_id}: {msg}")
                return False, None, f"Unable to acquire atomic pending-order lock: {msg}"

        set_in_memory_pending(user_id, row)
        return True, row, None


def update_pending_order(pending_id: str | None, user_id: str, updates: dict) -> dict | None:
    """Update pending order in memory and Supabase; never clears in-memory lock on DB failure."""
    with _pending_lock:
        now_iso = _now_utc_iso()
        patch = dict(updates or {})
        patch["updated_at"] = now_iso

        mem = get_in_memory_pending(user_id) or {"id": pending_id, "user_id": user_id}
        mem.update(patch)
        set_in_memory_pending(user_id, mem)

        sb, sb_retry = _get_supabase()
        if sb is not None and sb_retry is not None and pending_id:
            try:
                res = sb_retry(
                    lambda: sb.table("broker_pending_orders")
                    .update(patch)
                    .eq("id", pending_id)
                    .execute()
                )
                if res and res.data:
                    updated = dict(res.data[0])
                    set_in_memory_pending(user_id, updated)
                    return updated
            except Exception as exc:
                logging.error(
                    f"[PENDING_ORDER_DB_FAIL] user={user_id} pending_id={pending_id} "
                    f"status={patch.get('order_status')} err={exc}"
                )
        return mem


def format_pending_order_visibility(row: dict | None) -> dict | None:
    if not row:
        return None
    last_rec = row.get("last_reconciled_at") or row.get("updated_at")
    last_rec_ist = config.format_ist_timestamp(
        datetime.datetime.fromisoformat(str(last_rec).replace("Z", "+00:00"))
    ) if last_rec else None
    return {
        "id": row.get("id"),
        "order_id": row.get("order_id"),
        "strategy": row.get("strategy_id"),
        "symbol": row.get("symbol"),
        "transaction_type": row.get("transaction_type"),
        "quantity": int(row.get("quantity") or 0),
        "filled_quantity": int(row.get("filled_quantity") or 0),
        "order_status": row.get("order_status"),
        "broker_status": row.get("broker_status"),
        "cancel_requested": bool(row.get("cancel_requested")),
        "last_reconciled_at": last_rec,
        "last_reconciled_at_ist": last_rec_ist,
        "last_error": row.get("last_error"),
        "client_message": "Previous order is still being verified with the broker. New entries are temporarily blocked for your account.",
        "admin_message": "Pending broker order – reconciliation required.",
    }


def reconcile_pending_order(
    row: dict,
    *,
    order_manager_mod=None,
    main_mod=None,
    broker_sync_mod=None,
) -> dict:
    """
    Reconcile a single unresolved `broker_pending_orders` row against Tradejini orders & trades.
    Creates/updates `broker_trades` and `active_trade` on confirmed fills, and releases
    protection ONLY when terminal status and final filled quantity are confirmed.
    """
    user_id = str(row.get("user_id") or "")
    pending_id = row.get("id")
    lock_key = str(pending_id or user_id or "unknown")
    rec_lock = _get_pending_reconcile_lock(lock_key)
    if not rec_lock.acquire(blocking=False):
        return {"ok": True, "skipped": True, "resolved": False, "order_status": row.get("order_status")}
    try:
        return _reconcile_pending_order_locked(
            row,
            order_manager_mod=order_manager_mod,
            main_mod=main_mod,
            broker_sync_mod=broker_sync_mod,
        )
    finally:
        rec_lock.release()


def _reconcile_pending_order_locked(
    row: dict,
    *,
    order_manager_mod=None,
    main_mod=None,
    broker_sync_mod=None,
) -> dict:
    import order_manager as _om
    import main as _main
    import broker_sync as _bs

    om = order_manager_mod or _om
    main = main_mod or _main
    bs = broker_sync_mod or _bs

    user_id = str(row.get("user_id") or "")
    pending_id = row.get("id")
    order_id = row.get("order_id")
    remarks = row.get("remarks")
    req_qty = int(row.get("quantity") or 0)
    prev_filled = int(row.get("filled_quantity") or 0)
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_dt.isoformat()

    if not user_id:
        return {"ok": False, "resolved": False, "error": "Missing user_id"}

    # Recover missing order_id by exact unique remarks, or safely resolve orphan SUBMITTING records
    if not order_id:
        ord_res = None
        trd_res = None
        pos_res = None
        try:
            ord_res = om.get_broker_orders(user_id)
            trd_res = om.get_broker_trades(user_id)
            pos_res = om.get_broker_positions(user_id)
        except Exception as exc:
            logging.warning(f"[PENDING_RECONCILE] Broker query error for {user_id}: {exc}")

        if ord_res and ord_res.get("ok") and remarks:
            matches = [
                o for o in (ord_res.get("orders") or [])
                if str(o.get("remarks") or "") == str(remarks)
                and (not row.get("sym_id") or str(o.get("symId") or "") == str(row.get("sym_id")))
            ]
            if len(matches) > 1:
                update_pending_order(pending_id, user_id, {
                    "last_reconciled_at": now_iso,
                    "last_error": f"Ambiguous remarks match ({len(matches)} orders) — keeping unresolved",
                })
                return {"ok": False, "resolved": False, "order_status": row.get("order_status"), "error": "Ambiguous remarks match"}
            if len(matches) == 1:
                rec_oid = str(matches[0].get("orderId") or matches[0].get("orderid") or "")
                if rec_oid:
                    order_id = rec_oid
                    row = update_pending_order(pending_id, user_id, {
                        "order_id": order_id,
                        "order_status": "PENDING",
                        "broker_status": "RECOVERED_FROM_ORDERBOOK",
                        "last_reconciled_at": now_iso,
                    }) or row

        if not order_id:
            # Check orphan recovery conditions: healthy orders/trades/positions APIs + no unexpected position + age >= grace
            created_raw = row.get("created_at")
            age_sec = 0.0
            if created_raw:
                try:
                    cdt = datetime.datetime.fromisoformat(str(created_raw).replace("Z", "+00:00"))
                    if cdt.tzinfo is None:
                        cdt = cdt.replace(tzinfo=datetime.timezone.utc)
                    age_sec = (now_dt - cdt).total_seconds()
                except Exception:
                    age_sec = 0.0

            apis_healthy = bool(
                ord_res and ord_res.get("ok")
                and trd_res and trd_res.get("ok")
                and pos_res and pos_res.get("ok")
            )
            pos_clean = True
            if pos_res and pos_res.get("ok"):
                sym_id = str(row.get("sym_id") or "")
                sym_name = str(row.get("symbol") or "").upper()
                base_qty = row.get("baseline_net_qty")
                for p in (pos_res.get("positions") or []):
                    pid = str(p.get("symId") or "")
                    psym = str(p.get("trdSym") or p.get("tradSymbol") or p.get("symbol") or "").upper()
                    if (sym_id and pid == sym_id) or (sym_name and psym == sym_name):
                        nq = int(float(p.get("netQty") or p.get("netqty") or 0))
                        if base_qty is not None:
                            if nq != int(base_qty):
                                pos_clean = False
                        elif nq != 0:
                            pos_clean = False

            if apis_healthy and pos_clean and age_sec >= ORPHAN_SUBMITTING_GRACE_SECONDS and str(row.get("order_status") or "").upper() == "SUBMITTING":
                res_msg = f"ORPHAN_SUBMITTING_ABSENT_AT_BROKER resolved at {now_iso} (age={age_sec:.1f}s)"
                update_pending_order(pending_id, user_id, {
                    "order_status": "FAILED_CONFIRMED",
                    "broker_status": "ORPHAN_ABSENT",
                    "last_reconciled_at": now_iso,
                    "last_error": res_msg,
                })
                return {"ok": True, "resolved": True, "order_status": "FAILED_CONFIRMED", "reason": res_msg}

            update_pending_order(pending_id, user_id, {
                "last_reconciled_at": now_iso,
                "last_error": "Order ID not yet confirmed by broker",
            })
            return {"ok": False, "resolved": False, "order_status": row.get("order_status")}

    try:
        ord_details = om.get_order_status(user_id, str(order_id))
    except Exception as exc:
        ord_details = None
        logging.warning(f"[PENDING_RECONCILE] get_order_status error user={user_id} order={order_id}: {exc}")

    if not ord_details:
        update_pending_order(pending_id, user_id, {
            "last_reconciled_at": now_iso,
            "last_error": "Broker order status unavailable during reconciliation",
        })
        return {"ok": False, "resolved": False, "order_status": row.get("order_status")}

    b_status = str(ord_details.get("status") or "").lower().strip()
    try:
        o_fill = int(float(ord_details.get("fillQty") or ord_details.get("filledQty") or 0))
    except (TypeError, ValueError):
        o_fill = 0
    try:
        o_pend = int(float(ord_details.get("pendingQty") or 0))
    except (TypeError, ValueError):
        o_pend = max(0, req_qty - o_fill)
    if b_status in ("complete", "completed", "executed") and o_fill == 0 and req_qty > 0:
        o_fill = req_qty
        o_pend = 0

    avg_px = None
    raw_avg = ord_details.get("avgPrice") or ord_details.get("fillPrice") or ord_details.get("price")
    try:
        if raw_avg is not None and float(raw_avg) > 0:
            avg_px = float(raw_avg)
    except (TypeError, ValueError):
        pass

    trade_ids: list[str] = []
    try:
        trades_res = om.get_broker_trades(user_id)
        if trades_res.get("ok"):
            matching = [
                t for t in trades_res.get("trades", [])
                if str(t.get("orderId") or t.get("orderid") or "") == str(order_id)
            ]
            tot_q = 0
            tot_val = 0.0
            for t in matching:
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
                o_fill = max(o_fill, tot_q)
                avg_px = round(tot_val / tot_q, 2)
    except Exception as exc:
        logging.warning(f"[PENDING_RECONCILE] get_broker_trades error user={user_id} order={order_id}: {exc}")

    filled_qty = max(prev_filled, o_fill)
    if avg_px is None and row.get("avg_fill_price") is not None:
        avg_px = float(row["avg_fill_price"])

    is_complete = b_status in ("complete", "completed", "executed") or (filled_qty >= req_qty > 0)
    is_cancelled = b_status in ("cancelled", "canceled")
    is_rejected = b_status in ("rejected",)

    # Reconcile filled position into broker_trades & active_trade if any fill occurred
    if filled_qty > 0:
        exec_px = float(avg_px or row.get("index_entry_price") or 0.0)
        db_trade_id = main.store_broker_trade(
            user_id=user_id,
            strategy_trade_id=None,
            symbol=str(row.get("symbol") or ""),
            qty=req_qty,
            executed_price=exec_px,
            sl=float(row.get("protective_option_sl") or row.get("index_sl") or 0.0),
            target=float(row.get("index_target") or 0.0),
            broker_order_id=str(order_id),
            side=str(row.get("transaction_type") or "BUY"),
            sym_id=str(row.get("sym_id") or ""),
            exchange="NFO",
            option_type=row.get("option_type"),
            index_name=row.get("index_name") or "NIFTY",
            strategy_name=row.get("strategy_id"),
            trading_mode=row.get("trading_mode") or "BUYER",
            executed_entry_qty=filled_qty,
            broker_trade_id=trade_ids[-1] if trade_ids else None,
            broker_trade_ids=trade_ids,
            signal_direction=row.get("signal_direction"),
            expiry=row.get("expiry"),
            lots=row.get("lots"),
            lot_size_used=row.get("lot_size_used"),
            index_entry_price=row.get("index_entry_price"),
            index_sl=row.get("index_sl"),
            index_target=row.get("index_target"),
            risk_reward_ratio=row.get("risk_reward_ratio") or "1:2",
            sl_protection_mode=row.get("sl_protection_mode") or "INDEX_ONLY",
            protective_option_sl=row.get("protective_option_sl"),
            baseline_net_qty=row.get("baseline_net_qty"),
        )
        # Reconstruct active_trade in memory if bot is running and has no active_trade yet
        try:
            with main.bot_lock:
                bot_info = main.running_bots.get(user_id)
                if bot_info is not None and bot_info.get("active_trade") is None:
                    fake_db_row = {
                        "id": db_trade_id or str(order_id),
                        "symbol": str(row.get("symbol") or ""),
                        "sym_id": str(row.get("sym_id") or ""),
                        "trading_mode": row.get("trading_mode") or "BUYER",
                        "entry_side": row.get("transaction_type") or "BUY",
                        "entry_order_side": row.get("transaction_type") or "BUY",
                        "qty": req_qty,
                        "remaining_qty": filled_qty,
                        "remaining_bot_qty": filled_qty,
                        "executed_price": exec_px,
                        "index_name": row.get("index_name") or "NIFTY",
                        "index_entry_price": row.get("index_entry_price"),
                        "index_sl": row.get("index_sl"),
                        "index_target": row.get("index_target"),
                        "risk_reward_ratio": row.get("risk_reward_ratio") or "1:2",
                        "sl_protection_mode": row.get("sl_protection_mode") or "INDEX_ONLY",
                        "protective_option_sl": row.get("protective_option_sl"),
                        "broker_order_id": str(order_id),
                        "signal_direction": row.get("signal_direction"),
                        "strategy_name": row.get("strategy_id"),
                        "expiry": row.get("expiry"),
                        "lots": row.get("lots") or 1,
                        "lot_size_used": row.get("lot_size_used") or 0,
                        "baseline_net_qty": row.get("baseline_net_qty"),
                    }
                    bot_info["active_trade"] = bs.build_active_trade_from_db_row(user_id, fake_db_row)
        except Exception as exc:
            logging.warning(f"[PENDING_RECONCILE] active_trade attach failed for {user_id}: {exc}")

    # Determine next state-machine status
    if is_complete or (is_cancelled and filled_qty > 0 and o_pend == 0):
        next_status = "CANCELLED" if (is_cancelled and filled_qty < req_qty) else "COMPLETED"
        resolved = True
    elif is_cancelled and filled_qty == 0:
        next_status = "CANCELLED"
        resolved = True
    elif is_rejected and filled_qty == 0:
        next_status = "REJECTED"
        resolved = True
    elif filled_qty > 0 and o_pend > 0:
        next_status = "PARTIALLY_FILLED"
        resolved = False
    else:
        next_status = "CANCEL_REQUESTED" if row.get("cancel_requested") else "PENDING"
        resolved = False

    update_pending_order(pending_id, user_id, {
        "order_id": str(order_id),
        "filled_quantity": filled_qty,
        "avg_fill_price": avg_px,
        "order_status": next_status,
        "broker_status": b_status or row.get("broker_status"),
        "last_reconciled_at": now_iso,
        "last_error": None if resolved else row.get("last_error"),
    })
    return {
        "ok": True,
        "resolved": resolved,
        "order_status": next_status,
        "broker_status": b_status,
        "filled_quantity": filled_qty,
        "order_id": str(order_id),
    }
