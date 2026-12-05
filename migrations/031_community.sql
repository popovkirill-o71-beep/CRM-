CREATE TABLE IF NOT EXISTS community_subscribers (
    telegram_id bigint PRIMARY KEY,
    display_name text NOT NULL
);
CREATE TABLE IF NOT EXISTS community_collaborators (
    telegram_id bigint PRIMARY KEY,
    display_name text NOT NULL,
    introduction text NOT NULL,
    approved boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS community_drafts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    author_id bigint NOT NULL,
    body text NOT NULL,
    approved_at timestamptz,
    published_at timestamptz,
    rejected_at timestamptz
);
CREATE TABLE IF NOT EXISTS community_coffee_entries (
    week_start date NOT NULL,
    telegram_id bigint NOT NULL REFERENCES community_subscribers(telegram_id),
    PRIMARY KEY(week_start, telegram_id)
);
CREATE TABLE IF NOT EXISTS community_coffee_draws (
    week_start date PRIMARY KEY,
    winner bigint NOT NULL REFERENCES community_subscribers(telegram_id),
    notified_at timestamptz,
    retry_at timestamptz NOT NULL DEFAULT now()
);
