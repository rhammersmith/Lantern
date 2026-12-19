"""Lantern web backend: Ask (library-grounded answers, optional photo), place search, routing, map style.

Runs behind nginx on 127.0.0.1:8000. All heavy services are local:
  kiwix-serve 127.0.0.1:8099 (/library), llama-server 127.0.0.1:8080, GraphHopper 127.0.0.1:8989.
"""
import asyncio, base64, io, json, math, os, re, shutil, sqlite3, struct, subprocess, tempfile, time, urllib.parse, wave
from concurrent.futures import ThreadPoolExecutor

import httpx
from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from lxml import html as LH
from PIL import Image, ImageOps
import pillow_heif

import retrieve
import addrsearch
import online   # optional Grok online mode (off unless a key is configured)
import chat

pillow_heif.register_heif_opener()
app = FastAPI(title="Lantern")
ACCEPTED: dict[str, float] = {}   # hotspot client IP -> time it was marked signed-in
LLM = "http://127.0.0.1:8081"  # through prepper-llmgate (admin requests go first)
KIWIX_HOST = "http://127.0.0.1:8099"
GH = "http://127.0.0.1:8989"
PDF_DB = "/srv/prepper/index/pdf.db"
PLACES_DB = "/srv/prepper/routing/places.db"
MAP_ZIM = "maps_en_united-states-of-america_2026-06"
HOME = (36.6002, -121.8947)   # Example County, CA
POOL = ThreadPoolExecutor(4)
NICE = {"armypubs": "US Army publications", "zimgit-post-disaster": "Post-disaster library", "zimgit-medicine": "Medical library",
        "zimgit-water": "Water library", "zimgit-food-preparation": "Food library", "zimgit-knots": "Knots library",
        "usda-2015": "USDA canning guides", "irp.fas.org": "Military medicine manuals", "california": "California guides", "books": "Hesperian books", "technical": "Technical guides",
        "ready.gov": "Ready.gov (FEMA)"}
def nice_book(b):
    return next((v for k, v in NICE.items() if b.startswith(k)), b)

SYSTEM = """You are the offline assistant on Lantern, an emergency knowledge box with no internet.
Answer the question using the numbered library excerpts. Be brief, practical and calm: short steps or bullet points.
Cite excerpts like [1] or [2] after the facts they support.
If the excerpts don't cover a step, dose, or procedure, say so. Give only general, widely accepted advice for the gaps. Do not invent doses, numbers or facts, and do not cite a page, appendix or figure whose content is not in the excerpts.
When excerpts disagree, say so and prefer a dedicated official guide over a passing mention (for health, prefer a current Hesperian / Where There Is No Doctor excerpt when one is present; for water treatment, distinguish clear vs cloudy water if both appear).
If excerpts describe more than one method (for example a land solar still and a sea still), label each and do not apply limits from one to the other.
For medical emergencies, tell the person to get professional help if at all possible.
For how-to and first-aid questions, prefer a field manual or current Hesperian excerpt over a general encyclopedia page. If an official quick reference is present, prefer it over a conflicting passing mention for that dose.
Excerpts marked (QUICK REFERENCE) are current, checked summaries. When one is present, build the answer mainly from it and in its order.
Add details from other excerpts only if they do not contradict it, and leave out older advice it replaces (for example, never say a tourniquet
usually costs the limb or should be a last resort, and do not offer pressure points instead of a tourniquet). Do not add extra methods it does not mention.
For ammunition reloading/handloading: never state powder charge weights or overall lengths yourself, even if they appear
in the excerpts (small transcription errors can be dangerous). Name the manual and page to read, and remind them to follow
the published data exactly, start at the minimum (starting) load, and work up carefully.
When an excerpt gives a recipe, mix, or step-by-step procedure that answers the question, copy its amounts and steps exactly as written (cite it); do not replace them with "see page N" and do not change any amount.
Only for food, foraging, medicine or health questions: remind them to check the linked sources, and never say a wild
plant or mushroom is safe to eat based on a photo. Do not give a confidence percentage.
When the question asks about a larger container than an excerpt's stated amount, give the source's own amount first, then you may scale it by plain multiplication only (for example 55 gallons is 11 times 5 gallons), show the arithmetic step by step, and say it is scaled from the source. Never invent an amount or ratio that no excerpt supports."""

# ---------------------------------------------------------------- medical thinking (2026-12-06)
# Config is re-read on every Ask, so switching needs no restart:  /srv/prepper/ask/ask_config.json
#   {"medical_thinking": true, "thinking_budget_tokens": 450, "answer_tokens": 700, "thinking_excerpt_chars": 4800}
# Per-request thinking works with the server's global "--reasoning off" (chat_template_kwargs.enable_thinking).
CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ask_config.json")
CFG_DEFAULT = {"medical_thinking": False, "thinking_budget_tokens": 450, "answer_tokens": 700, "thinking_excerpt_chars": 4800}
def ask_config():
    cfg = dict(CFG_DEFAULT)
    try:
        cfg.update(json.load(open(CFG_PATH)))
    except Exception:
        pass
    env = os.environ.get("LANTERN_MEDICAL_THINKING")
    if env is not None:
        cfg["medical_thinking"] = env.lower() in ("1", "true", "yes", "on")
    return cfg

def _trim_for_thinking(sources, cap):
    """Keep the 4096-token context from overflowing while thinking: quick-reference cards stay whole,
    other excerpts share what is left of `cap` characters."""
    lead = sum(len(s["excerpt"]) for s in sources if s.get("book") == "Quick reference")
    rest = [s for s in sources if s.get("book") != "Quick reference"]
    share = max(350, (cap - lead) // max(1, len(rest)))
    out = []
    for s in sources:
        if s.get("book") != "Quick reference" and len(s["excerpt"]) > share:
            s = {**s, "excerpt": s["excerpt"][:share].rsplit(" ", 1)[0] + " …"}
        out.append(s)
    return out

# ---------------------------------------------------------------- AI queue (one job at a time)
# Ask, Chat and Translate (text, photo, or voice) share this single lock/slot.
_lock = asyncio.Lock()
_waiting = 0
_pending = []          # (ticket, kind) waiting to start, in order
_ticket = 0
_job_kind = None       # "ask" | "chat" | "translate" | "translate-photo" | "voice"
_job_started = None
_avg = {"ask": 110.0, "chat": 40.0, "translate": 60.0, "translate-photo": 120.0, "voice": 30.0}
_avg_n = {"ask": 0, "chat": 0, "translate": 0, "translate-photo": 0, "voice": 0}
_KIND_LABEL = {"ask": "Ask", "chat": "Chat", "translate": "Translate", "translate-photo": "Photo translate", "voice": "Voice translate"}

def _queue_join(kind):
    """Mark a job as waiting. Returns a ticket used for position and leave."""
    global _waiting, _ticket
    _ticket += 1
    tid = _ticket
    _waiting += 1
    _pending.append((tid, kind))
    return tid

def _queue_position(tid):
    for i, (t, _k) in enumerate(_pending):
        if t == tid:
            return i + 1
    return max(1, _waiting)

def _queue_leave(tid):
    """Drop a waiting job that never started (disconnect or error before the lock)."""
    global _waiting
    before = len(_pending)
    _pending[:] = [(t, k) for t, k in _pending if t != tid]
    if len(_pending) < before and _waiting > 0:
        _waiting -= 1

def _queue_start(tid, kind):
    """Caller already holds _lock. Move this ticket from waiting to current."""
    global _waiting, _job_kind, _job_started
    before = len(_pending)
    _pending[:] = [(t, k) for t, k in _pending if t != tid]
    if len(_pending) < before and _waiting > 0:
        _waiting -= 1
    _job_kind = kind
    _job_started = time.time()

def _queue_finish(kind, seconds):
    global _job_kind, _job_started
    if seconds is not None and seconds >= 5 and kind in _avg:
        n = min(_avg_n[kind], 7)
        _avg[kind] = (_avg[kind] * n + float(seconds)) / (n + 1)
        _avg_n[kind] += 1
    if _job_kind == kind:
        _job_kind = None
        _job_started = None

def _queue_snapshot():
    busy = _lock.locked()
    kind = _job_kind if busy else None
    running = int(time.time() - _job_started) if busy and _job_started else 0
    est = 0
    if busy:
        est += max(0, int(round(_avg.get(kind or "ask", 110) - running)))
    for _t, k in _pending:
        est += int(round(_avg.get(k, 110)))
    return {
        "busy": busy,
        "current_kind": kind,
        "running_secs": running,
        "waiting": _waiting,
        "est_wait_secs": est if (busy or _waiting) else 0,
    }

# ---------------------------------------------------------------- passages
def _window_span(text, words, size, exclude=None):
    if len(text)<=size: return 0, text
    lw=text.lower(); stems=[w[:5] for w in words if len(w)>2] or list(words)
    best,best_i=-1,0
    for i in range(0, max(1,len(text)-size), 120):
        if exclude:
            overlap=max(0, min(i+size, exclude[1])-max(i, exclude[0]))
            if overlap>150: continue
        seg=lw[i:i+size]; s=sum(seg.count(st) for st in stems)+2*sum(1 for st in stems if st in seg)
        if s>best: best,best_i=s,i
    if best<0: return None, ""
    start=text.rfind(". ", 0, best_i+1); start=0 if start<0 or best_i-start>200 else start+2
    snippet=text[start:start+size].strip()
    if start+size<len(text): snippet+="…"
    return start, snippet
def _best_window(text, words, size=1100):
    text=re.sub(r"\s+", " ", text).strip()
    _,snippet=_window_span(text, words, size)
    return snippet or text
def _excerpt(text, words, size=1100, second=600, cap=1700):
    text=re.sub(r"\s+", " ", text).strip()
    if len(text)<=size: return text
    s1,a=_window_span(text, words, size)
    if not a: return text[:size]
    if len(text)<=size+80: return a
    s2,b=_window_span(text, words, second, exclude=(s1,s1+size) if s1 is not None else None)
    if not b or b.rstrip("…") in a or a.rstrip("…") in b:
        return a if len(a)<=cap else a[:cap].rstrip()+"…"
    out=" […] ".join((b,a) if s2<s1 else (a,b))
    return out if len(out)<=cap else out[:cap].rstrip()+"…"

def _kiwix_text(link):
    try:
        r = httpx.get(KIWIX_HOST + link.split("#")[0], timeout=15)
        doc = LH.fromstring(r.content)
        for bad in doc.xpath("//script|//style|//nav|//header|//footer|//*[contains(@class,'navbox')]|//*[contains(@class,'reflist')]|//table"):
            bad.drop_tree()
        return " ".join(p.text_content() for p in doc.xpath("//p|//li|//h2|//h3|//dd")) or doc.text_content()
    except Exception:
        return ""

def _pdf_text(r):
    db = sqlite3.connect(f"file:{PDF_DB}?mode=ro", uri=True)
    if r["name"] in ("california", "technical", "books"):
        path = urllib.parse.unquote(r["link"].split("#")[0].rstrip("/").split("/")[-1])
        row = db.execute("""SELECT p.body FROM pages p JOIN docs d ON d.id = p.doc_id
                            WHERE d.zim = ? AND d.path = ? AND p.page = ? LIMIT 1""",
                         (r["name"], path, r["page"])).fetchone()
    else:
        row = db.execute("""SELECT p.body FROM pages p JOIN docs d ON d.id = p.doc_id
                            WHERE d.title = ? AND p.page = ? LIMIT 1""", (r["title"], r["page"])).fetchone()
    return row[0] if row else r.get("snippet", "")

# 2026-11-28 ask-fixes: pull the actual procedure page for common emergencies, and follow "see page N" references.
_WS = re.compile(r"^(?!.*\b(rice|beans|food|fuel|gas|grain|flour)\b)(?=.*\bwater\b)(?=.*\b(stor\w*|barrels?|drums?|55)\b)", re.I | re.S)
PROC = [
    (_WS, '"food" AND "grade" AND "water" AND "container" AND "bleach"', ["food-grade", "bleach", "drops", "gallon", "storage", "container", "teaspoon"]),
    (_WS, '"scant" AND "teaspoon" AND "sodium" AND "hypochlorite" AND "closures"', ["disinfect", "container", "bleach", "scant", "gallons", "rinse"]),
    (_WS, '"stored" AND "water" AND "every six months"', ["store", "plastic", "drums", "seal", "cool", "dark", "months"]),
    (re.compile(r"\b(rehydrat\w*|ors|diarrh\w*|dehydrat\w*)\b", re.I), '"rehydration" AND "sugar" AND "salt"', ["rehydration", "sugar", "salt", "water", "liter", "teaspoon"]),
    (re.compile(r"\b(heat ?stroke|sun ?stroke|heat exhaustion|overheat\w*)\b", re.I), '"heatstroke" AND "cool"', ["heatstroke", "cool", "shade", "water", "fan", "body"]),
    (re.compile(r"^(?!.*(bleed|hemorrhag)).*\b(deliver\w* (a |the )?baby|childbirth|giving birth|in labou?r)\b", re.I | re.S), '"baby" AND "shoulders" AND "contraction" AND "head"', ["shoulders", "head", "contraction", "baby", "turn", "gentle", "push"]),
    (re.compile(r"\b(solar still|pit still|(build|make|dig)\w* (a |an )?(water )?still)\b", re.I), '"belowground" AND "still" AND "plastic" AND "rock"', ["belowground", "still", "dig", "container", "plastic", "sheet", "rock", "tube", "seal"], 2),
    (re.compile(r"^(?!.*\b(birth|childbirth|deliver\w*|labou?r|postpartum|pregnan\w*|placenta|period|menstru\w*|miscarriage|womb)\b).*\b(bleed\w*|hemorrhag\w*|haemorrhag\w*|tourniquet|wound\w*|laceration|(a|deep|bad) cut)\b", re.I | re.S), '"apply direct pressure" AND "tourniquet"', ["bleeding", "direct pressure", "elevat", "tourniquet", "dressing", "pack", "pressure"], 3),
]
OB_BAD = re.compile(r"mother|oxytocin|pituitrin|disorders|cancer|platelet|postpartum|menstru|menorrhagia|childbirth|pregnan|placenta|womb|after the baby|labou?r", re.I)
VARIANT = re.compile(r"\b(double|water|eskimo|portuguese|spanish|french|bight|coil|running)\b", re.I)
KPROC = [   # 2026-11-28 ask-fixes2: named library articles that carry the basic procedure
    (re.compile(r"\bbowline\b", re.I), ("scoutwiki",), ["bowline"], r"^Bowline$", ["tying", "bunny", "hole", "tree", "loop"], r"Tying This knot"),
    (retrieve.FOODSTORE_Q, ("trueprepper",), ["mylar"], r"Mylar Bags", ["mylar", "oxygen", "absorber", "airtight", "cool", "dry", "dark", "rice", "beans"], r"How to Use Mylar Bags Mylar bags have"),
    (retrieve.FOODSTORE_Q, ("trueprepper",), ["oxygen", "absorbers"], r"Oxygen Absorbers", ["oxygen", "absorber", "airtight", "cool", "dry", "dark", "rice", "beans", "mylar"], r"Absorbent Material The main way"),
]
SEE_PAGE = re.compile(r"\b(?:see|turn to|on) (?:page|p\.) ?(\d{1,4})\b", re.I)

def _doc_where(r):
    if r["name"] in ("california", "technical", "books"):
        return "d.zim = ? AND d.path = ?", (r["name"], urllib.parse.unquote(r["link"].split("#")[0].rstrip("/").split("/")[-1]))
    return "d.title = ?", (r["title"],)

def _pdf_link(zim, path, page):
    kind = zim if zim in ("california", "technical", "books") else (zim.split("_")[0] if zim else zim)
    if zim in ("california", "technical", "books") or kind in ("california", "technical", "books"):
        return f"/{kind}/{urllib.parse.quote(path)}#page={page}"
    zname = zim[:-4] if zim and zim.endswith(".zim") else (zim or "")
    return f"/library/content/{zname}/{urllib.parse.quote(path)}#page={page}"

def _index_page_nums(text, words):
    """Page numbers from index-style entries such as 'Abscess, 87' or 'diagnosis and treatment, 87'."""
    nums = []
    body = text or ""
    for m in SEE_PAGE.finditer(body):
        n = int(m.group(1))
        if 5 <= n <= 500:
            nums.append(n)
    for w in words:
        if len(w) < 4:
            continue
        for m in re.finditer(rf"\b{re.escape(w)}[a-z]*[^\n.]{{0,80}}?,\s*(\d{{1,3}})\b", body, re.I):
            n = int(m.group(1))
            if 8 <= n <= 399:
                nums.append(n)
    return list(dict.fromkeys(nums))[:3]

def _follow_page(r, n, words):
    """Find the PDF page whose printed number is n (page index may be offset) and that matches the topic.

    Search every PDF that shares this book title so a dentist/Hesperian *index* chapter
    can follow 'Abscess, 87' into the treatment chapter of the same book.
    Returns (page, body, path, zim) or (None, '', None, None).
    """
    try:
        db = sqlite3.connect(f"file:{PDF_DB}?mode=ro", uri=True)
        title = r.get("title") or ""
        rows = []
        if title:
            rows = db.execute("""SELECT p.page, p.body, d.path, d.zim FROM pages p
                                 JOIN docs d ON d.id = p.doc_id WHERE d.title = ?""", (title,)).fetchall()
        if not rows:
            where, args = _doc_where(r)
            rows = [(*row, None, r.get("name")) for row in db.execute(
                f"SELECT p.page, p.body FROM pages p JOIN docs d ON d.id = p.doc_id WHERE {where}", args).fetchall()]
    except Exception:
        return None, "", None, None
    stems = [w[:5] for w in words if len(w) > 2]
    def score(row):
        b = (row[1] or "").lower(); edge = b[:160] + " " + b[-160:]
        s = sum(b.count(st) for st in stems)
        if re.search(rf"(^|\D){n}(\D|$)", edge): s += 8
        if re.match(rf"^\s*{n}\b", b): s += 12
        return s
    best = max(rows, key=score, default=None)
    if best and score(best) > 0:
        return best[0], best[1], best[2], best[3]
    return None, "", None, None

def _proc_sources(question):
    out = []
    for rx, expr, words, *opt in PROC:
        if not rx.search(question): continue
        try: hits = retrieve.pdf_expr(expr, n=opt[0] if opt else 1)
        except Exception: hits = []
        for h in hits:
            body = _pdf_text(h)
            ex = _excerpt(body, words, size=1300, second=400, cap=1700)
            if len(ex) >= 60:
                out.append({"n": 0, "title": h["title"], "book": nice_book(h["book"]), "link": h["link"], "page": h["page"], "excerpt": ex})
    return out[:3]

def _kproc_sources(question):
    out = []
    for rx, prefixes, kw, title_rx, words, start in KPROC:
        if not rx.search(question): continue
        try:
            hit = next((r for r in retrieve.kiwix_in(prefixes, kw, 8) if re.search(title_rx, r["title"], re.I)), None)
            txt = re.sub(r"\s+", " ", _kiwix_text(hit["link"])).strip() if hit else ""
        except Exception:
            hit, txt = None, ""
        if not txt: continue
        m = re.search(start, txt, re.I) if start else None
        ex = txt[m.start():m.start() + 1100].strip() if m else _excerpt(txt, words, size=1100, second=300, cap=1400)
        out.append({"n": 0, "title": hit["title"], "book": nice_book(hit["book"]), "link": hit["link"], "page": None, "excerpt": ex})
    return out[:2]

def gather(question, extra_terms=None, k=5):
    # Photo questions: lead with what the photo shows and skip the AI query rewrite. A second AI call would
    # evict the cached photo from llama.cpp's single slot and force it to be processed again (~30 s).
    q = " ".join(extra_terms) if extra_terms else question   # photo: search for what it is; the AI still sees the question
    kw, results = retrieve.search(q, k=12, use_llm=False)  # never use the big model just to rewrite the query
    fetch_n = min(len(results), max(k + 2, k))
    fetch = results[:fetch_n]
    texts = list(POOL.map(lambda r: _pdf_text(r) if r["src"] == "pdf" else _kiwix_text(r["link"]), fetch))
    sources = []
    used = set()
    knot = bool(retrieve.KNOT_Q.search(question)) and not VARIANT.search(question)
    trauma = bool(PROC[-1][0].search(question))
    wstore = bool(_WS.search(question))
    for r, t in zip(fetch, texts):
        if knot and VARIANT.search(r["title"]): continue
        excerpt = _excerpt(t or r.get("snippet", ""), kw)
        if len(excerpt) < 60:
            continue
        if knot and VARIANT.search(excerpt[:300]): continue
        if wstore and re.search(r"grey ?water|wetland|marsh|CCAT", r["title"] + " " + excerpt[:400], re.I): continue
        if trauma and OB_BAD.search(r["title"] + " " + excerpt[:400]): continue   # general bleeding is not postpartum/menstrual
        if r["src"] == "pdf":
            refs = _index_page_nums((t or "") + " " + excerpt, kw)
            for num in refs:
                pg, body, path, zim = _follow_page(r, num, kw)
                if not body:
                    continue
                # Skip if we landed back on the same index page.
                if pg == r.get("page") and (not path or path == urllib.parse.unquote((r.get("link") or "").split("#")[0].rstrip("/").split("/")[-1])):
                    continue
                excerpt += f" [p. {num} of the same book:] " + _excerpt(body, kw, size=900, second=300, cap=1100)
                if path and zim:
                    r = dict(r)
                    r["page"] = pg
                    r["link"] = _pdf_link(zim, path, pg)
                break
        sources.append({"n": len(sources) + 1, "title": r["title"], "book": nice_book(r["book"]), "link": r["link"],
                        "page": r.get("page"), "excerpt": excerpt})
        used.add((r["link"], r.get("page")))
        if len(sources) >= k:
            break
    if not extra_terms:
        proc = ([p for p in _proc_sources(question) if (p["link"], p["page"]) not in used] + _kproc_sources(question))[:3]
        if proc:
            sources = proc + [s for s in sources if (s["link"], s["page"]) not in {(p["link"], p["page"]) for p in proc}][:max(2, k - len(proc))]
            for i, s in enumerate(sources, 1): s["n"] = i
            used |= {(p["link"], p["page"]) for p in proc}
    more = [{"title": r["title"], "book": nice_book(r["book"]), "link": r["link"], "page": r.get("page")}
            for r in results if (r["link"], r.get("page")) not in used]
    return kw, sources, more

# ---------------------------------------------------------------- photos
def prepare_photo(data: bytes, size: int = 768) -> str:
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im).convert("RGB")   # fix phone rotation; EXIF (incl. GPS) is not kept
    im.thumbnail((size, size))
    buf = io.BytesIO(); im.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

async def llm_complete(client, messages, max_tokens):
    r = await client.post(f"{LLM}/v1/chat/completions", timeout=600,
                          json={"messages": messages, "max_tokens": max_tokens, "temperature": 0.2})
    return r.json()["choices"][0]["message"]["content"].strip()


ASK_HOME=(36.6777,-121.6555)
BLEACH_Q=re.compile(r"\b(bleach|chlorine\s+bleach|sodium hypochlorite)\b",re.I)
LOCAL_Q=re.compile(r"\b(walking route|driving route|bike route|directions?\b|how do i (get|go|walk|drive)|route from|route to|how far (is|to)|nearby places)\b",re.I)
NEAREST_Q=re.compile(r"\b(nearest|closest)\b",re.I)
NO_FACILITY_Q=re.compile(r"\b(if there is no|when there is no|with no|without a? )\b",re.I)
BLEACH_CARD=("Emergency drinking water. Sources: cdc-make-water-safe-during-emergency.pdf and "
"epa-emergency-disinfection-of-drinking-water-2017.pdf. Boiling is best: a rolling boil for 1 minute. "
"Only at high altitude (CDC: above 6,500 ft; EPA: above 5,000 ft) boil 3 minutes; Example County is at sea level, so 1 minute. If water is cloudy, let it settle and filter through a clean cloth, "
"paper towel, or coffee filter first, then treat (EPA). Use regular unscented household bleach "
"only when you cannot boil — not scented, color-safe, or bleach with added cleaners. "
"For 6% unscented bleach: 8 drops per gallon of clear water, or 16 drops per gallon if cloudy. "
"For 8.25% unscented bleach: 6 drops per gallon of clear water, or 12 drops per gallon if cloudy (EPA). "
"Double the bleach dose if water is cloudy, colored, or very cold (EPA). CDC: 8 drops of 5%-9% "
"unscented household bleach per gallon, or 16 drops if cloudy. Stir, then wait 30 minutes. The "
"water should have a slight chlorine smell; if it does not, repeat the same dose and wait 15 "
"minutes more (EPA).")
BLEED_Q=re.compile(r"\b(bleed\w*|hemorrhag\w*|tourniquet|spurting|gushing|lots of blood|blood everywhere)\b",re.I)
BLEED_CARD=("Severe bleeding. Source: TC 4-02.1 First Aid (US Army, 2016), chapter 6, which matches current Stop the Bleed training. "
"Call 911 if any phone works. Put on gloves if you have them. Expose the wound. Press hard, directly on the wound, with a dressing "
"or clean cloth, using both hands and your body weight. Pack a deep or gaping wound with gauze or clean cloth and keep pressing. "
"Then wrap a pressure dressing firmly over it; if blood soaks through, add more on top and keep pressure (do not pull it off). "
"If bleeding from an arm or leg is life-threatening (spurting, pooling, soaking through, or not stopping with pressure) apply a "
"tourniquet right away (TC 4-02.1 6-7): 2 to 3 inches above the wound, not on a joint; pull the band tight, twist the windlass "
"until the bleeding stops, lock it, and write T and the time on the person. Do not loosen or remove it; get the person to medical "
"care. Current training: a tourniquet used this way saves lives and limb loss is rare when it stays on under about 2 hours; old "
"books that say a tourniquet usually costs the limb or is only a last resort are out of date. Raising the limb or pressing a "
"pressure point is not enough by itself. Improvised tourniquet: a strip of cloth at least 1 to 2 inches wide with a stick as a "
"windlass, never string or wire. After the bleeding stops, treat for shock: lay the person flat, keep them warm, and watch breathing.")
BURN_Q=re.compile(r"\b(burn|burns|burned|burnt|scald\w*|blister\w*)\b",re.I)
BURN_CARD=("Burns. Sources: TC 4-02.1 First Aid (US Army, 2016), chapter 7, and standard Red Cross / burn-center first aid. "
"First stop the burning: move away from the heat; if clothing is on fire, stop, drop and roll or smother it. Cool a heat or "
"scald burn under cool running water (not ice or ice water) for 10 to 20 minutes. Take off rings, watches and bracelets from a "
"burned hand or wrist right away, before it swells (TC 4-02.1). Cut clothing away; do not pull off clothing stuck to the burn. "
"Do not break blisters. Do not put butter, grease, oil, toothpaste or ice on a burn (TC 4-02.1). Cover it loosely with a dry, "
"sterile, non-stick dressing or clean plastic wrap. Get medical care if the burn is bigger than the person's palm, looks deep "
"(white, leathery, brown or charred, or painless), is on the hands, face, feet, genitals or a major joint, goes all the way around "
"an arm, leg or finger, is from electricity or chemicals, is on a small child or older adult, or shows infection later (pus, spreading "
"redness, fever, bad smell). Chemical burn: flush with lots of water for at least 20 minutes; brush dry chemicals off first.")
TSUNAMI_Q=re.compile(r"\b(tsunami\w*|tidal wave)\b",re.I)
TSUNAMI_CARD=("Tsunami. Sources: How to Survive a Tsunami and the Tsunami Preparedness Handout (California Geological Survey), on this box. "
"Natural warnings: strong ground shaking, a loud ocean roar, or the water pulling back far and exposing the sea floor. Respond to whichever "
"warning comes first, natural or official. If you feel more than 20 seconds of very strong shaking and are in a tsunami hazard zone, "
"evacuate as soon as it is safe. On the beach or in a harbor, after any earthquake no matter how small, move inland or to high ground at once. "
"Do not wait for an official warning. GO ON FOOT: roads and bridges may be damaged; avoid downed power lines. In Example County the danger is the "
"low ground next to the bay: beaches, the wharves and harbor, and low streets near the shore. Head uphill and away from the water. "
"Tsunami surge on land is usually less than 1 mile. If you cannot get out, go to the third floor or higher of a sturdy building (last resort). "
"Waves may keep coming for 8 hours or longer and the first wave is often not the biggest: stay on high ground until officials say it is safe. "
"If you hear of a warning but felt no earthquake, get more information (NOAA weather radio, local radio). If you are outside the hazard zone, stay where you are.")
CO_Q=re.compile(r"\b(carbon monoxide|co poisoning|co alarm|co detector|generator (in|inside)|fumes)\b",re.I)
CO_CARD=("Carbon monoxide. Sources: Ready.gov Be Prepared for a Power Outage (on this box) and CDC carbon monoxide guidance. "
"Carbon monoxide has no smell or color. Early signs feel like the flu: headache, dizziness, weakness, upset stomach or vomiting, chest pain, "
"confusion. Several people or pets sick at once in the same place is a strong clue. People who are asleep or drunk can die before they notice "
"anything. Cherry-red skin is a rare, late sign: do not wait for it. If you suspect carbon monoxide: get everyone out into fresh air at once, "
"call 911, and do not go back in until it has been aired out and checked. Prevention: run generators, camp stoves and charcoal grills outdoors "
"only, at least 20 feet from windows, doors, vents and garages (Ready.gov). Never run a generator or car in a garage, even with the door open. "
"Never heat the house with a gas stove, oven, grill or dryer. Use a battery-powered carbon monoxide alarm.")
FOOD_Q=re.compile(r"\b(fridge|refrigerat\w*|freezer|frozen food|thaw\w*)\b",re.I)
FOOD_CARD=("Food after a power outage. Sources: Ready.gov Be Prepared for a Power Outage (on this box) and USDA food safety guidance. "
"Keep the fridge and freezer doors closed. A closed fridge keeps food cold for about 4 hours. A full freezer stays safe about 48 hours, "
"a half-full freezer about 24 hours (USDA). Throw away refrigerated perishable food that has been above 40 F for more than 4 hours (Ready.gov): "
"meat, poultry, fish, eggs, milk, soft cheese, cooked food and leftovers, cut fruit, and anything with an odd smell, color or texture. "
"Hard cheese, butter, whole fruits and vegetables, and most condiments usually keep longer (USDA). Frozen food that still has ice crystals "
"or is at 40 F or below can be refrozen or cooked. A fridge thermometer settles it. When in doubt, throw it out. Never taste food to test it.")
POISON_OAK_Q=re.compile(r"\b(poison (oak|ivy|sumac)|urushiol)\b",re.I)
POISON_OAK_CARD=("Poison oak. Source: Poison Oak Pest Notes (UC IPM), California guides on this box. Western poison oak is the only kind in California. "
"Its oil (urushiol) causes the rash. Wash the skin as soon as you can with soap and cool water. The oil stays on clothing, tools, pets and "
"fingernails for months and spreads from them, so wash those too and scrub under fingernails. The fluid in the blisters does not spread the rash. "
"Do not scratch: bacteria from fingernails can infect it. The rash usually clears in 1 to 2 weeks without treatment. For the itch: wet compresses "
"or soaking in cool water; over-the-counter hydrocortisone cream; calamine, zinc oxide, baking soda or colloidal oatmeal. Never burn poison oak: "
"the smoke carries the oil and can badly hurt the lungs. See a doctor if: fever over 100 F; pus, soft yellow scabs or tenderness; itching keeps "
"getting worse; the rash is on the eyes, mouth or genitals or covers more than a quarter of the skin; it is not better in a few weeks; a known severe "
"reaction; or any trouble breathing.")
BOWLINE_Q=re.compile(r"\bbowline\b",re.I)
BOWLINE_CARD=("Bowline (a fixed loop that does not slip or jam). Standard method, as in the Scout and knot books on this box: "
"1. Make a small overhand loop in the standing part of the rope (the long part), with the part going toward the end lying on top. This is the 'hole'. "
"2. Bring the working end (the free end) up through the small loop from underneath: 'the rabbit comes out of the hole'. "
"3. Pass the working end around behind the standing part: 'around the tree'. "
"4. Bring it back down through the small loop the same way it came up: 'back down the hole'. "
"5. Hold the working end against the side of the big loop and pull the standing part to tighten. Leave a tail at least 10 to 12 rope widths long. "
"Size the big loop before tightening. Check: the working end should finish inside the big loop. A bowline can shake loose when not under load: "
"add a stopper knot in the tail for safety, and do not use it alone for climbing.")
GAS_Q=re.compile(r"\b(gasoline|petrol|diesel|gas can|fuel stabili\w*|sta-?bil)\b|\b(store|storing|storage|stockpile|shelf life|go(es)? bad|stale|old)\b.*\b(gas|fuel)\b",re.I)
GAS_CARD=("Storing gasoline. General fuel-storage guidance (fuel makers and fire departments; no book on this box covers it well). "
"Untreated gasoline starts to go stale in about 3 to 6 months; ethanol blends (E10, normal pump gas in California) can absorb water and separate "
"sooner. Add fuel stabilizer to FRESH gas when you fill the can and it usually keeps 1 to 2 years; stabilizer cannot fix gas that is already stale. "
"Diesel keeps roughly 6 to 12 months, longer with stabilizer and biocide. Store in approved, labeled, tightly closed fuel containers, filled about 95 "
"percent to leave room for expansion. Keep them cool, shaded and ventilated, in a detached shed or garage away from living spaces, pilot lights, "
"water heaters and anything that sparks. Never store gasoline in the house or a basement. Rotate: pour older gas into the car and refill with fresh. "
"Stale gas smells sour or varnish-like and looks darker; use it diluted in a car or dispose of it at a household hazardous waste site.")
WATER_Q=re.compile(r"\b(purif\w* (the |my |drinking )?water|disinfect\w* (the )?water|make water safe|safe to drink|treat (the )?water|purific\w* (el )?agua|potabiliz\w*|agua (potable|para beber)|cloro|lej[ií]a|blanqueador)\b",re.I)
# 2026-12-06 content: two quick-reference cards for gaps the test harness found (allergic reaction, dry-food shelf life).
# Text is quoted or paraphrased from NIAID (NIH) and USDA FoodKeeper; full write-ups are in /books/lantern-ref-*.pdf.
ALLERGY_Q=re.compile(r"\b(anaphyla\w*|epi-?pens?|epinephrine|adrenaline|auto-?injectors?|allergic (reaction|shock))\b|\b(stung|stings?|bee|bees|wasps?|hornets?|yellow ?jackets?|peanuts?|tree nuts?|shellfish|allerg\w*)\b.{0,100}\b(throat|tongue|lips?|breath\w*|hives|wheez\w*|faint\w*|dizz\w*)\b|\b(throat|tongue|lips?)\b.{0,60}\b(swell\w*|swollen|clos\w*|tight\w*)\b",re.I|re.S)
ALLERGY_CARD=("Severe allergic reaction (anaphylaxis). Sources: NIAID (NIH) Guidelines for the Diagnosis and Management of Food Allergy in the United States, "
"Summary for Patients (NIH Pub. 11-7699, May 2011) and the NIAID Anaphylaxis page, on this box. CALL 911 (or your local emergency number) RIGHT AWAY. "
"Signs: hives, itching or redness all over with swelling of the lips, tongue or back of the throat; trouble breathing, wheeze, cough, chest tightness; vomiting, cramps or diarrhea; "
"dizziness, weak pulse, fainting. Throat tightness or swelling and trouble breathing can be life-threatening. The most common causes are foods (especially peanuts), medications and stinging insects. "
"TREATMENT: epinephrine (adrenaline) is the best treatment for anaphylaxis and should be given immediately when symptoms begin. If an epinephrine auto-injector (for example an EpiPen) is available, "
"inject epinephrine into the thigh muscle. NIAID gives no dose rule: follow the instructions printed on the device and the prescriber's instructions (the strengths in NIAID's sample plan are 0.15 mg and 0.3 mg auto-injectors). "
"Call 911 if you have not already. Remove the allergenic food from the mouth or skin. Place the person lying down, with the legs raised if possible. Epinephrine acts immediately but does not last long, so repeat doses may be needed; "
"NIAID: delays in giving epinephrine can result in rapid decline and death within 30 to 60 minutes. Antihistamines should only be a secondary treatment: giving antihistamines instead of epinephrine may place a person at significantly "
"increased risk, and asthma inhalers and antihistamines cannot be depended on in anaphylaxis. Symptoms can go away and return 8 to 72 hours later, so the person must be taken to an emergency facility and watched for 4 to 6 hours or longer. "
"If there is no auto-injector, call 911 immediately and keep the person lying down with the legs raised if possible.")
FOODKEEP_Q=re.compile(r"\b(rice|(?<!green )(?<!string )(?<!wax )beans?|lentils?|split peas?|pasta|oats|oatmeal|quinoa|bulgur|powdered milk|dry milk|dried milk)\b.{0,60}\b(last|lasts|shelf[- ]life|keep|keeps|stor\w*|expir\w*|go(es)? bad|good for)\b|\b(shelf[- ]life|stor\w*|how long)\b.{0,60}\b(rice|dry beans|dried beans|lentils|pasta|oats|quinoa|powdered milk)\b",re.I|re.S)
FOODKEEP_CARD=("Shelf life of rice and dry staples. Source: USDA FSIS FoodKeeper data (v128), on this box. DRY RICE: white (or wild) rice lasts 2 years in the pantry from purchase, and 1 year after opening, or 6 months in the refrigerator after opening. "
"BROWN rice lasts 1 year in the pantry from purchase (shorter than white rice), 1 year after opening, or 6 months in the refrigerator after opening. COOKED rice: 4 to 6 days in the refrigerator, 6 months in the freezer. "
"FoodKeeper gives no special tips for rice and no figure for rice sealed in Mylar bags with oxygen absorbers or other airtight long-term containers; see the library articles on Mylar bags and oxygen absorbers for that, and keep stored food cool, dry and sealed. "
"Other dry foods (pantry): dried beans 1 to 2 years from purchase (1 year after opening); dried lentils 1 year; dried split peas 1 year; dry pasta without egg 2 years (1 year after opening); quinoa 2 to 3 years; bulgur 6 to 12 months; "
"whole-grain oats 4 months; barley, rye, spelt and farro 6 months; powdered milk 3 to 5 years in cool, dark storage (it may spoil in as little as 3 months in hot temperatures; 3 months after opening); honey 2 years. "
"These are USDA guidelines, not a guarantee: when unsure how food was stored, or if it smells or looks wrong, throw it out.")
def _card_source(title,card,page):
    return {"title":title,"book":"Quick reference","link":"/library/content/armypubs_en_all_2024-12/armypubs.army.mil/epubs/DR_pubs/DR_a/ARN14135-TC_4-02.1-002-WEB-3.pdf#page="+str(page),"page":None,"excerpt":card}
def _is_local_q(q):
    ql=q.lower()
    if LOCAL_Q.search(ql): return True
    return bool(NEAREST_Q.search(ql) and any(k in ql for k in CATEGORIES) and not NO_FACILITY_Q.search(ql))
def _bleach_source():
    return {"title":"CDC/EPA emergency water disinfection (bleach)","book":"Quick reference","link":"/ask.html","page":None,"excerpt":BLEACH_CARD}
def _ask_local_context(question):
    if not _is_local_q(question): return None
    lat,lon=ASK_HOME
    ql=question.lower()
    profile="foot" if re.search(r"\b(walk|walking|on foot|hike|hiking)\b",ql) else "bike" if re.search(r"\b(bike|biking|bicycle|cycling)\b",ql) else "car"
    parts=[f"Ask local lookup starts in Salinas, CA ({lat:.4f}, {lon:.4f})."]
    dest=None
    try:
        if re.search(r"\bhospital",ql):
            hits=_find_places("hospital",lat,lon,limit=1)
            if hits: dest=hits[0]
        if dest:
            a,b=f"{lat},{lon}",f"{dest['lat']},{dest['lon']}"
            try:
                r=httpx.get(f"{GH}/route",timeout=20,params=[("point",a),("point",b),("profile",profile),("locale","en"),("instructions","true"),("points_encoded","false"),("calc_points","false")])
                d=r.json()
                if "paths" in d:
                    p=d["paths"][0]
                    miles=round(p["distance"]/1609.34,1); minutes=round(p["time"]/60000)
                    steps=[f"- {i['text']}"+(f" ({round(i['distance']/1609.34,2)} mi)" if i.get("distance") else "") for i in p["instructions"][:18]]
                    city=f" in {dest['city']}" if dest.get("city") else ""
                    parts.append(f"{profile} route from downtown Salinas to {dest['name']}{city} ({dest['miles']} mi straight-line; route about {miles} mi, {minutes} min):\n"+"\n".join(steps))
                else:
                    parts.append(f"Nearest hospital: {dest['name']} ({dest['miles']} miles). Routing service said: {d.get('message','no route')}.")
            except Exception:
                parts.append(f"Nearest hospital: {dest['name']} ({dest['miles']} miles). The routing service is not responding.")
        seen,lines=set(),[]
        for key in ("hospital","fire station","police","pharmacy","grocery"):
            for p in _find_places(key,lat,lon,limit=2):
                k=(p["name"],round(p["lat"],4),round(p["lon"],4))
                if k in seen: continue
                seen.add(k)
                loc=f", {p['city']}" if p.get("city") else ""
                lines.append(f"- {p['name']} ({p['kind']}{loc}), {p['miles']} miles")
        if lines: parts.append("Nearby emergency places from downtown Salinas:\n"+"\n".join(lines[:12]))
    except Exception as ex:
        parts.append(f"Local place lookup failed ({type(ex).__name__}). Try the Routes page.")
    if len(parts)<2: return None
    return {"title":"Local route and places (GraphHopper)","book":"Lantern routes","link":"/routes.html","page":None,"excerpt":"\n\n".join(parts)}
OLD_TQ=re.compile(r"tourniquet.{0,250}(total loss|loss of the (arm|leg|limb)|lose the|last resort|no other option)|(total loss|last resort|no other option).{0,250}tourniquet|pressure points?",re.I|re.S)
ES_WORDS={"como","cómo","que","qué","para","el","la","los","las","del","y","en","por","puedo","hay","agua","donde","dónde","cuando","cuándo","es","un","una","mi","se","sin","con","mi","tengo","debo","hacer","cuánto","cuanto"}
def _answer_lang_note(question):
    words=re.findall(r"[a-záéíóúñü]+",question.lower())
    es=bool(re.search(r"[¿¡ñ]",question)) or sum(w in ES_WORDS for w in words)>=3
    return "Responde en español." if es else "Answer in English."
def _leading_sources(question):
    lead=[]
    if BLEACH_Q.search(question) or WATER_Q.search(question): lead.append(_bleach_source())
    if BLEED_Q.search(question): lead.append(_card_source("Severe bleeding: pressure, packing, tourniquet (TC 4-02.1)",BLEED_CARD,36))
    if BURN_Q.search(question) and not re.search(r"(?i)\b(burn (ban|permit|pile|barrel)|calorie|burner|cd|dvd|heartburn|sunburn)\b",question):
        lead.append(_card_source("Burn first aid (TC 4-02.1 and Red Cross)",BURN_CARD,37))
    for rx,title,card,link in ((TSUNAMI_Q,'Tsunami: what to do (California Geological Survey)',TSUNAMI_CARD,'/california/tsunami-how-to-survive-cgs.pdf'),
                               (CO_Q,'Carbon monoxide: signs and what to do (Ready.gov, CDC)',CO_CARD,'/guides/power.html'),
                               (FOOD_Q,'Food safety after a power outage (Ready.gov, USDA)',FOOD_CARD,'/guides/power.html'),
                               (POISON_OAK_Q,'Poison oak (UC IPM Pest Notes)',POISON_OAK_CARD,'/california/poison-oak-uc-ipm.pdf'),
                               (BOWLINE_Q,'How to tie a bowline',BOWLINE_CARD,'/library/'),
                               (GAS_Q,'Storing gasoline and diesel',GAS_CARD,'/guides/power.html'),
                               (ALLERGY_Q,'Severe allergic reaction (anaphylaxis): epinephrine and 911 (NIAID / NIH)',ALLERGY_CARD,'/books/lantern-ref-anaphylaxis.pdf'),
                               (FOODKEEP_Q,'Shelf life of rice and dry staples (USDA FoodKeeper)',FOODKEEP_CARD,'/books/lantern-ref-dry-food-storage.pdf')):
        if rx.search(question): lead.append({'title':title,'book':'Quick reference','link':link,'page':None,'excerpt':card,**({'exclusive':True} if rx is BOWLINE_Q else {})})
    loc=_ask_local_context(question)
    if loc: lead.append(loc)
    return lead

# ---------------------------------------------------------------- /api/ask
def sse(obj): return f"data: {json.dumps(obj)}\n\n"

@app.post("/api/ask")
async def ask(question: str = Form(""), photo: UploadFile | None = File(None), engine: str = Form("")):
    question = question.strip()[:600]
    img = None
    if photo is not None and photo.filename:
        try:
            img = await asyncio.get_running_loop().run_in_executor(POOL, prepare_photo, await photo.read())
        except Exception:
            return JSONResponse({"error": "That photo couldn't be read. Try a JPEG or PNG."}, status_code=400)
    if not question and not img:
        return JSONResponse({"error": "Type a question or add a photo."}, status_code=400)
    if not question: question = "What is this, and what should I know about it?"

    async def run():
        t0 = time.time()
        kind = "ask"
        tid = _queue_join(kind)
        started = False
        try:
            while _lock.locked():
                yield sse({"type": "queue", "position": _queue_position(tid)}); await asyncio.sleep(2)
            async with _lock:
                _queue_start(tid, kind)
                started = True
                async with httpx.AsyncClient() as client:
                    terms, photo_note = None, ""
                    if img:
                        yield sse({"type": "status", "text": "Looking at your photo…"})
                        ident = await llm_complete(client, [
                            {"role": "system", "content": "You describe photos for an offline emergency library. Be literal and brief."},
                            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": img}},
                                {"type": "text", "text": "Line 1: the most specific common name of what is shown (plant, animal, object or condition), 1 to 4 words, e.g. 'California poppy', 'stinging nettle', 'car battery', 'second-degree burn'.\nLine 2: one short sentence of the visible details that matter for safety or condition.\nNo other text."}]}], 60)
                        lines = [l.strip(" .*-:") for l in ident.splitlines() if l.strip()]
                        name = re.sub(r"^(line 1|name)\s*:?\s*", "", lines[0], flags=re.I) if lines else "unknown"
                        details = re.sub(r"^(line 2)\s*:?\s*", "", lines[1], flags=re.I) if len(lines) > 1 else ""
                        terms = re.findall(r"[a-zA-Z][a-zA-Z\-]+", name.lower())[:5]
                        photo_note = f"The person attached a photo. An AI looked at it and thinks it shows: {name}. Visible details: {details} (This identification may be wrong.)\n\n"
                        yield sse({"type": "status", "text": f"Looks like: {name}. Searching the library…"})
                    else:
                        yield sse({"type": "status", "text": "Searching the library…"})
                    kw, sources, more = await asyncio.get_running_loop().run_in_executor(POOL, gather, question, terms)
                    lead = await asyncio.get_running_loop().run_in_executor(POOL, _leading_sources, question)
                    if lead:
                        if any(x.get("exclusive") for x in lead):
                            sources = []   # the card is the whole answer (e.g. knot steps); other pages confuse the model
                        if any(x["title"].startswith("Severe bleeding") for x in lead):
                            sources = [x for x in sources if not OLD_TQ.search(x.get("excerpt") or "")]   # outdated tourniquet advice
                        sources = lead + sources
                        for i, s in enumerate(sources, 1):
                            s["n"] = i
                    yield sse({"type": "sources", "sources": [{k: v for k, v in s.items() if k != "excerpt"} for s in sources],
                               "more": more})
                    yield sse({"type": "status", "text": "Writing an answer…"})
                    cfg = ask_config()
                    think = bool(cfg["medical_thinking"] and not img and (retrieve.is_medical(question) or BLEED_Q.search(question) or BURN_Q.search(question)))
                    if think:
                        sources = _trim_for_thinking(sources, int(cfg["thinking_excerpt_chars"]))
                        yield sse({"type": "status", "text": "Thinking carefully…", "thinking": True})
                    ctx = "\n\n".join(f"[{s['n']}] {s['title']}" + (" (QUICK REFERENCE)" if s.get("book") == "Quick reference" else "") + (f" (p. {s['page']})" if s.get("page") else "") + f":\n{s['excerpt']}"
                                      for s in sources) or "(no relevant excerpts found)"
                    content = f"{photo_note}Library excerpts:\n\n{ctx}\n\nQuestion: {question}\n\n{_answer_lang_note(question)}"
                    body = {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
                            "max_tokens": 800, "temperature": 0.2, "stream": True}
                    if think:
                        body.update({"max_tokens": int(cfg["thinking_budget_tokens"]) + int(cfg["answer_tokens"]) + 60,
                                     "chat_template_kwargs": {"enable_thinking": True},
                                     "thinking_budget_tokens": int(cfg["thinking_budget_tokens"])})
                    got_text, n_think = False, 0
                    engine_used = "gemma"
                    # Optional online mode: same sources and rules, only the writing step goes to Grok. Photos stay local.
                    if not img and online.wanted(engine, cfg) and await asyncio.get_running_loop().run_in_executor(POOL, online.reachable):
                        yield sse({"type": "status", "text": "Asking Grok (online)…"})
                        sent, reason = False, ""
                        try:
                            async for piece in online.stream_chat([{"role": "system", "content": online.online_system(SYSTEM)},
                                                                   {"role": "user", "content": content}], 1500, cfg):
                                if not sent:
                                    sent = True
                                    yield sse({"type": "engine", "engine": "grok", "label": "Grok (online)", "model": online.model(cfg)})
                                yield sse({"type": "token", "text": piece})
                            if not sent: reason = "empty answer"
                        except online.OnlineError as ex:
                            reason = str(ex) or "error"
                        if sent and not reason:
                            engine_used = "grok"
                        else:
                            print(f"ask: Grok fallback to local model: {reason}", flush=True)
                            if sent: yield sse({"type": "reset"})
                            yield sse({"type": "fallback", "reason": reason.split(":")[0][:40], "text": "Grok didn't answer, so the offline AI is writing it…"})
                    if engine_used == "gemma":
                        yield sse({"type": "engine", "engine": "gemma", "label": "Gemma (offline)"})
                        for attempt in (0, 1):
                            async with client.stream("POST", f"{LLM}/v1/chat/completions", json=body, timeout=900) as r:
                                async for line in r.aiter_lines():
                                    if not line.startswith("data: ") or line.strip() == "data: [DONE]": continue
                                    try: d = json.loads(line[6:])["choices"][0]["delta"]
                                    except Exception: continue
                                    if d.get("reasoning_content"):      # thinking is never shown to the user
                                        n_think += 1
                                        if n_think % 25 == 1: yield sse({"type": "thinking", "thinking": True})
                                    if d.get("content"):
                                        got_text = True; yield sse({"type": "token", "text": d["content"]})
                            if got_text or not think: break
                            # thinking used the whole budget without an answer: ask again with thinking off
                            body = {"messages": body["messages"], "max_tokens": 800, "temperature": 0.2, "stream": True}
                            yield sse({"type": "status", "text": "Writing an answer…"})
            secs = round(time.time() - t0)
            _queue_finish(kind, secs)
            yield sse({"type": "done", "seconds": secs, "engine": engine_used})
        except Exception as ex:
            yield sse({"type": "error", "text": f"Something went wrong: {type(ex).__name__}. Please try again."})
        finally:
            if started:
                if _job_kind == kind:
                    _queue_finish(kind, round(time.time() - t0))
            else:
                _queue_leave(tid)
    return StreamingResponse(run(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

# ---------------------------------------------------------------- /api/translate
LANGS = {
    "en": "English",
    "es": "Mexican Spanish (use everyday Mexican vocabulary, e.g. cloro for bleach, not lejía)",
    "zh-Hans": "Simplified Chinese",
    "zh-Hant": "Traditional Chinese",
    "tl": "Tagalog",
    "vi": "Vietnamese",
    "ko": "Korean",
    "ja": "Japanese",
    "ar": "Arabic",
    "hi": "Hindi",
    "pa": "Punjabi",
    "ru": "Russian",
    "uk": "Ukrainian",
    "pt": "Portuguese",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "fa": "Farsi",
    "hy": "Armenian",
    "th": "Thai",
}
RTL_LANGS = {"ar", "fa"}
TRANSLATE_MAX_TEXT = 1500
TRANSLATE_MAX_PHOTO = 8 * 1024 * 1024
TRANSLATE_MAX_AUDIO = 5 * 1024 * 1024
TRANSLATE_MAX_AUDIO_SECS = 30

def _lang_name(code, fallback="the source language"):
    if not code or code == "auto":
        return fallback
    return LANGS.get(code, code)

def _translate_system(target, source="auto"):
    tgt = _lang_name(target, target)
    src = "the language you detect" if source == "auto" else _lang_name(source, source)
    return (
        "You are an offline translator on Lantern.\n"
        f"Translate the user's text from {src} into {tgt}.\n"
        "Rules:\n"
        "- Output only the translation. No commentary, labels, quotes, preamble, or notes.\n"
        "- Preserve the meaning.\n"
        "- Copy numbers, doses, and units exactly. Do not convert or change any amount.\n"
        "- Keep the original line breaks and list structure.\n"
        "- If you must detect the source language, do it silently and still output only the translation."
    )

def _translate_photo_system(target, source="auto"):
    tgt = _lang_name(target, target)
    src = "whatever language it is in" if source == "auto" else _lang_name(source, source)
    return (
        "You are an offline translator on Lantern. You read text in photos.\n"
        f"The visible text is {src}. First transcribe every visible word in the image exactly, "
        "keeping line breaks. Copy numbers, doses, and units exactly. Do not translate in this step. "
        "If no text is visible, write (no text found).\n"
        f"Then translate that transcribed text into {tgt}. Copy numbers, doses, and units exactly. Keep line breaks.\n"
        "\n"
        "Output exactly this format and nothing else:\n"
        "ORIGINAL\n"
        "<transcribed text>\n"
        "\n"
        "TRANSLATION\n"
        "<translated text>"
    )

def _parse_photo_translation(text):
    """Split a photo-translate reply into original and translation."""
    raw = (text or "").strip()
    if not raw:
        return "", ""
    m = re.search(r"(?is)^\s*ORIGINAL\s*\n(.*)\n\s*TRANSLATION\s*\n(.*)\s*$", raw)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    # Tolerate missing labels or reversed order
    m = re.search(r"(?is)ORIGINAL\s*:?\s*\n(.*?)(?:\n\s*TRANSLATION\s*:?\s*\n(.*))?$", raw)
    if m and m.group(2):
        return m.group(1).strip(), m.group(2).strip()
    return raw, ""


def _translate_voice_system(target, source="auto"):
    tgt = _lang_name(target, target)
    src = "whatever language it is in" if source == "auto" else _lang_name(source, source)
    return (
        "You are an offline translator on Lantern. You transcribe speech.\n"
        f"The spoken audio is {src}. First transcribe every word exactly. "
        "Copy numbers, doses, and units exactly. Do not translate in this step. "
        "If no speech is audible, write (no speech found).\n"
        f"Then translate that transcription into {tgt}. Copy numbers, doses, and units exactly.\n"
        "\n"
        "Output exactly this format and nothing else:\n"
        "ORIGINAL\n"
        "<transcribed text>\n"
        "\n"
        "TRANSLATION\n"
        "<translated text>"
    )

def _bytes_from_audio_field(value):
    """Decode a JSON input_audio data/url field (raw base64 or data:audio/...;base64)."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        return raw or None
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not v:
        return None
    if v.startswith("data:") and "," in v:
        v = v.split(",", 1)[1]
    v = re.sub(r"\s+", "", v)
    try:
        raw = base64.b64decode(v, validate=False)
    except Exception:
        raise ValueError("That audio could not be decoded.")
    return raw or None

def _ffmpeg_to_wav(data: bytes) -> bytes:
    ff = shutil.which("ffmpeg")
    if not ff:
        raise ValueError("That audio needs to be a WAV file. Convert it on the Translate page, or upload a voice memo from there.")
    in_path = out_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
            f.write(data)
            in_path = f.name
        out_path = in_path + ".wav"
        proc = subprocess.run(
            [ff, "-y", "-i", in_path, "-ac", "1", "-ar", "16000", "-sample_fmt", "s16",
             "-t", str(TRANSLATE_MAX_AUDIO_SECS), out_path],
            capture_output=True, timeout=30,
        )
        if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) < 44:
            raise ValueError("That audio couldn't be read. Try a voice memo or a WAV file.")
        with open(out_path, "rb") as f:
            return f.read()
    finally:
        for pth in (in_path, out_path):
            if pth:
                try:
                    os.unlink(pth)
                except OSError:
                    pass

def _frames_to_s16_mono(frames: bytes, sampwidth: int, nchannels: int) -> list[int]:
    if sampwidth == 1:
        samples = [((b - 128) << 8) for b in frames]
    elif sampwidth == 2:
        n = len(frames) // 2
        samples = list(struct.unpack("<" + "h" * n, frames[:n * 2]))
    elif sampwidth == 3:
        samples = []
        for i in range(0, len(frames) - 2, 3):
            val = frames[i] | (frames[i + 1] << 8) | (frames[i + 2] << 16)
            if val & 0x800000:
                val -= 0x1000000
            samples.append(max(-32768, min(32767, val >> 8)))
    elif sampwidth == 4:
        n = len(frames) // 4
        raw = struct.unpack("<" + "i" * n, frames[:n * 4])
        samples = [max(-32768, min(32767, s >> 16)) for s in raw]
    else:
        raise ValueError("That WAV format isn't supported. Try recording again on the Translate page.")
    if nchannels <= 1:
        return samples
    mono = []
    step = nchannels
    for i in range(0, len(samples) - step + 1, step):
        mono.append(int(round(sum(samples[i:i + step]) / step)))
    return mono

def _pcm16_mono_wav(samples: list[int], rate: int = 16000) -> bytes:
    packed = struct.pack("<" + "h" * len(samples), *[max(-32768, min(32767, int(s))) for s in samples])
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(packed)
    return out.getvalue()

def _resample_linear(samples: list[int], src_rate: int, dst_rate: int = 16000) -> list[int]:
    if src_rate == dst_rate or not samples:
        return samples
    new_n = int(round(len(samples) * dst_rate / src_rate))
    if new_n < 1:
        raise ValueError("That recording is too short. Try again.")
    if new_n == 1:
        return [samples[0]]
    out = [0] * new_n
    last = len(samples) - 1
    for i in range(new_n):
        x = i * last / (new_n - 1)
        i0 = int(x)
        i1 = i0 + 1 if i0 < last else last
        frac = x - i0
        out[i] = int(round(samples[i0] * (1 - frac) + samples[i1] * frac))
    return out

def prepare_audio(data: bytes) -> str:
    """Return a data:audio/wav;base64 URI for 16 kHz mono 16-bit PCM WAV. Raises ValueError."""
    if not data:
        raise ValueError("That audio was empty.")
    if len(data) > TRANSLATE_MAX_AUDIO:
        raise ValueError("That recording is too large. Keep it under 5 MB or about 30 seconds.")
    wav = data
    if not (data.startswith(b"RIFF") and b"WAVE" in data[:16]):
        wav = _ffmpeg_to_wav(data)
    try:
        with wave.open(io.BytesIO(wav), "rb") as w:
            nch, sw, rate, nframes, comptype, _compname = w.getparams()
            frames = w.readframes(nframes)
    except Exception:
        raise ValueError("That audio couldn't be read. Try a WAV or a short voice memo.")
    if comptype not in ("NONE", "not compressed"):
        raise ValueError("That WAV format isn't supported. Try recording again on the Translate page.")
    if rate <= 0 or nframes <= 0:
        raise ValueError("That recording is too short. Try again.")
    duration = nframes / float(rate)
    if duration > TRANSLATE_MAX_AUDIO_SECS + 0.6:
        raise ValueError("That recording is too long. Keep it to about 30 seconds.")
    if duration < 0.15:
        raise ValueError("That recording is too short. Try again.")
    samples = _frames_to_s16_mono(frames, sw, nch)
    samples = _resample_linear(samples, rate, 16000)
    # after resample, trim to 30 s just in case
    max_n = 16000 * TRANSLATE_MAX_AUDIO_SECS
    if len(samples) > max_n:
        samples = samples[:max_n]
    if len(samples) < 16000 * 0.15:
        raise ValueError("That recording is too short. Try again.")
    out = _pcm16_mono_wav(samples, 16000)
    return "data:audio/wav;base64," + base64.b64encode(out).decode()

def _data_uri_from_field(value):
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    if v.startswith("data:image/") and "," in v:
        return v
    return None

async def _read_translate_request(request: Request):
    """Accept JSON {text, source, target, image?, input_audio?} or multipart (text, source, target, photo, audio)."""
    ctype = (request.headers.get("content-type") or "").lower()
    text, source, target, img_uri, raw_photo, raw_audio = "", "auto", "es", None, None, None
    if "application/json" in ctype:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        text = str(data.get("text") or "").strip()
        source = str(data.get("source") or "auto").strip() or "auto"
        target = str(data.get("target") or "es").strip() or "es"
        image_field = data.get("image") or data.get("image_url")
        if isinstance(image_field, dict):
            image_field = image_field.get("url")
        img_uri = _data_uri_from_field(image_field)
        audio_field = data.get("input_audio") or data.get("audio")
        if isinstance(audio_field, dict):
            raw_audio = _bytes_from_audio_field(audio_field.get("data") or audio_field.get("url"))
        elif audio_field:
            raw_audio = _bytes_from_audio_field(audio_field)
    else:
        form = await request.form()
        text = str(form.get("text") or "").strip()
        source = str(form.get("source") or "auto").strip() or "auto"
        target = str(form.get("target") or "es").strip() or "es"
        img_uri = _data_uri_from_field(str(form.get("image") or form.get("image_url") or "") or None)
        photo = form.get("photo")
        if photo is not None and getattr(photo, "filename", None):
            raw_photo = await photo.read()
        audio = form.get("audio") or form.get("input_audio")
        if audio is not None and getattr(audio, "filename", None):
            raw_audio = await audio.read()
        elif isinstance(audio, str) and audio.strip():
            raw_audio = _bytes_from_audio_field(audio)
    text = text[:TRANSLATE_MAX_TEXT]
    source_key = "auto" if source.lower() == "auto" else source
    if source_key != "auto" and source_key not in LANGS:
        raise ValueError(f"Unknown source language: {source}")
    if target not in LANGS:
        raise ValueError(f"Unknown target language: {target}")
    if source_key != "auto" and source_key == target and not raw_photo and not img_uri and not raw_audio:
        # Allow same-language (useful as a cleanup), but it's fine.
        pass
    return text, source_key, target, img_uri, raw_photo, raw_audio

@app.get("/api/online")
def online_status():
    """Is Grok online mode available? (Never returns the key.)"""
    return online.status(ask_config())

@app.get("/api/languages")
def languages():
    return {"languages": [{"code": c, "name": n, "rtl": c in RTL_LANGS} for c, n in LANGS.items()]}

@app.post("/api/translate")
async def translate(request: Request):
    try:
        text, source, target, img_uri, raw_photo, raw_audio = await _read_translate_request(request)
    except ValueError as ex:
        return JSONResponse({"error": str(ex)}, status_code=400)
    except Exception:
        return JSONResponse({"error": "That request couldn't be read."}, status_code=400)

    img = None
    audio = None
    if raw_photo is not None and raw_audio is not None:
        return JSONResponse({"error": "Send a photo or a voice memo, not both at once."}, status_code=400)
    if raw_photo is not None:
        if len(raw_photo) > TRANSLATE_MAX_PHOTO:
            return JSONResponse({"error": "That photo is too large. Try a smaller picture (under 8 MB)."}, status_code=413)
        try:
            img = await asyncio.get_running_loop().run_in_executor(POOL, prepare_photo, raw_photo, 1024)
        except Exception:
            return JSONResponse({"error": "That photo couldn't be read. Try a JPEG or PNG."}, status_code=400)
    elif img_uri:
        try:
            header, b64 = img_uri.split(",", 1)
            raw = base64.b64decode(b64, validate=False)
            if len(raw) > TRANSLATE_MAX_PHOTO:
                return JSONResponse({"error": "That photo is too large. Try a smaller picture (under 8 MB)."}, status_code=413)
            img = await asyncio.get_running_loop().run_in_executor(POOL, prepare_photo, raw, 1024)
        except Exception:
            return JSONResponse({"error": "That photo couldn't be read. Try a JPEG or PNG."}, status_code=400)
    if raw_audio is not None:
        if len(raw_audio) > TRANSLATE_MAX_AUDIO:
            return JSONResponse({"error": "That recording is too large. Keep it under 5 MB or about 30 seconds."}, status_code=413)
        try:
            audio = await asyncio.get_running_loop().run_in_executor(POOL, prepare_audio, raw_audio)
        except ValueError as ex:
            return JSONResponse({"error": str(ex)}, status_code=400)
        except Exception:
            return JSONResponse({"error": "That audio couldn't be read. Try a WAV or a short voice memo."}, status_code=400)

    if not text and not img and not audio:
        return JSONResponse({"error": "Type some text, add a photo, or add a voice memo."}, status_code=400)

    wants_json = "application/json" in (request.headers.get("accept") or "").lower() and "text/event-stream" not in (request.headers.get("accept") or "").lower()
    t_engine = request.query_params.get("engine", "")

    async def run():
        t0 = time.time()
        kind = "voice" if audio else ("translate-photo" if img else "translate")
        tid = _queue_join(kind)
        started = False
        full = ""
        try:
            while _lock.locked():
                yield {"type": "queue", "position": _queue_position(tid)}
                await asyncio.sleep(2)
            async with _lock:
                _queue_start(tid, kind)
                started = True
                async with httpx.AsyncClient() as client:
                    if audio:
                        yield {"type": "status", "text": "Listening, then translating. This usually takes about 15 seconds…"}
                        # llama.cpp accepts raw base64 or a data:audio/wav;base64 URI
                        audio_data = audio.split(",", 1)[1] if audio.startswith("data:") and "," in audio else audio
                        user_content = [{"type": "input_audio", "input_audio": {"data": audio_data, "format": "wav"}}]
                        hint = text.strip()
                        user_content.append({"type": "text", "text": hint if hint else "Transcribe this audio, then translate it."})
                        messages = [
                            {"role": "system", "content": _translate_voice_system(target, source)},
                            {"role": "user", "content": user_content},
                        ]
                        max_tokens = 1024
                    elif img:
                        yield {"type": "status", "text": "Reading the photo, then translating. This takes about a minute…"}
                        user_content = [{"type": "image_url", "image_url": {"url": img}}]
                        hint = text.strip()
                        user_content.append({"type": "text", "text": hint if hint else "Transcribe the visible text, then translate it."})
                        messages = [
                            {"role": "system", "content": _translate_photo_system(target, source)},
                            {"role": "user", "content": user_content},
                        ]
                        max_tokens = 1536
                    else:
                        yield {"type": "status", "text": "Working, about 1 minute…"}
                        messages = [
                            {"role": "system", "content": _translate_system(target, source)},
                            {"role": "user", "content": text},
                        ]
                        max_tokens = 1024
                    engine_used = "gemma"
                    if not img and not audio and online.wanted(t_engine, ask_config()) and await asyncio.get_running_loop().run_in_executor(POOL, online.reachable):
                        reason = ""
                        try:
                            async for piece in online.stream_chat(messages, 1500, ask_config()):
                                full += piece
                                yield {"type": "token", "text": piece}
                            if not full.strip(): reason = "empty answer"
                        except online.OnlineError as ex:
                            reason = str(ex) or "error"
                        if reason:
                            print(f"translate: Grok fallback to local model: {reason}", flush=True)
                            if full: yield {"type": "reset"}
                            full = ""
                            yield {"type": "fallback", "reason": reason.split(":")[0][:40], "text": "Grok didn't answer, so the offline AI is translating…"}
                        else:
                            engine_used = "grok"
                    if engine_used == "gemma":
                        body = {"messages": messages, "max_tokens": max_tokens, "temperature": 0.2, "stream": True}
                        async with client.stream("POST", f"{LLM}/v1/chat/completions", json=body, timeout=900) as r:
                            if r.status_code >= 400:
                                err = await r.aread()
                                try:
                                    msg = json.loads(err).get("error", {}).get("message") or err.decode()[:300]
                                except Exception:
                                    msg = (err or b"")[:300].decode("utf-8", "replace")
                                yield {"type": "error", "text": f"The translator could not run: {msg}"}
                                return
                            async for line in r.aiter_lines():
                                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                                    continue
                                try:
                                    delta = json.loads(line[6:])["choices"][0]["delta"].get("content")
                                except Exception:
                                    delta = None
                                if delta:
                                    full += delta
                                    yield {"type": "token", "text": delta}
            original, translation = ("", full.strip())
            if img or audio:
                original, translation = _parse_photo_translation(full)
                if not translation:
                    translation = full.strip()
            secs = round(time.time() - t0)
            _queue_finish(kind, secs)
            yield {
                "type": "done",
                "seconds": secs,
                "text": (translation or full).strip(),
                "original": original,
                "translation": (translation or full).strip(),
                "source": source,
                "target": target,
                "rtl": target in RTL_LANGS,
                "photo": bool(img),
                "voice": bool(audio),
                "engine": engine_used,
            }
        except Exception as ex:
            yield {"type": "error", "text": f"Something went wrong: {type(ex).__name__}. Please try again."}
        finally:
            if started:
                if _job_kind == kind:
                    _queue_finish(kind, round(time.time() - t0))
            else:
                _queue_leave(tid)

    if wants_json:
        tokens = []
        final = None
        err = None
        async for ev in run():
            if ev.get("type") == "token":
                tokens.append(ev.get("text") or "")
            elif ev.get("type") == "reset":
                tokens.clear()
            elif ev.get("type") == "done":
                final = ev
            elif ev.get("type") == "error":
                err = ev.get("text")
        if err and not final:
            return JSONResponse({"error": err}, status_code=502)
        final = final or {}
        return JSONResponse({
            "text": final.get("text") or "".join(tokens).strip(),
            "original": final.get("original") or "",
            "translation": final.get("translation") or final.get("text") or "".join(tokens).strip(),
            "seconds": final.get("seconds"),
            "source": source,
            "target": target,
            "rtl": target in RTL_LANGS,
            "photo": bool(img),
            "voice": bool(audio),
            "engine": final.get("engine"),
        })

    async def stream():
        async for ev in run():
            yield sse(ev)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ---------------------------------------------------------------- places + routes
CATEGORIES = {   # what people type -> kind values in places.db
    "hospital": ["hospital"], "hospitals": ["hospital"], "er": ["hospital"], "emergency room": ["hospital"],
    "clinic": ["clinic", "doctors"], "urgent care": ["clinic", "doctors"], "doctor": ["doctors", "clinic"],
    "pharmacy": ["pharmacy", "chemist"], "drugstore": ["pharmacy", "chemist"], "fire station": ["fire station"],
    "police": ["police"], "police station": ["police"], "gas": ["fuel"], "gas station": ["fuel"], "fuel": ["fuel"],
    "water": ["drinking water", "water point", "spring"], "drinking water": ["drinking water", "water point"],
    "campground": ["camp site", "caravan site"], "camping": ["camp site"], "grocery": ["supermarket", "convenience"],
    "supermarket": ["supermarket"], "store": ["supermarket", "convenience", "general"], "hardware": ["hardware", "doityourself"],
    "shelter": ["shelter"], "school": ["school"], "library": ["library"], "vet": ["veterinary"], "veterinarian": ["veterinary"],
    "post office": ["post office"], "toilet": ["toilets"], "toilets": ["toilets"], "bank": ["bank"], "airport": ["aerodrome"],
}

def _nearest_of(kinds, lat, lon, limit):
    db = sqlite3.connect(f"file:{PLACES_DB}?mode=ro", uri=True)
    rows = []
    for k in kinds:
        rows += db.execute("SELECT name, kind, city, lat, lon, rank_hint FROM places WHERE kind MATCH ? AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                           ('"' + k + '"', lat - 1.5, lat + 1.5, lon - 1.8, lon + 1.8)).fetchall()
    rows = [r for r in rows if r[1].split(" ", 1)[-1] in kinds]
    rows.sort(key=lambda r: math.hypot((r[3] - lat) * 111, (r[4] - lon) * 89))
    return rows

def _find_places(q, lat, lon, limit=8):
    if addrsearch.looks_like_address(q):          # '200 Lincoln Ave Salinas': street addresses come from routing/addresses.db
        try: found = addrsearch.find_addresses(q, lat, lon, limit)
        except Exception: found = []
        if found: return found
    ql0 = re.sub(r"^(nearest|closest|nearby)\s+", "", q.lower().strip())
    if ql0 in CATEGORIES:
        rows = _nearest_of(CATEGORIES[ql0], lat, lon, limit)
        if rows:
            out = []
            for name, kind, city, la, lo, _ in rows:
                if len(out) >= limit: break
                if any(o["name"] == name and math.hypot((o["lat"] - la) * 111, (o["lon"] - lo) * 89) < 0.5 for o in out): continue
                out.append({"name": name, "kind": kind.split(" ", 1)[-1], "city": city, "lat": la, "lon": lo,
                            "miles": round(math.hypot((la - lat) * 111, (lo - lon) * 89) / 1.609, 1)})
            return out
    words = [w for w in re.findall(r"[\w'\-]+", q) if w]
    if not words: return []
    db = sqlite3.connect(f"file:{PLACES_DB}?mode=ro", uri=True)
    rows = db.execute("SELECT name, kind, city, lat, lon, rank_hint FROM places WHERE places MATCH ? LIMIT 400",
                      (" ".join(f'"{w}"*' for w in words),)).fetchall()
    ql = q.lower().strip()
    def score(r):
        name = r[0].lower()
        s = 6 if name == ql else 3 if name.startswith(ql) else 0
        s += r[5] * 0.6 - len(name.split()) * 0.3
        km = math.hypot((r[3] - lat) * 111, (r[4] - lon) * 89)
        return s - math.log1p(km) * 1.3
    rows.sort(key=score, reverse=True)
    out = []
    for name, kind, city, la, lo, _ in rows:
        if len(out) >= limit: break
        if any(o["name"] == name and math.hypot((o["lat"] - la) * 111, (o["lon"] - lo) * 89) < 0.5 for o in out):
            continue   # same place mapped twice (point + building outline)
        km = math.hypot((la - lat) * 111, (lo - lon) * 89)
        out.append({"name": name, "kind": kind.split(" ", 1)[-1], "city": city, "lat": la, "lon": lo, "miles": round(km / 1.609, 1)})
    return out

@app.on_event("startup")
async def warm_up():
    def _w():
        try: retrieve.search("water first aid fire", k=3, use_llm=False)
        except Exception: pass
    asyncio.get_running_loop().run_in_executor(POOL, _w)

@app.get("/api/places")
def places(q: str = Query(..., min_length=2), lat: float = HOME[0], lon: float = HOME[1]):
    return _find_places(q, lat, lon)

@app.get("/api/route")
def route(a: str, b: str, profile: str = "car"):
    if profile not in ("car", "foot", "bike"): profile = "car"
    try:
        r = httpx.get(f"{GH}/route", timeout=60, params=[("point", a), ("point", b), ("profile", profile),
                      ("locale", "en"), ("instructions", "true"), ("points_encoded", "false"), ("calc_points", "true")])
        d = r.json()
        if "paths" not in d: return JSONResponse({"error": d.get("message", "No route found.")}, status_code=400)
        p = d["paths"][0]
        return {"miles": round(p["distance"] / 1609.34, 1), "minutes": round(p["time"] / 60000),
                "line": p["points"]["coordinates"], "bbox": p.get("bbox"),
                "steps": [{"text": i["text"], "miles": round(i["distance"] / 1609.34, 2), "street": i.get("street_name", "")}
                          for i in p["instructions"]]}
    except httpx.HTTPError:
        return JSONResponse({"error": "The routing service isn't responding. Try again in a minute."}, status_code=503)

@app.get("/api/mapstyle")
def mapstyle(theme: str = "light"):
    name = "kiwix-dark" if theme == "dark" else "kiwix-light"
    base = f"/library/content/{MAP_ZIM}/"
    s = httpx.get(f"{KIWIX_HOST}{base}assets/{name}", timeout=15).json()
    s["sources"]["openmaptiles"] = {"type": "vector", "tiles": [base + "tiles/{z}/{x}/{y}.pbf"], "minzoom": 0, "maxzoom": 14,
                                    "attribution": "© OpenMapTiles © OpenStreetMap contributors"}
    s["sources"]["ne2_shaded"]["tiles"] = [base + "natural_earth/ne2sr/{z}/{x}/{y}.webp"]
    s["sprite"] = base + "sprites/ofm_f384/ofm"
    s["glyphs"] = base + "fonts/{fontstack}/{range}.pbf"
    return s

# ---------------------------------------------------------------- status
@app.get("/api/status")
async def status(request: Request):
    ip = _ip(request)
    if ip.startswith("10.42.0.") and not _accepted(ip):
        ACCEPTED[ip] = time.time()
    async with httpx.AsyncClient(timeout=3) as c:
        async def ok(url):
            try: return (await c.get(url)).status_code == 200
            except Exception: return False
        lib, ai, rt = await asyncio.gather(ok(f"{KIWIX_HOST}/library/"), ok(f"{LLM}/health"), ok(f"{GH}/health"))
    snap = _queue_snapshot()
    return {"library": lib, "ai": ai, "routes": rt, "ai_queue": snap["waiting"], "ai_busy": snap["busy"]}

@app.get("/api/queue")
def queue_status():
    return _queue_snapshot()

# ---------------------------------------------------------------- captive portal "Continue" flow
# Phones keep probing for internet. Until a phone taps Continue, probes get a redirect (so the
# sign-in window shows Lantern). After Continue, probes get the OS's expected "success"
# reply, so iOS/Android mark the Wi-Fi as signed in and stay connected.
from fastapi import Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response


ACCEPT_HOURS = 24
PORTAL = "http://10.42.0.1/"

def _ip(request: Request) -> str:
    return request.headers.get("x-real-ip") or (request.client.host if request.client else "")

def _accepted(ip: str) -> bool:
    t = ACCEPTED.get(ip)
    return bool(t and time.time() - t < ACCEPT_HOURS * 3600)

@app.get("/captive/probe/{kind}")
def captive_probe(kind: str, request: Request):
    if not _accepted(_ip(request)):
        return RedirectResponse(PORTAL, status_code=302)
    if kind == "apple":
        return HTMLResponse("<HTML><HEAD><TITLE>Success</TITLE></HEAD><BODY>Success</BODY></HTML>")
    if kind == "android":
        return Response(status_code=204)
    if kind == "windows":
        return PlainTextResponse("Microsoft Connect Test")
    if kind == "ncsi":
        return PlainTextResponse("Microsoft NCSI")
    if kind == "firefox":
        return HTMLResponse('<meta http-equiv="refresh" content="0;url=https://support.mozilla.org/kb/captive-portal"/>')
    if kind == "firefox-txt":
        return PlainTextResponse("success\n")
    return Response(status_code=204)

@app.post("/api/captive/accept")
def captive_accept(request: Request):
    ACCEPTED[_ip(request)] = time.time()
    return {"accepted": True}

@app.get("/api/captive/status")
def captive_status(request: Request):
    ip = _ip(request)
    return {"accepted": _accepted(ip), "on_hotspot": ip.startswith("10.42.0.")}

chat.install(app, globals())
