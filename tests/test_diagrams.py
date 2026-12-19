"""Offline diagram rendering: SVG sanitizer, fence handling, and no CDN URLs."""
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(__file__).resolve().parent / "diagram_harness.html"
CHROME = os.environ.get("CHROME", "google-chrome")

CDN_MARKERS = (
    "cdn.jsdelivr.net",
    "unpkg.com",
    "cdnjs.cloudflare.com",
    "ajax.googleapis.com",
)


def _chrome_dump():
    cmd = [
        CHROME,
        "--headless=new",
        "--disable-gpu",
        "--no-sandbox",
        "--allow-file-access-from-files",
        "--virtual-time-budget=25000",
        "--dump-dom",
        HARNESS.as_uri(),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    except subprocess.TimeoutExpired as ex:
        out = ex.stdout.decode() if isinstance(ex.stdout, bytes) else (ex.stdout or "")
        if '<pre id="out">' in out and "running" not in out[out.find('<pre id="out">'): out.find("</pre>")]:
            return out
        raise AssertionError((ex.stderr or out or "chrome timed out")[:2000])
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout or f"chrome exited {proc.returncode}")
    return proc.stdout


def _results():
    html = _chrome_dump()
    start = html.find('<pre id="out">')
    end = html.find("</pre>", start)
    if start < 0 or end < 0:
        raise AssertionError("diagram harness produced no results: " + html[-800:])
    raw = html[start + len('<pre id="out">'):end]
    raw = raw.replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    if not raw.strip() or raw.strip() == "running":
        raise AssertionError("diagram harness did not finish: " + raw[:500])
    return json.loads(raw)


def test_diagram_harness_sanitizes_and_renders():
    data = _results()
    failed = data.get("failed") or []
    assert data.get("ok"), json.dumps(failed, indent=2)


def test_pages_load_local_mermaid_only():
    pages = [
        ROOT / "web" / "chat.html",
        ROOT / "web" / "ask.html",
        ROOT / "web" / "diagrams.js",
        ROOT / "web" / "index.html",
    ]
    for path in pages:
        text = path.read_text(encoding="utf-8")
        for marker in CDN_MARKERS:
            assert marker not in text, f"{path.name} contains {marker}"
    chat = (ROOT / "web" / "chat.html").read_text(encoding="utf-8")
    ask = (ROOT / "web" / "ask.html").read_text(encoding="utf-8")
    assert 'src="/vendor/mermaid.min.js"' in chat
    assert 'src="/diagrams.js"' in chat
    assert 'src="/vendor/mermaid.min.js"' in ask
    assert (ROOT / "web" / "vendor" / "mermaid.min.js").is_file()
    mermaid = (ROOT / "web" / "vendor" / "mermaid.min.js").read_text(encoding="utf-8", errors="replace")
    for marker in CDN_MARKERS:
        assert marker not in mermaid
    license_text = (ROOT / "web" / "vendor" / "MERMAID-LICENSE.txt").read_text(encoding="utf-8")
    assert "MIT License" in license_text


def test_chat_prompt_mentions_diagrams():
    import sys
    sys.path.insert(0, str(ROOT / "ask"))
    import chat
    assert "fenced mermaid block" in chat.CHAT_SYSTEM
    assert "fenced svg block" in chat.CHAT_SYSTEM
    assert "viewBox" in chat.CHAT_SYSTEM
