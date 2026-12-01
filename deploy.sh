#!/bin/sh
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$root"
mode=deploy
if [ "${1:-}" = "--check" ]; then
    mode=check
    shift
fi
if [ "$#" -ne 1 ] || ! docker image inspect "$1" >/dev/null 2>&1; then
    echo "Usage: $0 [--check] LOCAL_BOT_IMAGE" >&2
    exit 2
fi
candidate=$(docker image inspect --format '{{.Id}}' "$1")
active_tag=telegram-crm-bot:latest
previous_tag=telegram-crm-bot:rollback
compose() {
    docker compose -f docker-compose.yml -f docker-compose.host.yml "$@"
}

exec 9>.deploy.lock
flock -n 9 || { echo "Another deployment is already running." >&2; exit 1; }
current_container=$(compose ps -q bot)
test -n "$current_container"
previous=$(docker inspect --format '{{.Image}}' "$current_container")
test "$(docker inspect --format '{{.State.Health.Status}}' "$current_container")" = healthy

# Validate that the candidate can import all handlers without starting another polling process.
docker run --rm --network none "$candidate" python -c 'from bot.main import router; assert router'
scratch=$(mktemp -d "${TMPDIR:-/tmp}/crm-release.XXXXXXXX")
verification_db="crm_release_$(tr -d - </proc/sys/kernel/random/uuid)"
created=no
keep_snapshot=no
cleanup() {
    if [ "$created" = yes ]; then
        compose exec -T db dropdb --if-exists -U crm "$verification_db" || true
    fi
    if [ "$keep_snapshot" = no ]; then
        rm -f "$scratch/pre-release.dump"
        rmdir "$scratch"
    else
        echo "Pre-release snapshot retained at $scratch/pre-release.dump" >&2
    fi
}
trap cleanup EXIT
compose exec -T db pg_dump -U crm -d crm -Fc -Z 9 > "$scratch/pre-release.dump"
compose exec -T db createdb -U crm "$verification_db"
created=yes
compose exec -T db pg_restore --exit-on-error --single-transaction --no-owner --no-privileges     -U crm -d "$verification_db" < "$scratch/pre-release.dump"

# Run the candidate migrations against the restored database only.
network=$(docker inspect --format '{{range $key, $value := .NetworkSettings.Networks}}{{$key}}{{end}}' "$current_container")
docker run --rm -i --network "$network" --env-file .env -e CRM_VERIFY_DB="$verification_db"     "$candidate" python - <<'PY'
import asyncio
import os
from unittest.mock import patch

import asyncpg
from bot import storage


async def verify():
    create_pool = asyncpg.create_pool

    def isolated_pool(*args, **kwargs):
        kwargs["database"] = os.environ["CRM_VERIFY_DB"]
        return create_pool(*args, **kwargs)

    with patch.object(storage.asyncpg, "create_pool", isolated_pool):
        pool = await storage.open_database(int(os.environ["ADMIN_TELEGRAM_ID"]))
    try:
        await pool.fetchval("SELECT count(*) FROM meetings")
    finally:
        await pool.close()


asyncio.run(verify())
PY
echo "Candidate and migrations verified on a restored copy."
if [ "$mode" = check ]; then
    exit 0
fi
if [ "$candidate" = "$previous" ]; then
    echo "The verified image is already running."
    exit 0
fi

docker tag "$previous" "$previous_tag"
docker tag "$candidate" "$active_tag"
if compose up -d --no-build --no-deps --wait --wait-timeout 90 bot; then
    echo "CRM deployed."
else
    keep_snapshot=yes
    docker tag "$previous_tag" "$active_tag"
    if compose up -d --no-build --no-deps --wait --wait-timeout 90 bot; then
        echo "Deployment failed. Previous bot image restored." >&2
    else
        echo "Deployment and bot rollback both failed. Check the logs before restoring data." >&2
    fi
    exit 1
fi
