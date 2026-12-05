CREATE TABLE IF NOT EXISTS weekly_tasks (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    employee_id bigint NOT NULL REFERENCES employees(telegram_id),
    week_start date NOT NULL CHECK (extract(isodow FROM week_start) = 1),
    description text NOT NULL CHECK (length(btrim(description)) BETWEEN 1 AND 400),
    done boolean NOT NULL DEFAULT false,
    created_by bigint NOT NULL REFERENCES employees(telegram_id),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS weekly_tasks_employee_week_idx
    ON weekly_tasks (employee_id, week_start, done, id);
