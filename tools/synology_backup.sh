#!/bin/sh
# Tiger One backup puller — runs on the home Synology (Control Panel > Task Scheduler >
# Create > Scheduled Task > User-defined script), e.g. daily at 06:00 and 18:00.
#
# One-off setup:
#   1. In Render > tiger-one-web > Environment add BACKUP_TOKEN = a long random string (20+ chars).
#   2. Put this file on the NAS, e.g. /volume1/backups/tiger-one/synology_backup.sh
#   3. Fill in the two lines below, then run it once by hand to test.
#
# Keeps backups for KEEP_DAYS days, then deletes older ones.

URL="https://tigerone.app/backup/download"
TOKEN="awEWepITHulhb15oJ24QvjAMR0z9GsV7"
DEST="\\dannas\home\Tiger One Backup"
KEEP_DAYS=30

mkdir -p "$DEST"
STAMP=$(date +%Y-%m-%d_%H%M)
TMP="$DEST/.incoming-$STAMP.zip"
OUT="$DEST/tiger-one-backup-$STAMP.zip"

# --fail: a wrong token or an outage is an error, not a saved error page.
if ! curl --fail --silent --show-error --max-time 600 --retry 3 --retry-delay 30 \
     -H "Authorization: Bearer $TOKEN" -o "$TMP" "$URL"; then
  rm -f "$TMP"; echo "$(date) BACKUP FAILED (download)" >> "$DEST/backup.log"; exit 1
fi

# Only keep it if it is a readable zip with a manifest.
if ! unzip -tq "$TMP" >/dev/null 2>&1 || ! unzip -l "$TMP" | grep -q manifest.json; then
  rm -f "$TMP"; echo "$(date) BACKUP FAILED (corrupt zip)" >> "$DEST/backup.log"; exit 1
fi

mv "$TMP" "$OUT"
echo "$(date) OK $(basename "$OUT") $(du -h "$OUT" | cut -f1)" >> "$DEST/backup.log"
find "$DEST" -name 'tiger-one-backup-*.zip' -mtime +"$KEEP_DAYS" -delete
