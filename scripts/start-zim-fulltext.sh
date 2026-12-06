#!/bin/bash
set -u
mkdir -p /srv/prepper/logs
LOG=/srv/prepper/logs/zim-fulltext-index.log
if pgrep -f /srv/prepper/bin/build-zim-fulltext-indexes.sh >/dev/null 2>&1 || pgrep -x zimrecreate >/dev/null 2>&1; then
  echo "already running"
  pgrep -af 'build-zim-fulltext-indexes|zimrecreate' || true
  exit 0
fi
nohup setsid nice -n 15 ionice -c3 /bin/bash /srv/prepper/bin/build-zim-fulltext-indexes.sh >>"$LOG" 2>&1 < /dev/null &
echo $! | tee /srv/prepper/logs/zim-fulltext-index.pid
