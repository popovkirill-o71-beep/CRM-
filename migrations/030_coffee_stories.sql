ALTER TABLE coffee_entries ADD COLUMN IF NOT EXISTS story text
    CHECK (story IS NULL OR length(btrim(story)) BETWEEN 5 AND 600);
