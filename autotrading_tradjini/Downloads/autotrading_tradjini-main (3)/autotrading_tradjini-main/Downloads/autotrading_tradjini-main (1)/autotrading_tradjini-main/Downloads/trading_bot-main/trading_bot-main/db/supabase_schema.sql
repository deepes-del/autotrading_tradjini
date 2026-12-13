-- ============================================================
-- CubePlus Trading SaaS — COMPLETE Supabase Schema
-- Run this in the Supabase SQL Editor (Dashboard → SQL Editor)
-- ============================================================

-- 1. USERS TABLE
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    age INT,
    occupation TEXT,
    phone TEXT UNIQUE,
    password TEXT NOT NULL,
    status TEXT DEFAULT 'pending',  -- pending / approved / blocked
    bot_running BOOLEAN DEFAULT FALSE,
    trading_mode TEXT NOT NULL DEFAULT 'BUYER',
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 2. ADMIN TABLE
CREATE TABLE IF NOT EXISTS admin (
    username TEXT PRIMARY KEY,
    password TEXT NOT NULL
);

-- 3. APP SESSIONS TABLE (Persistent Auth)
CREATE TABLE IF NOT EXISTS app_sessions (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_token    text        NOT NULL UNIQUE,
    user_id          text        NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    expires_at       timestamptz,
    is_active        boolean     NOT NULL DEFAULT true
);

CREATE INDEX IF NOT EXISTS idx_app_sessions_user_id ON app_sessions (user_id);

-- 4. BROKER SESSIONS TABLE (BYOK Storage)
CREATE TABLE IF NOT EXISTS broker_sessions (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id          text        NOT NULL,
    broker_name      text        NOT NULL DEFAULT 'tradejini',
    api_key          text        NOT NULL DEFAULT '',   -- BYOK: user's own Tradejini API key
    client_id        text        NOT NULL,
    access_token     text        NOT NULL,
    token_created_at timestamptz NOT NULL DEFAULT now(),
    is_active        boolean     NOT NULL DEFAULT true,
    UNIQUE(user_id, broker_name)
);

-- 5. USER ERRORS TABLE
CREATE TABLE IF NOT EXISTS user_errors (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      text        NOT NULL,
    error_type   text        NOT NULL,
    error_message text       NOT NULL,
    severity     text        NOT NULL DEFAULT 'ERROR',
    raw_response jsonb,
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- 6. STRATEGY TRADES (Signals)
CREATE TABLE IF NOT EXISTS strategy_trades (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         text        NOT NULL,
    symbol          text        NOT NULL,
    side            text        NOT NULL DEFAULT 'BUY',
    qty             integer     NOT NULL,
    entry_price     numeric(12, 2) NOT NULL,
    sl              numeric(12, 2) NOT NULL,
    target          numeric(12, 2) NOT NULL,
    strategy_name   text,
    trading_mode    text        NOT NULL DEFAULT 'BUYER',
    option_type     text,
    exchange        text        NOT NULL DEFAULT 'NFO',
    index_name      text,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- 7. BROKER TRADES (Actual Executions)
CREATE TABLE IF NOT EXISTS broker_trades (
    id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id            text        NOT NULL,
    strategy_trade_id  uuid        REFERENCES strategy_trades(id),
    symbol             text        NOT NULL,
    sym_id             text,
    exchange           text        NOT NULL DEFAULT 'NFO',
    option_type        text,
    index_name         text,
    strategy_name      text,
    trading_mode       text        NOT NULL DEFAULT 'BUYER',
    side               text        NOT NULL DEFAULT 'BUY',
    entry_side         text,
    exit_side          text,
    qty                integer     NOT NULL,
    executed_entry_qty integer,
    executed_exit_qty  integer     NOT NULL DEFAULT 0,
    remaining_qty      integer,
    executed_price     numeric(12, 2) NOT NULL,
    exit_price         numeric(12, 2),
    sl                 numeric(12, 2) NOT NULL,
    target             numeric(12, 2) NOT NULL,
    realized_pnl       numeric(12, 2) NOT NULL DEFAULT 0,
    unrealized_pnl     numeric(12, 2) NOT NULL DEFAULT 0,
    status             text        NOT NULL DEFAULT 'OPEN', -- OPEN / CLOSED
    exit_reason        text,
    signal_direction   text,
    expiry             text,
    lots               integer,
    lot_size_used      integer,
    index_entry_price  numeric(12, 2),
    index_sl           numeric(12, 2),
    index_target       numeric(12, 2),
    risk_reward_ratio  text,
    sl_protection_mode text        NOT NULL DEFAULT 'INDEX_ONLY',
    protective_option_sl numeric(12, 2),
    broker_order_id    text        NOT NULL,
    exit_order_id      text,
    broker_trade_id    text,
    sl_order_id        text,
    exit_order_ids     jsonb       NOT NULL DEFAULT '[]'::jsonb,
    broker_trade_ids   jsonb       NOT NULL DEFAULT '[]'::jsonb,
    entry_timestamp    timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    closed_at          timestamptz,
    last_synced_at     timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_trades_user_order_unique
    ON broker_trades (user_id, broker_order_id);

CREATE INDEX IF NOT EXISTS idx_broker_trades_user_status
    ON broker_trades (user_id, status);

-- 8. BROKER CONFIGS TABLE (Persistent BYOK Settings)
CREATE TABLE IF NOT EXISTS broker_configs (
    user_id          text        PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    broker_name      text        NOT NULL DEFAULT 'tradejini',
    api_key          text        NOT NULL,
    client_id        text        NOT NULL,
    totp_secret      text        NOT NULL,
    trading_pin      text        NOT NULL,
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_broker_configs_user_id ON broker_configs (user_id);

-- 9. INSTRUMENT MASTER TABLE (NFO option contracts — refreshed daily)
CREATE TABLE IF NOT EXISTS instrument_master (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sym_id       text        NOT NULL,
    trad_symbol  text        NOT NULL,
    symbol       text        NOT NULL,          -- NIFTY or BANKNIFTY
    strike       numeric(12, 2) NOT NULL,
    expiry       date        NOT NULL,
    option_type  text        NOT NULL,          -- CE or PE
    lot_size     integer     NOT NULL DEFAULT 0,
    updated_date date        NOT NULL,
    UNIQUE(sym_id, updated_date)
);

CREATE INDEX IF NOT EXISTS idx_instrument_master_lookup
    ON instrument_master (symbol, option_type, expiry, updated_date);

CREATE INDEX IF NOT EXISTS idx_instrument_master_strike
    ON instrument_master (symbol, option_type, strike, expiry);

-- 10. BOT CONFIGS TABLE (per-user, per-index strategy settings)
CREATE TABLE IF NOT EXISTS bot_configs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         text        NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    index_name      text        NOT NULL,        -- NIFTY or BANKNIFTY
    strategy_name   text        NOT NULL DEFAULT 'strategy_one',
    mode            text        NOT NULL DEFAULT 'default',
    trading_mode       text        NOT NULL DEFAULT 'BUYER',
    risk_reward_ratio  text        NOT NULL DEFAULT '1:2',
    sl_protection_mode text        NOT NULL DEFAULT 'INDEX_ONLY',
    lot_size_used      integer,
    sl_points          integer     NOT NULL DEFAULT 25,
    target_points   integer     NOT NULL DEFAULT 50,
    lots            integer     NOT NULL DEFAULT 1,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE(user_id, index_name)
);

CREATE INDEX IF NOT EXISTS idx_bot_configs_user_id ON bot_configs (user_id);

-- Default Admin
INSERT INTO admin (username, password) VALUES ('admin', 'admin123') ON CONFLICT DO NOTHING;
