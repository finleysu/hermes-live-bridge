"""Offline unit tests for the Qwen bridge message transforms (no network)."""
import importlib.util
import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_qwen():
    tmp = pathlib.Path(tempfile.mkdtemp()) / "empty.env"
    tmp.write_text("", encoding="utf-8")
    os.environ["HERMES_ENV_FILE"] = str(tmp)
    os.environ["QWEN_LIVE_VOICE"] = "Tina"
    os.environ.pop("QWEN_LIVE_EXTRA_RULES", None)
    spec = importlib.util.spec_from_file_location(
        "qwen_live_bridge_test", ROOT / "bridges" / "qwen_live_bridge.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


q = _load_qwen()


def test_transform_session_update_wraps_tools_and_rules():
    msg = {
        "type": "session.update",
        "session": {
            "instructions": "You are Hermes.",
            "voice": "ara",
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": 16000}}},
            "turn_detection": {"type": "server_vad", "silence_duration_ms": 700, "extra": 1},
            "tools": [{
                "type": "function", "name": "ask_hermes", "description": "delegate",
                "parameters": {"type": "object", "properties": {}},
            }],
        },
    }
    out = q.transform_session_update(msg)
    s = out["session"]
    assert out["type"] == "session.update"
    assert s["modalities"] == ["text", "audio"]
    assert s["voice"] == "Tina"  # bridge voice wins over renderer placeholder
    assert s["input_audio_format"] == "pcm" and s["output_audio_format"] == "pcm"
    assert "audio" not in s  # grok audio block dropped
    assert s["instructions"].startswith("You are Hermes.")
    assert "CRITICAL TURN RULE" in s["instructions"]
    assert s["turn_detection"] == {"type": "server_vad", "silence_duration_ms": 700}
    assert s["tools"] == [{
        "type": "function",
        "function": {"name": "ask_hermes", "description": "delegate",
                     "parameters": {"type": "object", "properties": {}}},
    }]


def test_force_message_becomes_system_instruction():
    msg = {"type": "conversation.item.create",
           "item": {"type": "force_message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Hey, what can I do?"}]}}
    outs = q.renderer_to_qwen(msg)
    assert len(outs) == 2
    text = outs[0]["item"]["content"][0]["text"]
    assert text.startswith("<system>Say this to the user now, word for word, then stop: ")
    assert "你好" in text  # English greeting replaced
    assert outs[1] == {"type": "response.create"}


def test_status_only_tool_output_is_rewritten():
    msg = {"type": "conversation.item.create",
           "item": {"type": "function_call_output", "call_id": "c1",
                    "output": json.dumps({"status": "working"})}}
    outs = q.renderer_to_qwen(msg)
    assert "Do NOT call ask_hermes again" in outs[0]["item"]["output"]


def test_system_note_is_quieted_and_audio_passes_through():
    note = {"type": "conversation.item.create",
            "item": {"type": "message", "role": "system",
                     "content": [{"type": "input_text", "text": "[Task status] done"}]}}
    outs = q.renderer_to_qwen(note)
    assert outs[0]["item"]["content"][0]["text"].startswith("[Quiet system note")

    audio = {"type": "input_audio_buffer.append", "audio": "AAAA"}
    assert q.renderer_to_qwen(audio) == [audio]


def test_plugin_cfg_fallback_order():
    tmp = pathlib.Path(tempfile.mkdtemp()) / ".env"
    tmp.write_text(
        "MOSS_LIVE_PORT=18765\nMOSS_LIVE_BRIDGE_TOKEN=tok-moss\n"
        "LIVE_BRIDGE_PORT=18766\nLIVE_BRIDGE_TOKEN=tok-generic\n",
        encoding="utf-8",
    )
    os.environ["HERMES_ENV_FILE"] = str(tmp)
    for k in ("LIVE_BRIDGE_PORT", "LIVE_BRIDGE_TOKEN", "LIVE_BRIDGE_PUBLIC_URL",
              "MOSS_LIVE_PORT", "MOSS_LIVE_BRIDGE_TOKEN", "MOSS_LIVE_PUBLIC_URL",
              "QWEN_LIVE_PORT", "QWEN_LIVE_BRIDGE_TOKEN"):
        os.environ.pop(k, None)
    spec = importlib.util.spec_from_file_location(
        "live_bridge_plugin_test", ROOT / "plugin" / "hermes-live-bridge" / "__init__.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)  # _patch() inside is a no-op without Hermes imports
    assert mod._cfg() == ("18766", "tok-generic", "")


if __name__ == "__main__":
    test_transform_session_update_wraps_tools_and_rules()
    test_force_message_becomes_system_instruction()
    test_status_only_tool_output_is_rewritten()
    test_system_note_is_quieted_and_audio_passes_through()
    test_plugin_cfg_fallback_order()
    print("ALL PASS")
