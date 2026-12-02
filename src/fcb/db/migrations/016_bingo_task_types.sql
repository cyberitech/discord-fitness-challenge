-- Typed bingo tasks and a per-event board generator version.
--
-- `task_type` tags each pool task (strength, conditioning, finisher, max, burnout) so
-- the version 2 generator can deal every card a fixed mix of types. Allowed values are
-- enforced in code (`scoring.TASK_TYPES`), not by a CHECK, so adding a type later does
-- not mean rebuilding the table.
--
-- `board_version` picks the generator a bingo event's boards are derived with:
--   1 = original 25-of-N shuffle (`scoring.derive_board`)
--   2 = typed, balanced cards (`scoring.derive_balanced_board`)
-- Boards are never stored, so an event must keep its version for life: changing it
-- would move every square and orphan the crossings recorded against them. New bingo
-- events default to 2. Every event that exists now predates task types (its pool is
-- untyped), so it stays on 1.
ALTER TABLE bingo_tasks ADD COLUMN task_type TEXT;
ALTER TABLE bingo_config ADD COLUMN board_version INTEGER NOT NULL DEFAULT 2;
UPDATE bingo_config SET board_version = 1;
