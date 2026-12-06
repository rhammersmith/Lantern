"""Lantern admin bot, stage 5: saved fixes ("save this fix as a helper").

A saved fix is data, not code: an ordered list of tool calls that already exist in the bot
(helpers, recipes, service, run ...) with their exact arguments, plus checks to run afterwards.
It is built from what was actually done and worked in a conversation, and the person approves
it on a Confirm card before it is saved. Replaying it goes through the same risk rules as
every other tool: if any step is risky, the whole fix needs a Confirm card.

Store: /srv/prepper/agent/learned.json (backed up on every change).
"""
import json
import re
import shutil
import threading
import time
from pathlib import Path

import os
STORE = Path(os.environ.get("PREPPER_LEARNED_FILE", "/srv/prepper/agent/learned.json"))
BACKUPS = Path("/srv/prepper/agent/backups")
LOCK = threading.Lock()
NOT_STEPS = {"save_fix", "run_fix", "forget_fix", "list_fixes", "find_helper", "list_runbooks"}
MAX_STEPS = 8


def _load():
    try:
        return json.loads(STORE.read_text())
    except Exception:
        return {}


def _save(data):
    if STORE.exists():
        BACKUPS.mkdir(parents=True, exist_ok=True)
        shutil.copy2(STORE, BACKUPS / (time.strftime("%Y%m%d-%H%M%S") + "__srv__prepper__agent__learned.json"))
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(STORE)


def slug(title):
    s = re.sub(r"[^a-z0-9]+", "_", (title or "").lower()).strip("_")
    return s[:40] or "fix"


def all_fixes():
    return _load()


def get(name):
    return _load().get(name)


def catalog():
    """name -> (description, keywords) for helper search."""
    return {k: (f"Saved fix: {v['title']}. {v.get('when', '')}", f"{v.get('kw', '')} {v['title']} {v.get('when', '')} fix saved")
            for k, v in _load().items()}


def describe_steps(steps):
    out = []
    for i, s in enumerate(steps, 1):
        a = s.get("args") or {}
        if s["tool"] == "run":
            what = a.get("command", "")
        elif s["tool"] == "recipe":
            what = f"recipe {a.get('name')} {json.dumps(a.get('params') or {})}"
        elif s["tool"] == "service":
            what = f"{a.get('action')} {a.get('name')}"
        else:
            what = s["tool"] + (" " + json.dumps(a) if a else "")
        out.append(f"{i}. {what[:160]}")
    return out


def steps_from_actions(actions):
    """Turn a conversation's action log into fix steps: the changes that worked, in order, and the
    last check done before the first change (re-run afterwards to confirm the fix)."""
    acts = [a for a in actions if a.get("ok") and a["tool"] not in NOT_STEPS]
    first_fix = next((i for i, a in enumerate(acts) if a["risk"] in ("safe", "risky")), None)
    if first_fix is None:
        return [], []
    steps, seen = [], set()
    for a in acts[first_fix:]:
        if a["risk"] not in ("safe", "risky"):
            continue
        key = json.dumps([a["tool"], a["args"]], sort_keys=True)
        if key in seen:
            continue
        seen.add(key)
        steps.append({"tool": a["tool"], "args": a["args"]})
    checks = [a for a in acts[:first_fix] if a["risk"] == "look" and a["tool"] not in ("doctor",)]
    verify = [{"tool": checks[-1]["tool"], "args": checks[-1]["args"]}] if checks else []
    if not verify and any(a["risk"] == "look" for a in acts[:first_fix]):
        verify = [{"tool": "doctor", "args": {}}]
    return steps[:MAX_STEPS], verify


def save(name, title, when, kw, steps, verify, who, backend):
    if not steps:
        raise ValueError("no steps")
    with LOCK:
        data = _load()
        base, n = name, 2
        while name in data and data[name].get("steps") != steps:
            name = f"{base}_{n}"
            n += 1
        data[name] = {"title": title[:120], "when": when[:300], "kw": kw[:200], "steps": steps, "verify": verify,
                      "created": time.strftime("%Y-%m-%d %H:%M"), "by": who, "backend": backend, "uses": 0, "last_used": None,
                      "last_result": None}
        _save(data)
    return name


def forget(name):
    with LOCK:
        data = _load()
        if name not in data:
            return False
        data.pop(name)
        _save(data)
    return True


def mark_used(name, ok, summary):
    with LOCK:
        data = _load()
        if name in data:
            data[name]["uses"] = data[name].get("uses", 0) + 1
            data[name]["last_used"] = time.strftime("%Y-%m-%d %H:%M")
            data[name]["last_result"] = ("OK: " if ok else "FAILED: ") + summary[:200]
            _save(data)
