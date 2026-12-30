-- ============================================================
-- 008: Persistent Pending Broker Orders & Atomic Entry Guard
-- Prevents duplicate entries while an entry order is unresolved
-- or awaiting terminal cancellation/fill confirmation.
-- Safe to rerun (idempotent). Does not overwrite existing data.
-- ============================================================

CREATE TABLE IF NOT EXISTS broker_pending_orders (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id TEXT NOT NULL,
    order_id TEXT,
    strategy_id TEXT NOT NULL,
    index_name TEXT,
    symbol TEXT,
    sym_id TEXT,
    option_type TEXT,
    trading_mode TEXT DEFAULT 'BUYER',
    transaction_type TEXT,
    quantity INTEGER NOT NULL,
    filled_quantity INTEGER NOT NULL DEFAULT 0,
    avg_fill_price NUMERIC(12, 2),
    order_status TEXT NOT NULL,
    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
    broker_status TEXT,
    remarks TEXT,
    signal_direction TEXT,
    expiry TEXT,
    lots INTEGER,
    lot_size_used INTEGER,
    index_entry_price NUMERIC(12, 2),
    index_sl NUMERIC(12, 2),
    index_target NUMERIC(12, 2),
    risk_reward_ratio TEXT,
    sl_protection_mode TEXT DEFAULT 'INDEX_ONLY',
    protective_option_sl NUMERIC(12, 2),
    baseline_net_qty INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_reconciled_at TIMESTAMPTZ,
    last_error TEXT
);

CREATE INDEX IF NOT EXISTS idx_broker_pending_orders_user_id
    ON broker_pending_orders (user_id);

CREATE INDEX IF NOT EXISTS idx_broker_pending_orders_order_id
    ON broker_pending_orders (order_id)
    WHERE order_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_broker_pending_orders_status
    ON broker_pending_orders (order_status);

-- Prevent duplicate tracking of the same broker order
CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_pending_orders_unique_user_order
    ON broker_pending_orders (user_id, order_id)
    WHERE order_id IS NOT NULL;

-- Database-level atomic guard: at most ONE unresolved entry order per client
CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_pending_orders_one_unresolved_per_user
    ON broker_pending_orders (user_id)
    WHERE order_status IN (
        'SUBMITTING',
        'ACKNOWLEDGED',
        'PENDING',
        'CANCEL_REQUESTED',
        'PARTIALLY_FILLED',
        'OPEN'
    );
