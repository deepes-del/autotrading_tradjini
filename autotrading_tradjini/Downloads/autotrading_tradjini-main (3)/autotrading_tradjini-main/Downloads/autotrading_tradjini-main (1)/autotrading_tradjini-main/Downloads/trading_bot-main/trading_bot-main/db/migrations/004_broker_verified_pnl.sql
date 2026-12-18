-- ============================================================
-- Migration 004: Broker-Verified Bot-Only P&L & Execution Ledger
-- Safe, idempotent additive migration (preserves all existing data).
-- Run in Supabase SQL Editor.
-- ============================================================

ALTER TABLE broker_trades
    ADD COLUMN IF NOT EXISTS entry_order_records JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS pnl_verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    ADD COLUMN IF NOT EXISTS brokerage_charges NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS net_pnl NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS total_gross_pnl NUMERIC(12, 2);

-- Safely backfill pnl_verification_status for existing rows without overwriting historical P&L
UPDATE broker_trades
SET
    pnl_verification_status = CASE
        WHEN UPPER(COALESCE(reconciliation_status, '')) = 'AMBIGUOUS' THEN 'UNVERIFIED'
        WHEN UPPER(status) = 'CLOSED'
             AND COALESCE(UPPER(exit_reason), '') <> 'ENTRY_REJECTED'
             AND executed_price IS NOT NULL
             AND exit_price IS NOT NULL
             AND COALESCE(exit_filled_qty, executed_exit_qty, 0) > 0
            THEN 'VERIFIED'
        WHEN UPPER(status) = 'OPEN'
             AND executed_price IS NOT NULL
             AND COALESCE(entry_filled_qty, executed_entry_qty, qty, 0) > 0
            THEN 'VERIFIED'
        ELSE 'UNVERIFIED'
    END,
    total_gross_pnl = COALESCE(total_gross_pnl, ROUND(COALESCE(realized_pnl, 0) + COALESCE(unrealized_pnl, 0), 2))
WHERE
    pnl_verification_status = 'UNVERIFIED'
    OR total_gross_pnl IS NULL;
