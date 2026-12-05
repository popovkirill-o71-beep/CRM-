CREATE TABLE IF NOT EXISTS daily_joke_launch (
    singleton boolean PRIMARY KEY CHECK (singleton),
    launched_on date NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_joke_subscriptions (
    employee_id bigint PRIMARY KEY REFERENCES employees(telegram_id),
    enabled boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS daily_joke_views (
    viewed_on date NOT NULL,
    employee_id bigint NOT NULL REFERENCES employees(telegram_id),
    PRIMARY KEY(viewed_on,employee_id)
);
