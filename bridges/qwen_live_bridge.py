"""Qwen-Omni-Realtime bridge: disguises DashScope realtime as Hermes' grok-live engine.

Desktop renderer (grok-live row) -> this bridge (ws://127.0.0.1:QWEN_LIVE_PORT/realtime)
-> DashScope realtime websocket. The bridge holds the DashScope key server-side and
translates the few shape differences between xAI's OpenAI-Realtime-shaped wire and Qwen's:

- session.update: flat OpenAI tools -> Qwen nested {type:function, function:{...}};
  drop session.audio/transcription blocks, set flat input/output_audio_format="pcm",
  modalities text+audio, voice from QWEN_LIVE_VOICE.
- conversation.item.create with item.type="force_message" (xAI verbatim-speech item,
  has no Qwen equivalent) -> user message "<system>Say this ... word for word</system>"
  + response.create.
- status-only function_call_output -> an explicit "acknowledged, Hermes is working,
  brief checking line, do not re-call" instruction (prevents tool-call loops).
- system-note messages -> quieted "[Quiet system note ...]" prefix so the model treats
  them as context, not as a new user request.
- everything else passes through (audio appends, transcription, errors).

This file is a cleaned reconstruction of a previously working bridge: paths/persona
are configuration-driven. Verify with the unit tests in ../tests before live use.

Config (Hermes .env file first, then process env):
  DASHSCOPE_API_KEY, DASHSCOPE_WORKSPACE_ID        (required)
  QWEN_LIVE_BRIDGE_TOKEN                            (required; renderer presents it as
                                                     the xai-client-secret.<token> subprotocol)
  QWEN_LIVE_MODEL    default qwen3.8-omni-flash-realtime
  QWEN_LIVE_VOICE    default Tina
  QWEN_LIVE_PORT     default 18765
  QWEN_LIVE_REGION   default cn-beijing (DashScope MaaS region slug)
  QWEN_LIVE_GREETING_ZH  replacement for the renderer's English greeting
  QWEN_LIVE_EXTRA_RULES  extra instructions appended to every session.update
  BRIDGE_LOG_FILE    default ./bridge.log

Stdlib + websockets only. Logs event types (never audio/secrets).
"""
import asyncio
import json
import os
import time
from pathlib import Path

import websockets
from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response


def _default_env_file() -> Path:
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


HERMES_ENV = _default_env_file()
LOG_PATH = Path(os.environ.get("BRIDGE_LOG_FILE") or os.environ.get("QWEN_LIVE_LOG_FILE") or "bridge.log")


def load_env() -> dict:
    env = {}
    if HERMES_ENV.exists():
        for line in HERMES_ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


ENV = load_env()


def cfg(name, default=None):
    return ENV.get(name) or os.environ.get(name) or default


API_KEY = cfg("DASHSCOPE_API_KEY") or ""
WORKSPACE = cfg("DASHSCOPE_WORKSPACE_ID") or ""
TOKEN = cfg("QWEN_LIVE_BRIDGE_TOKEN") or ""
MODEL = cfg("QWEN_LIVE_MODEL", "qwen3.8-omni-flash-realtime")
VOICE = cfg("QWEN_LIVE_VOICE", "Tina")
REGION = cfg("QWEN_LIVE_REGION", "cn-beijing")
PORT = int(cfg("QWEN_LIVE_PORT", "18765"))
GREETING_EN = "Hey, what can I do?"
GREETING_ZH = cfg("QWEN_LIVE_GREETING_ZH", "你好，我在呢，你说。")

# Upstream: https://<workspace>.<region>.maas.aliyuncs.com/api-ws/v1/realtime?model=<MODEL>
UPSTREAM = f"wss://{WORKSPACE}.{REGION}.maas.aliyuncs.com/api-ws/v1/realtime?model={MODEL}"

EXTRA_RULES = (
    "\n\nCRITICAL TURN RULE (highest priority, overrides any small-talk exception): "
    "In EVERY turn where the user asks a question or makes a request, call ask_hermes FIRST, "
    "before speaking any words about checking or handling it. This includes questions about "
    "yourself: your model, your voice, your settings, your configuration or capabilities are "
    "REAL requests - always delegate those too, never answer them from these instructions. "
    "Never say 'let me check', 'I'll look into it', 'I am checking', 'give me a moment', "
    "'我来查一下', '我帮你查', '正在查询中' or similar unless you have already called ask_hermes "
    "earlier in this same turn. If you already called ask_hermes for this request, do not call "
    "it again; just wait quietly (a brief spoken acknowledgement is fine). Tool acknowledgements "
    "and [Task status] notes are never new user requests: never call ask_hermes because of them.\n"
    "LANGUAGE RULE: Always speak in the same language the user is speaking. Do not mix English "
    "and Chinese within your own replies. Text explicitly handed to you to say word for word must "
    "be spoken exactly as given, in its original language, without translation."
    + (cfg("QWEN_LIVE_EXTRA_RULES", "") or "")
)


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + str(msg)
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 1_000_000:
            LOG_PATH.write_text("", encoding="utf-8")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def describe(obj):
    """One-line summary of a ws message: type + small fields, no audio payloads."""
    if isinstance(obj, bytes):
        return f"<bytes {len(obj)}>"
    if not isinstance(obj, dict):
        return str(type(obj).__name__)
    t = obj.get("type", "?")
    extra = ""
    if t == "input_audio_buffer.append":
        extra = f" audio_len={len(obj.get('audio') or '')}"
    elif t == "response.function_call_arguments.done":
        extra = f" name={obj.get('name')} args={str(obj.get('arguments'))[:120]}"
    elif t == "conversation.item.create":
        item = obj.get("item") or {}
        extra = f" item.type={item.get('type')} role={item.get('role')}"
    elif t == "error":
        extra = " " + str(obj.get("error"))[:200]
    return t + extra


def wrap_tool(t):
    if not isinstance(t, dict):
        return t
    if t.get("type") == "function" and "function" in t:
        return t
    return {
        "type": "function",
        "function": {
            "name": t.get("name"),
            "description": t.get("description") or "",
            "parameters": t.get("parameters") or {},
        },
    }


def transform_session_update(msg):
    s = msg.get("session") or {}
    out = {
        "modalities": ["text", "audio"],
        "voice": VOICE,
        "input_audio_format": "pcm",
        "output_audio_format": "pcm",
    }
    if s.get("instructions"):
        out["instructions"] = s["instructions"] + EXTRA_RULES
    td = s.get("turn_detection") or {}
    if td:
        keep = {"type": td.get("type") or "server_vad"}
        if td.get("silence_duration_ms") is not None:
            keep["silence_duration_ms"] = td["silence_duration_ms"]
        out["turn_detection"] = keep
    tools = [wrap_tool(t) for t in (s.get("tools") or [])]
    if tools:
        out["tools"] = tools
    return {"type": "session.update", "session": out}


def force_message_to_qwen(msg):
    item = msg.get("item") or {}
    texts = [
        str(c.get("text") or "")
        for c in (item.get("content") or [])
        if isinstance(c, dict) and c.get("text")
    ]
    text = " ".join(texts).strip()
    if text == GREETING_EN:
        text = GREETING_ZH
    return [
        {
            "type": "conversation.item.create",
            "item": {
                "type": "message",
                "role": "user",
                "content": [{
                    "type": "input_text",
                    "text": f"<system>Say this to the user now, word for word, then stop: {text}</system>",
                }],
            },
        },
        {"type": "response.create"},
    ]


def _rewrite_function_output(msg):
    item = msg.get("item") or {}
    out = item.get("output")
    if not isinstance(out, str):
        return msg
    try:
        parsed = json.loads(out)
    except Exception:
        return msg
    if isinstance(parsed, dict) and set(parsed) <= {"status", "error"}:
        item = dict(item)
        item["output"] = (
            f"Tool acknowledged (status: {parsed.get('status')}). Hermes is now working on "
            "the user's request; its final answer will be spoken to the user automatically. "
            "Reply with ONE brief spoken sentence that you are checking on it, then stop. "
            "Do NOT call ask_hermes again for this same request."
        )
        msg = dict(msg)
        msg["item"] = item
    return msg


def _quieten_system_note(msg):
    item = msg.get("item") or {}
    if item.get("role") != "system":
        return msg
    content = []
    for c in item.get("content") or []:
        if isinstance(c, dict) and isinstance(c.get("text"), str):
            c = dict(c)
            c["text"] = "[Quiet system note for context only - do not speak about it and do not call any tool because of it] " + c["text"]
        content.append(c)
    msg = dict(msg)
    item = dict(item)
    item["content"] = content
    msg["item"] = item
    return msg


def renderer_to_qwen(obj):
    """Return a list of upstream messages for one renderer message ([] = drop)."""
    if not isinstance(obj, dict):
        return [obj]
    t = obj.get("type")
    if t == "session.update":
        return [transform_session_update(obj)]
    if t == "conversation.item.create":
        item = obj.get("item") or {}
        itype = item.get("type")
        if itype == "force_message":
            return force_message_to_qwen(obj)
        if itype == "function_call_output":
            return [_rewrite_function_output(obj)]
        if itype == "message":
            return [_quieten_system_note(obj)]
    return [obj]


async def pump(src, dst, direction, transform=None):
    try:
        async for msg in src:
            log(f"{direction} {describe(msg)}")
            if isinstance(msg, bytes):
                await dst.send(msg)
                continue
            try:
                obj = json.loads(msg)
            except Exception:
                await dst.send(msg)
                continue
            outs = transform(obj) if transform else [obj]
            for o in outs or []:
                await dst.send(o if isinstance(o, str) else json.dumps(o, ensure_ascii=False))
    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as e:
        log(f"{direction} pump error: {type(e).__name__}: {e}")
    finally:
        try:
            await dst.close()
        except Exception:
            pass


def _offered_protocols(connection):
    req = getattr(connection, "request", None)
    offered = []
    headers = getattr(connection, "headers", None) or getattr(req, "headers", None)
    if headers is not None:
        try:
            vals = headers.get_all("Sec-WebSocket-Protocol")
        except Exception:
            vals = []
        for h in vals or []:
            offered += [p.strip() for p in h.split(",")]
    subs = getattr(connection, "subprotocols", None)
    if subs:
        offered += list(subs)
    return offered


def select_subprotocol(connection, protocols):
    for p in protocols or []:
        if p.startswith("xai-client-secret."):
            return p
    return None


def process_request(connection, request):
    path = request.path.split("?")[0]
    if path == "/health":
        body = json.dumps({"ok": True, "model": MODEL, "voice": VOICE}).encode()
        return Response(200, "OK", Headers([("Content-Type", "application/json")]), body)
    if path != "/realtime":
        return Response(404, "Not Found", Headers([]), b"not found")
    return None


async def handler(ws):
    offered = _offered_protocols(ws)
    req = getattr(ws, "request", None)
    path = getattr(req, "path", "/realtime") if req else "/realtime"
    token_ok = (f"xai-client-secret.{TOKEN}" in offered) if TOKEN else False
    # also accept ?token=<bridge token>
    if not token_ok and req is not None:
        from urllib.parse import parse_qs, urlparse

        qtok = (parse_qs(urlparse(req.path).query).get("token") or [""])[0]
        token_ok = bool(TOKEN) and qtok == TOKEN
    log(f"renderer connected path={path} token_ok={token_ok}")
    if not token_ok:
        await ws.close(code=4401, reason="bad bridge token")
        return
    headers = {"Authorization": f"Bearer {API_KEY}"}
    try:
        upstream = await websockets.connect(
            UPSTREAM,
            additional_headers=headers,
            ping_interval=20,
            open_timeout=20,
            max_size=4_194_304,
        )
    except Exception as e:
        log(f"upstream connect failed: {type(e).__name__}: {e}")
        await ws.close(code=4502, reason="upstream connect failed")
        return
    log("upstream connected")
    to_up = asyncio.create_task(pump(ws, upstream, "R->Q", renderer_to_qwen))
    to_re = asyncio.create_task(pump(upstream, ws, "Q->R"))
    done, pending = await asyncio.wait(
        [to_up, to_re], return_when=asyncio.FIRST_COMPLETED
    )
    for task in pending:
        task.cancel()
    log("session ended")


async def main():
    if not API_KEY or not WORKSPACE or not TOKEN:
        raise SystemExit(
            "FATAL missing DASHSCOPE_API_KEY/DASHSCOPE_WORKSPACE_ID/QWEN_LIVE_BRIDGE_TOKEN in env"
        )
    log(f"qwen-live-bridge listening ws://127.0.0.1:{PORT}/realtime model={MODEL} voice={VOICE}")
    async with serve(
        handler,
        "127.0.0.1",
        PORT,
        process_request=process_request,
        select_subprotocol=select_subprotocol,
        ping_interval=20,
        max_size=4_194_304,
    ):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
