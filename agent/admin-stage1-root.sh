#!/bin/bash
# Lantern admin bot, stage 1 (root part). Run with:
#   sudo bash /srv/prepper/agent/admin-stage1-root.sh
# 1. AI priority gate service (prepper-llmgate, 127.0.0.1:8081)
# 2. /admin/ on the web server (port 80: hotspot + home network). No firewall change.
# 3. PAM rule so the admin page can check the BOX_USER password
# 4. Root helper: allow restarting the movie services, the gate and Tailscale; add shutdown
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
TS=$(date +%Y%m%d-%H%M%S)

# --- 1. gate ---
cat > /etc/systemd/system/prepper-llmgate.service <<'UNIT'
[Unit]
Description=Lantern AI queue (admin requests go first)
After=network.target prepper-llm.service
[Service]
User=BOX_USER
ExecStart=/usr/bin/python3 /srv/prepper/agent/llmgate.py
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now prepper-llmgate

# --- 2. nginx /admin/ ---
SITE=/etc/nginx/sites-available/lantern
if ! grep -q "location /admin/" "$SITE"; then
  cp -a "$SITE" "$SITE.bak-$TS"
  python3 - "$SITE" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
block = """    # Admin bot (login with the BOX_USER password). Backend listens on localhost only.
    location = /admin { return 301 /admin/; }
    location /admin/ {
        proxy_pass http://127.0.0.1:8091/;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Prepper-Via nginx;
        proxy_set_header X-Forwarded-Prefix /admin;
        proxy_set_header X-Forwarded-For "";
        proxy_set_header Tailscale-User-Login "";
        proxy_read_timeout 900s;
        proxy_send_timeout 900s;
        add_header Cache-Control "no-store" always;
    }

    location / {"""
s = s.replace("    location / {", block, 1)
open(p, "w").write(s)
PY
  if nginx -t; then
    systemctl reload nginx
  else
    echo "nginx test failed, restoring"; cp -a "$SITE.bak-$TS" "$SITE"; nginx -t && systemctl reload nginx; exit 1
  fi
fi

# --- 3. PAM rule for the admin page (password check only; no sessions or password changes) ---
cat > /etc/pam.d/prepper-admin <<'PAM'
# Lantern admin page: checks the BOX_USER password.
auth    required pam_unix.so
account required pam_unix.so
PAM

# --- 4. root helper ---
cp -a /usr/local/sbin/prepper-agent-root "/usr/local/sbin/prepper-agent-root.bak-$TS"
cat > /usr/local/sbin/prepper-agent-root <<'HELP'
#!/bin/bash
# Privileged actions the admin bot is allowed to ask for. The bot never gets a root shell.
set -euo pipefail

allowed_unit() {
  case "$1" in
    prepper-llm|prepper-llmgate|prepper-kiwix|prepper-web|prepper-routing|prepper-wifi|nginx|prepper-agent|prepper-firewall|tailscaled) return 0 ;;
    *) return 1 ;;
  esac
}

cmd="${1:-}"
case "$cmd" in
  restart)
    unit="${2:-}"
    allowed_unit "$unit" || { echo "unit not allowed: $unit" >&2; exit 2; }
    systemctl restart "$unit"
    systemctl is-active "$unit"
    ;;
  logs)
    unit="${2:-}"
    allowed_unit "$unit" || { echo "unit not allowed: $unit" >&2; exit 2; }
    journalctl -u "$unit" -n 120 --no-pager
    ;;
  install-llm)
    src=/srv/prepper/agent/llm.service
    test -f "$src"
    grep -q '^User=BOX_USER$' "$src"
    grep -q '^ExecStart=/home/BOX_USER/src/llama.cpp/build/bin/llama-server ' "$src"
    grep -q -- '--host 127.0.0.1' "$src"
    grep -q -- '--port 8080' "$src"
    if grep -E -- '--host (0\.0\.0\.0|\[::\]|\*)' "$src"; then
      echo "refusing a model server bound to a public address" >&2
      exit 2
    fi
    install -o root -g root -m 644 "$src" /etc/systemd/system/prepper-llm.service
    systemctl daemon-reload
    systemctl reset-failed prepper-llm || true
    systemctl restart prepper-llm
    systemctl is-active prepper-llm
    ;;
  reboot-box)
    test "${2:-}" = "REBOOT"
    systemctl reboot
    ;;
  shutdown-box)
    test "${2:-}" = "SHUTDOWN"
    systemctl poweroff
    ;;
  *)
    echo "unknown command" >&2
    exit 2
    ;;
esac
HELP
chmod 755 /usr/local/sbin/prepper-agent-root

sed -i 's/^Description=.*/Description=Lantern admin bot (Grok or Gemma; Tailscale and \/admin)/' /etc/systemd/system/prepper-agent.service
systemctl daemon-reload

# --- 5. Ask uses the gate (only once the gate answers) ---
sleep 2
if curl -sf http://127.0.0.1:8081/gate/status >/dev/null && curl -sf http://127.0.0.1:8081/health >/dev/null; then
  APP=/srv/prepper/ask/app.py
  if grep -q '^LLM = "http://127.0.0.1:8080"' "$APP"; then
    cp -a "$APP" "/srv/prepper/agent/backups/app.py.bak-$TS" 2>/dev/null || cp -a "$APP" "$APP.bak-$TS"
    python3 - "$APP" <<'PY'
import sys
p = sys.argv[1]; s = open(p).read()
s = s.replace('LLM = "http://127.0.0.1:8080"', 'LLM = "http://127.0.0.1:8081"  # through prepper-llmgate (admin requests go first)', 1)
open(p, "w").write(s)
PY
    chown BOX_USER:BOX_USER "$APP"
    systemctl restart prepper-web
  fi
else
  echo "WARNING: gate not answering; Ask left on 8080"
fi

# --- 6. Admin tile on the home page ---
IDX=/srv/prepper/web/index.html
if ! grep -q 'href="/admin/"' "$IDX"; then
  cp -a "$IDX" "/srv/prepper/agent/backups/index.html.bak-$TS" 2>/dev/null || true
  python3 - "$IDX" <<'PY'
import sys
p = sys.argv[1]; s = open(p).read()
tile = '    <a class="tile" href="/admin/"><div class="ico">🔐</div><b>Admin</b><span>Check and fix this box. Needs the owner\'s password.</span></a>\n'
marker = '    <a class="tile" href="/help.html">'
i = s.find(marker)
j = s.find("\n", i) + 1 if i >= 0 else -1
s = s[:j] + tile + s[j:] if j > 0 else s
open(p, "w").write(s)
PY
  chown BOX_USER:BOX_USER "$IDX"
fi

echo "--- checks ---"
sleep 4
curl -s -o /dev/null -w "Ask backend: %{http_code}\n" http://127.0.0.1:8000/docs
grep -c 'href="/admin/"' "$IDX" | sed 's/^/admin tile present: /'
systemctl is-active prepper-llmgate
curl -s http://127.0.0.1:8081/gate/status; echo
curl -s -o /dev/null -w "admin page via nginx: %{http_code}\n" http://127.0.0.1/admin/
echo DONE
