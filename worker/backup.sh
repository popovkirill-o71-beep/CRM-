#!/bin/sh
set -eu

backup="/backups/crm-latest.dump"
temp="$backup.partial"
next=0

while true; do
    pending=$(psql -XAt -h db -U crm -d crm -c "
        SELECT coalesce(max(id),0) FROM backup_requests
        WHERE completed_at IS NULL AND requested_at >= now() - interval '10 minutes'
    " 2>/dev/null) || pending=0
    if [ "$(date +%s)" -lt "$next" ] && [ "$pending" = 0 ]; then
        sleep 5
        continue
    fi
    if pg_dump -h db -U crm -d crm -Fc -Z 9 -f "$temp" &&
       pg_restore --file=/dev/null "$temp" &&
       mv -f "$temp" "$backup"; then
        if [ "$pending" -gt 0 ]; then
            psql -Xq -v ON_ERROR_STOP=1 -v through_id="$pending" -h db -U crm -d crm >/dev/null <<'SQL'
UPDATE backup_requests SET completed_at=now() WHERE id <= :'through_id'::bigint AND completed_at IS NULL;
DELETE FROM backup_requests WHERE requested_at < now() - interval '1 day';
SQL
        fi
        echo "Backup saved: $backup"
        next=$(($(date +%s) + 86400))
    else
        rm -f "$temp"
        echo "Backup failed; retrying in 60 seconds." >&2
        sleep 60
    fi
done
