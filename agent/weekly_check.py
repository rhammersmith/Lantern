"""Weekly check-up, run by BOX_USER's crontab (Sunday 7:00). Runs the weekly_checkup runbook (read-only checks)
and writes /srv/prepper/agent/weekly.json, which the admin page shows at the top."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, "/srv/prepper/agent")
import helpers  # noqa: E402
import helpers_s4  # noqa: E402

OUT = Path("/srv/prepper/agent/weekly.json")
t0 = time.time()
try:
    r = helpers_s4.runbook({"name": "weekly_checkup"})
except Exception as ex:
    r = {"summary": f"weekly check-up failed: {type(ex).__name__}: {ex}", "findings": [], "checks": []}
clean = not r.get("findings") or r["findings"][0].startswith("The checks found none")
rec = {"when": time.strftime("%Y-%m-%d %H:%M"), "secs": round(time.time() - t0), "ok": clean,
       "summary": r.get("summary", ""), "findings": [] if clean else r.get("findings", []), "checks": r.get("checks", []),
       "next_steps": r.get("next_steps", [])}
tmp = OUT.with_suffix(".tmp")
tmp.write_text(json.dumps(rec, indent=1))
tmp.replace(OUT)
print(json.dumps(rec)[:600])
