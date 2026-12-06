#!/bin/bash
# Launch the CA tiles extract in its own session so it survives this command ending.
# Returns immediately. The build script removes any stale .partial itself.
if pgrep -f '/home/BOX_USER/bin/pmtiles extract' >/dev/null 2>&1 || pgrep -f 'build-california-tiles.sh' >/dev/null 2>&1; then
  echo ALREADY_RUNNING
  pgrep -af 'pmtiles extract|build-california-tiles.sh'
  exit 0
fi
nohup setsid /bin/bash /srv/prepper/bin/build-california-tiles.sh </dev/null >/dev/null 2>&1 &
echo STARTED:$!
