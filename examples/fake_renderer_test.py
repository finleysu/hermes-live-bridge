"""Fake renderer test for moss_live_bridge (works against either bridge): grok-shaped client -> bridge -> MOSS.
Reads bridge token from Hermes .env file (never prints it).
Flow per question: paced PCM + trailing silence -> function_call_arguments.done
-> status function_call_output -> force_message (verbatim relay) -> assert the
final output transcript contains the relay text exactly. A tool-call round's
response end is NOT final; completion waits for the speech relay text.
"""
import asyncio, base64, json, os, sys, wave
from pathlib import Path

import websockets

def _env_file() -> Path:
    if os.environ.get("HERMES_ENV_FILE"):
        return Path(os.environ["HERMES_ENV_FILE"])
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"]) / ".env"
    if os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "hermes" / ".env"
    return Path.home() / ".hermes" / ".env"


PORT = int(os.environ.get("BRIDGE_PORT") or 18765)
TOKEN = os.environ.get("BRIDGE_TOKEN") or os.environ.get("MOSS_LIVE_BRIDGE_TOKEN") or os.environ.get("QWEN_LIVE_BRIDGE_TOKEN") or ""
try:
    for line in _env_file().read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith(("MOSS_LIVE_BRIDGE_TOKEN=", "QWEN_LIVE_BRIDGE_TOKEN=", "LIVE_BRIDGE_TOKEN=")):
            TOKEN = line.split("=", 1)[1].strip().strip('"')
        if line.startswith(("MOSS_LIVE_PORT=", "QWEN_LIVE_PORT=", "LIVE_BRIDGE_PORT=")):
            PORT = int(line.split("=", 1)[1].strip())
except OSError:
    pass

URL = os.environ.get("BRIDGE_URL") or f"ws://127.0.0.1:{PORT}/realtime"
# Directory holding q1.pcm/q2.pcm (16 kHz mono PCM S16LE). Generate with any TTS.
SPIKE = Path(os.environ.get("SPIKE_DIR") or "spike_pcm")
OUT = Path(os.environ.get("FAKE_OUT_DIR") or "fake_out")
OUT.mkdir(exist_ok=True)

RELAY1 = "Beijing today is sunny, 22 degrees. This is the verbatim relay test."
RELAY2 = "Second relay test. Your model and voice question was delegated to Hermes, and this is its answer."

SESSION_UPDATE = {
    "type": "session.update",
    "session": {
        "voice": "ara",
        "instructions": ("You are Hermes, a calm and friendly voice assistant. Speak naturally. "
                         "Hand every question and request to Hermes via ask_hermes, including questions "
                         "about yourself, in the same turn. Never answer from your own knowledge."),
        "turn_detection": {"type": "server_vad", "silence_duration_ms": 700},
        "audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000},
                            "transcription": {"model": "grok-transcribe"}},
                  "output": {"format": {"type": "audio/pcm", "rate": 24000}}},
        "tools": [{"type": "function", "name": "ask_hermes",
                   "description": "Hand the user's question or request to Hermes, the full agent with tools, which answers it.",
                   "parameters": {"type": "object",
                                  "properties": {"request": {"type": "string", "description": "The user's whole request restated completely."}},
                                  "required": ["request"]}}],
    },
}


class Fake:
    def __init__(self, ws):
        self.ws = ws
        self.timeline = []
        self.audio = bytearray()
        self.transcript_deltas = []
        self.transcript_dones = []
        self.tool_calls = []
        self.seen_calls = set()
        self.ready = asyncio.Event()
        self.relay_done = {1: asyncio.Event(), 2: asyncio.Event()}
        self.q_index = 1
        self.relay_text = {1: RELAY1, 2: RELAY2}
        self.tool_seen = {1: asyncio.Event(), 2: asyncio.Event()}

    def full_transcript(self):
        return "".join(self.transcript_deltas)

    async def send(self, obj):
        await self.ws.send(json.dumps(obj, ensure_ascii=False))
        self.timeline.append(f">> {obj.get('type')}")

    async def receiver(self):
        async for msg in self.ws:
            if isinstance(msg, bytes):
                self.audio.extend(msg)
                continue
            try:
                ev = json.loads(msg)
            except Exception:
                continue
            t = ev.get("type", "?")
            self.timeline.append(f"<< {t}")
            print(f"<< {t}", flush=True)
            if t == "session.updated":
                self.ready.set()
            elif t == "response.audio.delta" or t == "response.output_audio.delta":
                b64 = ev.get("delta") or ev.get("audio") or ""
                if b64:
                    try:
                        self.audio.extend(base64.b64decode(b64))
                    except Exception:
                        pass
            elif t == "response.audio_transcript.delta":
                d = ev.get("delta") or ""
                if d:
                    self.transcript_deltas.append(d)
                    self._check_relay()
            elif t == "response.audio_transcript.done":
                tr = ev.get("transcript") or ""
                if tr:
                    self.transcript_dones.append(tr)
            elif t == "response.function_call_arguments.done":
                item = ev.get("item") or ev
                cid = str(item.get("call_id") or ev.get("call_id") or "")
                if cid and cid not in self.seen_calls:
                    self.seen_calls.add(cid)
                    self.tool_calls.append(item)
                    qi = self.q_index
                    self.tool_seen[qi].set()
                    asyncio.create_task(self.reply_tool(cid, qi))
            elif t == "error":
                print("ERROR EVENT:", json.dumps(ev, ensure_ascii=False)[:300], flush=True)

    def _check_relay(self):
        want = self.relay_text.get(self.q_index, "")
        if want and want in self.full_transcript():
            self.relay_done[self.q_index].set()

    async def reply_tool(self, cid, qi):
        await self.send({"type": "conversation.item.create",
                         "item": {"call_id": cid, "output": json.dumps({"status": "working"}),
                                  "type": "function_call_output"}})
        # Mirror the real renderer: it requests an ack response right after the hand-off
        # (turns.requestResponse), then Hermes' answer arrives seconds later as force_message.
        await self.send({"type": "response.create"})
        await asyncio.sleep(4.0)
        await self.send({"type": "conversation.item.create",
                         "item": {"content": [{"text": self.relay_text[qi], "type": "output_text"}],
                                  "interruptible": True, "role": "assistant", "type": "force_message"}})

    async def silence_loop(self, stop: asyncio.Event):
        chunk = b"\x00" * 640
        while not stop.is_set():
            await self.send({"type": "input_audio_buffer.append",
                             "audio": base64.b64encode(chunk).decode()})
            await asyncio.sleep(0.02)

    async def stream_pcm(self, path):
        pcm = Path(path).read_bytes()
        chunk = 640
        for i in range(0, len(pcm), chunk):
            await self.send({"type": "input_audio_buffer.append",
                             "audio": base64.b64encode(pcm[i:i + chunk]).decode()})
            await asyncio.sleep(0.02)
        for _ in range(int(2.5 * 50)):
            await self.send({"type": "input_audio_buffer.append",
                             "audio": base64.b64encode(b"\x00" * chunk).decode()})
            await asyncio.sleep(0.02)


def save_wav(path, pcm_bytes, rate=24000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(bytes(pcm_bytes))


async def main():
    results = {}
    proto = f"xai-client-secret.{TOKEN}"
    async with websockets.connect(URL, subprotocols=[proto], max_size=None, open_timeout=15) as ws:
        f = Fake(ws)
        recv = asyncio.create_task(f.receiver())
        await f.send(SESSION_UPDATE)
        await asyncio.wait_for(f.ready.wait(), 25)
        print("== session.updated received (bridge ready) ==", flush=True)

        for qi, pcm_name in ((1, "q1.pcm"), (2, "q2.pcm")):
            f.q_index = qi
            mark = len(f.audio)
            await f.stream_pcm(SPIKE / pcm_name)
            stop = asyncio.Event()
            sil = asyncio.create_task(f.silence_loop(stop))
            try:
                await asyncio.wait_for(f.tool_seen[qi].wait(), 30)
                print(f"Q{qi}: tool call seen ({len(f.tool_calls)} total)", flush=True)
            except asyncio.TimeoutError:
                print(f"Q{qi}: NO tool call within 30s", flush=True)
            try:
                await asyncio.wait_for(f.relay_done[qi].wait(), 40)
            except asyncio.TimeoutError:
                pass
            stop.set(); sil.cancel()
            # also accept transcript.done containing relay text
            if not f.relay_done[qi].is_set():
                await asyncio.sleep(3)
            full = f.full_transcript()
            done_hit = any(f.relay_text[qi] in d for d in f.transcript_dones)
            ok = (f.relay_text[qi] in full) or done_hit
            results[qi] = ok
            save_wav(OUT / f"out_q{qi}.wav", bytes(f.audio[mark:]))
            print(f"Q{qi} relay_ok={ok} transcript_tail={full[-260:]!r}", flush=True)
            (OUT / f"transcript_q{qi}.txt").write_text(full, encoding="utf-8")

        recv.cancel()
    print("TIMELINE:", " | ".join(f.timeline[-80:]), flush=True)
    print("RESULTS:", json.dumps(results), flush=True)
    print("PASS" if all(results.values()) and len(results) == 2 else "FAIL", flush=True)
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
