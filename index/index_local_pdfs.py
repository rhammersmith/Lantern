#!/srv/prepper/venv/bin/python
"""Index standalone PDFs (not inside a ZIM) from local folders into pdf.db.
They are stored with zim=<folder key> and path=<filename>; the web server serves them at /<key>/<filename>.
Re-runnable: replaces this folder's entries."""
import os, re, sqlite3, subprocess
import sys
FOLDERS = {
    "california": "/srv/prepper/california",
    "technical": "/srv/prepper/technical",
    "books": "/srv/prepper/web/books",
}
ZIM = sys.argv[1] if len(sys.argv) > 1 else "california"
FOLDER = FOLDERS[ZIM]
# 2026-12-06 content: incremental mode. "index_local_pdfs.py books --only a.pdf b.pdf" re-indexes just those files
# and leaves the rest of the folder's entries alone (no OCR/pdftotext pass over the whole folder).
ONLY = set(sys.argv[sys.argv.index("--only") + 1:]) if "--only" in sys.argv else None
TITLES = {
 "earthquake-staying-safe-central-coast.pdf": "Staying Safe Where the Earth Shakes — Central Coast Edition (Earthquake Country Alliance)",
 "wildfire-ready-set-go-santa-cruz-2024.pdf": "Ready, Set, Go! Wildfire Action Plan (Santa Cruz County, 2024)",
 "tsunami-preparedness-handout-cgs.pdf": "California Tsunami Preparedness Handout (California Geological Survey)",
 "tsunami-how-to-survive-cgs.pdf": "How to Survive a Tsunami (California Geological Survey)",
 "poison-oak-uc-ipm.pdf": "Poison Oak — Pest Notes (UC IPM)",
 "vegetable-garden-basics-uc-8059.pdf": "Vegetable Garden Basics (University of California, ANR 8059)",
 "vegetable-gardening-uc-master-gardeners-2026.pdf": "Vegetable Gardening (UC Master Gardeners of Stanislaus County, 2026 — inland timing)",
 "coastal-planting-calendar-uc-2026.pdf": "Coastal Planting Calendar (UC Master Gardeners, Humboldt & Del Norte, 2026)",
 "poultry-backyard-biosecurity-cdfa.pdf": "Backyard Flock Biosecurity (California Dept. of Food and Agriculture)",
 "poultry-biosecurity-community-farms-uc-8280.pdf": "Biosecurity for Poultry at Community Farms (University of California, ANR 8280)",
 "poultry-backyard-flock-production-uc-2026.pdf": "Backyard Flock Production (UC Davis, 2026)",
 "reloading-hodgdon-manual-2024.pdf": "Hodgdon Reloading Manual 2024 (load data: Hodgdon, IMR, Winchester, Accurate, Ramshot powders)",
 "reloading-alliant-reloaders-guide-2023.pdf": "Alliant Powder Reloader's Guide 2023 (load data)",
 "reloading-vihtavuori-guide-2026.pdf": "Vihtavuori Reloading Guide 2026 (load data)",
 "lantern-owners-manual.pdf": "Lantern Owner's Manual (how to use, fix and look after this box)",
 "wireless-networking-developing-world-3rd-ed.pdf": "Wireless Networking in the Developing World, 3rd ed. (long-distance Wi-Fi links)",
 "en_wtnd_2025_": "Where There Is No Doctor (Hesperian, 2025)",
 "en_dent_2025_": "Where There Is No Dentist (Hesperian, 2025)",
 "es_wtnd_2017_": "Donde no hay doctor (Hesperian, 2017)",
 "en_wwhnd_2024_": "Where Women Have No Doctor (Hesperian, 2024)",
 "en_pcmh_2025_": "Promoting Community Mental Health (Hesperian, 2025)",
 "fao-the-rabbit-husbandry-health-production-1997.pdf": "The Rabbit: Husbandry, Health and Production (FAO, 1997)",
 "reloading-hodgdon-manual-2025.pdf": "Hodgdon 2025 Annual Manual (official load data: Hodgdon, IMR, Winchester, Accurate, Ramshot powders)",
 "reloading-sierra-65-creedmoor.pdf": "Sierra official load data — 6.5 Creedmoor (individual use; do not edit)",
 "reloading-sierra-223-remington-ar15.pdf": "Sierra official load data — 223 Remington (AR-15) (individual use; do not edit)",
 "reloading-hornady-basic-rifle-data.pdf": "Hornady official Basic Rifle Data (starter load data from hornady.com)",
 "reloading-hornady-basic-pistol-data.pdf": "Hornady official Basic Pistol Data (starter load data from hornady.com)",
 "ca-doj-assault-weapon-identification-guide.pdf": "California DOJ Assault Weapon Identification Guide (3rd ed., 2001 official PDF; later law may not be included)",
 "ca-doj-cfars-awr-process.pdf": "California DOJ CFARS assault-weapon registration process",
 "examplecounty-county-mjhmp-2022-volume-1.pdf": "Example County County Multi-Jurisdictional Hazard Mitigation Plan, Volume 1 (March 2022)",
 "examplecounty-county-mjhmp-2022-volume-2.pdf": "Example County County Multi-Jurisdictional Hazard Mitigation Plan, Volume 2 (March 2022)",
 "epa-emergency-disinfection-of-drinking-water-2017.pdf": "EPA Emergency Disinfection of Drinking Water (September 2017)",
 "cdc-make-water-safe-during-emergency.pdf": "CDC Make Water Safe During an Emergency (official one-page card)",
 "aces-anr-2457-dairy-goat-and-sheep-operations-southeast.pdf": "Dairy Goat and Sheep Operations in the Southeast (Alabama Extension, ANR-2457)",
 "fao-teca-dairy-goat-production-handbook-farmers.pdf": "A Dairy Goat Production Handbook for Farmers (FARM-Africa / FAO TECA)",
 "cisa-auxfog-2016.pdf": "Auxiliary Communications Field Operations Guide (CISA AUXFOG, June 2016)",
 "noaa-weather-radio-brochure-pa-94062-2025.pdf": "NOAA Weather Radio Brochure (NOAA/PA 94062, January 2025)",
 "sci-how-to-make-use-and-enjoy-solar-cookers-10th-ed.pdf": "How to Make, Use and Enjoy Solar Cookers (Solar Cookers International, 10th ed., 2004)",
 "fema-red-cross-repairing-your-flooded-home.pdf": "Repairing Your Flooded Home (FEMA / American Red Cross)",
 "doj-cops-burglary-of-single-family-houses.pdf": "Burglary of Single-Family Houses (U.S. DOJ COPS, Problem-Oriented Guides No. 18)",
 "niaid-food-allergy-guidelines-patient-summary-2011.pdf": "Food Allergy Guidelines, Summary for Patients: anaphylaxis and epinephrine (NIAID / NIH, 2011)",
 "lantern-ref-anaphylaxis.pdf": "Severe allergic reaction (anaphylaxis): epinephrine and calling 911 - quick reference (NIAID / NIH)",
 "lantern-ref-dry-food-storage.pdf": "How long does rice and dry food last in storage - quick reference (USDA FoodKeeper)",
}
import tempfile, glob
def title_for(name):
    if name in TITLES:
        return TITLES[name]
    for key, title in TITLES.items():
        if key.endswith("_") and name.startswith(key):
            return title
    return name.rsplit(".", 1)[0].replace("-", " ").title()
def ocr_pages(path):
    # Image-only PDFs: render each page at 200 dpi and read it with Tesseract.
    with tempfile.TemporaryDirectory(dir="/dev/shm") as d:
        subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", path, f"{d}/p"], check=True)
        out = []
        for img in sorted(glob.glob(f"{d}/p-*.png")):
            out.append(subprocess.run(["tesseract", img, "-", "-l", "eng", "--psm", "3"],
                                      capture_output=True).stdout.decode("utf-8", "ignore"))
        return out

db = sqlite3.connect("/srv/prepper/index/pdf.db")
if ONLY:
    old = [r[0] for r in db.execute("SELECT id FROM docs WHERE zim = ? AND path IN (%s)" % ",".join("?" * len(ONLY)), (ZIM, *ONLY))]
else:
    old = [r[0] for r in db.execute("SELECT id FROM docs WHERE zim = ?", (ZIM,))]
if old:
    q = ",".join(map(str, old))
    db.execute(f"DELETE FROM pages WHERE doc_id IN ({q})"); db.execute(f"DELETE FROM docs WHERE id IN ({q})")
n = pg = 0
for f in sorted(os.listdir(FOLDER)):
    if not f.lower().endswith(".pdf"): continue
    if ONLY and f not in ONLY: continue
    txt = subprocess.run(["pdftotext", "-q", os.path.join(FOLDER, f), "-"], capture_output=True).stdout.decode("utf-8", "ignore")
    pages = [re.sub(r"[ \t]+", " ", p).strip() for p in txt.split("\f")]
    if sum(len(p) for p in pages) < 200:
        pages = [re.sub(r"[ \t]+", " ", p).strip() for p in ocr_pages(os.path.join(FOLDER, f))]
        print(f"  OCR: {f} -> {sum(len(p) for p in pages)} chars")
    title = title_for(f)
    cur = db.execute("INSERT INTO docs(zim, path, title, n_pages, status) VALUES (?,?,?,?,?)", (ZIM, f, title, len(pages), "local"))
    db.executemany("INSERT INTO pages(title, body, doc_id, page) VALUES (?,?,?,?)",
                   [(title, b, cur.lastrowid, i + 1) for i, b in enumerate(pages) if len(b) > 40])
    n += 1; pg += sum(1 for b in pages if len(b) > 40)
db.commit(); print(f"indexed {n} local PDFs, {pg} text pages")
