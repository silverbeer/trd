-- Orders decided outside the regular session (SB-1964).
--
-- Until now an order intent was actionable from the moment it was written and
-- lapsed at the close of that session, so trd refused a human buy or a manual
-- close outside 09:30 to the close. The broker's rules then decide what can be
-- done instead:
--
--   * a FRACTIONAL order is a market order and executes in the regular session
--     only. Written after the close, it is QUEUED: not handed to the broker
--     before `not_before` (the next session's 09:30) and lapses at that
--     session's close, like any other intent.
--   * a WHOLE-SHARE order written between the close and the end of the broker's
--     after-hours session (20:00 ET, 17:00 after an early close) is a LIMIT
--     order tagged for extended hours, the only kind that executes then. It
--     lapses at `expires_at`, the end of that after-hours session.
--
-- All NULL on every row written before this migration and on every intent a
-- scan writes: actionable at once, a market order, regular hours, lapsing at
-- the close of the session it was written in — exactly the old rule.
--
--   not_before    TIMESTAMP  ET, naive like every trd timestamp
--   expires_at    TIMESTAMP  explicit lapse instant; NULL = close of its session
--   order_type    TEXT       NULL = 'market'; 'limit' (validated in code)
--   limit_price   DECIMAL    required with order_type 'limit'
--   market_hours  TEXT       NULL = 'regular_hours'; 'extended_hours'
--
-- Added bare: DuckDB rejects ADD COLUMN with a constraint.
ALTER TABLE order_intent ADD COLUMN not_before TIMESTAMP;
ALTER TABLE order_intent ADD COLUMN expires_at TIMESTAMP;
ALTER TABLE order_intent ADD COLUMN order_type TEXT;
ALTER TABLE order_intent ADD COLUMN limit_price DECIMAL(24, 8);
ALTER TABLE order_intent ADD COLUMN market_hours TEXT;
