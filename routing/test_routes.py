#!/srv/prepper/venv/bin/python
"""Route tests: look places up in places.db, then ask GraphHopper for car/foot/bike routes."""
import json, sqlite3, time, urllib.parse, urllib.request
db = sqlite3.connect("/srv/prepper/routing/places.db")
COUNTY = (36.6002, -121.8947)

import math
def find(q, near=COUNTY):
    """Best place for a typed name: exact > starts-with > contains, towns/cities and hospitals preferred, then nearest."""
    words = [w for w in q.replace(",", " ").split() if w]
    rows = db.execute("SELECT name, kind, lat, lon, rank_hint, bm25(places, 10.0, 2.0, 1.0) FROM places WHERE places MATCH ? LIMIT 400",
                      (" ".join(f'"{w}"' for w in words),)).fetchall()
    ql = q.lower().strip()
    def score(r):
        name = r[0].lower()
        s = 6 if name == ql else 3 if name.startswith(ql) else 0
        s += r[4] * 0.6                                    # city 9, town 8, village 7, hospital 7, ...
        s -= len(name.split()) * 0.3                       # shorter names match the query more closely
        km = math.hypot((r[2]-near[0]) * 111, (r[3]-near[1]) * 89)
        s -= math.log1p(km) * 0.8                          # nearer is better, gently
        return s
    rows.sort(key=score, reverse=True)
    return rows[0] if rows else None

def route(a, b, profile):
    qs = urllib.parse.urlencode([("point", f"{a[2]},{a[3]}"), ("point", f"{b[2]},{b[3]}"),
                                 ("profile", profile), ("locale", "en"), ("instructions", "true"),
                                 ("points_encoded", "false")])
    t0 = time.time()
    r = json.load(urllib.request.urlopen(f"http://127.0.0.1:8989/route?{qs}", timeout=60))
    p = r["paths"][0]
    return p["distance"] / 1609.34, p["time"] / 60000, len(p["instructions"]), (time.time() - t0) * 1000, p["instructions"]

TESTS = [("Community Hospital Example County Peninsula", "Salinas Valley Health", "car"),
         ("Example County", "hospital Salinas", "car"),
         ("Example County", "Carmel-by-the-Sea", "foot"),
         ("Pacific Grove", "Example County", "bike"),
         ("Example County", "Big Sur", "car"),
         ("Example County", "Los Angeles", "car"),
         ("Example County", "Sacramento", "car")]
for qa, qb, prof in TESTS:
    a, b = find(qa), find(qb)
    if not a or not b:
        print(f"!! place not found: {qa if not a else qb}"); continue
    mi, mins, steps, ms, ins = route(a, b, prof)
    h = f"{int(mins//60)} h {int(mins%60)} min" if mins >= 60 else f"{mins:.0f} min"
    print(f"{prof:4} {a[0][:34]:34} → {b[0][:30]:30} [{b[1][:14]:14}] {mi:6.1f} mi  {h:>12}  {steps:3} steps  ({ms:.0f} ms)")
    if qa.startswith("Community"):
        for i in ins[:6]: print(f"       - {i['text']}  ({i['distance']/1609.34:.1f} mi)")
