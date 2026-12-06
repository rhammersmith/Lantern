#!/bin/bash
set -u
export PATH="/home/BOX_USER/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"
LOG="${LOG:-/srv/prepper/logs/zim-fulltext-index.log}"
mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
echo "==== START $(date -Is) pid=$$ ===="
echo $$ > /srv/prepper/logs/zim-fulltext-index.pid
MIN_FREE_KB=$((3*1024*1024))
should_skip() {
  local z="$1" base
  base=$(basename "$z")
  case "$base" in
    cloudflare.com_en_learning-center_2025-12.zim)
      return 0 ;;
  esac
  if [ -f "$LOG" ] && grep -Fqx "swapped in $z" "$LOG"; then
    return 0
  fi
  return 1
}
free_kb() { df -Pk /srv/prepper 2>/dev/null | awk "NR==2{print \$4}"; }
has_ft() {
  local z="$1"
  [ -d "${z}.idx" ] || [ -d "${z%.zim}.idx" ] || [ -d "${z%.zim}.zim.idx" ] && return 0
  if command -v zimdump >/dev/null 2>&1; then
    zimdump list "$z" 2>/dev/null | grep -qiE "fulltext/xapian|/fulltext|X/fulltext|fullText" && return 0
  fi
  return 1
}
ordered_zims() {
  local maps p f seen
  local -a prior all
  prior=(
    "/srv/prepper/zim/zimgit-water_en_2024-08.zim"
    "/srv/prepper/zim/zimgit-knots_en_2024-08.zim"
    "/srv/prepper/zim/zimgit-medicine_en_2024-08.zim"
    "/srv/prepper/zim/zimgit-post-disaster_en_2024-05.zim"
  )
  maps="/srv/prepper/zim/maps_en_united-states-of-america_2026-06.zim"
  mapfile -t all < <(find /srv/prepper -type f -name "*.zim" ! -name "*.ft-tmp*" ! -name "*.new" ! -name "*.bak" 2>/dev/null)
  for p in "${prior[@]}"; do
    [ -f "$p" ] && printf "%s\n" "$p"
  done
  for f in "${all[@]}"; do
    seen=0
    [ "$f" = "$maps" ] && seen=1
    for p in "${prior[@]}"; do
      [ "$f" = "$p" ] && seen=1
    done
    [ "$seen" -eq 1 ] || printf "%s\t%s\n" "$(stat -c%s "$f")" "$f"
  done | sort -n | cut -f2-
  [ -f "$maps" ] && printf "%s\n" "$maps"
}
if ! command -v zimrecreate >/dev/null 2>&1; then
  echo "ERROR: zimrecreate not found in PATH=$PATH"; exit 1
fi
mapfile -t ZIMS < <(ordered_zims)
echo "found ${#ZIMS[@]} zim(s)"
for z in "${ZIMS[@]}"; do
  kb=$(free_kb); kb=${kb:-0}
  echo "free_kb=$kb file=$z"
  if [ "$kb" -lt "$MIN_FREE_KB" ]; then
    echo "STOP: free disk ${kb}KB is below 3GB"; break
  fi
  if should_skip "$z"; then
    echo "SKIP $z"
    continue
  fi
  if has_ft "$z"; then
    echo "skip (has full-text index): $z"
    continue
  fi
  sz=$(stat -c%s "$z" 2>/dev/null || echo 0)
  need=$((sz/1024 + MIN_FREE_KB))
  if [ "$kb" -lt "$need" ]; then
    echo "SKIP $z: need ${need}KB free for a temp copy plus the 3GiB guard, have ${kb}KB"
    continue
  fi
  tmp="$(dirname "$z")/.$(basename "$z").ft-tmp-$$.zim"
  echo "indexing $z -> $tmp"
  rm -f "$tmp"
  if zimrecreate "$z" "$tmp"; then
    tsz=$(stat -c%s "$tmp" 2>/dev/null || echo 0)
    if [ "$tsz" -ge 1024 ]; then
      mv -f "$tmp" "$z"
      echo "swapped in $z"
    else
      echo "FAIL zimrecreate $z"
      rm -f "$tmp"
    fi
  else
    echo "FAIL zimrecreate $z"
    rm -f "$tmp"
  fi
done
echo "attempting prepper-kiwix restart"
if sudo -n systemctl restart prepper-kiwix.service; then
  echo "restarted prepper-kiwix $(date -Is)"
else
  echo "NOTE: could not restart kiwix (sudo failed). Restart prepper-kiwix.service when this job ends to release unlinked inodes."
fi
echo "==== DONE $(date -Is) ===="
