<p align="center"><img src="assets/lantern-logo.jpg" alt="Lantern" width="260"></p>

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

> **Lantern Portable** — a Windows thumb-drive edition of Lantern: no install,
> just unzip to an exFAT drive and run `Lantern.exe`. It includes the library,
> a ZIM downloader, Ask/Translate, routes, Places, and Preparedness Coach.
> Repo: [rhammersmith/lantern-portable](https://github.com/rhammersmith/lantern-portable) ·
> [Latest release](https://github.com/rhammersmith/lantern-portable/releases/latest)

<p align="center">
  <img src="assets/screenshots/home.png" alt="Lantern home page" width="49%">
  <img src="assets/screenshots/routes.png" alt="Offline driving route on the California map" width="49%">
</p>
<p align="center">
  <img src="assets/screenshots/ask-grok-phone.png" alt="Ask: a cited answer, labeled with the engine that wrote it" width="24%">
  <img src="assets/screenshots/coach-gaps-phone.png" alt="Preparedness Coach: prioritized gap list for a sample household" width="24%">
  <img src="assets/screenshots/library.png" alt="Offline library (Kiwix)" width="49%">
</p>
<p align="center"><sub>Real pages from the box (Coach shows a sample household). Ask: phone width, answered by Grok in online mode with the same library sources and citations.</sub></p>

## Built with Grok

- **Built with Grok Build and Grok Bot.** Starting 26 November 2026, the software, setup scripts, content
  curation, tests and documentation in this repository were written and run on the Pi by Grok (Grok Build and
  a Grok Bot agent working over SSH), with the owner directing and approving each step.
  [Lantern Portable](https://github.com/rhammersmith/lantern-portable) was built the same way.
- **The Grok API powers the admin bot** (tool calling with Confirm cards for risky actions) and the
  **optional online mode for Ask and Translate** (see [Optional: Grok online mode](#optional-grok-online-mode)).
- **Gemma runs everything offline.** Gemma 4 E4B on llama.cpp answers on the device, and it is the automatic
  fallback whenever no Grok key is set or the internet is down.

## What it does

- **Library** — [Kiwix](https://kiwix.org) serves a catalog of free and
  legally redistributable ZIM snapshots (Wikipedia, Wikibooks, Project
  Gutenberg, Stack Exchange, LibreTexts, Appropedia, Ready.gov, medical
  references, and others listed in `library.xml`).
- **Ask** — A retrieval pipeline (`ask/retrieve.py`) searches the Kiwix
  library and a local PDF index, then a local [Gemma](https://ai.google.dev/gemma)
  model (via [llama.cpp](https://github.com/ggerganov/llama.cpp) `llama-server`)
  writes a cited answer. You can attach a photo: the same model describes it,
  then the library is searched. Quick reference cards lead some first-aid and
  safety answers. With an optional Grok API key and internet, Grok can write
  the answer from the same sources instead, with automatic fallback to Gemma
  (see [Optional: Grok online mode](#optional-grok-online-mode)).
- **Chat** — A multi-turn conversation at `/chat.html` with the same local
  model. Attach a photo, PDF, or text file, and optionally search the library
  once. Fenced `mermaid` and `svg` blocks render as diagrams on the box
  (bundled Mermaid, no CDN). Invalid diagrams fall back to the source.
  Ask uses the same offline renderer when an answer includes those fences.
- **Vision** — Gemma 4 looks at photos on Ask (what is this, then a cited
  answer) and on Translate (read the visible text, then translate it). See
  [Vision](#vision).
- **Translation** — The `/translate` page turns typed text, a photo of text,
  or a short voice memo into one of 20 languages, offline, using the same
  Gemma model. Ask, Chat, and Translate share the one-job AI queue. See
  [Translation](#translation).
- **Audio** — Translate can transcribe and then translate a short voice memo
  or a live recording (HTTPS only). There is no separate speech-to-text or
  text-to-speech engine, and longer recordings are not yet split into chunks.
  See [Audio](#audio).
- **Priority AI queue** — `prepper-llmgate` sits in front of llama-server so
  admin-bot requests go first while Ask and Translate wait their turn.
- **Admin bot** — A Grok-powered operator (PAM password login, session
  lockout, Confirm cards for risky actions) that can check services, disks,
  the hotspot, and the library, with Gemma as the offline fallback.
- **Hotspot and remote access** — NetworkManager runs an access point
  (`10.42.0.1`) with a captive portal. nginx is the only public door on
  port 80, and optionally on `10.42.0.1:443` for a trusted HTTPS name on
  the hotspot (see [Optional: trusted HTTPS on the hotspot](#optional-trusted-https-on-the-hotspot)).
  An nftables ruleset limits the Wi-Fi interface to the web server,
  DNS, and DHCP. The same site is reachable on the LAN and over Tailscale;
  the admin bot is also published on the tailnet.
- **Maps, routes, and places** — An offline California map (MapLibre +
  PMTiles), GraphHopper routing, and a local store directory built from
  OpenStreetMap (the **Places** page, still served at `/supplies/`).
- **Preparedness Coach** — An offline household checklist at `/prep/`: who
  lives here, what you already have, and a prioritized list of what to get
  for six emergency scenarios. See [Preparedness Coach](#preparedness-coach).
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
    NGX["nginx :80 / AP :443"]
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

## Optional: Grok online mode

Lantern is built to work with no internet. If a Grok API key is configured, Ask and Translate can let
[Grok](https://docs.x.ai) write the answer while the box is online. It is **off unless a key is configured**.

- **Same retrieval.** Lantern still searches its own library, quick-reference cards and PDF index, and sends
  Grok the same numbered excerpts, so answers keep the same sources and `[1]` citations. Only the writing step
  goes online. Photos and voice memos always stay on the device and use Gemma.
- **Same safety rules.** Grok gets Ask's system prompt plus extra rules: no doses, powder charges or wild-plant
  edibility calls unless they are in an excerpt, and quick-reference cards lead.
- **Automatic fallback.** Before each answer, Lantern opens a TCP connection to the API host with a 3 s timeout
  (the result is cached for 30 s). If there is no key, no internet, no first output within 45 s, a stream over
  120 s, or any HTTP error, the local Gemma model answers instead. Any partial Grok text is cleared first.
- **You can see which engine answered.** Ask shows *Answered by Grok (online)* or *Answered by Gemma (offline)*,
  and Translate notes the engine too. When online mode is available, the Ask page shows an **Answers: Auto /
  Offline only** toggle. The choice is saved per device, and Translate follows it.
- **Privacy:** online mode sends your question and the matching library excerpts to xAI. Turn it off box-wide
  with `"online_mode": "offline"` in `ask/ask_config.json`, which is read on every request.

Configuration (read on every request, no restart):

| Setting | Where | Default |
|---|---|---|
| API key | `XAI_API_KEY` in the environment, or in `/etc/prepper-agent.env` (the admin bot's file; change the path with `LANTERN_GROK_ENV_FILE`) | none, so online mode is off |
| Mode | `online_mode` in `ask/ask_config.json`: `auto` or `offline` | `auto` |
| Model | `grok_model` in `ask/ask_config.json` | `grok-4.7` (xAI's recommended chat model, December 2026) |

The web backend reads the key file, so the user that runs it needs read access (for example `root:<service group>`,
mode `0640`). It uses xAI's OpenAI-compatible `POST https://api.x.ai/v1/chat/completions` with streaming.
`GET /api/online` reports whether a key is set, the mode, the model and whether the API is reachable. It never
returns the key. The test harness runs offline by default (`tests/run_tests.sh --engine offline`). Pass
`--engine auto` to include Grok.

## Vision

Ask and Translate both send photos to the same local Gemma 4 model. On the
box, `llama-server` loads a multimodal projector (`--mmproj`) alongside the
text model, so image (and experimental audio) input is available without a
second service.

**How to use it**

- On **Ask**, type a question, use **Take photo** or **Choose photo**, or
  both, then submit. If you send only a photo, Ask uses a default question
  ("What is this, and what should I know about it?"). The model first
  writes a short, literal description, the library is searched for that
  name, and the answer is written from the excerpts. A second "rewrite the
  search query" model call is skipped on purpose, so the photo stays in
  llama.cpp's single slot instead of being processed twice.
- On **Translate**, the same buttons send a photo of text. The model
  transcribes the visible words, then translates them into the language you
  picked. The page shows the transcription and the translation separately.
- Use a real browser, not the small captive-portal sign-in window. Photos
  that live only in iCloud cannot be read offline; take a new photo or pick
  one stored on the phone.
- Identification is a first guess, not a diagnosis. The Ask prompt tells
  the model never to call a wild plant or mushroom safe to eat from a
  photo.

**Models and engines**

The running box uses these files under `/srv/prepper/models`, all from
[unsloth/gemma-4-E4B-it-qat-GGUF](https://huggingface.co/unsloth/gemma-4-E4B-it-qat-GGUF)
(base model: [google/gemma-4-E4B-it](https://huggingface.co/google/gemma-4-E4B-it),
[Gemma license](https://ai.google.dev/gemma/docs/gemma_4_license)):

- `gemma-4-E4B-it-qat-UD-Q4_K_XL.gguf` — text model, about 4.2 GB
- `mmproj-F16.gguf` — vision and audio projector, about 990 MB (the unit
  file on the box points at this file as `gemma-4-E4B-it-qat-mmproj-F16.gguf`)
- `mtp-gemma-4-E4B-it.gguf` — Multi-Token Prediction draft model, about 57 MB,
  used with `--spec-type draft-mtp`

`llama-server` is started with context 4096, 4 threads, thinking off, and
`--cache-ram 1024`. llama.cpp reports vision, video, and audio modalities
once the projector is loaded; only photos are exposed in the web UI.

**Limits**

- Photos are resized (Ask: 768 px on the long side; Translate: 1024 px)
  and saved as JPEG at quality 85. EXIF, including GPS, is stripped.
  JPEG, PNG, and HEIF/HEIC (via `pillow-heif`) can be read.
- Translate rejects photos larger than 8 MB. Ask has no separate cap;
  nginx allows request bodies up to 25 MB.
- The owner's manual estimates about 40 seconds for a text question and
  about 60 seconds for a photo. The Ask page itself says answers take
  about 15–60 seconds. A photo that has to be processed again after
  leaving the model slot takes on the order of 30 seconds just for that
  step.

## Translation

There is no separate translation engine (no Argos, NLLB, or Bergamot).
The `/translate` page (`web/translate.html`) posts to `/api/translate` in
the Ask backend (`ask/app.py`), which prompts the same Gemma 4 model
through the LLM queue. Source language can be auto-detected or chosen;
the default target is Spanish (Mexico), with everyday Mexican wording
(for example *cloro* for bleach, not *lejía*). Arabic and Farsi results
are shown right-to-left.

The 20 languages on the page and in `/api/languages` are: English,
Spanish (Mexico), Simplified Chinese, Traditional Chinese, Tagalog,
Vietnamese, Korean, Japanese, Arabic, Hindi, Punjabi, Russian, Ukrainian,
Portuguese, French, German, Italian, Farsi, Armenian, and Thai. Any of
these can be the source or the target.

**How to use it**

- Open **Translate** from the home page. Type or paste up to 1,500
  characters, add a photo of text, or add a short voice memo, pick the
  languages, and tap **Translate**. You can add a short hint in the text
  box with a photo or a recording.
- Ask and Translate share a single AI slot. The pages poll `/api/queue`
  and show when the other is busy.
- Output is machine translation from a small offline model. The page
  warns you to double-check medical doses, names, and numbers against the
  original.

**Limits**

- The Translate page estimates about 10 seconds for text, about 15
  seconds for a short voice clip, and about a minute for a photo. Those
  are the times shown in the UI, not timed benchmarks from this snapshot.
- A photo and a voice memo cannot be sent in the same request.
- Quality varies by language; this is a general multilingual model, not
  a dedicated translation pair for each language.

## Audio

Voice input is also handled by Gemma 4's multimodal projector, not by a
separate speech-to-text tool such as Whisper, and the box does not speak
translations aloud (no Piper or other text-to-speech service). llama.cpp
logs that audio input is experimental and may have reduced quality.
There is no audio or podcast library, and no transcript collection, in
this software.

**How to use it**

- On Translate, use **Voice memo** (or **Choose any file** if a file is
  greyed out) to upload a short recording. Common phone formats such as
  WAV, M4A, AAC, MP3, OGG, and WebM are accepted. The page converts the
  clip in the browser to 16 kHz mono WAV before upload.
- **Hold to talk** records from the microphone, but only on a secure
  (HTTPS) page. It is hidden on the plain HTTP hotspot address
  (`http://10.42.0.1`). After you set up [trusted HTTPS on the
  hotspot](#optional-trusted-https-on-the-hotspot), open Translate at
  `https://lantern.<tailnet>.ts.net/translate` while joined to the
  Lantern Wi-Fi — that page is trusted and works with no internet. You
  can also upload a voice memo, or use the same address over Tailscale.
- iPhone Voice Memos: open the memo, use the … menu, Save to Files, then
  pick it on the Translate page (use **Choose any file** if it is greyed
  out).
- The model transcribes the speech, then translates the transcript into
  the target language. Both are shown on the page.

**Limits**

- Recordings are capped at about 30 seconds and 5 MB. The live recorder
  stops at 30 seconds. Longer files are not split into chunks: work on
  chunked translation of longer audio (and video) was started and then
  stopped before it landed, so a clip over the limit is trimmed or
  rejected rather than processed in pieces.
- If the browser cannot decode a file, the server will try `ffmpeg` when
  it is on `PATH`; the usual path is the in-browser conversion on the
  Translate page.
- The same 20-language list and shared AI queue apply as for text and
  photo translation.

## Preparedness Coach

`/prep/` is an offline household checklist. It needs no internet and no AI: the lists are fixed JSON files and the
math is plain Python.

1. **Household** — adults, kids, infants, pets, and whether anyone takes prescriptions, relies on a powered medical
   device, or uses a mobility aid (those switch on the matching items).
2. **Scenario** — one or more of: power outage 1-3 days, power outage 1-2 weeks, water outage, earthquake, wildfire
   evacuation (go bags), general disaster. When several are picked, each item uses the most days and the highest
   priority. An optional "days" field overrides them.
3. **Survey** — one category at a time, each item answered *Have enough*, *Some* (quantity, expiry date, location)
   or *None*. Answers save as you tap.
4. **Gaps** — a list sorted by priority (critical, important, nice) and then by how much is missing, with expired
   and soon-expiring items flagged. It prints cleanly and downloads as CSV.

The **Inventory** tab edits, adds and deletes items (including your own), and colors expired items red and items
expiring within 90 days amber. The **Guidance** tab shows the advice for each category: water and food, medical,
sanitation, tools, power and communications, documents and irreplaceables, kids and infants, pets, and go bags.

**Gap math.** `needed = amount × (people | pets | infants | 1) × days` (days only for "per day" rules);
`have` = the sum of non-expired quantities, and any non-expired line marked *Have enough* covers the item;
`gap = max(0, needed − have)`. For example, 4 people for 3 days need 12 gallons of water.

**Sources.** `prep/catalog.json` (83 items) and `prep/scenarios.json` (6 scenarios) paraphrase public-domain US
government guidance: Ready.gov (FEMA), CDC and NOAA/NWS. Every item links its source. Quantities come from the
source where it gives one (CDC: at least 1 gallon of water per person per day for 3 days, 2 weeks if possible);
where it doesn't, the note says the count is a Lantern default. Medicine items say what to keep, never doses.

**Files and service.**

```
prep/catalog.json, scenarios.json   master lists (installed to /srv/prepper/prep/)
prep/gaps.py, app.py                storage and gap math; FastAPI app on 127.0.0.1:8094
prep/prepper-prep.service           systemd unit (replace BOX_USER); sandboxed, localhost only
prep/nginx-prep-location.conf       add to the nginx locations: /api/prep/ -> :8094, /prep and /places redirects
web/prep/index.html                 the page (no external scripts or fonts)
/srv/prepper-data/prep/prep.db      household and inventory (SQLite, created on first use)
/srv/prepper-data/backups/prep/     one copy of prep.db per day, last 30 kept
```

**API.** Reads: `GET /api/prep/catalog`, `/household`, `/inventory`, `/gaps?scenario=a,b[&days=N][&format=csv]`,
`/export`. Writes take JSON only and refuse cross-site requests: `PUT /household`, `POST /survey`,
`POST|PUT|DELETE /inventory[/id]`, `POST /import` and `POST /clear` (both need `"confirm": true`). Anyone who can
open the site (hotspot, LAN, tailnet) can edit the inventory, as with the rest of the site. The MCP server's
`prep_gaps` tool reads the gap list but can't change anything.

**Backup and restore format.** *Export JSON* downloads, and *Import JSON* accepts:

```json
{"format": "lantern-preparedness-coach", "version": 1, "exported_at": "2026-12-06T12:00:00",
 "household": {"adults": 2, "kids": 2, "infants": 0, "pets": 1, "prescriptions": true, "power_device": false,
               "mobility": false, "notes": "", "scenarios": ["outage_short"]},
 "inventory": [{"item_id": "water", "custom_name": null, "category": "water_food", "qty": 5, "unit": "gallons",
                "expires": "2027-06-01", "location": "garage", "status": "some", "notes": "",
                "confirmed_at": "2026-12-06T12:00:00"},
               {"item_id": null, "custom_name": "Propane canisters", "category": "custom", "qty": 4, "unit": "cans",
                "expires": null, "location": "shed", "status": "some", "notes": "", "confirmed_at": null}]}
```

`item_id` must be an id from `catalog.json`, or null with a `custom_name`. `status` is `enough`, `some` or `none`;
`expires` is `YYYY-MM-DD` or null. Import adds to the inventory, or replaces it when *Replace* is ticked.

## Read-only MCP server

`mcp/` holds a small read-only [MCP](https://modelcontextprotocol.io) server (streamable HTTP at `/mcp`) that lets
a laptop or coding assistant search and read the library, look up addresses and routes, check places, read the
Preparedness Coach gap list, and read box health. It is reachable only from the hotspot and the tailnet, and never exposes Ask, Translate or admin. See
[mcp/README.md](mcp/README.md).

## Repository layout

```
ask/                 Ask and Chat backend (app.py, chat.py, retrieve.py)
web/                 Front end, guides, vendor JS, books catalog
agent/               Admin bot, helpers, recipes, llmgate
index/               PDF index builders
supplies/            OpenStreetMap places-directory builders (Places page)
prep/                Preparedness Coach lists, gap math, API service and nginx location
routing/             GraphHopper example config, place and street-address search scripts (docs/ADDRESSES.md)
scripts/             Host scripts (Wi-Fi watchdog, status, ZIM helpers, tile build)
systemd/             prepper-* unit files
firewall/            nftables ruleset for the hotspot
nginx/               Site, optional hotspot HTTPS, proxy snippets, and the /mcp location
mcp/                 Read-only MCP server (library, places, routes, supplies, prep gaps, status)
etc/                 dnsmasq captive-portal, optional HTTPS DNS pin, and PAM snippets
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
   box uses `gemma-4-E4B-it-qat-UD-Q4_K_XL` with its mmproj and MTP draft
   model; download links are in [Vision](#vision)) under
   `/srv/prepper/models`. Map tiles (`california.pmtiles`) are built with
   `scripts/build-california-tiles.sh` and are not in this repo.
5. **Hotspot** — Configure a NetworkManager AP connection named
   `prepper-hotspot` on `wlan0` at `10.42.0.1`. Choose your own SSID and
   passphrase; they are not stored in this repository. The Wi-Fi watchdog
   unit brings the AP back up if the onboard chip drops out of AP mode.
6. **Secrets** — Copy `.env.example` to `/etc/prepper-agent.env` (owner
   root, group of the service user, mode 0640) and set `XAI_API_KEY` if you
   want the admin bot, and optionally Ask/Translate online mode, to use Grok.
   Without a key, or when the API is unreachable, both use local Gemma.
   Do not put passwords or tokens in the tree.
7. **Start** — `systemctl enable --now` the `prepper-*` units and nginx.
   Check `scripts/usr-local/bin/prepper-status`. On first boot, confirm
   the hotspot, `/library/`, Ask, and `/admin` (after login).
8. **Optional: trusted HTTPS on the hotspot** — Follow the section below
   if you want Hold to talk to work on the Wi-Fi AP without internet.


## Optional: trusted HTTPS on the hotspot

The captive portal stays at `http://10.42.0.1`. Browsers only treat a page
as a secure context (needed for the Translate microphone) when it is
served over HTTPS with a trusted certificate. Tailscale already issues a
Let's Encrypt certificate for the box MagicDNS name
(`lantern.<tailnet>.ts.net`) and serves the site on the tailnet. The same
certificate can be used on the hotspot, so a phone joined to the Lantern
Wi-Fi can open that name over HTTPS with no internet.

This is optional. Skip it if you only use Hold to talk over Tailscale, or
if you are fine uploading a voice memo on the plain HTTP address.

1. Write your MagicDNS name (for example `lantern.<tailnet>.ts.net`) to
   `/etc/lantern/tls/domain`. Install `scripts/usr-local/sbin/lantern-hotspot-cert`
   and `scripts/usr-local/sbin/lantern-https-enable` to `/usr/local/sbin`.
2. Run `lantern-hotspot-cert` once while the box can reach the internet.
   It writes `/etc/lantern/tls/lantern.crt` and `lantern.key` (key mode
   `0600`, root-owned) using `tailscale cert`.
3. Install `nginx/snippets/lantern-locations.conf` as
   `/etc/nginx/snippets/lantern-locations.conf`, use `nginx/site.conf` as
   the port-80 site, and install `nginx/hotspot-https.conf` as
   `/etc/nginx/sites-available/lantern-hotspot-https` after replacing
   `lantern.<tailnet>.ts.net` with the same MagicDNS name. The HTTPS
   server listens only on `10.42.0.1:443` so it does not bind `0.0.0.0`
   or the tailnet address — `tailscale serve` already owns port 443 on
   the tailnet.
4. Install `systemd/nginx-lantern-https.conf` as
   `/etc/systemd/system/nginx.service.d/lantern-https.conf`. The
   `ExecStartPre` hook runs `lantern-https-enable`, which creates the
   `sites-enabled` symlink only when the cert files exist, so nginx can
   still start (and port 80 still works) after a reboot if the cert is
   missing.
5. Install `etc/dnsmasq-hotspot-https.conf` into NetworkManager's shared
   dnsmasq directory (again replacing the MagicDNS placeholder). The
   existing wildcard already answers every name with `10.42.0.1`; this
   pin just makes the secure hostname explicit. Reactivate the
   `prepper-hotspot` connection only if you need dnsmasq to reread the
   file; that briefly drops Wi-Fi clients. The hotspot watchdog uses
   that connection id, so do not rename it.
6. Allow TCP 443 inbound on the hotspot interface only, in
   `firewall/nftables-prepper.nft`. Leave other ports unchanged.
7. Enable the weekly timer: `systemd/lantern-hotspot-cert.service` and
   `lantern-hotspot-cert.timer`. It renews the cert, reloads nginx only
   if the files changed, and logs to the journal and
   `/srv/prepper/logs/hotspot-cert.log`. Let's Encrypt certificates last
   about 90 days; the box needs occasional internet to renew.
8. Check with
   `curl --resolve lantern.<tailnet>.ts.net:443:10.42.0.1 https://lantern.<tailnet>.ts.net/translate`
   (no `-k`; the certificate should verify) and
   `dig @10.42.0.1 lantern.<tailnet>.ts.net` (should return `10.42.0.1`).
   Confirm `http://10.42.0.1/` and the captive-portal probes still work,
   and that Tailscale HTTPS on the tailnet is unchanged.

On a phone: join the Lantern Wi-Fi, then open
`https://lantern.<tailnet>.ts.net/translate` in the real browser (not the
small sign-in window). If the page does not load, turn off cellular data
and any private DNS / iCloud Private Relay for a moment so the phone uses
the hotspot's DNS.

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
pmtiles, Mermaid 13.0.0 in `web/vendor/`) and the content listed above remain
under their own licenses. Mermaid is MIT; see `web/vendor/MERMAID-LICENSE.txt`.
