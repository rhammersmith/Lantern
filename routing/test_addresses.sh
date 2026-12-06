#!/bin/bash
# usage: api_test.sh  -- exercises /api/places and /api/route on the local prepper-web
B=http://127.0.0.1:8000
CEN="lat=36.6777&lon=-121.6555"
t() { q="$1"; r=$(curl -s -m 20 -w '\n%{time_total}' "$B/api/places?q=$(python3 -c 'import urllib.parse,sys;print(urllib.parse.quote(sys.argv[1]))' "$q")&$CEN"); ms=$(echo "$r" | tail -1); body=$(echo "$r" | head -n -1)
  python3 - "$q" "$ms" "$body" <<'PY'
import json,sys
q,ms,b=sys.argv[1:4]; r=json.loads(b)
f=r[0] if r else None
print(f"{float(ms)*1000:5.0f} ms  {q!r:48} n={len(r)}", (f["name"],f["kind"],f["city"],f["lat"],f["lon"]) if f else "")
PY
}
for q in "200 Lincoln Ave Salinas" "200 lincoln ave, salinas, ca 93901" "211 Hillcrest Ave Marina" "580 Pacific St Monterey" "450 E Romie Ln Salinas" "1315 10th St Sacramento" "2600 Fresno St Fresno" "200 N Spring St Los Angeles" "202 C St San Diego" "1600 Truxtun Ave Bakersfield" "100 Main St" "1031 S Main"; do t "$q"; done
echo "--- place queries"
for q in "Salinas" "hospital" "Salinas Valley Memorial" "fire station" "Monterey" "campground" "7 eleven" "Sacramento" "gas station"; do t "$q"; done
