# Lantern

**An offline knowledge and AI box.**

Lantern is a Raspberry Pi 5 (8 GB) that serves a private library, maps, and a
local AI assistant over a Wi-Fi hotspot and Tailscale — no cloud required for
the day-to-day work of searching, reading, and asking questions. It was built
with [Grok Build](https://grok.com) starting 26 November 2026. The admin bot
talks to the Grok API when a key is configured, and falls back to the same
on-device Gemma model that powers Ask.

This repository is a cleaned snapshot of the software that runs the box:
search and ranking, the web app, the LLM queue, the admin bot, service and
firewall configuration, and the library catalog. It does **not** include the
ZIM files, PDFs, search databases, or model weights.

## What it does

- **Library** — [Kiwix](https://kiwix.org) serves a catalog of free and
  legally redistributable ZIM snapshots (Wikipedia, Wikibooks, Project
  Gutenberg, Stack Exchange, LibreTexts, Appropedia, Ready.gov, medical
  references, and others listed in `library.xml`).
- **Ask** — A retrieval pipeline (`ask/retrieve.py`) searches the Kiwix
  library and a local PDF index, then a local [Gemma](https://ai.google.dev/gemma)
  model (via [llama.cpp](https://github.com/ggerganov/llama.cpp) `llama-server`)
  writes a cited answer. Quick reference cards lead some first-aid and safety
  answers.
- **Priority AI queue** — `prepper-llmgate` sits in front of llama-server so
  admin-bot requests go first while Ask waits its turn.
- **Admin bot** — A Grok-powered operator (PAM password login, session
  lockout, Confirm cards for risky actions) that can check services, disks,
  the hotspot, and the library, with Gemma as the offline fallback.
- **Hotspot and remote access** — NetworkManager runs an access point
  (`10.42.0.1`) with a captive portal. nginx is the only public door on
  port 80. An nftables ruleset limits the Wi-Fi interface to the web server,
  DNS, and DHCP. The same site is reachable on the LAN and over Tailscale;
  the admin bot is also published on the tailnet.
- **Maps, routes, and supplies** — An offline California map (MapLibre +
  PMTiles), GraphHopper routing, and a local store directory built from
  OpenStreetMap.
- **Guides and books** — Short offline how-to cards (English and Spanish)
  and locally indexed, openly licensed PDFs such as the Hesperian health
  manuals and FAO *The Rabbit*.

## Architecture

```mermaid
flowchart LR
  subgraph clients [Phones and laptops]
    AP["Wi-Fi AP 10.42.0.1"]
    TS[Tailscale]
    LAN[Home LAN]
  end

  subgraph pi [Raspberry Pi 5]
    NGX["nginx :80"]
    WEB["Static site /srv/prepper/web"]
    ASK["Ask backend uvicorn :8000"]
    RET["retrieve.py + PDF index"]
    KIX["kiwix-serve :8099"]
    GATE["llmgate :8081"]
    LLM["llama-server Gemma :8080"]
    ADM["Admin bot :8091"]
    GH["GraphHopper :8989"]
    GROK["Grok API"]
  end

  AP --> NGX
  TS --> NGX
  LAN --> NGX
  TS --> ADM
  NGX --> WEB
  NGX --> ASK
  NGX --> KIX
  NGX --> ADM
  ASK --> RET
  ASK --> GATE
  ADM --> GATE
  ADM -.-> GROK
  GATE --> LLM
  ASK --> GH
```

Typical ports (all backends bind to localhost except the nginx front door
and the tailnet publish of the admin bot):

| Service | Unit | Listen |
| --- | --- | --- |
| Web front door | nginx | `:80` |
| Ask / API | `prepper-web` | `127.0.0.1:8000` |
| Kiwix library | `prepper-kiwix` | `127.0.0.1:8099` → `/library` |
| llama-server | `prepper-llm` | `127.0.0.1:8080` |
| LLM queue | `prepper-llmgate` | `127.0.0.1:8081` |
| Admin bot | `prepper-agent` | `127.0.0.1:8091` → `/admin` |
| GraphHopper | `prepper-routing` | `127.0.0.1:8989` |
| Captive-portal DNS/DHCP | NetworkManager | `10.42.0.1` |

Internal paths and systemd unit names on the box keep the historical
`/srv/prepper` and `prepper-*` prefixes. They are install locations, not
the public name of the project.

## Repository layout

```
ask/                 Ask backend (app.py, retrieve.py)
web/                 Front end, guides, vendor JS, books catalog
agent/               Admin bot, helpers, recipes, llmgate
index/               PDF index builders
supplies/            OpenStreetMap supplies-directory builders
routing/             GraphHopper example config and place scripts
scripts/             Host scripts (Wi-Fi watchdog, status, ZIM helpers, tile build)
systemd/             prepper-* unit files
firewall/            nftables ruleset for the hotspot
nginx/               Site and proxy snippets
etc/                 dnsmasq captive-portal and PAM snippets
library.xml          Kiwix catalog (paths only; ZIM files not included)
content-lists/       Kiwix download URL lists
docs/PLAN.md         Sanitized on-box plan
california/          Regional guide index page (PDFs not included)
```

## Setup

These are the moving parts this snapshot expects. Adjust user names and
paths to your box. The placeholder `BOX_USER` stands in for the Linux
account that runs the services.

1. **Hardware** — Raspberry Pi 5 with 8 GB RAM, official 27 W supply, a
   fast SD card, and a USB SSD for ZIMs and models (`/srv/prepper-data`).
2. **System packages** — nginx, nftables, NetworkManager, Python 3,
   `kiwix-serve`, Java (GraphHopper), and a build of llama.cpp. Create a
   virtualenv at `/srv/prepper/venv` with FastAPI/uvicorn and the Ask
   backend’s Python dependencies.
3. **Copy this tree** — Place the application code under `/srv/prepper`
   (`ask/`, `web/`, `agent/`, `index/`, `supplies/`, `routing/`,
   `library.xml`). Install `scripts/usr-local/sbin/*` and
   `scripts/usr-local/bin/*` to `/usr/local/sbin` and `/usr/local/bin`.
   Install `systemd/*.service` and enable them. Install
   `firewall/nftables-prepper.nft` as `/etc/nftables.d-prepper.nft`,
   `nginx/site.conf` as a port-80 site, `etc/dnsmasq-hotspot.conf` into
   NetworkManager’s shared dnsmasq directory, and `etc/pam-admin` as the
   PAM service the admin bot uses to check the owner password.
4. **Content and models** — Download the ZIMs listed in `library.xml` /
   `content-lists/` from the official Kiwix mirrors into
   `/srv/prepper/zim`. Add openly licensed PDFs under
   `/srv/prepper/web/books` and run `index/index_local_pdfs.py` (and
   `index/build_pdf_index.py` as needed). Place a Gemma GGUF (the running
   box uses `gemma-4-E4B-it` with its mmproj and draft model) under
   `/srv/prepper/models`. Map tiles (`california.pmtiles`) are built with
   `scripts/build-california-tiles.sh` and are not in this repo.
5. **Hotspot** — Configure a NetworkManager AP connection named
   `prepper-hotspot` on `wlan0` at `10.42.0.1`. Choose your own SSID and
   passphrase; they are not stored in this repository. The Wi-Fi watchdog
   unit brings the AP back up if the onboard chip drops out of AP mode.
6. **Secrets** — Copy `.env.example` to `/etc/prepper-agent.env` (mode
   0600) and set `XAI_API_KEY` if you want the admin bot to use Grok.
   Without a key, or when the API is unreachable, it uses local Gemma
   through llmgate. Do not put passwords or tokens in the tree.
7. **Start** — `systemctl enable --now` the `prepper-*` units and nginx.
   Check `scripts/usr-local/bin/prepper-status`. On first boot, confirm
   the hotspot, `/library/`, Ask, and `/admin` (after login).

## Content sources

Everything intended for the library is free and legally redistributable:
Kiwix ZIM snapshots of open or public-domain works, and locally indexed
manuals published under open licenses. The catalog in `library.xml`
includes, among others:

- Wikipedia, Wiktionary, Wikibooks, Wikivoyage, WikiMed, WikiVet, WikiCiv
- Project Gutenberg (including education, American literature, and children’s literature collections)
- Appropedia, ScoutWiki, Gardenology, energypedia, Low-Tech Magazine
- Ready.gov, MedlinePlus, CDC Travelers’ Health, NHS Medicines A–Z
- Hesperian health titles (via the local books catalog): *Where There Is No Doctor*, *Where There Is No Dentist*, *Where Women Have No Doctor*, *Promoting Community Mental Health*
- FAO *The Rabbit: Husbandry, Health and Production*
- LibreTexts (medicine, biology, chemistry, physics, engineering, mathematics)
- Stack Exchange snapshots (amateur radio, home improvement, cooking, gardening, mechanics, and others)
- USDA *Guide to Home Canning*, Army Publishing Directorate (publicly released manuals), iFixit, Restarters

Download URLs used to fetch the ZIMs are in `content-lists/`. The ZIM and
PDF files themselves are not part of this repository; get them from their
publishers or the Kiwix mirrors.

## What this snapshot leaves out

- ZIM files, PDFs, PMTiles, GraphHopper graphs, model weights, and index databases
- Secrets, environment files, keys, and the hotspot SSID and passphrase
- Machine-specific hostnames, tailnet names, and local user names (replaced with placeholders)
- Operational logs, backups, and scratch reports

## License

MIT. See [LICENSE](LICENSE). Third-party front-end libraries (MapLibre GL,
pmtiles) and the content listed above remain under their own licenses.
