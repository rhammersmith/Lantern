#!/srv/prepper/venv/bin/python
"""Offline California place search for the Routes page.

Pulls named places and useful points of interest out of the OSM .pbf with osmium,
then stores them in SQLite FTS5: /srv/prepper/routing/places.db (name, kind, city, lat, lon).
"""
import json, os, sqlite3, subprocess, sys, tempfile

PBF = "/srv/prepper-data/osm/california-latest.osm.pbf"   # moved to the SSD; street addresses live in addresses.db, see build_address_index.py
DB = "/srv/prepper/routing/places.db"
# What people would want to route to in an emergency, plus towns and landmarks.
FILTERS = [
    "n/place=city,town,village,hamlet,suburb,neighbourhood,locality",
    "nwr/amenity=hospital,clinic,doctors,pharmacy,dentist,veterinary,fire_station,police,ranger_station,"
    "fuel,charging_station,drinking_water,water_point,shelter,school,college,university,library,townhall,"
    "community_centre,place_of_worship,post_office,bank,marketplace,toilets,shower,emergency_service",
    "nwr/emergency=ambulance_station,assembly_point,defibrillator",
    "nwr/healthcare", "nwr/shop=supermarket,convenience,hardware,doityourself,farm,outdoor,chemist,general,"
    "department_store,bicycle,car_repair,gas",
    "nwr/tourism=camp_site,caravan_site,alpine_hut,wilderness_hut,hotel,motel,information",
    "nwr/leisure=park,nature_reserve,marina,sports_centre",
    "nwr/natural=peak,spring,beach,bay", "nwr/waterway=waterfall",
    "nwr/aeroway=aerodrome,helipad", "nwr/railway=station", "nwr/boundary=national_park,protected_area",
]
KIND_KEYS = ["place", "amenity", "emergency", "healthcare", "shop", "tourism", "leisure", "natural",
             "waterway", "aeroway", "railway", "boundary"]

def centroid(geom):
    t, c = geom["type"], geom["coordinates"]
    pts = ([c] if t == "Point" else c if t == "LineString" else c[0] if t == "Polygon"
           else [p for poly in c for p in poly[0]] if t == "MultiPolygon" else [])
    if not pts: return None
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)

with tempfile.TemporaryDirectory(dir="/srv/prepper/routing") as d:
    filt, seq = f"{d}/poi.osm.pbf", f"{d}/poi.geojsonseq"
    subprocess.run(["osmium", "tags-filter", PBF, *FILTERS, "-o", filt, "--overwrite"], check=True)
    subprocess.run(["osmium", "export", filt, "-f", "geojsonseq", "-o", seq, "--overwrite",
                    "--geometry-types=point,linestring,polygon"], check=True)
    if os.path.exists(DB): os.remove(DB)
    db = sqlite3.connect(DB)
    db.executescript("""CREATE VIRTUAL TABLE places USING fts5(name, kind, city, lat UNINDEXED, lon UNINDEXED,
                        rank_hint UNINDEXED, tokenize = 'unicode61 remove_diacritics 2');""")
    n = 0; rows = []
    for line in open(seq):
        f = json.loads(line.strip().lstrip("\x1e"))
        p = f.get("properties", {}); name = p.get("name")
        if not name: continue
        c = centroid(f["geometry"])
        if not c: continue
        key = next((k for k in KIND_KEYS if k in p), "")
        kind = f"{key} {p.get(key, '')}".replace("_", " ").strip()
        city = p.get("addr:city", "")
        hint = {"city": 9, "town": 8, "village": 7, "hospital": 7, "fire station": 6, "suburb": 5}.get(p.get(key, "").replace("_", " "), 1)
        rows.append((name, kind, city, round(c[0], 6), round(c[1], 6), hint)); n += 1
        if len(rows) >= 5000: db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?)", rows); rows = []
    db.executemany("INSERT INTO places VALUES (?,?,?,?,?,?)", rows)
    db.execute("INSERT INTO places(places) VALUES('optimize')"); db.commit(); db.execute("VACUUM")
print(f"{n} places indexed; {os.path.getsize(DB)/1e6:.0f} MB")
