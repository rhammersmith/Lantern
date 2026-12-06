"""Preparedness Coach: household + inventory storage and plain-Python gap math (no AI).

needed = rule amount x (people | pets | infants | 1) x (days, for *_per_day rules)
have   = sum of non-expired quantities; any non-expired row marked "enough" covers the item
gap    = max(0, needed - have), sorted by priority, then by how much is missing.
"""
import csv, datetime as dt, io, json, os, re, sqlite3, time

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.environ.get("PREP_CATALOG", os.path.join(HERE, "catalog.json"))
SCENARIOS = os.environ.get("PREP_SCENARIOS", os.path.join(HERE, "scenarios.json"))
DB = os.environ.get("PREP_DB", os.path.join(HERE, "prep.db"))
BACKUP_DIR = os.environ.get("PREP_BACKUP_DIR", "")
EXPIRING_DAYS = 90
PRIO = {"critical": 0, "important": 1, "nice": 2}
STATUSES = ("enough", "some", "none")
RULES = ("per_person_per_day", "per_person", "per_household", "per_household_per_day",
         "per_pet", "per_pet_per_day", "per_infant", "per_infant_per_day")

SCHEMA = """
CREATE TABLE IF NOT EXISTS household (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  adults INTEGER NOT NULL DEFAULT 0, kids INTEGER NOT NULL DEFAULT 0, infants INTEGER NOT NULL DEFAULT 0,
  pets INTEGER NOT NULL DEFAULT 0,
  power_device INTEGER NOT NULL DEFAULT 0, prescriptions INTEGER NOT NULL DEFAULT 0, mobility INTEGER NOT NULL DEFAULT 0,
  notes TEXT NOT NULL DEFAULT '', scenarios TEXT NOT NULL DEFAULT '', updated_at TEXT);
CREATE TABLE IF NOT EXISTS inventory (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  item_id TEXT, custom_name TEXT, category TEXT,
  qty REAL NOT NULL DEFAULT 0, unit TEXT NOT NULL DEFAULT '',
  expires TEXT, location TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'some' CHECK (status IN ('enough','some','none')),
  notes TEXT NOT NULL DEFAULT '', confirmed_at TEXT,
  CHECK (item_id IS NOT NULL OR custom_name IS NOT NULL));
CREATE INDEX IF NOT EXISTS inventory_item ON inventory(item_id);
"""

_cache = {}


def _load(path):
    st = os.stat(path)
    c = _cache.get(path)
    if not c or c[0] != st.st_mtime:
        with open(path, encoding="utf-8") as f:
            _cache[path] = (st.st_mtime, json.load(f))
    return _cache[path][1]


def catalog():
    return _load(CATALOG)


def scenarios():
    return _load(SCENARIOS)["scenarios"]


def items_by_id():
    return {i["id"]: i for i in catalog()["items"]}


def connect():
    os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def backup(con):
    """Keep one copy of the database per day (last 30) in BACKUP_DIR."""
    if not BACKUP_DIR:
        return
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        dst = os.path.join(BACKUP_DIR, "prep-%s.db" % dt.date.today().isoformat())
        b = sqlite3.connect(dst)
        con.backup(b)
        b.close()
        old = sorted(f for f in os.listdir(BACKUP_DIR) if re.fullmatch(r"prep-\d{4}-\d{2}-\d{2}\.db", f))
        for f in old[:-30]:
            os.remove(os.path.join(BACKUP_DIR, f))
    except OSError:
        pass


def now():
    return dt.datetime.now().replace(microsecond=0).isoformat()


def get_household(con):
    r = con.execute("SELECT * FROM household WHERE id = 1").fetchone()
    if not r:
        return {"adults": 0, "kids": 0, "infants": 0, "pets": 0, "power_device": False, "prescriptions": False,
                "mobility": False, "notes": "", "scenarios": [], "updated_at": None, "saved": False}
    d = dict(r)
    d.pop("id")
    for k in ("power_device", "prescriptions", "mobility"):
        d[k] = bool(d[k])
    d["scenarios"] = [s for s in d["scenarios"].split(",") if s]
    d["saved"] = True
    return d


def _int(v, lo=0, hi=50):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return lo


def _str(v, n=200):
    return str(v or "").strip()[:n]


def save_household(con, h):
    known = {s["id"] for s in scenarios()}
    sc = [s for s in (h.get("scenarios") or []) if s in known]
    con.execute("""INSERT INTO household (id, adults, kids, infants, pets, power_device, prescriptions, mobility, notes, scenarios, updated_at)
                   VALUES (1,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET adults=excluded.adults, kids=excluded.kids, infants=excluded.infants,
                   pets=excluded.pets, power_device=excluded.power_device, prescriptions=excluded.prescriptions,
                   mobility=excluded.mobility, notes=excluded.notes, scenarios=excluded.scenarios, updated_at=excluded.updated_at""",
                (_int(h.get("adults")), _int(h.get("kids")), _int(h.get("infants")), _int(h.get("pets")),
                 int(bool(h.get("power_device"))), int(bool(h.get("prescriptions"))), int(bool(h.get("mobility"))),
                 _str(h.get("notes"), 1000), ",".join(sc), now()))
    con.commit()
    backup(con)
    return get_household(con)


def parse_date(s):
    s = _str(s, 10)
    if not s:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise ValueError("expires must be YYYY-MM-DD")
    dt.date.fromisoformat(s)
    return s


def expiry_flag(expires, today=None):
    if not expires:
        return None
    today = today or dt.date.today()
    d = dt.date.fromisoformat(expires)
    if d < today:
        return "expired"
    if (d - today).days <= EXPIRING_DAYS:
        return "expiring"
    return None


def clean_row(r):
    items = items_by_id()
    item_id = _str(r.get("item_id"), 60) or None
    if item_id and item_id not in items:
        raise ValueError("unknown item_id")
    custom = _str(r.get("custom_name"), 120) or None
    if not item_id and not custom:
        raise ValueError("item_id or custom_name is required")
    status = r.get("status") or "some"
    if status not in STATUSES:
        raise ValueError("status must be enough, some or none")
    try:
        qty = float(r.get("qty") or 0)
    except (TypeError, ValueError):
        raise ValueError("qty must be a number")
    if not (0 <= qty <= 1e6):
        raise ValueError("qty out of range")
    cat = items[item_id]["category"] if item_id else (_str(r.get("category"), 40) or "custom")
    unit = _str(r.get("unit"), 40) or (items[item_id]["unit"] if item_id else "")
    return dict(item_id=item_id, custom_name=None if item_id else custom, category=cat, qty=qty, unit=unit,
                expires=parse_date(r.get("expires")), location=_str(r.get("location"), 120),
                status=status, notes=_str(r.get("notes"), 500))


def list_inventory(con):
    items = items_by_id()
    out = []
    for r in con.execute("SELECT * FROM inventory ORDER BY category, COALESCE(item_id, custom_name), id"):
        d = dict(r)
        it = items.get(d["item_id"])
        d["name"] = it["name"] if it else d["custom_name"]
        d["flag"] = expiry_flag(d["expires"])
        out.append(d)
    return out


def add_row(con, r):
    c = clean_row(r)
    cur = con.execute("INSERT INTO inventory (item_id, custom_name, category, qty, unit, expires, location, status, notes, confirmed_at) "
                      "VALUES (:item_id,:custom_name,:category,:qty,:unit,:expires,:location,:status,:notes,:confirmed_at)",
                      dict(c, confirmed_at=now()))
    con.commit()
    backup(con)
    return cur.lastrowid


def update_row(con, rid, r):
    c = clean_row(r)
    n = con.execute("UPDATE inventory SET item_id=:item_id, custom_name=:custom_name, category=:category, qty=:qty, unit=:unit, "
                    "expires=:expires, location=:location, status=:status, notes=:notes, confirmed_at=:confirmed_at WHERE id=:id",
                    dict(c, confirmed_at=now(), id=int(rid))).rowcount
    con.commit()
    backup(con)
    return n


def delete_row(con, rid):
    n = con.execute("DELETE FROM inventory WHERE id = ?", (int(rid),)).rowcount
    con.commit()
    backup(con)
    return n


def survey(con, r):
    """One answer from the survey: update the item's first row, or create it."""
    c = clean_row(r)
    if not c["item_id"]:
        raise ValueError("survey answers need an item_id")
    row = con.execute("SELECT id, location FROM inventory WHERE item_id = ? ORDER BY id LIMIT 1", (c["item_id"],)).fetchone()
    if c["status"] == "none":
        c["qty"] = 0
    if row:
        if not c["location"]:
            c["location"] = row["location"]
        update_row(con, row["id"], c)
        return row["id"]
    return add_row(con, c)


def clear_all(con):
    con.execute("DELETE FROM inventory")
    con.execute("DELETE FROM household")
    con.commit()
    backup(con)


def export(con):
    return {"format": "lantern-preparedness-coach", "version": 1, "exported_at": now(),
            "household": get_household(con),
            "inventory": [{k: r[k] for k in ("item_id", "custom_name", "category", "qty", "unit", "expires",
                                              "location", "status", "notes", "confirmed_at")} for r in list_inventory(con)]}


def import_data(con, data, replace=False):
    if not isinstance(data, dict) or data.get("format") != "lantern-preparedness-coach":
        raise ValueError("not a Preparedness Coach export")
    rows = []
    for r in (data.get("inventory") or [])[:5000]:
        c = clean_row(r)
        ca = _str(r.get("confirmed_at"), 19)
        c["confirmed_at"] = ca if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", ca) else now()
        rows.append(c)
    if replace:
        con.execute("DELETE FROM inventory")
    for c in rows:
        con.execute("INSERT INTO inventory (item_id, custom_name, category, qty, unit, expires, location, status, notes, confirmed_at) "
                    "VALUES (:item_id,:custom_name,:category,:qty,:unit,:expires,:location,:status,:notes,:confirmed_at)",
                    c)
    con.commit()
    if isinstance(data.get("household"), dict) and (replace or not get_household(con)["saved"]):
        save_household(con, data["household"])
    backup(con)
    return len(rows)


# ----------------------------------------------------------------------------- gap math
def _applies(item, h):
    req = item.get("requires")
    return {None: True, "infants": h["infants"] > 0, "kids": h["kids"] + h["infants"] > 0, "pets": h["pets"] > 0,
            "prescriptions": h["prescriptions"], "power_device": h["power_device"], "mobility": h["mobility"]}.get(req, True)


def needed(item, h, days):
    kind, amt = item["rule"]["kind"], float(item["rule"]["amount"])
    people = h["adults"] + h["kids"] + h["infants"]
    base = {"per_person_per_day": people * days, "per_person": people, "per_household": 1, "per_household_per_day": days,
            "per_pet": h["pets"], "per_pet_per_day": h["pets"] * days, "per_infant": h["infants"],
            "per_infant_per_day": h["infants"] * days}[kind]
    return round(amt * base, 2)


def combined(scenario_ids, days_override=None):
    """Union of the chosen scenarios: per item the most days and the highest priority."""
    by = {s["id"]: s for s in scenarios()}
    chosen = [by[s] for s in scenario_ids if s in by]
    out = {}
    for s in chosen:
        days = days_override or s["days"]
        for x in s["items"]:
            cur = out.get(x["item_id"])
            if not cur:
                out[x["item_id"]] = {"priority": x["priority"], "days": days, "scenarios": [s["id"]]}
            else:
                cur["days"] = max(cur["days"], days)
                if PRIO[x["priority"]] < PRIO[cur["priority"]]:
                    cur["priority"] = x["priority"]
                cur["scenarios"].append(s["id"])
    return chosen, out


def gaps(con, scenario_ids, days_override=None, household=None):
    h = household or get_household(con)
    chosen, need_map = combined(scenario_ids, days_override)
    items = items_by_id()
    rows = {}
    for r in con.execute("SELECT * FROM inventory WHERE item_id IS NOT NULL"):
        rows.setdefault(r["item_id"], []).append(dict(r))
    today = dt.date.today()
    cat_order = {c["id"]: n for n, c in enumerate(catalog()["categories"])}
    out = []
    for iid, meta in need_map.items():
        it = items[iid]
        if not _applies(it, h):
            continue
        need = needed(it, h, meta["days"])
        if need <= 0:
            continue
        rs = rows.get(iid, [])
        good = [r for r in rs if expiry_flag(r["expires"], today) != "expired"]
        flags = sorted({f for f in (expiry_flag(r["expires"], today) for r in rs) if f})
        covered = any(r["status"] == "enough" for r in good)
        have = need if covered else round(sum(r["qty"] for r in good if r["status"] != "none"), 2)
        short = round(max(0.0, need - have), 2)
        out.append({"item_id": iid, "name": it["name"], "category": it["category"], "priority": meta["priority"],
                    "days": meta["days"] if it["rule"]["kind"].endswith("per_day") else None,
                    "needed": need, "have": min(have, need) if covered else have, "short": short, "unit": it["unit"],
                    "short_fraction": round(short / need, 3) if need else 0, "covered": short <= 0,
                    "surveyed": bool(rs), "flags": flags, "scenarios": meta["scenarios"],
                    "notes": it.get("notes", ""), "source": it["source"]})
    out.sort(key=lambda g: (g["covered"], PRIO[g["priority"]], -g["short_fraction"], cat_order.get(g["category"], 99), g["name"]))
    alerts = [{"id": r["id"], "name": r["name"], "expires": r["expires"], "flag": r["flag"], "location": r["location"]}
              for r in list_inventory(con) if r["flag"]]
    people = h["adults"] + h["kids"] + h["infants"]
    gl = [g for g in out if not g["covered"]]
    return {"household": h, "people": people, "scenarios": [{"id": s["id"], "name": s["name"], "days": days_override or s["days"]} for s in chosen],
            "summary": {"items": len(out), "gaps": len(gl), "critical_gaps": sum(g["priority"] == "critical" for g in gl),
                        "covered": len(out) - len(gl)},
            "gaps": out, "expiry_alerts": alerts}


def gaps_csv(result):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["priority", "category", "item", "needed", "have", "short", "unit", "days", "expiry", "source"])
    for g in result["gaps"]:
        if g["covered"]:
            continue
        w.writerow([g["priority"], g["category"], g["name"], g["needed"], g["have"], g["short"], g["unit"],
                    g["days"] or "", " ".join(g["flags"]), g["source"]])
    return buf.getvalue()
