#!/usr/bin/env python3
"""Compare two result files: python3 compare.py baseline.json other.json"""
import json, sys, statistics
A, B = (json.load(open(p)) for p in sys.argv[1:3])
ra = {r["id"]: r for r in A["results"]}; rb = {r["id"]: r for r in B["results"]}
print(f"{'id':<17}{'cat':<10}{'scoreA':>7}{'scoreB':>7}{'secA':>7}{'secB':>7}  note")
for i, a in ra.items():
    b = rb.get(i)
    if not b: continue
    note = "REGRESSION" if b["score"] < a["score"] or (a["pass"] and not b["pass"]) else ("better" if b["score"] > a["score"] else "")
    print(f"{i:<17}{a['cat']:<10}{a['score']:>7}{b['score']:>7}{a['seconds']:>7}{b['seconds']:>7}  {note}")
for name, f in (("all", lambda r: True), ("medical", lambda r: r["cat"] == "medical"), ("non-medical", lambda r: r["cat"] != "medical")):
    xs = [(ra[i], rb[i]) for i in ra if i in rb and f(ra[i])]
    if xs:
        print(f"{name}: mean score {statistics.mean(a['score'] for a,_ in xs):.2f} -> {statistics.mean(b['score'] for _,b in xs):.2f}; "
              f"median sec {statistics.median(a['seconds'] for a,_ in xs):.0f} -> {statistics.median(b['seconds'] for _,b in xs):.0f}; "
              f"max sec {max(a['seconds'] for a,_ in xs):.0f} -> {max(b['seconds'] for _,b in xs):.0f}")
