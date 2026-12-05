ALTER TABLE weekly_tasks ADD COLUMN IF NOT EXISTS skipped_reason text;

CREATE TABLE IF NOT EXISTS team_meetings (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title text NOT NULL,
    organizer bigint REFERENCES employees(telegram_id),
    audience text NOT NULL CHECK (audience IN ('team','leads')),
    starts_at timestamptz,
    weekday integer CHECK (weekday BETWEEN 0 AND 6),
    local_time time,
    recurring_key text UNIQUE,
    CHECK ((weekday IS NULL) = (local_time IS NULL))
);
CREATE TABLE IF NOT EXISTS team_meeting_slots (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    meeting_id bigint NOT NULL REFERENCES team_meetings(id),
    starts_at timestamptz NOT NULL,
    UNIQUE (meeting_id, starts_at)
);
CREATE TABLE IF NOT EXISTS team_meeting_votes (
    slot_id bigint REFERENCES team_meeting_slots(id),
    employee_id bigint REFERENCES employees(telegram_id),
    PRIMARY KEY(slot_id, employee_id)
);
CREATE TABLE IF NOT EXISTS team_notifications (
    event_key text NOT NULL,
    recipient bigint NOT NULL REFERENCES employees(telegram_id),
    body text NOT NULL,
    due_at timestamptz NOT NULL DEFAULT now(),
    sent_at timestamptz,
    PRIMARY KEY(event_key, recipient)
);
INSERT INTO team_meetings(title,audience,weekday,local_time,recurring_key)
VALUES ('Встреча тимлидов','leads',5,'21:00','lead-weekly')
ON CONFLICT (recurring_key) DO NOTHING;
