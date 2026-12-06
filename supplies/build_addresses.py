#!/usr/bin/env python3
"""Street address points for the Example County Bay area (from OpenStreetMap), so an address like
'1411 North Davis Road, Salinas' can be put on the map offline. Writes /srv/prepper/supplies/addresses.db.
Rebuild after new map data: python3 /srv/prepper/supplies/build_addresses.py"""
import json, re, sqlite3, subprocess, tempfile
from pathlib import Path
OSM = Path("/srv/prepper-data/osm")
DB = Path("/srv/prepper/supplies/addresses.db")
ABBR = {"n": "north", "s": "south", "e": "east", "w": "west", "st": "street", "rd": "road", "ave": "avenue", "av": "avenue", "blvd": "boulevard",
        "dr": "drive", "ln": "lane", "ct": "court", "pl": "place", "hwy": "highway", "pkwy": "parkway", "cir": "circle", "ter": "terrace", "wy": "way"}


def norm_street(s):
    return " ".join(ABBR.get(w, w) for w in re.findall(r"[a-z0-9]+", (s or "").lower()))


def centre(g):
    pts = []
    def walk(x):
        if isinstance(x[0], (int, float)): pts.append(x)
        else:
            for y in x: walk(y)
    walk(g["coordinates"])
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)


def build():
    with tempfile.TemporaryDirectory(dir="/srv/prepper-data/osm") as td:
        pbf, seq = Path(td) / "addr.pbf", Path(td) / "addr.geojsonseq"
        subprocess.run(["osmium", "tags-filter", str(OSM / "bay.osm.pbf"), "nwr/addr:housenumber", "-o", str(pbf), "--overwrite"], check=True)
        subprocess.run(["osmium", "export", str(pbf), "-f", "geojsonseq", "-o", str(seq), "--overwrite"], check=True)
        tmp = DB.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        con = sqlite3.connect(tmp)
        con.execute("create table addr (number text, street text, city text, lat real, lon real)")
        rows = []
        for line in seq.open():
            f = json.loads(line.strip().lstrip("\x1e"))
            p = f["properties"]
            if not p.get("addr:street"):
                continue
            lat, lon = centre(f["geometry"])
            rows.append((p["addr:housenumber"].strip().lower(), norm_street(p["addr:street"]), (p.get("addr:city") or "").lower(), round(lat, 6), round(lon, 6)))
        con.executemany("insert into addr values (?,?,?,?,?)", rows)
        con.execute("create index addr_street on addr (street)")
        con.commit(); con.close()
        tmp.replace(DB)
    print(f"{len(rows)} addresses -> {DB}")


def lookup(address, city=""):
    """'1411 N Davis Rd' -> (lat, lon, how). Exact number first, else between the nearest numbers on the same street."""
    m = re.match(r"\s*(\d+)\s+(.+)", address or "")
    if not m:
        return None
    num, street = int(m.group(1)), norm_street(re.split(r",", m.group(2))[0])
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute("select number, city, lat, lon from addr where street = ?", (street,)).fetchall()
    con.close()
    city = (city or "").lower().strip()
    pts = []
    for n, c, lat, lon in rows:
        if city and c and c != city:
            continue
        if n.isdigit():
            pts.append((int(n), lat, lon))
    if not pts:
        return None
    exact = [p for p in pts if p[0] == num]
    if exact:
        return exact[0][1], exact[0][2], "exact address"
    lo = max((p for p in pts if p[0] < num), default=None)
    hi = min((p for p in pts if p[0] > num), default=None)
    if lo and hi and hi[0] - lo[0] <= 400:
        t = (num - lo[0]) / (hi[0] - lo[0])
        return round(lo[1] + t * (hi[1] - lo[1]), 6), round(lo[2] + t * (hi[2] - lo[2]), 6), f"between {lo[0]} and {hi[0]}"
    near = min(pts, key=lambda p: abs(p[0] - num))
    if abs(near[0] - num) <= 100:
        return near[1], near[2], f"next to number {near[0]}"
    return None


if __name__ == "__main__":
    build()
