CREATE TABLE IF NOT EXISTS coffee_rounds (
    week_start date PRIMARY KEY,
    drawn_at timestamptz,
    winner bigint REFERENCES employees(telegram_id)
);
CREATE TABLE IF NOT EXISTS coffee_entries (
    week_start date REFERENCES coffee_rounds(week_start),
    employee_id bigint REFERENCES employees(telegram_id),
    PRIMARY KEY(week_start,employee_id)
);
CREATE TABLE IF NOT EXISTS team_social_runs (
    event_key text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS photo_of_day (
    photo_day date,
    employee_id bigint REFERENCES employees(telegram_id),
    file_id text NOT NULL,
    PRIMARY KEY(photo_day,employee_id)
);
ALTER TABLE team_notifications ADD COLUMN IF NOT EXISTS photo_file_id text;
INSERT INTO team_social_runs(event_key) VALUES ('coffee:configured') ON CONFLICT DO NOTHING;
