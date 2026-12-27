#!/bin/sh
# Replace the live database (and optionally add back photos) from a backup made by backup.sh.
#   ./restore.sh roadwatch-20270101-030000.dump [roadwatch-20270101-030000-photos.tar.gz]
set -eu
[ $# -ge 1 ] && [ -f "$1" ] || { echo "Usage: $0 file.dump [photos.tar.gz]" >&2; exit 1; }
DUMP="$(realpath "$1")"
PHOTOS=""
[ $# -lt 2 ] || { [ -f "$2" ] || { echo "No file $2" >&2; exit 1; }; PHOTOS="$(realpath "$2")"; }
cd "$(dirname "$0")"
printf 'This REPLACES everything in the live RoadWatch database with\n  %s\nA backup of the current state is made first. Type "restore" to continue: ' "$DUMP"
read -r answer
[ "$answer" = restore ] || { echo "Cancelled."; exit 1; }
./backup.sh
docker compose stop backend
# One transaction: if anything fails, the database stays as it was.
docker compose exec -T postgres pg_restore -U postgres -d roadwatch --clean --if-exists --no-owner --no-privileges \
  --role=roadwatch_owner --single-transaction --exit-on-error < "$DUMP"
[ -z "$PHOTOS" ] || docker compose run --rm -T --no-deps backend tar -xzf - -C /data < "$PHOTOS"
docker compose run --rm migrate          # in case the backup is older than the code
docker compose up -d backend
echo "Restored."
