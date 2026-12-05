ALTER TABLE meetings ADD COLUMN IF NOT EXISTS waiting_until date;
ALTER TABLE weekly_tasks ADD COLUMN IF NOT EXISTS completed_at timestamptz;
CREATE TABLE IF NOT EXISTS team_updates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    author_id bigint NOT NULL REFERENCES employees(telegram_id),
    kind text NOT NULL CHECK(kind IN ('result','thanks','agenda','joke')),
    body text NOT NULL CHECK(char_length(body) BETWEEN 5 AND 600),
    stream text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS team_updates_kind_date ON team_updates(kind,created_at DESC);
ALTER TABLE community_drafts ADD COLUMN IF NOT EXISTS editorial_kind text
    CHECK(editorial_kind IN ('hse','intro'));
