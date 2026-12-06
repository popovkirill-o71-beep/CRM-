CREATE TABLE IF NOT EXISTS study_sheet_changes (
    meeting_id bigint PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
    revision bigint NOT NULL DEFAULT 1,
    due_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS study_sheet_changes_due_idx ON study_sheet_changes(due_at);

CREATE OR REPLACE FUNCTION queue_study_sheet_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO study_sheet_changes(meeting_id) VALUES(NEW.id)
    ON CONFLICT(meeting_id) DO UPDATE
        SET revision=study_sheet_changes.revision+1, due_at=now();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS queue_study_sheet_change ON meetings;
CREATE TRIGGER queue_study_sheet_change
    AFTER UPDATE OF title,partner_id,next_step,due_on,waiting_until,completed_at,confidential,deleted_at
    ON meetings FOR EACH ROW
    WHEN ((OLD.title LIKE '[ДЗ3] %' OR NEW.title LIKE '[ДЗ3] %')
          AND ROW(OLD.title,OLD.partner_id,OLD.next_step,OLD.due_on,OLD.waiting_until,OLD.completed_at,OLD.confidential,OLD.deleted_at)
          IS DISTINCT FROM ROW(NEW.title,NEW.partner_id,NEW.next_step,NEW.due_on,NEW.waiting_until,NEW.completed_at,NEW.confidential,NEW.deleted_at))
    EXECUTE FUNCTION queue_study_sheet_change();
