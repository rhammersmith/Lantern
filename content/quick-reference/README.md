# Quick-reference documents for Ask

Two short documents written for gaps the test harness found (`tests/`): severe allergic reactions and
the shelf life of rice and other dry staples. Both quote or paraphrase US government sources and
keep the source URL and retrieval date on the page.

| File | What it covers | Source | License |
|---|---|---|---|
| `lantern-ref-anaphylaxis.pdf` (from `.html`) | Anaphylaxis signs, call 911, epinephrine auto-injector in the thigh, antihistamines are secondary, no dose invented | NIAID (NIH), *Guidelines for the Diagnosis and Management of Food Allergy in the United States: Summary for Patients, Families, and Caregivers*, NIH Pub. 11-7699, May 2011, <https://www.niaid.nih.gov/sites/default/files/faguidelinespatient.pdf>; NIAID *Anaphylaxis* page (archived 2015-05-04) | US Government work (NIH), public domain |
| `lantern-ref-dry-food-storage.pdf` (from `.html`) | White and brown rice, cooked rice, other dry staples | USDA FSIS FoodKeeper data v128 (modified 2018-09-06), <https://www.fsis.usda.gov/shared/data/EN/foodkeeper.json>, dataset <https://catalog.data.gov/dataset/fsis-foodkeeper-data> | US Government work (USDA), public domain |

Retrieved 2026-12-06. Rules for these pages: no dose that the source does not give, a clear "call 911" line,
and quotation marks only around the source's own words. No MedlinePlus A.D.A.M. text or other copyrighted material.

## How Ask finds them

1. **Index.** The PDFs go in `/srv/prepper/web/books` and are added to the PDF index with
   `index/index_local_pdfs.py books --only lantern-ref-anaphylaxis.pdf lantern-ref-dry-food-storage.pdf niaid-food-allergy-guidelines-patient-summary-2011.pdf`
   (`--only` re-indexes just those files). They then show up in ordinary Ask searches in the `books` library.
2. **Quick reference cards.** `ask/app.py` has `ALLERGY_Q` / `ALLERGY_CARD` and `FOODKEEP_Q` / `FOODKEEP_CARD`.
   When a question matches, the card leads the sources, like the bleeding, burn and water cards. The cards link to the PDFs.

The compiled PDFs are not stored in this repository (`*.pdf` is gitignored). To rebuild the two quick-reference PDFs:
`soffice --headless --convert-to pdf lantern-ref-anaphylaxis.html lantern-ref-dry-food-storage.html`.
Copy them, plus the full NIAID patient-summary PDF from the URL above (saved as `niaid-food-allergy-guidelines-patient-summary-2011.pdf`), into `/srv/prepper/web/books` and re-index as above.
