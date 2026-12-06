#!/bin/bash
# Run the Lantern regression harness (on the box). Example: ./run_tests.sh --label baseline
cd "$(dirname "$0")"
PY=/srv/prepper/venv/bin/python; [ -x "$PY" ] || PY=python3
exec "$PY" run_tests.py "$@"
