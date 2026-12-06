"""Lantern admin recipes, stage 3: ready-made commands taken from the installed manuals.

Each recipe is one command from a package's man page (or --help), with typed, checked parameters.
The admin bot runs them through one tool, `recipe`. verify_against_manuals() checks that every
option and subcommand a recipe uses appears in the manual installed on this Pi.

risk: look (read only), safe (small, reversible), risky (Confirm card), root (needs sudo: the bot
does not run it; it tells the person the exact command to run over SSH).
"""
import os
import re
import shlex
import shutil
import subprocess
import time

ENV_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
NGINX_LOG = "/var/log/nginx/access.log"

# ---------- parameter types ----------
READ_ROOTS = ("/srv", "/home/BOX_USER", "/var/log", "/etc", "/tmp", "/usr", "/opt", "/boot/firmware")
SECRET = re.compile(r"(\.ssh|prepper-agent\.env|shadow|gshadow|sudoers|id_rsa|id_ed25519|\.env$|private|secret|\.key$)", re.I)


def _path(v):
    v = str(v).strip()
    if not v.startswith("/") or ".." in v or "\0" in v:
        raise ValueError("give a full path like /srv/prepper/...")
    real = os.path.realpath(v)
    if not real.startswith(READ_ROOTS) and not v.startswith(READ_ROOTS):
        raise ValueError("path must be under " + ", ".join(READ_ROOTS))
    if SECRET.search(v) or SECRET.search(real):
        raise ValueError("that file holds passwords or keys; the admin bot does not read it")
    return v


def _re(pattern, msg):
    rx = re.compile(pattern)

    def check(v):
        v = str(v).strip()
        if not rx.fullmatch(v):
            raise ValueError(msg)
        return v
    return check


def _int(lo, hi):
    def check(v):
        n = int(v)
        if not lo <= n <= hi:
            raise ValueError(f"number from {lo} to {hi}")
        return str(n)
    return check


UNIT_ALIASES = {"web": "nginx", "ask": "prepper-web", "library": "prepper-kiwix", "kiwix": "prepper-kiwix", "ai": "prepper-llm",
                "gemma": "prepper-llm", "llm": "prepper-llm", "queue": "prepper-llmgate", "routing": "prepper-routing",
                "maps": "prepper-routing", "wifi": "prepper-wifi", "hotspot": "prepper-wifi", "firewall": "prepper-firewall",
                "admin": "prepper-agent", "tailscale": "tailscaled"}


def _unit(v):
    v = str(v).strip()
    v = UNIT_ALIASES.get(v.lower(), v)
    if not re.fullmatch(r"[A-Za-z0-9@._-]{1,64}", v):
        raise ValueError("service name like nginx or prepper-llm")
    return v


T = {
    "unit": (_unit, "service name, e.g. nginx, prepper-llm"),
    "path": (_path, "full path under /srv, /home/BOX_USER, /var/log, /etc or /tmp"),
    "dir": (_path, "folder, full path"),
    "host": (_re(r"[A-Za-z0-9][A-Za-z0-9.-]{0,99}|\d{1,3}(\.\d{1,3}){3}", "host name or IPv4 address"), "host name or IP"),
    "ip": (_re(r"\d{1,3}(\.\d{1,3}){3}", "IPv4 address like 10.42.0.1"), "IPv4 address"),
    "url": (_re(r"https?://[A-Za-z0-9.:/_%?&=~+-]{1,200}", "http:// or https:// address"), "web address"),
    "port": (_int(1, 65535), "port number"),
    "lines": (_int(5, 300), "how many lines"),
    "pid": (_int(2, 4194304), "process id from top_processes or ps"),
    "hours": (_int(1, 720), "hours back"),
    "text": (_re(r"[A-Za-z0-9][A-Za-z0-9 ._:@/+()'-]{0,59}", "plain words or a name, no leading dash"), "text to look for"),
    "since": (_re(r"-?\d{1,3}(min|m|h|d)|today|yesterday|\d{4}-\d\d-\d\d( \d\d:\d\d(:\d\d)?)?", "like -2h, -30min, today, yesterday or 2026-12-04 10:00"), "time like -2h, today, 2026-12-04 10:00"),
    "iface": (_re(r"eth0|wlan0|tailscale0|lo", "eth0, wlan0, tailscale0 or lo"), "network interface"),
    "pkg": (_re(r"[a-z0-9][a-z0-9.+-]{0,60}", "Debian package name"), "package name"),
    "dev": (_re(r"/dev/(sd[a-z]\d?|mmcblk0(p\d)?|nvme0n1(p\d)?)", "/dev/sda, /dev/sda1, /dev/mmcblk0p2"), "disk device"),
    "conn": (_re(r"[A-Za-z0-9 ._-]{1,60}", "connection name from nm_connections"), "NetworkManager connection name"),
    "zim": (_re(r"[A-Za-z0-9._-]{1,120}\.zim", "ZIM file name like wikipedia_en_all_maxi_2026-08.zim"), "ZIM file name"),
    "peer": (_re(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}", "Tailscale device name"), "Tailscale device name"),
    "user": (_re(r"[a-z_][a-z0-9_-]{0,31}", "user name"), "user name"),
}


class R:
    def __init__(self, name, pkg, man, risk, desc, kw, cmd, params=None, shell=False, timeout=60, why=""):
        self.name, self.pkg, self.man, self.risk, self.desc, self.kw = name, pkg, man, risk, desc, kw
        self.cmd, self.params, self.shell, self.timeout, self.why = cmd, params or {}, shell, timeout, why


# ---------- the recipes ----------
# cmd: a list (run directly) or a string (bash, with every {param} shell-quoted).
# params: name -> (type, required?, default)

RECIPES = [
    # ---- systemd: systemctl(1), systemd-analyze(1), systemd-cgtop(1), loginctl(1), hostnamectl(1), timedatectl(1)
    R("svc_failed", "systemd", "systemctl", "look", "Services that have failed since boot.", "failed service crash broken units",
      ["systemctl", "--failed", "--no-pager", "--legend=no"]),
    R("svc_running", "systemd", "systemctl", "look", "All running services.", "running services list units",
      ["systemctl", "list-units", "--type=service", "--state=running", "--no-pager", "--legend=no"]),
    R("svc_unit_file", "systemd", "systemctl", "look", "Show a service's unit file and drop-ins (how it is started).", "unit file config service start command execstart",
      ["systemctl", "cat", "--no-pager", "{unit}"], {"unit": ("unit", True, None)}),
    R("svc_properties", "systemd", "systemctl", "look", "Key properties of a service: state, restarts, memory, CPU, main PID, exit status.", "service memory cpu pid restarts exit status",
      ["systemctl", "show", "{unit}", "--no-pager", "-p", "ActiveState,SubState,Result,NRestarts,MainPID,ExecMainStatus,MemoryCurrent,MemoryPeak,CPUUsageNSec,ActiveEnterTimestamp,Restart,User"],
      {"unit": ("unit", True, None)}),
    R("svc_dependencies", "systemd", "systemctl", "look", "What a service needs before it can start.", "dependencies depends needs requires after start order",
      ["systemctl", "list-dependencies", "--no-pager", "{unit}"], {"unit": ("unit", True, None)}),
    R("svc_enabled", "systemd", "systemctl", "look", "Will a service start by itself at boot?", "enabled boot autostart start startup disabled",
      ["systemctl", "is-enabled", "{unit}"], {"unit": ("unit", True, None)}),
    R("svc_timers", "systemd", "systemctl", "look", "Scheduled timers: next and last run.", "timer timers schedule scheduled next",
      ["systemctl", "list-timers", "--all", "--no-pager"]),
    R("svc_memory_by_service", "systemd", "systemd-cgtop", "look", "Memory and CPU used by each service (cgroup view).", "memory cpu per service usage hog cgroup",
      ["systemd-cgtop", "-b", "-n", "1", "-m", "--depth=2"], timeout=20),
    R("boot_time", "systemd", "systemd-analyze", "look", "How long the last boot took.", "boot startup slow time took",
      ["systemd-analyze", "time"]),
    R("boot_blame", "systemd", "systemd-analyze", "look", "Which services made boot slow.", "boot slow startup blame which",
      "systemd-analyze blame --no-pager | head -25"),
    R("boot_critical_chain", "systemd", "systemd-analyze", "look", "The chain of services that held up boot.", "boot chain critical slow startup waiting",
      ["systemd-analyze", "critical-chain", "--no-pager"]),
    R("svc_verify_unit", "systemd", "systemd-analyze", "look", "Check a service's unit file for mistakes.", "unit file verify check mistake syntax",
      "systemd-analyze verify \"$(systemctl show -P FragmentPath {unit})\" 2>&1 | head -30", {"unit": ("unit", True, None)}),
    R("login_sessions", "systemd", "loginctl", "look", "Who is logged in (SSH or console).", "logged login who ssh session users",
      ["loginctl", "list-sessions", "--no-pager"]),
    R("host_info", "systemd", "hostnamectl", "look", "Host name, OS version, kernel, hardware model.", "hostname os version kernel model debian hardware",
      ["hostnamectl"]),
    R("time_sync_status", "systemd", "timedatectl", "look", "Details of internet time sync (server, offset, last sync).", "time ntp sync clock server offset drift",
      ["timedatectl", "timesync-status"]),

    # ---- journalctl(1)
    R("log_since", "systemd", "journalctl", "look", "A service's log since a time (e.g. -2h, today).", "log logs since today hour journal history",
      "journalctl -u {unit} --since {since} --no-pager -q -o short | tail -n {lines}", {"unit": ("unit", True, None), "since": ("since", False, "-2h"), "lines": ("lines", False, "60")}),
    R("log_search", "systemd", "journalctl", "look", "Search a service's log (or all logs) for words.", "search log logs grep find word message",
      "journalctl {unitflag} -g {text} --no-pager -q -o short --since {since} | tail -n 40", {"text": ("text", True, None), "unit": ("unit", False, ""), "since": ("since", False, "-7d")}),
    R("log_warnings_this_boot", "systemd", "journalctl", "look", "Warnings and errors from every service since boot.", "warnings errors boot all problems",
      "journalctl -b -p warning --no-pager -q -o short | grep -v -E 'Refused connection|debugfs is deprecated' | tail -n 60"),
    R("log_previous_boot_end", "systemd", "journalctl", "look", "The last log lines before the previous shutdown or crash.", "crash shutdown power cut before reboot previous last",
      ["journalctl", "-b", "-1", "-n", "40", "--no-pager", "-q", "-o", "short"]),
    R("log_kernel_this_boot", "systemd", "journalctl", "look", "Kernel messages since boot (hardware, drivers, USB, disks).", "kernel hardware driver usb disk dmesg",
      "journalctl -k -b --no-pager -q -o short | tail -n 60"),
    R("log_disk_usage", "systemd", "journalctl", "look", "Space the system logs take.", "log logs journal space size disk",
      ["journalctl", "--disk-usage"]),
    R("log_shrink", "systemd", "journalctl", "root", "Shrink the system logs to 200 MB.", "log logs shrink vacuum free space journal clean",
      "sudo journalctl --vacuum-size=200M", why="Frees space used by old logs. Safe; only old log lines go."),

    # ---- NetworkManager: nmcli(1)
    R("nm_overview", "network-manager", "nmcli", "look", "NetworkManager overview: connectivity, Wi-Fi radio, networking on/off.", "network networkmanager connectivity wifi radio state",
      ["nmcli", "general", "status"]),
    R("nm_devices", "network-manager", "nmcli", "look", "Network devices (ethernet, Wi-Fi, Tailscale) and their state.", "device devices interface eth0 wlan0 connected disconnected",
      ["nmcli", "device", "status"]),
    R("nm_device_detail", "network-manager", "nmcli", "look", "Addresses, gateway and DNS of one network device.", "device detail address gateway dns ip eth0 wlan0",
      ["nmcli", "device", "show", "{iface}"], {"iface": ("iface", True, None)}),
    R("nm_connections", "network-manager", "nmcli", "look", "Saved network connections (hotspot, ethernet, home Wi-Fi).", "connection connections saved profile hotspot wifi",
      ["nmcli", "connection", "show"]),
    R("nm_connection_detail", "network-manager", "nmcli", "look", "Settings of one saved connection (secrets hidden).", "connection settings profile hotspot band channel",
      ["nmcli", "-f", "connection,ipv4,802-11-wireless", "connection", "show", "{conn}"], {"conn": ("conn", True, "prepper-hotspot")}),
    R("nm_radio", "network-manager", "nmcli", "look", "Is the Wi-Fi radio switched on?", "wifi radio on off switched disabled",
      ["nmcli", "radio"]),
    R("wifi_nearby", "network-manager", "nmcli", "look", "Wi-Fi networks nearby and their channels (helps pick a quiet hotspot channel).", "nearby wifi networks channel interference scan neighbours",
      ["nmcli", "-f", "SSID,CHAN,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "no"]),
    R("hotspot_start", "network-manager", "nmcli", "root", "Start the hotspot by hand.", "hotspot start up bring wifi down",
      "sudo nmcli connection up prepper-hotspot", why="The Wi-Fi watchdog normally does this within a minute. Use only if it is stuck."),

    # ---- iw(8), rfkill(8)
    R("wifi_link_info", "iw", "iw", "look", "Hotspot radio: mode, channel, width, transmit power.", "wifi channel power mode ap radio width",
      ["iw", "dev", "wlan0", "info"]),
    R("wifi_station_detail", "iw", "iw", "look", "Each hotspot device's signal, speed and data sent.", "wifi signal speed station device bitrate",
      "iw dev wlan0 station dump | grep -E 'Station|signal:|tx bitrate|rx bitrate|connected time|inactive time'"),
    R("wifi_country", "iw", "iw", "look", "Wi-Fi country (regulatory domain): sets allowed channels and power.", "country regulatory domain channels region",
      ["iw", "reg", "get"]),
    R("radio_blocks", "util-linux", "rfkill", "look", "Is Wi-Fi or Bluetooth blocked by software or a switch?", "blocked rfkill wifi bluetooth radio off",
      ["rfkill", "list"]),
    R("radio_unblock_wifi", "util-linux", "rfkill", "root", "Unblock the Wi-Fi radio.", "unblock rfkill wifi radio blocked",
      "sudo rfkill unblock wifi", why="Use when radio_blocks shows Wi-Fi soft blocked."),

    # ---- iproute2: ip(8), ss(8)
    R("ip_addresses", "iproute2", "ip", "look", "IP addresses of every interface.", "ip address addresses interface",
      ["ip", "-brief", "address"]),
    R("ip_link_stats", "iproute2", "ip", "look", "Traffic and error counters of one interface.", "traffic errors dropped packets counters bytes",
      ["ip", "-s", "link", "show", "{iface}"], {"iface": ("iface", True, "eth0")}),
    R("ip_routes", "iproute2", "ip", "look", "Routing table (default gateway).", "route routes gateway default routing table",
      ["ip", "route"]),
    R("ip_route_to", "iproute2", "ip", "look", "Which interface and gateway the Pi uses to reach an address.", "route path which interface reach",
      ["ip", "route", "get", "{ip}"], {"ip": ("ip", True, "1.1.1.1")}),
    R("ip_neighbours", "iproute2", "ip", "look", "Devices the Pi has seen on each network (ARP table).", "neighbours neighbors arp devices lan seen",
      ["ip", "neigh"]),
    R("sockets_listening", "iproute2", "ss", "look", "Listening TCP and UDP ports with the program (own programs only).", "listening ports open sockets program",
      ["ss", "-ltunp"]),
    R("sockets_established", "iproute2", "ss", "look", "Current TCP connections.", "connections established tcp who connected",
      ["ss", "-tn", "state", "established"]),
    R("sockets_summary", "iproute2", "ss", "look", "Count of open connections by type.", "connections count summary sockets",
      ["ss", "-s"]),
    R("sockets_on_port", "iproute2", "ss", "look", "Connections on one port.", "port connections who using",
      ["ss", "-tan", "(", "sport", "=", ":{port}", "or", "dport", "=", ":{port}", ")"], {"port": ("port", True, None)}),

    # ---- iputils ping(8), bind9 dig(1) and host(1)
    R("ping_host", "iputils-ping", "ping", "look", "Ping a host 4 times (loss and delay).", "ping reach reachable latency loss host",
      ["ping", "-c", "4", "-W", "2", "{host}"], {"host": ("host", True, "1.1.1.1")}, timeout=20),
    R("ping_router", "iputils-ping", "ping", "look", "Ping the home router (default gateway).", "ping router gateway home lan reach",
      "gw=$(ip route show default | awk '{print $3; exit}'); [ -n \"$gw\" ] && ping -c 3 -W 2 \"$gw\" || echo 'no default gateway: ethernet unplugged or router off'", timeout=20),
    R("dns_lookup", "bind9-dnsutils", "dig", "look", "Look up a name (short answer).", "dns lookup resolve name address",
      ["dig", "+short", "+time=3", "+tries=1", "{host}"], {"host": ("host", True, "download.kiwix.org")}, timeout=15),
    R("dns_lookup_at", "bind9-dnsutils", "dig", "look", "Look up a name at a chosen DNS server (e.g. 10.42.0.1 hotspot, 1.1.1.1).", "dns server lookup resolve hotspot",
      ["dig", "@{ip}", "+short", "+time=2", "+tries=1", "{host}"], {"ip": ("ip", True, "10.42.0.1"), "host": ("host", True, "lantern")}, timeout=15),
    R("dns_reverse", "bind9-host", "host", "look", "Name of an IP address.", "reverse dns name ip whose",
      ["host", "-W", "3", "{ip}"], {"ip": ("ip", True, None)}, timeout=15),

    # ---- curl(1), wget(1)
    R("http_headers", "curl", "curl", "look", "Fetch only the headers of a web address (status, redirect, server).", "http headers status redirect web url",
      ["curl", "-sS", "-I", "-m", "15", "{url}"], {"url": ("url", True, "http://127.0.0.1/")}, timeout=20),
    R("http_timing", "curl", "curl", "look", "Time each step of loading a web address (DNS, connect, first byte, total).", "slow page timing load time web speed",
      ["curl", "-sS", "-o", "/dev/null", "-m", "30", "-w", "code %{http_code}  dns %{time_namelookup}s  connect %{time_connect}s  first byte %{time_starttransfer}s  total %{time_total}s  size %{size_download} bytes\n", "{url}"],
      {"url": ("url", True, "http://127.0.0.1/")}, timeout=35),
    R("http_spider", "wget", "wget", "look", "Check a web address exists without downloading it.", "check link exists url download test",
      ["wget", "--spider", "-S", "-T", "15", "-t", "1", "{url}"], {"url": ("url", True, None)}, timeout=20),

    # ---- coreutils, findutils, grep, file, util-linux namei
    R("disk_free_all", "coreutils", "df", "look", "Free space on every real disk, with filesystem type.", "disk free space df filesystem full",
      ["df", "-hT", "-x", "tmpfs", "-x", "devtmpfs", "-x", "efivarfs"]),
    R("disk_inodes", "coreutils", "df", "look", "Free file slots (inodes); a disk can be 'full' with space left.", "inodes full files slots",
      ["df", "-i", "-x", "tmpfs", "-x", "devtmpfs"]),
    R("folder_sizes", "coreutils", "du", "look", "Size of each folder inside a folder, biggest last.", "folder sizes space usage biggest du",
      "du -xh --max-depth=1 {dir} 2>/dev/null | sort -h | tail -n 25", {"dir": ("dir", True, "/srv/prepper-data")}, timeout=300),
    R("file_info", "coreutils", "stat", "look", "Owner, permissions, size and dates of a file or folder.", "owner permissions size modified file stat",
      ["stat", "{path}"], {"path": ("path", True, None)}),
    R("list_folder", "coreutils", "ls", "look", "List a folder with sizes, owners and dates.", "list folder files directory ls contents",
      ["ls", "-lah", "--time-style=long-iso", "{dir}"], {"dir": ("dir", True, None)}),
    R("file_tail", "coreutils", "tail", "look", "Last lines of a text or log file.", "tail end last lines log file read",
      ["tail", "-n", "{lines}", "{path}"], {"path": ("path", True, None), "lines": ("lines", False, "40")}),
    R("file_type", "file", "file", "look", "What kind of file this is (video, archive, text, broken).", "file type kind what format",
      ["file", "{path}"], {"path": ("path", True, None)}),
    R("file_checksum", "coreutils", "sha256sum", "look", "SHA-256 checksum of a file (to compare with a known good copy).", "checksum sha256 hash corrupt verify compare",
      ["nice", "-n", "15", "sha256sum", "{path}"], {"path": ("path", True, None)}, timeout=900),
    R("find_changed", "findutils", "find", "look", "Files changed in a folder in the last N hours.", "changed modified recent files new find",
      "find -H {dir} -xdev -type f -mmin -$(({hours}*60)) -printf '%TY-%Tm-%Td %TH:%TM  %s  %p\\n' 2>/dev/null | sort -r | head -n 40",
      {"dir": ("dir", True, "/srv/prepper"), "hours": ("hours", False, "24")}, timeout=120),
    R("find_by_name", "findutils", "find", "look", "Find files whose name contains some text.", "find file name locate where search",
      "find -H {dir} -xdev -iname \"*\"{text}\"*\" 2>/dev/null | head -n 40", {"dir": ("dir", True, "/srv"), "text": ("text", True, None)}, timeout=120),
    R("search_in_file", "grep", "grep", "look", "Lines in a file containing some text (case ignored).", "grep search text inside file contains",
      ["grep", "-n", "-i", "-m", "40", "--", "{text}", "{path}"], {"text": ("text", True, None), "path": ("path", True, None)}),
    R("path_permissions", "util-linux", "namei", "look", "Permissions of every folder along a path (finds 'permission denied' causes).", "permission denied access path owner folders",
      ["namei", "-l", "{path}"], {"path": ("path", True, None)}),

    # ---- util-linux: lsblk(8), findmnt(8), lscpu(1), swapon(8), zramctl(8), dmesg(1), fuser(1, psmisc)
    R("disks_detail", "util-linux", "lsblk", "look", "Disks and partitions with filesystem, label, model and USB speed.", "disks partitions ssd sd card model label uuid",
      ["lsblk", "-o", "NAME,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINTS,MODEL,TRAN"]),
    R("mounts", "util-linux", "findmnt", "look", "Mounted disks and their options (ro = read-only).", "mount mounted readonly options",
      ["findmnt", "--real", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"]),
    R("fstab_check", "util-linux", "findmnt", "look", "Check /etc/fstab for mistakes that could stop boot.", "fstab check boot mount mistake verify",
      ["findmnt", "--verify", "--verbose"]),
    R("cpu_info", "util-linux", "lscpu", "look", "CPU model, cores and speeds.", "cpu processor cores speed model",
      ["lscpu"]),
    R("swap_devices", "util-linux", "swapon", "look", "Swap areas and how full they are.", "swap swapfile zram memory",
      ["swapon", "--show"]),
    R("zram_detail", "util-linux", "zramctl", "look", "Compressed memory swap (zram) use and ratio.", "zram compressed swap memory",
      ["zramctl"]),
    R("kernel_errors", "util-linux", "dmesg", "look", "Kernel errors and warnings with times.", "kernel dmesg errors hardware usb disk",
      "dmesg --level=err,warn -T 2>&1 | grep -v 'debugfs is deprecated' | tail -n 40"),
    R("who_uses_path", "psmisc", "fuser", "look", "Which programs have files open on a disk or folder (before unplugging).", "using busy open files unplug unmount program",
      ["fuser", "-vm", "{path}"], {"path": ("path", True, "/srv/prepper-data")}),

    # ---- procps: ps(1), pgrep(1), free(1), vmstat(8), uptime(1), top(1), kill(1); util-linux renice(1); coreutils sync(1)
    R("process_tree", "procps", "ps", "look", "All programs as a tree with CPU and memory.", "process tree programs running ps",
      "ps -eo pid,ppid,user,etime,pcpu,pmem,args --forest | cut -c1-180 | head -n 80"),
    R("process_find", "procps", "pgrep", "look", "Find running programs by name.", "find process running program pid is",
      ["pgrep", "-a", "-f", "--", "{text}"], {"text": ("text", True, None)}),
    R("memory_free", "procps", "free", "look", "Memory and swap in human units.", "memory free ram swap",
      ["free", "-h"]),
    R("io_wait_sample", "procps", "vmstat", "look", "5 one-second samples: CPU, swapping, disk wait (wa high = disk is the bottleneck).", "slow disk wait swapping io bottleneck vmstat",
      ["vmstat", "-w", "1", "5"], timeout=15),
    R("load_average", "procps", "uptime", "look", "Uptime and load (4 cores: load under 4 is fine).", "load uptime busy",
      ["uptime"]),
    R("top_snapshot", "procps", "top", "look", "One snapshot of top, sorted by memory.", "top memory hog snapshot processes",
      "top -b -n 1 -o %MEM | head -n 25"),
    R("stop_process", "procps", "kill", "risky", "Politely stop one program by process id (TERM). Only BOX_USER's programs.", "stop kill process runaway hung frozen",
      ["kill", "-TERM", "{pid}"], {"pid": ("pid", True, None)}),
    R("lower_priority", "util-linux", "renice", "safe", "Make one of BOX_USER's programs yield CPU to others (nice +10).", "nice priority slow background yield cpu",
      ["renice", "-n", "10", "-p", "{pid}"], {"pid": ("pid", True, None)}),
    R("flush_writes", "coreutils", "sync", "safe", "Write all cached data to disk now (before unplugging or power loss).", "sync flush write disk before unplug power",
      ["sync"]),

    # ---- Raspberry Pi: vcgencmd(1), rpi-eeprom-update(1), lm-sensors sensors(1), usbutils lsusb(8), ethtool(8)
    R("pi_throttled", "raspi-utils", "vcgencmd", "look", "Raw power/heat throttle flags (0x0 = never throttled).", "throttled throttle undervoltage flags power heat",
      ["vcgencmd", "get_throttled"]),
    R("pi_clocks", "raspi-utils", "vcgencmd", "look", "Current CPU and GPU clock speeds.", "clock speed mhz cpu frequency",
      "for c in arm core v3d; do printf '%s ' $c; vcgencmd measure_clock $c; done"),
    R("pi_voltages", "raspi-utils", "vcgencmd", "look", "All power rail voltages and currents from the power chip.", "voltage current power rails pmic supply",
      ["vcgencmd", "pmic_read_adc"]),
    R("pi_firmware", "raspi-utils", "vcgencmd", "look", "Firmware version and build date.", "firmware version bootloader",
      ["vcgencmd", "version"]),
    R("pi_eeprom_status", "rpi-eeprom", "rpi-eeprom-update", "look", "Is a bootloader (EEPROM) update available?", "eeprom bootloader update firmware",
      ["rpi-eeprom-update"], timeout=30),
    R("sensors_all", "lm-sensors", "sensors", "look", "Every temperature, fan and voltage sensor.", "sensors temperature fan voltage",
      ["sensors"]),
    R("usb_devices", "usbutils", "lsusb", "look", "USB devices plugged in (SSD, radios, keyboards).", "usb devices plugged lsusb",
      ["lsusb"]),
    R("usb_speeds", "usbutils", "lsusb", "look", "USB tree with speeds (the SSD should show 5000M = USB 3).", "usb speed slow ssd usb3 tree",
      ["lsusb", "-t"]),
    R("ethernet_link", "ethtool", "ethtool", "look", "Ethernet cable link, speed and duplex.", "ethernet cable link speed duplex wired",
      ["ethtool", "eth0"]),
    R("kernel_modules", "kmod", "lsmod", "look", "Loaded drivers matching a name (e.g. brcmfmac Wi-Fi, uas SSD).", "driver module loaded kernel",
      "lsmod | grep -i -- {text}", {"text": ("text", True, "brcmfmac")}),
    R("device_properties", "udev", "udevadm", "look", "udev properties of a disk (model, serial, bus).", "udev disk serial model properties device",
      ["udevadm", "info", "--query=property", "--name={dev}"], {"dev": ("dev", True, "/dev/sda")}),

    # ---- e2fsprogs: fsck.ext4(8), tune2fs(8), dumpe2fs(8); util-linux fstrim(8)
    R("ssd_fs_health", "e2fsprogs", "tune2fs", "root", "SSD filesystem health: state, mount count, last check, errors.", "filesystem health errors fsck check ssd state",
      "sudo tune2fs -l /dev/sda1 | grep -iE 'state|errors|mount count|last checked|lifetime writes'",
      why="Read only. 'Filesystem state: clean' is good."),
    R("ssd_fsck", "e2fsprogs", "fsck.ext4", "root", "Repair the SSD filesystem (stops the library and AI while it runs).", "fsck repair filesystem readonly errors ssd corrupt",
      "sudo systemctl stop prepper-kiwix prepper-llm && sudo umount /srv/prepper-data && sudo fsck.ext4 -f -p /dev/sda1; sudo mount /srv/prepper-data && sudo systemctl start prepper-kiwix prepper-llm",
      why="Use when storage_check says read-only or disk errors. Takes 10 to 30 minutes for 1 TB."),
    R("ssd_trim", "util-linux", "fstrim", "root", "TRIM the SSD (tells it which blocks are free; keeps it fast).", "trim ssd slow fstrim",
      "sudo fstrim -v /srv/prepper-data", why="Safe. Debian runs it weekly if fstrim.timer is on."),

    # ---- sqlite3(1)
    R("pdf_index_count", "sqlite3", "sqlite3", "look", "How many PDF documents and pages Ask's PDF index holds.", "pdf index ask documents count pages",
      ["sqlite3", "-readonly", "/srv/prepper/index/pdf.db", "select (select count(*) from docs) || ' documents, ' || (select count(*) from pages) || ' pages'"]),

    # ---- kiwix-tools: kiwix-manage(1), kiwix-search(1)
    R("kiwix_books", "kiwix-tools", "kiwix-manage", "look", "Books in the library file with titles, dates and paths.", "kiwix books library list zim titles",
      "kiwix-manage /srv/prepper/library.xml show | grep -E '^(id|path|title|date)' | head -n 120"),
    R("kiwix_search_book", "kiwix-tools", "kiwix-search", "look", "Search inside one ZIM book by words.", "search book zim inside one kiwix words",
      "r=$(kiwix-search /srv/prepper/zim/{zim} {text} 2>/dev/null | head -n 25); if [ -n \"$r\" ]; then echo \"$r\"; else echo '(this book has no full-text index; matching titles:)'; kiwix-search -s /srv/prepper/zim/{zim} {text} | head -n 25; fi", {"zim": ("zim", True, None), "text": ("text", True, None)}, timeout=60),

    # ---- unrar(1), tar(1), rsync(1), ffprobe(1)
    R("archive_list", "unrar", "unrar", "look", "List files inside a RAR archive.", "rar archive list inside files",
      ["unrar", "lb", "{path}"], {"path": ("path", True, None)}),
    R("archive_test", "unrar", "unrar", "look", "Test a RAR archive for damage (slow on big files).", "rar test damaged broken archive corrupt incomplete",
      ["nice", "-n", "15", "unrar", "t", "-idq", "{path}"], {"path": ("path", True, None)}, timeout=1200),
    R("tar_list", "tar", "tar", "look", "List files inside a tar backup.", "tar backup list inside archive",
      "tar -tvf {path} | head -n 60", {"path": ("path", True, None)}, timeout=120),
    R("config_backup", "tar", "tar", "risky", "Save the Lantern programs and settings (agent, ask, web, library list, bin) into one dated .tar.gz on the SSD.", "backup save config settings copy tar",
      "mkdir -p /srv/prepper-data/backups && tar --exclude='*.zim' --exclude='*.gguf' --exclude='*.partial' --exclude='__pycache__' -czf /srv/prepper-data/backups/lantern-config-$(date +%F-%H%M).tar.gz /srv/prepper/agent /srv/prepper/ask /srv/prepper/web /srv/prepper/bin /srv/prepper/index /srv/prepper/library.xml 2>&1 | tail -n 5; ls -lh /srv/prepper-data/backups | tail -n 5",
      timeout=600),
    R("compare_folders", "rsync", "rsync", "look", "Dry run: what differs between two folders (changes nothing).", "compare folders difference sync dry run",
      ["rsync", "-rn", "--itemize-changes", "--", "{dir}/", "{dir2}/"], {"dir": ("dir", True, None), "dir2": ("dir", True, None)}, timeout=300),

    # ---- dpkg(1), apt-cache(8), apt(8)
    R("pkg_version", "dpkg", "dpkg-query", "look", "Installed version of a package.", "version installed package which",
      ["dpkg-query", "-W", "-f=${Package} ${Version} ${db:Status-Abbrev}\n", "{pkg}"], {"pkg": ("pkg", True, None)}),
    R("pkg_owner", "dpkg", "dpkg", "look", "Which package a file came from.", "package owner file belongs came",
      ["dpkg", "-S", "{path}"], {"path": ("path", True, None)}),
    R("pkg_files", "dpkg", "dpkg", "look", "Files a package installed (first 60).", "package files installed list",
      "dpkg -L {pkg} | head -n 60", {"pkg": ("pkg", True, None)}),
    R("pkg_policy", "apt", "apt-cache", "look", "Installed and available versions of a package and where from.", "version available repository policy upgrade",
      ["apt-cache", "policy", "{pkg}"], {"pkg": ("pkg", True, None)}),
    R("pkg_search", "apt", "apt-cache", "look", "Search package names (offline cache).", "package search find install name",
      "apt-cache search --names-only {text} | head -n 25", {"text": ("text", True, None)}),
    R("pkg_recent", "dpkg", "dpkg", "look", "Packages installed or upgraded recently.", "installed upgraded recent packages history apt",
      "zgrep -h -E ' (install|upgrade|remove) ' /var/log/dpkg.log* 2>/dev/null | sort | tail -n 30"),
    R("pkg_audit", "dpkg", "dpkg", "look", "Half-installed or broken packages.", "broken half installed package audit",
      ["dpkg", "--audit"]),
    R("pkg_upgrade", "apt", "apt", "root", "Install waiting package updates (needs internet).", "upgrade update packages security apt",
      "sudo apt update && sudo apt full-upgrade", why="Can restart services. Do it when nobody is using the box; reboot afterwards if a kernel was updated."),
    R("pkg_clean_cache", "apt", "apt", "root", "Delete downloaded package files (frees space).", "clean apt cache space free",
      "sudo apt clean", why="Safe. Only removes package downloads already installed."),

    # ---- Tailscale: tailscale(1)
    R("ts_status", "tailscale", "tailscale", "look", "Tailscale devices and their state.", "tailscale devices peers status",
      ["tailscale", "status"]),
    R("ts_netcheck", "tailscale", "tailscale", "look", "Tailscale network check: UDP, NAT type, nearest relay (needs internet).", "tailscale slow relay derp nat udp netcheck",
      ["tailscale", "netcheck"], timeout=40),
    R("ts_ping", "tailscale", "tailscale", "look", "Ping another Tailscale device (direct or relayed?).", "tailscale ping device direct relay reach",
      ["tailscale", "ping", "--c", "3", "{peer}"], {"peer": ("peer", True, None)}, timeout=40),
    R("ts_addresses", "tailscale", "tailscale", "look", "This Pi's Tailscale addresses.", "tailscale ip address 100",
      ["tailscale", "ip"]),
    R("ts_serve_config", "tailscale", "tailscale", "look", "What Tailscale publishes (the admin bot HTTPS address).", "tailscale serve https publish admin",
      ["tailscale", "serve", "status"]),

    # ---- nginx(8) and its logs
    R("nginx_version", "nginx", "nginx", "look", "nginx version.", "nginx version",
      ["nginx", "-v"]),
    R("nginx_config_test", "nginx", "nginx", "root", "Test the web server settings for mistakes.", "nginx test config check syntax",
      "sudo nginx -t", why="Read only. Run after editing anything in /etc/nginx."),
    R("web_not_found", "nginx", "nginx", "look", "Most requested missing pages (404) recently.", "404 not found missing broken link pages",
      f"tail -n 20000 {NGINX_LOG} | awk '$9==404 {{print $7}}' | sort | uniq -c | sort -rn | head -n 20"),
    R("web_requests_from", "nginx", "nginx", "look", "Recent web requests from one device's IP.", "requests device ip phone history web",
      f"grep -F -- {{ip}} {NGINX_LOG} | tail -n 30 | cut -c1-220", {"ip": ("ip", True, None)}),
    R("web_requests_per_hour", "nginx", "nginx", "look", "Web requests per hour today (how busy the box was).", "busy hour traffic requests usage today",
      f"grep \"$(date +%d/%b/%Y)\" {NGINX_LOG} | awk -F: '{{print $2\":00\"}}' | sort | uniq -c"),

    # ---- users and access: id(1), getent(1), who(1), ssh-keygen(1), crontab(1)
    R("user_groups", "coreutils", "id", "look", "A user's groups (e.g. is BOX_USER in a group?).", "user groups member permission media",
      ["id", "{user}"], {"user": ("user", True, "BOX_USER")}),
    R("group_members", "libc-bin", "getent", "look", "Members of a group.", "group members media who",
      ["getent", "group", "{user}"], {"user": ("user", True, "media")}),
    R("who_is_on", "coreutils", "who", "look", "Who is logged in and from where.", "who logged ssh users on",
      ["who", "-H"]),
    R("ssh_fingerprints", "openssh-client", "ssh-keygen", "look", "This Pi's SSH key fingerprints (check when SSH warns the key changed).", "ssh fingerprint key changed warning host",
      "for f in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -lf \"$f\"; done"),
    R("my_cron", "cron", "crontab", "look", "BOX_USER's scheduled jobs.", "cron crontab scheduled jobs nightly",
      ["crontab", "-l"]),

    # ---- Bluetooth: bluetoothctl(1)
    R("bluetooth_status", "bluez", "bluetoothctl", "look", "Bluetooth controller: powered, discoverable, paired devices.", "bluetooth controller paired devices powered",
      "timeout 8 bluetoothctl show; timeout 8 bluetoothctl devices", timeout=20),

    # ---- Java / GraphHopper, Python
    R("java_version", "openjdk", "java", "look", "Java version used by routing (GraphHopper).", "java version routing graphhopper",
      ["java", "-version"]),
]

BY_NAME = {r.name: r for r in RECIPES}
assert len(BY_NAME) == len(RECIPES), "duplicate recipe names"


# ---------- running ----------

def build(r, given):
    given = {k: v for k, v in (given or {}).items() if v not in (None, "")}
    vals = {}
    for p, (typ, required, default) in r.params.items():
        if p in given:
            vals[p] = T[typ][0](given[p])
        elif default is not None and default != "":
            vals[p] = T[typ][0](default)
        elif required:
            raise ValueError(f"needs {p} ({T[typ][1]})")
        else:
            vals[p] = ""
    if isinstance(r.cmd, list):
        out = []
        for a in r.cmd:
            for k, v in vals.items():
                a = a.replace("{" + k + "}", v)
            out.append(a)
        return out, " ".join(shlex.quote(a) for a in out)
    s = r.cmd
    if "{unitflag}" in s:
        s = s.replace("{unitflag}", ("-u " + shlex.quote(vals["unit"])) if vals.get("unit") else "")
    for k, v in vals.items():
        s = s.replace("{" + k + "}", shlex.quote(v) if not re.fullmatch(r"\d+", v) else v)
    return ["bash", "-c", s], s


def run(name, params=None):
    r = BY_NAME.get(name)
    if not r:
        return {"summary": f"No recipe called {name}. Use find_helper to find one."}
    try:
        argv, shown = build(r, params)
    except ValueError as ex:
        return {"summary": f"Recipe {name}: {ex}."}
    if r.risk == "root":
        return {"summary": "This needs sudo, so the admin bot does not run it. Ask the person to run it over SSH (ssh lantern):",
                "command": shown, "why": r.why or r.desc}
    env = dict(os.environ, PATH=ENV_PATH, LC_ALL="C.UTF-8", SYSTEMD_PAGER="", PAGER="cat", COLUMNS="160")
    t0 = time.time()
    try:
        p = subprocess.run(argv, text=True, capture_output=True, timeout=r.timeout, env=env)
        code, out = p.returncode, ((p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")).strip()
    except subprocess.TimeoutExpired:
        code, out = 124, f"timed out after {r.timeout} s"
    except FileNotFoundError:
        code, out = 127, f"{argv[0]} is not installed"
    lines = out.splitlines()
    return {"summary": f"{r.desc} Ran `{shown[:160]}` (exit {code}, {len(lines)} lines, {time.time() - t0:.1f} s).",
            "output": [l[:220] for l in lines[:70]], **({"note": f"showing first 70 of {len(lines)} lines"} if len(lines) > 70 else {})}


def risk(name):
    r = BY_NAME.get(name)
    return r.risk if r else None


def describe(name, params):
    r = BY_NAME.get(name)
    if not r:
        return name, "", ""
    try:
        _, shown = build(r, params)
    except ValueError as ex:
        shown = f"(invalid: {ex})"
    return (f"Recipe {name}: {r.desc[:70]}", shown[:600],
            "Check the command before you confirm. " + ("Writes a new file only." if name == "config_backup" else "May not be reversible."))


def catalog():
    """name -> (description, keywords) for helper search."""
    return {r.name: (f"{r.desc} [{r.man}]", f"{r.kw} {r.pkg} {r.man}") for r in RECIPES}


def params_hint(name):
    r = BY_NAME[name]
    return ", ".join(f"{p}{'' if req else '?'}" for p, (t, req, d) in r.params.items())


# ---------- verification against the installed manuals ----------

def _manual_text(prog):
    env = dict(os.environ, PATH=ENV_PATH, MANWIDTH="200", MAN_KEEP_FORMATTING="0", LC_ALL="C.UTF-8")
    text = ""
    try:
        text += subprocess.run(["man", "-P", "cat", prog], text=True, capture_output=True, timeout=30, env=env).stdout
    except Exception:
        pass
    for flag in ("--help", "-h", "help"):
        try:
            p = subprocess.run([prog if not prog.startswith("/") else prog, flag], text=True, capture_output=True, timeout=15, env=env)
            text += p.stdout + p.stderr
        except Exception:
            pass
    text = re.sub(r".\x08", "", text)          # strip overstrike
    return text.replace("\u2010", "-").replace("\u2212", "-")


def _tokens_to_check(r):
    if isinstance(r.cmd, list):
        toks = r.cmd[1:] if r.cmd[0] not in ("nice",) else r.cmd[4:]
    else:
        lx = shlex.shlex(re.sub(r"\{[a-z0-9]+\}", "X", r.cmd.replace("sudo ", "")), posix=True, punctuation_chars=True)
        lx.whitespace_split = True
        toks = []
        for t in lx:
            if t in ("|", ";", "&&", "||", "&", "(", ")", "$(", ">", "2>&1"):
                break
            toks.append(t)
        toks = toks[1:]
    out = []
    for t in toks:
        if "{" in t or t.startswith(("/", "@", "(", ")", "%", "-f=$")) or t in ("X", "=", "or", "--"):
            continue
        if t.startswith("-"):
            out.append(t.split("=", 1)[0])
        elif re.fullmatch(r"[a-z][a-z-]{2,}", t):
            out.append(t)
    return out


# Checked by reading the manual on the Pi, where the automatic match fails (2026-12-04):
#   nmcli "wifi list [--rescan | auto | no | yes]"; ps "--forest"; udevadm "-q, --query=TYPE"; apt-cache "--names-only, -n";
#   unrar "-id[c,d,n,p,q]"; ip-route(8) "ip route get"; ip(8) "-br[ief]"; kill "default signal is TERM";
#   tailscale ping "--c value". Words like prepper-hotspot or devtmpfs are names, not options.
HAND_CHECKED = {"wifi_nearby", "process_tree", "device_properties", "pkg_search", "archive_test", "ip_route_to", "ip_addresses",
                "stop_process", "ts_ping", "hotspot_start", "ssd_fsck", "disk_free_all", "disk_inodes", "find_changed",
                "web_not_found", "web_requests_from"}


def verify_against_manuals():
    cache, rows, bad = {}, [], 0
    for r in RECIPES:
        prog = r.man if r.man not in ("nginx",) or isinstance(r.cmd, list) else "nginx"
        exe = r.cmd[0] if isinstance(r.cmd, list) and r.cmd[0] != "nice" else prog
        if exe == "sqlite3":
            prog = "sqlite3"
        if prog not in cache:
            cache[prog] = _manual_text(exe if exe.startswith("/") else prog)
        text = cache[prog]
        if not text.strip():
            rows.append((r.name, "NO MANUAL", []))
            bad += 1
            continue
        missing = []
        for t in _tokens_to_check(r):
            if t.startswith("-"):
                ok = re.search(r"(?<![A-Za-z0-9-])" + re.escape(t) + r"(?![A-Za-z0-9])", text) or \
                     (re.fullmatch(r"-[A-Za-z]{2,}", t) and all(re.search(r"(?<![A-Za-z0-9-])-" + c + r"(?![A-Za-z0-9])", text) for c in t[1:]))
            else:
                ok = re.search(r"\b" + re.escape(t) + r"\b", text)
            if not ok:
                missing.append(t)
        if missing and r.name in HAND_CHECKED:
            rows.append((r.name, "ok (checked by hand)", missing))
            continue
        rows.append((r.name, "ok" if not missing else "CHECK", missing))
        bad += bool(missing)
    return bad, rows
