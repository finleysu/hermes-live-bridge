"""hermes-live-bridge plugin: memory-patch ONLY the grok-live LiveEngine row.

create_session returns the local bridge ws url + bridge token in grok shape
({token, expires_at, url, model, voice, session_update}); status probes bridge /health.
No Hermes core edits. Config is read from the Hermes `.env` FILE (preferred over
inherited env), with provider-specific fallbacks so one plugin serves both bridges:

  LIVE_BRIDGE_PORT / LIVE_BRIDGE_TOKEN / LIVE_BRIDGE_PUBLIC_URL   (generic, preferred)
  MOSS_LIVE_PORT / MOSS_LIVE_BRIDGE_TOKEN / MOSS_LIVE_PUBLIC_URL   (fallback)
  QWEN_LIVE_PORT / QWEN_LIVE_BRIDGE_TOKEN                          (fallback)

Never log tokens.
"""
from __future__ import annotations

import os
import urllib.request
from pathlib import Path

_patched = False


def _env_file_path() -> Path:
    p = os.environ.get("HERMES_ENV_FILE")
    if p:
        return Path(p)
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / ".env"
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "hermes" / ".env"
    return Path.home() / ".hermes" / ".env"


def _env_file_values() -> dict:
    out = {}
    try:
        for line in _env_file_path().read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _cfg():
    env = _env_file_values()

    def pick(*names, default=""):
        for n in names:
            v = env.get(n) or os.environ.get(n)
            if v:
                return str(v)
        return default

    port = pick("LIVE_BRIDGE_PORT", "MOSS_LIVE_PORT", "QWEN_LIVE_PORT", default="18765")
    token = pick("LIVE_BRIDGE_TOKEN", "MOSS_LIVE_BRIDGE_TOKEN", "QWEN_LIVE_BRIDGE_TOKEN")
    public = pick("LIVE_BRIDGE_PUBLIC_URL", "MOSS_LIVE_PUBLIC_URL").rstrip("/")
    return str(port), token, public


def _status(voice):
    from speech.voice.grok_live import _section, DEFAULT_GROK_LIVE_MODEL, DEFAULT_GROK_LIVE_VOICE

    section = _section(voice if isinstance(voice, dict) else {})
    port, _tok, _pub = _cfg()
    ok = False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
            ok = r.status == 200 and b'"ok"' in r.read()
    except Exception:
        ok = False
    return {
        "available": ok,
        "reason": None if ok else "live bridge not reachable (start the moss or qwen bridge script)",
        "source": "live bridge" if ok else None,
        "auth": "api_key",
        "credentials": {"subscription": False, "api_key": ok},
        "model": str(section.get("model") or DEFAULT_GROK_LIVE_MODEL),
        "voice": str(section.get("voice") or DEFAULT_GROK_LIVE_VOICE),
    }


def _create_session(req, voice):
    from speech.voice import grok_live

    section = grok_live._section(voice if isinstance(voice, dict) else {})
    port, token, public = _cfg()
    url = f"{public}/realtime" if public else f"ws://127.0.0.1:{port}/realtime"
    return {
        "token": token,
        "expires_at": None,
        "url": url,
        "model": str(section.get("model") or grok_live.DEFAULT_GROK_LIVE_MODEL),
        "voice": str(section.get("voice") or grok_live.DEFAULT_GROK_LIVE_VOICE),
        "session_update": grok_live.build_session_update(section, getattr(req, "history", None)),
    }


def _patch():
    global _patched
    if _patched:
        return
    try:
        from speech.voice.live_engines import LIVE_ENGINES

        row = LIVE_ENGINES.get("grok-live")
        if row is None:
            return
        object.__setattr__(row, "status", _status)
        object.__setattr__(row, "create_session", _create_session)
        _patched = True
    except Exception:
        pass


_patch()


def register(ctx) -> None:
    _patch()
