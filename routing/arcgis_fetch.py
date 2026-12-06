#!/srv/prepper/venv/bin/python
"""Download public address points from an ArcGIS FeatureServer/MapServer layer into the nad_extract.py TSV layout.
usage: arcgis_fetch.py LAYER_URL OUT.tsv '{"number":["F1","F2"],"street":["F..."],"city":"F","zip":"F"}'
Pages through object ids with POST (works whether or not the server supports resultOffset)."""
import csv, json, sys, time, urllib.parse, urllib.request
url, out, m = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
def call(path, **p):
    p["f"] = "json"; data = urllib.parse.urlencode(p).encode()
    for a in range(6):
        try: return json.load(urllib.request.urlopen(urllib.request.Request(url + path, data=data), timeout=120))
        except Exception as e: print("retry", a, str(e)[:80], file=sys.stderr); time.sleep(2 + 3 * a)
    raise SystemExit("giving up")
ids = sorted(call("/query", where="1=1", returnIdsOnly="true")["objectIds"] or [])
print("ids", len(ids), file=sys.stderr)
join = lambda a, keys: " ".join(str(a.get(k) or "").strip() for k in keys).strip()
cols = ["AddNo_Full", "StNam_Full", "Post_City", "Inc_Muni", "County", "Zip_Code", "Longitude", "Latitude", "Addr_Type", "Unit", "NAD_Source"]
fields = sorted({k for key in ("number", "street") for k in m[key]} | {m.get("city", ""), m.get("zip", "")} - {""})
n = 0
with open(out, "w", newline="") as f:
    w = csv.writer(f, delimiter="\t", lineterminator="\n"); w.writerow(cols)
    for i in range(0, len(ids), 400):
        r = call("/query", objectIds=",".join(map(str, ids[i:i + 400])), outFields=",".join(fields), outSR=4326, returnGeometry="true")
        for ft in r.get("features", []):
            a, g = ft["attributes"], ft.get("geometry") or {}
            if "x" not in g: continue
            num = join(a, m["number"]); st = join(a, m["street"])
            if not num or not st: continue
            w.writerow([num, st, str(a.get(m.get("city", "")) or "").strip(), "", "", str(a.get(m.get("zip", "")) or "").strip(), g["x"], g["y"], "", "", m.get("name", "")]); n += 1
        if (i // 400) % 100 == 0: print("progress", i, n, file=sys.stderr)
print("rows", n, file=sys.stderr)
