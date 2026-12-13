"""
broker_sync.py  –  Independent Real-Time Broker Reconciliation & Recovery Engine.

Design guarantees:
  - Tradejini (/api/oms/positions, /api/oms/orders, /api/oms/trades) is the source of truth.
  - Operates in its own dedicated daemon thread, completely independent of data_fetcher / yfinance.
  - Never marks a position CLOSED when a broker API call fails or returns incomplete data.
  - Handles full manual exits, partial manual exits, broker SL hits, target/EOD exits, and restarts.
  - All Supabase updates are idempotent and user_id-isolated.
"""

import datetime
import logging
import threading
import time
from typing import Any

from supabase_client import supabase, supabase_retry, safe_write_row
import order_manager
import session_manager

SYNC_INTERVAL_SECONDS = 300.0

_sync_engine_started = False
_sync_engine_lock = threading.Lock()
_user_sync_locks: dict[str, threading.Lock] = {}
_user_sync_locks_guard = threading.Lock()

# In-memory telemetry & hints (not sole source of truth — Supabase + Broker are)
USER_SYNC_STATUS: dict[str, dict] = {}
_sync_status_lock = threading.Lock()

# Pending exit reason hints set by bot right when it places an exit order:
# (user_id, exit_order_id) -> {"reason": str, "ts": float}
_PENDING_EXIT_HINTS: dict[tuple[str, str], dict] = {}
_hints_lock = threading.Lock()


def _get_user_sync_lock(user_id: str) -> threading.Lock:
    with _user_sync_locks_guard:
        if user_id not in _user_sync_locks:
            _user_sync_locks[user_id] = threading.Lock()
        return _user_sync_locks[user_id]


def register_bot_exit_order(user_id: str, exit_order_id: str, reason: str) -> None:
    """Record a bot-initiated exit order ID so reconciliation labels exit_reason accurately."""
    if not user_id or not exit_order_id:
        return
    with _hints_lock:
        _PENDING_EXIT_HINTS[(str(user_id), str(exit_order_id))] = {
            "reason": str(reason),
            "ts": time.time(),
        }


def _get_bot_exit_reason(user_id: str, order_id: str) -> str | None:
    with _hints_lock:
        info = _PENDING_EXIT_HINTS.get((str(user_id), str(order_id)))
        return info["reason"] if info else None


def get_user_sync_status(user_id: str) -> dict:
    with _sync_status_lock:
        return dict(USER_SYNC_STATUS.get(user_id, {
            "last_synced_at": None,
            "last_sync_epoch": 0.0,
            "healthy": False,
            "error": "Not synced yet",
        }))


def _set_user_sync_status(user_id: str, healthy: bool, error: str | None = None) -> None:
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _sync_status_lock:
        USER_SYNC_STATUS[user_id] = {
            "last_synced_at": now_iso,
            "last_sync_epoch": time.time(),
            "healthy": healthy,
            "error": error,
        }


def _norm_sym(val: Any) -> str:
    return str(val or "").strip().upper()


def _extract_symbol_from_row(row: dict) -> str:
    for key in ("trdSym", "tradSymbol", "tradingSymbol", "symbol", "dispSymbol", "symName", "symbolName"):
        val = row.get(key)
        if val:
            return _norm_sym(val)
    return ""


def _parse_ts(val: Any) -> datetime.datetime | None:
    if not val:
        return None
    if isinstance(val, datetime.datetime):
        return val if val.tzinfo else val.replace(tzinfo=datetime.timezone.utc)
    try:
        s = str(val).strip()
        if s.isdigit():
            num = int(s)
            if num > 10_000_000_000:
                return datetime.datetime.fromtimestamp(num / 1000.0, tz=datetime.timezone.utc)
            return datetime.datetime.fromtimestamp(num, tz=datetime.timezone.utc)
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def _compute_pnl(trading_mode: str, entry_side: str, entry_price: float, price: float, qty: int) -> float:
    if qty <= 0 or entry_price <= 0 or price is None:
        return 0.0
    is_seller = (str(trading_mode or "").upper() == "SELLER") or (str(entry_side or "").upper() == "SELL")
    diff = (entry_price - price) if is_seller else (price - entry_price)
    return round(diff * qty, 2)


def _resolve_sym_id(symbol: str, sym_id: str | None = None) -> str | None:
    if sym_id:
        return str(sym_id)
    target = _norm_sym(symbol)
    if not target:
        return None
    with order_manager.instrument_map_lock:
        for entry in order_manager.instrument_map.values():
            if _norm_sym(entry.get("symbol")) == target:
                return str(entry.get("token"))
    return None


def _match_position(positions: list[dict], symbol: str, sym_id: str | None) -> dict | None:
    target_sym = _norm_sym(symbol)
    target_id = str(sym_id) if sym_id else None
    for pos in positions:
        pos_id = str(pos.get("symId") or pos.get("symbolId") or "")
        if target_id and pos_id and pos_id == target_id:
            return pos
    for pos in positions:
        pos_sym = _extract_symbol_from_row(pos)
        if target_sym and pos_sym and pos_sym == target_sym:
            return pos
    return None


def _row_matches_instrument(row: dict, symbol: str, sym_id: str | None) -> bool:
    row_id = str(row.get("symId") or row.get("symbolId") or "")
    if sym_id and row_id and row_id == str(sym_id):
        return True
    row_sym = _extract_symbol_from_row(row)
    if symbol and row_sym and row_sym == _norm_sym(symbol):
        return True
    return False


def _order_side(row: dict) -> str:
    raw = str(row.get("side") or row.get("transactionType") or "").strip().lower()
    if raw in ("b", "buy"):
        return "BUY"
    if raw in ("s", "sell"):
        return "SELL"
    return raw.upper()


def _order_status(row: dict) -> str:
    return str(row.get("status") or "").strip().lower()


def _safe_float(val: Any, default: float | None = None) -> float | None:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(val))
    except (TypeError, ValueError):
        return default


def _update_running_bot_active_trade(user_id: str, trade_row: dict, new_active: dict | None) -> None:
    """Thread-safely synchronize main.running_bots[user_id]['active_trade']."""
    try:
        import main
        with main.bot_lock:
            bot = main.running_bots.get(user_id)
            if not bot:
                return
            current = bot.get("active_trade")
            if new_active is None:
                if current is not None and (
                    str(current.get("buy_order_id")) == str(trade_row.get("broker_order_id"))
                    or _norm_sym(current.get("opt_sym")) == _norm_sym(trade_row.get("symbol"))
                ):
                    bot["active_trade"] = None
            else:
                bot["active_trade"] = new_active
    except Exception as exc:
        logging.error(f"[BROKER SYNC] Error updating running_bots for {user_id}: {exc}")


def _emit_user_log(user_id: str, msg: str) -> None:
    try:
        import main
        main.add_log(user_id, msg)
    except Exception:
        pass


def _collect_prior_attributed_ids(user_id: str, symbol: str, current_trade_id: str) -> tuple[set[str], set[str]]:
    """
    Collect exit_order_ids and broker_trade_ids already claimed by OTHER closed trades
    for the same user and symbol so we never double-count earlier trades' exits.
    """
    used_orders: set[str] = set()
    used_trades: set[str] = set()
    try:
        res = supabase_retry(
            lambda: supabase.table("broker_trades")
            .select("*")
            .eq("user_id", user_id)
            .eq("symbol", symbol)
            .execute()
        )
        for row in (res.data or []):
            if str(row.get("id")) == str(current_trade_id):
                continue
            if row.get("broker_order_id"):
                used_orders.add(str(row["broker_order_id"]))
            for oid in (row.get("exit_order_ids") or []):
                used_orders.add(str(oid))
            for tid in (row.get("broker_trade_ids") or []):
                used_trades.add(str(tid))
            if row.get("broker_trade_id"):
                used_trades.add(str(row["broker_trade_id"]))
    except Exception as exc:
        logging.warning(f"[BROKER SYNC] Could not fetch prior attributed IDs for {user_id}: {exc}")
    return used_orders, used_trades


def _find_open_sl_order_for_symbol(orders: list[dict], symbol: str, sym_id: str | None, exit_side: str) -> str | None:
    for o in orders:
        if not _row_matches_instrument(o, symbol, sym_id):
            continue
        if _order_side(o) != exit_side.upper():
            continue
        if _order_status(o) in ("open", "pending", "trigger pending", "open pending"):
            oid = o.get("orderId") or o.get("orderid")
            if oid:
                return str(oid)
    return None


def _reconcile_single_trade(
    user_id: str,
    trade: dict,
    positions: list[dict],
    orders: list[dict],
    trades: list[dict],
    trades_api_ok: bool = True,
) -> dict:
    """
    Reconcile one OPEN broker_trades row against Tradejini positions, orders, and fills.
    Returns summary dict of the action taken.
    """
    trade_db_id = str(trade["id"])
    symbol = trade["symbol"]
    sym_id = _resolve_sym_id(symbol, trade.get("sym_id"))
    entry_order_id = str(trade.get("broker_order_id") or "")
    entry_side = (trade.get("entry_side") or trade.get("side") or "BUY").upper()
    trading_mode = (trade.get("trading_mode") or ("SELLER" if entry_side == "SELL" else "BUYER")).upper()
    exit_side = (trade.get("exit_side") or ("BUY" if entry_side == "SELL" else "SELL")).upper()
    original_qty = _safe_int(trade.get("qty"), 0)
    prev_exit_qty = _safe_int(trade.get("executed_exit_qty"), 0)
    sl_order_id = trade.get("sl_order_id")
    if not sl_order_id or sl_order_id == "UNKNOWN":
        # Check running_bots or broker open orders
        try:
            import main
            with main.bot_lock:
                bot = main.running_bots.get(user_id)
                if bot and bot.get("active_trade") and str(bot["active_trade"].get("buy_order_id")) == entry_order_id:
                    sl_order_id = bot["active_trade"].get("sl_order_id")
        except Exception:
            pass
        if not sl_order_id or sl_order_id == "UNKNOWN":
            found_sl = _find_open_sl_order_for_symbol(orders, symbol, sym_id, exit_side)
            if found_sl:
                sl_order_id = found_sl

    entry_ts = _parse_ts(trade.get("entry_timestamp") or trade.get("created_at"))

    # 1. Verify actual entry execution price & qty
    entry_fills = [
        tr for tr in trades
        if str(tr.get("orderId") or tr.get("orderid") or "") == entry_order_id
    ]
    executed_entry_qty = _safe_int(trade.get("executed_entry_qty"), original_qty) or original_qty
    avg_entry_price = _safe_float(trade.get("executed_price"), 0.0) or 0.0
    entry_trade_ids: list[str] = []

    if entry_fills:
        tot_q = 0
        tot_val = 0.0
        for tr in entry_fills:
            q = _safe_int(tr.get("qty") or tr.get("fillQty"), 0)
            p = _safe_float(tr.get("price") or tr.get("fillPrice"), 0.0) or 0.0
            tid = tr.get("tradeId") or tr.get("fillId") or tr.get("id")
            if tid:
                entry_trade_ids.append(str(tid))
            if q > 0 and p > 0:
                tot_q += q
                tot_val += q * p
        if tot_q > 0:
            executed_entry_qty = tot_q
            avg_entry_price = round(tot_val / tot_q, 2)
    else:
        for o in orders:
            if str(o.get("orderId") or o.get("orderid") or "") == entry_order_id:
                fq = _safe_int(o.get("fillQty") or o.get("filledQty"), 0)
                ap = _safe_float(o.get("avgPrice") or o.get("fillPrice") or o.get("price"), 0.0)
                if fq > 0:
                    executed_entry_qty = fq
                if ap and ap > 0:
                    avg_entry_price = round(ap, 2)
                break

    # 2. Check actual broker position for this instrument
    pos = _match_position(positions, symbol, sym_id)
    if pos is not None:
        net_qty = _safe_int(pos.get("netQty") if pos.get("netQty") is not None else pos.get("netqty"), 0)
        if entry_side == "BUY":
            broker_open_qty = max(0, net_qty)
        else:
            broker_open_qty = max(0, -net_qty)
    else:
        broker_open_qty = 0

    # 3. Collect actual exit fills / orders not belonging to other trades
    used_order_ids, used_trade_ids = _collect_prior_attributed_ids(user_id, symbol, trade_db_id)

    exit_fills: list[dict] = []
    exit_order_ids_seen: list[str] = []
    exit_trade_ids_seen: list[str] = []

    for tr in trades:
        if not _row_matches_instrument(tr, symbol, sym_id):
            continue
        if _order_side(tr) != exit_side:
            continue
        oid = str(tr.get("orderId") or tr.get("orderid") or "")
        tid = str(tr.get("tradeId") or tr.get("fillId") or tr.get("id") or "")
        if oid == entry_order_id or oid in used_order_ids:
            continue
        if tid and tid in used_trade_ids:
            continue
        tr_ts = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
        if entry_ts and tr_ts and tr_ts < (entry_ts - datetime.timedelta(seconds=60)):
            continue
        exit_fills.append(tr)
        if oid and oid not in exit_order_ids_seen:
            exit_order_ids_seen.append(oid)
        if tid and tid not in exit_trade_ids_seen:
            exit_trade_ids_seen.append(tid)

    # Fallback / supplement from completed exit orders not covered by trades list
    covered_order_ids = set(exit_order_ids_seen)
    completed_exit_orders: list[dict] = []
    for o in orders:
        if not _row_matches_instrument(o, symbol, sym_id):
            continue
        if _order_side(o) != exit_side:
            continue
        oid = str(o.get("orderId") or o.get("orderid") or "")
        if not oid or oid == entry_order_id or oid in used_order_ids:
            continue
        st = _order_status(o)
        fq = _safe_int(o.get("fillQty") or o.get("filledQty"), 0)
        if st not in ("complete", "completed", "executed") and fq <= 0:
            continue
        o_ts = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
        if entry_ts and o_ts and o_ts < (entry_ts - datetime.timedelta(seconds=60)):
            continue
        completed_exit_orders.append(o)
        if oid not in exit_order_ids_seen:
            exit_order_ids_seen.append(oid)

    avg_exit_price: float | None = None
    latest_exit_ts: datetime.datetime | None = None
    total_exit_fill_qty = 0
    total_exit_fill_val = 0.0

    for tr in exit_fills:
        q = _safe_int(tr.get("qty") or tr.get("fillQty"), 0)
        p = _safe_float(tr.get("price") or tr.get("fillPrice"), 0.0) or 0.0
        if q > 0 and p > 0:
            total_exit_fill_qty += q
            total_exit_fill_val += q * p
        ts_val = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
        if ts_val and (latest_exit_ts is None or ts_val > latest_exit_ts):
            latest_exit_ts = ts_val

    for o in completed_exit_orders:
        oid = str(o.get("orderId") or o.get("orderid") or "")
        if oid in covered_order_ids:
            ts_val = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
            if ts_val and (latest_exit_ts is None or ts_val > latest_exit_ts):
                latest_exit_ts = ts_val
            continue
        q = _safe_int(o.get("fillQty") or o.get("filledQty") or o.get("qty"), 0)
        p = _safe_float(o.get("avgPrice") or o.get("fillPrice") or o.get("price"), 0.0) or 0.0
        if q > 0 and p > 0:
            total_exit_fill_qty += q
            total_exit_fill_val += q * p
        ts_val = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
        if ts_val and (latest_exit_ts is None or ts_val > latest_exit_ts):
            latest_exit_ts = ts_val

    # Determine remaining & exited qty using BOTH exit execution fills and broker net position.
    # If confirmed exit fills/orders for this trade cover executed_entry_qty, mark remaining_qty=0
    # even if a new discretionary position was opened in the same option symbol.
    if executed_entry_qty > 0 and total_exit_fill_qty >= executed_entry_qty:
        remaining_qty = 0
        executed_exit_qty = executed_entry_qty
    else:
        remaining_qty = min(broker_open_qty, executed_entry_qty) if executed_entry_qty > 0 else 0
        if total_exit_fill_qty > 0 and executed_entry_qty > 0:
            remaining_qty = min(remaining_qty, max(0, executed_entry_qty - total_exit_fill_qty))
        executed_exit_qty = max(0, executed_entry_qty - remaining_qty)

    pos_exit_avg = None
    if pos is not None:
        pos_exit_avg = (
            _safe_float(pos.get("sellAvgPrice")) if entry_side == "BUY"
            else _safe_float(pos.get("buyAvgPrice"))
        )

    if total_exit_fill_qty > 0:
        avg_exit_price = round(total_exit_fill_val / total_exit_fill_qty, 2)
    elif executed_exit_qty > 0 and pos_exit_avg and pos_exit_avg > 0:
        # Fallback to broker position average exit price if fills weren't populated
        avg_exit_price = round(pos_exit_avg, 2)

    # Current LTP for unrealized P&L
    pos_ltp = _safe_float(pos.get("ltp")) if pos else None
    if pos_ltp is None and sym_id:
        try:
            import data_fetcher
            with data_fetcher.option_cache_lock:
                cached = data_fetcher.OPTION_LTP_CACHE.get(str(sym_id))
                if cached:
                    pos_ltp = _safe_float(cached.get("price"))
        except Exception:
            pass

    realized_pnl = _compute_pnl(trading_mode, entry_side, avg_entry_price, avg_exit_price, executed_exit_qty) if (avg_exit_price is not None and executed_exit_qty > 0) else 0.0
    if executed_exit_qty > 0 and avg_exit_price is None and pos is not None and remaining_qty == 0:
        pos_realised = _safe_float(pos.get("realised") or pos.get("realizedPnl"))
        if pos_realised is not None:
            realized_pnl = round(pos_realised, 2)

    unrealized_pnl = _compute_pnl(trading_mode, entry_side, avg_entry_price, pos_ltp, remaining_qty) if (remaining_qty > 0 and pos_ltp is not None) else 0.0
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

    # 4. Full Exit Detected (remaining_qty == 0)
    if remaining_qty == 0:
        is_entry_rejected = executed_entry_qty == 0 or (
            total_exit_fill_qty == 0
            and any(
                str(o.get("orderId") or o.get("orderid") or "") == entry_order_id
                and _order_status(o) in ("rejected", "cancelled", "canceled")
                and _safe_int(o.get("fillQty") or o.get("filledQty"), 0) == 0
                for o in orders
            )
        )
        pos_exit_qty = (
            _safe_int(pos.get("sellQty" if entry_side == "BUY" else "buyQty"), 0)
            if pos is not None else 0
        )
        has_exit_evidence = (
            total_exit_fill_qty > 0
            or bool(completed_exit_orders)
            or bool(exit_fills)
            or (pos_exit_avg is not None and pos_exit_avg > 0)
            or pos_exit_qty > 0
        )
        if not is_entry_rejected and not has_exit_evidence:
            logging.warning(
                f"[BROKER SYNC DEFER CLOSE] user={user_id} sym={symbol} order={entry_order_id}: "
                f"position qty is 0 but no broker exit execution evidence found yet (trades_api_ok={trades_api_ok})."
            )
            return {"id": trade_db_id, "status": "OPEN", "waiting_for_execution_evidence": True}

        # Determine exit reason
        exit_reason = "MANUAL_EXIT"
        for oid in exit_order_ids_seen:
            hint = _get_bot_exit_reason(user_id, oid)
            if hint:
                exit_reason = hint
                break
            if sl_order_id and sl_order_id != "UNKNOWN" and str(oid) == str(sl_order_id):
                exit_reason = "SL_HIT"
                break

        # If entry order itself was rejected and never filled
        if is_entry_rejected:
            exit_reason = "ENTRY_REJECTED"
            executed_exit_qty = 0
            realized_pnl = 0.0

        # Cancel any remaining open protective SL order
        if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
            if order_manager.is_sl_order_active(user_id, sl_order_id):
                order_manager.cancel_order(user_id, sl_order_id)

        closed_at_iso = latest_exit_ts.isoformat() if latest_exit_ts else now_iso

        update_payload = {
            "status": "CLOSED",
            "sym_id": sym_id,
            "executed_entry_qty": executed_entry_qty,
            "executed_exit_qty": executed_exit_qty,
            "remaining_qty": 0,
            "executed_price": round(avg_entry_price, 2),
            "exit_price": round(avg_exit_price, 2) if avg_exit_price is not None else None,
            "realized_pnl": realized_pnl,
            "unrealized_pnl": 0.0,
            "exit_reason": exit_reason,
            "closed_at": closed_at_iso,
            "last_synced_at": now_iso,
            "exit_order_id": exit_order_ids_seen[-1] if exit_order_ids_seen else None,
            "exit_order_ids": exit_order_ids_seen,
            "broker_trade_ids": exit_trade_ids_seen or entry_trade_ids,
            "broker_trade_id": (exit_trade_ids_seen[-1] if exit_trade_ids_seen else (entry_trade_ids[-1] if entry_trade_ids else None)),
        }
        # Remove None exit_price only if we have no price, or let DB set NULL
        safe_write_row(
            "broker_trades",
            lambda p: supabase.table("broker_trades").update(p).eq("id", trade_db_id).eq("user_id", user_id).execute(),
            update_payload,
        )

        _update_running_bot_active_trade(user_id, trade, None)

        if str(trade.get("strategy_name") or "") == "strategy_three":
            try:
                import data_fetcher
                sig_dir = trade.get("signal_direction")
                if not sig_dir:
                    opt_t = str(trade.get("option_type") or "").upper()
                    if trading_mode == "SELLER" and opt_t in ("CE", "PE"):
                        sig_dir = "PE" if opt_t == "CE" else "CE"
                    else:
                        sig_dir = opt_t or None
                data_fetcher.reset_strategy_three_state(
                    str(trade.get("index_name") or "NIFTY"),
                    sig_dir,
                )
            except Exception:
                pass

        if exit_reason == "MANUAL_EXIT":
            exit_p_str = f"₹{avg_exit_price:.2f}" if avg_exit_price is not None else "N/A"
            _emit_user_log(
                user_id,
                f"👤 Manual trade exit synced from Tradejini! {symbol} closed at {exit_p_str} | "
                f"Exited Qty: {executed_exit_qty} | Realized P&L: ₹{realized_pnl:.2f}",
            )
        logging.info(
            f"[BROKER SYNC CLOSED] user={user_id} sym={symbol} reason={exit_reason} "
            f"exit_price={avg_exit_price} qty={executed_exit_qty} pnl={realized_pnl}"
        )
        return {"id": trade_db_id, "status": "CLOSED", "exit_reason": exit_reason, "remaining_qty": 0}

    # 5. Partial Exit or Open Position Update
    partial_changed = executed_exit_qty > prev_exit_qty
    update_payload = {
        "status": "OPEN",
        "sym_id": sym_id,
        "executed_entry_qty": executed_entry_qty,
        "executed_exit_qty": executed_exit_qty,
        "remaining_qty": remaining_qty,
        "executed_price": round(avg_entry_price, 2),
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "last_synced_at": now_iso,
        "exit_order_ids": exit_order_ids_seen,
        "broker_trade_ids": exit_trade_ids_seen or entry_trade_ids,
    }
    if avg_exit_price is not None and executed_exit_qty > 0:
        update_payload["exit_price"] = round(avg_exit_price, 2)

    if partial_changed:
        # Adjust protective SL order qty at broker so SL does not over-exit!
        sl_prot_mode = str(trade.get("sl_protection_mode") or "INDEX_ONLY").upper()
        if sl_prot_mode == "OPTION_SL_PROTECTION" and sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
            sl_trigger = _safe_float(trade.get("protective_option_sl") or trade.get("sl"), 0.0) or 0.0
            if sl_trigger > 0:
                new_sl_id = order_manager.modify_sl_order_qty(
                    user_id=user_id,
                    sl_order_id=sl_order_id,
                    symboltoken=sym_id or "",
                    symbol=symbol,
                    new_qty=remaining_qty,
                    trigger_price=sl_trigger,
                    side=exit_side.lower(),
                )
                if new_sl_id:
                    sl_order_id = new_sl_id
                    update_payload["sl_order_id"] = new_sl_id

        _emit_user_log(
            user_id,
            f"📊 Partial exit detected at broker for {symbol}: Exited {executed_exit_qty}, "
            f"Remaining {remaining_qty} | Realized P&L: ₹{realized_pnl:.2f}",
        )
        logging.info(
            f"[BROKER SYNC PARTIAL] user={user_id} sym={symbol} "
            f"exited={executed_exit_qty} remaining={remaining_qty} realized_pnl={realized_pnl}"
        )

    # Sync running_bots active_trade qty/sl_order_id if bot is running
    try:
        import main
        with main.bot_lock:
            bot = main.running_bots.get(user_id)
            if bot and bot.get("active_trade") and str(bot["active_trade"].get("buy_order_id")) == entry_order_id:
                bot["active_trade"]["trade_qty"] = remaining_qty
                if sl_order_id:
                    bot["active_trade"]["sl_order_id"] = sl_order_id
    except Exception:
        pass

    safe_write_row(
        "broker_trades",
        lambda p: supabase.table("broker_trades").update(p).eq("id", trade_db_id).eq("user_id", user_id).execute(),
        update_payload,
    )
    return {
        "id": trade_db_id,
        "status": "OPEN",
        "executed_exit_qty": executed_exit_qty,
        "remaining_qty": remaining_qty,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
    }


def reconcile_user_trades(user_id: str) -> dict:
    """
    Reconcile all OPEN Supabase trades for `user_id` against Tradejini broker state.
    Runs only for approved accounts, prevents overlapping syncs per user,
    and never closes trades if broker API calls fail or account is disabled.
    """
    user_lock = _get_user_sync_lock(user_id)
    if not user_lock.acquire(blocking=False):
        logging.info(f"[BROKER SYNC] Skipping overlapping sync for {user_id} (already running).")
        return {"ok": True, "skipped": True, "reason": "Sync already in progress", "updated": []}

    try:
        acct_status = session_manager.get_account_status(user_id, force_refresh=True)
        if acct_status != "approved":
            err = f"Account status is '{acct_status}' — broker synchronization disabled"
            _set_user_sync_status(user_id, False, err)
            return {"ok": False, "error": err, "updated": []}

        try:
            open_res = supabase_retry(
                lambda: supabase.table("broker_trades")
                .select("*")
                .eq("user_id", user_id)
                .eq("status", "OPEN")
                .execute()
            )
            open_trades = open_res.data or []
        except Exception as exc:
            err = f"Supabase fetch failed: {exc}"
            logging.error(f"[BROKER SYNC] {err} for {user_id}")
            _set_user_sync_status(user_id, False, err)
            return {"ok": False, "error": err, "updated": []}

        # Check broker session via centralized session_manager
        session = session_manager.get_user_session(user_id)
        if not session:
            # Try auto-login only if user is approved and has open trades
            if open_trades:
                if not session_manager.attempt_broker_auto_login(user_id):
                    err = "No active broker session"
                    _set_user_sync_status(user_id, False, err)
                    return {"ok": False, "error": err, "updated": []}
            else:
                _set_user_sync_status(user_id, False, "Broker disconnected")
                return {"ok": False, "error": "Broker disconnected", "updated": []}

        pos_res = order_manager.get_broker_positions(user_id)
        if not pos_res["ok"]:
            err = pos_res.get("error") or "Failed to fetch broker positions"
            logging.warning(f"[BROKER SYNC] Aborting sync for {user_id} (positions API failed): {err}")
            _set_user_sync_status(user_id, False, err)
            return {"ok": False, "error": err, "updated": []}

        if not open_trades:
            _set_user_sync_status(user_id, True, None)
            return {"ok": True, "error": None, "updated": [], "positions": pos_res["positions"]}

        ord_res = order_manager.get_broker_orders(user_id)
        if not ord_res["ok"]:
            err = ord_res.get("error") or "Failed to fetch broker orders"
            logging.warning(f"[BROKER SYNC] Aborting close/update for {user_id} (orders API failed): {err}")
            _set_user_sync_status(user_id, False, err)
            return {"ok": False, "error": err, "updated": []}

        trd_res = order_manager.get_broker_trades(user_id)
        broker_trades_list = trd_res["trades"] if trd_res["ok"] else []

        updated = []
        for trade in open_trades:
            try:
                summary = _reconcile_single_trade(
                    user_id=user_id,
                    trade=trade,
                    positions=pos_res["positions"],
                    orders=ord_res["orders"],
                    trades=broker_trades_list,
                    trades_api_ok=trd_res["ok"],
                )
                updated.append(summary)
            except Exception as exc:
                logging.error(f"[BROKER SYNC] Error reconciling trade {trade.get('id')} for {user_id}: {exc}", exc_info=True)

        _set_user_sync_status(user_id, True, None)
        return {"ok": True, "error": None, "updated": updated, "positions": pos_res["positions"]}
    finally:
        user_lock.release()


def _get_users_needing_sync() -> list[str]:
    user_ids: set[str] = set()
    try:
        res = supabase_retry(
            lambda: supabase.table("broker_trades").select("user_id").eq("status", "OPEN").execute()
        )
        for row in (res.data or []):
            if row.get("user_id"):
                user_ids.add(row["user_id"])
    except Exception as exc:
        logging.error(f"[BROKER SYNC] Error querying open broker_trades: {exc}")

    try:
        import main
        with main.bot_lock:
            for uid in main.running_bots.keys():
                user_ids.add(uid)
    except Exception:
        pass

    return sorted(uid for uid in user_ids if session_manager.is_account_approved(uid))


def _broker_sync_loop() -> None:
    logging.info("[BROKER SYNC] Independent Real-Time Broker Synchronization loop started.")
    while True:
        try:
            users = _get_users_needing_sync()
            for uid in users:
                try:
                    reconcile_user_trades(uid)
                except Exception as exc:
                    logging.error(f"[BROKER SYNC] Unhandled error syncing user {uid}: {exc}")
        except Exception as exc:
            logging.error(f"[BROKER SYNC] Loop error: {exc}")
        time.sleep(SYNC_INTERVAL_SECONDS)


def start_broker_sync_engine() -> None:
    global _sync_engine_started
    with _sync_engine_lock:
        if not _sync_engine_started:
            t = threading.Thread(target=_broker_sync_loop, daemon=True, name="broker-sync-engine")
            t.start()
            _sync_engine_started = True
            logging.info("[BROKER SYNC] Started broker synchronization background engine.")


def build_active_trade_from_db_row(user_id: str, trade: dict) -> dict:
    """Construct the in-memory `active_trade` dict from a reconciled Supabase `broker_trades` row."""
    symbol = trade["symbol"]
    sym_id = _resolve_sym_id(symbol, trade.get("sym_id"))
    entry_side = (trade.get("entry_side") or trade.get("side") or "BUY").upper()
    trading_mode = (trade.get("trading_mode") or ("SELLER" if entry_side == "SELL" else "BUYER")).upper()
    exit_side = "BUY" if entry_side == "SELL" else "SELL"
    remaining_qty = _safe_int(trade.get("remaining_qty"), _safe_int(trade.get("qty"), 0))
    sl_order_id = trade.get("sl_order_id") or "NONE"
    sl_protection_mode = str(trade.get("sl_protection_mode") or "INDEX_ONLY").upper()
    if sl_protection_mode != "OPTION_SL_PROTECTION":
        sl_protection_mode = "INDEX_ONLY"

    protective_sl_active = False
    if sl_protection_mode == "OPTION_SL_PROTECTION":
        ord_res = order_manager.get_broker_orders(user_id)
        if ord_res["ok"]:
            if sl_order_id not in ("UNKNOWN", "NONE"):
                for o in ord_res["orders"]:
                    oid = str(o.get("orderId") or o.get("orderid") or "")
                    if oid == str(sl_order_id) and _order_status(o) in ("open", "pending", "trigger pending", "open pending"):
                        protective_sl_active = True
                        break
            if not protective_sl_active:
                found_sl = _find_open_sl_order_for_symbol(ord_res["orders"], symbol, sym_id, exit_side)
                if found_sl:
                    sl_order_id = found_sl
                    protective_sl_active = True
                else:
                    sl_order_id = "UNKNOWN"

    opt_type = trade.get("option_type")
    if not opt_type:
        sym_up = _norm_sym(symbol)
        if sym_up.endswith("CE"):
            opt_type = "CE"
        elif sym_up.endswith("PE"):
            opt_type = "PE"

    signal_direction = trade.get("signal_direction")
    if signal_direction:
        signal_direction = str(signal_direction).upper()
    elif opt_type in ("CE", "PE"):
        signal_direction = ("PE" if opt_type == "CE" else "CE") if trading_mode == "SELLER" else opt_type

    protective_opt_sl = _safe_float(trade.get("protective_option_sl"), None)
    if protective_opt_sl is None and sl_protection_mode == "OPTION_SL_PROTECTION":
        protective_opt_sl = _safe_float(trade.get("sl"), None)

    return {
        "db_trade_id": str(trade["id"]),
        "opt_tok": sym_id or "",
        "opt_sym": symbol,
        "index_name": trade.get("index_name") or "NIFTY",
        "expiry": trade.get("expiry"),
        "lots": _safe_int(trade.get("lots"), 1),
        "lot_size_used": _safe_int(trade.get("lot_size_used"), 0),
        "trade_qty": remaining_qty,
        "original_qty": _safe_int(trade.get("qty"), remaining_qty),
        "entry_price": float(trade.get("executed_price") or 0.0),
        "index_entry_price": _safe_float(trade.get("index_entry_price"), None),
        "index_sl": _safe_float(trade.get("index_sl"), None),
        "index_target": _safe_float(trade.get("index_target"), None),
        "risk_reward_ratio": trade.get("risk_reward_ratio") or "1:2",
        "sl_protection_mode": sl_protection_mode,
        "protective_option_sl": protective_opt_sl,
        "protective_sl_active": protective_sl_active,
        "option_sl": float(protective_opt_sl or trade.get("sl") or 0.0),
        "option_target": float(trade.get("index_target") or trade.get("target") or 0.0),
        "buy_order_id": str(trade.get("broker_order_id") or ""),
        "sl_order_id": sl_order_id,
        "trading_mode": trading_mode,
        "entry_side": entry_side,
        "exit_side": exit_side,
        "opt_type": opt_type,
        "signal_direction": signal_direction,
        "strategy_name": trade.get("strategy_name"),
    }


def recover_state_on_startup() -> dict:
    """
    Server restart recovery:
      1. Find users with bot_running=True or OPEN trades in Supabase.
      2. Load broker session (or auto-login from broker_configs if needed).
      3. Reconcile OPEN trades against actual Tradejini positions/orders/trades.
      4. Restore bot threads & active_trade ONLY for genuinely open positions or active bots.
      5. Never reopen or duplicate closed trades.
    """
    import main
    logging.info("[RECOVERY] Starting server restart recovery and broker reconciliation...")
    recovered_users = []
    closed_on_recovery = []

    try:
        users_res = supabase_retry(
            lambda: supabase.table("users").select("*").eq("bot_running", True).execute()
        )
        bot_running_users = {u["user_id"]: u for u in (users_res.data or [])}
    except Exception as exc:
        logging.error(f"[RECOVERY] Failed querying users: {exc}")
        bot_running_users = {}

    try:
        open_res = supabase_retry(
            lambda: supabase.table("broker_trades").select("*").eq("status", "OPEN").execute()
        )
        open_trades_by_user: dict[str, list[dict]] = {}
        for row in (open_res.data or []):
            uid = row.get("user_id")
            if uid:
                open_trades_by_user.setdefault(uid, []).append(row)
    except Exception as exc:
        logging.error(f"[RECOVERY] Failed querying open broker_trades: {exc}")
        open_trades_by_user = {}

    candidate_users = sorted(set(bot_running_users.keys()) | set(open_trades_by_user.keys()))

    for uid in candidate_users:
        try:
            acct_status = session_manager.get_account_status(uid, force_refresh=True)
            if acct_status != "approved":
                logging.info(f"[RECOVERY] Skipping user {uid} (status={acct_status}) — preserving DB trades without broker calls.")
                continue

            session = session_manager.get_user_session(uid)
            if not session:
                session_manager.attempt_broker_auto_login(uid)
                session = session_manager.get_user_session(uid)

            if not session:
                logging.warning(f"[RECOVERY] User {uid} has no valid broker session — skipping bot auto-resume.")
                continue

            sync_res = reconcile_user_trades(uid)
            for item in sync_res.get("updated", []):
                if item.get("status") == "CLOSED":
                    closed_on_recovery.append({"user_id": uid, **item})

            # Re-fetch genuinely open trades after reconciliation
            post_res = supabase_retry(
                lambda uid=uid: supabase.table("broker_trades")
                .select("*")
                .eq("user_id", uid)
                .eq("status", "OPEN")
                .order("created_at", desc=True)
                .execute()
            )
            still_open = post_res.data or []
            recovered_active = build_active_trade_from_db_row(uid, still_open[0]) if still_open else None

            should_resume_bot = (uid in bot_running_users) or (recovered_active is not None)
            if should_resume_bot:
                trading_mode = session_manager.get_user_trading_mode(uid)
                cfg_row = {}
                try:
                    cfg_res = supabase_retry(
                        lambda uid=uid: supabase.table("bot_configs")
                        .select("*")
                        .eq("user_id", uid)
                        .order("updated_at", desc=True)
                        .limit(1)
                        .execute()
                    )
                    if cfg_res and cfg_res.data:
                        cfg_row = cfg_res.data[0]
                except Exception:
                    pass

                user_config = {
                    "user_id": uid,
                    "strategy": cfg_row.get("strategy_name") or (recovered_active.get("strategy_name") if recovered_active else None) or "strategy_one",
                    "mode": cfg_row.get("mode") or "default",
                    "trading_mode": trading_mode,
                    "risk_reward_ratio": cfg_row.get("risk_reward_ratio") or (recovered_active.get("risk_reward_ratio") if recovered_active else None) or "1:2",
                    "sl_protection_mode": cfg_row.get("sl_protection_mode") or (recovered_active.get("sl_protection_mode") if recovered_active else None) or "INDEX_ONLY",
                    "sl": int(cfg_row.get("sl_points") or 20),
                    "target": int(cfg_row.get("target_points") or 40),
                    "index": cfg_row.get("index_name") or (recovered_active.get("index_name") if recovered_active else None) or "NIFTY",
                    "lots": int(cfg_row.get("lots") or (recovered_active.get("lots") if recovered_active else None) or 1),
                    "is_running": True,
                    "stop_requested": False,
                }
                started = main.start_bot(uid, user_config, recovered_active_trade=recovered_active)
                recovered_users.append({
                    "user_id": uid,
                    "bot_resumed": started,
                    "active_trade_restored": recovered_active is not None,
                })
                logging.info(
                    f"[RECOVERY] User {uid}: bot_resumed={started}, "
                    f"active_trade_restored={recovered_active is not None}"
                )
        except Exception as exc:
            logging.error(f"[RECOVERY] Error recovering user {uid}: {exc}", exc_info=True)

    return {"recovered_users": recovered_users, "closed_on_recovery": closed_on_recovery}
