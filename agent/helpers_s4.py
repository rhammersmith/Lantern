"""Lantern admin helpers, stage 4: manual and wiki lookup, and runbooks.

Lookups (all offline, read only):
  man_lookup      - the part of an installed man page that matches a topic
  tech_search     - search only the technical books (ArchWiki, Server Fault, Raspberry Pi Q&A ...)
  tech_read       - read one library article, trimmed to the parts that match
  owners_manual   - search the Lantern Owner's Manual (already indexed for Ask)
  package_docs    - README / NEWS files a package installed in /usr/share/doc

Runbooks: step-by-step checks for common problems. `runbook` runs every check (all read only),
turns the results into findings, and lists the fixes in order with their risk. Fixes never run
from a runbook; the model or the person calls them, and risky ones still get a Confirm card.
"""
import html
import os
import re
import sqlite3
import subprocess
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import helpers as H

try:
    import recipes as RC
except Exception:
    RC = None

KIWIX = "http://127.0.0.1:8099"
PDF_DB = "/srv/prepper/index/pdf.db"
ENV = dict(os.environ, PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", MANWIDTH="100", LC_ALL="C.UTF-8")

# Technical books in the library (ZIM file stems). Missing ones are skipped automatically.
TECH_BOOKS = [
    "archlinux_en_all_maxi_2026-10", "serverfault.com_en_all_2026-10", "raspberrypi.stackexchange.com_en_all_2026-10",
    "networkengineering.stackexchange.com_en_all_2026-10", "devdocs_en_man_2026-10", "devdocs_en_bash_2026-10",
    "electronics.stackexchange.com_en_all_2026-10", "android.stackexchange.com_en_all_2026-10", "iot.stackexchange.com_en_all_2026-10",
    "devdocs_en_sqlite_2026-10", "devdocs_en_python_2026-10", "devdocs_en_git_2026-10", "devdocs_en_docker_2026-10",
    "unix.stackexchange.com_en_all", "askubuntu.com_en_all", "superuser.com_en_all",   # if added later (prefix match)
]


def _installed_tech_books():
    names = {p.name[:-4] for p in Path("/srv/prepper/zim").glob("*.zim")}
    out = []
    for b in TECH_BOOKS:
        out += sorted(n for n in names if n == b or n.startswith(b))
    return list(dict.fromkeys(out))


def _clean_html(raw):
    raw = re.sub(r"(?is)<(script|style|nav|header|footer|aside)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h\d>|</tr>|</pre>|</div>", "\n", raw)
    txt = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    txt = re.sub(r"[ \t\r\f\v]+", " ", txt)
    return re.sub(r"\n\s*\n+", "\n", txt).strip()


def _excerpts(text, words, width=360, maxn=4):
    words = [w for w in re.findall(r"[a-z0-9_.-]{3,}", words.lower()) if w not in {"the", "and", "how", "what", "why", "for", "with"}]
    if not words:
        return [text[:width * 3]]
    low = text.lower()
    hits = sorted({m.start() for w in words for m in re.finditer(re.escape(w), low)})
    out, last = [], -10 ** 9
    for h in hits:
        if h - last < width:
            continue
        a = max(0, h - width // 3)
        out.append(("…" if a else "") + text[a:a + width].replace("\n", " ") + "…")
        last = h
        if len(out) >= maxn:
            break
    return out or [text[:width * 2]]


# ---------------- lookups ----------------

def man_lookup(args):
    cmd = (args.get("command") or "").strip()
    topic = (args.get("topic") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._+-]{1,40}(\.[1-8])?", cmd):
        return {"summary": "Give a command name, e.g. nmcli, journalctl, iw, tailscale."}
    page = cmd.rsplit(".", 1)
    argv = ["man", "-P", "cat", page[1], page[0]] if len(page) == 2 and page[1].isdigit() else ["man", "-P", "cat", cmd]
    try:
        text = subprocess.run(argv, text=True, capture_output=True, timeout=30, env=ENV).stdout
    except Exception:
        text = ""
    src = f"man {cmd}"
    if not text.strip():
        try:
            p = subprocess.run([cmd, "--help"], text=True, capture_output=True, timeout=15, env=ENV)
            text, src = p.stdout + p.stderr, f"{cmd} --help"
        except Exception:
            text = ""
    if not text.strip():
        k = subprocess.run(["man", "-k", cmd], text=True, capture_output=True, timeout=20, env=ENV).stdout.splitlines()[:8]
        return {"summary": f"No manual for {cmd}." + (" Related pages: " + "; ".join(k) if k else " Try tech_search instead.")}
    text = re.sub(r".\x08", "", text).replace("‐", "-")
    lines = text.splitlines()
    name = next((l.strip() for l in lines[1:8] if " - " in l), "")
    if not topic:
        syn = []
        for i, l in enumerate(lines):
            if l.strip() == "SYNOPSIS":
                syn = [x.strip() for x in lines[i + 1:i + 8] if x.strip()]
                break
        return {"summary": f"{src}: {name}", "synopsis": syn[:6], "length_lines": len(lines)}
    # Find paragraphs (blocks separated by blank lines) that mention the topic words; option lines score higher.
    words = [w for w in re.findall(r"[A-Za-z0-9_.-]{2,}", topic.lower())]
    blocks, cur = [], []
    for l in lines:
        if not l.strip():
            if cur:
                blocks.append("\n".join(cur))
                cur = []
        else:
            cur.append(l.rstrip())
    if cur:
        blocks.append("\n".join(cur))
    scored = []
    for i, b in enumerate(blocks):
        low = b.lower()
        s = sum(low.count(w) for w in words)
        if s:
            first = b.lstrip().split("\n", 1)[0].strip()
            s += 3 * sum(w in first.lower() for w in words) + (2 if first.startswith("-") else 0)
            scored.append((s, i))
    scored.sort(reverse=True)
    picks = sorted(i for _, i in scored[:4])
    parts = [re.sub(r"\n\s+", "\n  ", blocks[i].strip())[:700] for i in picks]
    return {"summary": f"{src}: {len(parts)} parts about '{topic}'." if parts else f"{src} does not mention '{topic}'.", "manual": parts}


def tech_search(args):
    q = (args.get("query") or "").strip()
    if not q:
        return {"summary": "Give words to search for, e.g. 'nginx 502 bad gateway' or 'brcmfmac AP mode'."}
    n = max(3, min(int(args.get("count") or 6), 10))
    books = _installed_tech_books()
    qs = "&".join("books.name=" + urllib.parse.quote(b) for b in books)
    url = f"{KIWIX}/library/search?{qs}&pattern={urllib.parse.quote(q)}&format=xml&pageLength={n * 3}"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            root = ET.fromstring(r.read())
    except Exception as ex:
        return {"summary": f"Tech search failed ({type(ex).__name__}). Is the library (prepper-kiwix) running?"}
    rows = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        title = (it.findtext("title") or "").strip()
        if re.search(r"/questions/tagged/|/tags/|_page%3D|/users/", link) or title.lower().startswith(("highest voted", "newest")):
            continue
        book = link.split("/content/", 1)[-1].split("/", 1)[0]
        snip = re.sub(r"<[^>]+>", "", html.unescape(it.findtext("description") or ""))[:220]
        rows.append({"title": title, "book": book.split("_en_")[0], "path": link, "snippet": snip})
        if len(rows) >= n:
            break
    return {"summary": f"{len(rows)} results in {len(books)} technical books for '{q}'. Use tech_read with a path to read one." if rows else f"Nothing in the technical books for '{q}'.",
            "results": rows}


def tech_read(args):
    path = (args.get("path") or "").strip()
    focus = (args.get("focus") or "").strip()
    if path.startswith("http://10.42.0.1"):
        path = path[len("http://10.42.0.1"):]
    if not path.startswith("/library/content/") or ".." in path:
        return {"summary": "Give a path from tech_search or library_search (starts with /library/content/)."}
    try:
        with urllib.request.urlopen(KIWIX + path, timeout=60) as r:
            raw = r.read(3_000_000).decode("utf-8", "replace")
    except Exception as ex:
        return {"summary": f"Could not open {path} ({type(ex).__name__})."}
    t = re.search(r"(?is)<title>(.*?)</title>", raw)
    text = _clean_html(raw)
    # Stack Exchange: keep the question and the top answers, drop the side bars.
    text = re.sub(r"(?s)(Related|Hot Network Questions|Linked)\n.*$", "", text)
    parts = _excerpts(text, focus, 420, 5) if focus else [text[:1600]]
    return {"summary": f"'{html.unescape(t.group(1).strip()) if t else path}' ({len(text)} characters). Read it in full at http://10.42.0.1{path}",
            "text": parts}


def owners_manual(args):
    q = (args.get("query") or "").strip()
    if not q:
        return {"summary": "Give words to search the Lantern Owner's Manual for."}
    terms = " OR ".join('"' + w.replace('"', "") + '"' for w in re.findall(r"[A-Za-z0-9]{3,}", q)[:8])
    try:
        con = sqlite3.connect(f"file:{PDF_DB}?mode=ro", uri=True, timeout=10)
        doc = con.execute("select id, title, n_pages from docs where path like '%lantern-owners-manual%'").fetchone()
        if not doc:
            return {"summary": "The Owner's Manual is not in the PDF index."}
        rows = con.execute("select page, body from pages where doc_id = ? and pages match ? order by rank limit 3",
                           (doc[0], terms)).fetchall()
    except Exception as ex:
        return {"summary": f"Owner's Manual search failed ({type(ex).__name__}: {ex})."}
    finally:
        try:
            con.close()
        except Exception:
            pass
    if not rows:
        return {"summary": f"The Owner's Manual has nothing on '{q}'."}
    return {"summary": f"{len(rows)} pages of the Lantern Owner's Manual mention '{q}'. Full manual: http://10.42.0.1/technical/lantern-owners-manual.pdf",
            "pages": [f"page {p} (exact text): " + " … ".join(_excerpts(body, q, 520, 2)) for p, body in rows]}



def package_docs(args):
    pkg = (args.get("package") or "").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9.+-]{0,60}", pkg):
        return {"summary": "Give a package name, e.g. network-manager, nginx, kiwix-tools."}
    d = Path("/usr/share/doc") / pkg
    if not d.is_dir():
        near = sorted(p.name for p in Path("/usr/share/doc").iterdir() if pkg.split("-")[0] in p.name)[:12]
        return {"summary": f"No docs folder for {pkg}." + (" Similar: " + ", ".join(near) if near else "")}
    files = sorted(p for p in d.rglob("*") if p.is_file())
    pick = next((p for p in files if re.match(r"(?i)readme(\.debian)?(\.md|\.txt)?(\.gz)?$", p.name)), None)
    excerpt = ""
    if pick:
        try:
            if pick.suffix == ".gz":
                import gzip
                excerpt = gzip.open(pick, "rt", errors="replace").read(1500)
            else:
                excerpt = pick.read_text(errors="replace")[:1500]
        except Exception:
            pass
    return {"summary": f"{len(files)} doc files for {pkg} in {d}.", "files": [str(p.relative_to(d)) for p in files][:25],
            **({"readme": excerpt} if excerpt else {})}


# ---------------- runbooks ----------------
# check: (tool, args, label). tool is a helper name or "recipe:<name>".
# findings: (label, regex on that check's text, what it means). steps: ordered advice with tool names to call.

RUNBOOKS = {
    "hotspot_down": {
        "title": "Phones cannot see or join the Lantern Wi-Fi",
        "kw": "hotspot wifi wireless phone see join connect network missing down ssid",
        "checks": [("hotspot_status", {}, "hotspot"), ("recipe:radio_blocks", {}, "rfkill"), ("wifi_watchdog_log", {}, "watchdog"),
                   ("recipe:kernel_modules", {"params": {"text": "brcmfmac"}}, "driver"), ("kernel_messages", {}, "kernel")],
        "findings": [("hotspot", r"is UP", "The hotspot is broadcasting. The problem is on the phone side (wrong network, saved bad settings, too far away)."),
                     ("hotspot", r"is DOWN", "The hotspot is NOT broadcasting."),
                     ("rfkill", r"Soft blocked: yes|Hard blocked: yes", "A radio is switched off in software (rfkill)."),
                     ("driver", r"exit [1-9]", "The Wi-Fi driver (brcmfmac) is not loaded."),
                     ("watchdog", r"[1-9]\d* failures or driver reloads in the last 24 h", "The watchdog had to restart the hotspot in the last 24 hours."),
                     ("kernel", r"[1-9]\d* about disks, USB, power or Wi-Fi", "The kernel logged Wi-Fi or power problems.")],
        "steps": ["If the hotspot is UP: on the phone, forget 'Lantern', rejoin, and stand within about 10 m.",
                  "If DOWN: wait 2 minutes; the Wi-Fi watchdog restarts it and reloads the driver after two failures.",
                  "Still down: service restart prepper-wifi (safe), then check hotspot_status again.",
                  "If rfkill shows Wi-Fi blocked: recipe radio_unblock_wifi (needs sudo over SSH).",
                  "Last resort: reboot (Confirm card). The hotspot comes back in about 2 minutes."]},
    "phone_no_pages": {
        "title": "Phone is on Lantern Wi-Fi but pages do not open",
        "kw": "phone pages open load browser joined connected no internet blank website tile",
        "checks": [("dns_check", {}, "dns"), ("captive_portal_check", {}, "captive"), ("web_check", {}, "web"), ("page_check", {"path": "/"}, "home"),
                   ("firewall_rules", {}, "firewall")],
        "findings": [("dns", r"NOT answering", "Hotspot DNS is down, so names do not work."),
                     ("captive", r"no reply|5\d\d", "Phone sign-in checks fail; phones may refuse to use the network."),
                     ("web", r"Not answering", "Some backends are down."),
                     ("home", r"answers 200", "The home page works on the Pi itself.")],
        "steps": ["On the phone open http://10.42.0.1 exactly (http, not https).",
                  "Turn off mobile data, iCloud Private Relay and any VPN, and choose 'Use without internet' or 'Stay connected' when asked.",
                  "If DNS is down: service restart prepper-wifi.",
                  "If a backend is down: service restart that service, then web_check."]},
    "internet_down": {
        "title": "The Pi has no internet",
        "kw": "internet down offline online router modem ethernet cable outside updates",
        "checks": [("internet_check", {}, "net"), ("recipe:ethernet_link", {}, "link"), ("recipe:ping_router", {}, "router"), ("recipe:nm_devices", {}, "nm")],
        "findings": [("net", r"Internet works", "Internet works from the Pi."),
                     ("link", r"Link detected: no", "The ethernet cable has no link: unplugged, bad cable, or the router port is off."),
                     ("router", r"0 received|100% packet loss|no default gateway", "The home router does not answer."),
                     ("router", r" 0% packet loss", "The home router answers; the problem is past the router (modem or provider).")],
        "steps": ["Everything on the box works offline; only Grok, downloads, updates and Tailscale-from-away need internet.",
                  "Check the ethernet cable at both ends and the router lights.",
                  "Restart the home router or modem; the Pi picks the connection up by itself within a minute.",
                  "Run internet_check again afterwards."]},
    "ssd_problem": {
        "title": "SSD missing, read-only or giving errors (library and AI stop)",
        "kw": "ssd disk drive missing readonly read-only errors mount usb corrupt library gone",
        "checks": [("storage_check", {}, "storage"), ("recipe:mounts", {}, "mounts"), ("recipe:usb_speeds", {}, "usb"), ("recipe:kernel_errors", {}, "kernel"), ("ssd_smart", {}, "smart")],
        "findings": [("storage", r"NOT mounted", "The SSD is not mounted."),
                     ("smart", r"WARNING", "The SSD's own health readings show a problem: back up and plan a replacement."),
                     ("storage", r"READ-ONLY", "The SSD is read-only: the filesystem found errors."),
                     ("storage", r"[1-9]\d* disk errors", "The kernel logged disk errors this week."),
                     ("usb", r"Mass Storage.*480M", "The SSD runs at USB 2 speed: it is in a black (USB 2) port or the cable is poor."),
                     ("usb", r"Mass Storage.*5000M", "The SSD is on USB 3 (good).")],
        "steps": ["Do not unplug the SSD while the box is running.",
                  "If not mounted: shut down (Confirm card), reseat the SSD cable in a blue USB 3 port, power on.",
                  "If read-only or errors: recipe ssd_fsck (needs sudo over SSH; 10 to 30 minutes).",
                  "Afterwards: storage_check and library_status."]},
    "disk_full": {
        "title": "Disk space is low",
        "kw": "disk space full free low storage ssd sd card delete room",
        "checks": [("disk_report", {}, "disk"), ("cleanup_candidates", {}, "cleanup"), ("recipe:log_disk_usage", {}, "logs")],
        "findings": [("disk", r"SD card: [0-4]\.\d GB free", "The SD card is nearly full; the system can fail to boot."),
                     ("disk", r"SSD: ([0-9]|1[0-9])\.\d GB free", "The SSD is nearly full."),
                     ("cleanup", r"About (\d+\.\d) GB could be freed", "Some space can be freed safely.")],
        "steps": ["Look at cleanup_candidates first; nothing there is in use.",
                  "Old package downloads: recipe pkg_clean_cache (sudo over SSH). Old logs: recipe log_shrink (sudo).",
                  "ZIM books: remove_zim only with the owner's yes in this chat (house rule)."]},
    "overheating": {
        "title": "The Pi is hot or slowing down from heat",
        "kw": "hot heat overheating temperature fan throttle throttling warm",
        "checks": [("fan_and_temp", {}, "temp"), ("power_check", {}, "power"), ("top_processes", {}, "cpu")],
        "findings": [("temp", r"CPU (8\d|9\d)", "The CPU is very hot (80 °C or more); it slows itself down."),
                     ("temp", r"NOT spinning", "The fan is not spinning while hot."),
                     ("power", r"temperature limit", "A temperature limit has been hit since boot.")],
        "steps": ["Give the case air: nothing on top, not in a closed cupboard or direct sun.",
                  "Check the fan cable if fan_and_temp says the fan is not spinning.",
                  "If the AI is busy for a long time, it is the main heat source; it cools when idle."]},
    "after_power_cut": {
        "title": "After a power cut or sudden reboot",
        "kw": "power cut outage after reboot restarted crash sudden came back battery bluetti sleep eco",
        "checks": [("boot_history", {}, "boot"), ("power_check", {}, "power"), ("all_services", {}, "services"), ("storage_check", {}, "storage"),
                   ("time_check", {}, "time"), ("hotspot_status", {}, "hotspot")],
        "findings": [("boot", r"sudden", "The last shutdown was not clean (power cut or crash)."),
                     ("power", r"under-voltage", "The supply dipped below 5 V; a weak supply or battery can cause resets."),
                     ("services", r"Not running", "Some services did not come back."),
                     ("storage", r"NOT mounted|READ-ONLY|[1-9]\d* disk errors", "The SSD needs attention after the power cut."),
                     ("time", r"NOT synced", "The clock is not synced (normal offline; it may be off after power loss).")],
        "steps": ["Restart any service that did not come back (service restart).",
                  "If the SSD shows problems, follow the ssd_problem runbook.",
                  "Known cause here: the Bluetti power station went to sleep (2026-12-02). Its ECO / auto-off mode turns the AC or DC output off when the load stays low; the Pi draws only 5 to 10 W, so it can look idle. Turn ECO mode off for the output the Pi uses (in the Bluetti app or on its screen), and keep the Bluetti charged.",
                  "Otherwise: use shutdown before cutting power, and a 5 V 5 A supply or a battery that holds 5 V."]},
    "slow_box": {
        "title": "Everything is slow",
        "kw": "slow sluggish laggy busy load hang hanging freeze frozen performance",
        "checks": [("top_processes", {}, "cpu"), ("memory_report", {}, "mem"), ("recipe:io_wait_sample", {}, "io"), ("ai_status", {}, "ai"), ("fan_and_temp", {}, "temp")],
        "findings": [("mem", r"Memory is tight", "Memory is tight; the box is swapping."),
                     ("ai", r"AI model ok, busy", "The AI model is answering a question right now; Ask and admin wait their turn."),
                     ("temp", r"CPU (8\d|9\d)", "The CPU is hot and slowing down.")],
        "steps": ["If the AI is busy, wait for the answer to finish (Ask questions take 1 to 2 minutes).",
                  "If one program uses lots of CPU for a long time: recipe lower_priority, or stop_process (Confirm card).",
                  "If memory is tight: service restart prepper-routing frees about 700 MB for a while."]},
    "ask_broken": {
        "title": "Ask or Translate do not answer",
        "kw": "ask answer question ai gemma translate broken not answering error model",
        "checks": [("ai_status", {}, "ai"), ("service_status", {"service": "prepper-llm"}, "llm"), ("service_status", {"service": "prepper-llmgate"}, "gate"),
                   ("service_status", {"service": "prepper-web"}, "web"), ("memory_report", {}, "mem")],
        "findings": [("ai", r"down|not answering|queue down", "The AI model or its queue is not answering."),
                     ("llm", r"inactive|failed|activating", "The AI model service is not running."),
                     ("gate", r"inactive|failed", "The AI queue (llmgate) is not running; Ask cannot reach the model."),
                     ("web", r"inactive|failed", "The Ask backend is not running.")],
        "steps": ["Restart what is down, in this order: prepper-llm (takes about 1 minute to load), prepper-llmgate, prepper-web.",
                  "Then ask_test to confirm.",
                  "Do not change the model settings unless the person asks (house rule)."]},
    "library_broken": {
        "title": "The library (Wikipedia and books) does not open",
        "kw": "library kiwix wikipedia books zim open broken missing book",
        "checks": [("library_status", {}, "lib"), ("service_status", {"service": "prepper-kiwix"}, "svc"), ("page_check", {"path": "/library/"}, "page"), ("storage_check", {}, "ssd")],
        "findings": [("lib", r"broken", "library.xml is damaged."), ("lib", r"have no file", "Some books' files are missing."),
                     ("svc", r"inactive|failed", "The library server is not running."), ("ssd", r"NOT mounted", "The SSD with the books is not mounted.")],
        "steps": ["If the SSD is not mounted, follow ssd_problem first.",
                  "service restart prepper-kiwix, then page_check /library/.",
                  "If library.xml is damaged: restore the newest /srv/prepper/library.xml.bak-* with run cp (Confirm card), then restart prepper-kiwix."]},
    "maps_broken": {
        "title": "The map or directions do not work",
        "kw": "map maps directions route routing navigation graphhopper broken",
        "checks": [("routing_status", {}, "route"), ("map_files", {}, "files"), ("page_check", {"path": "/map.html"}, "page"), ("memory_report", {}, "mem")],
        "findings": [("route", r"not answering", "Routing is down (it needs about 2 minutes to start)."),
                     ("files", r"no pmtiles", "The map tiles file is missing."), ("page", r"answers 200", "The map page itself loads.")],
        "steps": ["service restart prepper-routing; wait 2 minutes; routing_status.", "If memory is tight, routing is often the first thing to fail."]},
    "remote_access": {
        "title": "Cannot reach the box from away (Tailscale)",
        "kw": "tailscale remote away access reach outside phone vpn admin https",
        "checks": [("tailscale_status", {}, "ts"), ("internet_check", {}, "net"), ("recipe:ts_netcheck", {}, "netcheck")],
        "findings": [("ts", r"offline|not answering", "Tailscale is not connected."), ("net", r"No internet", "No internet, so Tailscale cannot connect."),
                     ("netcheck", r"UDP: false", "UDP is blocked; Tailscale works through slower relays.")],
        "steps": ["Tailscale needs internet at both ends.", "service restart tailscaled.",
                  "Admin bot from away: https://lantern.example.ts.net (the phone must be signed in to Tailscale)."]},
    "web_page_broken": {
        "title": "A page or tile on the home page is broken",
        "kw": "page tile broken error 404 502 link web site home",
        "checks": [("web_check", {}, "web"), ("nginx_check", {}, "nginx"), ("recipe:web_not_found", {}, "404")],
        "findings": [("web", r"Not answering", "A backend behind a tile is down."), ("nginx", r"([3-9]|\d{2,}) server errors", "The web server returned several server errors recently.")],
        "steps": ["page_check with the tile's path to see the exact error.", "502 or 504 means the backend is down: restart it.",
                  "404 means a missing file or wrong link: find_by_name recipe to locate it."]},
    "clock_wrong": {
        "title": "The time or date is wrong",
        "kw": "time date clock wrong timezone hours off",
        "checks": [("time_check", {}, "time"), ("recipe:time_sync_status", {}, "sync")],
        "findings": [("time", r"NOT synced", "The clock is not synced to internet time.")],
        "steps": ["With internet it fixes itself within minutes.",
                  "Offline: set it over SSH with sudo timedatectl set-time 'YYYY-MM-DD HH:MM' (the Pi has no clock battery unless one is fitted)."]},
    "before_moving": {
        "title": "Before unplugging or moving the box",
        "kw": "move moving unplug turn off power down transport carry shutdown safely",
        "checks": [("all_services", {}, "services")],
        "findings": [],
        "steps": ["Use shutdown (Confirm card) and wait until the green light stops blinking, about 20 seconds.",
                  "Then unplug power, then the SSD if needed.",
                  "After power-on, run the after_power_cut runbook."]},
    "weekly_checkup": {
        "title": "Weekly check-up",
        "kw": "weekly checkup check-up maintenance routine everything health review",
        "checks": [("doctor", {}, "doctor"), ("storage_check", {}, "storage"), ("power_check", {}, "power"), ("boot_history", {}, "boots"),
                   ("cleanup_candidates", {}, "cleanup"), ("updates_available", {}, "updates"),
                   ("ssd_smart", {}, "smart")],
        "findings": [("doctor", r"problem", "doctor found problems; fix those first."), ("storage", r"[1-9]\d* disk errors|READ-ONLY|NOT mounted", "The SSD needs attention."),
                     ("power", r"under-voltage", "Power dipped since boot."), ("boots", r"sudden", "There was an unclean shutdown."),
                     ("updates", r"[1-9]\d* security", "Security updates are waiting (install when online, over SSH)."),
                     ("smart", r"WARNING", "The SSD's own health readings show a problem (see ssd_smart).")],
        "steps": ["Fix anything doctor lists.", "Install updates when online (recipe pkg_upgrade, sudo over SSH)."]},
}


def _call_check(tool, args):
    if tool.startswith("recipe:"):
        if not RC:
            return {"summary": "recipes not installed"}
        return RC.run(tool.split(":", 1)[1], (args or {}).get("params") or {})
    if tool not in H.CATALOG or H.CATALOG[tool][1] != "look":
        return {"summary": f"{tool} is not a look-only helper; not run from a runbook"}
    return H.call(tool, args)


def _flat(res):
    if isinstance(res, dict) and "output" in res:
        # A recipe: match on what the command printed, not on the command line itself.
        import re as _re
        m = _re.search(r"exit (\d+)", str(res.get("summary", "")))
        return f"exit {m.group(1) if m else '?'} | " + " | ".join(map(str, res.get("output", [])))
    if isinstance(res, dict):
        parts = [str(res.get("summary", ""))]
        for k, v in res.items():
            if k != "summary":
                parts.append(" | ".join(map(str, v)) if isinstance(v, list) else str(v))
        return " | ".join(parts)
    return str(res)


def runbook(args):
    name = (args.get("name") or "").strip()
    rb = RUNBOOKS.get(name)
    if not rb:
        return {"summary": "Unknown runbook. Known: " + ", ".join(RUNBOOKS)}
    results, texts = [], {}
    for tool, a, label in rb["checks"]:
        try:
            r = _call_check(tool, a)
        except Exception as ex:
            r = {"summary": f"check failed: {type(ex).__name__}: {ex}"}
        texts[label] = _flat(r)
        results.append(f"{label}: {str(r.get('summary', ''))[:200]}")
    found = [msg for label, rx, msg in rb["findings"] if label in texts and re.search(rx, texts[label], re.I | re.M)]
    return {"summary": f"Runbook '{rb['title']}': ran {len(results)} checks, {len(found)} findings.",
            "findings": found or ["The checks found none of the known problems for this runbook. Read the check results."],
            "checks": results, "next_steps": rb["steps"]}


def list_runbooks(args=None):
    return {"summary": f"{len(RUNBOOKS)} runbooks.", "runbooks": [f"{k}: {v['title']}" for k, v in RUNBOOKS.items()]}


def runbook_catalog():
    return {k: (v["title"], v["kw"]) for k, v in RUNBOOKS.items()}


# ---------------- supplies index (offline, from OpenStreetMap) ----------------

SUPPLIES_JSON = Path("/srv/prepper/web/supplies/supplies.json")
SUPPLY_NOTES = Path("/srv/prepper/supplies/notes.json")
_STOP = {"a", "an", "the", "and", "or", "of", "for", "to", "i", "need", "some", "where", "can", "get", "buy", "find", "my", "me",
         "near", "nearest", "closest", "in", "at", "is", "are", "there", "any", "place", "places", "store", "stores", "around", "from", "we", "who", "sells", "sell"}


def _sw(s):
    return [re.sub(r"(es|s)$", "", re.sub(r"ies$", "y", w)) for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 1 and w not in _STOP]


def _miles(a, b):
    import math
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def _supplies():
    import json
    return json.loads(SUPPLIES_JSON.read_text())


def find_supplies(args):
    """Which kinds of place usually have an item, and the nearest ones, from the offline Supplies index."""
    q = (args.get("item") or args.get("query") or "").strip()
    near = (args.get("near") or "Example County").strip()
    n = max(1, min(int(args.get("count") or 6), 15))
    try:
        D = _supplies()
    except Exception as ex:
        return {"summary": f"The Supplies index could not be read ({type(ex).__name__}). Rebuild: python3 /srv/prepper/supplies/build_supplies.py"}
    town = next((t for t in D["towns"] if t[0].lower() == near.lower()), None) or \
        next((t for t in D["towns"] if near.lower() in t[0].lower()), None) or D["towns"][0]
    qw = _sw(q)
    cats, labels = [], []
    if qw:
        scored = []
        for it in D["items"]:
            iw = _sw(it["label"] + " " + it["words"])
            s = sum(2 if w in iw else (1 if len(w) >= 3 and any(x.startswith(w) for x in iw) else 0) for w in qw)
            if s:
                scored.append((s, it))
        scored.sort(key=lambda x: -x[0])
        for s, it in scored[:3]:
            if s >= scored[0][0] - 1:
                labels.append(it["label"])
                cats += [c for c in it["cats"] if c not in cats]
        # kinds of place ("fire station", "laundromat") are items too, built from supplies_data.CAT_WORDS
    wn = lambda t: " " + " ".join(re.findall(r"[a-z0-9]+", t.lower().replace("'", "").replace("\u2019", "")))
    ql = wn(q)
    nm = lambda p: len(ql) >= 4 and ql in wn(p[1])   # whole-word start, so "ammo" does not match "A&M Motor"
    hits = [p for p in D["places"] if set(p[2]) & set(cats) or nm(p)]
    if not hits:
        return {"summary": f"The Supplies index has no kind of place matched to '{q}'. Try a simpler word (e.g. insulin, propane, tarp).",
                "page": "http://10.42.0.1/supplies/"}
    hits.sort(key=lambda p: _miles((town[1], town[2]), (p[3], p[4])))
    # Best kinds of place first: the nearest few of the top kind, then the nearest of each other kind, then any name matches.
    pick = sorted([p for p in hits if nm(p)], key=lambda p: ql + " " not in wn(p[1]) + " ")[:n]   # a store asked for by name comes first
    for i, c in enumerate(cats):
        want = (n // 2 if i == 0 else 1) or 1
        pick += [p for p in hits if c in p[2] and p not in pick][:want]
    pick += [p for p in hits if p not in pick]
    named = sorted([p for p in pick[:n] if nm(p)], key=lambda p: (ql + " " not in wn(p[1]) + " ", _miles((town[1], town[2]), (p[3], p[4]))))
    pick = named + sorted([p for p in pick[:n] if p not in named], key=lambda p: _miles((town[1], town[2]), (p[3], p[4])))
    notes = D.get("notes", {})
    out = []
    for p in pick:
        pid, name, pc, lat, lon, street, city, phone, hours = p[:9]
        line = f"{name} ({pid}): {_miles((town[1], town[2]), (lat, lon)):.1f} mi from {town[0]}"
        line += ", " + ", ".join(x for x in (street, city) if x) if (street or city) else ""
        line += f"; kinds: {', '.join(D['cats'][c]['label'] for c in pc)}"
        if phone:
            line += f"; phone {phone}"
        if hours:
            line += f"; hours (may be old) {hours}"
        for nt in notes.get(pid, []):
            line += f"; owner's note {nt['when']}: {nt['text']}"
        out.append(line)
    usually = "; ".join(f"{D['cats'][c]['label']} (usually: {D['cats'][c]['has']})" for c in cats[:4])
    return {"summary": f"{len(hits)} places for '{q}'" + (f" (matched {', '.join(labels)})" if labels else "") +
            f", nearest to {town[0]} first. This is the kind of store from OpenStreetMap, not what is in stock today: call ahead if phones work.",
            "usually_found_at": usually, "places": out,
            "page": f"http://10.42.0.1/supplies/?q={urllib.parse.quote(q)}"}


def _resolve_place(D, place):
    place = (place or "").strip()
    byid = {p[0]: p for p in D["places"]}
    if place in byid:
        return byid[place], None
    m = [p for p in D["places"] if place.lower() and place.lower() in p[1].lower()]
    exact = [p for p in m if p[1].lower() == place.lower()]
    m = exact or m
    if len(m) == 1:
        return m[0], None
    if not m:
        return None, f"No place in the Supplies index is called '{place}'. Use find_supplies first and pass the id in brackets."
    return None, "More than one place matches: " + "; ".join(f"{p[1]} ({p[0]}, {p[6] or p[5] or 'no address'})" for p in m[:6]) + ". Pass the id."


def _save_notes(notes, D):
    import json
    import time
    for path, data in ((SUPPLY_NOTES, notes), (SUPPLIES_JSON, {**D, "notes": notes})):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1 if path == SUPPLY_NOTES else None, separators=None if path == SUPPLY_NOTES else (",", ":"), ensure_ascii=False))
        tmp.replace(path)
    return time.strftime("%Y-%m-%d")


def add_supply_note(args):
    """Add the owner's note to one place on the Supplies page (e.g. 'has a generator', 'closed since the quake')."""
    import json
    import time
    text = " ".join((args.get("text") or "").split())[:300]
    if not text:
        return {"summary": "Give the note text."}
    D = _supplies()
    p, err = _resolve_place(D, args.get("place"))
    if err:
        return {"summary": err}
    notes = json.loads(SUPPLY_NOTES.read_text()) if SUPPLY_NOTES.exists() else {}
    notes.setdefault(p[0], []).append({"when": time.strftime("%Y-%m-%d"), "text": text})
    _save_notes(notes, D)
    return {"summary": f"Note added to {p[1]} ({p[0]}): \"{text}\". It shows on the Supplies page now, marked Note."}


def remove_supply_note(args):
    """Remove the owner's notes from one place on the Supplies page (all of them, or ones containing 'match')."""
    import json
    D = _supplies()
    p, err = _resolve_place(D, args.get("place"))
    if err:
        return {"summary": err}
    notes = json.loads(SUPPLY_NOTES.read_text()) if SUPPLY_NOTES.exists() else {}
    old = notes.get(p[0], [])
    match = (args.get("match") or "").lower()
    keep = [n for n in old if match and match not in n["text"].lower()]
    if len(keep) == len(old):
        return {"summary": f"{p[1]} has no notes" + (f" containing '{match}'." if match and old else ".")}
    if keep:
        notes[p[0]] = keep
    else:
        notes.pop(p[0], None)
    _save_notes(notes, D)
    return {"summary": f"Removed {len(old) - len(keep)} note(s) from {p[1]}; {len(keep)} left."}


SUPPLY_EXTRA = Path("/srv/prepper/supplies/extra_places.json")


def _rebuild_supplies():
    r = subprocess.run(["python3", "/srv/prepper/supplies/build_supplies.py"], capture_output=True, text=True, timeout=120)
    return r.returncode == 0, (r.stdout or r.stderr).strip().splitlines()[:1]


def add_supply_place(args):
    """Add a store or service that OpenStreetMap is missing to the Supplies page, placed by its street address."""
    import json
    import sys
    import time
    name = " ".join((args.get("name") or "").split())[:120]
    address = " ".join((args.get("address") or "").split())[:160]
    city = " ".join((args.get("city") or "").split())[:60]
    D = _supplies()
    want = args.get("kinds") or []
    if isinstance(want, str):
        want = re.split(r"\s*[,;/]\s*|\s+and\s+", want)
    cats = []
    for w in want:
        wl = w.strip().lower()
        k = wl if wl in D["cats"] else next((k for k, c in D["cats"].items() if wl and (wl in c["label"].lower() or c["label"].lower().startswith(wl))), None)
        if k and k not in cats:
            cats.append(k)
    if not name or not cats:
        return {"summary": "Give the place name and its kinds. Kinds: " + ", ".join(f"{k} ({c['label']})" for k, c in D["cats"].items())}
    lat, lon, how = args.get("lat"), args.get("lon"), "given"
    if lat is None or lon is None:
        sys.path.insert(0, "/srv/prepper/supplies")
        import build_addresses
        hit = build_addresses.lookup(address, city) or build_addresses.lookup(address)
        if not hit:
            return {"summary": f"Could not find '{address}' {city} in the offline address list. Give a street number and street name (e.g. 1411 North Davis Road), or lat and lon."}
        lat, lon, how = hit
    lat, lon = float(lat), float(lon)
    if not (35.5 <= lat <= 37.7 and -123 <= lon <= -120.5):
        return {"summary": "That point is outside the Supplies area (about 40 miles around Example County)."}
    extra = json.loads(SUPPLY_EXTRA.read_text()) if SUPPLY_EXTRA.exists() else []
    nid = "x" + str(max([int(e["id"][1:]) for e in extra if e["id"][1:].isdigit()] + [0]) + 1)
    extra.append({"id": nid, "name": name, "cats": cats, "lat": round(lat, 6), "lon": round(lon, 6), "street": address, "city": city,
                  "phone": (args.get("phone") or "")[:40], "hours": (args.get("hours") or "")[:120], "website": (args.get("website") or "")[:200],
                  "added": time.strftime("%Y-%m-%d"), "source": (args.get("source") or "owner")[:160]})
    tmp = SUPPLY_EXTRA.with_suffix(".tmp")
    tmp.write_text(json.dumps(extra, indent=1, ensure_ascii=False))
    tmp.replace(SUPPLY_EXTRA)
    ok, out = _rebuild_supplies()
    return {"summary": f"Added {name} ({nid}) as {', '.join(D['cats'][c]['label'] for c in cats)} at {address} {city} "
                       f"(map point {lat:.5f}, {lon:.5f}, {how}). " + ("The Supplies page is rebuilt." if ok else f"Rebuild failed: {out}")}


def remove_supply_place(args):
    """Remove a place the owner added (id starting with x) from the Supplies page."""
    import json
    pid = (args.get("place") or "").strip()
    extra = json.loads(SUPPLY_EXTRA.read_text()) if SUPPLY_EXTRA.exists() else []
    keep = [e for e in extra if e["id"] != pid and e["name"].lower() != pid.lower()]
    if len(keep) == len(extra):
        return {"summary": f"No owner-added place '{pid}'. Only places the owner added (ids x1, x2...) can be removed: " +
                           ", ".join(f"{e['name']} ({e['id']})" for e in extra)}
    tmp = SUPPLY_EXTRA.with_suffix(".tmp")
    tmp.write_text(json.dumps(keep, indent=1, ensure_ascii=False))
    tmp.replace(SUPPLY_EXTRA)
    ok, out = _rebuild_supplies()
    return {"summary": f"Removed {len(extra) - len(keep)} owner-added place(s). " + ("The Supplies page is rebuilt." if ok else f"Rebuild failed: {out}")}


def list_supply_notes(args=None):
    import json
    notes = json.loads(SUPPLY_NOTES.read_text()) if SUPPLY_NOTES.exists() else {}
    if not notes:
        return {"summary": "No owner's notes on the Supplies page yet."}
    names = {p[0]: p[1] for p in _supplies()["places"]}
    return {"summary": f"{sum(len(v) for v in notes.values())} notes on {len(notes)} places.",
            "notes": [f"{names.get(k, k)} ({k}) {n['when']}: {n['text']}" for k, v in notes.items() for n in v]}


# ---------------- registration ----------------

def _p(props=None, required=None):
    return {"type": "object", "properties": props or {}, **({"required": required} if required else {})}


NEW = {
    "man_lookup": (man_lookup, "look", "Read the part of an installed manual (man page) about a topic, e.g. command=nmcli topic='wifi hotspot'.",
                   _p({"command": {"type": "string"}, "topic": {"type": "string"}}, ["command"]), "manual man page option flag how documentation command help usage"),
    "tech_search": (tech_search, "look", "Search the offline technical books (ArchWiki, Server Fault, Unix & Linux, Ask Ubuntu, Super User, Raspberry Pi Q&A, man pages) for an error or how-to.",
                    _p({"query": {"type": "string"}, "count": {"type": "integer"}}, ["query"]), "error message how fix fixing mean means meaning what wiki archwiki serverfault stackexchange linux technical documentation docs troubleshoot 502 gateway warning explain"),
    "tech_read": (tech_read, "look", "Read one article from tech_search or library_search, trimmed to the parts about 'focus'.",
                  _p({"path": {"type": "string"}, "focus": {"type": "string"}}, ["path"]), "read article page open wiki answer"),
    "owners_manual": (owners_manual, "look", "Search the Lantern Owner's Manual (how this box is set up, used and fixed).",
                      _p({"query": {"type": "string"}}, ["query"]), "owner owners manual lantern how use setup instructions guide"),
                     "find_supplies": (find_supplies, "look", "Where to get an item locally (medicine, water, fuel, propane, parts, tools, food): kinds of place that usually have it and the nearest ones, from the offline Supplies index (OpenStreetMap, not live stock).",
                      _p({"item": {"type": "string"}, "near": {"type": "string", "description": "town, default Example County"}, "count": {"type": "integer"}}, ["item"]),
                      "supplies supply where buy get find near nearest store shop pharmacy medicine insulin propane fuel gas hardware parts tools water food grocery feed generator battery local area"),
    "add_supply_note": (add_supply_note, "risky", "Add the owner's note to a place on the Supplies page (e.g. 'has generator power', 'closed'). Pass the place id from find_supplies.",
                        _p({"place": {"type": "string"}, "text": {"type": "string"}}, ["place", "text"]), "supplies note add mark place store closed open has stock"),
    "remove_supply_note": (remove_supply_note, "risky", "Remove the owner's notes from a place on the Supplies page.",
                           _p({"place": {"type": "string"}, "match": {"type": "string"}}, ["place"]), "supplies note remove delete clear place"),
    "add_supply_place": (add_supply_place, "risky", "Add a store or service the map is missing to the Supplies page, placed by street address (offline lookup). kinds: e.g. guns, outdoor, pharmacy, hardware.",
                         _p({"name": {"type": "string"}, "kinds": {"type": "array", "items": {"type": "string"}}, "address": {"type": "string"}, "city": {"type": "string"},
                             "phone": {"type": "string"}, "hours": {"type": "string"}, "source": {"type": "string"}}, ["name", "kinds", "address"]),
                         "supplies add place store shop missing not listed new location address"),
    "remove_supply_place": (remove_supply_place, "risky", "Remove a place the owner added (id x1, x2...) from the Supplies page.",
                            _p({"place": {"type": "string"}}, ["place"]), "supplies remove place store owner added delete"),
    "list_supply_notes": (list_supply_notes, "look", "List the owner's notes on the Supplies page.", _p(), "supplies notes list show"),
    "package_docs": (package_docs, "look", "README and doc files a package installed in /usr/share/doc.",
                     _p({"package": {"type": "string"}}, ["package"]), "readme docs documentation package"),
    "runbook": (runbook, "look", "Run a step-by-step check for a common problem (all checks read only) and get findings plus fixes in order. list_runbooks shows the names.",
                _p({"name": {"type": "string", "enum": list(RUNBOOKS)}}, ["name"]), "runbook troubleshoot problem broken fix steps diagnose guide"),
    "list_runbooks": (list_runbooks, "look", "List the runbooks for common problems.", _p(), "runbook runbooks list problems troubleshoot"),
}


def register(catalog):
    for k, v in NEW.items():
        catalog.setdefault(k, v)
