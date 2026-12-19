"""Lantern Chat: a back-and-forth conversation with the local model, plus file and photo uploads.

Shares Ask's AI lock, so Chat, Ask and Translate take turns. The conversation lives in the browser.
Uploaded files stay under LANTERN_CHAT_DIR (default /tmp/lantern-chat) for KEEP_DAYS.
"""
import asyncio, json, logging, os, re, secrets, shutil, tempfile, time, zipfile, zlib
from pathlib import Path

import httpx
from fastapi import File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

log = logging.getLogger("lantern.chat")

KEEP_DAYS = 7
MAX_FILE = 20 * 1024 * 1024
MAX_TOTAL = 2 * 1024 ** 3
FILE_CHARS = 6000
PROMPT_CHARS = 9500
ANSWER_TOKENS = 900

TEXT_EXT = set(""".txt .md .markdown .py .ps1 .bat .cmd .js .mjs .ts .tsx .jsx .json .csv .tsv .yaml .yml .toml .ini .cfg
.conf .html .htm .css .xml .svg .sql .c .h .cpp .hpp .cc .go .rs .java .kt .rb .php .pl .lua .r .swift .ino .tex .log
.gitignore .properties .sh""".split())
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".gif", ".bmp"}

CHAT_SYSTEM = """You are the offline chat assistant on Lantern, an emergency knowledge box with no internet. You run on this box.
Be friendly, clear and to the point. Use short paragraphs and lists. You help with writing, explaining, planning, brainstorming, and code.
Code and files: put code in a fenced code block with the language (```python). When the person will want to save it, put the file name on its own line just before the block, like: File: checklist.txt
Keep scripts complete, with short comments. Say how to run them.
You have no internet and your knowledge has a cutoff date, so say when you are not sure, and do not make up facts, names, numbers, links or library functions.
Never invent medicine doses, ammunition or powder loads, or mushroom and wild-plant identifications. For medical, food-safety and safety questions, give general guidance and suggest the Ask page, which answers from the library with sources.
When a photo is attached, describe only what you can see. When library excerpts are provided, prefer them and cite them like [1]. When files are attached, their contents are shown to you; refer to them by name.
When a diagram would help, draw it. Use a fenced mermaid block for flowcharts, decision trees, checklists, and timelines.
For a simple technical sketch such as a wiring layout, filter layers, or a schematic, use a compact self-contained fenced svg block with an explicit viewBox and high-contrast readable labels."""


def chat_root():
    raw = os.environ.get("LANTERN_CHAT_DIR")
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "lantern-chat"


def _now():
    return time.time()


def _safe_name(name):
    name = Path(str(name or "file").replace("\\", "/")).name
    name = re.sub(r"[^\w.\- ()+,]", "_", name).strip(" .") or "file"
    return name[:120]


def _cleanup():
    root = chat_root()
    if not root.exists():
        return
    dirs = sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime)
    cutoff = _now() - KEEP_DAYS * 86400
    total = 0
    sizes = {}
    for d in dirs:
        sizes[d] = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        total += sizes[d]
    for d in dirs:
        if d.stat().st_mtime < cutoff or total > MAX_TOTAL:
            total -= sizes[d]
            shutil.rmtree(d, ignore_errors=True)


def _meta(fid):
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", fid or ""):
        return None
    try:
        return json.loads((chat_root() / fid / "meta.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def _pdf_text(path):
    """Best-effort text from a PDF without an external pdftotext program."""
    data = path.read_bytes()[:8_000_000]
    blobs = [data]
    for raw in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", data, flags=re.S):
        try:
            blobs.append(zlib.decompress(raw))
        except Exception:
            continue
    texts = []
    for blob in blobs:
        for m in re.finditer(rb"\((?:\\.|[^\\)]){1,500}\)", blob):
            s = m.group(0)[1:-1]
            s = (s.replace(b"\\n", b"\n").replace(b"\\r", b"\r").replace(b"\\t", b"\t")
                   .replace(b"\\(", b"(").replace(b"\\)", b")").replace(b"\\\\", b"\\"))
            try:
                t = s.decode("utf-8")
            except UnicodeDecodeError:
                t = s.decode("latin-1", "replace")
            t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", t).strip()
            if t:
                texts.append(t)
    return "\n".join(texts)


def _extract_text(path, ext):
    """Best-effort plain text from an uploaded file. Returns (text, kind)."""
    if ext == ".pdf":
        try:
            return _pdf_text(path), "pdf"
        except Exception:
            return "", "pdf"
    if ext in (".docx", ".odt"):
        try:
            with zipfile.ZipFile(path) as z:
                xml = z.read("word/document.xml" if ext == ".docx" else "content.xml").decode("utf-8", "replace")
            xml = re.sub(r"</w:p>|</text:p>", "\n", xml)
            return re.sub(r"<[^>]+>", "", xml), "document"
        except Exception:
            return "", "document"
    raw = path.read_bytes()[:400_000]
    if ext in TEXT_EXT or (b"\x00" not in raw[:4096] and raw):
        try:
            return raw.decode("utf-8"), "text"
        except UnicodeDecodeError:
            try:
                return raw.decode("latin-1"), "text"
            except Exception:
                pass
    return "", "other"


def build_messages(history, use_lib_sources):
    """history: [{role, content, files:[ids]}]. Returns (messages, n_dropped)."""
    root = chat_root()
    turns = []
    last_user = max((i for i, m in enumerate(history) if m.get("role") == "user"), default=-1)
    for i, m in enumerate(history):
        role = "assistant" if m.get("role") == "assistant" else "user"
        text = str(m.get("content") or "")[:12000]
        parts, images = [], []
        for fid in (m.get("files") or [])[:6]:
            meta = _meta(fid)
            if not meta:
                parts.append("(An attached file is no longer on this box.)")
                continue
            d = root / fid
            if meta["kind"] == "image":
                if i == last_user and (d / "image.txt").is_file():
                    images.append((d / "image.txt").read_text(encoding="utf-8"))
                    parts.append(f"(Photo attached: {meta['name']}.)")
                else:
                    parts.append(f"(Earlier photo: {meta['name']}.)")
            elif (d / "text.txt").is_file():
                body = (d / "text.txt").read_text(encoding="utf-8")
                limit = FILE_CHARS if i == last_user else 1200
                cut = len(body) > limit
                parts.append(f"Attached file {meta['name']}" + (f" (first {limit} of {len(body)} characters)" if cut else "")
                             + ":\n```\n" + body[:limit] + "\n```")
            else:
                parts.append(f"(Attached file {meta['name']}: {meta['size'] // 1024} KB. It isn't text Lantern can read.)")
        content = "\n\n".join(parts + ([text] if text else []))
        if i == last_user and use_lib_sources:
            ctx = "\n\n".join(f"[{s['n']}] {s['title']}:\n{s['excerpt']}" for s in use_lib_sources)
            content = f"Library excerpts:\n\n{ctx}\n\n{content}"
        turns.append({"role": role, "content": content, "images": images if i == last_user else []})
    kept, used, dropped = [], len(CHAT_SYSTEM), 0
    for t in reversed(turns):
        size = len(t["content"]) + 1500 * len(t["images"])
        if kept and used + size > PROMPT_CHARS:
            dropped = len(turns) - len(kept)
            break
        if not kept and size > PROMPT_CHARS:
            t = dict(t, content=t["content"][: PROMPT_CHARS - len(CHAT_SYSTEM) - 200] + "\n…(cut to fit)")
            size = len(t["content"])
        kept.append(t)
        used += size
    kept.reverse()
    while kept and kept[0]["role"] == "assistant":
        kept.pop(0)
        dropped += 1
    merged = []
    for t in kept:
        if merged and merged[-1]["role"] == t["role"]:
            merged[-1] = dict(merged[-1], content=(merged[-1]["content"] + "\n\n" + t["content"]).strip(),
                              images=merged[-1]["images"] + t["images"])
        else:
            merged.append(t)
    msgs = [{"role": "system", "content": CHAT_SYSTEM}]
    for t in merged:
        if t["images"]:
            msgs.append({"role": "user", "content": [{"type": "image_url", "image_url": {"url": u}} for u in t["images"]]
                         + [{"type": "text", "text": t["content"] or "What is in this photo?"}]})
        else:
            msgs.append({"role": t["role"], "content": t["content"]})
    return msgs, dropped


def install(app, g):
    """Add /api/chat routes. g is the Ask module's globals (shared lock, queue, and library helpers)."""
    POOL = g["POOL"]
    sse = g["sse"]
    gather = g["gather"]
    prepare_photo = g["prepare_photo"]
    _cleanup()

    @app.post("/api/chat/upload")
    async def chat_upload(file: UploadFile = File(...)):
        root = chat_root()
        root.mkdir(parents=True, exist_ok=True)
        await asyncio.get_running_loop().run_in_executor(POOL, _cleanup)
        name = _safe_name(file.filename)
        data = await file.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            return JSONResponse({"error": f"{name} is over {MAX_FILE // 1024 // 1024} MB."}, status_code=413)
        if not data:
            return JSONResponse({"error": f"{name} is empty."}, status_code=400)
        fid = secrets.token_urlsafe(12)
        d = root / fid
        d.mkdir(parents=True)
        path = d / name
        path.write_bytes(data)
        ext = Path(name.lower()).suffix
        if name.lower() in ("dockerfile", "makefile"):
            ext = "." + name.lower()
        meta = {"id": fid, "name": name, "size": len(data), "time": int(_now()), "kind": "other", "chars": 0}
        if ext in IMG_EXT or (file.content_type or "").startswith("image/"):
            try:
                uri = await asyncio.get_running_loop().run_in_executor(POOL, prepare_photo, data)
                (d / "image.txt").write_text(uri, encoding="utf-8")
                meta["kind"] = "image"
            except Exception:
                meta["kind"] = "other"
        else:
            text, kind = await asyncio.get_running_loop().run_in_executor(POOL, _extract_text, path, ext)
            text = text.replace("\r\n", "\n").strip()
            if text:
                (d / "text.txt").write_text(text, encoding="utf-8")
                meta["kind"], meta["chars"] = kind, len(text)
            else:
                meta["kind"] = kind
        (d / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return meta

    @app.get("/api/chat/file/{fid}/{name}")
    def chat_file(fid: str, name: str):
        m = _meta(fid)
        if not m or _safe_name(name) != m["name"]:
            return JSONResponse({"error": "That file is no longer on this box (files are kept for 7 days)."}, status_code=404)
        path = chat_root() / fid / m["name"]
        if not path.is_file():
            return JSONResponse({"error": "That file is no longer on this box."}, status_code=404)
        return FileResponse(path, filename=m["name"], media_type="application/octet-stream",
                            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @app.post("/api/chat/send")
    async def chat_send(request: Request):
        try:
            data = await request.json()
        except Exception:
            return JSONResponse({"error": "Bad request."}, status_code=400)
        history = [m for m in (data.get("messages") or []) if isinstance(m, dict)][-40:]
        if not history or history[-1].get("role") != "user":
            return JSONResponse({"error": "Type a message first."}, status_code=400)
        use_lib = bool(data.get("library"))
        question = str(history[-1].get("content") or "").strip()[:600]

        async def run():
            t0 = _now()
            kind = "chat"
            tid = g["_queue_join"](kind)
            started = False
            try:
                while g["_lock"].locked():
                    yield sse({"type": "queue", "position": g["_queue_position"](tid)})
                    await asyncio.sleep(2)
                async with g["_lock"]:
                    g["_queue_start"](tid, kind)
                    started = True
                    sources = []
                    loop = asyncio.get_running_loop()
                    if use_lib and len(question) >= 3:
                        yield sse({"type": "status", "text": "Searching the library…"})
                        try:
                            _kw, sources, _more = await loop.run_in_executor(POOL, gather, question, None, 3)
                            sources = sources[:3]
                            lead = await loop.run_in_executor(POOL, g["_leading_sources"], question)
                            if lead:
                                if any(x.get("exclusive") for x in lead):
                                    sources = []
                                if any(x["title"].startswith("Severe bleeding") for x in lead):
                                    sources = [x for x in sources if not g["OLD_TQ"].search(x.get("excerpt") or "")]
                                sources = (lead + sources)[:4]
                            for i, s in enumerate(sources, 1):
                                s["n"] = i
                                s["excerpt"] = (s.get("excerpt") or "")[:900]
                        except Exception:
                            log.exception("chat library search")
                            sources = []
                        yield sse({"type": "sources", "sources": [{k: v for k, v in s.items() if k != "excerpt"} for s in sources]})
                    msgs, dropped = build_messages(history, sources)
                    if dropped:
                        yield sse({"type": "trimmed", "dropped": dropped})
                    yield sse({"type": "status", "text": "Writing…"})
                    yield sse({"type": "engine", "backend": "Gemma (offline)"})
                    body = {"messages": msgs, "max_tokens": ANSWER_TOKENS, "temperature": 0.4, "stream": True}
                    async with httpx.AsyncClient() as client:
                        async with client.stream("POST", f"{g['LLM']}/v1/chat/completions", json=body, timeout=900) as r:
                            if r.status_code != 200:
                                err = (await r.aread()).decode("utf-8", "replace")[:200]
                                raise RuntimeError(f"model returned {r.status_code}: {err}")
                            async for line in r.aiter_lines():
                                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                                    continue
                                try:
                                    d = json.loads(line[6:])["choices"][0]
                                except Exception:
                                    continue
                                piece = (d.get("delta") or {}).get("content")
                                if piece:
                                    yield sse({"type": "token", "text": piece})
                                if d.get("finish_reason") == "length":
                                    yield sse({"type": "cut"})
                secs = round(_now() - t0)
                g["_queue_finish"](kind, secs)
                yield sse({"type": "done", "seconds": secs})
            except Exception as ex:
                log.warning("chat: %s", ex)
                yield sse({"type": "error", "text": "Something went wrong. Please try again."})
            finally:
                if started:
                    if g.get("_job_kind") == kind:
                        g["_queue_finish"](kind, round(_now() - t0))
                else:
                    g["_queue_leave"](tid)

        return StreamingResponse(run(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
