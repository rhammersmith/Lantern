#!/srv/prepper/venv/bin/python
"""Hand-checked titles for PDFs whose embedded titles are junk, Army title cleanup,
then a one-pass FTS rebuild and VACUUM. Safe to re-run."""
import re, sqlite3
db = sqlite3.connect("/srv/prepper/index/pdf.db")
MANUAL = {
 1745: "USMC Winter Survival Course Handbook (Mountain Warfare Training Center)",
 1746: "Army Survival Manual (FM 21-76)", 1750: "Surviving the Unexpected Emergency",
 1754: "FM 3-05.70 — Survival (2002)", 1759: "Practical Emergency Preparedness",
 1762: "GSA Child Care Emergency Preparedness Toolbox (2014)",
 1782: "How to Start a Vegetable Garden (Old Farmer's Almanac)",
 1784: "Backyard Composting Basics (El Dorado Master Gardeners)", 1791: "Wild Food Foraging Guide",
 1800: "Northern Forest Foraging Guide", 1806: "The Complete Guide to Home Composting",
 1807: "Open-Pollinated Seed and Garden Guide", 1808: "The Complete Guide to Vermicomposting",
 1810: "Whitetail Deer Hunting Basics", 1821: "Trapping History and Basics",
 1833: "Fallout Shelter Guide (Office of Civil Defense MP-15)",
 1834: "Nuclear War Survival Skills (Cresson Kearny)",
 1838: "Nuclear Winter: The Anthropology of Human Survival (1985)",
 1840: "Protection in the Nuclear Age (FEMA H-20, 1985)",
 1841: "Foxfire 5 — Making Black Powder", 1842: "Brewers' Guardian, December 1995 (poor scan)",
 1845: "Australian Traditional Bush Crafts", 1846: "The Foxfire Book (Volume 1)",
 1847: "Foxfire 3", 1848: "Foxfire 2",
 1856: "Personal Wilderness Medical Kit (Wilderness EMS Institute)", 1857: "Tongue Diagnosis Chart",
 1858: "Basic Knots", 1859: "Emergency War Surgery (Third US Revision, 2004)",
 1860: "Where There Is No Dentist", 1862: "USMC Wilderness Medicine Course (2002)",
 1863: "A Book for Midwives: Care for Pregnancy, Birth and Women's Health",
 1864: "FM 4-25.11 — First Aid (2002)", 1868: "Finding Water in Dry Regions",
 1869: "Water — A Vital Necessity", 1870: "Philmont Country Cookbook (Scouts)",
 1871: "Agrodok 12 — Preservation of Fish and Meat", 1872: "Drying Fruits and Vegetables",
 1873: "Small-Scale Drying Technologies", 1874: "The Solar Dehydrator (ECHO)",
 1875: "Canning Foods: Fruits, Vegetables, Pickles, Jellies (UGA PB724)",
 1877: "USDA Home Canning Guide 6 — Fermented Foods and Pickled Vegetables",
 1879: "Water Distillation", 1882: "USGS Water-Supply Paper (1920s)",
 1883: "Dutch Oven and Camping Recipes", 1886: "Dutch Oven Cooking", 1888: "Pioneering Knots (Scout Merit Badge Booklet)",
 1890: "Fishing Knots You Need to Know", 1893: "Tying Farm Knots",
 1894: "USDA Home Canning Guide 1 — Principles of Home Canning",
 1895: "Knots, Hitches, Splices and Rope Work", 1896: "Knots for Mountaineering, Camping, Climbing and Rescue",
 1898: "FM 5-125 Ch. 2 — Knots, Splices, Attachments and Ladders", 1899: "Dutch Oven Recipes",
 1900: "Famous Recipes from Old Virginia",
 1903: "USDA Home Canning Guide 2 — Fruit and Fruit Products",
 1904: "USDA Home Canning Guide 3 — Tomatoes and Tomato Products",
 1905: "USDA Home Canning Guide 4 — Vegetables and Vegetable Products",
 1906: "USDA Home Canning Guide 5 — Poultry, Red Meats and Seafoods",
 1908: "USDA Home Canning Guide 7 — Jams and Jellies",
 1909: "USDA Complete Guide to Home Canning (2015) — Introduction",
}
LIB = {"zimgit-water": "Water library", "zimgit-medicine": "Medical library", "zimgit-post-disaster": "Post-disaster library",
       "zimgit-food": "Food library", "zimgit-knots": "Knots library", "usda": "USDA"}
n = 0
for d, t in MANUAL.items():
    row = db.execute("SELECT zim FROM docs WHERE id = ?", (d,)).fetchone()
    if row: db.execute("UPDATE docs SET title = ? WHERE id = ?", (t, d)); n += 1
# Army titles: drop "(this item is published…)", "{ NTRP … }", "(mcrp …)", "(this publication is available …)".
for d, t in db.execute("SELECT id, title FROM docs WHERE zim LIKE 'armypubs%'").fetchall():
    c = re.sub(r"\s*\{[^}]*\}", "", t)
    c = re.sub(r"\s*\((this|mcrp|ntrp|afpam|afttp|marine|navy|\*)[^)]*\)", "", c, flags=re.I)
    c = re.sub(r"\s{2,}", " ", c).strip()
    if c != t: db.execute("UPDATE docs SET title = ? WHERE id = ?", (c, d)); n += 1
db.commit(); print(f"updated {n} titles")
db.execute("DROP TABLE IF EXISTS pages_new")
db.execute("""CREATE VIRTUAL TABLE pages_new USING fts5(title, body, doc_id UNINDEXED, page UNINDEXED,
              tokenize = 'porter unicode61 remove_diacritics 2')""")
db.execute("""INSERT INTO pages_new(title, body, doc_id, page)
              SELECT d.title, p.body, p.doc_id, p.page FROM pages p JOIN docs d ON d.id = p.doc_id""")
db.execute("DROP TABLE pages"); db.execute("ALTER TABLE pages_new RENAME TO pages")
db.execute("INSERT INTO pages(pages) VALUES('optimize')"); db.commit()
db.execute("VACUUM"); print("rebuilt and compacted")
