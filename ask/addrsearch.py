"""Offline street-address search for the Routes page (statewide California).

Index: /srv/prepper/routing/addresses.db, built by routing/build_address_index.py from the USDOT National Address
Database (CC0) plus OpenStreetMap address tags (ODbL). Lookup handles 'number street', common abbreviations
(Ave/Avenue, N/North, St/Street ...), an optional city and/or ZIP, partial street names while typing, and falls back to
interpolating between the nearest numbers on the same street.
"""
import math, re, sqlite3

DB_PATH = "/srv/prepper/routing/addresses.db"

TYPES = {"st": "street", "str": "street", "ave": "avenue", "av": "avenue", "aven": "avenue", "blvd": "boulevard", "boul": "boulevard",
         "bl": "boulevard", "dr": "drive", "drv": "drive", "rd": "road", "ln": "lane", "ct": "court", "crt": "court", "pl": "place",
         "cir": "circle", "circ": "circle", "ter": "terrace", "terr": "terrace", "pkwy": "parkway", "pky": "parkway", "pkway": "parkway",
         "hwy": "highway", "hiway": "highway", "fwy": "freeway", "expy": "expressway", "expwy": "expressway", "trl": "trail",
         "tr": "trail", "wy": "way", "sq": "square", "cyn": "canyon", "cv": "cove", "pt": "point", "xing": "crossing", "aly": "alley",
         "hts": "heights", "ctr": "center", "cres": "crescent", "cswy": "causeway", "pza": "plaza", "plz": "plaza", "br": "bridge",
         "lp": "loop", "gdn": "garden", "gdns": "gardens", "jct": "junction", "mtn": "mountain", "mt": "mount", "rte": "route",
         "rt": "route", "spg": "spring", "spgs": "springs", "vly": "valley", "vlg": "village", "vw": "view", "vis": "vista", "ests": "estates",
         "est": "estate", "rdg": "ridge", "orch": "orchard", "mdw": "meadow", "mdws": "meadows", "grv": "grove", "hl": "hill",
         "hls": "hills", "lk": "lake", "pk": "park", "pass": "pass", "run": "run", "path": "path"}
DIRS = {"n": "north", "s": "south", "e": "east", "w": "west", "ne": "northeast", "nw": "northwest", "se": "southeast", "sw": "southwest",
        "no": "north", "so": "south"}
ORD = {"first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th", "sixth": "6th", "seventh": "7th",
       "eighth": "8th", "ninth": "9th", "tenth": "10th", "eleventh": "11th", "twelfth": "12th", "thirteenth": "13th",
       "fourteenth": "14th", "fifteenth": "15th", "sixteenth": "16th", "seventeenth": "17th", "eighteenth": "18th",
       "nineteenth": "19th", "twentieth": "20th"}
TYPE_WORDS = set(TYPES.values()) | {"road", "lane", "court", "place", "way", "drive", "trail", "boulevard", "avenue", "street"}
STATE_WORDS = {"ca", "calif", "california", "usa", "us"}
_ZIP = re.compile(r"\b(9[0-6]\d{3})(?:-\d{4})?\b")


def norm_street(s):
    """'N. Main St' -> 'north main street'. Applied identically to the index and to the query."""
    t = re.findall(r"[a-z0-9]+", (s or "").lower().replace("'", ""))
    if not t: return ""
    n = len(t); out = []
    for i, w in enumerate(t):
        if w in ORD: w = ORD[w]
        if w == "st" and i == 0 and n >= 3 and t[1] not in ("street",): w = "saint"        # St Helena Rd
        elif w in DIRS and ((i == 0 and (n >= 3 or (n == 2 and t[1] not in TYPES and t[1] not in TYPE_WORDS)))
                            or (i == n - 1 and n >= 3 and t[i - 1] in TYPE_WORDS | set(TYPES))):
            w = DIRS[w]
        elif w in TYPES and i > 0 and not (w in ("pass", "run", "path", "est", "pk") and i == n - 1 and False):
            w = TYPES[w]
        out.append(w)
    return " ".join(out)


def norm_city(c):
    c = re.sub(r"[^a-z0-9 ]", " ", (c or "").lower().replace("'", ""))
    c = " ".join(c.split())
    if c in ("not stated", "none", "null", "unincorporated"): return ""
    return re.sub(r"^st ", "saint ", re.sub(r"^mt ", "mount ", c))


def _title(s):
    return " ".join(w.capitalize() if not re.match(r"^\d", w) else w for w in s.split())


def _km(a_lat, a_lon, b_lat, b_lon):
    return math.hypot((a_lat - b_lat) * 111.0, (a_lon - b_lon) * 111.0 * math.cos(math.radians(a_lat)))


def looks_like_address(q):
    """True for queries that start with a house number followed by a word: '200 Lincoln Ave', '12B Oak St, Fresno'."""
    return bool(re.match(r"^\s*\d{1,6}[a-z]?\s+[a-z0-9#]", q.lower()))


def parse(q):
    """-> (number_str, number_int, [street tokens], city_text, zip). city_text may be ''."""
    q = q.strip().lower()
    q = re.sub(r"#\s*\w+|\b(apt|unit|suite|ste|space|spc)\.?\s*\w+\b", " ", q)       # unit numbers are not indexed
    zm = _ZIP.search(q); zipc = zm.group(1) if zm else ""
    if zm: q = q[:zm.start()] + " " + q[zm.end():]
    parts = [p.strip() for p in q.split(",")]
    first = parts[0]
    m = re.match(r"^(\d{1,6})([a-z]?)\b\s*(.*)$", first)
    if not m: return None
    num, suf, rest = m.group(1), m.group(2), m.group(3)
    street_txt = rest
    city_txt = " ".join(parts[1:2]) if len(parts) > 1 else ""
    toks = norm_street(street_txt).split() if street_txt else []
    while toks and toks[-1] in STATE_WORDS: toks.pop()
    city_txt = " ".join(w for w in norm_city(city_txt).split() if w not in STATE_WORDS)
    return num + suf, int(num), toks, city_txt, zipc


def _streets_exact(db, name):
    return db.execute("SELECT 1 FROM streets WHERE street=?", (name,)).fetchone() is not None


def _streets_prefix(db, prefix, limit=40):
    return [r[0] for r in db.execute("SELECT street FROM streets WHERE street>=? AND street<? LIMIT ?", (prefix, prefix + "\uffff", limit))]


def _city_ok(row_city, want):
    if not want: return True
    rc = norm_city(row_city)
    return rc == want or rc.startswith(want) or want.startswith(rc) and rc != ""


def find_addresses(q, lat, lon, limit=8, db_path=DB_PATH):
    """Return place-style dicts for an address query, best first, or [] if nothing credible matches."""
    p = parse(q)
    if not p or not p[2]: return []
    numstr, numi, toks, city_txt, zipc = p
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        cands = []                       # (street, city_filter)
        if city_txt:
            cands.append((" ".join(toks), city_txt))
        else:
            for k in range(len(toks), 0, -1):                # '200 lincoln ave salinas' -> street 'lincoln avenue', city 'salinas'
                st, ct = " ".join(toks[:k]), " ".join(toks[k:])
                if _streets_exact(db, st): cands.append((st, ct)); break
        if not cands:
            cands.append((" ".join(toks), city_txt))
        out_rows, seen, interp_names = [], set(), []
        for st, ct in cands:
            names = [st] if _streets_exact(db, st) else []
            if len(st) >= 3:                                  # also streets that merely start with what was typed ('lincoln' -> 'lincoln avenue')
                names += [n for n in _streets_prefix(db, st + " ") if n not in names]
            if len(toks) > 1 and not city_txt and not names:
                for k in range(len(toks) - 1, 0, -1):         # street prefix + city typed so far
                    s2, c2 = " ".join(toks[:k]), " ".join(toks[k:])
                    nm = ([s2] if _streets_exact(db, s2) else []) + [n for n in _streets_prefix(db, s2 + " ") if n != s2]
                    if nm: names, ct = nm[:40], c2; break
            for name in names:
                interp_names.append((name, ct))
                for num, ni, city, zp, la, lo, src in db.execute(
                        "SELECT num,numi,city,zip,lat,lon,src FROM addr WHERE street=? AND numi=?", (name, numi)):
                    if zipc and zp != zipc: continue
                    if not _city_ok(city, ct): continue
                    key = (num, name, norm_city(city) or zp)
                    if key in seen: continue
                    seen.add(key)
                    exact = 0 if num.lower() == numstr.lower() else 1
                    out_rows.append((exact, _km(lat, lon, la / 1e6, lo / 1e6), num, name, city, zp, la / 1e6, lo / 1e6, "address"))
        if not out_rows:                 # number not on that street: interpolate between the nearest neighbours
            for st, ct in interp_names[:12]:
                rows = [r for r in db.execute("SELECT numi,city,zip,lat,lon FROM addr WHERE street=? AND numi BETWEEN ? AND ?",
                                              (st, max(numi - 300, 0), numi + 300))
                        if (not zipc or r[2] == zipc) and _city_ok(r[1], ct)]
                if not rows: continue
                # group by city so we never interpolate across towns
                groups = {}
                for ni, city, zp, la, lo in rows: groups.setdefault(norm_city(city) or zp, []).append((ni, city, zp, la / 1e6, lo / 1e6))
                for g, pts in groups.items():
                    lo_ = max((x for x in pts if x[0] < numi), default=None, key=lambda x: x[0])
                    hi_ = min((x for x in pts if x[0] > numi), default=None, key=lambda x: x[0])
                    if lo_ and hi_ and hi_[0] - lo_[0] <= 400 and _km(lo_[3], lo_[4], hi_[3], hi_[4]) < 1.0:
                        t = (numi - lo_[0]) / (hi_[0] - lo_[0])
                        out_rows.append((2, _km(lat, lon, lo_[3], lo_[4]), numstr, st, lo_[1], lo_[2],
                                         lo_[3] + t * (hi_[3] - lo_[3]), lo_[4] + t * (hi_[4] - lo_[4]), "address (approx.)"))
                    else:
                        near = min(pts, key=lambda x: abs(x[0] - numi))
                        if abs(near[0] - numi) <= 60:
                            out_rows.append((2, _km(lat, lon, near[3], near[4]), numstr, st, near[1], near[2], near[3], near[4], "address (approx.)"))
        out_rows.sort(key=lambda r: (r[0], len(r[3]), r[1]))        # shortest street spelling wins when two sources disagree
        uniq, kept_pts = [], []
        for r in out_rows:
            if any(n == r[2] and _km(r[6], r[7], a, b) < 0.05 for n, a, b in kept_pts): continue   # same address under two spellings
            kept_pts.append((r[2], r[6], r[7])); uniq.append(r)
        out_rows = sorted(uniq, key=lambda r: (r[0], r[1]))
        res = []
        for ex, km, num, st, city, zp, la, lo, kind in out_rows:
            if len(res) >= limit: break
            c = _title(city) if city else ""
            res.append({"name": f"{num} {_title(st)}", "kind": kind, "city": (c + (" " + zp if zp else "")).strip(),
                        "lat": round(la, 6), "lon": round(lo, 6), "miles": round(km / 1.609, 1)})
        return res
    finally:
        db.close()
