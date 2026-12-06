"""Preparedness Coach API for Lantern (FastAPI, localhost only; nginx proxies /api/prep/).

Reads:  GET /api/prep/catalog, /household, /inventory, /gaps?scenario=a,b[&days=N][&format=csv], /export
Writes: JSON bodies only (blocks cross-site form posts). Import and clear-all need {"confirm": true}.
"""
import re
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response

import gaps as G

app = FastAPI(title="Lantern Preparedness Coach", docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def json_only_writes(request: Request, call_next):
    if request.method in ("POST", "PUT", "DELETE"):
        if request.method != "DELETE" and not request.headers.get("content-type", "").startswith("application/json"):
            return JSONResponse({"error": "send JSON"}, status_code=415)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"error": "cross-site request refused"}, status_code=403)
    resp = await call_next(request)
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def body(request):
    try:
        d = await request.json()
    except ValueError:
        raise HTTPException(400, "bad JSON")
    if not isinstance(d, dict):
        raise HTTPException(400, "expected an object")
    return d


def bad(e):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/api/prep/catalog")
def get_catalog():
    c = G.catalog()
    return {"categories": c["categories"], "items": c["items"], "scenarios": G.scenarios()}


@app.get("/api/prep/household")
def get_household():
    con = G.connect()
    try:
        return G.get_household(con)
    finally:
        con.close()


@app.put("/api/prep/household")
async def put_household(request: Request):
    d = await body(request)
    con = G.connect()
    try:
        return G.save_household(con, d)
    finally:
        con.close()


@app.get("/api/prep/inventory")
def get_inventory():
    con = G.connect()
    try:
        return {"inventory": G.list_inventory(con), "expiring_days": G.EXPIRING_DAYS}
    finally:
        con.close()


@app.post("/api/prep/inventory")
async def post_inventory(request: Request):
    d = await body(request)
    con = G.connect()
    try:
        return {"id": G.add_row(con, d)}
    except ValueError as e:
        return bad(e)
    finally:
        con.close()


@app.put("/api/prep/inventory/{rid}")
async def put_inventory(rid: int, request: Request):
    d = await body(request)
    con = G.connect()
    try:
        if not G.update_row(con, rid, d):
            raise HTTPException(404, "not found")
        return {"id": rid}
    except ValueError as e:
        return bad(e)
    finally:
        con.close()


@app.delete("/api/prep/inventory/{rid}")
def del_inventory(rid: int):
    con = G.connect()
    try:
        if not G.delete_row(con, rid):
            raise HTTPException(404, "not found")
        return {"deleted": rid}
    finally:
        con.close()


@app.post("/api/prep/survey")
async def post_survey(request: Request):
    d = await body(request)
    con = G.connect()
    try:
        return {"id": G.survey(con, d)}
    except ValueError as e:
        return bad(e)
    finally:
        con.close()


@app.get("/api/prep/gaps")
def get_gaps(scenario: str = Query(""), days: int | None = Query(None, ge=1, le=90), format: str = Query("json")):
    ids = [s for s in re.split(r"[,\s]+", scenario) if s]
    con = G.connect()
    try:
        if not ids:
            ids = G.get_household(con)["scenarios"]
        if not ids:
            return JSONResponse({"error": "choose at least one scenario", "scenarios": [s["id"] for s in G.scenarios()]}, status_code=400)
        res = G.gaps(con, ids, days)
    finally:
        con.close()
    if format == "csv":
        return Response(G.gaps_csv(res), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="preparedness-gaps.csv"'})
    return res


@app.get("/api/prep/export")
def get_export():
    con = G.connect()
    try:
        return JSONResponse(G.export(con), headers={"Content-Disposition": 'attachment; filename="preparedness-inventory.json"'})
    finally:
        con.close()


@app.post("/api/prep/import")
async def post_import(request: Request):
    d = await body(request)
    if d.get("confirm") is not True:
        return bad("add \"confirm\": true to import")
    con = G.connect()
    try:
        return {"imported": G.import_data(con, d.get("data"), bool(d.get("replace")))}
    except ValueError as e:
        return bad(e)
    finally:
        con.close()


@app.post("/api/prep/clear")
async def post_clear(request: Request):
    d = await body(request)
    if d.get("confirm") is not True:
        return bad("add \"confirm\": true to clear everything")
    con = G.connect()
    try:
        G.clear_all(con)
        return {"cleared": True}
    finally:
        con.close()
