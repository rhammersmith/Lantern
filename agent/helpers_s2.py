"""Lantern admin helpers, stage 2: core helpers for every service, plus helper search.

Loaded by helpers.py (register()). Same rules: look = read only, safe = small reversible fix,
risky = Confirm card first. Everything runs as BOX_USER; nothing here needs sudo.
"""
import json
import os
import re
import shutil
import socket
import sqlite3
import struct
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import helpers as H

try:
    import recipes as RC
except Exception:  # recipes are optional; helpers keep working without them
    RC = None

sh, http_code, http_json, human, GB = H.sh, H.http_code, H.http_json, H.human, H.GB
IW = "/usr/sbin/iw"
LIBRARY_XML = Path("/srv/prepper/library.xml")
ZIM_DIR = Path("/srv/prepper/zim")
MODELS = Path("/srv/prepper/models")
BACKUPS = Path("/srv/prepper/agent/backups")
WATCHDOG_LOG = Path("/srv/prepper/logs/wifi-watchdog.log")
NFT_FILE = Path("/etc/nftables.d-prepper.nft")
NGINX_SITE = Path("/etc/nginx/sites-available/lantern")


def _svc(args):
    s = (args.get("service") or "").strip()
    s = SERVICE_ALIASES.get(s.lower(), s)
    return s if s in H.KEY_UNITS else None


SERVICE_ALIASES = {
    "web": "nginx", "website": "nginx", "home": "nginx", "ask": "prepper-web", "translate": "prepper-web",
    "library": "prepper-kiwix", "kiwix": "prepper-kiwix", "wiki": "prepper-kiwix", "ai": "prepper-llm",
    "gemma": "prepper-llm", "model": "prepper-llm", "llm": "prepper-llm", "queue": "prepper-llmgate", "gate": "prepper-llmgate",
    "routing": "prepper-routing", "routes": "prepper-routing", "map": "prepper-routing", "graphhopper": "prepper-routing",
    "wifi": "prepper-wifi", "hotspot": "prepper-wifi", "firewall": "prepper-firewall", "admin": "prepper-agent",
    "bot": "prepper-agent", "tailscale": "tailscaled", "remote": "tailscaled", "maps": "prepper-routing", "directions": "prepper-routing",
}


# ================= system =================

def all_services(args=None):
    rows, bad = [], []
    for u in H.KEY_UNITS:
        _, out = sh(["systemctl", "show", u, "-p", "ActiveState,SubState,NRestarts,ActiveEnterTimestamp,MemoryCurrent"], 10)
        p = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
        mem = p.get("MemoryCurrent", "")
        mem = human(int(mem)) if mem.isdigit() else "-"
        state = p.get("ActiveState", "?")
        if state not in ("active",) and not (u == "prepper-firewall" and p.get("SubState") == "exited"):
            bad.append(u)
        rows.append(f"{u} ({H.PLAIN.get(u, '')}): {state}/{p.get('SubState')}, restarts {p.get('NRestarts', '?')}, mem {mem}, since {p.get('ActiveEnterTimestamp', '')[4:20]}")
    return {"summary": "All services running." if not bad else "Not running: " + ", ".join(bad), "services": rows}


def service_status(args):
    u = _svc(args)
    if not u:
        return {"summary": "Name a service: " + ", ".join(H.KEY_UNITS)}
    _, st = sh(["systemctl", "status", u, "--no-pager", "-n", "0"], 15)
    _, logs = sh(["journalctl", "-u", u, "-n", "25", "--no-pager", "-q", "-o", "short"], 20)
    act = [l.strip() for l in st.splitlines() if l.strip().startswith("Active:")]
    first = act[0] if act else st[:200]
    return {"summary": f"{H.PLAIN.get(u, u)} ({u}): {first}", "status": st.splitlines()[:12],
            "last_log_lines": [l[16:300] for l in logs.splitlines()[-20:]]}


def service_logs(args):
    u = _svc(args)
    if not u:
        return {"summary": "Name a service: " + ", ".join(H.KEY_UNITS)}
    n = max(10, min(int(args.get("lines") or 40), 150))
    grep = (args.get("contains") or "").strip()
    cmd = ["journalctl", "-u", u, "-n", str(n if not grep else 2000), "--no-pager", "-q", "-o", "short"]
    _, out = sh(cmd, 30)
    lines = out.splitlines()
    if grep:
        lines = [l for l in lines if grep.lower() in l.lower()][-n:]
    return {"summary": f"{len(lines)} log lines for {u}" + (f" containing '{grep}'" if grep else "") + ".",
            "lines": [l[16:300] for l in lines]}


def top_processes(args=None):
    _, out = sh(["ps", "-eo", "pid,user,pcpu,pmem,rss,etime,comm", "--sort=-pcpu"], 10)
    lines = out.splitlines()
    cpu = lines[:9]
    _, out2 = sh(["ps", "-eo", "pid,user,pcpu,pmem,rss,comm", "--sort=-rss"], 10)
    mem = out2.splitlines()[1:7]
    busiest = lines[1].split() if len(lines) > 1 else []
    return {"summary": (f"Busiest now: {busiest[-1]} at {busiest[2]}% CPU." if busiest else "No processes?"),
            "by_cpu": cpu, "by_memory": mem}


def memory_report(args=None):
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0]) * 1024
    swaps = Path("/proc/swaps").read_text().splitlines()[1:]
    sw = []
    for s in swaps:
        f = s.split()
        sw.append(f"{f[0]}: {int(f[3]) * 1024 / GB:.1f} of {int(f[2]) * 1024 / GB:.1f} GB used (priority {f[4]})")
    _, top = sh(["ps", "-eo", "rss,comm", "--sort=-rss"], 10)
    hogs = [f"{l.split()[1]} {int(l.split()[0]) / 1048576:.1f} GB" for l in top.splitlines()[1:6] if len(l.split()) >= 2]
    avail = mem["MemAvailable"]
    advice = ""
    if avail < 700 * 1024 ** 2:
        advice = " Memory is tight. The AI model (llama-server) and routing (java) are the biggest users. Restarting one frees memory for a while."
    return {"summary": f"{human(avail)} of {human(mem['MemTotal'])} memory available. Swap: " + "; ".join(sw) + "." + advice,
            "biggest": hogs}


def fan_and_temp(args=None):
    _, s = sh(["sensors"], 10)
    rpm = re.search(r"fan1:\s+(\d+) RPM", s)
    pwm = re.search(r"pwm1:\s+(\d+)%", s)
    temps = re.findall(r"temp1:\s+\+([\d.]+)", s)
    cpu = float(temps[0]) if temps else None
    note = ""
    if rpm and int(rpm.group(1)) == 0 and cpu and cpu > 70:
        note = " The fan is NOT spinning while the CPU is hot. Check the fan cable."
    elif rpm and int(rpm.group(1)) == 0:
        note = " Fan is off; normal when the CPU is cool (it starts around 50 to 60 °C)."
    return {"summary": f"CPU {cpu} °C, other chip {temps[1] if len(temps) > 1 else '?'} °C, fan {rpm.group(1) if rpm else '?'} RPM ({pwm.group(1) if pwm else '?'}% power).{note}"}


def power_check(args=None):
    _, v = sh(["vcgencmd", "pmic_read_adc", "EXT5V_V"], 10)
    m = re.search(r"=([\d.]+)V", v)
    volts = float(m.group(1)) if m else None
    _, th = sh(["vcgencmd", "get_throttled"])
    val = int(th.split("=")[-1], 16) if "=" in th else 0
    flags = [msg for bit, msg in H.THROTTLE_BITS.items() if val & (1 << bit)]
    _, cur = sh(["vcgencmd", "get_config", "usb_max_current_enable"], 10)
    problems = []
    if volts and volts < 4.8:
        problems.append(f"Supply voltage low ({volts:.2f} V). Use the 5 V 5 A supply or a shorter, thicker cable.")
    if flags:
        problems.append("Since boot: " + ", ".join(flags) + ".")
    return {"summary": (f"Supply {volts:.2f} V. " if volts else "") + ("Power OK, no throttling since boot." if not problems else " ".join(problems)),
            "usb_current_setting": cur}


def time_check(args=None):
    _, out = sh(["timedatectl"], 10)
    synced = "synchronized: yes" in out
    return {"summary": f"Clock is {time.strftime('%a %d %b %Y %I:%M %p %Z')}, " + ("synced to internet time." if synced else
            "NOT synced (normal with no internet; the Pi has no clock battery unless one is fitted, so time may drift after power loss)."),
            "details": out.splitlines()}


def boot_history(args=None):
    _, out = sh(["journalctl", "--list-boots", "--no-pager"], 20)
    boots = out.splitlines()[-6:]
    up = float(Path("/proc/uptime").read_text().split()[0])
    _, prev = sh(["journalctl", "-b", "-1", "-n", "6", "--no-pager", "-q", "-o", "short"], 20)
    clean = any(w in prev for w in ("Reached target", "Shutting down", "systemd-shutdown", "Journal stopped", "Stopped target", "Power key"))
    return {"summary": f"Up {up / 3600:.1f} h. {len(out.splitlines())} boots on record. Last shutdown looks " +
            ("clean." if clean else "sudden (power cut or crash): no shutdown messages at the end of the previous boot."),
            "boots": boots, "end_of_previous_boot": [l[16:200] for l in prev.splitlines()]}


def kernel_messages(args=None):
    _, out = sh(["journalctl", "-k", "-p", "warning", "--since", "-24h", "--no-pager", "-q", "-o", "short"], 20)
    lines = [l[16:260] for l in out.splitlines() if "debugfs is deprecated" not in l]
    io = [l for l in lines if re.search(r"I/O error|EXT4-fs error|reset|xhci|usb .* disconnect|under-voltage|brcmf", l, re.I)]
    return {"summary": f"{len(lines)} kernel warnings in 24 h" + (f", {len(io)} about disks, USB, power or Wi-Fi." if io else ", none about disks, USB, power or Wi-Fi."),
            "important": io[-10:], "recent": lines[-10:]}


def ssd_smart(args=None):
    """SSD health from its own SMART counters (read-only, through the root helper)."""
    code, out = sh(["sudo", "-n", "/usr/local/sbin/prepper-agent-root", "smart"], 60)
    if "unknown command" in out or "password is required" in out:
        return {"summary": "SSD health readings are not set up yet (needs smartmontools and the 'smart' root command: run sudo bash /srv/prepper/agent/improve/root-setup.sh)."}
    if re.search(r"Unknown USB bridge|Please specify device type|Unsupported|not supported|SMART support is:\s+Unavailable", out, re.I) and not re.search(r"overall-health", out, re.I):
        return {"summary": "The SSD's USB enclosure does not pass health (SMART) readings through, so they can't be read. storage_check still watches for disk errors."}
    pick = {}
    for label, rx in (("overall", r"overall-health self-assessment test result:\s*(\S+)"), ("model", r"(?:Device Model|Model Number):\s*(.+)"),
                      ("used", r"Percentage Used:\s*(\d+)%"), ("spare", r"Available Spare:\s*(\d+)%"), ("media_errors", r"Media and Data Integrity Errors:\s*(\d+)"),
                      ("hours", r"Power On Hours:\s*([\d,]+)"), ("temp", r"Temperature:\s*(\d+) Celsius"), ("unsafe", r"Unsafe Shutdowns:\s*([\d,]+)"),
                      ("realloc", r"Reallocated_Sector_Ct.*?(\d+)\s*$"), ("pending", r"Current_Pending_Sector.*?(\d+)\s*$"),
                      ("wear", r"(?:Wear_Leveling_Count|Percent_Lifetime_Remain|Media_Wearout_Indicator)\s+\S+\s+(\d+)"), ("ata_hours", r"Power_On_Hours.*?(\d+)\s*$"),
                      ("ata_temp", r"Temperature_Celsius.*?(\d+)(?:\s*\(.*\))?\s*$")):
        m = re.search(rx, out, re.I | re.M)
        if m:
            pick[label] = m.group(1).strip()
    if "overall" not in pick:
        return {"summary": "Could not read SSD health; raw output in 'raw'.", "raw": out[-1200:]}
    bad = []
    if pick["overall"].upper() != "PASSED":
        bad.append(f"the SSD reports its own health as {pick['overall']}")
    if int(pick.get("used", 0)) >= 80:
        bad.append(f"{pick['used']}% of its rated life is used")
    if int(pick.get("media_errors", 0)) > 0:
        bad.append(f"{pick['media_errors']} media errors")
    if int(pick.get("realloc", 0)) > 0 or int(pick.get("pending", 0)) > 0:
        bad.append("bad sectors were remapped or are pending")
    m = re.search(r"Reported_Uncorrect.*?(\d+)\s*$", out, re.M)
    if m and int(m.group(1)) > 0:
        bad.append(f"{m.group(1)} uncorrectable read errors")
    mx = re.search(r"Temperature_Celsius.*\(Min/Max \d+/(\d+)\)", out)
    names = {"model": "model {}", "used": "{}% of rated life used", "spare": "{}% spare left", "media_errors": "{} media errors",
             "hours": "{} hours powered on", "ata_hours": "{} hours powered on", "temp": "{} °C", "ata_temp": "{} °C now",
             "unsafe": "{} unsafe shutdowns", "realloc": "{} bad sectors remapped", "pending": "{} sectors pending",
             "wear": "wear indicator {} of 100 (100 = like new)"}
    facts = ", ".join(names.get(k, k + " {}").format(v) for k, v in pick.items() if k != "overall")
    if mx:
        facts += f", hottest ever {mx.group(1)} °C"
    return {"summary": ("SSD health WARNING: " + "; ".join(bad) + ". Back up anything irreplaceable and plan a replacement." if bad
                        else f"SSD health PASSED ({facts})."), "readings": pick}


def storage_check(args=None):
    _, lsblk = sh(["lsblk", "-o", "NAME,SIZE,TYPE,MOUNTPOINT,MODEL,TRAN"], 10)
    _, fm = sh(["findmnt", "-no", "SOURCE,OPTIONS", "/srv/prepper-data"], 10)
    mounted = os.path.ismount("/srv/prepper-data")
    ro = mounted and re.search(r"(^|,)ro(,|$)", fm.split(" ", 1)[-1] if fm else "")
    _, io = sh(["journalctl", "-k", "--since", "-7d", "--no-pager", "-q", "-g", "I/O error|EXT4-fs error|uas_eh|reset high-speed|reset SuperSpeed|Buffer I/O|remounting filesystem read-only"], 20)
    errs = [l[16:220] for l in io.splitlines()][-8:]
    st = os.statvfs("/srv/prepper-data") if mounted else None
    inodes = f"{st.f_favail * 100 // max(st.f_files, 1)}% inodes free" if st else ""
    if not mounted:
        s = "SSD is NOT mounted. Check the USB cable, then: sudo mount -a."
    elif ro:
        s = "SSD is mounted READ-ONLY, which usually means the filesystem found errors. Needs fsck from SSH."
    else:
        s = f"SSD mounted read-write, {inodes}. " + (f"{len(errs)} disk errors in the kernel log this week." if errs else "No disk errors this week.")
    return {"summary": s, "devices": lsblk.splitlines(), "disk_errors": errs}


def big_files(args):
    where = (args.get("path") or "/srv/prepper-data").strip()
    note = ""
    if not where.startswith(("/srv", "/home/BOX_USER", "/var/log", "/tmp")):
        note = f" ({where} is not a folder this helper checks, so it used the SSD.)"
        where = "/srv/prepper-data"
    n = max(5, min(int(args.get("count") or 15), 40))
    _, out = sh(["bash", "-c", f"find {json.dumps(where)} -xdev -type f -size +50M -printf '%s\\t%p\\n' 2>/dev/null | sort -rn | head -{n}"], 120)
    rows = [f"{int(l.split(chr(9))[0]) / GB:.2f} GB  {l.split(chr(9))[1]}" for l in out.splitlines() if "\t" in l]
    top = "; ".join(rows[:3])
    return {"summary": f"{len(rows)} biggest files under {where}{note}. Biggest: {top}", "files": rows}


def cleanup_candidates(args=None):
    """Find space that could be freed. Changes nothing."""
    found = []

    def size(p):
        _, o = sh(["du", "-sb", str(p)], 60)
        try:
            return int(o.split()[0])
        except Exception:
            return 0

    jobs = {}
    try:
        jobs = json.loads(Path("/srv/prepper/agent/jobs.json").read_text())
    except Exception:
        pass
    running = {j.get("partial") for j in jobs.values() if j.get("state") in ("running", "downloading")}
    for p in list(ZIM_DIR.glob("*.partial")) + list(Path("/srv/prepper-data/zim").glob("*.partial")):
        if str(p) not in running:
            found.append((p.stat().st_size, f"old unfinished download {p}"))
    _, j = sh(["journalctl", "--disk-usage"], 10)
    m = re.search(r"take up ([\d.]+)([MG])", j)
    if m:
        b = float(m.group(1)) * (GB if m.group(2) == "G" else 1024 ** 2)
        if b > 300 * 1024 ** 2:
            found.append((int(b), "system journal logs ('sudo journalctl --vacuum-size=200M' frees most)"))
    baks = list(Path("/srv/prepper").glob("**/*.bak*"))
    bsum = sum(p.stat().st_size for p in baks if p.is_file())
    if bsum > 100 * 1024 ** 2:
        found.append((bsum, f"{len(baks)} .bak backup files under /srv/prepper"))
    found.sort(reverse=True)
    total = sum(s for s, _ in found)
    return {"summary": f"About {human(total)} could be freed. Nothing was deleted." if found else "Nothing big to clean up.",
            "candidates": [f"{human(s)}  {w}" for s, w in found]}


def cron_jobs(args=None):
    _, mine = sh(["crontab", "-l"], 10)
    _, sysd = sh(["systemctl", "list-timers", "--no-pager", "--all"], 10)
    return {"summary": "Scheduled jobs: " + ("; ".join(l for l in mine.splitlines() if l and not l.startswith("#")) or "none for BOX_USER") + ".",
            "timers": sysd.splitlines()[:14]}


def recent_changes(args=None):
    args = args or {}
    hours = max(1, min(int(args.get("hours") or 24), 24 * 14))
    roots = ["/etc", "/srv/prepper", "/usr/local"]
    _, out = sh(["bash", "-c", "find " + " ".join(roots) + f" -xdev -type f -mmin -{hours * 60} "
                 "-not -path '*/__pycache__/*' -not -path '/srv/prepper/logs/*' -not -name '*.partial' -printf '%TY-%Tm-%Td %TH:%TM  %p\\n' 2>/dev/null | sort -r | head -40"], 60)
    rows = out.splitlines()
    return {"summary": f"{len(rows)} config or program files changed in the last {hours} h." + (" Newest first." if rows else ""), "files": rows}


def list_backups(args=None):
    rows = []
    for p in sorted(BACKUPS.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[:25]:
        rows.append(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(p.stat().st_mtime))}  {p.name}")
    return {"summary": f"{len(rows)} newest admin-bot backups in {BACKUPS}. Every file the bot edits is copied here first.", "backups": rows}


def restore_backup(args):
    name = (args.get("backup") or "").strip()
    target = (args.get("target") or "").strip()
    src = BACKUPS / Path(name).name
    if not src.is_file():
        return {"summary": f"No backup called {name}. Use list_backups."}
    if target and not target.startswith("/"):
        target = ""  # a bare name like PLAN.md: take the real path from the backup's name
    if not target:
        m = re.match(r"\d{8}-\d{6}__(.+)$", src.name)
        target = m.group(1).replace("__", "/") if m else ""
        target = "/" + target.lstrip("/")
    if not target.startswith(("/srv/prepper", "/home/BOX_USER")):
        return {"summary": f"Can only restore into /srv/prepper or /home/BOX_USER, not {target or '(unknown)'}."}
    if os.path.exists(target):
        keep = BACKUPS / (time.strftime("%Y%m%d-%H%M%S") + "__" + target.strip("/").replace("/", "__") + ".before-restore")
        shutil.copy2(target, keep)
    shutil.copy2(src, target)
    return {"summary": f"Restored {target} from {src.name}. The version it replaced is saved in backups too. Restart the matching service if it is a program or config file."}


def updates_available(args=None):
    _, out = sh(["apt", "list", "--upgradable"], 60)
    rows = [l for l in out.splitlines() if "/" in l]
    sec = [l for l in rows if "security" in l]
    return {"summary": f"{len(rows)} package updates waiting ({len(sec)} security). Updating needs internet and SSH with sudo; not urgent offline.",
            "packages": [l.split("/")[0] for l in rows][:30]}


# ================= network =================

def hotspot_status(args=None):
    _, info = sh([IW, "dev", "wlan0", "info"], 10)
    _, st = sh(["nmcli", "-t", "-f", "GENERAL.STATE", "con", "show", "prepper-hotspot"], 10)
    _, sd = sh([IW, "dev", "wlan0", "station", "dump"], 10)
    clients = sd.count("Station ")
    ap = "type AP" in info
    ch = re.search(r"channel (\d+)", info)
    _, wl = sh(["tail", "-n", "5", str(WATCHDOG_LOG)], 10)
    s = (f"Hotspot Lantern is {'UP' if ap else 'DOWN'}" + (f" on channel {ch.group(1)}" if ch else "") +
         f", {clients} device(s) connected. Address 10.42.0.1, open network.")
    if not ap:
        s += " The Wi-Fi watchdog retries every minute and reloads the Wi-Fi driver after two failures. If it stays down, restart prepper-wifi or reboot."
    return {"summary": s, "connection_state": st.split(":")[-1], "watchdog_last": wl.splitlines()}


def hotspot_clients(args=None):
    _, sd = sh([IW, "dev", "wlan0", "station", "dump"], 10)
    _, neigh = sh(["ip", "neigh", "show", "dev", "wlan0"], 10)
    ips = {}
    for l in neigh.splitlines():
        f = l.split()
        if "lladdr" in f:
            ips[f[f.index("lladdr") + 1].lower()] = f[0]
    rows = []
    for block in sd.split("Station ")[1:]:
        mac = block.split()[0].lower()
        sig = re.search(r"signal:\s+(-?\d+)", block)
        conn = re.search(r"connected time:\s+(\d+)", block)
        rows.append(f"{ips.get(mac, 'no IP yet')}  signal {sig.group(1) if sig else '?'} dBm  connected {int(conn.group(1)) // 60 if conn else '?'} min")
    return {"summary": f"{len(rows)} device(s) on the hotspot." + (" Signal weaker than -75 dBm is poor; move closer." if any(int(re.search(r'-?\d+', r.split('signal ')[1]).group()) < -75 for r in rows if 'signal ?' not in r) else ""),
            "devices": rows}


def wifi_watchdog_log(args=None):
    _, out = sh(["tail", "-n", "200", str(WATCHDOG_LOG)], 10)
    lines = out.splitlines()
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 86400))
    fails = [l for l in lines if ("failed" in l or "reload" in l or "reboot" in l) and l[:16] >= since]
    return {"summary": f"Last watchdog entry: {lines[-1] if lines else 'none'}. {len(fails)} failures or driver reloads in the last 24 h.",
            "recent": lines[-15:]}


def _dns_query(server, name, timeout=3):
    q = struct.pack(">HHHHHH", 0x1234, 0x0100, 1, 0, 0, 0) + b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(q, (server, 53))
        data, _ = s.recvfrom(512)
        return struct.unpack(">H", data[6:8])[0]
    except Exception:
        return None
    finally:
        s.close()


def internet_check(args=None):
    _, route = sh(["ip", "route", "show", "default"], 10)
    _, link = sh(["ip", "-brief", "link", "show", "eth0"], 10)
    _, ping = sh(["ping", "-c", "2", "-W", "2", "1.1.1.1"], 10)
    ping_ok = " 0% packet loss" in ping or ", 0% packet loss" in ping or re.search(r"[12] received", ping)
    try:
        socket.setdefaulttimeout(4)
        socket.gethostbyname("download.kiwix.org")
        dns_ok = True
    except Exception:
        dns_ok = False
    finally:
        socket.setdefaulttimeout(None)
    https = http_code("https://download.kiwix.org/", 8)
    eth_up = " UP " in f" {link} "
    if ping_ok and dns_ok and https:
        s = "Internet works (ping, DNS and HTTPS)."
    elif not route.strip():
        s = "No internet: no default route. Ethernet " + ("is up but got no gateway." if eth_up else "cable is unplugged or the router is off.")
    elif not ping_ok:
        s = "No internet: the router does not pass traffic (ping fails). Check the home router or modem."
    elif not dns_ok:
        s = "Ping works but names do not resolve: DNS problem upstream."
    else:
        s = "Ping and DNS work but HTTPS fails: maybe a captive portal or a blocked site."
    return {"summary": s, "default_route": route.strip(), "eth0": link.strip()}


def dns_check(args=None):
    hotspot = _dns_query("10.42.0.1", "lantern.local")
    local = _dns_query("10.42.0.1", "captive.apple.com")
    return {"summary": ("Hotspot DNS (10.42.0.1) answers." if hotspot is not None or local is not None else
                        "Hotspot DNS (10.42.0.1) is NOT answering. Phones will say 'no internet' and may not open pages. Restart prepper-wifi.")}


def ports_listening(args=None):
    _, out = sh(["ss", "-ltnH"], 10)
    known = {"22": "SSH", "80": "web (nginx)", "53": "hotspot DNS", "8000": "Ask backend", "8080": "AI model", "8081": "AI queue",
             "8091": "admin bot", "8099": "library", "8989": "routing", "8990": "routing admin", "443": "Tailscale serve"}
    rows = []
    for l in out.splitlines():
        addr = l.split()[3]
        port = addr.rsplit(":", 1)[-1]
        scope = "localhost only" if addr.startswith(("127.", "[::ffff:127.")) else ("Tailscale only" if "tailscale" in addr else "open to the network")
        rows.append(f"{port:>5} {known.get(port, '?'):<16} {scope} ({addr})")
    open_ports = sorted({r.split()[0] for r in rows if "open to the network" in r}, key=int)
    names = ", ".join(f"{p} {known.get(p, '?')}" for p in open_ports)
    return {"summary": f"{len(rows)} listening sockets. Open to the network: {names}. The hotspot firewall decides which of these phones can reach (80, DNS, DHCP).",
            "ports": sorted(set(rows))}


def firewall_rules(args=None):
    try:
        txt = NFT_FILE.read_text()
    except OSError as ex:
        return {"summary": f"Cannot read {NFT_FILE}: {ex}"}
    ports = sorted(set(re.findall(r"dport\s+\{?\s*([\d, ]+)", txt)))
    _, act = sh(["systemctl", "is-active", "prepper-firewall"], 10)
    return {"summary": f"Hotspot firewall file {NFT_FILE}; service state {act.strip()} (oneshot: 'inactive' or 'exited' after loading is normal). "
            "It is in the Leave alone list: do not change it without the person.", "rules": txt.splitlines()[:40], "ports_mentioned": ports}


def tailscale_status(args=None):
    _, js = sh(["tailscale", "status", "--json"], 15)
    try:
        d = json.loads(js)
    except Exception:
        return {"summary": "Tailscale is not answering. Try: service restart tailscaled. " + js[:150]}
    peers = d.get("Peer") or {}
    online = [p.get("HostName") for p in peers.values() if p.get("Online")]
    _, serve = sh(["tailscale", "serve", "status"], 15)
    return {"summary": f"Tailscale {d.get('BackendState')}, this Pi {'online' if (d.get('Self') or {}).get('Online') else 'offline'}, "
            f"{len(online)} of {len(peers)} other devices online. Admin bot published at https://{(d.get('Self') or {}).get('DNSName', '').rstrip('.')}.",
            "online_devices": online, "serve": serve.splitlines()[:6]}


# ================= web =================

def page_check(args):
    path = "/" + (args.get("path") or "").lstrip("/")
    try:
        with urllib.request.urlopen("http://127.0.0.1" + path, timeout=20) as r:
            body = r.read(200000).decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as ex:
        return {"summary": f"{path} answers {ex.code}. " + ("Page not found: check the link or file name." if ex.code == 404 else
                                                           "Bad gateway: the backend behind it is down." if ex.code in (502, 504) else "")}
    except Exception as ex:
        return {"summary": f"{path}: no answer ({type(ex).__name__}). nginx may be down."}
    t = re.search(r"<title>(.*?)</title>", body, re.S | re.I)
    return {"summary": f"{path} answers {code}, title '{t.group(1).strip()[:80] if t else '(none)'}', {len(body)} bytes."}


def nginx_check(args=None):
    _, err = sh(["tail", "-n", "20", "/var/log/nginx/error.log"], 10)
    _, acc = sh(["bash", "-c", "tail -n 3000 /var/log/nginx/access.log | awk '{print $9}' | sort | uniq -c | sort -rn | head -8"], 20)
    _, bad = sh(["bash", "-c", "tail -n 3000 /var/log/nginx/access.log | awk '$9>=500' | tail -5 | cut -c1-200"], 20)
    locs = re.findall(r"location\s+([^{]+)\{", NGINX_SITE.read_text()) if NGINX_SITE.exists() else []
    return {"summary": f"nginx: {len(err.splitlines())} recent error-log lines, {len(bad.splitlines())} server errors (5xx) in the last 3000 requests.",
            "status_codes_recent": acc.splitlines(), "recent_5xx": bad.splitlines(), "error_log": err.splitlines()[-8:],
            "locations": [l.strip() for l in locs]}


def captive_portal_check(args=None):
    probes = {"Apple": "/hotspot-detect.html", "Android": "/generate_204", "Windows": "/connecttest.txt"}
    res = {k: http_code("http://127.0.0.1" + v) for k, v in probes.items()}
    return {"summary": "Phone 'sign in to network' probes answer: " + ", ".join(f"{k} {v or 'no reply'}" for k, v in res.items()) + ".", "codes": res}


def web_traffic(args=None):
    _, out = sh(["bash", "-c", "tail -n 5000 /var/log/nginx/access.log | awk '{print $1}' | sort | uniq -c | sort -rn | head -10"], 20)
    _, pages = sh(["bash", "-c", "tail -n 5000 /var/log/nginx/access.log | awk '{print $7}' | cut -d/ -f2 | sort | uniq -c | sort -rn | head -10"], 20)
    return {"summary": "Who used the web server recently (10.42.x = hotspot, 192.168.x = home network, 127.0.0.1 = the Pi itself).",
            "by_device": out.splitlines(), "by_section": pages.splitlines()}


# ================= library (Kiwix) =================

def _books():
    try:
        root = ET.parse(LIBRARY_XML).getroot()
    except Exception as ex:
        return None, str(ex)
    return root.findall("book"), ""


def library_status(args=None):
    books, err = _books()
    if books is None:
        return {"summary": f"library.xml is broken ({err}). The library will not start. Restore from /srv/prepper/library.xml.bak-*."}
    missing, size = [], 0
    for b in books:
        p = b.get("path", "")
        fp = p if p.startswith("/") else str(LIBRARY_XML.parent / p)
        if not os.path.exists(fp):
            missing.append(b.get("title") or p)
        else:
            size += os.path.getsize(fp)
    listed = {os.path.realpath(b.get("path") if b.get("path", "").startswith("/") else str(LIBRARY_XML.parent / b.get("path", ""))) for b in books}
    on_disk = [p for p in ZIM_DIR.glob("*.zim") if os.path.realpath(p) not in listed]
    code = http_code("http://127.0.0.1:8099/library/")
    s = f"Library: {len(books)} books ({human(size)}), server answers {code or 'NO'}."
    if missing:
        s += f" {len(missing)} listed books have no file."
    if on_disk:
        s += f" {len(on_disk)} ZIM files on disk are not in the library."
    return {"summary": s, "missing_files": missing[:15], "not_in_library": [p.name for p in on_disk][:15]}


def library_search(args):
    q = (args.get("query") or "").strip()
    if not q:
        return {"summary": "Give words to search for."}
    n = max(3, min(int(args.get("count") or 6), 12))
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:8099/library/search?pattern={urllib.parse.quote(q)}&format=xml&pageLength={n}", timeout=60) as r:
            root = ET.fromstring(r.read())
    except Exception as ex:
        return {"summary": f"Library search failed ({type(ex).__name__}). Is prepper-kiwix running?"}
    rows = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        book = link.split("/content/", 1)[-1].split("/", 1)[0] if "/content/" in link else ""
        desc = re.sub(r"<[^>]+>", "", it.findtext("description") or "")[:200]
        rows.append({"title": title, "book": book, "url": "http://10.42.0.1" + link, "snippet": desc})
    return {"summary": f"{len(rows)} library results for '{q}'.", "results": rows}


def zim_files(args=None):
    rows = []
    for p in sorted(ZIM_DIR.glob("*.zim*"), key=lambda p: -p.stat().st_size if p.exists() else 0):
        try:
            rows.append(f"{p.stat().st_size / GB:7.2f} GB  {p.name}")
        except OSError:
            rows.append(f"   BROKEN LINK  {p.name}")
    partial = [r for r in rows if ".partial" in r]
    return {"summary": f"{len(rows)} ZIM files on disk" + (f", {len(partial)} unfinished downloads." if partial else "."), "files": rows[:40]}


# ================= AI and Ask =================

def ai_status(args=None):
    out = {}
    try:
        out["health"] = http_json("http://127.0.0.1:8080/health", timeout=5).get("status")
    except Exception as ex:
        out["health"] = f"down ({type(ex).__name__})"
    try:
        slot = http_json("http://127.0.0.1:8080/slots", timeout=5)[0]
        out["busy"] = slot.get("is_processing")
        out["context"] = slot.get("n_ctx")
    except Exception:
        pass
    try:
        out["queue"] = http_json("http://127.0.0.1:8081/gate/status", timeout=5)
    except Exception as ex:
        out["queue"] = f"AI queue down ({type(ex).__name__}); Ask and admin cannot reach the model"
    try:
        out["ask"] = http_json("http://127.0.0.1:8000/api/queue", timeout=5)
    except Exception:
        out["ask"] = "Ask backend not answering"
    _, logs = sh(["journalctl", "-u", "prepper-llm", "-n", "400", "--no-pager", "-q", "-o", "cat"], 20)
    gen = re.findall(r"\s eval time .*?([\d.]+) tokens per second", logs)
    _, unit = sh(["systemctl", "show", "prepper-llm", "-p", "ExecStart"], 10)
    model = re.search(r"-m (\S+)", unit)
    s = (f"AI model {out.get('health')}, {'busy' if out.get('busy') else 'idle'}, context {out.get('context', '?')} tokens"
         + (f", last answer written at {float(gen[-1]):.1f} tokens/s" if gen else "") + ".")
    q = out.get("queue")
    if isinstance(q, dict):
        s += f" Queue: {q.get('admin_waiting', 0)} admin and {q.get('ask_waiting', 0)} Ask waiting."
    else:
        s += " " + str(q) + "."
    return {"summary": s, "model": model.group(1) if model else "?", "details": out}


def ask_test(args=None):
    q = (args or {}).get("question") or "In one sentence, how long should water be boiled to make it safe?"
    t0 = time.time()
    data = urllib.parse.urlencode({"question": q}).encode()
    req = urllib.request.Request("http://127.0.0.1:8000/api/ask", data=data)
    text, err = "", ""
    try:
        with urllib.request.urlopen(req, timeout=240) as r:
            for line in r:
                line = line.decode("utf-8", "replace").strip()
                if line.startswith("data:"):
                    try:
                        ev = json.loads(line[5:])
                    except Exception:
                        continue
                    if ev.get("type") == "token":
                        text += ev.get("text", "")
                    elif ev.get("type") == "error":
                        err = ev.get("text") or ev.get("error") or "error"
    except Exception as ex:
        err = f"{type(ex).__name__}: {ex}"
    secs = time.time() - t0
    if err or not text:
        return {"summary": f"Ask FAILED after {secs:.0f} s: {err or 'empty answer'}. Check ai_status and service_logs prepper-web."}
    return {"summary": f"Ask works: answered in {secs:.0f} s.", "answer_start": text[:300]}


def model_files(args=None):
    rows = [f"{p.stat().st_size / GB:.2f} GB  {p.name}" for p in sorted(MODELS.glob("*.gguf"))]
    return {"summary": f"{len(rows)} model files in {MODELS}. The Leave alone list says do not change the model unless the person asks.", "files": rows}


# ================= maps and routing =================

def routing_status(args=None):
    try:
        h = http_json("http://127.0.0.1:8990/healthcheck", timeout=8)
        healthy = all(v.get("healthy") for v in h.values())
    except Exception as ex:
        return {"summary": f"Routing (GraphHopper) not answering ({type(ex).__name__}). It takes about 1 to 2 minutes to start. Try: service restart prepper-routing."}
    t0 = time.time()
    try:
        r = http_json("http://127.0.0.1:8989/route?point=36.6002,-121.8947&point=36.5552,-121.9233&profile=car&points_encoded=true", timeout=30)
        p = r["paths"][0]
        test = f"Test route Example County to Carmel: {p['distance'] / 1609:.1f} miles, {p['time'] / 60000:.0f} min, found in {time.time() - t0:.1f} s."
    except Exception as ex:
        test = f"Health OK but a test route failed ({type(ex).__name__}: {str(ex)[:120]})."
    return {"summary": ("Routing healthy. " if healthy else "Routing reports a problem. ") + test}


def map_files(args=None):
    rows = []
    for p in sorted(Path("/srv/prepper/web/maps").rglob("*")):
        if p.is_file() and p.stat().st_size > 1024 ** 2:
            rows.append(f"{p.stat().st_size / GB:.2f} GB  {p.relative_to('/srv/prepper/web')}")
    used = re.findall(r"[\w.-]+\.pmtiles", Path("/srv/prepper/web/map.html").read_text()) if Path("/srv/prepper/web/map.html").exists() else []
    return {"summary": f"Map page uses {', '.join(sorted(set(used))) or 'no pmtiles file'}. {len(rows)} big map files on disk.", "files": rows}

def plan_now(args=None):
    try:
        txt = Path("/srv/prepper/agent/PLAN.md").read_text()
    except OSError as ex:
        return {"summary": f"Cannot read PLAN.md ({ex})."}
    sec = {}
    for name in ("Now", "Open", "Leave alone"):
        m = re.search(rf"## {name}\n(.*?)(?=\n## |\Z)", txt, re.S)
        sec[name] = (m.group(1).strip() if m else "")[:1500]
    return {"summary": "The shared plan (PLAN.md): current state, open tasks, and rules.", **sec}


# ================= helper search =================

SYNONYMS = {
    "wifi": "hotspot wireless wlan", "wireless": "hotspot wifi", "phone": "hotspot client device", "phones": "hotspot client device",
    "connect": "hotspot network", "online": "internet", "offline": "internet", "router": "internet ethernet",
    "maps": "map routing",
    "book": "library zim kiwix", "books": "library zim kiwix", "wiki": "library zim kiwix", "wikipedia": "library zim kiwix",
    "article": "library search", "find": "search", "ai": "model llm gemma ask", "gemma": "model llm ai", "chatbot": "ask ai",
    "question": "ask", "answer": "ask", "slow": "performance cpu memory load busy", "hot": "temperature fan heat",
    "heat": "temperature fan", "fan": "temperature", "battery": "power voltage", "volt": "power", "voltage": "power",
    "map": "routing maps", "maps": "routing map", "directions": "routing route", "route": "routing",
    "vpn": "tailscale remote", "remote": "tailscale", "away": "tailscale remote", "space": "disk storage free",
    "full": "disk storage free cleanup", "delete": "remove cleanup", "clean": "cleanup", "free": "disk storage cleanup",
    "crash": "error errors boot", "crashed": "error boot", "reboot": "boot", "rebooted": "boot", "restarted": "boot",
    "time": "clock date", "date": "clock time", "clock": "time", "port": "ports listening", "firewall": "ports",
    "page": "web nginx", "site": "web nginx", "website": "web nginx", "tile": "web page", "loading": "web page",
    "undo": "backup restore", "revert": "backup restore", "changed": "changes recent", "update": "updates package",
    "upgrade": "updates package", "usb": "storage ssd devices", "drive": "ssd storage disk", "corrupt": "verify storage errors",
    "information": "library search", "info": "library search", "about": "library search",
    "bite": "library search", "treat": "library search", "how": "library search", "learn": "library search", "plan": "plan rules open", "todo": "plan open task tasks", "tasks": "plan open", "processes": "process cpu memory",
}


def _stem(w):
    for suf in ("ing", "ies", "es", "ed", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _tokens(text, expand=False):
    ws = re.findall(r"[a-z0-9]+", (text or "").lower().replace("_", " "))
    out = set()
    for w in ws:
        out.add(_stem(w))
        if expand and w in SYNONYMS:
            out.update(_stem(x) for x in SYNONYMS[w].split())
    return out


STOP = {"the", "a", "an", "is", "it", "to", "of", "and", "or", "for", "on", "in", "my", "me", "i", "what", "why", "how", "can",
        "you", "do", "does", "be", "are", "this", "that", "with", "from", "now", "please", "check", "tell", "show"}


def search_helpers(query, catalog, n=8, extra=None):
    """Rank tools for a question. catalog: name -> (desc, keywords). Returns [(score, name)]."""
    q = _tokens(query, expand=True) - STOP
    scored = []
    for name, (desc, kw) in {**catalog, **(extra or {})}.items():
        s = 3 * len(q & _tokens(name)) + 3 * len(q & _tokens(kw)) + 1 * len(q & (_tokens(desc) - STOP))
        if s:
            scored.append((s, name))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return scored[:n]


def recipe_matches(words, n=5):
    if not RC:
        return []
    return search_helpers(words, RC.catalog(), n)


def recipe_tool(args):
    if not RC:
        return {"summary": "Recipes are not installed."}
    name = (args.get("name") or args.get("recipe") or "").strip()
    params = args.get("params")
    if not isinstance(params, dict):
        params = {k: v for k, v in args.items() if k not in ("name", "recipe", "params")}
    return RC.run(name, params)


def find_helper(args):
    words = (args.get("words") or args.get("query") or "").strip()
    cat = {k: (v[2], v[4]) for k, v in H.CATALOG.items() if k != "recipe"}
    hits = search_helpers(words, cat, 8, extra=H.EXTRA_TOOLS)
    recs = recipe_matches(words, 6)
    rec_lines = [f"recipe {n} ({RC.params_hint(n) or 'no params'}): {RC.BY_NAME[n].desc[:110]}" for _, n in recs]
    if not hits and rec_lines:
        return {"summary": "No special helper, but these command recipes fit. Call recipe with name and params.", "recipes": rec_lines}
    if not hits:
        return {"summary": "No helper matches. For a topic (medical, survival, how-to), call library_search. For the box, use run with a read-only command, or doctor.",
                "helpers": ["library_search: search the offline library", "run: shell command"]}
    return {"summary": "Helpers that fit (they are now available to call): " + ", ".join(n for _, n in hits)
            + (". Command recipes that fit (call recipe with name and params): " + ", ".join(n for _, n in recs) if recs else ""),
            "helpers": [f"{n}: {(H.CATALOG[n][2] if n in H.CATALOG else H.EXTRA_TOOLS[n][0])[:140]}" for _, n in hits],
            **({"recipes": rec_lines} if rec_lines else {})}


# ================= registration =================

def _p(props=None, required=None):
    return {"type": "object", "properties": props or {}, **({"required": required} if required else {})}


SVC = {"service": {"type": "string", "description": "service name, e.g. nginx, prepper-llm, prepper-kiwix"}}
TITLE = {"title": {"type": "string"}}

NEW = {
    # system
    "all_services": (all_services, "look", "Every Lantern service with state, restart count, memory use and start time.", _p(), "service services running down list all status"),
    "service_status": (service_status, "look", "One service in detail: systemctl status plus its last log lines.", _p(SVC, ["service"]), "service status detail why down failed"),
    "service_logs": (service_logs, "look", "Last log lines of one service, optionally only lines containing some text.", _p({**SVC, "lines": {"type": "integer"}, "contains": {"type": "string"}}, ["service"]), "log logs journal output service"),
    "top_processes": (top_processes, "look", "What is using the CPU and memory right now.", _p(), "slow busy cpu load process processes hog performance"),
    "memory_report": (memory_report, "look", "Memory and swap use, and the biggest programs.", _p(), "memory ram swap zram out performance"),
    "fan_and_temp": (fan_and_temp, "look", "CPU temperature and fan speed.", _p(), "fan temperature hot heat cool overheating"),
    "power_check": (power_check, "look", "Supply voltage and any under-voltage or throttling since boot.", _p(), "power voltage supply battery undervoltage throttle solar"),
    "time_check": (time_check, "look", "Clock, time zone and whether time is synced.", _p(), "time clock date timezone ntp sync wrong"),
    "boot_history": (boot_history, "look", "Recent boots and whether the last shutdown was clean or a power cut.", _p(), "boot reboot restart crash power cut uptime shutdown"),
    "kernel_messages": (kernel_messages, "look", "Kernel warnings in the last day, especially disk, USB, power and Wi-Fi.", _p(), "kernel dmesg usb disk wifi driver hardware error"),
    "ssd_smart": (ssd_smart, "look", "SSD health from its own SMART counters: pass/fail, life used, media errors, temperature, hours.", _p(), "ssd health smart wear life dying failing errors temperature hours disk drive"),
    "storage_check": (storage_check, "look", "SSD mounted, read-only or not, disk errors this week, attached drives.", _p(), "ssd storage disk drive mount usb errors corrupt readonly"),
    "big_files": (big_files, "look", "Biggest files under a folder (default the SSD).", _p({"path": {"type": "string"}, "count": {"type": "integer"}}), "big large files space biggest disk"),
    "cleanup_candidates": (cleanup_candidates, "look", "What could be deleted to free space (partial downloads, caches, logs, backups). Changes nothing.", _p(), "cleanup clean free space full disk delete"),
    "cron_jobs": (cron_jobs, "look", "Scheduled jobs and timers (movie rotation, cleanups).", _p(), "cron schedule scheduled timer job nightly"),
    "recent_changes": (recent_changes, "look", "Config and program files changed in the last N hours (what changed?).", _p({"hours": {"type": "integer"}}), "changed changes recent edit modified what"),
    "list_backups": (list_backups, "look", "Backups the admin bot made before editing files.", _p(), "backup backups undo revert restore"),
    "restore_backup": (restore_backup, "risky", "Put a file back from an admin-bot backup (the current version is saved first).", _p({"backup": {"type": "string"}, "target": {"type": "string"}}, ["backup"]), "restore undo revert backup"),
    "updates_available": (updates_available, "look", "Debian package updates waiting.", _p(), "update updates upgrade package apt security"),
    # network
    "hotspot_status": (hotspot_status, "look", "Lantern Wi-Fi hotspot up or down, channel, devices connected, watchdog notes.", _p(), "hotspot wifi wireless network phone connect down"),
    "hotspot_clients": (hotspot_clients, "look", "Devices on the hotspot with IP, signal strength and time connected.", _p(), "hotspot client clients devices phone connected signal who"),
    "wifi_watchdog_log": (wifi_watchdog_log, "look", "The Wi-Fi watchdog log: hotspot restarts and driver reloads.", _p(), "wifi watchdog hotspot drop dropped restart driver"),
    "internet_check": (internet_check, "look", "Is the internet reachable: cable, router, DNS, HTTPS, with the likely cause.", _p(), "internet online offline router ethernet cable dns"),
    "dns_check": (dns_check, "look", "Does the hotspot's DNS answer (phones need it to open pages).", _p(), "dns name resolve hotspot page phone"),
    "ports_listening": (ports_listening, "look", "Which network ports are open and to whom.", _p(), "port ports listening open socket firewall"),
    "firewall_rules": (firewall_rules, "look", "The hotspot firewall rules (read only; changing it needs the person).", _p(), "firewall nftables rules blocked port"),
    "tailscale_status": (tailscale_status, "look", "Tailscale remote access: online, other devices, published admin page.", _p(), "tailscale vpn remote away access"),
    # web
    "page_check": (page_check, "look", "Load one page of the web server by path (e.g. /map.html, /library/) and report the result.", _p({"path": {"type": "string"}}, ["path"]), "page site tile link loading broken 404 502 web"),
    "nginx_check": (nginx_check, "look", "Web server error log, recent status codes and 5xx errors, and its locations.", _p(), "nginx web server error 502 504 page"),
    "captive_portal_check": (captive_portal_check, "look", "Phones' 'sign in to network' checks on the hotspot.", _p(), "captive portal sign phone popup hotspot"),
    "web_traffic": (web_traffic, "look", "Which devices and sections used the web server recently.", _p(), "traffic usage who visitors devices web"),
    # library
    "library_status": (library_status, "look", "Kiwix library: book count, size, books missing files, ZIMs not added.", _p(), "library kiwix zim book books wiki wikipedia missing"),
    "library_search": (library_search, "look", "Search the offline library (Wikipedia, guides, manuals) and list matching pages with links.", _p({"query": {"type": "string"}, "count": {"type": "integer"}}, ["query"]), "search find article library wiki how manual guide about information info anything treat treatment make fix first aid medical"),
    "zim_files": (zim_files, "look", "ZIM files on disk with sizes, including unfinished downloads.", _p(), "zim zims file files size library download partial"),
    # AI
    "ai_status": (ai_status, "look", "AI model health, busy or idle, speed, context, and the admin/Ask queue.", _p(), "ai model llm gemma ask queue slow speed busy"),
    "ask_test": (ask_test, "look", "Send a short test question through Ask and time the answer (takes up to 2 minutes).", _p({"question": {"type": "string"}}), "ask test question answer working ai"),
    "model_files": (model_files, "look", "AI model files on disk.", _p(), "model models gguf file ai"),
    # maps
    "routing_status": (routing_status, "look", "Routing (directions) health plus a test route Example County to Carmel.", _p(), "routing route routes directions map graphhopper"),
    "map_files": (map_files, "look", "Map tile files and which one the map page uses.", _p(), "map maps pmtiles tiles california"),
    # movies
    # meta
    "plan_now": (plan_now, "look", "Read the shared plan: current state, open tasks and the Leave alone rules.", _p(), "plan rules open task tasks todo leave alone"),
    "recipe": (recipe_tool, "look", "Run a ready-made command recipe from the package manuals (131 of them: systemd, network, Wi-Fi, disks, packages, Tailscale, logs). Give name and params. find_helper lists recipe names.",
               _p({"name": {"type": "string", "description": "recipe name"}, "params": {"type": "object", "description": "recipe parameters, e.g. {\"unit\": \"nginx\"}"}}, ["name"]),
               "recipe command manual man page run"),
    "find_helper": (find_helper, "look", "Search all admin helpers by words when none of the tools you have fits.", _p({"words": {"type": "string"}}, ["words"]), "help helper tool find search which"),
}


def register(catalog):
    for k, v in NEW.items():
        catalog.setdefault(k, v)
