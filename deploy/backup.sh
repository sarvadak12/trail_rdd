#!/bin/sh
# Daily backup of the RoadWatch database and photos. Keeps the last 14 days.
# Add to crontab on the server:   0 3 * * * /home/ubuntu/trail_rdd/deploy/backup.sh
# Restore with:                   deploy/restore.sh <file.dump> [<photos.tar.gz>]
set -eu
umask 077      # backups hold emails and password hashes: readable by this user only
cd "$(dirname "$0")"
DEST="${BACKUP_DIR:-$HOME/roadwatch-backups}"
STAMP="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$DEST"
DUMP="$DEST/roadwatch-$STAMP.dump"
PHOTOS="$DEST/roadwatch-$STAMP-photos.tar.gz"
trap 'rm -f "$DUMP.part" "$PHOTOS.part"' EXIT
# pg_dump makes a consistent copy while the site is running. Database first, so every report in it has its photo.
docker compose exec -T postgres pg_dump -U postgres -Fc --no-owner --no-privileges roadwatch > "$DUMP.part"
docker compose exec -T postgres pg_restore --list < "$DUMP.part" > /dev/null      # readable?
mv "$DUMP.part" "$DUMP"
docker compose exec -T backend tar -czf - -C /data uploads > "$PHOTOS.part"
mv "$PHOTOS.part" "$PHOTOS"
find "$DEST" -name 'roadwatch-*' -mtime +14 -delete
echo "Backup written: $DUMP and $PHOTOS"
