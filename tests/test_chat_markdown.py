"""Chat renders assistant Markdown as escaped HTML, including diagram fences."""
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHAT = ROOT / "web" / "chat.html"
DIAGRAMS = ROOT / "web" / "diagrams.js"


def _extract_renderer():
    html = CHAT.read_text(encoding="utf-8")
    esc = html[html.index("const esc = "): html.index("const fmtSize")]
    ext = html[html.index("const EXT = "): html.index("let chat = load()")]
    render = html[html.index("let blockId = 0;"): html.index("function download(")]
    diagrams = DIAGRAMS.read_text(encoding="utf-8")
    return (
        "const window = global;\n"
        "global.matchMedia = () => ({matches:false, addEventListener(){}});\n"
        "global.document = {addEventListener(){}, createElement(){return {style:{}, setAttribute(){}, append(){}, appendChild(){}};}, body:{appendChild(){}}};\n"
        + diagrams
        + "\n"
        + esc
        + "\n"
        + ext
        + "\n"
        + render
    )


def _render(md, streaming=False):
    script = _extract_renderer() + "\nprocess.stdout.write(JSON.stringify(render(process.argv[1], process.argv[2]==='1')));\n"
    proc = subprocess.run(["node", "-e", script, md, "1" if streaming else "0"], capture_output=True, text=True)
    if proc.returncode:
        raise AssertionError(proc.stderr or proc.stdout)
    return json.loads(proc.stdout)


def test_chat_markdown_formats_bold_lists_and_rules():
    html = _render(
        "Here are three essentials:\n"
        "• **Bandage (various sizes)**: cover wounds\n"
        "---\n"
        "Use `checklist.txt`."
    )
    assert "<b>Bandage (various sizes)</b>" in html
    assert "**Bandage" not in html
    assert "<hr>" in html
    assert "<code>checklist.txt</code>" in html
    assert "<ul>" in html


def test_chat_markdown_escapes_html_and_script():
    html = _render('Hello <script>alert(1)</script> and <img src=x onerror=alert(1)> **safe**')
    assert "<script>" not in html
    assert "<img" not in html
    assert "&lt;script&gt;" in html
    assert "<b>safe</b>" in html


def test_closed_mermaid_and_svg_become_diagrams():
    html = _render("See:\n```mermaid\nflowchart LR\nA-->B\n```\n```svg\n<svg viewBox='0 0 1 1'></svg>\n```\n")
    assert 'data-kind="mermaid"' in html
    assert 'data-kind="svg"' in html
    assert "flowchart LR" in html


def test_streaming_open_mermaid_stays_a_code_block():
    html = _render("```mermaid\nflowchart LR\nA-->", streaming=True)
    assert 'data-kind="mermaid"' not in html
    assert "writing" in html
    assert "flowchart LR" in html


def test_invalid_looking_closed_block_still_gets_a_diagram_slot():
    html = _render("```mermaid\nnot a diagram\n```\n")
    assert 'data-kind="mermaid"' in html
