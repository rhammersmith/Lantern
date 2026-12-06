#!/bin/bash
set -u
out=/srv/prepper/agent/checksums-2026-12-03.sha256
log=/srv/prepper/agent/checksums-2026-12-03.log
: > "$out"
echo "START $(date -Is)" > "$log"
n=0
for f in /srv/prepper-data/zim/*.zim /srv/prepper-data/models/*; do
  [ -f "$f" ] || continue
  n=$((n+1))
  echo "FILE $n $f" >> "$log"
  sha256sum "$f" >> "$out"
done
echo "DONE $(date -Is) files=$n" >> "$log"
