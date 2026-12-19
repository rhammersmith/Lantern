"""Chat uploads, prompt, and send validation. The model server is not running."""
import asyncio
import io
import json
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ask"))
import chat  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("LANTERN_CHAT_DIR", str(tmp_path))
    app = FastAPI()
    g = {
        "LLM": "http://127.0.0.1:9",
        "POOL": ThreadPoolExecutor(2),
        "sse": lambda obj: f"data: {json.dumps(obj)}\n\n",
        "gather": lambda question, extra=None, k=3: ([], [], []),
        "_leading_sources": lambda question: [],
        "OLD_TQ": __import__("re").compile(r"(?!x)x"),
        "prepare_photo": lambda data, size=768: "data:image/jpeg;base64,xx",
        "_lock": asyncio.Lock(),
        "_queue_join": lambda kind: 1,
        "_queue_position": lambda tid: 1,
        "_queue_leave": lambda tid: None,
        "_queue_start": lambda tid, kind: None,
        "_queue_finish": lambda kind, seconds: None,
        "_job_kind": None,
    }

    def start(tid, kind):
        g["_job_kind"] = kind

    def finish(kind, seconds):
        if g.get("_job_kind") == kind:
            g["_job_kind"] = None

    g["_queue_start"] = start
    g["_queue_finish"] = finish
    chat.install(app, g)
    with TestClient(app) as c:
        yield c


def test_upload_text_pdf_docx_and_photo(client, tmp_path):
    r = client.post("/api/chat/upload", files={"file": ("notes.txt", b"Hello from a text file", "text/plain")})
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "text" and body["chars"] > 0
    saved = Path(tmp_path, body["id"], "notes.txt").read_bytes()
    assert saved == b"Hello from a text file"
    down = client.get(f"/api/chat/file/{body['id']}/notes.txt")
    assert down.status_code == 200
    assert down.headers["content-type"].startswith("application/octet-stream")
    assert down.content == b"Hello from a text file"

    pdf = b"%PDF-1.1\nBT (Hello from PDF) Tj ET\n"
    r = client.post("/api/chat/upload", files={"file": ("page.pdf", pdf, "application/pdf")})
    assert r.status_code == 200 and r.json()["kind"] == "pdf"
    assert "Hello from PDF" in Path(tmp_path, r.json()["id"], "text.txt").read_text(encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:t>Hello docx</w:t></w:p></w:document>")
    r = client.post("/api/chat/upload", files={"file": ("page.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    assert r.status_code == 200 and r.json()["kind"] == "document"
    assert "Hello docx" in Path(tmp_path, r.json()["id"], "text.txt").read_text(encoding="utf-8")

    r = client.post("/api/chat/upload", files={"file": ("shot.png", b"\x89PNG not really", "image/png")})
    assert r.status_code == 200 and r.json()["kind"] == "image"
    assert Path(tmp_path, r.json()["id"], "image.txt").read_text(encoding="utf-8").startswith("data:image/jpeg")


def test_upload_rejects_empty_oversize_and_path_traversal(client, tmp_path, monkeypatch):
    assert client.post("/api/chat/upload", files={"file": ("empty.txt", b"", "text/plain")}).status_code == 400
    monkeypatch.setattr(chat, "MAX_FILE", 8)
    r = client.post("/api/chat/upload", files={"file": ("big.txt", b"0123456789", "text/plain")})
    assert r.status_code == 413
    monkeypatch.setattr(chat, "MAX_FILE", 20 * 1024 * 1024)
    r = client.post("/api/chat/upload", files={"file": ("../../secret.txt", b"hidden", "text/plain")})
    assert r.status_code == 200
    assert r.json()["name"] == "secret.txt"
    assert Path(tmp_path, r.json()["id"], "secret.txt").is_file()
    assert ".." not in r.json()["id"]
    assert client.get("/api/chat/file/not-a-real-id/secret.txt").status_code == 404


def test_send_validates(client):
    assert client.post("/api/chat/send", json={"messages": []}).status_code == 400
    assert client.post("/api/chat/send", content=b"not-json", headers={"content-type": "application/json"}).status_code == 400
    r = client.post("/api/chat/send", json={"messages": [{"role": "user", "content": "Draw a water filter diagram"}]})
    assert r.status_code == 200
    assert "error" in r.text


def test_chat_page_and_home_link():
    html = (ROOT / "web" / "chat.html").read_text(encoding="utf-8")
    index = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    assert 'href="/chat.html"' in index
    assert "LanternDiagrams.parseFences" in html
    assert "shouldRenderDiagram" in html
    assert "Download SVG" in (ROOT / "web" / "diagrams.js").read_text(encoding="utf-8")
