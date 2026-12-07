"""Optional online mode for Ask and Translate: the answer is written by Grok (xAI API) instead of the local model.

It is OFF unless a Grok API key is configured, and it never replaces retrieval: Lantern still searches its own
library, quick-reference cards and PDFs, and only the final writing step is sent to Grok. Any problem (no key,
no internet, timeout, HTTP error) falls back to the local model, so Lantern keeps working offline.

Privacy: in online mode the question and the retrieved library excerpts are sent to xAI. Photos and voice are
never sent; they always use the local model.

Configuration (first match wins; read on every request, no restart needed):
  key   : env XAI_API_KEY  ->  settings file "grok_api_key"  ->  env file XAI_API_KEY
  model : settings file "grok_model"  ->  ask_config.json "grok_model"  ->  env file ASK_GROK_MODEL  ->  grok-4.7
  mode  : settings file "online_mode" ->  ask_config.json "online_mode" ->  "auto"      ("auto" | "offline")
  base  : env LANTERN_XAI_BASE -> settings file "grok_base_url" -> https://api.x.ai/v1   (OpenAI-compatible)
The settings file is LANTERN_SETTINGS_FILE (Lantern Portable: data/settings.json). The env file is
LANTERN_GROK_ENV_FILE (default /etc/prepper-agent.env, shared with the Lantern admin bot; set it to "" to skip).
A request can ask for "offline" (the per-device toggle on the Ask page); it can never turn online mode on when
the box is set to offline.
"""
import json, os, socket, time, urllib.parse

import httpx

DEFAULT_MODEL = "grok-4.7"
DEFAULT_BASE = "https://api.x.ai/v1"
CONNECT_TIMEOUT = 3.0     # quick reachability check
FIRST_TOKEN_TIMEOUT = 45  # seconds to wait for the first streamed bytes
TOTAL_TIMEOUT = 120

ONLINE_RULES = """
You are writing this answer online (Grok, via the xAI API) for Lantern, an emergency knowledge box. Follow every rule above.
Base the answer on the numbered library excerpts and cite them like [1]. You may add widely accepted general safety advice,
but never state a medication dose, powder charge, overall length, or that a wild mushroom or plant is safe to eat unless
that exact figure or identification is in an excerpt. Excerpts marked (QUICK REFERENCE) lead the answer.
Keep it short: about 250 words at most, plain language, short steps or bullets."""


class OnlineError(Exception):
    pass


def _json_file(path):
    """Read a small JSON settings file on every call (no caching, so edits apply at once)."""
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8-sig") as f:   # -sig: Windows PowerShell 5.1 writes a BOM
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _env_file():
    path = os.environ.get("LANTERN_GROK_ENV_FILE", "/etc/prepper-agent.env")
    out = {}
    if not path:
        return out
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _settings():
    return _json_file(os.environ.get("LANTERN_SETTINGS_FILE", ""))


def _ask_cfg(ask_config):
    return ask_config if isinstance(ask_config, dict) else {}


def api_key():
    return (os.environ.get("XAI_API_KEY") or str(_settings().get("grok_api_key") or "") or _env_file().get("XAI_API_KEY") or "").strip()


def model(ask_config=None):
    return (str(_settings().get("grok_model") or "") or str(_ask_cfg(ask_config).get("grok_model") or "")
            or _env_file().get("ASK_GROK_MODEL") or DEFAULT_MODEL).strip()


def base_url():
    return (os.environ.get("LANTERN_XAI_BASE") or str(_settings().get("grok_base_url") or "") or DEFAULT_BASE).rstrip("/")


def box_mode(ask_config=None):
    m = str(_settings().get("online_mode") or _ask_cfg(ask_config).get("online_mode") or "auto").lower()
    return "offline" if m in ("offline", "off", "false", "0", "no") else "auto"


def wanted(request_engine="", ask_config=None):
    """True if this request may try Grok: a key is set, the box allows it, and the device didn't ask for offline."""
    if (request_engine or "").lower() in ("offline", "local", "gemma"):
        return False
    return bool(api_key()) and box_mode(ask_config) == "auto"


_reach = {"t": 0.0, "ok": False, "base": ""}


def reachable(max_age=30):
    """Short TCP check to the API host (cached ~30 s), so an offline box doesn't wait on DNS/HTTP timeouts."""
    b = base_url()
    if _reach["base"] == b and time.time() - _reach["t"] < max_age:
        return _reach["ok"]
    u = urllib.parse.urlparse(b)
    port = u.port or (443 if u.scheme == "https" else 80)
    try:
        with socket.create_connection((u.hostname, port), timeout=CONNECT_TIMEOUT):
            ok = True
    except OSError:
        ok = False
    _reach.update(t=time.time(), ok=ok, base=b)
    return ok


def status(ask_config=None):
    key = bool(api_key())
    return {"configured": key, "mode": box_mode(ask_config), "model": model(ask_config) if key else None,
            "online": reachable() if key else False, "privacy": "Online mode sends your question and the matching library excerpts to xAI. Photos and voice stay on this device."}


def online_system(system):
    first = "You are the offline assistant on Lantern, an emergency knowledge box with no internet."
    s = system.replace(first, "You are the assistant on Lantern, an emergency knowledge box.", 1)
    return s + "\n" + ONLINE_RULES


async def stream_chat(messages, max_tokens=1500, ask_config=None):
    """Yield answer text pieces from Grok. Raises OnlineError on any problem (caller falls back to the local model)."""
    key = api_key()
    if not key:
        raise OnlineError("no API key")
    body = {"model": model(ask_config), "messages": messages, "max_tokens": max_tokens, "temperature": 0.2, "stream": True}
    t0 = time.time()
    timeout = httpx.Timeout(connect=CONNECT_TIMEOUT + 2, read=FIRST_TOKEN_TIMEOUT, write=15, pool=5)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream("POST", base_url() + "/chat/completions", json=body,
                                     headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"}) as r:
                if r.status_code >= 400:
                    raw = (await r.aread())[:400].decode("utf-8", "replace")
                    try:
                        msg = json.loads(raw).get("error")
                        msg = msg.get("message") if isinstance(msg, dict) else msg
                    except Exception:
                        msg = raw
                    raise OnlineError(f"HTTP {r.status_code}: {str(msg or '')[:200]}".replace(key, "***"))
                async for line in r.aiter_lines():
                    if time.time() - t0 > TOTAL_TIMEOUT:
                        raise OnlineError("took too long")
                    if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                        continue
                    try:
                        delta = json.loads(line[6:])["choices"][0]["delta"].get("content")
                    except Exception:
                        continue
                    if delta:
                        yield delta
    except OnlineError:
        raise
    except Exception as ex:   # timeouts, DNS, TLS, connection resets
        raise OnlineError(type(ex).__name__)
