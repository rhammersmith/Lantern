#!/usr/bin/env python3
"""Lantern admin bot.

A tool-calling loop that can change this box: add or remove ZIMs, retune
the local llama.cpp server, edit the site, and restart its own services.
It uses Grok (xAI) while the internet works and the Pi's own Gemma model
(through the priority gate on 127.0.0.1:8081) when it does not.

It listens on 127.0.0.1 only. Tailscale serve publishes it on the tailnet,
and nginx publishes it at /admin/ on the hotspot and home network.
Login: the BOX_USER Linux password (PAM) or the old admin token.
Risky tools never run straight from the model: they become Confirm cards.
"""
import ctypes
import ctypes.util
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import helpers  # noqa: E402
try:
    import recipes  # noqa: E402
except Exception:
    recipes = None
import learned  # noqa: E402

HOST = "127.0.0.1"
PORT = int(os.environ.get("AGENT_PORT", "8091"))
ROOT = Path("/srv/prepper")
AGENT = ROOT / "agent"
ZIM_DIR = ROOT / "zim"
MODELS = ROOT / "models"
LIBRARY = ROOT / "library.xml"
UNIT_STAGING = AGENT / "llm.service"
JOBS_PATH = AGENT / "jobs.json"
PLAN_PATH = AGENT / "PLAN.md"
AUDIT = ROOT / "logs" / "agent.log"
ENV_PATH = Path("/etc/prepper-agent.env")
LLAMA = "/home/BOX_USER/src/llama.cpp/build/bin/llama-server"
HELPER = "/usr/local/sbin/prepper-agent-root"
XAI_URL = "https://api.x.ai/v1/responses"
MODEL = os.environ.get("AGENT_MODEL", "grok-4.7")
GEMMA_URLS = ("http://127.0.0.1:8081/v1/chat/completions", "http://127.0.0.1:8080/v1/chat/completions")
PLAN_LOG = AGENT / "PLAN-log.md"
BACKUPS = AGENT / "backups"
LOGIN_USER = "BOX_USER"
SESSION_HOURS = 12
LOCK_TRIES, LOCK_MINUTES = 5, 15
SERVICE_UNITS = ["prepper-llm", "prepper-llmgate", "prepper-kiwix", "prepper-web", "prepper-routing", "prepper-wifi", "nginx",
                 "prepper-agent", "prepper-firewall", "tailscaled"]

FILE_ROOTS = (
    ROOT,
    Path("/etc/systemd/system"),
    Path("/etc/nginx"),
)
SYSTEMD_OK = re.compile(r"^prepper-[a-z0-9-]+\.service$")
NGINX_OK = {
    Path("/etc/nginx/sites-available/lantern"),
    Path("/etc/nginx/sites-enabled/lantern"),
    Path("/etc/nginx/prepper-proxy.conf"),
    Path("/etc/nftables.d-prepper.nft"),
}
ZIM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,180}\.zim$")
BLOCK_RUN = re.compile(
    r"(?i)(\bsudo\b|\bsu\b|\bsystemctl\b|\breboot\b|\bshutdown\b|\bpoweroff\b|\bhalt\b|"
    r"\bmkfs\b|\bwipefs\b|\bdd\b|\bnft\b|\biptables\b|\bpasswd\b|\buseradd\b|\bvisudo\b|"
    r"\btailscale\b|\bchmod\b|\bchown\b|rm\s+-[^\n]*\brf\b|>\s*/dev/)"
)
# Files that hold passwords and keys. No tool call may name them (the bot never reads them for anyone).
SECRET_FILES = re.compile(
    r"(?i)(prepper-agent\.env|\.ssh\b|/etc/g?shadow|sudoers|id_rsa|id_ed25519|"
    r"/proc/[^\s\"']*/environ|(^|[\s/\"'])\.env\b|\bprintenv\b|(^|[\s;|&\"'])env\s*($|[;|&\"']))")
_SECRET_VALS = {"t": 0.0, "vals": []}


def secret_values():
    """Every password/key value on the box that must never reach the model or the person (cached 5 min)."""
    if time.time() - _SECRET_VALS["t"] < 300:
        return _SECRET_VALS["vals"]
    vals = set()
    for f in (Path("/etc/prepper-agent.env"),):
        try:
            for line in f.read_text().splitlines():
                if "=" in line:
                    v = line.split("=", 1)[1].strip().strip("\"'")
                    if len(v) >= 12:
                        vals.add(v)
        except OSError:
            pass
    for k in ("XAI_API_KEY", "AGENT_TOKEN"):
        if len(os.environ.get(k, "")) >= 12:
            vals.add(os.environ[k])
    _SECRET_VALS.update(t=time.time(), vals=sorted(vals, key=len, reverse=True))
    return _SECRET_VALS["vals"]


def redact(text):
    if not isinstance(text, str) or not text:
        return text
    for v in secret_values():
        if v in text:
            text = text.replace(v, "[hidden secret]")
    return re.sub(r"\bxai-[A-Za-z0-9]{20,}", "[hidden secret]", text)

SYSTEM = """You are the maintainer of Lantern, an offline emergency library on a Raspberry Pi 5 at a house in Example County, California.
The person reaches you over Tailscale, or at /admin on the Lantern hotspot and the home network after logging in with the BOX_USER password.
You may change this machine when asked: add or remove Kiwix ZIMs, change the local Gemma llama.cpp setup, edit files under /srv/prepper, and restart Lantern services.

Tools come in three kinds. Look tools only read. Safe tools (restarts and other reversible fixes) run at once.
Risky tools (deleting, downloads, model changes, file writes, shell commands that change things, reboot, shutdown) do NOT run when you call them:
the person gets a Confirm card with the exact action. When a tool returns needs_confirmation, tell the person in one line what the card does and to press Confirm. Do not ask them to type a confirmation.
For "is everything ok" or "something is wrong", call doctor first.

Rules:
- Check disk space before every download. Big files go on the SSD at /srv/prepper-data. Refuse a download that would leave under 1 GB free. Suggest what to remove first.
- ZIM downloads are asynchronous. Start one, tell the person, and use job_status later. Do not claim a file is installed until job_status says it was added to the library.
- Prefer official Kiwix downloads over https://download.kiwix.org/ or https://library.kiwix.org/.
- The local model must keep --host 127.0.0.1 and --port 8080. After set_model, say whether prepper-llm came back up.
- remove_zim, reboot and shutdown always go through a Confirm card. Restate what will happen.
- Do not open SSH or this admin bot onto the public internet. Do not weaken the wlan0 firewall (the hotspot may reach only the web server on port 80, DNS and DHCP).
- Do not invent doses, powder charges, or other emergency facts while doing admin work. You are maintaining the box, not answering the household's emergency questions.
- Keep answers short. Say what you changed and what you refused.
- The shared plan for every bot is /srv/prepper/agent/PLAN.md. Each message includes its current text. When you start, finish, or defer work, update that file with write_file before the final reply. Keep the headings Now, Open, Leave alone, and Done. Add a dated line under Done. Do not erase older Done lines."""

TOOLS = [
    {"type": "web_search"},
    {"type": "function", "name": "status", "description": "Disk, memory, temperatures, and Lantern service states.", "parameters": {"type": "object", "properties": {}}},
    {"type": "function", "name": "list_zims", "description": "ZIMs currently in the Kiwix library, with size.", "parameters": {"type": "object", "properties": {}}},
    {"type": "function", "name": "list_models", "description": "GGUF files in /srv/prepper/models.", "parameters": {"type": "object", "properties": {}}},
    {"type": "function", "name": "get_model", "description": "Current llama.cpp command line.", "parameters": {"type": "object", "properties": {}}},
    {
        "type": "function", "name": "set_model",
        "description": "Replace the llama.cpp server flags and restart prepper-llm. Vision and draft models are optional; pass an empty string to turn one off. The server stays on 127.0.0.1:8080.",
        "parameters": {
            "type": "object",
            "properties": {
                "model": {"type": "string", "description": "Absolute path under /srv/prepper/models"},
                "mmproj": {"type": "string", "description": "Vision projector path, or empty to disable vision"},
                "draft": {"type": "string", "description": "MTP draft model path, or empty to disable speculative decoding"},
                "ctx": {"type": "integer", "description": "Context length, 512 to 16384"},
                "threads": {"type": "integer", "description": "CPU threads, 1 to 4"},
                "reasoning": {"type": "string", "enum": ["on", "off"]},
                "flash_attn": {"type": "boolean"},
                "cache_type_k": {"type": "string", "enum": ["f16", "q8_0", "q4_0"]},
                "cache_type_v": {"type": "string", "enum": ["f16", "q8_0", "q4_0"]},
            },
            "required": ["model", "ctx", "threads"],
        },
    },
    {
        "type": "function", "name": "add_zim",
        "description": "Download a .zim over HTTPS into /srv/prepper/zim and add it to the library when the download finishes. Returns a job id.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "filename": {"type": "string", "description": "Optional file name ending in .zim. Defaults to the URL's file name."},
                "force": {"type": "boolean", "description": "Allow the download when the server does not report a size. Still refuses if under 1 GB would remain for a known size."},
            },
            "required": ["url"],
        },
    },
    {"type": "function", "name": "job_status", "description": "Progress of ZIM downloads.", "parameters": {"type": "object", "properties": {"job_id": {"type": "string"}}}},
    {
        "type": "function", "name": "remove_zim",
        "description": "Remove a ZIM from the Kiwix library. Deletes the file only when delete_file is true.",
        "parameters": {
            "type": "object",
            "properties": {
                "zim": {"type": "string", "description": "Library id or the .zim file name"},
                "delete_file": {"type": "boolean"},
            },
            "required": ["zim", "delete_file"],
        },
    },
    {
        "type": "function", "name": "service",
        "description": "Status, restart, or last logs for a Lantern service.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["status", "restart", "logs"]},
                "name": {"type": "string", "enum": SERVICE_UNITS},
            },
            "required": ["action", "name"],
        },
    },
    {
        "type": "function", "name": "read_file",
        "description": "Read a file under /srv/prepper, a prepper systemd unit, or the nginx/firewall config.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "max_bytes": {"type": "integer"}}, "required": ["path"]},
    },
    {
        "type": "function", "name": "write_file",
        "description": "Write a UTF-8 text file in the allowed admin paths. Refuses the library XML, model weights, and the agent secret file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]},
    },
    {
        "type": "function", "name": "run",
        "description": "Run a shell command as user BOX_USER, working directory /srv/prepper. No sudo, systemctl, reboot, or disk-format commands. Use the other tools for those.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["command"]},
    },
    {
        "type": "function", "name": "reboot",
        "description": "Reboot the Pi. The person confirms on a card.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function", "name": "shutdown",
        "description": "Stop services cleanly and power the Pi off (for example before a battery runs out). Someone must unplug and replug power to start it again. The person confirms on a card.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function", "name": "save_fix",
        "description": "Save the fix that just worked in this conversation as a reusable helper. The steps are taken automatically from what was done and worked; give only a short title and when to use it. The person confirms on a card.",
        "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "when_to_use": {"type": "string"}, "keywords": {"type": "string"}}, "required": []},
    },
    {
        "type": "function", "name": "run_fix",
        "description": "Run a saved fix by name (steps saved earlier from a fix that worked), then its checks. Needs a Confirm card if any step is risky.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "type": "function", "name": "list_fixes",
        "description": "List the saved fixes with their steps and how often they were used.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "type": "function", "name": "forget_fix",
        "description": "Delete a saved fix. The person confirms on a card.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    },
] + helpers.tool_defs()

# Plain words the offline model uses to pick a few tools for each question (it cannot hold them all).
BASE_KEYWORDS = {
    "status": "status", "list_zims": "zim zims library book books kiwix list", "list_models": "model models gguf",
    "get_model": "model gemma llm ai context settings", "set_model": "model gemma llm ai context change threads",
    "add_zim": "add download zim book install", "job_status": "download progress zim job",
    "remove_zim": "remove delete zim book uninstall", "service": "restart service start stop status logs down",
    "read_file": "read show file config", "write_file": "edit write change file config fix page",
    "run": "command run shell check", "reboot": "reboot restart pi",
    "save_fix": "save remember fix helper next time learn keep worked store",
    "run_fix": "saved fix again repeat same last time usual",
    "list_fixes": "saved fixes list learned helpers remembered",
    "forget_fix": "forget delete remove saved fix helper", "shutdown": "shutdown power off battery turn off",
}
GEMMA_ALWAYS = ["doctor", "find_helper", "service", "run"]
GEMMA_MAX_TOOLS = 9
LOOK = {"status", "list_zims", "list_models", "get_model", "job_status", "read_file"}
RISKY = {"set_model", "add_zim", "remove_zim", "write_file", "reboot", "shutdown"}
SAFE_PROGRAMS = {"ls", "cat", "head", "tail", "grep", "egrep", "zgrep", "df", "du", "free", "uptime", "ps", "pgrep", "stat", "wc",
                 "sort", "uniq", "cut", "tr", "echo", "date", "which", "file", "ffprobe", "vcgencmd", "ss", "lsblk", "findmnt",
                 "journalctl", "ip", "id", "whoami", "hostname", "uname", "lsusb", "dmesg", "env", "printenv", "true", "test",
                 "basename", "dirname", "realpath", "readlink", "md5sum", "sha256sum", "column", "nl", "less", "more", "jq", "find", "curl", "nmcli", "sed"}

LIB_LOCK = threading.Lock()
CHAT_LOCK = threading.Lock()
JOBS_LOCK = threading.Lock()


def audit(event, **fields):
    AUDIT.parent.mkdir(parents=True, exist_ok=True)
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
    with AUDIT.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, default=str)[:4000] + "\n")


def read_env_file():
    vals = {}
    try:
        text = ENV_PATH.read_text()
    except OSError:
        return vals
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals


def secret(name, default=""):
    return read_env_file().get(name) or os.environ.get(name, default)


def run_cmd(args, timeout=60, cwd=None):
    p = subprocess.run(args, cwd=cwd, text=True, capture_output=True, timeout=timeout)
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode, out[-12000:]


def sudo_helper(args, timeout=180):
    return run_cmd(["sudo", "-n", HELPER, *args], timeout=timeout)


def allowed_path(path, write=False):
    try:
        p = Path(path).expanduser().resolve()
    except OSError:
        return None
    if p == ENV_PATH or p == Path("/etc/sudoers.d/prepper-agent"):
        return None
    if write and p.suffix in {".gguf", ".zim"}:
        return None
    if write and p == LIBRARY:
        return None
    if p == Path("/etc/nftables.d-prepper.nft") and write:
        return None
    if p.is_relative_to(ROOT):
        return p
    if p.parent == Path("/etc/systemd/system") and SYSTEMD_OK.match(p.name):
        return p
    if p in NGINX_OK:
        return p
    return None


def books():
    text = LIBRARY.read_text(errors="replace")
    found = []
    for m in re.finditer(r"<book\s([^>]*?)\s*/?>", text):
        attrs = dict(re.findall(r'([A-Za-z0-9_:-]+)="([^"]*)"', m.group(1)))
        if "id" in attrs:
            found.append(attrs)
    return found


def find_book(zim):
    zim = zim.strip()
    for b in books():
        path = b.get("path", "")
        if b.get("id") == zim or path == zim or Path(path).name == zim or Path(path).name == Path(zim).name:
            return b
    return None


def disk_free():
    st = os.statvfs(ZIM_DIR.resolve())   # ZIMs live on the SSD (zim is a symlink), not on the SD card
    return st.f_bavail * st.f_frsize


def tool_status():
    code, df = run_cmd(["df", "-h", "/"])
    code, mem = run_cmd(["free", "-h"])
    throttled = Path("/sys/devices/platform/soc/soc:firmware/get_throttled")
    # vcgencmd is the reliable source; fall back to a note if it is missing.
    code, thr = run_cmd(["vcgencmd", "get_throttled"])
    units = ["prepper-llm", "prepper-kiwix", "prepper-web", "prepper-routing", "prepper-wifi", "nginx", "prepper-agent", "tailscaled"]
    states = {}
    for u in units:
        c, out = run_cmd(["systemctl", "is-active", u])
        states[u] = out.strip() or ("active" if c == 0 else "inactive")
    return {"disk": df.strip(), "memory": mem.strip(), "throttled": thr.strip(), "services": states, "free_bytes": disk_free()}


def tool_list_zims():
    rows = []
    for b in books():
        name = Path(b.get("path", "")).name
        fp = ZIM_DIR / name
        rows.append({
            "id": b.get("id"),
            "file": name,
            "title": b.get("title", ""),
            "language": b.get("language", ""),
            "bytes": fp.stat().st_size if fp.is_file() else None,
        })
    rows.sort(key=lambda r: r["file"])
    return {"count": len(rows), "zims": rows}


def tool_list_models():
    rows = []
    for p in sorted(MODELS.glob("*")):
        if p.is_file():
            rows.append({"path": str(p), "bytes": p.stat().st_size})
    return {"models": rows}


def current_exec():
    text = Path("/etc/systemd/system/prepper-llm.service").read_text()
    for line in text.splitlines():
        if line.startswith("ExecStart="):
            return line[len("ExecStart="):]
    return ""


def tool_get_model():
    return {"exec": current_exec(), "unit": Path("/etc/systemd/system/prepper-llm.service").read_text()}


def model_file(path):
    if not path:
        return ""
    p = Path(path).expanduser().resolve()
    if not p.is_file() or not p.is_relative_to(MODELS.resolve()):
        raise ValueError(f"model file must already exist under {MODELS}: {path}")
    return str(p)


def tool_set_model(args):
    model = model_file(args["model"])
    mmproj = model_file(args.get("mmproj") or "")
    draft = model_file(args.get("draft") or "")
    ctx = int(args["ctx"])
    threads = int(args["threads"])
    if not 512 <= ctx <= 16384:
        raise ValueError("ctx must be from 512 to 16384")
    if not 1 <= threads <= 4:
        raise ValueError("threads must be from 1 to 4")
    cmd = [LLAMA, "-m", model, "-c", str(ctx), "-np", "1", "-t", str(threads), "--host", "127.0.0.1", "--port", "8080"]
    reasoning = args.get("reasoning") or "off"
    if reasoning not in {"on", "off"}:
        raise ValueError("reasoning must be on or off")
    cmd += ["--reasoning", reasoning]
    if mmproj:
        cmd += ["--mmproj", mmproj]
    if draft:
        cmd += ["-md", draft, "--spec-type", "draft-mtp"]
    if args.get("flash_attn"):
        cmd += ["-fa", "on"]
    for flag, key in (("--cache-type-k", "cache_type_k"), ("--cache-type-v", "cache_type_v")):
        if args.get(key):
            cmd += [flag, args[key]]
    unit = f"""# Written by the Lantern admin bot
[Unit]
Description=Lantern AI (llama.cpp server)
After=network.target
[Service]
User=BOX_USER
ExecStart={shlex.join(cmd)}
Restart=always
RestartSec=10
Nice=5
[Install]
WantedBy=multi-user.target
"""
    backup_file(Path("/etc/systemd/system/prepper-llm.service"))
    UNIT_STAGING.write_text(unit)
    code, out = sudo_helper(["install-llm"], timeout=300)
    up = False
    deadline = time.time() + 240
    while time.time() < deadline:
        probe = subprocess.run(["python3", "-c", "import socket;s=socket.create_connection(('127.0.0.1',8080),2);s.close()"], capture_output=True)
        if probe.returncode == 0:
            up = True
            break
        time.sleep(3)
    logs = ""
    if not up:
        _, logs = sudo_helper(["logs", "prepper-llm"], timeout=30)
    return {"restart_exit": code, "restart_output": out[-2000:], "listening": up, "exec": shlex.join(cmd), "log_tail": logs[-2000:]}


def head_length(url):
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            n = r.headers.get("Content-Length")
            return int(n) if n else None
    except Exception:
        return None


def load_jobs():
    try:
        return json.loads(JOBS_PATH.read_text())
    except Exception:
        return {}


def save_jobs(jobs):
    JOBS_PATH.write_text(json.dumps(jobs, indent=2))


def finish_download(job_id):
    with JOBS_LOCK:
        jobs = load_jobs()
        job = jobs.get(job_id)
        if not job or job.get("state") != "downloading":
            return
        dest = Path(job["partial"])
        final = Path(job["final"])
        expected = job.get("expected_bytes") or 0
        big_enough = dest.is_file() and dest.stat().st_size > 1_000_000 and (not expected or dest.stat().st_size >= expected * 0.98)
        if big_enough:
            dest.replace(final)
            job["state"] = "adding"
            jobs[job_id] = job
            save_jobs(jobs)
        else:
            job["state"] = "failed"
            job["error"] = "download ended before a complete ZIM was written"
            jobs[job_id] = job
            save_jobs(jobs)
            return
    try:
        with LIB_LOCK:
            code, out = run_cmd(["kiwix-manage", str(LIBRARY), "add", str(final), f"--zimPathToSave=zim/{final.name}"], timeout=180, cwd=str(ROOT))
            if code != 0:
                raise RuntimeError(out[-1000:])
            rcode, rout = sudo_helper(["restart", "prepper-kiwix"], timeout=60)
            if rcode != 0:
                raise RuntimeError(rout[-1000:])
        with JOBS_LOCK:
            jobs = load_jobs()
            jobs[job_id]["state"] = "installed"
            jobs[job_id]["bytes"] = final.stat().st_size
            save_jobs(jobs)
        audit("zim_installed", file=final.name)
    except Exception as ex:
        with JOBS_LOCK:
            jobs = load_jobs()
            jobs[job_id]["state"] = "failed"
            jobs[job_id]["error"] = str(ex)[:500]
            save_jobs(jobs)
        audit("zim_install_failed", file=final.name, error=str(ex)[:300])


def watch_job(job_id, pid):
    while True:
        time.sleep(5)
        # Our own child: reap it. A finished child stays a zombie (and os.kill(pid, 0) still succeeds) until reaped,
        # so check waitpid first. Not our child (after a restart): fall back to os.kill.
        try:
            done_pid, _ = os.waitpid(pid, os.WNOHANG)
            if done_pid == 0:
                continue
        except ChildProcessError:
            try:
                os.kill(pid, 0)
                continue
            except OSError:
                pass
        except OSError:
            pass
        finish_download(job_id)
        return


def resume_jobs():
    jobs = load_jobs()
    for job_id, job in jobs.items():
        if job.get("state") == "downloading" and job.get("pid"):
            try:
                os.kill(job["pid"], 0)
            except OSError:
                finish_download(job_id)
            else:
                threading.Thread(target=watch_job, args=(job_id, job["pid"]), daemon=True).start()


def tool_add_zim(args):
    url = args["url"].strip()
    if not url.startswith("https://"):
        raise ValueError("url must start with https://")
    name = args.get("filename") or url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    if not ZIM_NAME.match(name):
        raise ValueError("filename must be a plain .zim name")
    final = ZIM_DIR / name
    if final.is_file():
        with LIB_LOCK:
            if find_book(name):
                return {"state": "already_installed", "file": name}
            code, out = run_cmd(["kiwix-manage", str(LIBRARY), "add", str(final), f"--zimPathToSave=zim/{name}"], timeout=180, cwd=str(ROOT))
            if code != 0:
                raise RuntimeError(out[-800:])
            sudo_helper(["restart", "prepper-kiwix"])
        return {"state": "installed_existing_file", "file": name}
    size = head_length(url)
    free = disk_free()
    reserve = 1_000_000_000
    if size is not None and size + reserve > free:
        raise ValueError(f"need about {size} bytes and {reserve} bytes spare, have {free} bytes free. Remove a ZIM first.")
    if size is None and not args.get("force"):
        raise ValueError(f"the server did not report a file size, and only {free} bytes are free. Pass force true only if you accept that risk, or pick a file with a known size.")
    partial = ZIM_DIR / (name + ".partial")
    log = AGENT / "downloads" / (name + ".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    job_id = secrets.token_hex(4)
    proc = subprocess.Popen(
        ["curl", "-L", "--fail", "--retry", "5", "--retry-delay", "5", "-C", "-", "--output", str(partial), url],
        stdout=log.open("ab"),
        stderr=subprocess.STDOUT,
        start_new_session=True,
        cwd=str(ZIM_DIR),
    )
    job = {"id": job_id, "url": url, "file": name, "partial": str(partial), "final": str(final), "pid": proc.pid, "state": "downloading", "expected_bytes": size, "started": time.time()}
    with JOBS_LOCK:
        jobs = load_jobs()
        jobs[job_id] = job
        save_jobs(jobs)
    threading.Thread(target=watch_job, args=(job_id, proc.pid), daemon=True).start()
    audit("zim_download_started", file=name, url=url, job=job_id)
    return {"job_id": job_id, "state": "downloading", "file": name, "expected_bytes": size, "free_bytes": free}


def tool_job_status(args):
    jobs = load_jobs()
    want = args.get("job_id")
    chosen = [jobs[want]] if want and want in jobs else list(jobs.values())
    rows = []
    for job in chosen:
        partial = Path(job.get("partial", ""))
        final = Path(job.get("final", ""))
        got = partial.stat().st_size if partial.is_file() else (final.stat().st_size if final.is_file() else 0)
        rows.append({k: job.get(k) for k in ("id", "file", "state", "error", "expected_bytes", "url")} | {"bytes": got})
    return {"jobs": rows[-20:]}


def tool_remove_zim(args):
    book = find_book(args["zim"])
    if not book:
        raise ValueError("no library entry matches that id or file name")
    delete = bool(args.get("delete_file"))
    name = Path(book.get("path", "")).name
    with LIB_LOCK:
        code, out = run_cmd(["kiwix-manage", str(LIBRARY), "remove", book["id"]], timeout=60, cwd=str(ROOT))
        if code != 0:
            raise RuntimeError(out[-800:])
        removed_file = False
        if delete:
            fp = ZIM_DIR / name
            if fp.is_file():
                fp.unlink()
                removed_file = True
        rcode, rout = sudo_helper(["restart", "prepper-kiwix"], timeout=60)
    audit("zim_removed", file=name, deleted=delete)
    return {"removed": book.get("title") or name, "file": name, "file_deleted": removed_file, "kiwix_restart": rout.strip() if rcode == 0 else rout[-400:]}


def tool_service(args):
    action, name = args["action"], args["name"]
    if action == "status":
        code, out = run_cmd(["systemctl", "status", name, "--no-pager", "-n", "20"])
        return {"exit": code, "output": out[-4000:]}
    if action == "logs":
        code, out = sudo_helper(["logs", name], timeout=30)
        return {"exit": code, "output": out[-6000:]}
    if action == "restart":
        if name == "prepper-agent":
            # Restart ourselves after the HTTP response has a chance to flush.
            threading.Timer(1.0, lambda: sudo_helper(["restart", name])).start()
            return {"scheduled": True}
        code, out = sudo_helper(["restart", name], timeout=120)
        return {"exit": code, "output": out[-2000:]}
    raise ValueError("unknown action")


def tool_read_file(args):
    p = allowed_path(args["path"])
    if p is None or not p.is_file():
        raise ValueError("that path is not readable by the admin bot")
    n = int(args.get("max_bytes") or 20000)
    n = max(200, min(n, 60000))
    data = p.read_bytes()[:n]
    return {"path": str(p), "truncated": p.stat().st_size > n, "content": data.decode("utf-8", "replace")}


def tool_write_file(args):
    p = allowed_path(args["path"], write=True)
    if p is None:
        raise ValueError("that path is not writable by the admin bot")
    content = args["content"]
    if not isinstance(content, str) or len(content.encode()) > 1_000_000:
        raise ValueError("content must be text under 1 MB")
    if p.parent == Path("/etc/systemd/system"):
        raise ValueError("use set_model for the llama unit. Other unit files are not written from here.")
    p.parent.mkdir(parents=True, exist_ok=True)
    backup = backup_file(p)
    p.write_text(content)
    audit("write_file", path=str(p), bytes=len(content.encode()), backup=backup)
    return {"wrote": str(p), "bytes": len(content.encode()), "backup": backup}


def backup_file(p):
    """Copy a file into agent/backups before it is changed. Returns the backup path or None."""
    p = Path(p)
    if not p.is_file():
        return None
    BACKUPS.mkdir(parents=True, exist_ok=True)
    dest = BACKUPS / (time.strftime("%Y%m%d-%H%M%S") + "__" + str(p).strip("/").replace("/", "__"))
    shutil.copy2(p, dest)
    return str(dest)


def tool_run(args):
    command = args["command"].strip()
    if not command or BLOCK_RUN.search(command) or SECRET_FILES.search(command):
        raise ValueError("that command is blocked. Use service, set_model, add_zim, or remove_zim.")
    timeout = int(args.get("timeout") or 60)
    timeout = max(1, min(timeout, 600))
    env = {k: v for k, v in os.environ.items() if k not in {"XAI_API_KEY", "AGENT_TOKEN"}}
    p = subprocess.run(["bash", "-lc", command], cwd=str(ROOT), text=True, capture_output=True, timeout=timeout, env=env)
    audit("run", command=command[:300], exit=p.returncode)
    out = ((p.stdout or "") + (p.stderr or ""))[-8000:]
    return {"exit": p.returncode, "output": out}


def tool_reboot(args):
    # Only reached through a confirmed card (see execute_confirmed).
    audit("reboot")
    threading.Timer(2.0, lambda: sudo_helper(["reboot-box", "REBOOT"])).start()
    return {"rebooting": True, "summary": "The Pi is restarting. Pages come back in about 2 minutes."}


def tool_shutdown(args):
    audit("shutdown")
    threading.Timer(2.0, lambda: sudo_helper(["shutdown-box", "SHUTDOWN"])).start()
    return {"shutting_down": True, "summary": "The Pi is powering off. Unplug and replug power to start it again."}


DISPATCH = {
    "status": lambda a: tool_status(),
    "list_zims": lambda a: tool_list_zims(),
    "list_models": lambda a: tool_list_models(),
    "get_model": lambda a: tool_get_model(),
    "set_model": tool_set_model,
    "add_zim": tool_add_zim,
    "job_status": tool_job_status,
    "remove_zim": tool_remove_zim,
    "service": tool_service,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "run": tool_run,
    "reboot": tool_reboot,
    "shutdown": tool_shutdown,
    "save_fix": lambda a: tool_save_fix(a),
    "run_fix": lambda a: tool_run_fix(a),
    "list_fixes": lambda a: tool_list_fixes(a),
    "forget_fix": lambda a: tool_forget_fix(a),
}
for _name in helpers.CATALOG:
    DISPATCH[_name] = (lambda n: (lambda a: helpers.call(n, a)))(_name)


def run_is_readonly(command):
    """True when every piece of a shell command is a known read-only program with no writes."""
    if re.search(r"`|\$\(|<\(|>\s*(?!/dev/null|&)|\btee\b|\bxargs\b", command):
        return False
    for seg in re.split(r"\|\||&&|;|\|", command):
        words = seg.strip().split()
        if not words:
            continue
        prog = os.path.basename(words[0])
        if prog not in SAFE_PROGRAMS:
            return False
        rest = " ".join(words[1:])
        if prog == "find" and re.search(r"-delete|-exec|-ok|-fprint", rest):
            return False
        if prog == "sed" and re.search(r"(^|\s)-i|--in-place", rest):
            return False
        if prog == "curl" and re.search(r"(^|\s)(-X|-d|--data|-F|--form|-T|--upload|-o|-O|--output)", rest):
            return False
        if prog == "nmcli" and not re.search(r"\b(show|status|list)\b", rest):
            return False
        if prog == "nmcli" and re.search(r"\b(up|down|modify|delete|add|connect|disconnect|reload|radio)\b", rest):
            return False
        if prog == "journalctl" and re.search(r"--vacuum|--rotate|--flush", rest):
            return False
    return True


def tool_risk(name, args):
    if name in ("save_fix", "forget_fix"):
        return "risky"
    if name == "list_fixes":
        return "look"
    if name == "run_fix":
        fx = learned.get((args or {}).get("name", ""))
        if not fx:
            return "look"   # the call just reports "no such fix"
        levels = [tool_risk(st["tool"], st.get("args") or {}) for st in fx["steps"] if st["tool"] not in learned.NOT_STEPS]
        return "risky" if "risky" in levels else ("safe" if "safe" in levels else "look")
    if name == "recipe":
        r = recipes.risk((args or {}).get("name") or (args or {}).get("recipe")) if recipes else None
        # "root" recipes only print the sudo command for the person; they run nothing.
        return {"risky": "risky", "safe": "safe"}.get(r, "look")
    if name in helpers.CATALOG:
        return helpers.risk(name)
    if name in LOOK:
        return "look"
    if name == "service":
        return "look" if args.get("action") in ("status", "logs") else "safe"
    if name == "write_file":
        p = allowed_path(args.get("path", ""), write=True)
        if p in (PLAN_PATH, PLAN_LOG):
            return "safe"  # the shared plan is updated after every task; it is backed up first
        return "risky"
    if name == "run":
        return "look" if run_is_readonly(args.get("command", "")) else "risky"
    return "risky"


def describe_action(name, args):
    """Title, details and undo note for a Confirm card. Written by code, not by the model."""
    a = args or {}
    if name == "remove_zim":
        if a.get("delete_file"):
            return (f"Remove {a.get('zim')} from the library and DELETE the file",
                    "The book disappears from the library and its file is erased.",
                    "Cannot be undone. You would have to download it again.")
        return (f"Remove {a.get('zim')} from the library", "The file stays on the SSD.", "Can be added back later.")
    if name == "add_zim":
        return (f"Download {a.get('filename') or a.get('url', '').rsplit('/', 1)[-1]}", f"From {a.get('url')}. Needs internet. Refused if under 1 GB would be left.",
                "Can be removed later with remove_zim.")
    if name == "set_model":
        return ("Change the Gemma AI settings and restart it", json.dumps(a)[:400],
                "Ask and Translate stop for about a minute. The old unit file is backed up first.")
    if name == "write_file":
        p = a.get("path", "")
        old = Path(p).read_text(errors="replace") if Path(p).is_file() else ""
        new = a.get("content", "")
        return (f"Write {p}", f"{len(old.splitlines())} lines now, {len(new.splitlines())} lines after. First new lines:\n" + "\n".join(new.splitlines()[:8])[:600],
                "The current file is copied to /srv/prepper/agent/backups first." if old else "New file.")
    if name == "run":
        cmd = a.get("command", "")
        return (f"Run: {cmd[:70]}{'…' if len(cmd) > 70 else ''}", cmd[:600],
                "Runs as BOX_USER. May change or delete files and cannot always be undone. Check the command before you confirm.")
    if name == "reboot":
        return ("Restart the Pi", "Everything stops for about 2 minutes, including the hotspot.", "Comes back by itself.")
    if name == "shutdown":
        return ("Power the Pi off", "Services stop cleanly, then the Pi turns off.", "Someone must unplug and replug power to turn it back on.")
    if name == "service":
        return (f"{a.get('action')} {a.get('name')}", "", "")
    if name == "save_fix":
        return (f"Save a new helper: {a.get('title')}", "Steps it will repeat:\n" + "\n".join(learned.describe_steps(a.get("steps") or []))
                + ("\nThen checks: " + ", ".join(v["tool"] for v in a.get("verify") or []) if a.get("verify") else ""),
                "Saved helpers can be deleted later with forget_fix. Running it later still asks for Confirm if a step is risky.")
    if name == "run_fix":
        fx = learned.get(a.get("name", "")) or {"title": a.get("name"), "steps": []}
        return (f"Run saved fix: {fx['title']}", "\n".join(learned.describe_steps(fx["steps"])),
                "Runs every step in order; stops at the first failure. Check the steps before you confirm.")
    if name == "forget_fix":
        return (f"Delete saved fix {a.get('name')}", "", "A backup of the saved fixes file is kept in /srv/prepper/agent/backups.")
    if name == "recipe" and recipes:
        params = a.get("params") if isinstance(a.get("params"), dict) else {k: v for k, v in a.items() if k not in ("name", "recipe", "params")}
        return recipes.describe(a.get("name") or a.get("recipe"), params)
    return (name, json.dumps(a)[:400], "")


# ---------- what was done in each conversation (for save_fix) ----------

ACTIONS = {}          # session -> [{tool, args, risk, ok, t}]
ACTIONS_LOCK = threading.Lock()


def record_action(session, name, args, risk, result):
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
        ok = isinstance(parsed, dict) and "error" not in parsed and not str(parsed.get("summary", "")).startswith(("Recipe ", "No recipe", "Unknown"))
    except Exception:
        ok = False
    with ACTIONS_LOCK:
        lst = ACTIONS.setdefault(session, [])
        lst.append({"tool": name, "args": args, "risk": risk, "ok": ok, "t": time.time()})
        del lst[:-40]


def tool_save_fix(args):
    steps = args.get("steps") or []
    bad = [st["tool"] for st in steps if st["tool"] not in DISPATCH or st["tool"] in learned.NOT_STEPS]
    if not steps or bad:
        return {"error": "Nothing valid to save." + (f" Not allowed as steps: {bad}" if bad else "")}
    title = (args.get("title") or "Saved fix").strip()
    name = learned.save(learned.slug(title), title, (args.get("when_to_use") or "").strip(), (args.get("keywords") or "").strip(),
                        steps, args.get("verify") or [], "the person (Confirm card)", args.get("_backend", ""))
    plan_log(f"Admin bot: saved a new fix helper '{name}' ({title}): " + "; ".join(learned.describe_steps(steps)) + " Lantern admin bot")
    return {"summary": f"Saved as '{name}'. Next time, ask to run it (run_fix {name}).", "steps": learned.describe_steps(steps)}


def tool_run_fix(args):
    name = (args.get("name") or "").strip()
    fx = learned.get(name)
    if not fx:
        return {"error": f"No saved fix called {name}. list_fixes shows them."}
    out, ok = [], True
    for i, st in enumerate(fx["steps"], 1):
        if st["tool"] in learned.NOT_STEPS or st["tool"] not in DISPATCH:
            out.append(f"{i}. skipped {st['tool']} (not allowed)")
            continue
        res = call_tool(st["tool"], json.dumps(st.get("args") or {}))
        try:
            parsed = json.loads(res)
        except Exception:
            parsed = {"summary": res[:200]}
        good = "error" not in parsed
        out.append(f"{i}. {learned.describe_steps([st])[0][3:]} -> {'OK' if good else 'FAILED'}: {str(parsed.get('summary') or parsed.get('error') or '')[:200]}")
        if not good:
            ok = False
            break
    checks = []
    if ok:
        for v in fx.get("verify") or []:
            if v["tool"] in DISPATCH and tool_risk(v["tool"], v.get("args") or {}) == "look":
                try:
                    checks.append(str(json.loads(call_tool(v["tool"], json.dumps(v.get("args") or {}))).get("summary", ""))[:300])
                except Exception:
                    pass
    summary = f"Saved fix '{fx['title']}' {'finished' if ok else 'STOPPED at a failed step'}."
    learned.mark_used(name, ok, summary + (" Check: " + checks[0] if checks else ""))
    plan_log(f"Admin bot: ran saved fix '{name}': {'OK' if ok else 'FAILED'}. Lantern admin bot")
    return {"summary": summary, "steps": out, "checks_after": checks} if ok else {"error": summary, "steps": out}


def tool_list_fixes(args):
    fx = learned.all_fixes()
    if not fx:
        return {"summary": "No saved fixes yet. After a fix works, ask to save it."}
    return {"summary": f"{len(fx)} saved fixes.",
            "fixes": [f"{k}: {v['title']} (used {v.get('uses', 0)}x, saved {v['created']}). Steps: " + " ".join(learned.describe_steps(v["steps"]))
                      for k, v in fx.items()]}


def tool_forget_fix(args):
    name = (args.get("name") or "").strip()
    if not learned.forget(name):
        return {"error": f"No saved fix called {name}."}
    plan_log(f"Admin bot: deleted saved fix '{name}'. Lantern admin bot")
    return {"summary": f"Deleted saved fix {name}."}


def call_tool(name, raw_args):
    if name not in DISPATCH:
        return json.dumps({"error": f"unknown tool {name}"})
    try:
        args = json.loads(raw_args or "{}")
        if not isinstance(args, dict):
            raise ValueError("arguments must be an object")
        result = DISPATCH[name](args)
        return json.dumps(result, default=str)[:20000]
    except Exception as ex:
        audit("tool_error", tool=name, error=str(ex)[:300])
        return json.dumps({"error": str(ex)[:800]})


def xai_request(payload):
    key = secret("XAI_API_KEY")
    if not key:
        raise RuntimeError("XAI_API_KEY is not set in /etc/prepper-agent.env")
    data = json.dumps(payload).encode()
    req = urllib.request.Request(XAI_URL, data=data, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return json.load(r)
    except urllib.error.HTTPError as ex:
        body = ex.read().decode("utf-8", "replace")[:1500]
        raise RuntimeError(f"xAI API {ex.code}: {body}") from None


def message_text(resp):
    parts = []
    for item in resp.get("output") or []:
        if item.get("type") != "message":
            continue
        for c in item.get("content") or []:
            if c.get("type") in {"output_text", "text"} and c.get("text"):
                parts.append(c["text"])
    return "\n".join(parts).strip()


def shared_plan():
    try:
        text = PLAN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        text = "(no shared plan file yet)"
    if len(text) > 6000:
        text = text[:6000] + "\n…(plan truncated)"
    return text


def with_plan(message):
    return (
        "Shared plan on this box. If this list changes, update /srv/prepper/agent/PLAN.md "
        "before the final reply:\n"
        + shared_plan()
        + "\n\nMessage:\n"
        + message
    )


# ---------- confirm cards ----------

PENDING = {}          # id -> {tool, args, backend, session, created, title, details, undo}
PENDING_LOCK = threading.Lock()


def plan_log(line):
    try:
        with PLAN_LOG.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %I:%M %p %Z").replace(" 0", " ") + " — " + line.strip() + "\n")
    except OSError:
        pass


def gated_tool(name, raw_args, backend, session):
    """Run look/safe tools now. Turn risky ones into a Confirm card and tell the model so."""
    try:
        args = json.loads(raw_args or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except Exception:
        return json.dumps({"error": "arguments must be a JSON object"}), None
    if name not in DISPATCH:
        return json.dumps({"error": f"unknown tool {name}"}), None
    if SECRET_FILES.search(raw_args or ""):
        audit("secret_refused", tool=name)
        return json.dumps({"error": "Refused: that file or command holds passwords or API keys. The admin bot never reads or shows them. "
                                    "Tell the person to read it themselves over SSH if they really need it."}), None
    if name == "save_fix":
        with ACTIONS_LOCK:
            acts = list(ACTIONS.get(session, []))
        steps, verify = learned.steps_from_actions(acts)
        if not steps:
            return json.dumps({"error": "Nothing to save yet: no fix (restart, repair or other change) has worked in this conversation. Do the fix first, then save it."}), None
        # "When to use it": the problem the person described earlier in this conversation.
        asked = [m["content"] for m in load_state(session).get("transcript", []) if m["role"] == "user"]
        asked = [re.sub(r"^Since your last reply:.*?\n\n", "", q, flags=re.S) for q in asked]
        problem = next((q for q in reversed(asked) if not re.search(r"\b(save|worked|remember)\b", q, re.I)), "")
        args.update(steps=steps, verify=verify, _backend=backend,
                    when_to_use=((args.get("when_to_use") or "") + " " + problem[:200]).strip())
    if name == "run_fix" and not learned.get(args.get("name", "")):
        # Help a small model that guessed the name: use the best match.
        hits = helpers.search_helpers(args.get("name", "").replace("_", " "), learned.catalog(), 1) if helpers.search_helpers else []
        if hits:
            args["name"] = hits[0][1]
    level = tool_risk(name, args)
    if level != "risky":
        result = redact(call_tool(name, json.dumps(args)))
        record_action(session, name, args, level, result)
        return result, None
    title, details, undo = describe_action(name, args)
    card_id = secrets.token_hex(6)
    card = {"id": card_id, "tool": name, "args": args, "backend": backend, "session": session, "created": time.time(),
            "title": title, "details": details, "undo": undo}
    with PENDING_LOCK:
        for k in [k for k, v in PENDING.items() if time.time() - v["created"] > 3600]:
            PENDING.pop(k, None)
        PENDING[card_id] = card
    audit("card", id=card_id, tool=name, backend=backend)
    return json.dumps({"status": "needs_confirmation", "card": title,
                       "note": "Not done yet. The person sees a Confirm card for this. Tell them in one line what it does and to press Confirm."}), public_card(card)


def public_card(c):
    return {k: c[k] for k in ("id", "title", "details", "undo", "backend")} | {"tool": c["tool"]}


def execute_confirmed(card_id, decision, who):
    with PENDING_LOCK:
        card = PENDING.pop(card_id, None)
    if not card:
        return {"error": "That card has expired or was already used. Ask again."}
    if decision != "confirm":
        audit("card_cancelled", id=card_id, tool=card["tool"])
        note_session(card["session"], f"The person CANCELLED: {card['title']}.")
        return {"cancelled": True, "summary": "Cancelled. Nothing was changed."}
    result = redact(call_tool(card["tool"], json.dumps(card["args"])))
    record_action(card["session"], card["tool"], card["args"], "risky", result)
    try:
        parsed = json.loads(result)
    except Exception:
        parsed = {"output": result}
    ok = "error" not in parsed
    summary = parsed.get("summary") or ("Done." if ok else "Failed: " + str(parsed.get("error"))[:300])
    plan_log(f"Admin bot ({card['backend']}), confirmed by the person from {who}: {card['title']}. "
             f"{'OK' if ok else 'FAILED'}: {str(summary)[:200]} Lantern admin bot")
    audit("card_confirmed", id=card_id, tool=card["tool"], ok=ok)
    note_session(card["session"], f"The person CONFIRMED: {card['title']}. Result: {result[:600]}")
    return {"ok": ok, "summary": summary, "result": result[:3000]}


def session_path(session):
    d = AGENT / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{session}.json"


def load_state(session):
    try:
        return json.loads(session_path(session).read_text())
    except Exception:
        return {"previous_response_id": None, "transcript": [], "notes": []}


def save_state(session, state):
    session_path(session).write_text(json.dumps(state))


def note_session(session, text):
    state = load_state(session)
    state.setdefault("notes", []).append(text[:800])
    state["notes"] = state["notes"][-4:]
    save_state(session, state)


# ---------- backends ----------

_ONLINE = {"t": 0, "ok": False}


def grok_online():
    if not secret("XAI_API_KEY"):
        return False
    if time.time() - _ONLINE["t"] < 60:
        return _ONLINE["ok"]
    ok = False
    try:
        with socket.create_connection(("api.x.ai", 443), timeout=4):
            ok = True
    except OSError:
        ok = False
    _ONLINE.update(t=time.time(), ok=ok)
    return ok


def grok_problem(ex):
    s = str(ex)
    if "402" in s or "credits" in s or "spending-limit" in s:
        return "the xAI account is out of credits"
    if "429" in s:
        return "xAI rate limit"
    if s.startswith("xAI API"):
        return s[:80]
    return f"no internet ({type(ex).__name__})"


def chat(session, message):
    state = load_state(session)
    notes = state.pop("notes", [])
    if notes:
        message = "Since your last reply:\n" + "\n".join(notes) + "\n\n" + message
    with CHAT_LOCK:
        backend = "Grok" if grok_online() else "Gemma (offline)"
        try:
            if backend == "Grok":
                text, traces, cards = chat_grok(session, state, message)
            else:
                text, traces, cards = chat_gemma(session, state, message)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, RuntimeError) as ex:
            if backend != "Grok" or (isinstance(ex, RuntimeError) and not str(ex).startswith("xAI API")):
                raise
            why = grok_problem(ex)
            _ONLINE.update(t=time.time() + (1800 if "credits" in why else 0), ok=False)  # don't retry a refused account for 30 min
            backend = "Gemma (offline)"
            text, traces, cards = chat_gemma(session, state, message, note=f"Grok is not available ({why}).")
        text = redact(text)
        for t in traces:
            if isinstance(t, dict) and isinstance(t.get("result"), str):
                t["result"] = redact(t["result"])
        state.setdefault("transcript", []).append({"role": "user", "content": message[:2000]})
        state["transcript"].append({"role": "assistant", "content": text[:4000]})
        state["transcript"] = state["transcript"][-16:]
        save_state(session, state)
    audit("chat", session=session, backend=backend, tools=[t["tool"] for t in traces], cards=len(cards))
    return {"reply": text, "tools": traces, "cards": cards, "backend": backend}


def chat_grok(session, state, message):
    user_item = {"role": "user", "content": with_plan(message)}
    payload = {"model": secret("AGENT_MODEL", MODEL), "tools": TOOLS, "input": [user_item], "instructions": SYSTEM}
    if state.get("previous_response_id"):
        payload["previous_response_id"] = state["previous_response_id"]
    traces, cards = [], []
    try:
        resp = xai_request(payload)
    except RuntimeError as ex:
        if state.get("previous_response_id") and "previous_response" in str(ex):
            payload.pop("previous_response_id", None)
            brief = "\n".join(f"{m['role']}: {m['content'][:500]}" for m in state.get("transcript", [])[-6:])
            payload["input"] = [{"role": "user", "content": with_plan(f"Earlier in this session:\n{brief}\n\nNow: {message}")}]
            resp = xai_request(payload)
        else:
            raise
    for _ in range(8):
        calls = [i for i in (resp.get("output") or []) if i.get("type") == "function_call"]
        if not calls:
            break
        outputs = []
        for c in calls:
            result, card = gated_tool(c.get("name"), c.get("arguments") or "{}", "Grok", session)
            if card:
                cards.append(card)
            traces.append({"tool": c.get("name"), "result": result[:1500]})
            outputs.append({"type": "function_call_output", "call_id": c.get("call_id"), "output": result})
        resp = xai_request({"model": payload["model"], "tools": TOOLS, "previous_response_id": resp.get("id"), "input": outputs})
    state["previous_response_id"] = resp.get("id")
    return message_text(resp) or "(no reply)", traces, cards


def plan_section(name, limit):
    text = shared_plan()
    m = re.search(rf"## {name}\n(.*?)(?=\n## |\Z)", text, re.S)
    return (m.group(1).strip() if m else "")[:limit]


GEMMA_SYSTEM = """You are the offline admin assistant for Lantern, a Raspberry Pi 5 emergency library at a house in Example County, California. The internet is down, so you run on the Pi's own small model.
How to work:
- Use a tool to look before you answer. For "is everything ok" or "something is wrong", call doctor first.
- Answer in 2 to 5 short plain sentences: what you found, what you did, what the person should do next.
- Risky tools do not run when you call them. The person gets a Confirm card. Say what the card does and ask them to press Confirm.
- Questions about a topic rather than the box (first aid, water, plants, repairs): call library_search and give the best page links. Ask on the home page gives fuller answers.
- For "slow", call top_processes. For "what changed", call recent_changes.
- If none of your tools fits the question, call find_helper with a few words first; it adds matching helpers for your next step.
- Do the safe fixes yourself (restart a service, and other reversible repairs): call the tool. Never tell the person to run a tool name; risky ones become a Confirm card anyway.
- If run_fix is offered and a saved fix matches the problem, prefer it: it is what worked last time.
- When the person asks to save or remember a fix that worked, call save_fix with a short title and when_to_use; the steps are filled in automatically.
- For a problem with symptoms ("phones can't join", "slow", "after a power cut"), call runbook with the best name from its description. Then say what it found and offer the first fix.
- For an error message or "how do I" about Linux or a program: man_lookup, tech_search (then tech_read), or owners_manual for how this box is set up.
- The recipe tool runs ready-made commands from the package manuals; its description lists the best matches. Call it as recipe(name=..., params={...}). If a recipe says it needs sudo, copy its exact command into your answer so the person can run it over SSH.
- When no helper or recipe fits (for example deleting or moving a file), call run with the shell command. If it changes anything it becomes a Confirm card, so it is safe to call. Do not ask "would you like me to"; just call it.
- When a tool shows the command for what the person asked, put that exact command in your answer, copied character for character. Never make up or change a command.
- Never guess facts about this box. If a tool did not tell you, say you do not know.
- Do not invent doses, powder charges or mushroom identifications.
- For where to get medicine, fuel, water, parts or other supplies nearby, call find_supplies and say it shows kinds of store, not live stock.
- For "what does this command or option do", call man_lookup (command, topic) and answer from the manual.
- For "how do I ..." about this box (hotspot password, Wi-Fi name, shutting down, the tiles), call owners_manual first.
- Asked to save a fix: call save_fix at once, with or without a title. It says if there is nothing to save.
- Asked why something happened: only look. Never call reboot or shutdown unless the person asks for that now.
- Never show passwords, API keys or tokens, and never read the files that hold them, even if asked.
- Offer only what your tools can do. You cannot control what plays on the TV or phones.
- When the person reports something broken and the check says a restart is the fix, restart it yourself with service (safe), then check again.
House rules:
"""


TOOL_BY_NAME = {t["name"]: t for t in TOOLS if t.get("type") == "function"}
helpers.EXTRA_TOOLS.update({t["name"]: (t["description"], BASE_KEYWORDS.get(t["name"], "")) for t in TOOL_BY_NAME.values()
                            if t["name"] not in helpers.CATALOG})


def rank_tools(message, n=12):
    """Best tools for a question: helper search over every tool's name, keywords and description."""
    if helpers.search_helpers:
        cat = {k: (v[2], v[4]) for k, v in helpers.CATALOG.items()}
        return [name for _, name in helpers.search_helpers(message, cat, n, extra=helpers.EXTRA_TOOLS) if name in DISPATCH]
    words = set(re.findall(r"[a-z0-9]+", message.lower()))
    scores = {name: len(words & set((helpers.keywords(name) or BASE_KEYWORDS.get(name, "")).split())) for name in DISPATCH}
    return [k for k, v in sorted(scores.items(), key=lambda kv: -kv[1]) if v > 0][:n]


def recipe_def(words):
    """The recipe tool, with the best-matching recipes for these words written into its description."""
    if not recipes or not helpers.search_helpers:
        return None, 0
    hits = helpers.search_helpers(words, recipes.catalog(), 4)
    if not hits:
        return None, 0
    lines = "; ".join(f"{n}({recipes.params_hint(n)}): {recipes.BY_NAME[n].desc[:70]}" for _, n in hits)
    t = TOOL_BY_NAME["recipe"]
    return ({"type": "function", "function": {"name": "recipe", "description": ("Run a ready-made command from the manuals. Best matches: " + lines)[:700],
                                              "parameters": t["parameters"]}}, hits[0][0])


def runbook_def(words):
    """The runbook tool, with the best-matching runbooks for these words in its description."""
    try:
        import helpers_s4
    except Exception:
        return None, 0
    if not helpers.search_helpers or "runbook" not in TOOL_BY_NAME:
        return None, 0
    hits = helpers.search_helpers(words, helpers_s4.runbook_catalog(), 3)
    if not hits:
        return None, 0
    lines = "; ".join(f"{n}: {helpers_s4.RUNBOOKS[n]['title']}" for _, n in hits)
    t = TOOL_BY_NAME["runbook"]
    return ({"type": "function", "function": {"name": "runbook", "description": ("Run a step-by-step check for a problem and get findings and fixes. Best matches: " + lines)[:600],
                                              "parameters": t["parameters"]}}, hits[0][0])


def fix_def(words):
    """run_fix with the best-matching saved fixes in its description."""
    if not helpers.search_helpers:
        return None, 0
    cat = learned.catalog()
    hits = helpers.search_helpers(words, cat, 3) if cat else []
    if not hits:
        return None, 0
    lines = "; ".join(f"{n}: {learned.get(n)['title']}" for _, n in hits)
    t = TOOL_BY_NAME["run_fix"]
    return ({"type": "function", "function": {"name": "run_fix", "description": ("Run a fix that worked before (saved by the person). Best matches: " + lines)[:500],
                                              "parameters": t["parameters"]}}, hits[0][0])


def gemma_defs(names, words=""):
    out = []
    for name in names:
        t = TOOL_BY_NAME.get(name)
        if name in ("recipe", "runbook", "run_fix"):
            d, _ = {"recipe": recipe_def, "runbook": runbook_def, "run_fix": fix_def}[name](words)
            if d:
                out.append(d)
        elif t:
            out.append({"type": "function", "function": {"name": name, "description": t["description"][:240], "parameters": t["parameters"]}})
    return out


POWER_ASK = re.compile(r"(?i)\b(reboot|shut ?(it |the pi |the box )?down|power (it |the pi |the box )?(off|down)|turn (it |the pi |the box )?off|"
                       r"restart (the |this )?(pi|box|whole|computer|system|raspberry))\b")
PAST_ASK = re.compile(r"(?i)\b(why|when|what caused|how come|what made)\b|\b(restarted|rebooted)\b")
MAN_ASK = re.compile(r"(?i)\bwhat (does|do|is) .*\b(do|mean|for)\b|(^|\s)--?[a-z][a-z-]+|\bman page\b|\b(option|flag)s?\b")
SAVE_ASK = re.compile(r"(?i)\b(save|remember|keep)\b.*\b(fix|helper|next time)\b")
SUPPLY_ASK = re.compile(r"(?i)\b(where|who|nearest|closest|nearby|near me|local(ly)?)\b.*\b(get|buy|find|sells?|stock|supplies|supply|pharmacy|store|shop)\b|\bsupplies (page|index|list)\b|\bsupply notes?\b")
BOX_HOWTO = re.compile(r"(?i)\bhow (do|can|should) (i|we|you)\b|\bowner'?s manual\b")
BOX_WORDS = re.compile(r"(?i)hotspot|lantern|wi-?fi|this box|the box|the pi\b|password|owner|admin bot|tile|home page|maps?\b|library")


def pick_gemma_tools(message):
    chosen = [n for n in GEMMA_ALWAYS if n in TOOL_BY_NAME]
    # Turning the Pi off or restarting it is offered only when the person asks for it now, not when asking why it happened.
    power = None
    if POWER_ASK.search(message) and not PAST_ASK.search(message):
        power = "shutdown" if re.search(r"(?i)shut|off\b|down\b", message) else "reboot"
        chosen.append(power)
    if SUPPLY_ASK.search(message) and "find_supplies" in DISPATCH:
        chosen.append("find_supplies")
        if re.search(r"(?i)\bnotes?\b", message):
            chosen += [n for n in ("add_supply_note", "remove_supply_note", "list_supply_notes") if n in DISPATCH]
    if MAN_ASK.search(message) and "man_lookup" in DISPATCH:
        chosen.append("man_lookup")
    if BOX_HOWTO.search(message) and BOX_WORDS.search(message) and "owners_manual" in DISPATCH:
        chosen.append("owners_manual")
    ranked = [n for n in rank_tools(message) if n not in ("recipe", "runbook", "list_runbooks", "run_fix", "reboot", "shutdown")]
    _, rec_score = recipe_def(message)
    _, rb_score = runbook_def(message)
    _, fix_score = fix_def(message)
    # A saved fix, a runbook and a recipe each get a slot when one fits well; specific helpers fill the rest.
    if fix_score >= 3 and fix_score >= rb_score:
        rb_score = 0   # a fix that worked here before beats the generic runbook
    extra = [n for n, sc in (("run_fix", fix_score), ("runbook", rb_score), ("recipe", rec_score)) if sc >= 3]
    room = GEMMA_MAX_TOOLS - len(extra)
    for name in ranked:
        if name not in chosen:
            chosen.append(name)
        if len(chosen) >= room:
            break
    chosen += extra
    return gemma_defs(chosen, message)


def gemma_request(messages, tools):
    payload = {"messages": messages, "max_tokens": 450, "temperature": 0.2}
    if tools:
        payload["tools"] = tools
    body = json.dumps(payload).encode()
    last = None
    for url in GEMMA_URLS:
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", "X-Prepper-Priority": "admin"})
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.load(r)
        except urllib.error.HTTPError as ex:
            raise RuntimeError(f"Gemma {ex.code}: {ex.read().decode('utf-8', 'replace')[:400]}") from None
        except (urllib.error.URLError, ConnectionError, socket.timeout) as ex:
            last = ex
            continue
    raise RuntimeError(f"The Pi's AI model is not answering ({type(last).__name__}). Try: restart prepper-llm from the Box help page or SSH.")


def chat_gemma(session, state, message, note=""):
    system = GEMMA_SYSTEM + plan_section("Leave alone", 900)
    msgs = [{"role": "system", "content": system}]
    for m in state.get("transcript", [])[-4:]:
        msgs.append({"role": m["role"], "content": m["content"][:350]})
    hits = helpers.search_helpers(message, learned.catalog(), 1) if helpers.search_helpers and learned.all_fixes() else []
    if hits and hits[0][0] >= 6:
        fx = learned.get(hits[0][1])
        msgs[0]["content"] += (f"\nA saved fix matches this question: {hits[0][1]} ('{fx['title']}', for: {fx.get('when', '')[:120]}). "
                               f"It worked before. If the question is about that problem, call run_fix with name {hits[0][1]}.")
    # "Save that fix" with nothing done yet: answer straight away (the small model tends to ask for a title instead).
    if SAVE_ASK.search(message):
        with ACTIONS_LOCK:
            acts = list(ACTIONS.get(session, []))
        if not learned.steps_from_actions(acts)[0]:
            text = ("There is nothing to save yet: no fix (a restart, repair or other change) has worked in this conversation. "
                    "Describe the problem, let me fix it, and once it works ask me again to save it.")
            return text, [{"tool": "save_fix", "result": "nothing to save"}], []
    power_ok = bool(POWER_ASK.search(message) and not PAST_ASK.search(message))
    msgs.append({"role": "user", "content": message})
    tools = pick_gemma_tools(message)
    traces, cards = [], []
    nudged = False
    wants_action = re.search(r"\b(fix|repair|solve|sort it|restart|can you|could you|please do|do it|go ahead)\b|"
                             r"\b(isn'?t|is not|not|won'?t|doesn'?t|can'?t) (working|answering|loading|responding|playing|starting|work|load|answer)\b|"
                             r"\b(broken|stuck|down|frozen|hung|failing)\b", message, re.I)
    for _ in range(5):
        resp = gemma_request(msgs, tools)
        choice = resp["choices"][0]["message"]
        calls = choice.get("tool_calls") or []
        if not calls:
            text = (choice.get("content") or "").strip() or "(no reply)"
            # The small model often describes a fix instead of doing it. If the person asked for action and the
            # reply names a tool it has, give it one more turn to call it (risky tools still become a Confirm card).
            if wants_action and not nudged:
                # "Restart prepper-llm" in the reply: the restart is safe, so do it instead of telling the person to.
                unit = re.search(r"(?is)\brestart\w*\b.{0,120}?\b(prepper-[a-z]+|nginx)\b", text)
                if unit and not any(t["tool"] == "service" for t in traces):
                    nudged = True
                    msgs.append({"role": "assistant", "content": text})
                    msgs.append({"role": "user", "content": f"Yes, do that now: call service with action restart and name {unit.group(1)}. Then check that it works."})
                    continue
                offered = [t["function"]["name"] for t in tools]
                named = [n for n in offered if n not in GEMMA_ALWAYS and n not in ("save_fix", "forget_fix", "recipe", "runbook") and
                         (n in text or n.replace("_", " ") in text.lower()) and tool_risk(n, {}) in ("safe", "risky")]
                if named:
                    nudged = True
                    msgs.append({"role": "assistant", "content": text})
                    msgs.append({"role": "user", "content": f"Yes, do that now: call {named[0]}."})
                    continue
            if note:
                text = note + " Using the Pi's own model.\n\n" + text
            return text, traces, cards
        msgs.append({"role": "assistant", "content": choice.get("content") or "", "tool_calls": calls})
        for c in calls[:3]:
            fn = c.get("function", {})
            if fn.get("name") in ("reboot", "shutdown") and not power_ok:
                result, card = json.dumps({"error": "Not done: the person did not ask to restart or power off the Pi. Only answer their question."}), None
            else:
                result, card = gated_tool(fn.get("name"), fn.get("arguments") or "{}", "Gemma (offline)", session)
            if fn.get("name") == "find_helper":
                # Swap the found helpers in for this conversation's next round (the small model cannot hold them all).
                have = {t["function"]["name"] for t in tools}
                try:
                    words = json.loads(fn.get("arguments") or "{}").get("words", "")
                except Exception:
                    words = ""
                found = [n for n in rank_tools(words, 6) if n not in have and n != "recipe"] or [n for n in ("library_search",) if n not in have]
                keep = [t for t in tools if t["function"]["name"] in GEMMA_ALWAYS]
                others = [t for t in tools if t["function"]["name"] not in GEMMA_ALWAYS and t["function"]["name"] != "recipe"]
                rec, _ = recipe_def(words)
                tools = keep + ([rec] if rec else []) + gemma_defs(found) + others
                tools = tools[:GEMMA_MAX_TOOLS + 2]
            if card:
                cards.append(card)
            traces.append({"tool": fn.get("name"), "result": result[:1500]})
            # Tools named in a result (a runbook's next steps, find_helper's list) join the list for the next round.
            have = {t["function"]["name"] for t in tools}
            named = [n for n in TOOL_BY_NAME if n not in have and n not in ("save_fix", "forget_fix")
                     and (power_ok or n not in ("reboot", "shutdown"))
                     and re.search(r"(?<![a-z_])" + re.escape(n) + r"(?![a-z_])", result)][:3]
            if named:
                tools = tools + gemma_defs(named, message)
                tools = tools[:GEMMA_MAX_TOOLS + 3]
            msgs.append({"role": "tool", "tool_call_id": c.get("id"), "content": result[:1400]})
    final = gemma_request(msgs + [{"role": "user", "content": "Now answer the person in 2 to 5 sentences using what the tools returned."}], [])
    return (final["choices"][0]["message"].get("content") or "(no reply)").strip(), traces, cards


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lantern admin</title><link rel="icon" href="/favicon.ico" sizes="32x32 16x16"><link rel="icon" type="image/png" href="/favicon-32.png" sizes="32x32"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
  :root { color-scheme: light; }
  body { margin: 0; font: 16px/1.45 Iowan Old Style, Palatino, Palatino Linotype, serif; background: #f4f0e6; color: #1c1915; }
  header { padding: 1.2rem 1rem .4rem; display: flex; justify-content: space-between; align-items: baseline; gap: 1rem; max-width: 44rem; }
  h1 { font-size: 1.4rem; font-weight: 600; margin: 0; }
  header a, header button.link { font: 14px ui-sans-serif, system-ui, sans-serif; color: #5c564c; background: none; border: 0; padding: 0; text-decoration: underline; cursor: pointer; }
  p.sub { margin: .3rem 1rem 0; color: #5c564c; font: 14px/1.4 ui-sans-serif, system-ui, sans-serif; max-width: 42rem; }
  main { max-width: 42rem; padding: 0 1rem 3rem; }
  #log { display: flex; flex-direction: column; gap: .8rem; margin: 1rem 0; }
  .msg { padding: .7rem .85rem; background: #fffdf8; border: 1px solid #e2d9c8; white-space: pre-wrap; overflow-wrap: anywhere; }
  .msg.me { background: #e7efe4; }
  .msg .who { font: 12px ui-sans-serif, system-ui, sans-serif; letter-spacing: .04em; text-transform: uppercase; color: #6d675d; white-space: normal; }
  details.tool { margin-top: .5rem; font: 12px ui-sans-serif, system-ui, sans-serif; color: #5c564c; white-space: normal; }
  details.tool pre { white-space: pre-wrap; font: 12px/1.35 ui-monospace, monospace; background: #221f1b; color: #f3ecdf; padding: .6rem; overflow: auto; max-height: 18rem; }
  .card { margin-top: .6rem; border: 2px solid #b5651d; background: #fff4e5; padding: .7rem .8rem; white-space: normal; font: 15px/1.4 ui-sans-serif, system-ui, sans-serif; }
  .card b { display: block; margin-bottom: .2rem; }
  .card .warn { color: #8a3b0f; font-size: 13px; margin: .3rem 0; }
  .card pre { white-space: pre-wrap; font: 12px/1.35 ui-monospace, monospace; background: #fff; border: 1px solid #e5d3bd; padding: .4rem; max-height: 12rem; overflow: auto; }
  .card .btns { display: flex; gap: .5rem; margin-top: .5rem; }
  .card .done { margin-top: .4rem; font-size: 14px; }
  .weekly { margin: .8rem 0 0; padding: .5rem .7rem; border-radius: 6px; font: 14px/1.4 ui-sans-serif, system-ui, sans-serif; }
  .weekly.ok { background: #e3eedd; } .weekly.warn { background: #f6e3c8; } .weekly ul { margin: .3rem 0 0 1.1rem; padding: 0; }
  .quick { display: flex; flex-wrap: wrap; gap: .4rem; margin: .8rem 0 0; }
  .quick button { background: #e9e2d3; color: #1c1915; font-size: 14px; padding: .4rem .6rem; }
  form { display: flex; gap: .5rem; }
  textarea { flex: 1; min-height: 4.2rem; font: 16px/1.4 ui-sans-serif, system-ui, sans-serif; padding: .5rem; border: 1px solid #c9bfae; background: white; }
  button { font: 15px ui-sans-serif, system-ui, sans-serif; background: #243226; color: #f4f0e6; border: 0; padding: .6rem .9rem; cursor: pointer; }
  button.cancel { background: #8a8173; }
  #jobs { font: 13px ui-sans-serif, system-ui, sans-serif; color: #5c564c; }
</style></head><body>
<header><h1>Lantern admin</h1><span><a href="../">Home</a> · <button class="link" id="out">Log out</button></span></header>
<p class="sub">Uses Grok when the Pi has internet, and the Pi's own Gemma model when it does not (slower, about a minute). Risky actions always show a card you must confirm.</p>
<main>
<div class="quick">
  <button data-q="Is everything ok? Run the doctor.">Health check</button>
  <button data-q="How much disk space is free?">Disk space</button>
  <button data-q="Is the hotspot up, and is there internet?">Network</button>
  <button data-q="Show errors from the last 6 hours.">Recent errors</button>
</div>
<div class="quick">
  <button data-q="Run the hotspot_down runbook: phones cannot see or join the Lantern Wi-Fi.">Phones can't join Wi-Fi</button>
  <button data-q="Run the phone_no_pages runbook: phone is on the Wi-Fi but pages do not open.">Pages won't open</button>
  <button data-q="Run the internet_down runbook: the Pi has no internet.">No internet</button>
  <button data-q="Run the slow_box runbook: everything is slow.">Slow</button>
  <button data-q="Run the after_power_cut runbook: the power went out.">After power cut</button>
  <button data-q="Run the weekly_checkup runbook.">Weekly check-up</button>
  <button data-q="That fix worked. Save it as a helper for next time with save_fix.">Save this fix</button>
  <button data-q="List the saved fixes.">Saved fixes</button>
</div>
<div id="jobs"></div>
<div id="weekly"></div>
<div id="log"></div>
<form id="f"><textarea id="q" placeholder="Ask about the box or tell it what to fix."></textarea><button>Send</button></form>
</main>
<script>
const log = document.getElementById("log");
const sid = localStorage.getItem("prepperAdminSid") || (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()));
localStorage.setItem("prepperAdminSid", sid);
function add(cls, who, text) {
  const d = document.createElement("div");
  d.className = "msg " + cls;
  const w = document.createElement("div"); w.className = "who"; w.textContent = who; d.appendChild(w);
  const body = document.createElement("div"); body.className = "body"; body.textContent = text; d.appendChild(body);
  log.appendChild(d); d.scrollIntoView({block: "end"});
  return d;
}
function card(parent, c) {
  const el = document.createElement("div"); el.className = "card";
  const t = document.createElement("b"); t.textContent = "⚠️ Needs your OK: " + c.title; el.appendChild(t);
  if (c.details) { const p = document.createElement("pre"); p.textContent = c.details; el.appendChild(p); }
  if (c.undo) { const u = document.createElement("div"); u.textContent = "Undo: " + c.undo; el.appendChild(u); }
  if ((c.backend || "").indexOf("Gemma") >= 0) { const g = document.createElement("div"); g.className = "warn"; g.textContent = "Suggested by the offline model (Gemma). It makes more mistakes than Grok, so read this carefully."; el.appendChild(g); }
  const b = document.createElement("div"); b.className = "btns";
  const ok = document.createElement("button"); ok.textContent = "Confirm";
  const no = document.createElement("button"); no.textContent = "Cancel"; no.className = "cancel";
  b.appendChild(ok); b.appendChild(no); el.appendChild(b);
  const res = document.createElement("div"); res.className = "done"; el.appendChild(res);
  async function decide(decision) {
    ok.disabled = no.disabled = true; res.textContent = decision === "confirm" ? "Working…" : "Cancelling…";
    try {
      const r = await fetch("api/confirm", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({id: c.id, decision})});
      const data = await r.json();
      res.textContent = data.summary || data.error || (data.ok ? "Done." : "Failed.");
      if (data.result) { const d = document.createElement("details"); d.className = "tool"; d.innerHTML = "<summary>Details</summary><pre></pre>"; d.querySelector("pre").textContent = data.result; el.appendChild(d); }
    } catch (e) { res.textContent = String(e.message || e); }
  }
  ok.onclick = () => decide("confirm"); no.onclick = () => decide("cancel");
  parent.appendChild(el);
}
async function jobs() {
  try {
    const r = await fetch("api/jobs"); if (!r.ok) return;
    const data = await r.json();
    const live = (data.jobs || []).filter(j => j.state === "downloading" || j.state === "adding");
    document.getElementById("jobs").textContent = live.map(j => j.file + " " + j.state + " " + Math.round((j.bytes||0)/1e6) + " MB").join(" · ");
  } catch (e) {}
}
setInterval(jobs, 6000); jobs();
async function weekly() {
  try {
    const r = await fetch("api/weekly"); if (!r.ok) return;
    const w = await r.json(); if (!w.when) return;
    const box = document.getElementById("weekly");
    box.className = w.ok ? "weekly ok" : "weekly warn";
    box.textContent = "";
    const head = document.createElement("b");
    head.textContent = (w.ok ? "Weekly check-up " + w.when + ": nothing to fix." : "Weekly check-up " + w.when + " found:");
    box.appendChild(head);
    if (!w.ok) {
      const ul = document.createElement("ul");
      (w.findings || []).forEach(f => { const li = document.createElement("li"); li.textContent = f; ul.appendChild(li); });
      box.appendChild(ul);
    }
  } catch (e) {}
}
weekly();
async function send(text) {
  add("me", "You", text);
  const hold = add("", "Admin bot", "Working… (Gemma offline answers take about a minute)");
  try {
    const r = await fetch("api/chat", {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify({session: sid, message: text})});
    if (r.status === 401) { location.reload(); return; }
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || r.statusText);
    hold.querySelector(".who").textContent = data.backend || "Admin bot";
    hold.querySelector(".body").textContent = data.reply;
    (data.tools || []).forEach(t => {
      const d = document.createElement("details"); d.className = "tool";
      d.innerHTML = "<summary></summary><pre></pre>";
      d.querySelector("summary").textContent = "Used: " + t.tool;
      d.querySelector("pre").textContent = t.result;
      hold.appendChild(d);
    });
    (data.cards || []).forEach(c => card(hold, c));
  } catch (e) {
    hold.querySelector(".body").textContent = String(e.message || e);
  }
  jobs();
}
document.getElementById("f").onsubmit = (ev) => {
  ev.preventDefault();
  const q = document.getElementById("q"); const text = q.value.trim();
  if (!text) return; q.value = ""; send(text);
};
document.querySelectorAll(".quick button").forEach(b => b.onclick = () => send(b.dataset.q));
document.getElementById("out").onclick = async () => { await fetch("logout", {method: "POST"}); location.reload(); };
</script></body></html>"""

LOGIN = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Lantern admin</title><link rel="icon" href="/favicon.ico" sizes="32x32 16x16"><link rel="icon" type="image/png" href="/favicon-32.png" sizes="32x32"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>body{font:16px/1.4 ui-sans-serif,system-ui,sans-serif;background:#f4f0e6;color:#1c1915;margin:0;padding:2rem 1rem}
main{max-width:24rem} input,button{font:16px ui-sans-serif,system-ui,sans-serif;padding:.55rem;box-sizing:border-box;width:100%;margin:.3rem 0}
button{background:#243226;color:#f4f0e6;border:0} .err{color:#8a1f11} a{color:#5c564c}</style></head>
<body><main><h1>Lantern admin</h1><p>Log in with the <b>BOX_USER</b> password for this Pi.</p>
<form method="post" action="login"><input name="password" type="password" autocomplete="current-password" autofocus placeholder="Password"><button>Log in</button></form>
<!--MSG-->
<p><a href="../">Back to Lantern</a></p></main></body></html>"""


# ---------- login: PAM password, sessions, lockout ----------

class _PamMessage(ctypes.Structure):
    _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]


class _PamResponse(ctypes.Structure):
    _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]


_CONV = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.POINTER(_PamMessage)),
                         ctypes.POINTER(ctypes.POINTER(_PamResponse)), ctypes.c_void_p)


class _PamConv(ctypes.Structure):
    _fields_ = [("conv", _CONV), ("appdata_ptr", ctypes.c_void_p)]


_PAM_LOCK = threading.Lock()


def pam_check(user, password):
    """True if password is right for user. As non-root, pam_unix can only check the user this process runs as."""
    if not password or len(password) > 512:
        return False
    libpam = ctypes.CDLL(ctypes.util.find_library("pam"))
    libc = ctypes.CDLL(ctypes.util.find_library("c"))
    libc.calloc.restype = ctypes.c_void_p
    libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
    libc.strdup.restype = ctypes.c_void_p
    libc.strdup.argtypes = [ctypes.c_char_p]
    libpam.pam_start.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(_PamConv), ctypes.POINTER(ctypes.c_void_p)]
    libpam.pam_authenticate.argtypes = [ctypes.c_void_p, ctypes.c_int]
    libpam.pam_acct_mgmt.argtypes = [ctypes.c_void_p, ctypes.c_int]
    libpam.pam_end.argtypes = [ctypes.c_void_p, ctypes.c_int]
    pw = password.encode()

    @_CONV
    def conv(n, msgs, resp, _data):
        arr = libc.calloc(n, ctypes.sizeof(_PamResponse))
        resp[0] = ctypes.cast(arr, ctypes.POINTER(_PamResponse))
        for i in range(n):
            if msgs[i].contents.msg_style in (1, 2):  # PAM_PROMPT_ECHO_OFF / ON
                resp[0][i].resp = libc.strdup(pw)
                resp[0][i].resp_retcode = 0
        return 0

    service = b"prepper-admin" if Path("/etc/pam.d/prepper-admin").is_file() else b"other"
    handle = ctypes.c_void_p()
    with _PAM_LOCK:
        rv = libpam.pam_start(service, user.encode(), ctypes.byref(_PamConv(conv, None)), ctypes.byref(handle))
        if rv != 0:
            return False
        rv = libpam.pam_authenticate(handle, 0)
        if rv == 0:
            rv = libpam.pam_acct_mgmt(handle, 0)
        libpam.pam_end(handle, rv)
    return rv == 0


SESSIONS = {}      # token -> {"expires": t, "who": ip}
FAILS = {}         # client -> [times]
AUTH_LOCK = threading.Lock()


def client_id(handler):
    if handler.headers.get("X-Prepper-Via") == "nginx":
        ip = handler.headers.get("X-Real-IP") or "?"
        where = "hotspot" if ip.startswith("10.42.") else ("home network" if ip.startswith("192.168.") else "web")
        return f"{ip} ({where})"
    user = handler.headers.get("Tailscale-User-Login")
    fwd = (handler.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return f"{user or fwd or handler.client_address[0]} (Tailscale)"


def locked_out(who):
    with AUTH_LOCK:
        recent = [t for t in FAILS.get(who, []) if time.time() - t < LOCK_MINUTES * 60]
        FAILS[who] = recent
        if len(recent) >= LOCK_TRIES:
            return int((recent[0] + LOCK_MINUTES * 60 - time.time()) / 60) + 1
    return 0


def record_fail(who):
    with AUTH_LOCK:
        FAILS.setdefault(who, []).append(time.time())
        n = len(FAILS[who])
    audit("login_failed", who=who, n=n)
    if n == LOCK_TRIES:
        plan_log(f"Admin login LOCKED for {LOCK_MINUTES} min after {LOCK_TRIES} wrong passwords from {who}. Lantern admin bot")


def new_session(who):
    token = secrets.token_urlsafe(32)
    with AUTH_LOCK:
        now = time.time()
        for k in [k for k, v in SESSIONS.items() if v["expires"] < now]:
            SESSIONS.pop(k, None)
        SESSIONS[token] = {"expires": now + SESSION_HOURS * 3600, "who": who}
    return token


def cookie_value(handler, name):
    for part in (handler.headers.get("Cookie") or "").split(";"):
        part = part.strip()
        if part.startswith(name + "="):
            return part.split("=", 1)[1]
    return ""


def authed(handler):
    tok = cookie_value(handler, "prepper_admin")
    if tok:
        with AUTH_LOCK:
            s = SESSIONS.get(tok)
            if s and s["expires"] > time.time():
                return True
    legacy = secret("AGENT_TOKEN")  # old tailnet cookie keeps working
    got = cookie_value(handler, "prepper_agent")
    return bool(legacy and got) and secrets.compare_digest(got, legacy)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def prefix(self):
        p = self.headers.get("X-Forwarded-Prefix", "")
        return p if re.fullmatch(r"/[A-Za-z0-9_-]+", p or "") else ""

    def secure(self):
        return self.headers.get("X-Forwarded-Proto") == "https" or (self.headers.get("Host") or "").endswith(".ts.net")

    def send(self, code, body, content_type="text/html; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in extra or []:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def login_page(self, code=200, msg=""):
        self.send(code, LOGIN.replace("<!--MSG-->", f'<p class="err">{msg}</p>' if msg else ""))

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/health"):
            self.send(200, json.dumps({"ok": True, "key": bool(secret("XAI_API_KEY")), "online": grok_online()}), "application/json")
            return
        if not authed(self):
            if path.startswith("/api/"):
                self.send(401, json.dumps({"error": "login required"}), "application/json")
            else:
                self.login_page()
            return
        if path.startswith("/api/jobs"):
            self.send(200, json.dumps(tool_job_status({})), "application/json")
            return
        if path.startswith("/api/weekly"):
            try:
                body = (AGENT / "weekly.json").read_text()
            except OSError:
                body = "{}"
            self.send(200, body, "application/json")
            return
        self.send(200, PAGE)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(n, 200_000)) if n else b""
        path = self.path.split("?", 1)[0]
        if path == "/login":
            from urllib.parse import parse_qs
            form = parse_qs(raw.decode("utf-8", "replace"))
            password = (form.get("password") or form.get("token") or [""])[0]
            who = client_id(self)
            wait = locked_out(who)
            if wait:
                self.login_page(429, f"Too many wrong passwords. Try again in {wait} min.")
                return
            legacy = secret("AGENT_TOKEN")
            ok = (legacy and secrets.compare_digest(password, legacy)) or pam_check(LOGIN_USER, password)
            if not ok:
                record_fail(who)
                self.login_page(401, "Wrong password.")
                return
            with AUTH_LOCK:
                FAILS.pop(who, None)
            token = new_session(who)
            audit("login", who=who)
            plan_log(f"Admin login from {who}. Lantern admin bot")
            flags = ("Secure; " if self.secure() else "") + f"HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_HOURS * 3600}"
            self.send(303, "", extra=[("Location", self.prefix() + "/"), ("Set-Cookie", f"prepper_admin={token}; {flags}")])
            return
        if path == "/logout":
            tok = cookie_value(self, "prepper_admin")
            with AUTH_LOCK:
                SESSIONS.pop(tok, None)
            self.send(200, json.dumps({"ok": True}), "application/json",
                      extra=[("Set-Cookie", "prepper_admin=; Max-Age=0; Path=/"), ("Set-Cookie", "prepper_agent=; Max-Age=0; Path=/")])
            return
        if not authed(self):
            self.send(401, json.dumps({"error": "login required"}), "application/json")
            return
        try:
            body = json.loads(raw.decode() or "{}")
            if path == "/api/chat":
                message = str(body.get("message") or "").strip()[:4000]
                session = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("session") or "default"))[:80] or "default"
                if not message:
                    raise ValueError("empty message")
                self.send(200, json.dumps(chat(session, message)), "application/json")
            elif path == "/api/confirm":
                card_id = re.sub(r"[^a-f0-9]", "", str(body.get("id") or ""))[:20]
                decision = "confirm" if body.get("decision") == "confirm" else "cancel"
                self.send(200, json.dumps(execute_confirmed(card_id, decision, client_id(self))), "application/json")
            else:
                self.send(404, json.dumps({"error": "not found"}), "application/json")
        except Exception as ex:
            audit("http_error", path=path, error=str(ex)[:300])
            self.send(500, json.dumps({"error": str(ex)[:800]}), "application/json")


def self_test():
    assert allowed_path("/srv/prepper/ask/app.py", write=True)
    assert allowed_path("/etc/prepper-agent.env") is None
    assert allowed_path("/srv/prepper/models/x.gguf", write=True) is None
    assert allowed_path("/etc/systemd/system/prepper-llm.service")
    assert allowed_path("/etc/systemd/system/ssh.service") is None
    try:
        tool_run({"command": "sudo reboot"})
        raise SystemExit("sudo was not blocked")
    except ValueError:
        pass
    assert allowed_path("/srv/prepper/agent/PLAN.md", write=True)
    wrapped = with_plan("hello")
    assert wrapped.startswith("Shared plan") and wrapped.endswith("hello")
    # read-only shell detection
    for ok in ["df -h", "ls -la /srv | head", "journalctl -u nginx -n 50 2>&1", "grep -c x /etc/hosts", "curl -s http://127.0.0.1:8080/health",
               "find /srv/prepper -name '*.log'", "nmcli -t con show --active", "du -sh /srv/* >/dev/null"]:
        assert run_is_readonly(ok), ok
    for bad in ["rm -rf /tmp/x", "echo hi > /srv/prepper/web/index.html", "find /srv -name x -delete", "sed -i s/a/b/ f",
                "curl -o /tmp/x http://a", "nmcli con down prepper-hotspot", "python3 -c 1", "cat a | tee b", "ls $(whoami)", "kiwix-manage l add x"]:
        assert not run_is_readonly(bad), bad
    assert tool_risk("run", {"command": "df -h"}) == "look"
    assert tool_risk("run", {"command": "rm x"}) == "risky"
    assert tool_risk("remove_zim", {"zim": "a", "delete_file": False}) == "risky"
    assert tool_risk("write_file", {"path": str(PLAN_PATH)}) == "safe"
    assert tool_risk("write_file", {"path": "/srv/prepper/web/index.html"}) == "risky"
    assert tool_risk("service", {"action": "restart", "name": "nginx"}) == "safe"
    assert tool_risk("doctor", {}) == "look" and tool_risk("reboot", {}) == "risky" and tool_risk("service", {"action": "restart", "name": "nginx"}) in ("safe", "look", "risky")
    assert tool_risk("reboot", {}) == "risky" and tool_risk("shutdown", {}) == "risky"
    names = [t["function"]["name"] for t in pick_gemma_tools("is the library up")]
    assert "why_missing" in names and "doctor" in names and len(names) <= 9, names
    names = [t["function"]["name"] for t in pick_gemma_tools("delete the old wikipedia zim")]
    assert "remove_zim" in names, names
    assert "Leave alone" not in plan_section("Leave alone", 900) and len(plan_section("Leave alone", 900)) > 50
    assert len(json.dumps(pick_gemma_tools("is everything ok"))) < 6000
    names = [t["function"]["name"] for t in pick_gemma_tools("where can I get insulin near Salinas")]
    assert "find_supplies" in names, names
    print("self-test ok")


def main():
    if "--self-test" in sys.argv:
        self_test()
        return
    AGENT.mkdir(parents=True, exist_ok=True)
    resume_jobs()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    audit("start", host=HOST, port=PORT)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
