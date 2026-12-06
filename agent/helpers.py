"""Lantern admin helpers.

Each helper does one job and returns a short plain-English summary plus the
facts behind it. They run as user BOX_USER. Anything that needs root goes
through /usr/local/sbin/prepper-agent-root.

Risk levels (the admin bot shows a Confirm card for "risky"):
  look  - only reads
  safe  - small, reversible fix; runs right away
  risky - deletes, changes config, or is hard to undo
"""
import glob
import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

HELPER = "/usr/local/sbin/prepper-agent-root"
GB = 1024 ** 3

KEY_UNITS = [
    "nginx", "prepper-web", "prepper-kiwix", "prepper-llm", "prepper-llmgate", "prepper-routing",
    "prepper-wifi", "prepper-firewall", "prepper-agent", "tailscaled"
]
PLAIN = {
    "nginx": "web server (home page, all tiles)", "prepper-web": "Ask, translate, places and routes backend",
    "prepper-kiwix": "library (Kiwix)", "prepper-llm": "Gemma AI model", "prepper-llmgate": "AI queue (admin first)",
    "prepper-routing": "California routing (GraphHopper)", "prepper-wifi": "hotspot starter and Wi-Fi watchdog",
    "prepper-firewall": "hotspot firewall", "prepper-agent": "admin bot", "tailscaled": "Tailscale remote access",
}


# ---------- small utilities ----------

def sh(args, timeout=60):
    try:
        p = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
        return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except FileNotFoundError:
        return 127, f"{args[0]} not found"


def root(*args, timeout=180):
    return sh(["sudo", "-n", HELPER, *args], timeout=timeout)


def http_json(url, headers=None, method="GET", data=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, method=method, data=body, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        t = r.read()
        return json.loads(t) if t else None


def http_code(url, timeout=10):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as ex:
        return ex.code
    except Exception:
        return 0

def human(nbytes):
    return f"{nbytes / GB:.1f} GB"


# ---------- whole box ----------

def unit_states():
    states = {}
    for u in KEY_UNITS:
        _, out = sh(["systemctl", "is-active", u], 10)
        states[u] = out.splitlines()[0] if out else "unknown"
    return states


THROTTLE_BITS = {0: "under-voltage now", 1: "CPU frequency capped now", 2: "throttled now", 3: "soft temperature limit now",
                 16: "under-voltage has happened since boot", 17: "frequency capping has happened", 18: "throttling has happened",
                 19: "soft temperature limit has happened"}


def pi_health(args=None):
    _, t = sh(["vcgencmd", "measure_temp"])
    temp = float(re.search(r"([\d.]+)", t).group(1)) if re.search(r"([\d.]+)", t) else None
    _, th = sh(["vcgencmd", "get_throttled"])
    val = int(th.split("=")[-1], 16) if "=" in th else 0
    flags = [msg for bit, msg in THROTTLE_BITS.items() if val & (1 << bit)]
    load1, load5, _ = os.getloadavg()
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0]) * 1024
    up = float(Path("/proc/uptime").read_text().split()[0])
    sd = shutil.disk_usage("/")
    ssd = shutil.disk_usage("/srv/prepper-data") if os.path.ismount("/srv/prepper-data") else None
    problems = []
    if temp and temp >= 80:
        problems.append(f"Hot: {temp:.0f} °C. Check the fan and airflow.")
    if val & 0b1111:
        problems.append("Power or heat limit active now: " + ", ".join(m for b, m in THROTTLE_BITS.items() if b < 4 and val & (1 << b)) + ". Use the official 27 W supply or check the battery.")
    if mem["MemAvailable"] < 600 * 1024 * 1024:
        problems.append(f"Low memory: {human(mem['MemAvailable'])} available.")
    if sd.free < 5 * GB:
        problems.append(f"SD card nearly full: {human(sd.free)} free.")
    if ssd is None:
        problems.append("SSD /srv/prepper-data is NOT mounted. The library and models live there.")
    elif ssd.free < 20 * GB:
        problems.append(f"SSD low: {human(ssd.free)} free.")
    if load5 > 6:
        problems.append(f"Very busy: load {load5:.1f} (4 cores).")
    summary = (f"{temp:.0f} °C, load {load1:.1f}, {human(mem['MemAvailable'])} memory free, "
               f"swap used {human(mem['SwapTotal'] - mem['SwapFree'])} of {human(mem['SwapTotal'])}, "
               f"SD {human(sd.free)} free, SSD {human(ssd.free) + ' free' if ssd else 'missing'}, up {up / 3600:.1f} h.")
    return {"summary": summary, "problems": problems, "throttle_history": [f for f in flags if "happened" in f]}


NOISE = re.compile(r"Refused connection|sudo\[|pam_unix|incorrect password|a password is required|conversation failed|"
                   r"could not identify password|TTY=")


def recent_errors(args=None):
    args = args or {}
    hours = max(1, min(int(args.get("hours") or 6), 72))
    service = (args.get("service") or "").strip()
    cmd = ["journalctl", "-p", "err", "--since", f"-{hours}h", "--no-pager", "-q", "-o", "short"]
    if service:
        if service not in KEY_UNITS:
            return {"summary": f"Unknown service {service}. Known: {', '.join(KEY_UNITS)}"}
        cmd += ["-u", service]
    _, out = sh(cmd, 60)
    lines = [l for l in out.splitlines() if l.strip() and not NOISE.search(l)]
    norm = Counter()
    sample = {}
    for l in lines:
        msg = re.sub(r"^\S+\s+\S+\s+\S+\s+\S+\s+", "", l)          # drop date + host
        key = re.sub(r"\d+", "#", msg)[:160]
        norm[key] += 1
        sample.setdefault(key, msg[:300])
    top = [f"{n}x {sample[k]}" for k, n in norm.most_common(8)]
    where = service or "all services"
    summary = f"{len(lines)} error lines in the last {hours} h for {where}." if lines else f"No errors in the last {hours} h for {where}."
    return {"summary": summary, "top": top}


def disk_report(args=None):
    rows = []
    for name, path in (("SD card", "/"), ("SSD", "/srv/prepper-data")):
        if os.path.ismount(path) or path == "/":
            u = shutil.disk_usage(path)
            rows.append(f"{name}: {human(u.free)} free of {human(u.total)} ({u.used * 100 // u.total}% used)")
        else:
            rows.append(f"{name}: NOT MOUNTED")
    _, du = sh(["du", "-sh", "/srv/prepper-data/zim/", "/srv/prepper-data/models/", "/srv/prepper/"], 120)
    return {"summary": "; ".join(rows), "folders": du.splitlines()}


def web_check(args=None):
    checks = {
        "home page": "http://127.0.0.1/",
        "library": "http://127.0.0.1/library/",
        "Ask backend": "http://127.0.0.1:8000/docs",
        "AI model": "http://127.0.0.1:8080/health",
        "AI queue": "http://127.0.0.1:8081/gate/status",
        "routing": "http://127.0.0.1:8989/health",
    }
    res = {name: http_code(url) for name, url in checks.items()}
    bad = [n for n, c in res.items() if not (200 <= c < 400)]
    return {"summary": "All pages answer." if not bad else "Not answering: " + ", ".join(f"{n} ({res[n] or 'no reply'})" for n in bad), "codes": res}


def network_status(args=None):
    _, active = sh(["nmcli", "-t", "-f", "NAME,DEVICE,STATE", "con", "show", "--active"])
    hotspot = "prepper-hotspot" in active
    _, ip = sh(["ip", "-4", "-brief", "addr"])
    _, ts = sh(["tailscale", "status", "--self", "--peers=false"], 15)
    online = http_code("https://api.x.ai/", 6) != 0
    _, sd = sh(["/usr/sbin/iw", "dev", "wlan0", "station", "dump"], 10)
    leases = str(sd.count("Station "))
    summary = (f"Hotspot {'UP' if hotspot else 'DOWN'}, internet {'reachable' if online else 'NOT reachable'}, "
               f"Tailscale {'up' if ts and 'offline' not in ts.lower() else 'down'}, {leases} hotspot devices connected.")
    return {"summary": summary, "addresses": ip.splitlines(), "connections": active.splitlines()}


# ---------- doctor ----------

def doctor(args=None):
    problems, notes = [], []
    states = unit_states()
    down = [u for u, s in states.items() if s != "active" and not (u == "prepper-firewall" and s in ("active", "exited"))]
    for u in down:
        problems.append(f"{PLAIN.get(u, u)} ({u}) is {states[u]}. Try: service restart {u}, then recent_errors service={u}.")
    h = pi_health()
    problems += h["problems"]
    notes.append(h["summary"])
    w = web_check()
    if "Not answering" in w["summary"]:
        problems.append(w["summary"] + ".")
    n = network_status()
    notes.append(n["summary"])
    if "Hotspot DOWN" in n["summary"]:
        problems.append("Hotspot is down. Try: service restart prepper-wifi.")
    e = recent_errors({"hours": 6})
    if e.get("top"):
        notes.append(e["summary"])
    verdict = "All good." if not problems else f"{len(problems)} problem(s) found."
    return {"summary": verdict, "problems": problems[:6], "facts": notes, "recent_errors": e.get("top", [])[:4]}


# ---------- catalog used by the admin bot ----------

def _p(props=None, required=None):
    return {"type": "object", "properties": props or {}, **({"required": required} if required else {})}


CATALOG = {
    "doctor": (doctor, "look", "Check everything at once: services, temperature, power, memory, disks, web pages, hotspot, internet, recent errors. Start here for 'is everything ok' or 'something is wrong'.", _p(), "health check problem broken ok status everything slow"),
    "pi_health": (pi_health, "look", "Temperature, power/overheat warnings, load, memory, swap, uptime, disk free.", _p(), "temperature hot power voltage memory ram swap load uptime"),
    "recent_errors": (recent_errors, "look", "Errors from the system logs, grouped. Optional service name and hours.", _p({"service": {"type": "string", "enum": KEY_UNITS}, "hours": {"type": "integer"}}), "error errors log logs crash failed failing"),
    "disk_report": (disk_report, "look", "Free space on the SD card and SSD and the biggest folders.", _p(), "disk space storage full free ssd sd card"),
    "web_check": (web_check, "look", "Tests that every page and backend answers: home, library, Ask, AI model, routing.", _p(), "website page site down tile library ask loading"),
    "network_status": (network_status, "look", "Hotspot up or down, internet reachable, Tailscale, addresses, hotspot devices.", _p(), "wifi hotspot network internet tailscale ip connected"),
}


def tool_defs(names=None):
    """Tool definitions in Responses-API shape (Grok)."""
    out = []
    for name, (_, risk, desc, params, _) in CATALOG.items():
        if names is None or name in names:
            out.append({"type": "function", "name": name, "description": desc, "parameters": params})
    return out


def call(name, args):
    fn = CATALOG[name][0]
    return fn(args or {})


def risk(name):
    return CATALOG[name][1] if name in CATALOG else None


def keywords(name):
    return CATALOG[name][4] if name in CATALOG else ""


# ---------- stage 2 helpers and helper search (helpers_s2.py) ----------
# Base tools defined in server.py (service, run, read_file...) as name -> (description, keywords); server.py fills it.
EXTRA_TOOLS = {}
LOAD_ERROR = ""
try:
    import helpers_s2 as _s2
    _s2.register(CATALOG)
    search_helpers = _s2.search_helpers
except Exception as _ex:  # a broken stage-2 file must not take down the admin bot
    LOAD_ERROR = f"helpers_s2 failed to load: {type(_ex).__name__}: {_ex}"
    search_helpers = None
try:
    import helpers_s4 as _s4
    _s4.register(CATALOG)
except Exception as _ex:  # same rule for stage 4 (lookups and runbooks)
    LOAD_ERROR = (LOAD_ERROR + "; " if LOAD_ERROR else "") + f"helpers_s4 failed to load: {type(_ex).__name__}: {_ex}"
