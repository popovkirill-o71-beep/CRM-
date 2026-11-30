#!/bin/sh
set -eu

backup="/backups/crm-latest.dump"
temp="$backup.partial"

while true; do
    if pg_dump -h db -U crm -d crm -Fc -Z 9 -f "$temp" &&
       pg_restore --file=/dev/null "$temp" &&
       mv -f "$temp" "$backup"; then
        echo "Backup saved: $backup"
        sleep 86400
    else
        rm -f "$temp"
        echo "Backup failed; retrying in 60 seconds." >&2
        sleep 60
    fi
done
