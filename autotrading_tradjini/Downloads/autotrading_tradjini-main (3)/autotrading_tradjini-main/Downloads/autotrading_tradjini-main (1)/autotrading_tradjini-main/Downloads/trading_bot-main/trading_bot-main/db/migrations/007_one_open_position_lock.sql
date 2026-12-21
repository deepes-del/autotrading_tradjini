-- ============================================================
-- 007: One Open Trade Per Client
-- Ensures at most ONE OPEN trade per client across all
-- strategies (Strategy 2 & Strategy 3).
-- Safe to rerun (idempotent).
-- ============================================================

CREATE UNIQUE INDEX IF NOT EXISTS idx_broker_trades_one_open_per_user
    ON broker_trades (user_id)
    WHERE status = 'OPEN';
