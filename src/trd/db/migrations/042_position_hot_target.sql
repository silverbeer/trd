-- Per-position hot-day target (SB-2194). The sleeve's hot_target_pct (041) covers
-- every human position; a row here overrides it for one, in percent above that
-- position's entry. 0 = off for that position. No row = the sleeve's setting.
--
-- No foreign key to engine_position, deliberately, as for the let-run flags
-- (037): DuckDB refuses some UPDATEs on a referenced row, and engine_position is
-- updated every scan.
CREATE TABLE IF NOT EXISTS engine_position_hot_target (
    position_id BIGINT PRIMARY KEY,
    hot_target_pct DECIMAL(6, 3) NOT NULL,
    set_at TIMESTAMP NOT NULL
);
