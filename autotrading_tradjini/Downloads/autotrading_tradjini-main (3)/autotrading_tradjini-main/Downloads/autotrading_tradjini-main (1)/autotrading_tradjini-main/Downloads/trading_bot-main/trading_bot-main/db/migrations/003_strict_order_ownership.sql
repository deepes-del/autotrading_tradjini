-- ============================================================
-- Migration 003: Strict Order-ID Ownership Ledger
-- Safe, idempotent additive migration (preserves all existing data).
-- Run in Supabase SQL Editor.
-- ============================================================

ALTER TABLE broker_trades
    ADD COLUMN IF NOT EXISTS bot_trade_uuid TEXT,
    ADD COLUMN IF NOT EXISTS entry_order_id TEXT,
    ADD COLUMN IF NOT EXISTS entry_order_timestamp TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS entry_order_side TEXT,
    ADD COLUMN IF NOT EXISTS entry_requested_qty INTEGER,
    ADD COLUMN IF NOT EXISTS entry_filled_qty INTEGER,
    ADD COLUMN IF NOT EXISTS exit_order_side TEXT,
    ADD COLUMN IF NOT EXISTS exit_filled_qty INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS remaining_bot_qty INTEGER,
    ADD COLUMN IF NOT EXISTS exit_order_records JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS baseline_net_qty INTEGER,
    ADD COLUMN IF NOT EXISTS reconciliation_status TEXT NOT NULL DEFAULT 'VERIFIED';

UPDATE broker_trades
SET
    bot_trade_uuid        = COALESCE(bot_trade_uuid, id::text),
    entry_order_id        = COALESCE(entry_order_id, broker_order_id),
    entry_order_timestamp = COALESCE(entry_order_timestamp, entry_timestamp, created_at),
    entry_order_side      = COALESCE(entry_order_side, entry_side, UPPER(side)),
    entry_requested_qty   = COALESCE(entry_requested_qty, qty),
    entry_filled_qty      = COALESCE(entry_filled_qty, executed_entry_qty, qty),
    exit_order_side       = COALESCE(exit_order_side, exit_side, CASE WHEN UPPER(COALESCE(entry_side, side)) = 'SELL' THEN 'BUY' ELSE 'SELL' END),
    exit_filled_qty       = COALESCE(exit_filled_qty, executed_exit_qty, 0),
    remaining_bot_qty     = COALESCE(remaining_bot_qty, remaining_qty, CASE WHEN UPPER(status) = 'CLOSED' THEN 0 ELSE COALESCE(executed_entry_qty, qty) END),
    reconciliation_status = COALESCE(reconciliation_status, CASE WHEN UPPER(status) = 'CLOSED' THEN 'CLOSED' ELSE 'VERIFIED' END)
WHERE
    bot_trade_uuid IS NULL
    OR entry_order_id IS NULL
    OR entry_order_timestamp IS NULL
    OR entry_order_side IS NULL
    OR entry_requested_qty IS NULL
    OR entry_filled_qty IS NULL
    OR exit_order_side IS NULL
    OR remaining_bot_qty IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_trades_bot_trade_uuid
    ON broker_trades (bot_trade_uuid)
    WHERE bot_trade_uuid IS NOT NULL;
