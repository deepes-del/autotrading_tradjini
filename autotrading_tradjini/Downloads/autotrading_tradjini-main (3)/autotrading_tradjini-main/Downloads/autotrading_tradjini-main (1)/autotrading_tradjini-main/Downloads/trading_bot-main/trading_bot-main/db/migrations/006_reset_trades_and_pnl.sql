-- ============================================================
-- Reset Existing Trades & P&L (Clean Slate)
-- Run this in Supabase SQL Editor to remove all old open/closed
-- trades and reset P&L so tracking starts fresh from now.
-- ============================================================

DELETE FROM broker_trades;
DELETE FROM strategy_trades;
