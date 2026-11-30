CREATE TABLE access_requests (
    telegram_id BIGINT PRIMARY KEY,
    display_name TEXT NOT NULL,
    requested_role TEXT NOT NULL CHECK (requested_role IN ('member', 'lead')),
    stream TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected'))
);
