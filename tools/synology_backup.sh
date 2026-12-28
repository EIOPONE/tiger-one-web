#!/bin/sh
# Tiger One backup puller — runs on the home Synology (Control Panel > Task Scheduler >
# Create > Scheduled Task > User-defined script), e.g. daily at 06:00 and 18:00.
#
# One-off setup:
#   1. In Render > tiger-one-web > Environment add BACKUP_TOKEN = a long random string (20+ chars).
#   2. Put this file in the folder you want the backups in (they are saved next to it).
#   3. Fill in the two lines below, then run it once by hand to test.
#
# Keeps backups for KEEP_DAYS days, then deletes older ones.

URL="https://tigerone.app/backup/download"
TOKEN="awEWepITHulhb15oJ24QvjAMR0z9GsV7"
# Backups are saved in the same folder this script sits in.
DEST="$(cd "$(dirname "$0")" && pwd)"
KEEP_DAYS=30

mkdir -p "$DEST" || { echo "cannot create $DEST"; exit 1; }
STAMP=$(date +%Y-%m-%d_%H%M)
TMP="$DEST/incoming-$STAMP.part"
OUT="$DEST/tiger-one-backup-$STAMP.zip"
LOG="$DEST/backup.log"

echo "$(date) started" >> "$LOG"

# --fail: a wrong token or an outage is an error, not a saved error page.
if ! curl --fail --silent --show-error --max-time 600 --retry 3 --retry-delay 30 \
     -H "Authorization: Bearer $TOKEN" -o "$TMP" "$URL" 2>>"$LOG"; then
  rm -f "$TMP"; echo "$(date) BACKUP FAILED (download - check URL and that the token matches Render)" >> "$LOG"; exit 1
fi

# Sanity check without needing unzip (Synology doesn't ship it): a real zip starts with "PK"
# and is more than a few KB. Test a restore from time to time for the full check.
SIZE=$(wc -c < "$TMP")
MAGIC=$(head -c 2 "$TMP")
if [ "$MAGIC" != "PK" ] || [ "$SIZE" -lt 2000 ]; then
  rm -f "$TMP"; echo "$(date) BACKUP FAILED (not a valid zip, $SIZE bytes)" >> "$LOG"; exit 1
fi

mv "$TMP" "$OUT"
echo "$(date) OK $(basename "$OUT") $SIZE bytes" >> "$LOG"
find "$DEST" -name 'tiger-one-backup-*.zip' -mtime +"$KEEP_DAYS" -delete
