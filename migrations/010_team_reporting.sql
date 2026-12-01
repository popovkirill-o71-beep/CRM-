CREATE TABLE meeting_participants (
    meeting_id BIGINT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
    employee_id BIGINT NOT NULL REFERENCES employees(telegram_id),
    PRIMARY KEY (meeting_id, employee_id)
);

CREATE TABLE weekly_reports (
    week_start DATE PRIMARY KEY,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE partners ADD COLUMN created_at TIMESTAMPTZ;
ALTER TABLE partners ALTER COLUMN created_at SET DEFAULT now();

CREATE TABLE partner_merges (
    source_id BIGINT PRIMARY KEY,
    target_id BIGINT NOT NULL REFERENCES partners(id),
    source_record JSONB NOT NULL,
    admin_id BIGINT NOT NULL REFERENCES employees(telegram_id),
    merged_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
