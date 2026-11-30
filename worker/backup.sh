#!/bin/sh
set -eu

while true; do
    stamp=$(date -u +%Y-%m-%dT%H-%M-%SZ)
    backup="/backups/crm-$stamp.dump"
    temp="$backup.partial"
    if pg_dump -h db -U crm -d crm -Fc -f "$temp" && pg_restore --list "$temp" >/dev/null; then
        mv "$temp" "$backup"
        echo "Backup saved: $backup"
        sleep 86400
    else
        echo "Backup failed; retrying in 60 seconds." >&2
        sleep 60
    fi
done
