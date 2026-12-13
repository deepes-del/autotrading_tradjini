-- ============================================================
-- Migration 002: Common Index-Based Execution Architecture
-- Safe, idempotent additive migration (preserves all existing data).
-- Run in Supabase SQL Editor.
-- ============================================================

-- 1. Extend bot_configs with risk-reward, SL protection mode, and lot size used
ALTER TABLE bot_configs
    ADD COLUMN IF NOT EXISTS risk_reward_ratio TEXT NOT NULL DEFAULT '1:2',
    ADD COLUMN IF NOT EXISTS sl_protection_mode TEXT NOT NULL DEFAULT 'INDEX_ONLY',
    ADD COLUMN IF NOT EXISTS lot_size_used INTEGER;

-- 2. Extend broker_trades with index-based execution & protection metadata
ALTER TABLE broker_trades
    ADD COLUMN IF NOT EXISTS expiry TEXT,
    ADD COLUMN IF NOT EXISTS lots INTEGER,
    ADD COLUMN IF NOT EXISTS lot_size_used INTEGER,
    ADD COLUMN IF NOT EXISTS index_entry_price NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS index_sl NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS index_target NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS risk_reward_ratio TEXT,
    ADD COLUMN IF NOT EXISTS sl_protection_mode TEXT NOT NULL DEFAULT 'INDEX_ONLY',
    ADD COLUMN IF NOT EXISTS protective_option_sl NUMERIC(12, 2),
    ADD COLUMN IF NOT EXISTS exit_order_id TEXT;
