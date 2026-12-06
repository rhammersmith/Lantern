#!/usr/bin/env python3
"""Build /srv/prepper/web/supplies/supplies.json (the offline Supplies page data) from the OpenStreetMap
extract of the Example County Bay area, plus the owner's notes (notes.json).

Rebuild after new map data or new notes:  python3 /srv/prepper/supplies/build_supplies.py
Map data: /srv/prepper-data/osm/norcal-latest.osm.pbf (Geofabrik). Extract steps are in refresh_osm() below.
"""
import json
import math
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from supplies_data import BRAND_EXTRA, CAT_WORDS, CATS, FEED_NAME, FEED_SHOPS, ITEMS, UNNAMED_OK  # noqa: E402

OSM = Path("/srv/prepper-data/osm")
SEQ = OSM / "bay-supplies.geojsonseq"
NOTES = Path("/srv/prepper/supplies/notes.json")
EXTRA = Path("/srv/prepper/supplies/extra_places.json")   # places the owner added that OpenStreetMap is missing
OUT = Path("/srv/prepper/web/supplies/supplies.json")
PLACES_DB = Path("/srv/prepper/routing/places.db")
HOME = (36.6002, -121.8947)   # Example County
BBOX = (-122.55, 35.95, -120.95, 37.25)   # lon/lat box, about 40 miles around home
FILTERS = ["nwr/shop", "nwr/amenity=pharmacy,hospital,clinic,doctors,dentist,veterinary,fuel,drinking_water,water_point,marketplace,"
           "charging_station,fire_station,police,ranger_station,post_office,townhall,community_centre,library,bank,atm,food_bank,social_facility",
           "nwr/healthcare", "nwr/craft=electrician,plumber,hvac,welder,metal_construction,key_cutter,carpenter,electronics_repair,sawmill",
           "nwr/emergency=defibrillator,ambulance_station"]


def refresh_osm():
    """Cut the local area out of the Northern California file and keep only stores and services."""
    src = OSM / "norcal-latest.osm.pbf"
    bay, sup = OSM / "bay.osm.pbf", OSM / "bay-supplies.osm.pbf"
    subprocess.run(["osmium", "extract", "-b", ",".join(map(str, BBOX)), str(src), "-o", str(bay), "--overwrite"], check=True)
    subprocess.run(["osmium", "tags-filter", str(bay), *FILTERS, "-o", str(sup), "--overwrite"], check=True)
    subprocess.run(["osmium", "export", str(sup), "-f", "geojsonseq", "-o", str(SEQ), "--overwrite", "-a", "type,id"], check=True)


def miles(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(h))


def centre(geom):
    t, c = geom["type"], geom["coordinates"]
    if t == "Point":
        return c[1], c[0]
    pts = []
    def walk(x):
        if isinstance(x[0], (int, float)):
            pts.append(x)
        else:
            for y in x:
                walk(y)
    walk(c)
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


MATCH = {}
for key, (_, tags, _) in CATS.items():
    for t in tags:
        MATCH.setdefault(t, []).append(key)


def cats_for(p):
    found = []
    for k in ("shop", "amenity", "healthcare", "craft", "emergency", "social_facility"):
        v = p.get(k)
        if v:
            for c in MATCH.get(f"{k}={v}", []):
                if c not in found:
                    found.append(c)
    brand = (p.get("brand") or p.get("name") or "").lower()
    for b, extra in BRAND_EXTRA.items():
        if b in brand:
            found += [c for c in extra if c not in found]
    if p.get("shop") in FEED_SHOPS and re.search(FEED_NAME, p.get("name") or ""):
        found = ["farm"] + [c for c in found if c not in ("farm", "farmstand")]
    if p.get("amenity") == "social_facility" and p.get("social_facility") not in ("food_bank", "shelter", "outreach", "soup_kitchen"):
        found = [c for c in found if c != "foodbank"]
    return found


def addr(p):
    street = " ".join(x for x in (p.get("addr:housenumber"), p.get("addr:street")) if x)
    return street, p.get("addr:city", "")


def towns():
    """Starting points for distances: towns and cities near home, from the routing places list."""
    out = [["Example County", HOME[0], HOME[1]]]
    try:
        db = sqlite3.connect(f"file:{PLACES_DB}?mode=ro", uri=True)
        for name, kind, lat, lon in db.execute("select name, kind, lat, lon from places where kind in ('place city', 'place town', 'place village')"):
            lat, lon = float(lat), float(lon)
            if BBOX[1] <= lat <= BBOX[3] and BBOX[0] <= lon <= BBOX[2] and name not in [t[0] for t in out]:
                out.append([name, round(lat, 5), round(lon, 5)])
    except Exception:
        pass
    return [out[0]] + sorted(out[1:], key=lambda t: t[0])


def build():
    notes = json.loads(NOTES.read_text()) if NOTES.exists() else {}
    places, seen = [], set()
    for line in SEQ.open():
        line = line.strip().lstrip("\x1e")
        if not line:
            continue
        f = json.loads(line)
        p = f["properties"]
        cs = cats_for(p)
        if not cs:
            continue
        name = (p.get("name") or p.get("brand") or "").strip()
        if not name and not (set(cs) & UNNAMED_OK):
            continue
        if not name:
            name = CATS[cs[0]][0]
        try:
            lat, lon = centre(f["geometry"])
        except Exception:
            continue
        pid = f"{p.get('@type', 'n')[0]}{p.get('@id', '')}"
        key = (name.lower(), round(lat, 3), round(lon, 3))
        if key in seen or pid in seen:
            continue
        seen.update((key, pid))
        street, city = addr(p)
        places.append([pid, name, cs, round(lat, 5), round(lon, 5), street, city,
                       p.get("phone") or p.get("contact:phone") or "", p.get("opening_hours", ""),
                       p.get("website") or p.get("contact:website") or "", round(miles(HOME, (lat, lon)), 1)])
    notes = {k: list(v) for k, v in notes.items()}
    for e in (json.loads(EXTRA.read_text()) if EXTRA.exists() else []):
        cs = [c for c in e.get("cats", []) if c in CATS]
        if not cs:
            continue
        lat, lon = float(e["lat"]), float(e["lon"])
        places.append([e["id"], e["name"], cs, round(lat, 5), round(lon, 5), e.get("street", ""), e.get("city", ""),
                       e.get("phone", ""), e.get("hours", ""), e.get("website", ""), round(miles(HOME, (lat, lon)), 1)])
        notes.setdefault(e["id"], []).insert(0, {"when": e.get("added", ""), "text": "Added by the owner (not on OpenStreetMap)." +
                                                 (f" Source: {e['source']}." if e.get("source") else "")})
    places.sort(key=lambda r: r[-1])
    data = {
        "built": time.strftime("%Y-%m-%d"), "source": "OpenStreetMap (Geofabrik Northern California extract)",
        "home": list(HOME),
        "fields": ["id", "name", "cats", "lat", "lon", "street", "city", "phone", "hours", "website", "miles_from_examplecounty"],
        "cats": {k: {"label": v[0], "has": v[2]} for k, v in CATS.items()},
        "items": [{"label": l, "words": w, "cats": c} for l, w, c in ITEMS] +
                 [{"label": v[0], "words": f"{k} {v[0]} {CAT_WORDS.get(k, '')}", "cats": [k]} for k, v in CATS.items()],
        "towns": towns(), "places": places, "notes": notes,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":"), ensure_ascii=False))
    tmp.replace(OUT)
    counts = {}
    for r in places:
        for c in r[2]:
            counts[c] = counts.get(c, 0) + 1
    print(f"{len(places)} places, {len(notes)} with notes, {OUT.stat().st_size // 1024} KB -> {OUT}")
    print(", ".join(f"{k} {counts.get(k, 0)}" for k in CATS))


if __name__ == "__main__":
    if "--refresh" in sys.argv:
        refresh_osm()
    build()
