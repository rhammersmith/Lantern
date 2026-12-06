#!/usr/bin/env python3
"""Download a county's public address points from its ArcGIS FeatureServer (paged by OBJECTID) into the same TSV layout as
nad_extract.py. Used for Example County (Example County GIS open data, 'Addresses' layer)."""
import csv, json, sys, urllib.parse, urllib.request
url, out = sys.argv[1], sys.argv[2]
cols = ["AddNo_Full", "StNam_Full", "Post_City", "Inc_Muni", "County", "Zip_Code", "Longitude", "Latitude", "Addr_Type", "Unit", "NAD_Source"]
last, n = -1, 0
with open(out, "w", newline="") as f:
    w = csv.writer(f, delimiter="\t", lineterminator="\n"); w.writerow(cols)
    while True:
        p = {"where": f"OBJECTID>{last}", "outFields": "OBJECTID,NUMBER_,PREFIX,STREET,SUFFIX,SUITE,ZIP,CITY", "outSR": 4326, "returnGeometry": "true",
             "orderByFields": "OBJECTID", "resultRecordCount": 1000, "f": "json"}
        for attempt in range(5):
            try: r = json.load(urllib.request.urlopen(url + "/query?" + urllib.parse.urlencode(p), timeout=90)); break
            except Exception as e: print("retry", e, file=sys.stderr)
        feats = r.get("features", [])
        if not feats: break
        for ft in feats:
            a, g = ft["attributes"], ft.get("geometry") or {}
            last = max(last, a["OBJECTID"])
            if "x" not in g: continue
            num = (a["NUMBER_"] or "").strip(); st = " ".join(x.strip() for x in (a["PREFIX"], a["STREET"], a["SUFFIX"]) if x and x.strip())
            if not num or not st: continue
            w.writerow([num, st, (a["CITY"] or "").strip(), "", "county", (a["ZIP"] or "").strip(), g["x"], g["y"], "", (a["SUITE"] or "").strip(), "county GIS open data"]); n += 1
        if not r.get("exceededTransferLimit") and len(feats) < 1000: break
print("rows", n, file=sys.stderr)
