#!/srv/prepper/venv/bin/python
"""Build /srv/prepper/routing/addresses.db: statewide California street addresses for the Routes page, offline.

Sources (both free to redistribute / use offline):
  * USDOT National Address Database r24 (public domain, CC0): rows pre-extracted for State=CA by nad_extract.py
  * OpenStreetMap address tags from the Geofabrik California extract (ODbL, (c) OpenStreetMap contributors)
Usage: build_address_index.py CALIFORNIA.osm.pbf OUT.db NAME=FILE.tsv [NAME=FILE.tsv ...]
  Each NAME=FILE is a government address TSV (nad_extract.py / county_fetch.py layout); earlier ones win duplicates.
  Source codes in the DB: 1,2,... = the government TSVs in the order given (earlier ones win duplicates);
  100 = OpenStreetMap.
Streaming design: normalise to a TSV, external `sort`, then one merge pass (NAD first, OSM only when no point for the
same number+street lies within 300 m; government sources sort before OSM), appended to SQLite in key order. Peak RAM stays well under 1 GB.
"""
import csv, json, math, os, re, sqlite3, subprocess, sys, tempfile, time
sys.path.insert(0, "/srv/prepper/ask")
from addrsearch import norm_street, norm_city

PBF, OUT = sys.argv[1], sys.argv[2]
GOV = [a.split("=", 1) for a in sys.argv[3:]]
WORK = os.environ.get("ADDR_WORK", "/srv/prepper-data/addr")
LAT0, LAT1, LON0, LON1 = 32.3, 42.1, -124.7, -114.0          # California bounding box; drops bad (0,0) coordinates
t0 = time.time()
def log(*a): print(f"[{time.time()-t0:6.0f}s]", *a, flush=True)

def clean_num(n):
    n = re.sub(r"\s+", "", (n or "").strip().lower())
    m = re.match(r"^(\d{1,6})([a-z]?)$", n)
    return (m.group(1) + m.group(2), int(m.group(1))) if m and int(m.group(1)) > 0 else None

def centre(g):
    t, c = g["type"], g["coordinates"]
    if t == "Point": return c[1], c[0]
    pts = c[0] if t == "Polygon" else [p for poly in c for p in poly[0]] if t == "MultiPolygon" else c
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)

from collections import Counter
zc = Counter()          # (zip, city) votes, used to fill in the city on rows (mostly OSM) that only have a ZIP

def emit(w, street, nn, src, city, zipc, lat, lon):
    if city and zipc: zc[(zipc, city)] += 1
    if not (LAT0 < lat < LAT1 and LON0 < lon < LON1): return False
    w.write(f"{street}\t{nn[1]:06d}\t{nn[0]}\t{src}\t{city}\t{zipc}\t{round(lat*1e6)}\t{round(lon*1e6)}\n"); return True

raw = f"{WORK}/addr_raw.tsv"
n_gov = {}; n_osm = 0
with open(raw, "w") as w:
    for code, (name, path) in enumerate(GOV, 1):
        n_gov[name] = 0
        with open(path, newline="") as f:
            for r in csv.DictReader(f, delimiter="\t"):
                nn = clean_num(r["AddNo_Full"]); st = norm_street(r["StNam_Full"])
                if not nn or not st or not st.replace(" ", "").isascii(): continue
                city = norm_city(r["Post_City"]) or norm_city(r["Inc_Muni"])
                z = re.match(r"^(\d{5})", r["Zip_Code"] or ""); z = z.group(1) if z else ""
                try: lat, lon = float(r["Latitude"]), float(r["Longitude"])
                except ValueError: continue
                if emit(w, st, nn, code, city, z, lat, lon): n_gov[name] += 1
        log(f"{name} rows normalised: {n_gov[name]}")
    with tempfile.TemporaryDirectory(dir=WORK) as d:
        filt, seq = f"{d}/addr.osm.pbf", f"{d}/addr.gjs"
        subprocess.run(["osmium", "tags-filter", PBF, "nw/addr:housenumber", "-o", filt, "--overwrite"], check=True)
        log("osmium tags-filter done")
        subprocess.run(["osmium", "export", filt, "-f", "geojsonseq", "-o", seq, "--overwrite", "--geometry-types=point,polygon"], check=True)
        log("osmium export done")
        for line in open(seq):
            try: f = json.loads(line.strip().lstrip("\x1e"))
            except ValueError: continue
            p = f.get("properties") or {}
            nn = clean_num(re.split(r"[;,]", p.get("addr:housenumber", ""))[0]); st = norm_street(p.get("addr:street"))
            if not nn or not st or not st.replace(" ", "").isascii(): continue
            z = re.match(r"^(\d{5})", p.get("addr:postcode", "") or ""); z = z.group(1) if z else ""
            try: lat, lon = centre(f["geometry"])
            except Exception: continue
            if emit(w, st, nn, 100, norm_city(p.get("addr:city")), z, lat, lon): n_osm += 1
log(f"OSM rows normalised: {n_osm}")

srt = f"{WORK}/addr_sorted.tsv"
env = dict(os.environ, LC_ALL="C")
subprocess.run(["sort", "-t", "\t", "-k1,1", "-k2,2", "-k3,3", "-k4,4n", "-S", "1G", "-T", WORK, "-o", srt, raw], check=True, env=env)
log("sorted")

tmp = OUT + ".tmp"
if os.path.exists(tmp): os.remove(tmp)
db = sqlite3.connect(tmp)
db.executescript("""PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-100000;
CREATE TABLE addr (street TEXT NOT NULL, numi INTEGER NOT NULL, num TEXT NOT NULL, city TEXT NOT NULL, zip TEXT NOT NULL,
                   lat INTEGER NOT NULL, lon INTEGER NOT NULL, src INTEGER NOT NULL,
                   PRIMARY KEY (street, numi, num, src, lat, lon)) WITHOUT ROWID;
CREATE TABLE streets (street TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);""")

def km(a, b):
    return math.hypot((a[0] - b[0]) * 111.0, (a[1] - b[1]) * 111.0 * math.cos(math.radians(a[0])))

best = {}
for (z_, c_), n_ in zc.items():
    if n_ > best.get(z_, ("", 0))[1]: best[z_] = (c_, n_)
zip_city = {z_: c_ for z_, (c_, n_) in best.items()}
filled = 0
kept = {}; dropped_osm_dup = dropped_nad_dup = 0
batch, streets, last_street, grp_key, grp = [], [], None, None, []

def flush_group():
    global dropped_osm_dup, dropped_nad_dup
    seen_zc, pts = set(), []
    for street, numi, num, src, city, zipc, la, lo in grp:         # lower src codes (government, in argv order) sort before OSM (src 100)
        if src == 1:
            if (zipc, city) in seen_zc: dropped_nad_dup += 1; continue   # unit/duplicate points for one address
            seen_zc.add((zipc, city))
        else:                                                             # later government sources and OSM: skip if a point is already there
            if any(km((la / 1e6, lo / 1e6), (a / 1e6, b / 1e6)) < 0.3 for a, b in pts): dropped_osm_dup += 1; continue
        pts.append((la, lo)); kept[src] = kept.get(src, 0) + 1
        batch.append((street, numi, num, city, zipc, la, lo, src))

with open(srt) as f:
    for line in f:
        s, ni, num, src, city, zipc, la, lo = line.rstrip("\n").split("\t")
        if not city and zipc in zip_city: city = zip_city[zipc]; filled += 1
        k = (s, ni, num)
        if k != grp_key:
            if grp: flush_group()
            grp, grp_key = [], k
            if s != last_street: streets.append((s,)); last_street = s
        grp.append((s, int(ni), num, int(src), city, zipc, int(la), int(lo)))
        if len(batch) >= 50000:
            db.executemany("INSERT OR IGNORE INTO addr VALUES (?,?,?,?,?,?,?,?)", batch); batch = []
        if len(streets) >= 50000:
            db.executemany("INSERT OR IGNORE INTO streets VALUES (?)", streets); streets = []
    if grp: flush_group()
db.executemany("INSERT OR IGNORE INTO addr VALUES (?,?,?,?,?,?,?,?)", batch)
db.executemany("INSERT OR IGNORE INTO streets VALUES (?)", streets)
src_names = "; ".join(f"{i}={name}" for i, (name, _) in enumerate(GOV, 1))
meta = {"built": time.strftime("%Y-%m-%d %H:%M"), "city_filled_from_zip": filled, "gov_rows_in": json.dumps(n_gov), "osm_rows_in": n_osm,
        "kept_by_source_code": json.dumps(kept), "skipped_as_duplicate_of_a_point_within_300m": dropped_osm_dup,
        "collapsed_unit_duplicates_src1": dropped_nad_dup,
        "sources": src_names + "; 100=OpenStreetMap contributors (ODbL)"}
db.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
db.commit(); db.execute("VACUUM"); db.close()
os.replace(tmp, OUT)
for p in (raw, srt): os.remove(p)
log("DONE", json.dumps(meta), f"{os.path.getsize(OUT)/1e6:.0f} MB")
