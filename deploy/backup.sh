#!/bin/sh
# Daily backup of the RoadWatch database and photos. Keeps the last 14 days.
# Add to crontab on the server:   0 3 * * * /home/ubuntu/trail_rdd/deploy/backup.sh
set -e
cd "$(dirname "$0")"
DEST="${BACKUP_DIR:-$HOME/roadwatch-backups}"
STAMP="$(date +%Y%m%d-%H%M)"
mkdir -p "$DEST"
# sqlite3 .backup makes a consistent copy even while the site is running.
docker compose exec -T backend python -c "import sqlite3; s=sqlite3.connect('/data/roadwatch.db'); d=sqlite3.connect('/data/backup.db'); s.backup(d); d.close()"
docker compose exec -T backend tar -czf - -C /data backup.db uploads > "$DEST/roadwatch-$STAMP.tar.gz"
find "$DEST" -name 'roadwatch-*.tar.gz' -mtime +14 -delete
echo "Backup written: $DEST/roadwatch-$STAMP.tar.gz"
