#!/usr/bin/env python3
"""Lantern read-only MCP server (streamable HTTP).

Wraps the services that already run on this box, over localhost only:
  library_search / read_article  -> kiwix-serve  (127.0.0.1:8099, /library)
  places_search / route          -> the web backend's /api/places and /api/route (127.0.0.1:8000)
  supplies_lookup                -> the supplies directory file (web/supplies/supplies.json)
  prep_gaps                      -> Preparedness Coach gap list (GET /api/prep/gaps on 127.0.0.1:8094)
  status                         -> service health, disk, load

Nothing here writes, executes, or reaches the Ask/LLM, admin, or translate features.
Outputs are size-capped so responses stay small. Binds to 127.0.0.1; nginx fronts it at /mcp.
"""
import asyncio
import json
import math
import os
import re
import shutil
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET

import httpx
import uvicorn
from lxml import html as LH
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

KIWIX = os.environ.get("LANTERN_KIWIX", "http://127.0.0.1:8099")
WEB = os.environ.get("LANTERN_WEB", "http://127.0.0.1:8000")
GH = os.environ.get("LANTERN_GH", "http://127.0.0.1:8989")
SUPPLIES = os.environ.get("LANTERN_SUPPLIES", "/srv/prepper/web/supplies/supplies.json")
DISKS = [p for p in os.environ.get("LANTERN_DISKS", "/,/srv/prepper-data").split(",") if p]
HOSTS = [h.strip() for h in os.environ.get("LANTERN_MCP_HOSTS", "").split(",") if h.strip()]
PREP = os.environ.get("LANTERN_PREP", "http://127.0.0.1:8094")
PORT = int(os.environ.get("LANTERN_MCP_PORT", "8093"))

MAX_ARTICLE_CHARS = 6000       # hard cap per read_article call
MAX_SNIPPET = 300
HTTP_TIMEOUT = 20
RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
GATE = asyncio.Semaphore(3)    # at most 3 backend calls at once: this is a small Raspberry Pi

mcp = MCPServer(
    "lantern",
    instructions=(
        "Read-only tools for an offline Lantern drive: search and read the offline library "
        "(Wikipedia, medical, repair, survival and reference books), find addresses and places in California, "
        "get driving/walking/biking directions from the local router, look up which kinds of stores carry "
        "an item, read the household's Preparedness Coach gap list, and check the drive's health. Search first, then read_article with a link from the results."
    ),
)


def _clip(s, n):
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


async def _get(url, **kw):
    async with GATE:
        async with httpx.AsyncClient(timeout=kw.pop("timeout", HTTP_TIMEOUT), follow_redirects=False) as c:
            return await c.get(url, **kw)


# ----------------------------------------------------------------------------- library
def _kiwix_items(data):
    """kiwix sometimes returns malformed XML (a truncated <description>); recover what we can."""
    try:
        return list(ET.fromstring(data).iter("item"))
    except ET.ParseError:
        pass
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", data.decode("utf-8", "replace"))

    def clean(m):
        inner = re.sub(r"<[^>]*>?", "", m.group(1))
        return "<description>" + inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</description>"

    text = re.sub(r"<description>(.*?)</description>", clean, text, flags=re.S)
    items = []
    for block in re.findall(r"<item>.*?</item>", text, flags=re.S):
        try:
            items.append(ET.fromstring(block.encode("utf-8")))
        except ET.ParseError:
            continue
    return items


def _desc(it):
    d = it.find("description")
    return re.sub(r"<[^>]+>", "", "".join(d.itertext())) if d is not None else ""


@mcp.tool(annotations=RO)
async def library_search(query: str, limit: int = 8, start: int = 0, book: str = "") -> dict:
    """Full-text search across the offline library (all ZIM books at once).

    query: words to search for. limit: results to return (1-10). start: skip this many results (paging).
    book: optional book id to restrict the search, i.e. the segment after /library/content/ in a result link
    (for example "wikipedia_en_all_maxi_2026-08"). Returns title, book, link and a short snippet per hit;
    pass a link to read_article.
    """
    query = (query or "").strip()
    if len(query) < 2:
        return {"error": "query is too short"}
    limit = max(1, min(int(limit), 10))
    start = max(0, int(start))
    params = {"pattern": query[:200], "format": "xml", "pageLength": limit, "start": start}
    if book:
        if not re.fullmatch(r"[A-Za-z0-9._\-]{1,120}", book):
            return {"error": "invalid book id"}
        params["books.name"] = book
    try:
        r = await _get(f"{KIWIX}/library/search", params=params)
        r.raise_for_status()
    except httpx.HTTPError:
        return {"error": "The library isn't responding right now."}
    total = None
    m = re.search(r"<opensearch:totalResults>([\d,]+)<", r.text)
    if m:
        total = int(m.group(1).replace(",", ""))
    out = []
    for it in _kiwix_items(r.content)[:limit]:
        link = it.findtext("link") or ""
        out.append({
            "title": it.findtext("title") or "",
            "book": it.findtext("book/title") or "",
            "link": link,
            "snippet": _clip(_desc(it), MAX_SNIPPET),
        })
    return {"query": query, "total_results": total, "start": start, "results": out}


_DROP = ("//script|//style|//nav|//header|//footer|//noscript|//*[contains(@class,'navbox')]"
         "|//*[contains(@class,'reflist')]|//*[contains(@class,'mw-editsection')]|//sup[contains(@class,'reference')]"
         "|//*[contains(@class,'infobox')]|//*[contains(@class,'hatnote')]|//table")


def _plain(content):
    doc = LH.fromstring(content)
    title = (doc.findtext(".//title") or "").strip()
    for bad in doc.xpath(_DROP):
        bad.drop_tree()
    lines = []
    for el in doc.xpath("//h1|//h2|//h3|//h4|//p|//li|//dd|//dt|//pre|//blockquote"):
        t = " ".join(el.text_content().split())
        if not t:
            continue
        if el.tag in ("h1", "h2", "h3", "h4"):
            lines.append("\n" + "#" * int(el.tag[1]) + " " + t)
        elif el.tag == "li":
            lines.append("- " + t)
        else:
            lines.append(t)
    text = "\n".join(lines).strip() or " ".join(doc.text_content().split())
    return title, text


@mcp.tool(annotations=RO)
async def read_article(link: str, offset: int = 0, max_chars: int = 4000) -> dict:
    """Read one library article as trimmed plain text, with paging.

    link: a link from library_search, like /library/content/<book>/<Article>. Tables, scripts and
    navigation are removed. max_chars (200-6000) caps the text returned; if next_offset is not null,
    call again with offset=next_offset to continue.
    """
    link = (link or "").strip().split("#")[0]
    if link.startswith("http://") or link.startswith("https://"):
        link = urllib.parse.urlsplit(link).path
    if not link.startswith("/"):
        link = "/library/content/" + link
    path = urllib.parse.unquote(link)
    if not path.startswith("/library/content/") or ".." in path.split("/") or "\x00" in path or len(path) > 600:
        return {"error": "link must be a /library/content/... path from library_search"}
    offset = max(0, int(offset))
    max_chars = max(200, min(int(max_chars), MAX_ARTICLE_CHARS))
    try:
        r = await _get(KIWIX + urllib.parse.quote(path))
    except httpx.HTTPError:
        return {"error": "The library isn't responding right now."}
    if r.status_code != 200:
        return {"error": f"article not found (HTTP {r.status_code})"}
    ctype = r.headers.get("content-type", "")
    if "html" not in ctype:
        return {"error": f"not a text article ({ctype or 'unknown type'})"}
    if len(r.content) > 8_000_000:
        return {"error": "article is too large to read"}
    try:
        title, text = await asyncio.to_thread(_plain, r.content)
    except Exception:
        return {"error": "couldn't read that page"}
    chunk = text[offset: offset + max_chars]
    nxt = offset + max_chars
    return {"title": title, "link": path, "offset": offset, "total_chars": len(text),
            "text": chunk, "next_offset": nxt if nxt < len(text) else None}


# ----------------------------------------------------------------------------- places and routes
@mcp.tool(annotations=RO)
async def places_search(query: str, lat: float | None = None, lon: float | None = None, limit: int = 5) -> dict:
    """Find a California street address or place by text ("200 N Spring St Los Angeles", "Salinas Valley Hospital",
    "nearest pharmacy"). Optional lat/lon bias the results toward a point and add a distance in miles.
    Returns name, kind, city, lat, lon. limit is 1-10.
    """
    query = (query or "").strip()
    if len(query) < 2:
        return {"error": "query is too short"}
    params = {"q": query[:200]}
    if lat is not None and lon is not None:
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            return {"error": "lat/lon out of range"}
        params.update(lat=lat, lon=lon)
    try:
        r = await _get(f"{WEB}/api/places", params=params)
        r.raise_for_status()
        rows = r.json()
    except (httpx.HTTPError, ValueError):
        return {"error": "Place search isn't responding right now."}
    limit = max(1, min(int(limit), 10))
    out = []
    for p in rows[:limit]:
        rec = {k: p.get(k) for k in ("name", "kind", "city", "lat", "lon")}
        if "lat" in params and "miles" in p:
            rec["miles"] = p["miles"]
        out.append(rec)
    return {"query": query, "results": out}


_LATLON = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


async def _resolve(s):
    m = _LATLON.match(s or "")
    if m:
        return f"{float(m.group(1))},{float(m.group(2))}", s.strip()
    r = await _get(f"{WEB}/api/places", params={"q": (s or "")[:200]})
    rows = r.json() if r.status_code == 200 else []
    if not rows:
        return None, s
    p = rows[0]
    return f"{p['lat']},{p['lon']}", f"{p['name']}, {p.get('city', '')}".strip(", ")


@mcp.tool(annotations=RO)
async def route(origin: str, destination: str, profile: str = "car", max_steps: int = 25) -> dict:
    """Turn-by-turn directions between two California points using the local offline router.

    origin / destination: "lat,lon" or text that places_search can find (an address or place name).
    profile: car, foot or bike. Returns miles, minutes and up to max_steps (1-60) steps; no map geometry.
    """
    if profile not in ("car", "foot", "bike"):
        profile = "car"
    max_steps = max(1, min(int(max_steps), 60))
    try:
        a, a_name = await _resolve(origin)
        b, b_name = await _resolve(destination)
        if not a or not b:
            return {"error": f"couldn't find {'the origin' if not a else 'the destination'}; try a street address or lat,lon"}
        r = await _get(f"{WEB}/api/route", params={"a": a, "b": b, "profile": profile}, timeout=60)
        d = r.json()
    except (httpx.HTTPError, ValueError, KeyError):
        return {"error": "The routing service isn't responding. Try again in a minute."}
    if r.status_code != 200:
        return {"error": _clip(str(d.get("error", "No route found.")), 200)}
    steps = d.get("steps", [])
    return {"from": a_name, "to": b_name, "profile": profile, "miles": d["miles"], "minutes": d["minutes"],
            "step_count": len(steps),
            "steps": [{"text": _clip(s["text"], 120), "miles": s["miles"]} for s in steps[:max_steps]],
            "truncated": len(steps) > max_steps}


# ----------------------------------------------------------------------------- supplies
_SUP = {"mtime": None, "data": None}


def _supplies():
    st = os.stat(SUPPLIES)
    if _SUP["mtime"] != st.st_mtime:
        with open(SUPPLIES) as f:
            _SUP["data"] = json.load(f)
        _SUP["mtime"] = st.st_mtime
    return _SUP["data"]


def _tokens(s):
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 2}


@mcp.tool(annotations=RO)
async def supplies_lookup(query: str, lat: float | None = None, lon: float | None = None, limit: int = 8) -> dict:
    """Which nearby places usually carry an item or kind of store ("insulin", "propane", "water filter", "pharmacy").

    Uses the OpenStreetMap-based supplies directory: it knows the TYPE of each place, not its stock, so results
    are "usually carries", never a guarantee. Sorted by distance from lat/lon (default: the directory's home
    town). limit is 1-15.
    """
    query = (query or "").strip()
    if len(query) < 2:
        return {"error": "query is too short"}
    try:
        d = await asyncio.to_thread(_supplies)
    except (OSError, ValueError):
        return {"error": "The supplies directory isn't available."}
    limit = max(1, min(int(limit), 15))
    qt = _tokens(query)
    cats, matched = {}, []
    for it in d["items"]:
        score = len(qt & _tokens(it["label"] + " " + it.get("words", "")))
        if score:
            matched.append((score, it))
    matched.sort(key=lambda x: -x[0])
    for _, it in matched[:3]:
        for rank, c in enumerate(it["cats"][:4]):
            cats.setdefault(c, rank)
    for key, c in d["cats"].items():
        if qt & _tokens(key + " " + c["label"]):
            cats.setdefault(key, 0)
    if not cats:
        return {"query": query, "matched": [], "results": [], "note": "No matching item or store type."}
    here = (lat, lon) if lat is not None and lon is not None else tuple(d["home"])
    f = {name: i for i, name in enumerate(d["fields"])}
    res = []
    for p in d["places"]:
        hit = [c for c in p[f["cats"]] if c in cats]
        if not hit:
            continue
        km = math.hypot((p[f["lat"]] - here[0]) * 111, (p[f["lon"]] - here[1]) * 89)
        res.append((0, km, p, hit))
    res.sort(key=lambda x: x[1])   # nearest first
    notes = d.get("notes", {})
    out = []
    for _, km, p, hit in res[:limit]:
        rec = {"name": p[f["name"]], "carries_type": [d["cats"][c]["label"] for c in hit],
               "street": p[f["street"]], "city": p[f["city"]], "lat": p[f["lat"]], "lon": p[f["lon"]],
               "miles": round(km / 1.609, 1)}
        for k in ("phone", "hours", "website"):
            if p[f[k]]:
                rec[k] = _clip(p[f[k]], 120)
        if p[f["id"]] in notes:
            rec["note"] = _clip(notes[p[f["id"]]][0]["text"], 200)
        out.append(rec)
    return {"query": query, "matched": [it["label"] for _, it in matched[:3]],
            "usually_carries": [d["cats"][c]["has"] for c in list(cats)[:2] if c in d["cats"]],
            "directory_built": d.get("built"), "source": d.get("source"),
            "note": "Store types only; stock is not known. Call ahead.", "results": out}


# ----------------------------------------------------------------------------- preparedness coach
@mcp.tool(annotations=RO)
async def prep_gaps(scenario: str = "", days: int | None = None, limit: int = 25, include_covered: bool = False) -> dict:
    """What this household still needs for an emergency, from the Preparedness Coach (read-only).

    scenario: comma-separated ids from outage_short, outage_long, water_outage, earthquake, wildfire_evac, general
    (empty = the scenarios saved in the Coach). days overrides each scenario's days (1-90). Needs are computed from
    the household size and the confirmed inventory with plain arithmetic from Ready.gov/CDC guidance (for example
    1 gallon of water per person per day). Items are sorted by priority (critical, important, nice) then by how much
    is missing. limit is 1-100. Also returns inventory items that are expired or expire within 90 days.
    """
    limit = max(1, min(int(limit), 100))
    q = {"scenario": (scenario or "").strip()[:200]}
    if days:
        q["days"] = max(1, min(int(days), 90))
    try:
        r = await _get(f"{PREP}/api/prep/gaps?" + urllib.parse.urlencode(q), timeout=10)
        d = r.json()
    except (httpx.HTTPError, ValueError):
        return {"error": "The Preparedness Coach service isn't available."}
    if r.status_code != 200:
        return {"error": d.get("error", f"HTTP {r.status_code}"), "scenarios": d.get("scenarios")}
    h = d.get("household", {})
    rows = [g for g in d["gaps"] if include_covered or not g["covered"]][:limit]
    return {"scenarios": d["scenarios"], "summary": d["summary"],
            "household": {k: h.get(k) for k in ("adults", "kids", "infants", "pets", "prescriptions", "power_device", "mobility")},
            "gaps": [{"item": g["name"], "priority": g["priority"], "short": g["short"], "unit": g["unit"],
                      "needed": g["needed"], "have": g["have"], "category": g["category"], "answered": g["surveyed"],
                      **({"expiry": g["flags"]} if g["flags"] else {}), "source": g["source"]} for g in rows],
            "expiry_alerts": [{k: a[k] for k in ("name", "expires", "flag")} for a in d.get("expiry_alerts", [])[:20]],
            "note": "Medicine lines say what to keep, never how much to take."}


# ----------------------------------------------------------------------------- status
def _meminfo():
    m = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            m[k] = int(v.split()[0])
    gb = lambda kb: round(kb / 1048576, 2)
    return {"ram_total_gb": gb(m["MemTotal"]), "ram_available_gb": gb(m["MemAvailable"]),
            "swap_used_gb": gb(m["SwapTotal"] - m["SwapFree"]), "swap_total_gb": gb(m["SwapTotal"])}


def _port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


@mcp.tool(annotations=RO)
async def status() -> dict:
    """Health of the drive: library, routing, web and map services, disk space, load, memory, temperature, uptime."""
    async def ok(url):
        try:
            return (await _get(url, timeout=4)).status_code == 200
        except httpx.HTTPError:
            return False

    lib, rt = await asyncio.gather(ok(f"{KIWIX}/library/"), ok(f"{GH}/health"))
    out = {"services": {"library": lib, "routing": rt, "web": await asyncio.to_thread(_port_open, 8000)}}
    out["disk"] = {}
    for p in DISKS:
        try:
            u = shutil.disk_usage(p)
            out["disk"][p] = {"free_gb": round(u.free / 1e9, 1), "total_gb": round(u.total / 1e9, 1),
                              "used_pct": round(100 * u.used / u.total)}
        except OSError:
            pass
    out["load"] = [round(x, 2) for x in os.getloadavg()]
    out["cpus"] = os.cpu_count()
    try:
        out["memory"] = _meminfo()
    except OSError:
        pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            out["cpu_temp_c"] = round(int(f.read()) / 1000, 1)
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/uptime") as f:
            out["uptime_hours"] = round(float(f.read().split()[0]) / 3600, 1)
    except (OSError, ValueError):
        pass
    out["time_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return out


# ----------------------------------------------------------------------------- app
def build_app():
    base = ["127.0.0.1:*", "localhost:*", "127.0.0.1", "localhost", "10.42.0.1", "10.42.0.1:*"]
    hosts = base + HOSTS + [h + ":*" for h in HOSTS]
    origins = [f"{s}://{h}" for h in hosts for s in ("http", "https")]
    sec = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)
    return mcp.streamable_http_app(streamable_http_path="/mcp", stateless_http=True, json_response=True,
                                   max_request_body_size=65536, transport_security=sec)


if __name__ == "__main__":
    uvicorn.run(build_app(), host="127.0.0.1", port=PORT, log_level="warning", proxy_headers=False,
                timeout_keep_alive=30)
