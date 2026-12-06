# Lantern read-only MCP server

A small [Model Context Protocol](https://modelcontextprotocol.io) server that lets a laptop, phone app, or
coding assistant use the offline drive's library, maps, and supplies directory. It is **read-only**: it wraps
services that already run on the box and has no write, shell, or admin tools. It does **not** expose Ask (the
local AI), Translate, or the admin bot.

Transport: streamable HTTP (stateless, JSON responses) at `/mcp`. Built on the official Python MCP SDK (`mcp` 2.x).

## Tools

| Tool | What it does | Backed by |
| --- | --- | --- |
| `library_search(query, limit=8, start=0, book="")` | Full-text search across every ZIM in the library. Up to 10 hits with title, book, link, 300-char snippet. | kiwix-serve `/library/search` |
| `read_article(link, offset=0, max_chars=4000)` | One article as trimmed plain text (tables, nav, scripts removed). `max_chars` is capped at 6000; `next_offset` pages through long articles. Only `/library/content/...` paths are accepted. | kiwix-serve |
| `places_search(query, lat?, lon?, limit=5)` | California street address or place ("200 N Spring St Los Angeles", "nearest pharmacy"). Max 10. | web backend `/api/places` |
| `route(origin, destination, profile="car", max_steps=25)` | Turn-by-turn directions. Origin/destination are `lat,lon` or text. `profile`: car, foot, bike. No map geometry returned; max 60 steps. | web backend `/api/route` (GraphHopper) |
| `supplies_lookup(query, lat?, lon?, limit=8)` | Which nearby places usually carry an item or store type ("insulin", "propane", "pharmacy"). Store *types* from OpenStreetMap, not stock. Max 15. | `web/supplies/supplies.json` (read from disk) |
| `prep_gaps(scenario?, days?, limit=25, include_covered=false)` | The household's Preparedness Coach gap list: what is still needed for a scenario, by priority, plus expired or soon-expiring items. Read-only. | `/api/prep/gaps` (127.0.0.1:8094) |
| `status()` | Library, routing and web health, disk space, load, memory, swap, CPU temperature, uptime. | local checks |

All tools carry `readOnlyHint: true`. Output is capped everywhere: snippets 300 chars, steps 120 chars each,
articles 6000 chars per call, request bodies 64 KB. At most 3 backend calls run at once.

## Who can connect

nginx serves `/mcp` from the shared `nginx/snippets/lantern-locations.conf`, so it is available on:

- `http://10.42.0.1/mcp` and `https://lantern.<tailnet>.ts.net/mcp` on the hotspot (the HTTPS site from
  "Optional: trusted HTTPS on the hotspot" in the main README),
- `https://lantern.<tailnet>.ts.net/mcp` over Tailscale (`tailscale serve` proxies to nginx on port 80).

The location is restricted with:

```
allow 10.42.0.0/24;    # hotspot clients
allow 100.64.0.0/10;   # tailnet addresses
allow 127.0.0.1;       # this machine, and tailscale serve (see below)
deny  all;
```

`tailscale serve` terminates TLS and forwards to nginx from `127.0.0.1`, so tailnet traffic reaches nginx as
`127.0.0.1` and passes the loopback rule. Anything that connects to nginx directly from the home LAN keeps its
LAN source address and gets **403**. nginx strips any client-supplied `X-Forwarded-For` and
`Tailscale-User-Login` before proxying, and only GET/POST are allowed. The MCP process listens on
`127.0.0.1:8093` only, validates the `Host`/`Origin` headers (DNS-rebinding protection; unknown hosts get 421),
and its systemd unit allows outgoing traffic to loopback only, with a read-only filesystem. No firewall rules
are changed.

Note: if you ever enable Tailscale Funnel for the box, funnel traffic would also arrive as `127.0.0.1`. Do not
enable Funnel with this server in place.

## Install

```bash
sudo mkdir -p /srv/prepper/mcp && sudo chown BOX_USER: /srv/prepper/mcp
cd /srv/prepper/mcp
cp /path/to/lantern/mcp/server.py /path/to/lantern/mcp/requirements.txt .
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt
cp /path/to/lantern/mcp/mcp.env.example mcp.env      # set your tailnet name, chmod 600
sudo cp /path/to/lantern/mcp/prepper-mcp.service /etc/systemd/system/   # replace BOX_USER
sudo systemctl daemon-reload && sudo systemctl enable --now prepper-mcp
```

Add the `/mcp` blocks from `nginx-mcp-location.conf` to `/etc/nginx/snippets/lantern-locations.conf` (already
in this repo's `nginx/snippets/`), then `sudo nginx -t && sudo systemctl reload nginx`.

Environment (all optional): `LANTERN_MCP_HOSTS` (extra allowed Host names, comma separated),
`LANTERN_MCP_PORT` (default 8093), `LANTERN_KIWIX`, `LANTERN_WEB`, `LANTERN_GH`, `LANTERN_SUPPLIES`, `LANTERN_DISKS`.

## Client configuration

Replace `<tailnet>` with your tailnet name. The client must be on the tailnet (or joined to the Lantern Wi-Fi).

Cursor (`~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "lantern": { "url": "https://lantern.<tailnet>.ts.net/mcp" }
  }
}
```

Claude Desktop (`claude_desktop_config.json`), through the `mcp-remote` bridge:

```json
{
  "mcpServers": {
    "lantern": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://lantern.<tailnet>.ts.net/mcp"]
    }
  }
}
```

On the hotspot Wi-Fi without internet, use `http://10.42.0.1/mcp` (with `mcp-remote`, add `--allow-http`).

## Testing

```bash
python3 -m venv v && ./v/bin/pip install "mcp>=2.3,<3"
./v/bin/python mcp/examples/client_test.py https://lantern.<tailnet>.ts.net/mcp
```

It lists the tools and calls each one. Check the LAN restriction from the box itself by binding to its LAN
address: `curl --interface <lan-ip> -d '{}' http://10.42.0.1/mcp` should return 403.
