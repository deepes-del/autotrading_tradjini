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
PENDING_SYNC_INTERVAL_SECONDS = 3.0

_sync_engine_started = False
_sync_engine_lock = threading.Lock()
_sync_stop_event = threading.Event()
_startup_recovery_ready = False
_startup_recovery_lock = threading.Lock()
_user_sync_locks: dict[str, threading.Lock] = {}
_user_sync_locks_guard = threading.Lock()


def is_startup_recovery_ready() -> bool:
    with _startup_recovery_lock:
        return bool(_startup_recovery_ready)


def set_startup_recovery_ready(ready: bool) -> None:
    global _startup_recovery_ready
    with _startup_recovery_lock:
        _startup_recovery_ready = bool(ready)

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


def register_bot_exit_order(
    user_id: str,
    exit_order_id: str,
    reason: str,
    bot_trade_uuid: str | None = None,
) -> None:
    """Record a bot-initiated exit order ID so reconciliation labels exit_reason accurately."""
    if not user_id or not exit_order_id:
        return
    with _hints_lock:
        _PENDING_EXIT_HINTS[(str(user_id), str(exit_order_id))] = {
            "reason": str(reason),
            "bot_trade_uuid": str(bot_trade_uuid) if bot_trade_uuid else None,
            "ts": time.time(),
        }


def _get_bot_exit_hint(user_id: str, order_id: str) -> dict | None:
    with _hints_lock:
        return _PENDING_EXIT_HINTS.get((str(user_id), str(order_id)))


def _get_bot_exit_reason(user_id: str, order_id: str) -> str | None:
    info = _get_bot_exit_hint(user_id, order_id)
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
    """Thread-safely synchronize main.running_bots[user_id]['active_trade'] by exact trade/order ID."""
    try:
        import main
        with main.bot_lock:
            bot = main.running_bots.get(user_id)
            if not bot:
                return
            current = bot.get("active_trade")
            if new_active is None:
                row_uuid = str(trade_row.get("bot_trade_uuid") or "")
                cur_uuid = str(current.get("bot_trade_uuid") or "") if current else ""
                row_id = str(trade_row.get("id") or "")
                cur_id = str(current.get("db_trade_id") or "") if current else ""
                row_ord = str(trade_row.get("entry_order_id") or trade_row.get("broker_order_id") or "")
                cur_ord = str(current.get("buy_order_id") or "") if current else ""
                if current is not None and (
                    (row_uuid and cur_uuid and row_uuid == cur_uuid)
                    or (row_id and cur_id and row_id == cur_id)
                    or (row_ord and cur_ord and row_ord == cur_ord)
                ):
                    bot["active_trade"] = None
                    bot["last_trade_closed_at"] = time.time()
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


def _is_bot_remark(row: dict) -> bool:
    rem = str(row.get("remarks") or row.get("tag") or "").strip().upper()
    return rem.startswith("BOT")


def _find_open_sl_order_for_symbol(orders: list[dict], symbol: str, sym_id: str | None, exit_side: str) -> str | None:
    """Only recover an open SL order if it carries a bot remark ('BOTSL...' / 'BOT...'); never touch manual orders."""
    for o in orders:
        if not _is_bot_remark(o):
            continue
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
    bot_trade_uuid = str(trade.get("bot_trade_uuid") or trade_db_id)
    symbol = trade["symbol"]
    sym_id = _resolve_sym_id(symbol, trade.get("sym_id"))
    entry_order_id = str(trade.get("entry_order_id") or trade.get("broker_order_id") or "")
    entry_side = (trade.get("entry_order_side") or trade.get("entry_side") or trade.get("side") or "BUY").upper()
    trading_mode = (trade.get("trading_mode") or ("SELLER" if entry_side == "SELL" else "BUYER")).upper()
    exit_side = (trade.get("exit_order_side") or trade.get("exit_side") or ("BUY" if entry_side == "SELL" else "SELL")).upper()
    original_qty = _safe_int(trade.get("entry_requested_qty") or trade.get("qty"), 0)
    prev_exit_qty = _safe_int(trade.get("exit_filled_qty") if trade.get("exit_filled_qty") is not None else trade.get("executed_exit_qty"), 0)
    stored_exit_ids = {str(x) for x in (trade.get("exit_order_ids") or []) if x}
    if trade.get("exit_order_id"):
        stored_exit_ids.add(str(trade["exit_order_id"]))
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

    # 1. Verify actual entry execution price & qty (deduplicated by tradeId)
    entry_fills = [
        tr for tr in trades
        if str(tr.get("orderId") or tr.get("orderid") or "") == entry_order_id
    ]
    executed_entry_qty = _safe_int(trade.get("entry_filled_qty") or trade.get("executed_entry_qty"), original_qty) or original_qty
    avg_entry_price = _safe_float(trade.get("executed_price"), 0.0) or 0.0
    entry_trade_ids: list[str] = []
    entry_order_records: list[dict] = list(trade.get("entry_order_records") or [])
    seen_entry_tids: set[str] = set()
    first_entry_ts: datetime.datetime | None = None

    if entry_fills:
        tot_q = 0
        tot_val = 0.0
        fresh_entry_records: list[dict] = []
        for tr in entry_fills:
            q = _safe_int(tr.get("qty") or tr.get("fillQty"), 0)
            p = _safe_float(tr.get("price") or tr.get("fillPrice"), 0.0) or 0.0
            tid = tr.get("tradeId") or tr.get("fillId") or tr.get("id")
            tid_s = str(tid) if tid else None
            if tid_s:
                if tid_s in seen_entry_tids:
                    continue
                seen_entry_tids.add(tid_s)
                entry_trade_ids.append(tid_s)
            if q > 0 and p > 0:
                tot_q += q
                tot_val += q * p
                ts_e = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
                if ts_e and (first_entry_ts is None or ts_e < first_entry_ts):
                    first_entry_ts = ts_e
                fresh_entry_records.append({
                    "order_id": entry_order_id,
                    "trade_id": tid_s,
                    "side": entry_side,
                    "filled_qty": q,
                    "price": round(p, 2),
                    "timestamp": ts_e.isoformat() if ts_e else None,
                })
        if tot_q > 0:
            executed_entry_qty = tot_q
            avg_entry_price = round(tot_val / tot_q, 2)
            entry_order_records = fresh_entry_records
    else:
        for o in orders:
            if str(o.get("orderId") or o.get("orderid") or "") == entry_order_id:
                fq = _safe_int(o.get("fillQty") or o.get("filledQty"), 0)
                ap = _safe_float(o.get("avgPrice") or o.get("fillPrice") or o.get("price"), 0.0)
                st_e = _order_status(o)
                if st_e in ("rejected", "cancelled", "canceled") and fq == 0:
                    executed_entry_qty = 0
                elif fq > 0:
                    executed_entry_qty = fq
                if ap and ap > 0:
                    avg_entry_price = round(ap, 2)
                ts_o = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
                if ts_o and (first_entry_ts is None or ts_o < first_entry_ts):
                    first_entry_ts = ts_o
                if fq > 0 and ap and ap > 0 and not entry_order_records:
                    entry_order_records = [{
                        "order_id": entry_order_id,
                        "trade_id": None,
                        "side": entry_side,
                        "filled_qty": fq,
                        "price": round(ap, 2),
                        "timestamp": ts_o.isoformat() if ts_o else None,
                    }]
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
        net_qty = 0
        broker_open_qty = 0

    # 3. Collect ONLY verified bot-owned exit fills / orders (never match manual/unknown orders)
    used_order_ids, used_trade_ids = _collect_prior_attributed_ids(user_id, symbol, trade_db_id)

    order_by_id: dict[str, dict] = {}
    for o in orders:
        oid_k = str(o.get("orderId") or o.get("orderid") or "")
        if oid_k:
            order_by_id[oid_k] = o

    def _is_verified_bot_exit(oid: str, row: dict | None = None) -> bool:
        if not oid or oid == entry_order_id or oid in used_order_ids:
            return False
        if oid in stored_exit_ids:
            return True
        if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE") and oid == str(sl_order_id):
            return True
        hint = _get_bot_exit_hint(user_id, oid)
        if hint is not None:
            h_uuid = hint.get("bot_trade_uuid")
            if not h_uuid or h_uuid == bot_trade_uuid:
                return True
        ord_row = order_by_id.get(oid) or row
        if ord_row and _is_bot_remark(ord_row):
            return True
        return False

    exit_fills: list[dict] = []
    exit_order_ids_seen: list[str] = []
    exit_trade_ids_seen: list[str] = []
    seen_trade_keys: set[str] = set()

    for tr in trades:
        if not _row_matches_instrument(tr, symbol, sym_id):
            continue
        if _order_side(tr) != exit_side:
            continue
        oid = str(tr.get("orderId") or tr.get("orderid") or "")
        tid = str(tr.get("tradeId") or tr.get("fillId") or tr.get("id") or "")
        if not _is_verified_bot_exit(oid, tr):
            continue
        if tid and (tid in used_trade_ids or tid in seen_trade_keys):
            continue
        tr_ts = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
        if entry_ts and tr_ts and tr_ts < entry_ts:
            continue
        if tid:
            seen_trade_keys.add(tid)
        exit_fills.append(tr)
        if oid not in exit_order_ids_seen:
            exit_order_ids_seen.append(oid)
        if tid and tid not in exit_trade_ids_seen:
            exit_trade_ids_seen.append(tid)

    # Supplement from completed bot-owned exit orders not covered by trades list
    covered_order_ids = set(exit_order_ids_seen)
    completed_exit_orders: list[dict] = []
    for o in orders:
        if not _row_matches_instrument(o, symbol, sym_id):
            continue
        if _order_side(o) != exit_side:
            continue
        oid = str(o.get("orderId") or o.get("orderid") or "")
        if not _is_verified_bot_exit(oid, o):
            continue
        st = _order_status(o)
        fq = _safe_int(o.get("fillQty") or o.get("filledQty"), 0)
        if st not in ("complete", "completed", "executed") and fq <= 0:
            continue
        o_ts = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
        if entry_ts and o_ts and o_ts < entry_ts:
            continue
        completed_exit_orders.append(o)
        if oid not in exit_order_ids_seen:
            exit_order_ids_seen.append(oid)

    avg_exit_price: float | None = None
    latest_exit_ts: datetime.datetime | None = None
    total_exit_fill_qty = 0
    total_exit_fill_val = 0.0
    per_order_ledger: dict[str, dict] = {}

    for tr in exit_fills:
        oid = str(tr.get("orderId") or tr.get("orderid") or "")
        q = _safe_int(tr.get("qty") or tr.get("fillQty"), 0)
        p = _safe_float(tr.get("price") or tr.get("fillPrice"), 0.0) or 0.0
        ts_val = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
        if q > 0 and p > 0:
            total_exit_fill_qty += q
            total_exit_fill_val += q * p
            rec = per_order_ledger.setdefault(oid, {
                "order_id": oid,
                "side": exit_side,
                "filled_qty": 0,
                "val": 0.0,
                "timestamp": ts_val.isoformat() if ts_val else None,
                "reason": _get_bot_exit_reason(user_id, oid) or ("SL_HIT" if sl_order_id and oid == str(sl_order_id) else "BOT_EXIT"),
            })
            rec["filled_qty"] += q
            rec["val"] += q * p
        if ts_val and (latest_exit_ts is None or ts_val > latest_exit_ts):
            latest_exit_ts = ts_val

    for o in completed_exit_orders:
        oid = str(o.get("orderId") or o.get("orderid") or "")
        ts_val = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
        if ts_val and (latest_exit_ts is None or ts_val > latest_exit_ts):
            latest_exit_ts = ts_val
        if oid in covered_order_ids:
            continue
        q = _safe_int(o.get("fillQty") or o.get("filledQty") or o.get("qty"), 0)
        p = _safe_float(o.get("avgPrice") or o.get("fillPrice") or o.get("price"), 0.0) or 0.0
        if q > 0 and p > 0:
            total_exit_fill_qty += q
            total_exit_fill_val += q * p
            per_order_ledger[oid] = {
                "order_id": oid,
                "side": exit_side,
                "filled_qty": q,
                "val": q * p,
                "timestamp": ts_val.isoformat() if ts_val else None,
                "reason": _get_bot_exit_reason(user_id, oid) or ("SL_HIT" if sl_order_id and oid == str(sl_order_id) else "BOT_EXIT"),
            }

    exit_order_records = [
        {
            "order_id": r["order_id"],
            "side": r["side"],
            "filled_qty": r["filled_qty"],
            "avg_price": round(r["val"] / r["filled_qty"], 2) if r["filled_qty"] > 0 else None,
            "timestamp": r["timestamp"],
            "reason": r["reason"],
        }
        for r in per_order_ledger.values()
    ]

    # Strict bot-owned remaining qty: computed ONLY from verified bot-owned fills
    executed_exit_qty = min(executed_entry_qty, total_exit_fill_qty) if executed_entry_qty > 0 else total_exit_fill_qty
    remaining_qty = max(0, executed_entry_qty - executed_exit_qty) if executed_entry_qty > 0 else 0

    pos_exit_avg = None
    if total_exit_fill_qty > 0:
        avg_exit_price = round(total_exit_fill_val / total_exit_fill_qty, 2)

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

    # Never use account-level pos["realised"] or pos_exit_avg for bot P&L.
    if total_exit_fill_qty > 0 and executed_exit_qty > 0 and avg_entry_price > 0:
        unrounded_exit_avg = total_exit_fill_val / total_exit_fill_qty
        realized_pnl = _compute_pnl(trading_mode, entry_side, avg_entry_price, unrounded_exit_avg, executed_exit_qty)
    else:
        realized_pnl = 0.0

    unrealized_pnl = (
        _compute_pnl(trading_mode, entry_side, avg_entry_price, pos_ltp, remaining_qty)
        if (remaining_qty > 0 and pos_ltp is not None and avg_entry_price > 0)
        else 0.0
    )
    total_gross_pnl = round(realized_pnl + unrealized_pnl, 2)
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

        # Determine exit reason from bot-owned exit order hints or SL order ID
        exit_reason = "BOT_EXIT"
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

        # Cancel any remaining open protective SL order (only if verified bot-owned)
        if sl_order_id and sl_order_id not in ("UNKNOWN", "NONE"):
            if order_manager.is_sl_order_active(user_id, sl_order_id):
                order_manager.cancel_order(user_id, sl_order_id)

        closed_at_iso = latest_exit_ts.isoformat() if latest_exit_ts else now_iso
        entry_exec_iso = (
            first_entry_ts.isoformat()
            if first_entry_ts is not None
            else (trade.get("entry_execution_time") or trade.get("entry_order_timestamp") or trade.get("entry_timestamp") or trade.get("created_at"))
        )

        pnl_ver_status = "VERIFIED" if (is_entry_rejected or (avg_exit_price is not None and avg_entry_price > 0)) else "UNVERIFIED"
        update_payload = {
            "status": "CLOSED",
            "reconciliation_status": "CLOSED",
            "pnl_verification_status": pnl_ver_status,
            "sym_id": sym_id,
            "executed_entry_qty": executed_entry_qty,
            "entry_filled_qty": executed_entry_qty,
            "executed_exit_qty": executed_exit_qty,
            "exit_filled_qty": executed_exit_qty,
            "remaining_qty": 0,
            "remaining_bot_qty": 0,
            "executed_price": round(avg_entry_price, 2),
            "exit_price": round(avg_exit_price, 2) if avg_exit_price is not None else None,
            "realized_pnl": realized_pnl,
            "unrealized_pnl": 0.0,
            "total_gross_pnl": realized_pnl,
            "exit_reason": exit_reason,
            "entry_execution_time": entry_exec_iso,
            "exit_execution_time": closed_at_iso,
            "exit_order_timestamp": closed_at_iso,
            "closed_at": closed_at_iso,
            "last_synced_at": now_iso,
            "exit_order_id": exit_order_ids_seen[-1] if exit_order_ids_seen else None,
            "exit_order_ids": exit_order_ids_seen,
            "entry_order_records": entry_order_records,
            "exit_order_records": exit_order_records,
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

    # 5. Manual Exit / Prior-Day Close Sync when broker_open_qty < remaining_qty
    #    (Never leave closed/manual-exited/prior-day trades stuck OPEN in DB.)
    baseline_net_qty = trade.get("baseline_net_qty")
    bot_signed_delta = remaining_qty if entry_side == "BUY" else -remaining_qty
    baseline_verified = (
        baseline_net_qty is not None
        and net_qty == (_safe_int(baseline_net_qty, 0) + bot_signed_delta)
    )
    if broker_open_qty < remaining_qty and not baseline_verified:
        # Look for matching opposing-side fills/orders on Tradejini (manual exit from Tradejini app/web)
        manual_fills: list[dict] = []
        manual_orders: list[dict] = []
        manual_oids: list[str] = []
        manual_tids: list[str] = []
        for tr in trades:
            if not _row_matches_instrument(tr, symbol, sym_id):
                continue
            if _order_side(tr) != exit_side:
                continue
            oid = str(tr.get("orderId") or tr.get("orderid") or "")
            tid = str(tr.get("tradeId") or tr.get("fillId") or tr.get("id") or "")
            if oid == entry_order_id or (oid and oid in used_order_ids) or (tid and tid in used_trade_ids):
                continue
            tr_ts = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
            if entry_ts and tr_ts and tr_ts < entry_ts:
                continue
            manual_fills.append(tr)
            if oid and oid not in manual_oids:
                manual_oids.append(oid)
            if tid and tid not in manual_tids:
                manual_tids.append(tid)

        for o in orders:
            if not _row_matches_instrument(o, symbol, sym_id):
                continue
            if _order_side(o) != exit_side:
                continue
            oid = str(o.get("orderId") or o.get("orderid") or "")
            if oid == entry_order_id or (oid and oid in used_order_ids):
                continue
            st = _order_status(o)
            fq = _safe_int(o.get("fillQty") or o.get("filledQty"), 0)
            if st not in ("complete", "completed", "executed") and fq <= 0:
                continue
            o_ts = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
            if entry_ts and o_ts and o_ts < entry_ts:
                continue
            manual_orders.append(o)
            if oid and oid not in manual_oids:
                manual_oids.append(oid)

        # Check if trade is from a prior IST day (stale open row after day rollover)
        is_prior_day = False
        try:
            import pytz
            ist_tz = pytz.timezone("Asia/Kolkata")
            created_dt = _parse_ts(trade.get("entry_execution_time") or trade.get("created_at"))
            if created_dt is not None:
                is_prior_day = created_dt.astimezone(ist_tz).date() < datetime.datetime.now(ist_tz).date()
        except Exception:
            is_prior_day = False

        if broker_open_qty == 0 and (manual_fills or manual_orders or is_prior_day):
            m_qty = 0
            m_val = 0.0
            m_latest_ts = latest_exit_ts
            for tr in manual_fills:
                q = _safe_int(tr.get("qty") or tr.get("fillQty"), 0)
                p = _safe_float(tr.get("price") or tr.get("fillPrice"), 0.0) or 0.0
                ts_v = _parse_ts(tr.get("exchTime") or tr.get("time") or tr.get("timestamp"))
                if q > 0 and p > 0:
                    m_qty += q
                    m_val += q * p
                if ts_v and (m_latest_ts is None or ts_v > m_latest_ts):
                    m_latest_ts = ts_v
            if m_qty == 0:
                for o in manual_orders:
                    q = _safe_int(o.get("fillQty") or o.get("filledQty") or o.get("qty"), 0)
                    p = _safe_float(o.get("avgPrice") or o.get("fillPrice") or o.get("price"), 0.0) or 0.0
                    ts_v = _parse_ts(o.get("exchTime") or o.get("orderTime") or o.get("time"))
                    if q > 0 and p > 0:
                        m_qty += q
                        m_val += q * p
                    if ts_v and (m_latest_ts is None or ts_v > m_latest_ts):
                        m_latest_ts = ts_v

            m_avg_px = round(m_val / m_qty, 2) if m_qty > 0 else (avg_exit_price or pos_ltp)
            m_exit_qty = executed_entry_qty if executed_entry_qty > 0 else m_qty
            m_reason = "MANUAL_EXIT" if (manual_fills or manual_orders) else "DAY_END_CLOSED"
            m_pnl = (
                _compute_pnl(trading_mode, entry_side, avg_entry_price, m_avg_px, m_exit_qty)
                if (m_avg_px is not None and avg_entry_price > 0 and m_exit_qty > 0)
                else realized_pnl
            )
            m_closed_iso = m_latest_ts.isoformat() if m_latest_ts else now_iso
            m_entry_iso = (
                first_entry_ts.isoformat()
                if first_entry_ts is not None
                else (trade.get("entry_execution_time") or trade.get("entry_order_timestamp") or trade.get("entry_timestamp") or trade.get("created_at"))
            )
            all_exit_oids = list(exit_order_ids_seen)
            for oid in manual_oids:
                if oid not in all_exit_oids:
                    all_exit_oids.append(oid)
            all_tids = list(exit_trade_ids_seen or entry_trade_ids)
            for tid in manual_tids:
                if tid not in all_tids:
                    all_tids.append(tid)

            m_payload = {
                "status": "CLOSED",
                "reconciliation_status": "CLOSED",
                "pnl_verification_status": "VERIFIED" if (m_avg_px is not None and avg_entry_price > 0) else "UNVERIFIED",
                "sym_id": sym_id,
                "executed_entry_qty": executed_entry_qty,
                "entry_filled_qty": executed_entry_qty,
                "executed_exit_qty": m_exit_qty,
                "exit_filled_qty": m_exit_qty,
                "remaining_qty": 0,
                "remaining_bot_qty": 0,
                "executed_price": round(avg_entry_price, 2),
                "exit_price": round(m_avg_px, 2) if m_avg_px is not None else None,
                "realized_pnl": m_pnl,
                "unrealized_pnl": 0.0,
                "total_gross_pnl": m_pnl,
                "exit_reason": m_reason,
                "entry_execution_time": m_entry_iso,
                "exit_execution_time": m_closed_iso,
                "exit_order_timestamp": m_closed_iso,
                "closed_at": m_closed_iso,
                "last_synced_at": now_iso,
                "exit_order_id": all_exit_oids[-1] if all_exit_oids else None,
                "exit_order_ids": all_exit_oids,
                "broker_trade_ids": all_tids,
            }
            safe_write_row(
                "broker_trades",
                lambda p: supabase.table("broker_trades").update(p).eq("id", trade_db_id).eq("user_id", user_id).execute(),
                m_payload,
            )
            _update_running_bot_active_trade(user_id, trade, None)
            _emit_user_log(
                user_id,
                f"👤 Trade synced CLOSED ({m_reason}): {symbol} | Exited Qty: {m_exit_qty} | Realized P&L: ₹{m_pnl:.2f}",
            )
            return {"id": trade_db_id, "status": "CLOSED", "exit_reason": m_reason, "remaining_qty": 0}

    # 6. Open / Partial Bot Exit Update
    reconcile_status = "VERIFIED"
    partial_changed = executed_exit_qty > prev_exit_qty
    pnl_ver_status = "VERIFIED" if avg_entry_price > 0 and executed_entry_qty > 0 else "UNVERIFIED"
    entry_exec_iso_open = (
        first_entry_ts.isoformat()
        if first_entry_ts is not None
        else (trade.get("entry_execution_time") or trade.get("entry_order_timestamp") or trade.get("entry_timestamp") or trade.get("created_at"))
    )
    update_payload = {
        "status": "OPEN",
        "reconciliation_status": reconcile_status,
        "pnl_verification_status": pnl_ver_status,
        "sym_id": sym_id,
        "executed_entry_qty": executed_entry_qty,
        "entry_filled_qty": executed_entry_qty,
        "executed_exit_qty": executed_exit_qty,
        "exit_filled_qty": executed_exit_qty,
        "remaining_qty": remaining_qty,
        "remaining_bot_qty": remaining_qty,
        "executed_price": round(avg_entry_price, 2),
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "total_gross_pnl": total_gross_pnl,
        "entry_execution_time": entry_exec_iso_open,
        "last_synced_at": now_iso,
        "exit_order_ids": exit_order_ids_seen,
        "entry_order_records": entry_order_records,
        "exit_order_records": exit_order_records,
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

    # Sync running_bots active_trade qty/sl_order_id if bot is running (match by exact ID, never symbol)
    try:
        import main
        with main.bot_lock:
            bot = main.running_bots.get(user_id)
            if bot and bot.get("active_trade"):
                cur = bot["active_trade"]
                if (
                    str(cur.get("bot_trade_uuid") or "") == bot_trade_uuid
                    or str(cur.get("db_trade_id") or "") == trade_db_id
                    or str(cur.get("buy_order_id") or "") == entry_order_id
                ):
                    cur["trade_qty"] = remaining_qty
                    cur["remaining_bot_qty"] = remaining_qty
                    if sl_order_id:
                        cur["sl_order_id"] = sl_order_id
    except Exception:
        pass

    safe_write_row(
        "broker_trades",
        lambda p: supabase.table("broker_trades").update(p).eq("id", trade_db_id).eq("user_id", user_id).execute(),
        update_payload,
    )
    return {
        "id": trade_db_id,
        "bot_trade_uuid": bot_trade_uuid,
        "status": "OPEN",
        "reconciliation_status": reconcile_status,
        "executed_exit_qty": executed_exit_qty,
        "remaining_qty": remaining_qty,
        "remaining_bot_qty": remaining_qty,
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

        import pending_orders
        pending_row = pending_orders.get_unresolved_pending_order(user_id)

        # Check broker session via centralized session_manager
        session = session_manager.get_user_session(user_id)
        if not session:
            # Try auto-login if user is approved and has OPEN broker_trades OR unresolved pending orders
            if open_trades or pending_row is not None:
                if not session_manager.attempt_broker_auto_login(user_id):
                    err = "No active broker session"
                    _set_user_sync_status(user_id, False, err)
                    return {"ok": False, "error": err, "updated": []}
            else:
                _set_user_sync_status(user_id, False, "Broker disconnected")
                return {"ok": False, "error": "Broker disconnected", "updated": []}

        # Reconcile any unresolved pending entry orders first so late fills are captured
        # and terminal cancellations/rejections release client entry protection.
        if pending_row is not None:
            try:
                pending_orders.reconcile_pending_order(pending_row)
            except Exception as pend_exc:
                logging.warning(f"[BROKER SYNC] Pending order reconcile warning for {user_id}: {pend_exc}")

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

    try:
        import pending_orders
        for p_row in pending_orders.get_all_unresolved_pending_orders():
            if p_row.get("user_id"):
                user_ids.add(p_row["user_id"])
    except Exception:
        pass

    return sorted(uid for uid in user_ids if session_manager.is_account_approved(uid))


def reconcile_pending_orders_once() -> int:
    """
    Reconcile all unresolved `broker_pending_orders` across approved users.
    Returns count of unresolved orders inspected.
    """
    import pending_orders
    rows = pending_orders.get_all_unresolved_pending_orders()
    count = 0
    for row in rows:
        uid = row.get("user_id")
        if not uid or not session_manager.is_account_approved(uid):
            continue
        count += 1
        user_lock = _get_user_sync_lock(uid)
        if not user_lock.acquire(blocking=False):
            continue
        try:
            if not session_manager.get_user_session(uid):
                session_manager.attempt_broker_auto_login(uid)
            if session_manager.get_user_session(uid):
                pending_orders.reconcile_pending_order(row)
        except Exception as exc:
            logging.warning(f"[PENDING SYNC] Error reconciling {uid}: {exc}")
        finally:
            user_lock.release()
    return count


def _pending_order_sync_loop() -> None:
    logging.info(f"[PENDING SYNC] Fast pending-order reconciliation loop started ({PENDING_SYNC_INTERVAL_SECONDS:.1f}s).")
    while not _sync_stop_event.is_set():
        t0 = time.monotonic()
        try:
            reconcile_pending_orders_once()
        except Exception as exc:
            logging.error(f"[PENDING SYNC] Loop error: {exc}")
        elapsed = time.monotonic() - t0
        wait_s = max(0.2, PENDING_SYNC_INTERVAL_SECONDS - elapsed)
        _sync_stop_event.wait(wait_s)


def _broker_sync_loop() -> None:
    logging.info("[BROKER SYNC] Independent Real-Time Broker Synchronization loop started.")
    while not _sync_stop_event.is_set():
        t0 = time.monotonic()
        try:
            users = _get_users_needing_sync()
            for uid in users:
                if _sync_stop_event.is_set():
                    break
                try:
                    reconcile_user_trades(uid)
                except Exception as exc:
                    logging.error(f"[BROKER SYNC] Unhandled error syncing user {uid}: {exc}")
        except Exception as exc:
            logging.error(f"[BROKER SYNC] Loop error: {exc}")
        elapsed = time.monotonic() - t0
        _sync_stop_event.wait(max(1.0, SYNC_INTERVAL_SECONDS - elapsed))


def stop_broker_sync_engine() -> None:
    _sync_stop_event.set()


def start_broker_sync_engine() -> None:
    global _sync_engine_started
    with _sync_engine_lock:
        if not _sync_engine_started:
            _sync_stop_event.clear()
            t = threading.Thread(target=_broker_sync_loop, daemon=True, name="broker-sync-engine")
            t.start()
            t_pend = threading.Thread(target=_pending_order_sync_loop, daemon=True, name="pending-order-sync")
            t_pend.start()
            _sync_engine_started = True
            logging.info("[BROKER SYNC] Started broker synchronization & fast pending-order reconciliation engines.")


def build_active_trade_from_db_row(user_id: str, trade: dict) -> dict:
    """Construct the in-memory `active_trade` dict from a reconciled Supabase `broker_trades` row."""
    symbol = trade["symbol"]
    sym_id = _resolve_sym_id(symbol, trade.get("sym_id"))
    trading_mode = session_manager.normalize_trading_mode(
        trade.get("trading_mode")
        or ("SELLER" if str(trade.get("entry_order_side") or trade.get("entry_side") or trade.get("side") or "").upper() == "SELL" else "BUYER")
    )
    entry_side = (
        trade.get("entry_order_side")
        or trade.get("entry_side")
        or trade.get("side")
        or ("SELL" if trading_mode == "SELLER" else "BUY")
    ).upper()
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
        "bot_trade_uuid": str(trade.get("bot_trade_uuid") or trade["id"]),
        "db_trade_id": str(trade["id"]),
        "opt_tok": sym_id or "",
        "opt_sym": symbol,
        "index_name": trade.get("index_name") or "NIFTY",
        "expiry": trade.get("expiry"),
        "lots": _safe_int(trade.get("lots"), 1),
        "lot_size_used": _safe_int(trade.get("lot_size_used"), 0),
        "trade_qty": remaining_qty,
        "remaining_bot_qty": _safe_int(trade.get("remaining_bot_qty"), remaining_qty),
        "baseline_net_qty": _safe_int(trade.get("baseline_net_qty"), None) if trade.get("baseline_net_qty") is not None else None,
        "entry_epoch": _parse_ts(trade.get("entry_order_timestamp") or trade.get("entry_timestamp") or trade.get("created_at")).timestamp() if _parse_ts(trade.get("entry_order_timestamp") or trade.get("entry_timestamp") or trade.get("created_at")) else 0.0,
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


def normalize_trade_for_display(
    raw_t: dict,
    user_id: str,
    current_ltp: float | None = None,
    monitoring_status: str | None = None,
    last_index_ltp_update: float | None = None,
    last_sync_at: str | None = None,
) -> dict:
    """
    Single shared P&L and execution-ledger normalization service used by BOTH
    the Client Dashboard (/api/trades) and Admin Panel (/admin/broker-trades).
    Never invents charges; marks ambiguous/missing ownership as UNVERIFIED.
    """
    t = dict(raw_t)
    status_up = str(t.get("status") or "OPEN").upper()
    entry_side = str(t.get("entry_order_side") or t.get("entry_side") or t.get("side") or "BUY").upper()
    trading_mode = session_manager.normalize_trading_mode(
        t.get("trading_mode") or ("SELLER" if entry_side == "SELL" else "BUYER")
    )
    exit_side = str(t.get("exit_order_side") or t.get("exit_side") or ("BUY" if entry_side == "SELL" else "SELL")).upper()
    is_seller = (trading_mode == "SELLER") or (entry_side == "SELL")

    orig_qty = _safe_int(t.get("entry_requested_qty") if t.get("entry_requested_qty") is not None else t.get("qty"), 0)
    entry_qty = _safe_int(t.get("entry_filled_qty") if t.get("entry_filled_qty") is not None else (t.get("executed_entry_qty") or orig_qty), 0)
    exit_reason_up = str(t.get("exit_reason") or "").upper()
    raw_exit_qty = t.get("exit_filled_qty") if t.get("exit_filled_qty") is not None else t.get("executed_exit_qty")
    if raw_exit_qty is not None and (_safe_int(raw_exit_qty, 0) > 0 or status_up == "OPEN" or exit_reason_up == "ENTRY_REJECTED"):
        exit_qty = _safe_int(raw_exit_qty, 0)
    elif status_up == "CLOSED" and (t.get("exit_price") is not None or t.get("closed_at") is not None):
        exit_qty = entry_qty
    else:
        exit_qty = 0

    rem_raw = t.get("remaining_bot_qty") if t.get("remaining_bot_qty") is not None else t.get("remaining_qty")
    rem_qty = _safe_int(rem_raw, 0) if rem_raw is not None else (0 if status_up == "CLOSED" else max(0, entry_qty - exit_qty))

    entry_price = float(_safe_float(t.get("executed_price"), 0.0) or 0.0)
    exit_price = _safe_float(t.get("exit_price"), None)

    raw_recon = str(t.get("reconciliation_status") or ("CLOSED" if status_up == "CLOSED" else "VERIFIED")).upper()
    recon_status = "CLOSED" if status_up == "CLOSED" else ("VERIFIED" if raw_recon == "AMBIGUOUS" else raw_recon)

    exit_recs = list(t.get("exit_order_records") or [])
    if exit_recs and entry_price > 0:
        rec_realized = 0.0
        rec_qty = 0
        rec_val = 0.0
        for r in exit_recs:
            if not isinstance(r, dict):
                continue
            rq = _safe_int(r.get("filled_qty"), 0)
            rp = _safe_float(r.get("avg_price") if r.get("avg_price") is not None else r.get("price"), None)
            if rq > 0 and rp is not None:
                rec_qty += rq
                rec_val += rq * rp
                rec_realized += ((entry_price - rp) if is_seller else (rp - entry_price)) * rq
        if rec_qty > 0:
            realized_pnl = round(rec_realized, 2)
            if exit_price is None:
                exit_price = round(rec_val / rec_qty, 2)
        else:
            realized_pnl = float(_safe_float(t.get("realized_pnl"), 0.0) or 0.0)
    elif t.get("realized_pnl") is not None and (float(t["realized_pnl"]) != 0.0 or status_up == "CLOSED" or exit_qty > 0):
        realized_pnl = float(t["realized_pnl"])
    elif exit_price is not None and exit_qty > 0 and entry_price > 0:
        realized_pnl = round(((entry_price - exit_price) if is_seller else (exit_price - entry_price)) * exit_qty, 2)
    else:
        realized_pnl = 0.0

    if status_up == "OPEN" and rem_qty > 0 and current_ltp is not None and entry_price > 0:
        unrealized_pnl = round(((entry_price - float(current_ltp)) if is_seller else (float(current_ltp) - entry_price)) * rem_qty, 2)
    elif status_up == "OPEN":
        unrealized_pnl = float(_safe_float(t.get("unrealized_pnl"), 0.0) or 0.0)
    else:
        unrealized_pnl = 0.0

    total_gross_pnl = round(realized_pnl + unrealized_pnl, 2)

    if status_up == "CLOSED":
        pnl_ver = "VERIFIED" if (exit_reason_up == "ENTRY_REJECTED" or (exit_price is not None and entry_price > 0)) else "UNVERIFIED"
    else:
        pnl_ver = "VERIFIED" if (entry_price > 0 and entry_qty > 0) else "UNVERIFIED"

    brokerage_charges = _safe_float(t.get("brokerage_charges"), None)
    net_pnl = round(total_gross_pnl - brokerage_charges, 2) if brokerage_charges is not None else None

    t_uuid = str(t.get("bot_trade_uuid") or t.get("id") or "")
    entry_oid = str(t.get("entry_order_id") or t.get("broker_order_id") or "")

    # ── Broker-confirmed Entry & Exit Execution Timestamps (UTC + Asia/Kolkata IST) ──
    entry_recs = list(t.get("entry_order_records") or [])
    entry_rec_ts = [
        _parse_ts(r.get("timestamp"))
        for r in entry_recs
        if isinstance(r, dict) and r.get("timestamp")
    ]
    entry_rec_ts = [x for x in entry_rec_ts if x is not None]
    if entry_rec_ts:
        entry_dt = min(entry_rec_ts)
        entry_time_source = "BROKER_FILL"
    else:
        raw_entry_ts = t.get("entry_execution_time") or t.get("entry_order_timestamp") or t.get("entry_timestamp") or t.get("created_at")
        entry_dt = _parse_ts(raw_entry_ts)
        entry_time_source = "ORDER_FALLBACK" if entry_dt is not None else "NONE"

    if status_up == "CLOSED":
        exit_rec_ts = [
            _parse_ts(r.get("timestamp"))
            for r in exit_recs
            if isinstance(r, dict) and r.get("timestamp")
        ]
        exit_rec_ts = [x for x in exit_rec_ts if x is not None]
        if exit_rec_ts:
            exit_dt = max(exit_rec_ts)
            exit_time_source = "BROKER_FILL"
        else:
            raw_exit_ts = t.get("exit_execution_time") or t.get("exit_order_timestamp") or t.get("closed_at")
            exit_dt = _parse_ts(raw_exit_ts)
            exit_time_source = "ORDER_FALLBACK" if exit_dt is not None else "NONE"
    else:
        exit_dt = None
        exit_time_source = "NONE"

    import pytz
    ist_tz = pytz.timezone("Asia/Kolkata")
    if entry_dt is not None:
        entry_ist = entry_dt.astimezone(ist_tz)
        entry_date_ist = entry_ist.strftime("%d %b %Y")
        entry_time_ist = entry_ist.strftime("%H:%M:%S")
        entry_datetime_ist = f"{entry_date_ist}, {entry_time_ist}"
        entry_exec_utc = entry_dt.astimezone(datetime.timezone.utc).isoformat()
    else:
        entry_date_ist = "--"
        entry_time_ist = "--"
        entry_datetime_ist = "--"
        entry_exec_utc = None

    if exit_dt is not None:
        exit_ist = exit_dt.astimezone(ist_tz)
        exit_date_ist = exit_ist.strftime("%d %b %Y")
        exit_time_ist = exit_ist.strftime("%H:%M:%S")
        exit_datetime_ist = f"{exit_date_ist}, {exit_time_ist}"
        exit_exec_utc = exit_dt.astimezone(datetime.timezone.utc).isoformat()
    else:
        exit_date_ist = "--"
        exit_time_ist = "--"
        exit_datetime_ist = "--"
        exit_exec_utc = None

    return {
        **t,
        "bot_trade_uuid": t_uuid,
        "entry_order_id": entry_oid,
        "entry_execution_time": entry_exec_utc,
        "exit_execution_time": exit_exec_utc,
        "entry_order_timestamp": t.get("entry_order_timestamp") or entry_exec_utc,
        "exit_order_timestamp": t.get("exit_order_timestamp") or exit_exec_utc,
        "entry_date_ist": entry_date_ist,
        "entry_time_ist": entry_time_ist,
        "entry_datetime_ist": entry_datetime_ist,
        "exit_date_ist": exit_date_ist,
        "exit_time_ist": exit_time_ist,
        "exit_datetime_ist": exit_datetime_ist,
        "entry_time_source": entry_time_source,
        "exit_time_source": exit_time_source,
        "trading_mode": trading_mode,
        "entry_side": entry_side,
        "entry_order_side": entry_side,
        "exit_side": exit_side,
        "exit_order_side": exit_side,
        "original_qty": orig_qty,
        "entry_requested_qty": orig_qty,
        "executed_entry_qty": entry_qty,
        "entry_filled_qty": entry_qty,
        "executed_exit_qty": exit_qty,
        "exit_filled_qty": exit_qty,
        "remaining_qty": rem_qty,
        "remaining_bot_qty": rem_qty,
        "executed_price": round(entry_price, 2),
        "exit_price": round(exit_price, 2) if exit_price is not None else None,
        "current_ltp": current_ltp,
        "realized_pnl": round(realized_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2) if status_up == "OPEN" else 0.0,
        "total_gross_pnl": total_gross_pnl,
        "brokerage_charges": round(brokerage_charges, 2) if brokerage_charges is not None else None,
        "net_pnl": net_pnl,
        "reconciliation_status": recon_status,
        "pnl_verification_status": pnl_ver,
        "entry_order_records": list(t.get("entry_order_records") or []),
        "exit_order_records": exit_recs,
        "exit_reason": t.get("exit_reason") or ("CLOSED" if status_up == "CLOSED" else None),
        "monitoring_status": monitoring_status or ("CLOSED" if status_up == "CLOSED" else "IDLE"),
        "last_index_ltp_update": last_index_ltp_update,
        "last_reconciliation_timestamp": t.get("last_synced_at") or last_sync_at,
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
    set_startup_recovery_ready(False)
    recovered_users = []
    closed_on_recovery = []

    try:
        users_res = supabase_retry(
            lambda: supabase.table("users").select("*").eq("bot_running", True).execute()
        )
        bot_running_users = {u["user_id"]: u for u in (users_res.data or [])}
        open_res = supabase_retry(
            lambda: supabase.table("broker_trades").select("*").eq("status", "OPEN").execute()
        )
        open_trades_by_user: dict[str, list[dict]] = {}
        for row in (open_res.data or []):
            uid = row.get("user_id")
            if uid:
                open_trades_by_user.setdefault(uid, []).append(row)
        import pending_orders
        unresolved_rows = pending_orders.get_all_unresolved_pending_orders(raise_on_db_error=True)
        pending_users = {r.get("user_id") for r in unresolved_rows if r.get("user_id")}
    except Exception as exc:
        logging.error(f"[RECOVERY] Supabase unavailable during startup recovery — keeping trading disabled: {exc}")
        set_startup_recovery_ready(False)
        return {"ready": False, "error": str(exc), "recovered_users": [], "closed_on_recovery": []}

    candidate_users = sorted(set(bot_running_users.keys()) | set(open_trades_by_user.keys()) | pending_users)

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

    set_startup_recovery_ready(True)
    return {"ready": True, "recovered_users": recovered_users, "closed_on_recovery": closed_on_recovery}


def build_pnl_analytics(rows: list[dict]) -> dict:
    """
    Aggregate realized P&L across `broker_trades` rows into overall summary
    plus IST-aligned daily (last 14 days), weekly (last 12 weeks), and monthly (last 12 months) series.
    Works for either all users combined or a single user.
    """
    import pytz
    ist = pytz.timezone("Asia/Kolkata")
    now_ist = datetime.datetime.now(ist)
    today_date = now_ist.date()
    week_start_date = today_date - datetime.timedelta(days=today_date.weekday())
    cur_month_key = today_date.strftime("%Y-%m")

    overall_realized = 0.0
    today_pnl = 0.0
    week_pnl = 0.0
    month_pnl = 0.0
    total_trades = 0
    closed_trades = 0
    open_trades = 0
    win_count = 0
    loss_count = 0

    daily_map: dict[str, dict] = {}
    weekly_map: dict[str, dict] = {}
    monthly_map: dict[str, dict] = {}

    for row in (rows or []):
        total_trades += 1
        status_up = str(row.get("status") or "OPEN").upper()
        if status_up == "OPEN":
            open_trades += 1
        else:
            closed_trades += 1

        pnl = float(row.get("realized_pnl") or 0.0)
        overall_realized += pnl

        # Only count closed or partially-realized trades in win/loss & time buckets
        has_realized = (status_up == "CLOSED") or (abs(pnl) > 0.0)
        if not has_realized:
            continue

        if status_up == "CLOSED":
            if pnl > 0:
                win_count += 1
            elif pnl < 0:
                loss_count += 1

        ts_raw = row.get("closed_at") or row.get("entry_timestamp") or row.get("created_at")
        dt_ist = None
        if ts_raw:
            try:
                dt_parsed = datetime.datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                if dt_parsed.tzinfo is None:
                    dt_parsed = dt_parsed.replace(tzinfo=datetime.timezone.utc)
                dt_ist = dt_parsed.astimezone(ist)
            except Exception:
                dt_ist = None
        if dt_ist is None:
            dt_ist = now_ist

        d_date = dt_ist.date()
        d_key = d_date.isoformat()
        w_date = d_date - datetime.timedelta(days=d_date.weekday())
        w_key = w_date.isoformat()
        m_key = d_date.strftime("%Y-%m")

        if d_date == today_date:
            today_pnl += pnl
        if w_date == week_start_date:
            week_pnl += pnl
        if m_key == cur_month_key:
            month_pnl += pnl

        d_entry = daily_map.setdefault(d_key, {"key": d_key, "label": d_date.strftime("%d %b"), "pnl": 0.0, "trades": 0, "wins": 0})
        d_entry["pnl"] = round(d_entry["pnl"] + pnl, 2)
        d_entry["trades"] += 1
        if pnl > 0:
            d_entry["wins"] += 1

        w_entry = weekly_map.setdefault(w_key, {"key": w_key, "label": f"W {w_date.strftime('%d %b')}", "pnl": 0.0, "trades": 0, "wins": 0})
        w_entry["pnl"] = round(w_entry["pnl"] + pnl, 2)
        w_entry["trades"] += 1
        if pnl > 0:
            w_entry["wins"] += 1

        m_entry = monthly_map.setdefault(m_key, {"key": m_key, "label": d_date.strftime("%b %y"), "pnl": 0.0, "trades": 0, "wins": 0})
        m_entry["pnl"] = round(m_entry["pnl"] + pnl, 2)
        m_entry["trades"] += 1
        if pnl > 0:
            m_entry["wins"] += 1

    daily_series = [daily_map[k] for k in sorted(daily_map.keys())][-14:]
    weekly_series = [weekly_map[k] for k in sorted(weekly_map.keys())][-12:]
    monthly_series = [monthly_map[k] for k in sorted(monthly_map.keys())][-12:]
    decided = win_count + loss_count
    win_rate = round((win_count / decided) * 100.0, 1) if decided > 0 else 0.0

    return {
        "summary": {
            "overall_realized_pnl": round(overall_realized, 2),
            "today_pnl": round(today_pnl, 2),
            "week_pnl": round(week_pnl, 2),
            "month_pnl": round(month_pnl, 2),
            "total_trades": total_trades,
            "closed_trades": closed_trades,
            "open_trades": open_trades,
            "win_count": win_count,
            "loss_count": loss_count,
            "win_rate": win_rate,
        },
        "daily": daily_series,
        "weekly": weekly_series,
        "monthly": monthly_series,
    }
