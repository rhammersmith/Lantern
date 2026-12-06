#!/srv/prepper/venv/bin/python
"""Build a page-level SQLite FTS5 index of the PDFs inside Kiwix ZIMs.

Kiwix's own search does not look inside PDFs. This indexes their text so the
Ask service can find and cite them. Resumable: already-indexed PDFs are skipped.

Usage: build_pdf_index.py [--limit N] [--zims a.zim b.zim ...]
"""
import argparse, os, re, sqlite3, subprocess, sys, tempfile, time
from multiprocessing import Pool
from libzim.reader import Archive

ZIM_DIR = "/srv/prepper/zim"
DB = "/srv/prepper/index/pdf.db"
DEFAULT_ZIMS = ["armypubs_en_all_2024-12.zim", "irp.fas.org_en_military-medicine_2026-10.zim",
                "zimgit-post-disaster_en_2024-05.zim", "zimgit-medicine_en_2024-08.zim",
                "zimgit-water_en_2024-08.zim", "zimgit-food-preparation_en_2025-04.zim",
                "zimgit-knots_en_2024-08.zim", "usda-2015_en_2025-04.zim", "ready.gov_en_all_2026-10.zim"]
# Army clutter: blank forms and old administrative general orders (awards, unit citations).
SKIP = re.compile(r"/eforms/|NOCASE-AGO_|_AGO\d|/AGO|ALARACT", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(id INTEGER PRIMARY KEY, zim TEXT, path TEXT, title TEXT, n_pages INT, UNIQUE(zim, path));
CREATE TABLE IF NOT EXISTS skipped(zim TEXT, path TEXT, reason TEXT, UNIQUE(zim, path));
CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5(
    title, body, doc_id UNINDEXED, page UNINDEXED,
    tokenize = 'porter unicode61 remove_diacritics 2');
"""

def nice_title(path, meta_title, first_text, entry_title=""):
    t = (meta_title or "").strip()
    et = (entry_title or "").strip()
    if not t or len(t) < 4:
        t = et if et and "/" not in et and not et.lower().endswith(".pdf") else t
    tl = t.lower()
    if (len(t) < 4 or tl in {"untitled", "water"} or tl.startswith(("microsoft word", "http", "www."))
            or "\\" in t or tl.endswith((".doc", ".docx", ".pdf", ".indd", ".qxd"))):
        t = ""
    name = os.path.basename(path).rsplit(".", 1)[0]
    m = re.search(r"\b(FM|ATP|TC|TM|AR|ADP|ATTP|GTA|DA PAM|PAM)[ _-]?(\d[\w.\-x]*)", name.replace("x", "."), re.I)
    code = f"{m.group(1).upper()} {m.group(2).replace('_', '-').rstrip('-')}" if m else ""
    if not t:
        lines = [re.sub(r"\.{3,}.*", "", l).strip() for l in first_text.splitlines()]
        lines = [l for l in lines if len(l) > 8 and not l.lower().startswith("http")][:2]
        lib = {"zimgit-water": "Water library", "zimgit-medicine": "Medical library", "zimgit-post-disaster": "Post-disaster library",
               "zimgit-food": "Food library", "zimgit-knots": "Knots library", "usda": "USDA canning"}
        prefix = next((v for k, v in lib.items() if k in ZIM_CTX.get("zim", "")), "")
        t = (lines[0][:90] if lines else name)
        t = f"{prefix} – {t}" if prefix else t
    return f"{code} — {t}" if code and code.lower() not in t.lower() else t

EN = set("the and of to in is for that with are be this you your or as on it can from by not if".split())
def is_english(text):
    words = re.findall(r"[a-z]+", text.lower()[:20000])
    letters = [c for c in text[:20000] if c.isalpha()]
    if letters and sum(ord(c) > 127 for c in letters) / len(letters) > 0.15: return False
    return len(words) < 50 or sum(w in EN for w in words) / len(words) > 0.12

_archives = {}
ZIM_CTX = {}
def work(job):
    zim, idx = job
    ZIM_CTX["zim"] = zim
    a = _archives.get(zim) or _archives.setdefault(zim, Archive(os.path.join(ZIM_DIR, zim)))
    e = a.get_entry_by_id(idx)
    data = bytes(e.get_item().content)
    with tempfile.NamedTemporaryFile(suffix=".pdf", dir="/dev/shm") as f:
        f.write(data); f.flush()
        try:
            info = subprocess.run(["pdfinfo", f.name], capture_output=True, timeout=60).stdout.decode("utf-8", "ignore")
            txt = subprocess.run(["pdftotext", "-q", f.name, "-"], capture_output=True, timeout=600).stdout.decode("utf-8", "ignore")
        except subprocess.TimeoutExpired:
            return zim, e.path, None, None
    meta = re.search(r"^Title:\s*(.*)$", info, re.M)
    pages = [re.sub(r"[ \t]+", " ", p).strip() for p in txt.split("\f")]
    title = nice_title(e.path, meta.group(1) if meta else "", pages[0] if pages else "", e.title)
    return zim, e.path, title, pages

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--zims", nargs="*", default=DEFAULT_ZIMS); ap.add_argument("--workers", type=int, default=3)
    args = ap.parse_args()
    db = sqlite3.connect(DB); db.executescript(SCHEMA)
    done = {(r[0], r[1]) for r in db.execute("SELECT zim, path FROM docs UNION SELECT zim, path FROM skipped")}
    jobs = []
    for zim in args.zims:
        a = Archive(os.path.join(ZIM_DIR, zim))
        for i in range(a.all_entry_count):
            e = a.get_entry_by_id(i)
            if e.is_redirect or (zim, e.path) in done: continue
            if not e.get_item().mimetype.startswith("application/pdf"): continue
            if SKIP.search(e.path):
                db.execute("INSERT OR IGNORE INTO skipped VALUES(?,?,?)", (zim, e.path, "form/admin")); continue
            jobs.append((zim, i))
    db.commit()
    if args.limit: jobs = jobs[:args.limit]
    print(f"{len(jobs)} PDFs to index ({len(done)} already done)", flush=True)
    t0 = time.time(); n = pg = 0
    with Pool(args.workers) as pool:
        for zim, path, title, pages in pool.imap_unordered(work, jobs, chunksize=4):
            if pages is None:
                db.execute("INSERT OR IGNORE INTO skipped VALUES(?,?,?)", (zim, path, "timeout")); continue
            if not is_english(" ".join(pages[:5])):
                db.execute("INSERT OR IGNORE INTO skipped VALUES(?,?,?)", (zim, path, "non-English")); continue
            cur = db.execute("INSERT INTO docs(zim,path,title,n_pages) VALUES(?,?,?,?)", (zim, path, title, len(pages)))
            db.executemany("INSERT INTO pages(title,body,doc_id,page) VALUES(?,?,?,?)",
                           [(title, body, cur.lastrowid, p + 1) for p, body in enumerate(pages) if len(body) > 40])
            n += 1; pg += len(pages)
            if n % 50 == 0:
                db.commit(); el = time.time() - t0
                print(f"{n}/{len(jobs)} PDFs, {pg} pages, {el/60:.1f} min, ~{el/n*(len(jobs)-n)/60:.0f} min left", flush=True)
    db.commit()
    db.execute("INSERT INTO pages(pages) VALUES('optimize')"); db.commit()
    print(f"DONE: {n} PDFs, {pg} pages in {(time.time()-t0)/60:.1f} min; db {os.path.getsize(DB)/1e6:.0f} MB", flush=True)

if __name__ == "__main__":
    main()
