ALTER TABLE devicegroup ADD COLUMN IF NOT EXISTS position INTEGER NOT NULL DEFAULT 0;
UPDATE devicegroup SET position = ordered.pos FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY id) - 1 AS pos FROM devicegroup) AS ordered WHERE devicegroup.id = ordered.id
