# Lantern tests

Unit tests (no live box required):

    python3 -m pytest -q tests/test_diagrams.py tests/test_chat.py tests/test_chat_markdown.py

`test_diagrams.py` uses headless Chrome to check SVG sanitizing, Mermaid/SVG fences, and diagram rendering.

# Lantern test harness

A fixed set of 24 questions (`questions.json`) run against the real endpoints on the box:
Ask (medical, water, food, shelter, box, other, one photo question), Translate (EN to ES) and Routes
(address search and a route). Ask and Translate go through llmgate at normal priority, one job at a time.

    ./run_tests.sh --label baseline          # refuses to run if the 1-minute load is above 2 (use --force to override)
    ./run_tests.sh --only med-bleed,box-wifi --label quick
    python3 compare.py results/baseline-*.json results/thinking-*.json

Each question lists regexes for the key facts it should contain. A run scores the share of hits, flags
errors, refusals and empty answers, records latency and whether thinking was used, and saves
`results/<label>-<timestamp>.json` plus a `.txt` summary table.

## Medical thinking experiment (2026-12-06, Pi 5, Gemma 4 E4B, 4096 context)

Per-request thinking (`chat_template_kwargs.enable_thinking` plus `thinking_budget_tokens`) works with the
server's global `--reasoning off`. It was tried for medical questions (budget 450 tokens, excerpts trimmed to 4800 chars):

| | baseline | thinking |
|---|---|---|
| medical mean score | 0.82 | 0.71 |
| medical latency median / max | 86 s / 157 s | 111 s / 156 s |

It was slower and no better (fever and snake-bite answers got worse), so it ships **off**.
Switch it with `"medical_thinking": true` in `ask/ask_config.json` (read on every request, no restart).
