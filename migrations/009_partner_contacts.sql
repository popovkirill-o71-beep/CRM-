ALTER TABLE partners ADD COLUMN telegram_username TEXT
    CHECK (telegram_username ~ '^[a-z][a-z0-9_]{3,31}$');
ALTER TABLE partners ADD COLUMN phone_number TEXT
    CHECK (phone_number ~ '^[+][1-9][0-9]{6,14}$');
