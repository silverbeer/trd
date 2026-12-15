-- PACE THE REMAINDER (SB-2166). A paced target spreads its whole earmark from
-- pace_start and compares that schedule with every dollar ever bought of the
-- symbol. Re-weighted after some of it is bought, the earlier buys read as
-- "ahead" and the target buys nothing for months.
--
-- pace_offset is what was already bought when the target was re-paced with
-- --pace-remaining: the instalments spread (earmark - offset), and the schedule
-- counts the offset as bought on day one. Stored, never recomputed, so later
-- buys cannot move it. NULL = the whole earmark is paced (the SB-1388 rule).
ALTER TABLE alloc_target ADD COLUMN pace_offset DECIMAL(18, 2);
