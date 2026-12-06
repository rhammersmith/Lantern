#!/srv/prepper/venv/bin/python
"""Give Army PDFs in the PDF index proper titles from the ZIM's Details.aspx pages."""
import html, posixpath, re, sqlite3, string
from libzim.reader import Archive
from lxml import html as LH

ZIM = "armypubs_en_all_2024-12.zim"
a = Archive(f"/srv/prepper/zim/{ZIM}")
db = sqlite3.connect("/srv/prepper/index/pdf.db")
cols = [r[1] for r in db.execute("PRAGMA table_info(docs)")]
if "status" not in cols: db.execute("ALTER TABLE docs ADD COLUMN status TEXT")
want = {p: i for i, p in db.execute("SELECT id, path FROM docs WHERE zim = ?", (ZIM,))}

def nice(s):
    s = string.capwords(s.lower())
    return re.sub(r"\b(And|Of|The|For|In|On|To|A|An|With|Or)\b", lambda m: m.group(0).lower(), s).replace(" :", ":")

found = {}
for i in range(a.all_entry_count):
    e = a.get_entry_by_id(i)
    if e.is_redirect or "Details.aspx" not in e.path: continue
    doc = LH.fromstring(bytes(e.get_item().content))
    f = {}
    for tr in doc.iter("tr"):
        c = [" ".join(x.text_content().split()) for x in tr]
        if len(c) >= 2: f[c[0]] = c[1]
    num, title = f.get("Pub/Form Number", ""), f.get("Pub/Form Title", "")
    if not title: continue
    year = f.get("Pub/Form Date", "")[-4:]
    label = f"{num} — {nice(title)}" + (f" ({year})" if year.isdigit() else "")
    base = posixpath.dirname(e.path)
    for el in doc.iter("a"):
        href = html.unescape(el.get("href") or "").split("#")[0]
        if ".pdf" not in href.lower(): continue
        t = posixpath.normpath(posixpath.join(base, href)).replace("%20", " ")
        if t in want: found[t] = (label, f.get("Pub/Form Status", ""))

for path, (label, status) in found.items():
    db.execute("UPDATE docs SET title = ?, status = ? WHERE id = ?", (label, status, want[path]))
# Rebuild the FTS table in one pass so every page carries its document's (new) title.
db.execute("DROP TABLE IF EXISTS pages_new")
db.execute("""CREATE VIRTUAL TABLE pages_new USING fts5(title, body, doc_id UNINDEXED, page UNINDEXED,
              tokenize = 'porter unicode61 remove_diacritics 2')""")
db.execute("""INSERT INTO pages_new(title, body, doc_id, page)
              SELECT d.title, p.body, p.doc_id, p.page FROM pages p JOIN docs d ON d.id = p.doc_id""")
db.execute("DROP TABLE pages"); db.execute("ALTER TABLE pages_new RENAME TO pages")
db.execute("INSERT INTO pages(pages) VALUES('optimize')")
db.commit()
print(f"retitled {len(found)} of {len(want)} Army PDFs")
for r in db.execute("SELECT status, COUNT(*) FROM docs WHERE zim = ? GROUP BY status", (ZIM,)): print(" ", r)
