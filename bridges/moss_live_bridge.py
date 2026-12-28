"""MOSS-Live-1.1 bridge disguised as grok-live (xAI-shaped) for Hermes desktop (generic/release version).

Renderer (realtime-socket-live.ts) <-> this bridge <-> MOSS wss://api.moss.cn/v1/realtime
One renderer WS (/realtime) = one upstream MOSS session.

Renderer protocol (from realtime-socket-live.ts / -vendors.ts / -tool-calls.ts / -turns.ts):
  sends:  session.update {session:{voice,instructions,turn_detection,audio,tools[flat]}}
          input_audio_buffer.append {audio:base64 pcm16@16k}
          conversation.item.create function_call_output {item:{call_id,output:JSON{status},type}}
          conversation.item.create force_message {item:{content:[{text,type:output_text}],role:assistant,type:force_message}}
          conversation.item.create message {item:{content:[{text,type:input_text}],role:system,type:message}}  (notes)
          response.create {}  (ack restatement / progress / nudge turns, after a system note)
          conversation.item.truncate {...} (barge-in cut; ignored upstream)
  expects: session.updated -> renderer then speaks greeting (force_message). No session.created used.
          response.created {response:{id}} -> turns slot ack (relayed marking)
          response.done {response:{id,status,output}} -> slot release + settles tool calls
          response.function_call_arguments.done {call_id,name,arguments,response_id} (top-level fields)
          response.output_item.done {item:{type:function_call,call_id,name,arguments,status}}
          response.audio.delta {delta:base64,item_id,content_index,response_id}
          response.audio_transcript.delta {delta,item_id,response_id}
          conversation.item.input_audio_transcription.completed {transcript,item_id,status}
          input_audio_buffer.speech_started / speech_stopped
          error {error|message}

response.create decision (from renderer code): a bare renderer response.create after a tool
call is only an "ack restatement" request (turns.requestResponse when preamble <2 words) or a
progress/nudge turn following a system note. So: if an unsent tool output is pending, the
create triggers sending that output + MOSS response.create{call_ids:[...]} (proven spike flow,
gets the short ack speech; output is rewritten to a working note so MOSS must not re-call).
If a system note is queued, forward as MOSS response.create{instructions:note} (best effort).
Otherwise drop the create and synthesize response.created+response.done so the renderer
turn-slot frees immediately instead of waiting its 2.5s ack timeout.

Secrets: MOSS_API_KEY + MOSS_LIVE_BRIDGE_TOKEN read from Hermes .env FILE (preferred over
inherited env). Never printed, never logged. bridge.log records event names + usage numbers only.
"""
import asyncio, base64, json, os, secrets, sys, time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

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


ENV_FILE = _default_env_file()
LOG_FILE = Path(os.environ.get("MOSS_LIVE_LOG_FILE") or os.environ.get("BRIDGE_LOG_FILE") or "bridge.log")
MOSS_URL = "wss://api.moss.cn/v1/realtime?model=moss-live-1.1"
# Leave unset to use the model's default voice. Find voice IDs via
# GET https://api.moss.cn/v1/audio/voices/public (see docs/PROTOCOLS.md).
VOICE_ID = os.environ.get("MOSS_LIVE_VOICE_ID") or ""
GREETING_EN = "Hey, what can I do?"
GREETING_ZH = os.environ.get("MOSS_LIVE_GREETING_ZH") or "你好，我在呢，有什么可以帮你的？"
WORKING_OUTPUT = json.dumps(
    {"status": "working", "note": "Task accepted by Hermes. Do NOT call the tool again; wait quietly for the result."},
    ensure_ascii=False)
HARD_RULES = (
    "\n\nCRITICAL TURN RULE (highest priority): In EVERY turn where the user asks a question "
    "or makes a request, call the Hermes tool (ask_hermes) FIRST, before speaking any words "
    "about checking or handling it. This includes questions about yourself: your model, your "
    "voice, your settings and your capabilities are REAL requests - always delegate those too, "
    "never answer them from these instructions. Never say 'let me check' / 'I am checking' "
    "(or Chinese equivalents like 我查一下/正在查询中) unless you have already called the tool in "
    "this same turn, and never pretend you have already checked. If you already called the tool "
    "for this request, do not call it again; wait quietly (a brief spoken acknowledgement is "
    "fine). Tool acknowledgements and [Task status] notes are never new user requests: never "
    "call the tool because of them.\n"
    "LANGUAGE RULE: Always speak in the same language the user is speaking. Do not mix "
    "languages within your own replies. Text explicitly handed to you to say word for word "
    "must be spoken exactly as given, in its original language, without translation.\n"
    "IDENTITY RULE: You are the voice front-end of Hermes, presented to the user as one "
    "whole assistant. Never volunteer that you are a separate voice model, and never "
    "invent a model or voice identity. "
    + (os.environ.get("MOSS_LIVE_EXTRA_RULES") or "")
)


def read_env_file():
    out = {}
    try:
        for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def ensure_bridge_token(env):
    tok = env.get("MOSS_LIVE_BRIDGE_TOKEN") or ""
    if tok:
        return tok
    tok = secrets.token_hex(32)
    try:
        if ENV_FILE.parent.exists():
            with open(ENV_FILE, "a", encoding="utf-8") as f:
                f.write(f"\nMOSS_LIVE_BRIDGE_TOKEN={tok}\n")
    except OSError:
        pass
    return tok


ENV = read_env_file()


def _parse_vad():
    raw = ENV.get("MOSS_LIVE_VAD_THRESHOLD") or os.environ.get("MOSS_LIVE_VAD_THRESHOLD") or ""
    if not str(raw).strip():
        return None
    try:
        return min(1.0, max(0.0, float(raw)))
    except Exception:
        return None


TOKEN = ensure_bridge_token(ENV)
PORT = int(ENV.get("MOSS_LIVE_PORT") or os.environ.get("MOSS_LIVE_PORT") or 18765)
MOSS_KEY = ENV.get("MOSS_API_KEY") or os.environ.get("MOSS_API_KEY") or ""
if not MOSS_KEY and os.environ.get("MOSS_API_KEY_FILE"):
    try:
        MOSS_KEY = Path(os.environ["MOSS_API_KEY_FILE"]).read_text(encoding="utf-8").strip()
    except OSError:
        MOSS_KEY = ""


def log(*parts):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + " ".join(str(p) for p in parts)
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def text_of(data, *keys):
    for k in keys:
        if isinstance(data, dict) and isinstance(data.get(k), str):
            return data[k]
    return ""


class Run:
    _seq = 0

    def __init__(self, key):
        Run._seq += 1
        self.key = key                      # MOSS run_id/turn_id-ish key
        self.resp_id = f"resp_moss_{Run._seq}"
        self.item_id = f"item_moss_{Run._seq}"
        self.created_sent = False
        self.done_sent = False
        self.stopped = False
        self.cum_transcript = ""
        self.is_speech = False              # belongs to a force_message speech group


class Session:
    def __init__(self, renderer_ws):
        self.r = renderer_ws
        self.up = None
        self.ready = False
        self.closed = False
        self.r_lock = asyncio.Lock()
        self.u_lock = asyncio.Lock()
        self.audio_q = asyncio.Queue(maxsize=4000)
        self.runs = {}                      # key -> Run
        self.cur_run_key = None
        self.pending_ctx = {}               # last response.audio.context data
        self.counts = {}
        self.last_data = {}
        self.waiters = {}                   # action -> list of (target_count, future)
        self.seen_calls = set()
        self.pending_outputs = {}           # call_id -> {"output":str,"sent":bool,"created":Future}
        self.note_queue = []                # system note texts awaiting response.create
        self.speech_group = None            # {"remaining_runs":int,"first":bool} while speech chunks in flight
        self.speech_lock = asyncio.Lock()
        self.created_for_calls = {}         # call_id -> Future
        self.session_id = None
        self.usage = None

    # ---- helpers ---------------------------------------------------------
    async def send_r(self, obj):
        if self.closed:
            return
        async with self.r_lock:
            try:
                await self.r.send(json.dumps(obj, ensure_ascii=False))
                log("R>>", obj.get("type", "?"))
            except Exception:
                self.closed = True

    async def send_u(self, obj):
        async with self.u_lock:
            await self.up.send(json.dumps(obj, ensure_ascii=False))
            log("U>>", obj.get("action", "?"))

    def bump(self, action, data):
        self.counts[action] = self.counts.get(action, 0) + 1
        self.last_data[action] = data
        for key in list(self.waiters):
            if key == action:
                for target, fut in self.waiters[key]:
                    if self.counts[action] >= target and not fut.done():
                        fut.set_result(data)

    async def wait_action(self, action, n=None, timeout=15):
        """Wait until counts[action] reaches n (default: next occurrence)."""
        if n is None:
            n = max(self.counts.get(action, 0), 1)
        if self.counts.get(action, 0) >= n:
            return self.last_data.get(action, {})
        fut = asyncio.get_running_loop().create_future()
        self.waiters.setdefault(action, []).append((n, fut))
        try:
            got = await asyncio.wait_for(fut, timeout)
            return got or {}
        except asyncio.TimeoutError:
            log("U<< TIMEOUT waiting", action)
            return {}

    def run_for(self, data, create=False):
        key = ""
        if isinstance(data, dict):
            for k in ("run_id", "turn_id", "response_id", "id"):
                if data.get(k):
                    key = str(data[k]); break
        if not key:
            key = self.cur_run_key or "run_default"
        self.cur_run_key = key
        run = self.runs.get(key)
        if run is None:
            run = Run(key)
            self.runs[key] = run
        return run

    async def ensure_created(self, run):
        if run.created_sent or self.closed:
            return
        run.created_sent = True
        await self.send_r({"type": "response.created", "response": {"id": run.resp_id, "status": "in_progress"}})

    async def finish_run(self, run, status="completed", output=None, force=False):
        if run.done_sent:
            return
        # intermediate speech chunk of a multi-chunk force group: wait for the last chunk
        if run.is_speech and self.speech_group is not None and self.speech_group.get("remaining", 0) > 1 and not force:
            self.speech_group["remaining"] -= 1
            run.done_sent = True  # suppress this chunk's done; group finisher sends final
            return
        run.done_sent = True
        if run.is_speech and self.speech_group is not None:
            self.speech_group = None
        await self.ensure_created(run)
        await self.send_r({"type": "response.done",
                           "response": {"id": run.resp_id, "status": status, "output": output or []}})

    # ---- upstream setup --------------------------------------------------
    async def setup_upstream(self, sess):
        instructions = str(sess.get("instructions") or "")
        tools = []
        for t in sess.get("tools") or []:
            if isinstance(t, dict) and t.get("name"):
                tools.append({"type": "function", "name": str(t["name"]),
                              "description": str(t.get("description") or ""),
                              "parameters": t.get("parameters") or {"type": "object", "properties": {}}})
        persona_name = os.environ.get("MOSS_LIVE_PERSONA_NAME") or ENV.get("MOSS_LIVE_PERSONA_NAME") or "Hermes"
        identity_prefix = os.environ.get("MOSS_LIVE_IDENTITY_PREFIX") or ENV.get("MOSS_LIVE_IDENTITY_PREFIX") or ""
        if identity_prefix:
            identity_prefix = identity_prefix + "\n\n"
        mapped = (identity_prefix + instructions.rstrip() + HARD_RULES)[:15000]
        headers = {"Authorization": f"Bearer {MOSS_KEY}"}
        self.up = await websockets.connect(MOSS_URL, additional_headers=headers, max_size=None,
                                           open_timeout=20)
        asyncio.create_task(self.upstream_receiver())
        await self.send_u({"action": "attach_session", "session_id": None, "delegation": {"type": "none"}})
        att = await self.wait_action("session_attached", timeout=20)
        self.session_id = att.get("session_id") if isinstance(att, dict) else None
        log("U<< session_attached delegation=", (att.get("delegation") if isinstance(att, dict) else "?"))
        persona_prompt = (os.environ.get("MOSS_LIVE_PERSONA_PROMPT") or ENV.get("MOSS_LIVE_PERSONA_PROMPT")
                          or "You are a friendly voice assistant running on Hermes. Reply naturally in the user's language.")
        reply_lang = os.environ.get("MOSS_LIVE_REPLY_LANGUAGE") or ENV.get("MOSS_LIVE_REPLY_LANGUAGE") or "zh"
        try:
            idle_s = int(os.environ.get("MOSS_LIVE_IDLE_TIMEOUT_S") or ENV.get("MOSS_LIVE_IDLE_TIMEOUT_S") or 5)
        except Exception:
            idle_s = 5
        await self.send_u({"action": "session.update", "session": {
            "reply_language": reply_lang,
            "persona": {"name": persona_name, "prompt": persona_prompt},
            "instructions": mapped,
            "tools": tools,
            "idle_timeout_s": idle_s,
            "wake_policy": ({"type": "speech", "vad_threshold": _vad} if (_vad := _parse_vad()) is not None else {"type": "speech"}),
        }})
        upd = await self.wait_action("session.updated", timeout=15)
        log("U>> session.update persona=", persona_name, "tools=", [t.get("name") for t in tools])
        log("U<< session.updated error=", (upd.get("error") or "") if isinstance(upd, dict) else "?")
        await self.send_u({"action": "media.configure",
                           "output_audio": {"format": "pcm16", "sample_rate": 24000},
                           "input_audio": {"format": "pcm16"},
                           "playback": "server"})
        mc = await self.wait_action("media.configured", timeout=15)
        log("U<< media.configured error=", (mc.get("error") or "") if isinstance(mc, dict) else "?")
        try:
            speed = float(ENV.get("MOSS_LIVE_SPEED") or os.environ.get("MOSS_LIVE_SPEED") or 1.3)
        except Exception:
            speed = 1.3
        speed = min(1.5, max(0.5, speed))
        await self.send_u({"action": "media.output.configure", "speed": speed})
        moc = await self.wait_action("media.output.configured", timeout=6)
        log("U<< media.output.configured speed=", speed, "data=", json.dumps(moc, ensure_ascii=False)[:200] if isinstance(moc, dict) else "?")
        if VOICE_ID:
            await self.send_u({"action": "change_voice", "voice_name": VOICE_ID})
            await self.wait_action("voice_changed", timeout=6)
        await self.send_u({"action": "mic_state", "enabled": True})
        self.ready = True

    # ---- upstream -> renderer --------------------------------------------
    async def upstream_receiver(self):
        try:
            async for msg in self.up:
                if isinstance(msg, bytes):
                    await self.handle_up_audio(msg)
                    continue
                try:
                    ev = json.loads(msg)
                except Exception:
                    continue
                action = ev.get("action", "?")
                data = ev.get("data") or {}
                if not isinstance(data, dict):
                    data = {"value": data}
                log("U<<", action)
                self.bump(action, data)
                if action == "session.closed":
                    self.usage = data.get("usage") or data
                if not self.ready and action not in ("error",):
                    continue  # handshake/setup phase: swallow acks
                await self.dispatch_up(action, data)
        except Exception as e:
            log("U<< upstream ended", type(e).__name__)
        finally:
            if not self.closed:
                self.closed = True
                try:
                    await self.r.close()
                except Exception:
                    pass

    async def handle_up_audio(self, msg: bytes):
        if self.closed or not self.ready:
            return
        run = self.run_for(self.pending_ctx)
        if run.stopped:
            return
        await self.ensure_created(run)
        await self.send_r({"type": "response.audio.delta",
                           "delta": base64.b64encode(msg).decode(),
                           "audio": base64.b64encode(msg).decode(),
                           "item_id": run.item_id, "content_index": 0, "response_id": run.resp_id})

    async def dispatch_up(self, action, data):
        if action == "response.audio.context":
            self.pending_ctx = data
            run = self.run_for(data)
            if run.is_speech or self.speech_group is not None:
                run.is_speech = True
            return
        if action == "response.audio.started":
            run = self.run_for(data)
            if self.speech_group is not None:
                run.is_speech = True
            await self.ensure_created(run)
            return
        if action == "response.audio.done":
            return
        if action == "response.audio.stop":
            run = self.run_for(data)
            run.stopped = True
            await self.finish_run(run, status="cancelled")
            return
        if action == "response.interrupted":
            run = self.run_for(data)
            run.stopped = True
            await self.finish_run(run, status="cancelled")
            return
        if action == "response.ended":
            run = self.run_for(data)
            await self.finish_run(run, status="completed")
            return
        if action == "input.speech.started":
            await self.send_r({"type": "input_audio_buffer.speech_started"})
            return
        if action == "input.speech.stopped":
            await self.send_r({"type": "input_audio_buffer.speech_stopped"})
            return
        if action in ("input.transcript.updated", "input.transcript.done"):
            text = text_of(data, "transcript", "text")
            run = self.run_for(data)
            if action.endswith("updated"):
                await self.send_r({"type": "conversation.item.input_audio_transcription.updated",
                                   "transcript": text, "item_id": run.item_id, "status": "in_progress"})
            else:
                await self.send_r({"type": "conversation.item.input_audio_transcription.completed",
                                   "transcript": text, "item_id": run.item_id, "status": "completed"})
            return
        if action in ("output.transcript.updated", "output.transcript.done"):
            run = self.run_for(data)
            if self.speech_group is not None:
                run.is_speech = True
            await self.ensure_created(run)
            full = text_of(data, "transcript", "text")
            delta = data.get("delta") if isinstance(data.get("delta"), str) else None
            if delta is None:
                if full.startswith(run.cum_transcript):
                    delta = full[len(run.cum_transcript):]
                else:
                    delta = full
                run.cum_transcript = full if full else run.cum_transcript + delta
            else:
                run.cum_transcript += delta
            if delta:
                await self.send_r({"type": "response.audio_transcript.delta", "delta": delta,
                                   "item_id": run.item_id, "response_id": run.resp_id})
            if action.endswith("done"):
                await self.send_r({"type": "response.audio_transcript.done",
                                   "item_id": run.item_id, "response_id": run.resp_id})
            return
        if action == "response.function_call_arguments.done":
            cid = str(data.get("call_id") or "")
            if not cid or cid in self.seen_calls:
                return
            self.seen_calls.add(cid)
            name = str(data.get("name") or "")
            args = data.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args or {}, ensure_ascii=False)
            run = self.run_for(data)
            await self.ensure_created(run)
            item = {"type": "function_call", "call_id": cid, "name": name, "arguments": args, "status": "completed"}
            await self.send_r({"type": "response.function_call_arguments.done",
                               "call_id": cid, "name": name, "arguments": args,
                               "response_id": run.resp_id, "item": item})
            await self.send_r({"type": "response.output_item.done", "item": item, "response_id": run.resp_id})
            await self.finish_run(run, status="completed", output=[item])
            return
        if action == "conversation.item.created":
            item = data.get("item") if isinstance(data.get("item"), dict) else {}
            cid = str(item.get("call_id") or "")
            if cid and cid in self.created_for_calls:
                fut = self.created_for_calls.pop(cid)
                if not fut.done():
                    fut.set_result(item)
            return
        if action == "error":
            msg = text_of(data, "message", "error") or json.dumps(data, ensure_ascii=False)[:300]
            await self.send_r({"type": "error", "error": {"message": msg}})
            return
        # session.paused/resumed etc: log-only

    # ---- upstream helpers --------------------------------------------------
    async def flush_pending_outputs(self, with_call_ids=False):
        pending = [cid for cid, p in self.pending_outputs.items() if not p["sent"]]
        if not pending:
            return []
        for cid in pending:
            p = self.pending_outputs[cid]
            fut = asyncio.get_running_loop().create_future()
            self.created_for_calls[cid] = fut
            p["sent"] = True
            await self.send_u({"action": "conversation.item.create",
                               "item": {"type": "function_call_output", "call_id": cid, "output": p["output"]}})
            try:
                await asyncio.wait_for(asyncio.shield(fut), 5)
            except asyncio.TimeoutError:
                log("U<< no item.created for call (timeout)")
            self.created_for_calls.pop(cid, None)
        if with_call_ids:
            await self.send_u({"action": "response.create", "response": {"call_ids": pending}})
        return pending

    async def speak_text(self, text):
        if text.strip() == GREETING_EN:
            text = GREETING_ZH
        chunks = [text[i:i + 2000] for i in range(0, len(text), 2000)] or [text]
        async with self.speech_lock:
            # pending tool output must land before speech (spec), no call_ids continuation here
            await self.flush_pending_outputs(with_call_ids=False)
            self.speech_group = {"remaining": len(chunks)}
            for idx, chunk in enumerate(chunks):
                resp = {"speech": chunk, "interrupt": idx == 0}
                await self.send_u({"action": "response.create", "response": resp})
                if len(chunks) > 1:
                    # give MOSS a moment; runs are tracked via speech_group on ended
                    await asyncio.sleep(0.3)
            # safety: clear group after a while if MOSS never ends a chunk run
            async def _clear():
                await asyncio.sleep(60)
                if self.speech_group is not None:
                    self.speech_group = None
            asyncio.create_task(_clear())

    async def handle_renderer_response_create(self):
        unsent = [cid for cid, p in self.pending_outputs.items() if not p["sent"]]
        if unsent:
            await self.flush_pending_outputs(with_call_ids=True)
            return
        if self.note_queue:
            note = "\n".join(self.note_queue)
            self.note_queue.clear()
            await self.send_u({"action": "response.create", "response": {"instructions": note}})
            return
        if self.speech_group is not None:
            return  # speech in flight already covers this slot
        # dropped create: synthesize created+done so renderer slot frees now
        Run._seq += 1
        rid = f"resp_moss_{Run._seq}"
        await self.send_r({"type": "response.created", "response": {"id": rid, "status": "in_progress"}})
        await self.send_r({"type": "response.done", "response": {"id": rid, "status": "completed", "output": []}})
        log("R<< response.create dropped (synthesized done)")

    # ---- renderer -> upstream --------------------------------------------
    async def audio_forwarder(self):
        try:
            while not self.closed:
                try:
                    frame = await asyncio.wait_for(self.audio_q.get(), 1)
                except asyncio.TimeoutError:
                    continue
                if self.up is None:
                    await self.audio_q.put(frame); await asyncio.sleep(0.05); continue
                async with self.u_lock:
                    await self.up.send(frame)
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def handle_renderer(self, msg):
        try:
            ev = json.loads(msg)
        except Exception:
            return
        t = ev.get("type") or "?"
        if t != "input_audio_buffer.append":
            log("R<<", t)
        if t == "input_audio_buffer.append":
            b64 = ev.get("audio") or ""
            if not b64:
                return
            try:
                frame = base64.b64decode(b64)
            except Exception:
                return
            if frame:
                try:
                    self.audio_q.put_nowait(frame)
                except asyncio.QueueFull:
                    pass
        elif t == "conversation.item.create":
            item = ev.get("item") or {}
            itype = item.get("type")
            if itype == "function_call_output":
                cid = str(item.get("call_id") or "")
                out = item.get("output")
                out_s = out if isinstance(out, str) else json.dumps(out or {}, ensure_ascii=False)
                rewritten = WORKING_OUTPUT
                try:
                    parsed = json.loads(out_s)
                    if isinstance(parsed, dict) and not set(parsed) <= {"status", "error"}:
                        rewritten = out_s
                except Exception:
                    rewritten = out_s or WORKING_OUTPUT
                self.pending_outputs[cid] = {"output": rewritten, "sent": False}
            elif itype == "force_message":
                text = ""
                for c in item.get("content") or []:
                    if isinstance(c, dict) and isinstance(c.get("text"), str):
                        text += c["text"]
                if text.strip():
                    asyncio.create_task(self.speak_text(text))
            elif itype == "message":
                text = ""
                for c in item.get("content") or []:
                    if isinstance(c, dict) and isinstance(c.get("text"), str):
                        text += c["text"]
                if text.strip():
                    self.note_queue.append(text.strip()[:2000])
            # else: ignored
        elif t == "response.create":
            asyncio.create_task(self.handle_renderer_response_create())
        elif t == "conversation.item.truncate":
            log("R<< truncate ignored")
        # session.update (later ones) / others: ignored after setup

    async def run(self):
        fwd = asyncio.create_task(self.audio_forwarder())
        try:
            first = await asyncio.wait_for(self.r.recv(), 30)
            ev = json.loads(first)
            sess = {}
            if ev.get("type") == "session.update":
                sess = ev.get("session") or {}
            else:
                await self.handle_renderer(first)
            # if the first frame wasn't session.update, wait briefly for it
            if ev.get("type") != "session.update":
                try:
                    nxt = await asyncio.wait_for(self.r.recv(), 5)
                    ev2 = json.loads(nxt)
                    if ev2.get("type") == "session.update":
                        sess = ev2.get("session") or {}
                    else:
                        await self.handle_renderer(nxt)
                except Exception:
                    pass
            await self.setup_upstream(sess)
            await self.send_r({"type": "session.updated", "session": {"id": self.session_id or "moss-session"}})
            async for msg in self.r:
                if isinstance(msg, str):
                    await self.handle_renderer(msg)
        except websockets.exceptions.ConnectionClosed:
            pass
        except Exception as e:
            log("R<< renderer loop ended", type(e).__name__)
        finally:
            self.closed = True
            fwd.cancel()
            if self.up is not None:
                try:
                    await self.send_u({"action": "session.close"})
                    await self.wait_action("session.closed", timeout=5)
                except Exception:
                    pass
                u = self.usage if isinstance(self.usage, dict) else {}
                keys = ["audio_duration_ms", "video_duration_ms", "standby_audio_duration_ms",
                        "standby_video_duration_ms", "standby_duration_ms", "web_search_count"]
                usage_line = {k: u[k] for k in keys if isinstance(u, dict) and k in u}
                log("usage", json.dumps(usage_line, ensure_ascii=False))
                try:
                    await self.up.close()
                except Exception:
                    pass


def process_request(connection, request):
    path = urlparse(request.path).path
    if path == "/health":
        body = json.dumps({"ok": True, "upstream": "moss-live-1.1"}).encode()
        return Response(200, "OK", Headers([("Content-Type", "application/json")]), body)
    if path != "/realtime":
        return Response(404, "Not Found", Headers([]), b"not found")
    # token check: subprotocol xai-client-secret.<token> or ?token=
    protos = []
    try:
        protos = list(request.headers.get_all("Sec-WebSocket-Protocol") or [])
    except Exception:
        pass
    offered = []
    for h in protos:
        offered += [p.strip() for p in h.split(",")]
    # websockets v15: request.subprotocols may exist
    try:
        offered += list(getattr(request, "subprotocols", []) or [])
    except Exception:
        pass
    q = parse_qs(urlparse(request.path).query)
    qtok = (q.get("token") or [""])[0]
    ok = qtok == TOKEN or any(p == f"xai-client-secret.{TOKEN}" for p in offered)
    if not ok:
        return Response(401, "Unauthorized", Headers([]), b"unauthorized")
    return None


def select_subprotocol(connection, protocols):
    for p in protocols or []:
        if p == f"xai-client-secret.{TOKEN}":
            return p
    return None


async def handler(ws):
    sess = Session(ws)
    await sess.run()


async def main():
    host = ENV.get("MOSS_LIVE_HOST") or os.environ.get("MOSS_LIVE_HOST") or "127.0.0.1"
    log(f"bridge start host={host} port={PORT} token={'set' if TOKEN else 'MISSING'} moss_key={'set' if MOSS_KEY else 'MISSING'}")
    async with serve(handler, host, PORT, process_request=process_request,
                     select_subprotocol=select_subprotocol, max_size=None):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
