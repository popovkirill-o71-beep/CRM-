CREATE TABLE reserve_uploads (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_key TEXT NOT NULL UNIQUE,
    author_id BIGINT NOT NULL,
    filename TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL,
    title TEXT,
    content BYTEA,
    meeting_id BIGINT REFERENCES meetings(id),
    CHECK ((content IS NOT NULL) = (meeting_id IS NULL))
);
CREATE INDEX reserve_uploads_author ON reserve_uploads(author_id, id) WHERE meeting_id IS NULL;
