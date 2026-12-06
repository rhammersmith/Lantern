#!/srv/prepper/venv/bin/python
"""Stream California rows out of the USDOT National Address Database text file (CC0 / public domain).
Usage: 7z e -so NAD_TXT.zip TXT/NAD_r24.txt | grep -a -e '^OID_' -e ',CA,' | nad_extract.py OUT.tsv
Keeps only the columns the address index needs."""
import csv, sys
KEEP = ["AddNo_Full", "StNam_Full", "Post_City", "Inc_Muni", "County", "Zip_Code", "Longitude", "Latitude", "Addr_Type", "Unit", "NAD_Source"]
rd = csv.reader(sys.stdin)
hdr = [h.lstrip("\ufeff") for h in next(rd)]; ix = {h: i for i, h in enumerate(hdr)}; st = ix["State"]
cols = [ix[k] for k in KEEP]
n = tot = 0
with open(sys.argv[1], "w", newline="") as out:
    w = csv.writer(out, delimiter="\t", lineterminator="\n")
    w.writerow(KEEP)
    for r in rd:
        tot += 1
        if len(r) <= st or r[st] != "CA": continue
        try:
            if not (r[ix["AddNo_Full"]].strip() and r[ix["StNam_Full"]].strip()): continue
            w.writerow([r[c].replace("\t", " ") for c in cols]); n += 1
        except Exception: continue
print(f"CA rows kept {n} of {tot} prefiltered", file=sys.stderr)
