-- Hot-day target for the human sleeve (SB-2193). The quick +3% target suits a
-- bounce pick on an ordinary day; on a hot day (the market temperature's read)
-- the owner wants a winner to run instead of being sold at +3.
--
-- Percent above the position's ENTRY. On a hot read the target in force is the
-- higher of the stored target and entry x (1 + hot_target_pct/100); the stored
-- target itself never changes. NULL = the default (+5%), 0 = off.
ALTER TABLE engine_human ADD COLUMN hot_target_pct DECIMAL(6, 3);
