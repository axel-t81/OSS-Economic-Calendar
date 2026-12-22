#!/bin/bash
set -Eeuo pipefail

python manage.py migrate --noinput

python manage.py refresh_results --run &
collector_pid=$!

gunicorn config.wsgi:application \
  --bind 0.0.0.0:8080 \
  --workers 1 \
  --timeout 60 &
web_pid=$!

shutting_down=false
shutdown() {
  shutting_down=true
  kill -TERM "$collector_pid" "$web_pid" 2>/dev/null || true
}
trap shutdown TERM INT

# One Machine supervises both processes. If either exits unexpectedly, stop the
# other and let Fly restart the container rather than serving without collection.
set +e
wait -n "$collector_pid" "$web_pid"
status=$?
set -e
if [ "$shutting_down" = false ] && [ "$status" -eq 0 ]; then
  status=1
fi
shutdown
wait "$collector_pid" "$web_pid" 2>/dev/null || true
exit "$status"
