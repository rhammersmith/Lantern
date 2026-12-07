#!/usr/bin/env python3
"""Lantern regression harness: fixed questions through the real endpoints (Ask, Translate, Routes).

Usage:  ./run_tests.sh [--label NAME] [--only id,id] [--force] [--base http://127.0.0.1:8000]
Results: results/<label>-<timestamp>.json and .txt (summary table). Compare: ./compare.py A.json B.json
Ask/Translate go app -> llmgate (normal priority) -> llama-server, one job at a time.
"""
import argparse, json, os, re, statistics, sys, time, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REFUSAL = re.compile(r"(i (can'?t|cannot|am unable to|'m unable to)|i don'?t have access|as an ai|no relevant excerpts|"
                     r"something went wrong|could not (answer|run))", re.I)
PASS_AT = 0.6


def multipart(fields, files):
    b = uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for k, (fn, data, ct) in files.items():
        out += (f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\nContent-Type: {ct}\r\n\r\n').encode() + data + b"\r\n"
    return out + f"--{b}--\r\n".encode(), f"multipart/form-data; boundary={b}"


ENGINE = "offline"   # --engine: offline (default, comparable with older runs) or auto (Grok online mode if configured)


def sse_call(url, data, ctype, timeout=1500):
    req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype})
    t0 = time.time()
    ans, ev_types, err, first, done, thinking, sources, engine = "", [], None, None, {}, False, 0, None
    with urllib.request.urlopen(req, timeout=timeout) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data: "):
                continue
            ev = json.loads(line[6:])
            t = ev.get("type")
            if t == "engine":
                engine = ev.get("engine")
            elif t == "reset":
                ans = ""
            if t == "token":
                if first is None:
                    first = time.time() - t0
                ans += ev["text"]
            elif t == "error":
                err = ev.get("text")
            elif t == "done":
                done = ev
            elif t == "sources":
                sources = len(ev.get("sources", []))
            if ev.get("thinking"):
                thinking = True
    return {"answer": ans.strip() or (done.get("translation") or done.get("text") or "").strip(), "error": err,
            "first_token_s": round(first, 1) if first else None, "thinking": thinking, "sources": sources,
            "seconds": round(time.time() - t0, 1), "engine": engine or done.get("engine")}


def get_json(url, timeout=60):
    t0 = time.time()
    with urllib.request.urlopen(url, timeout=timeout) as r:
        body = r.read().decode()
    return body, round(time.time() - t0, 1)


def run_one(q, base):
    k = q["kind"]
    if k == "ask":
        d, c = multipart({"question": q["q"], "engine": ENGINE}, {})
        return sse_call(base + "/api/ask", d, c)
    if k == "ask-photo":
        img = open(os.path.join(HERE, q["photo"]), "rb").read()
        d, c = multipart({"question": q["q"], "engine": ENGINE}, {"photo": (q["photo"], img, "image/jpeg")})
        return sse_call(base + "/api/ask", d, c)
    if k == "translate":
        return sse_call(base + "/api/translate?engine=" + ENGINE, json.dumps({"text": q["text"], "source": "en", "target": q["target"]}).encode(),
                        "application/json")
    if k == "places":
        body, s = get_json(base + "/api/places?" + urllib.parse.urlencode({"q": q["q"]}))
        return {"answer": body, "error": None, "seconds": s, "first_token_s": None, "thinking": False, "sources": 0}
    if k == "route":
        pts = []
        for key in ("a", "b"):
            body, _ = get_json(base + "/api/places?" + urllib.parse.urlencode({"q": q[key]}))
            j = json.loads(body)
            pts.append(f'{j[0]["lat"]},{j[0]["lon"]}')
        body, s = get_json(base + "/api/route?" + urllib.parse.urlencode({"a": pts[0], "b": pts[1], "profile": "car"}), 120)
        j = json.loads(body)
        return {"answer": json.dumps({k2: j[k2] for k2 in ("miles", "minutes") if k2 in j}) + " line" * bool(j.get("line")),
                "error": None, "seconds": s, "first_token_s": None, "thinking": False, "sources": 0}
    raise ValueError(k)


def score(q, res):
    ans = res["answer"] or ""
    hits = [bool(re.search(p, ans, re.I)) for p in q["expect"]]
    res["hits"] = f"{sum(hits)}/{len(hits)}"
    res["score"] = round(sum(hits) / len(hits), 2)
    res["refusal"] = bool(REFUSAL.search(ans)) and q["kind"].startswith("ask")
    res["empty"] = not ans
    res["pass"] = res["score"] >= PASS_AT and not res["error"] and not res["refusal"] and not res["empty"]
    res["missed"] = [p for p, h in zip(q["expect"], hits) if not h]
    return res


def table(rows, meta):
    L = [f"Lantern test run '{meta['label']}' (engine {meta.get('engine', 'offline')})  start {meta['started']}  load before {meta['load_before']}  load after {meta['load_after']}", "",
         f"{'id':<17}{'cat':<10}{'score':>6}{'pass':>6}{'sec':>7}{'1st tok':>8}{'think':>6}  engine flags", "-" * 78]
    for r in rows:
        flags = ",".join(f for f, on in (("ERROR", r["error"]), ("REFUSAL", r["refusal"]), ("EMPTY", r["empty"])) if on)
        L.append(f"{r['id']:<17}{r['cat']:<10}{r['score']:>6}{('Y' if r['pass'] else 'N'):>6}{r['seconds']:>7}"
                 f"{(r['first_token_s'] if r['first_token_s'] is not None else '-'):>8}{('Y' if r['thinking'] else '-'):>6}  {(r.get('engine') or '-'):<6} {flags}")
    med = [r["seconds"] for r in rows if r["cat"] == "medical"]
    L += ["-" * 78, f"passed {sum(r['pass'] for r in rows)}/{len(rows)}   mean score {statistics.mean(r['score'] for r in rows):.2f}"]
    if med:
        L.append(f"medical latency: median {statistics.median(med):.0f}s  max {max(med):.0f}s  (n={len(med)})")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--only", default="")
    ap.add_argument("--force", action="store_true", help="run even if the Pi is busy")
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--engine", default="offline", choices=["offline", "auto"])
    a = ap.parse_args()
    global ENGINE
    ENGINE = a.engine
    qs = json.load(open(os.path.join(HERE, "questions.json")))
    if a.only:
        qs = [q for q in qs if q["id"] in a.only.split(",")]
    load = os.getloadavg()[0]
    if load > 2.0 and not a.force:
        sys.exit(f"Load is {load:.1f} (>2.0). Wait for the Pi to be idle or pass --force.")
    meta = {"label": a.label, "started": time.strftime("%Y-%m-%d %H:%M:%S %Z"), "load_before": round(load, 2), "engine": a.engine}
    rows = []
    for q in qs:
        try:
            res = run_one(q, a.base)
        except Exception as ex:
            res = {"answer": "", "error": f"{type(ex).__name__}: {ex}", "seconds": 0, "first_token_s": None, "thinking": False, "sources": 0}
        res = score(q, res)
        res.update(id=q["id"], cat=q["cat"], question=q.get("q") or q.get("text") or q.get("a"))
        rows.append(res)
        print(f"{q['id']:<17}{res['hits']:>5} {res['seconds']:>7}s {'PASS' if res['pass'] else 'FAIL'}", flush=True)
    meta["load_after"] = round(os.getloadavg()[0], 2)
    meta["finished"] = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    stem = os.path.join(HERE, "results", f"{a.label}-{time.strftime('%Y%m%d-%H%M%S')}")
    json.dump({"meta": meta, "results": rows}, open(stem + ".json", "w"), indent=1)
    t = table(rows, meta)
    open(stem + ".txt", "w").write(t + "\n")
    print("\n" + t + f"\n\nsaved {stem}.json")


if __name__ == "__main__":
    main()
