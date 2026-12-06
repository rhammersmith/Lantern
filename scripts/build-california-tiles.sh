#!/bin/bash
# Build California-only Protomaps tiles. Does not touch examplecounty.pmtiles or Ask.
set -euo pipefail
LOG=/srv/prepper/logs/ca-tiles.log
STATUS=/srv/prepper/logs/ca-tiles.status
SRC=https://build.protomaps.com/20261126.pmtiles
DEST=/srv/prepper/web/maps/california.pmtiles
PART=/srv/prepper/web/maps/california.pmtiles.partial
BBOX=-124.4,32.5,-114.1,42.0
PMTILES=/home/BOX_USER/bin/pmtiles
FLOOR=10737418240
COUNTY=/srv/prepper/web/maps/examplecounty.pmtiles

mkdir -p /srv/prepper/logs
touch "$LOG"
exec >>"$LOG" 2>&1
echo "==== start $(date -Iseconds) pid=$$ ===="
if [ ! -x "$PMTILES" ]; then echo "ABORT: missing $PMTILES"; echo "state=aborted_binary" > "$STATUS"; exit 1; fi
if [ ! -f "$COUNTY" ]; then echo "ABORT: examplecounty.pmtiles missing, refusing to continue"; echo "state=aborted_examplecounty" > "$STATUS"; exit 1; fi
if [ -f "$DEST" ]; then echo "ABORT: $DEST already exists"; echo "state=exists" > "$STATUS"; exit 1; fi
avail=$(df -B1 --output=avail / | tail -n 1 | tr -d ' ')
echo "avail_bytes=$avail"
if [ "$avail" -lt $((FLOOR + 2147483648)) ]; then
  echo "ABORT: not enough free space (need 10GiB after extract)"
  echo "state=aborted_disk avail=$avail" > "$STATUS"
  exit 1
fi
rm -f "$PART"
echo "state=running started=$(date -Iseconds) pid=$$ src=$SRC bbox=$BBOX dest=$PART" > "$STATUS"
# Same-day v4.15.2 planet as examplecounty.pmtiles; bbox is California plus a small border fringe.
if "$PMTILES" extract "$SRC" "$PART" --bbox="$BBOX" --maxzoom=15 --download-threads=4; then
  "$PMTILES" show "$PART"
  "$PMTILES" verify "$PART"
  if [ -f "$DEST" ]; then
    echo "ABORT: dest appeared during extract, leaving partial in place"
    echo "state=aborted_dest_exists" > "$STATUS"
    exit 1
  fi
  mv "$PART" "$DEST"
  sz=$(stat -c%s "$DEST")
  echo "state=done finished=$(date -Iseconds) dest=$DEST size=$sz" > "$STATUS"
  echo "==== done $(date -Iseconds) size=$sz ===="
  df -h /
  ls -l "$DEST" "$COUNTY"
else
  rc=$?
  echo "state=failed finished=$(date -Iseconds) exit=$rc" > "$STATUS"
  echo "==== failed $(date -Iseconds) exit=$rc ===="
  exit "$rc"
fi
