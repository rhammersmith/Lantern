"""Combined retrieval for the Ask service: Kiwix full-text search + PDF page index.

v1 prototype. Merges results with reciprocal-rank fusion and per-library weights.
"""
import concurrent.futures as cf
import re, sqlite3, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
import json

LLM = "http://127.0.0.1:8080/v1/chat/completions"
REWRITE = ("Turn the user's question into search keywords for an offline library "
           "(medical encyclopedias, survival manuals, repair guides, Hesperian health books, Q&A sites). "
           "Give 3 to 6 keywords: the key nouns plus the standard medical or technical term "
           "(e.g. 'throat swelling after bee sting' -> 'anaphylaxis bee sting allergic reaction'). "
           "For a knot, include the knot name (e.g. bowline). For a broken device, include the device and repair. "
           "For diarrhea or dehydration, include oral rehydration. "
           "Prefer plain everyday words as used in encyclopedia titles (e.g. 'fever', 'burn', 'earthquake'); "
           "use 'child' instead of 'kid'. Keep numbers that are part of a dose or concentration. "
           "No punctuation, no explanation. Output keywords only.")

def llm_terms(question):
    body = {"messages": [{"role": "system", "content": REWRITE}, {"role": "user", "content": question}],
            "max_tokens": 24, "temperature": 0}
    try:
        r = json.load(urllib.request.urlopen(urllib.request.Request(
            LLM, json.dumps(body).encode(), {"Content-Type": "application/json"}), timeout=30))
        words = re.findall(r"[a-zA-Z][a-zA-Z\-]+", r["choices"][0]["message"]["content"].lower())
        return [w for w in dict.fromkeys(words) if w not in STOP][:6]
    except Exception:
        return []

KIWIX = "http://127.0.0.1:8099/library"
PDF_DB = "/srv/prepper/index/pdf.db"
LIBRARY_XML = "/srv/prepper/library.xml"

STOP = set("""a an and are as at be been but by can could did do does doing for from had has have how i if in into
is it its me my no not of on or our out should so some than that the their them then there these they this to
too up us was we were what when where which who why will with without would you your yourself best way ways
make making get getting use using need needs scratch homemade anything something someone please tell know safe safely""".split())

# Per-library weights (higher = preferred). Keys match the start of the ZIM/book name or PDF zim.
WEIGHTS = {
    "california": 1.8, "books": 1.6, "technical": 1.2, "openwrt": 1.4, "networkengineering": 1.3, "serverfault": 1.1,
    "raspberrypi.": 1.2, "archlinux": 1.3, "gentoo": 1.1, "www.mankier": 1.1, "devdocs": 1.0, "arduino.": 1.0,
    "iot.": 1.0, "android.": 1.0, "cloudflare": 1.1, "ready.gov": 1.6, "wikivet": 1.3, "pets.": 1.0, "wikiciv": 1.0,
    "mdwiki": 1.5, "medlineplus": 1.5, "wikipedia_en_medicine": 1.5, "nhs.uk": 1.3, "wwwnc.cdc": 1.3,
    "irp.fas.org": 1.4, "zimgit-knots": 1.7, "zimgit": 1.4, "restarters": 1.6, "scoutwiki": 1.3, "usda": 1.4, "trueprepper": 1.2, "appropedia": 1.2,
    "energypedia": 1.1, "gutenberg_en_lcc-l": 1.3, "gutenberg_en_lcc-ps": 1.3, "gutenberg_en_lcc-pz": 1.3,
    "gutenberg_en_lcc-s": 1.1, "gutenberg_en_lcc-r": 0.9,
    "ifixit": 1.2, "diy.": 1.3, "mechanics.": 1.3, "ham.": 1.3, "boardgames.": 1.3, "gardening.": 1.1, "outdoors.": 1.1, "cooking.": 1.0,
    "wikipedia_en_all": 1.0, "wikipedia_en_top1m": 0.9, "wikibooks": 0.8, "wikivoyage": 0.6,
    "maps_en": 0.0, "wiktionary": 0.3, "libretexts": 0.8, "armypubs": 1.0,
}
ARMY_DOWN = re.compile(r"(^(STP|TM [0-9]|TM [1-9]|ATP 4-|FM 4-0|SD |AR |PAM |DA PAM|ADP |TB |SB |EM )|rigging|airdrop|maintenance|operator|repair parts)", re.I)
ARMY_UP = re.compile(r"(surviv|first aid|field hygiene|sanitation|medic|casualty|water|cold weather|desert|jungle|mountain|tactical combat casualty)", re.I)

JUNK = re.compile(r"(questions/tagged|/questions/tagged/|_page=\d+|highest voted|^category:|^template:|^portal:|^help:|^file:|^list of |^index of |^ago \d|alaract)|(social media toolkit|digital toolkit|partner toolkit|stakeholder toolkit|^exercises \| ready|^ready business|program coordinator|worksheet$)", re.I)
COOKBOOK = re.compile(r"(dutch oven|recipes|cookbook|camping recipes)", re.I)

_LIB_PREFIX = re.compile(r"^(medical library|water library|food library|knots library|post-disaster library|food preparation library)\s*[-–—]\s*", re.I)

def canon_title(title):
    t = _LIB_PREFIX.sub("", title or "").lower()
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())

# Appropedia (and similar) keep translations as Title/th, Title/pt-br, etc.
_LANG_SUF = re.compile(r"/(?:[a-z]{2,3})(?:-[a-z]{2,8})?$", re.I)
_LANG_OK = {"en", "eng", "en-us", "en-gb", "en-au"}

def _lang_suffix(text):
    if not text:
        return None
    s = urllib.parse.unquote(str(text).split("?")[0].split("#")[0].rstrip("/"))
    m = _LANG_SUF.search(s)
    return m.group(0).lstrip("/").lower() if m else None

def is_non_english_variant(r):
    """Drop non-English Appropedia language-variant paths such as /th, /ka, /kn, /ar."""
    if not (r.get("name") or "").startswith("appropedia"):
        return False
    for s in (r.get("link") or "", r.get("title") or "", r.get("path") or ""):
        code = _lang_suffix(s)
        if code and code not in _LANG_OK:
            return True
    return False

def canon_title_dedupe(title):
    """canon_title with a trailing /xx language code stripped, so variants collapse."""
    s = (title or "").rstrip("/")
    s = _LANG_SUF.sub("", s)
    return canon_title(s)

def canon_file(r):
    path = urllib.parse.unquote((r.get("link") or "").split("#")[0].rstrip("/").split("/")[-1])
    return path.lower()

PREG_PAGE = re.compile(r"\b(pregnan\w*|prenatal|morning sickness|misses her period|mothers-to-be|baby in the mother|mask of pregnancy)\b", re.I)

def is_listing_page(r):
    """Drop Stack Exchange tag indexes and paginated listing pages so real questions can rank."""
    blob = ((r.get("title") or "") + " " + (r.get("link") or "") + " " + (r.get("path") or "")).lower()
    return bool(re.search(r"questions/tagged|/tagged/|_page=\d+", blob))

def weight(name, title="", food=False, howto=False, repair=False, knot=False, foodstore=False,
           radio=False, vehicle=False, homerepair=False, chicken=False, school=False, preg_q=False,
           goat=False, solar=False, security=False, morale=False, snippet=""):
    if JUNK.search(title.strip()): return 0.0
    w = next((v for k, v in WEIGHTS.items() if name.startswith(k)), 1.0)
    # Pregnancy chapters (especially WTND) must not win on generic words like "months".
    if not preg_q and PREG_PAGE.search((title or "") + " " + (snippet or "")):
        w *= 0.05
    if COOKBOOK.search(title) and not food: w *= 0.4
    if name.startswith("armypubs"):
        if ARMY_DOWN.search(title): w *= 0.5
        elif ARMY_UP.search(title): w *= 1.3
    if repair and re.search(r"owners-manual|lantern", (title or ""), re.I):
        w *= 0.1
    if repair and (name.startswith("armypubs") or re.search(r"alternator|generator|\bTM \d|vehicle", title or "", re.I)):
        w *= 0.25   # 2026-11-28 ask-fixes: Army alternator/vehicle manuals are not phone repair
    if knot and any(name.startswith(p) for p in ("zimgit-knots", "scoutwiki")): w *= 2.0
    if knot and name.startswith("armypubs"): w *= 0.7
    if foodstore and any(name.startswith(p) for p in ("zimgit-food", "trueprepper", "usda")): w *= 2.0
    if repair and any(name.startswith(p) for p in ("restarters", "ifixit", "mechanics.", "diy.")):
        w *= 1.8
    if howto and any(name.startswith(p) for p in ENCYC_PREFIX):
        w *= 0.45
    if howto and any(name.startswith(p) for p in ("books", "zimgit", "irp.fas.org", "ready.gov", "wwwnc.cdc")):
        w *= 1.15
    if radio and name.startswith("ham."):
        w *= 2.0
    if vehicle and name.startswith("mechanics."):
        w *= 2.2
    if homerepair and name.startswith("diy."):
        w *= 2.0
    if chicken and (name.startswith("california") or re.search(r"flock|poultry|chicken", title or "", re.I)):
        w *= 2.2
    if school and name.startswith("gutenberg_en_lcc-l"):
        w *= 2.0
    if school and name.startswith("gutenberg_en_lcc-s"):
        w *= 0.6
    if goat and (name.startswith("books") or re.search(r"\bgoats?\b|small ruminant|dairy goat", title or "", re.I)):
        w *= 2.4
    if solar and (re.search(r"solar (cook|oven)|cookit", title or "", re.I) or name.startswith("solar.lowtech") or name.startswith("appropedia")):
        w *= 2.4
    if security and (re.search(r"burglar|home security|crime prevention|single-family houses", title or "", re.I) or name.startswith("books") and re.search(r"burglary|security", title or "", re.I)):
        w *= 2.2
    if morale and (name.startswith("gutenberg_en_lcc-ps") or name.startswith("gutenberg_en_lcc-pz") or name.startswith("boardgames.")):
        w *= 2.2
    if morale and name.startswith("wikibooks") and re.search(r"game|chess|card|story", title or "", re.I):
        w *= 1.8
    if radio and re.search(r"auxfog|auxiliary communications|noaa weather radio|weather radio", title or "", re.I):
        w *= 2.4
    if radio and name.startswith("armypubs"):
        w *= 0.4
    if goat and re.search(r"breastfeed|nipple|infant|baby", (title or "") + " " + (snippet or ""), re.I) and not re.search(r"\bgoat", title or "", re.I):
        w *= 0.15
    return w

def keywords(q):
    # "how do I can beans" / "canning" / "preserve": the verb "can" is otherwise dropped as a stop word.
    if re.search(r"\b(i|to|you|we) can (?!i\b|you\b|we\b|it\b|be\b)[a-z]+", q.lower()) or re.search(r"\bcann(ing|ed)\b", q.lower()):
        q = q + " canning"
    words = re.findall(r"[a-zA-Z0-9][a-zA-Z0-9'\-]*", q.lower())
    kept = [w.strip("'") for w in words if (w not in STOP and len(w) > 1) or any(c.isdigit() for c in w)]
    extra = []
    if re.search(r"\b(rehydrat|diarrhea|diarrhoea|ors)\b", q, re.I): extra += ["oral", "rehydration", "ors"]
    if re.search(r"\b(bleach|purify)\b", q, re.I): extra += ["bleach", "chlorine", "disinfection"]
    if re.search(r"\bbowline\b", q, re.I): extra += ["bowline", "knot"]
    if re.search(r"will not charge|won't charge|not charge", q, re.I): extra += ["phone", "charging", "repair", "port"]
    if re.search(r"\bhypotherm", q, re.I): extra += ["hypothermia", "cold", "exposure"]
    for w in extra:
        if w not in kept:
            kept.append(w)
    return kept or words

def _book_ids():
    xml = open(LIBRARY_XML).read()
    books = {}
    for m in re.finditer(r"<book ([^>]*)>", xml):
        a = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
        books[a["id"]] = (a.get("name", ""), a.get("title", ""), a.get("language", ""))
    return books
BOOKS = _book_ids()
ENG_IDS = [i for i, (_, _, l) in BOOKS.items() if l == "eng"]
OTHER_IDS = [i for i, (_, _, l) in BOOKS.items() if l != "eng"]
TITLE2NAME = {t: n for n, t, _ in BOOKS.values()}

def kiwix_in(prefixes, kw, n=10):
    """2026-11-28 ask-fixes: search only the named books (e.g. restarters+ifixit for phones)."""
    ids = [i for i, (nm, _, l) in BOOKS.items() if nm.startswith(tuple(prefixes))]
    return kiwix_search(kw, n, only=ids) if ids and kw else []

def pdf_expr(expr, n=3, prefer=("books", "zimgit", "irp.fas.org", "armypubs")):
    """2026-11-28 ask-fixes: one FTS query, returned in pdf_search format."""
    db = sqlite3.connect(f"file:{PDF_DB}?mode=ro", uri=True)
    rows = db.execute("""SELECT d.zim, d.title, d.path, p.page, snippet(pages, 1, '', '', '…', 24)
                         FROM pages p JOIN docs d ON d.id = p.doc_id
                         WHERE pages MATCH ? ORDER BY bm25(pages, 3.0, 1.0) LIMIT 12""", (expr,)).fetchall()
    rows.sort(key=lambda x: 0 if x[0].startswith(prefer) else 1)
    out = []
    for z, t, p, pg, s in rows[:n]:
        kind = z.split("_")[0]
        link = (f"/{kind}/{urllib.parse.quote(p)}#page={pg}" if kind in ("california", "technical", "books")
                else f"/library/content/{z[:-4]}/{urllib.parse.quote(p)}#page={pg}")
        out.append({"src": "pdf", "book": kind, "name": z, "title": t, "page": int(pg), "link": link, "path": p,
                    "snippet": " ".join(s.split())})
    return out

def _kiwix_items(data):
    """2026-12-06 think: kiwix sometimes returns malformed XML (a truncated <description> ends inside a
    <b> tag). Parse normally; on failure strip the markup inside <description> and retry; if that still fails,
    pull the <item> blocks out one at a time; give up quietly (no results) rather than raise."""
    try:
        return list(ET.fromstring(data).iter("item"))
    except ET.ParseError:
        pass
    text = data.decode("utf-8", "replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    def clean(m):
        inner = re.sub(r"<[^>]*>?", "", m.group(1))
        return "<description>" + inner.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</description>"
    fixed = re.sub(r"<description>(.*?)</description>", clean, text, flags=re.S)
    try:
        return list(ET.fromstring(fixed.encode("utf-8")).iter("item"))
    except ET.ParseError:
        pass
    items = []
    for block in re.findall(r"<item>.*?</item>", fixed, flags=re.S):
        try:
            items.append(ET.fromstring(block.encode("utf-8")))
        except ET.ParseError:
            continue
    return items

def kiwix_search(kw, n=20, only=None):
    out = []
    def one(ids):
        qs = "&".join(f"books.id={i}" for i in ids) + "&" + urllib.parse.urlencode(
            {"pattern": " ".join(kw), "format": "xml", "pageLength": n})
        try:
            data = urllib.request.urlopen(f"{KIWIX}/search?{qs}", timeout=20).read()
        except Exception:
            return []
        res = []
        for it in _kiwix_items(data):
            book = it.findtext("book/title") or ""
            rec = {"src": "kiwix", "book": book, "name": TITLE2NAME.get(book, book),
                   "title": it.findtext("title") or "", "link": it.findtext("link") or "",
                   "snippet": re.sub(r"<[^>]+>", "", it.findtext("description") or "")}
            if is_listing_page(rec) or JUNK.search((rec["title"] or "").strip()):
                continue
            res.append(rec)
        return res
    for ids in ((only,) if only else (ENG_IDS, OTHER_IDS)):
        if ids: out.append(one(ids))
    return [r for lst in out for r in lst]

def pdf_search(kw, n=20):
    db = sqlite3.connect(f"file:{PDF_DB}?mode=ro", uri=True)
    terms = [f'"{w}"' for w in kw]
    rows = []
    pairs = [f"({a} AND {b})" for i, a in enumerate(terms) for b in terms[i + 1:]]
    exprs = [" AND ".join(terms)] + ([" OR ".join(pairs)] if pairs else [])
    for expr in exprs:     # all terms first, then any two terms together
        rows = db.execute("""SELECT d.zim, d.title, d.path, p.page, snippet(pages, 1, '', '', '…', 24)
                             FROM pages p JOIN docs d ON d.id = p.doc_id
                             WHERE pages MATCH ? ORDER BY bm25(pages, 3.0, 1.0) LIMIT ?""", (expr, n)).fetchall()
        if len(rows) >= 3: break
    def link(z, p, pg):
        q = urllib.parse.quote(p)
        kind = z.split("_")[0] if z else z
        if z in ("california", "technical", "books") or kind in ("california", "technical", "books"):
            return f"/{kind}/{q}#page={pg}"
        return f"/library/content/{z[:-4]}/{q}#page={pg}"
    return [{"src": "pdf", "book": z.split("_")[0], "name": z, "title": t, "page": int(pg),
             "link": link(z, p, pg), "snippet": " ".join(s.split())} for z, t, p, pg, s in rows]

BOX_Q = re.compile(r"\b(lantern|this box|the box|hotspot|wi-?fi|ask page|routes page|status light|power button|turn (it |the box )?(on|off)|shut ?down|restart|reboot)\b", re.I)

HOWTO_Q = re.compile(r"\b(how (do|to|can|should)|step by step|steps to|tie a|treat(?:ing)?|purify|stor(?:e|ing)|make a|diagnos|fix(?:ing)?|repair|dos(?:e|ing)|mix and|first aid)\b", re.I)
REPAIR_Q = re.compile(r"\b(phone|iphone|android|laptop|tablet|charger|charging|will not charge|won't charge|ifixit|restarters?|repair cafe|repair caf[eé]|usb|charging port|(phone|laptop|tablet) (cable|battery|port))\b", re.I)
KNOT_Q = re.compile(r"\b(knots?|bowline|hitch|lashing|splice|clove|sheet bend|taut-line)\b", re.I)
FOODSTORE_Q = re.compile(r"(\bstor(e|ing|age)\b|long[- ]term|shelf life).*\b(rice|beans?|grains?|flour|wheat|food|oats|sugar)\b|\b(rice|beans?|grains?|flour|wheat|food|oats)\b.*(\bstor(e|ing|age)\b|long[- ]term|shelf life)", re.I)
ENCYC_PREFIX = ("mdwiki", "wikipedia_en_all", "wikipedia_en_medicine", "wikibooks", "wikivoyage")
RADIO_Q = re.compile(r"\b(ham radio|amateur radio|handheld (ham )?radio|weather radio|noaa|emergency net|repeater|call sign)\b", re.I)
VEHICLE_Q = re.compile(r"\b(gasoline|petrol|diesel|fuel stabilizer|oil change|change (the )?oil|replace a belt|fix a flat|flat tire|spark plug|carburetor|keep one vehicle|(car|vehicle) (repair|maintenance|running))\b", re.I)
HOME_REPAIR_Q = re.compile(r"\b(leaking roof|broken window|patch (a )?(roof|window|hole)|weather-?strip|insulat(?:e|ing|ion)|home repair|leak(?:ing)? (roof|window))\b", re.I)
CHICKEN_Q = re.compile(r"\b(chickens?|hens?\b|backyard flock|poultry|collect eggs)\b", re.I)
SCHOOL_Q = re.compile(r"\b(teach(?:ing)? children|homeschoo\w*|curriculum|no school|practical skills at home)\b", re.I)
PREG_Q = re.compile(r"\b(pregnan\w*|prenatal|childbirth|giving birth|labou?r|midwi\w*|postpartum|miscarriage|in labor)\b", re.I)
GOAT_Q = re.compile(r"\b(goats?|dairy goat|milking (a |the )?goat|shelter, feed, and milk)\b", re.I)
SOLAR_Q = re.compile(r"\b(solar (oven|cooker|cooking)|cookit|box cooker|panel cooker)\b", re.I)
SECURITY_Q = re.compile(r"\b(secure a house|home security|against theft|without (an? )?(electric )?alarms?|burglar|break-?ins?|crime prevention|neighborhood watch|night watch)\b", re.I)
MORALE_Q = re.compile(r"\b(morale|entertainment|no internet|streaming|board games?|card games?|pass the time|storybooks?|children.?s (books|stories)|family (games|stories|reading)|no (tv|television))\b", re.I)

MEDICAL_Q = re.compile(r"\b(bleed\w*|hemorrhag\w*|tourniquet|wounds?|lacerations?|deep cut|cut (my|his|her|their|your) \w+|stab(bed)?|gunshot|"
    r"burn(s|ed|t)?|scald\w*|blisters?|hypotherm\w*|frostbite|heat ?stroke|heat exhaustion|dehydrat\w*|rehydration|diarrh\w*|vomit\w*|"
    r"fevers?|infect\w*|sepsis|allerg\w*|anaphyla\w*|epipen|epinephrine|stings?|stung|bites?|bitten|snake\w*|poison\w*|overdos\w*|"
    r"cpr|resuscitat\w*|heart attack|strokes?|seizures?|unconscious|choking|chok(e|ed)|fractur\w*|broken (bone|arm|leg|rib|wrist|ankle)|"
    r"sprain\w*|splint\w*|concussion|head injury|in shock|electric shock|chest pain|asthma|diabet\w*|insulin|pregnan\w*|childbirth|in labor|"
    r"first aid|symptoms?|medications?|antibiotics?|painkillers?|tetanus|rabies|cardiac|pulse|not breathing|drown\w*|"
    r"signs of|what should i do if (someone|he|she|my))\b", re.I)
_NOT_MEDICAL = re.compile(r"\b(burn (ban|permit|pile|barrel)s?|burners?|calories?|cd|dvd|firewood|burn(ing)? (wood|trash|brush)|"
                          r"jump ?start|battery|boil water|wi-?fi)\b", re.I)

def is_medical(q):
    """2026-12-06 think: health questions that get Gemma's thinking mode (see ask/app.py medical_thinking)."""
    m = MEDICAL_Q.search(q or "")
    if not m:
        return False
    if m.group(0).lower() == "signs of":          # 'signs of' alone is too loose
        return bool(re.search(r"\b(attack|stroke|infection|shock|dehydration|hypothermia|overdose|poison\w*|allerg\w*|labor)\b", q, re.I))
    return not _NOT_MEDICAL.search(q)

def is_repair(q):
    return bool(REPAIR_Q.search(q) and not BOX_Q.search(q))

def is_howto(q):
    return bool(HOWTO_Q.search(q))

def manual_hits(question, n=3):
    """Questions about the box itself: search the owner's manual directly."""
    db = sqlite3.connect(f"file:{PDF_DB}?mode=ro", uri=True)
    words = [w for w in keywords(question) if len(w) > 2] or ["lantern"]
    rows = db.execute("""SELECT d.zim, d.title, d.path, p.page, snippet(pages, 1, '', '', '…', 24)
                         FROM pages p JOIN docs d ON d.id = p.doc_id
                         WHERE pages MATCH ? AND d.path = 'lantern-owners-manual.pdf'
                         ORDER BY bm25(pages, 1.0, 1.0) LIMIT ?""", (" OR ".join(f'"{w}"' for w in words), n)).fetchall()
    return [{"src": "pdf", "book": "technical", "name": "technical", "title": t, "page": int(pg),
             "link": f"/technical/{urllib.parse.quote(pth)}#page={pg}", "snippet": " ".join(sn.split())} for z, t, pth, pg, sn in rows]

def search(question, k=8, use_llm=True):
    raw = keywords(question)
    food = bool(re.search(r"(cook|recipe|food|meal|bake|can |canning|preserv|storage|rice|beans|meat)", question, re.I))
    howto, repair = is_howto(question), is_repair(question)
    use_llm = False
    llm = (llm_terms(question) if use_llm else [])
    queries = [raw] + ([llm] if llm and llm != raw else [])
    with cf.ThreadPoolExecutor(4) as ex:
        futs = [(ex.submit(kiwix_search, q), ex.submit(pdf_search, q)) for q in queries]
        lists = []
        for fk, fp in futs:
            k_, p_ = fk.result(), fp.result()
            lists += [k_, p_]
    if sum(len(l) for l in lists[0::2]) < 5:         # Kiwix ANDs terms: retry with the most specific words
        lists.append(kiwix_search(sorted(raw + llm, key=len, reverse=True)[:2]))
    if repair and "repair" not in (raw + llm):
        lists.append(kiwix_search((raw + ["repair"])[:6]))
        lists.append(pdf_search((raw + ["repair"])[:6]))
    knot, foodstore = bool(KNOT_Q.search(question)), bool(FOODSTORE_Q.search(question))
    radio, vehicle = bool(RADIO_Q.search(question)), bool(VEHICLE_Q.search(question))
    homerepair, chicken = bool(HOME_REPAIR_Q.search(question)), bool(CHICKEN_Q.search(question))
    school, preg_q = bool(SCHOOL_Q.search(question)), bool(PREG_Q.search(question))
    goat, solar = bool(GOAT_Q.search(question)), bool(SOLAR_Q.search(question))
    security, morale = bool(SECURITY_Q.search(question)), bool(MORALE_Q.search(question))
    if repair:   # 2026-11-28 ask-fixes: ask Restarters + iFixit directly with short queries
        ql = question.lower()
        dev = next((d for d in ("iphone", "android", "phone", "laptop", "tablet") if d in ql), "phone")
        topic = "charging" if "charg" in ql else "battery" if "battery" in ql else "port" if "port" in ql else "repair"
        lists += [kiwix_in(("restarters", "ifixit"), [dev, topic]), kiwix_in(("restarters", "ifixit"), [topic])]
    if knot:
        m = KNOT_Q.search(question); name = m.group(1).lower().rstrip("s")
        lists += [kiwix_in(("zimgit-knots", "scoutwiki"), [name]), pdf_search([name, "knot"])]
    if foodstore:
        ql = question.lower(); item = next((w for w in ("rice", "beans", "flour", "wheat", "grain", "oats") if w in ql), "food")
        lists += [kiwix_in(("zimgit-food", "trueprepper"), [item, "storage"]), kiwix_in(("zimgit-food", "trueprepper"), ["food", "storage"])]
    if radio:
        lists += [kiwix_in(("ham.",), ["handheld", "radio"], n=20),
                  kiwix_in(("ham.",), ["simplex", "repeater"], n=20),
                  kiwix_in(("ham.",), (raw + ["radio"])[:5], n=20),
                  pdf_search(["amateur", "radio"]), pdf_search(["handheld", "radio"]),
                  pdf_search(["weather", "radio"])]
    if vehicle:
        ql = question.lower()
        topic = "gasoline" if re.search(r"gas|fuel|petrol", ql) else "oil" if "oil" in ql else "belt" if "belt" in ql else "tire" if re.search(r"flat|tire|tyre", ql) else "repair"
        lists += [kiwix_in(("mechanics.",), [topic]), kiwix_in(("mechanics.",), raw[:4] or [topic])]
    if homerepair:
        lists += [kiwix_in(("diy.",), ["roof", "leak", "repair"], n=20),
                  kiwix_in(("diy.",), ["broken", "window", "glass"], n=20),
                  kiwix_in(("diy.",), raw[:5] or ["repair"], n=20),
                  pdf_search(["roof", "leak"]), pdf_search(["broken", "window"])]
    if chicken:
        lists += [pdf_search(["flock", "poultry"]), pdf_search(["chicken", "backyard"])]
    if school:
        lists += [kiwix_in(("gutenberg_en_lcc-l",), raw[:4] or ["teaching", "children"])]
    if goat:
        lists += [pdf_search(["dairy", "goat"]), pdf_search(["goat", "housing"]),
                  pdf_search(["goat", "milk"]), pdf_search(["milking", "goat"])]
    if solar:
        lists += [pdf_search(["solar", "cooker"]), pdf_search(["solar", "oven"]),
                  kiwix_in(("appropedia",), ["solar", "cooker"]),
                  kiwix_in(("solar.lowtech",), ["solar", "oven"])]
    if security:
        lists += [pdf_search(["burglary"]), pdf_search(["home", "security"]),
                  pdf_search(["door", "locks"]), pdf_search(["neighborhood", "watch"])]
    if morale:
        lists += [kiwix_in(("gutenberg_en_lcc-pz",), ["story", "children"], n=20),
                  kiwix_in(("gutenberg_en_lcc-ps",), ["story"], n=20),
                  kiwix_in(("boardgames.",), ["rules", "game"], n=20),
                  kiwix_in(("wikibooks",), ["card", "games"])]
    kw = raw + [w for w in llm if w not in raw]
    if BOX_Q.search(question) and not repair:
        lists = [manual_hits(question)] * 3 + lists   # weight the manual heavily for questions about the box
    scored = {}
    for lst in lists:
        for rank, r in enumerate(lst):
            if is_non_english_variant(r): continue
            w = weight(r["name"], r["title"], food, howto=howto, repair=repair, knot=knot, foodstore=foodstore,
                       radio=radio, vehicle=vehicle, homerepair=homerepair, chicken=chicken, school=school,
                       preg_q=preg_q, goat=goat, solar=solar, security=security, morale=morale,
                       snippet=r.get("snippet") or "")
            if w <= 0: continue
            key = (canon_title_dedupe(r["title"]), r.get("page")) if r["src"] == "pdf" else canon_title_dedupe(r["title"])
            s_ = w / (10 + rank)
            if key in scored: scored[key] = (scored[key][0] + s_, scored[key][1])   # found by both: boost
            else: scored[key] = (s_, r)
    # Lexical re-rank: favour results whose title/snippet contain the person's own words (stemmed loosely).
    stems = {w[:5] for w in raw if len(w) > 2}
    def overlap(text):
        t = text.lower()
        return sum(1 for st in stems if st in t) / max(1, len(stems))
    scored = {k: (v[0] * (1 + 1.0 * overlap(v[1]["title"]) + 0.3 * overlap(v[1].get("snippet", ""))), v[1])
              for k, v in scored.items()}
    best, per_doc, per_book, seen_file, seen_title = [], {}, {}, set(), set()
    for s_, r in sorted(scored.values(), key=lambda x: -x[0]):
        d = (r["src"], canon_title_dedupe(r["title"]))
        if per_doc.get(d, 0) >= (2 if r["src"] == "pdf" else 1): continue
        if per_book.get(r["name"], 0) >= 3: continue
        ft = (canon_file(r), r.get("page"))
        tp = (canon_title_dedupe(r["title"]), r.get("page"))
        if r["src"] == "pdf" and ft[0] and ft in seen_file: continue
        if r["src"] == "pdf" and tp[0] and tp in seen_title: continue
        per_doc[d] = per_doc.get(d, 0) + 1
        per_book[r["name"]] = per_book.get(r["name"], 0) + 1
        if r["src"] == "pdf":
            if ft[0]: seen_file.add(ft)
            if tp[0]: seen_title.add(tp)
        best.append(r)
        if len(best) >= k: break
    return kw, best

if __name__ == "__main__":
    import sys, time
    for q in sys.argv[1:]:
        t0 = time.time(); kw, res = search(q)
        print(f"\n### {q}\n    keywords: {' '.join(kw)}   ({(time.time()-t0)*1000:.0f} ms)")
        for r in res:
            where = f"p.{r['page']}" if r["src"] == "pdf" else ""
            print(f"   - [{r['name'][:22]:22}] {r['title'][:58]:58} {where}")
