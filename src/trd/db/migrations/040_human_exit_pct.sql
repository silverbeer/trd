-- Percent exits for the human sleeve (SB-2189). The owner picks bounces and wants
-- out quickly either way: a small fixed stop and a small fixed target, not the
-- engine's ATR plan (stop 2x ATR, target 2R), which holds a winner for days.
--
-- On the sleeve, not engine_config.exit_params: those are the ENGINE's rules and
-- tightening them for the human slots would tighten them for every engine entry.
-- NULL = the engine's ATR plan, as before. Both set = a human buy's stop is
-- price x (1 - stop_pct/100) and its target price x (1 + target_pct/100),
-- re-derived from the FILL exactly as the ATR plan is. Positions already open
-- keep their levels: the initial stop is immutable so R stays meaningful.
ALTER TABLE engine_human ADD COLUMN stop_pct DECIMAL(6, 3);
ALTER TABLE engine_human ADD COLUMN target_pct DECIMAL(6, 3);
