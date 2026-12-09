-- ============================================================
-- Migration 001: Buyer/Seller Mode & Broker Trade Synchronization
-- Safe, idempotent migration (preserves all existing data).
-- Run in Supabase SQL Editor.
-- ============================================================

-- 1. Persist trading_mode ('BUYER' or 'SELLER') per user
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS trading_mode TEXT NOT NULL DEFAULT 'BUYER';

-- 2. Persist trading_mode per user/index bot configuration
ALTER TABLE bot_configs
    ADD COLUMN IF NOT EXISTS trading_mode TEXT NOT NULL DEFAULT 'BUYER';

-- 3. Extend strategy_trades with strategy/mode/option metadata
ALTER TABLE strategy_trades
    ADD COLUMN IF NOT EXISTS strategy_name TEXT,
    ADD COLUMN IF NOT EXISTS trading_mode TEXT NOT NULL DEFAULT 'BUYER',
    ADD COLUMN IF NOT EXISTS option_type TEXT,
    ADD COLUMN IF NOT EXISTS exchange TEXT NOT NULL DEFAULT 'NFO',
    ADD COLUMN IF NOT EXISTS index_name TEXT;

-- 4. Extend broker_trades for full Tradejini reconciliation & partial exits
ALTER TABLE broker_trades
    ADD COLUMN IF NOT EXISTS sym_id TEXT,
    ADD COLUMN IF NOT EXISTS exchange TEXT NOT NULL DEFAULT 'NFO',
    ADD COLUMN IF NOT EXISTS option_type TEXT,
    ADD COLUMN IF NOT EXISTS index_name TEXT,
    ADD COLUMN IF NOT EXISTS strategy_name TEXT,
    ADD COLUMN IF NOT EXISTS trading_mode TEXT NOT NULL DEFAULT 'BUYER',
    ADD COLUMN IF NOT EXISTS entry_side TEXT,
    ADD COLUMN IF NOT EXISTS exit_side TEXT,
    ADD COLUMN IF NOT EXISTS executed_entry_qty INTEGER,
    ADD COLUMN IF NOT EXISTS executed_exit_qty INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS remaining_qty INTEGER,
    ADD COLUMN IF NOT EXISTS realized_pnl NUMERIC(12, 2) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS unrealized_pnl NUMERIC(12, 2) NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS exit_reason TEXT,
    ADD COLUMN IF NOT EXISTS signal_direction TEXT,
    ADD COLUMN IF NOT EXISTS broker_trade_id TEXT,
    ADD COLUMN IF NOT EXISTS sl_order_id TEXT,
    ADD COLUMN IF NOT EXISTS exit_order_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS broker_trade_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS entry_timestamp TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMPTZ;

-- 5. Backfill NULL/default fields on existing broker_trades rows safely
--    Never overwrites reliable existing values or invents quantities.
UPDATE broker_trades
SET
    entry_side         = COALESCE(entry_side, UPPER(side)),
    exit_side          = COALESCE(exit_side, CASE WHEN UPPER(side) = 'SELL' THEN 'BUY' ELSE 'SELL' END),
    executed_entry_qty = COALESCE(executed_entry_qty, qty),
    executed_exit_qty  = CASE
        WHEN executed_exit_qty = 0
             AND UPPER(status) = 'CLOSED'
             AND COALESCE(UPPER(exit_reason), '') <> 'ENTRY_REJECTED'
             AND (exit_price IS NOT NULL OR closed_at IS NOT NULL)
             AND COALESCE(executed_entry_qty, qty, 0) > 0
            THEN COALESCE(executed_entry_qty, qty)
        ELSE executed_exit_qty
    END,
    remaining_qty      = COALESCE(remaining_qty, CASE WHEN UPPER(status) = 'CLOSED' THEN 0 ELSE qty END),
    entry_timestamp    = COALESCE(entry_timestamp, created_at),
    signal_direction   = COALESCE(
        signal_direction,
        CASE
            WHEN UPPER(COALESCE(trading_mode, 'BUYER')) = 'SELLER'
                 AND UPPER(COALESCE(option_type, '')) IN ('CE', 'PE')
                THEN CASE WHEN UPPER(option_type) = 'CE' THEN 'PE' ELSE 'CE' END
            WHEN UPPER(COALESCE(option_type, '')) IN ('CE', 'PE')
                THEN UPPER(option_type)
            WHEN UPPER(symbol) LIKE '%CE'
                THEN CASE WHEN UPPER(COALESCE(trading_mode, 'BUYER')) = 'SELLER' THEN 'PE' ELSE 'CE' END
            WHEN UPPER(symbol) LIKE '%PE'
                THEN CASE WHEN UPPER(COALESCE(trading_mode, 'BUYER')) = 'SELLER' THEN 'CE' ELSE 'PE' END
            ELSE NULL
        END
    ),
    realized_pnl       = CASE
        WHEN UPPER(status) = 'CLOSED' AND exit_price IS NOT NULL AND realized_pnl = 0 THEN
            CASE
                WHEN UPPER(COALESCE(trading_mode, 'BUYER')) = 'SELLER' OR UPPER(side) = 'SELL'
                    THEN ROUND((executed_price - exit_price) * qty, 2)
                ELSE ROUND((exit_price - executed_price) * qty, 2)
            END
        ELSE realized_pnl
    END
WHERE
    entry_side IS NULL
    OR exit_side IS NULL
    OR executed_entry_qty IS NULL
    OR remaining_qty IS NULL
    OR entry_timestamp IS NULL
    OR signal_direction IS NULL
    OR (
        executed_exit_qty = 0
        AND UPPER(status) = 'CLOSED'
        AND COALESCE(UPPER(exit_reason), '') <> 'ENTRY_REJECTED'
        AND (exit_price IS NOT NULL OR closed_at IS NOT NULL)
        AND COALESCE(executed_entry_qty, qty, 0) > 0
    );

-- 6. Idempotency & lookup indexes (never deletes existing duplicate rows)
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM broker_trades
        GROUP BY user_id, broker_order_id
        HAVING COUNT(*) > 1
    ) THEN
        CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_trades_user_order_unique
            ON broker_trades (user_id, broker_order_id);
    ELSE
        RAISE NOTICE 'Skipped idx_broker_trades_user_order_unique: existing duplicate (user_id, broker_order_id) rows detected. Resolve duplicates manually without data loss, then re-run.';
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_broker_trades_user_status
    ON broker_trades (user_id, status);
