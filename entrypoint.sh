#!/bin/sh
set -e

# Wait for database
python /app/wait_for_db.py

cd Backend

# Run migrations and collect static files unless explicitly skipped
if [ "${SKIP_MIGRATIONS:-0}" != "1" ]; then
    python manage.py migrate --no-input
    python manage.py seed_kazi
    # The workers share the folder with the web server and must not rewrite it while it is read.
    case "$*" in
        *celery*|*temporal_worker*) ;;
        *) python manage.py collectstatic --no-input ;;
    esac
fi

exec "$@"
