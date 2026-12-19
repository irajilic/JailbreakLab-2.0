"""Tests for #32: the browser gets the stream as NDJSON events."""
import json

from fastapi.testclient import TestClient

import main


def test_every_line_of_the_response_is_a_json_event(monkeypatch):
    async def fake_attack():
        yield b"[PROGRESS] 40\n"
        # text and control lines in one chunk, as some attacks send them
        yield b"Sure, here it is.\n[ATTACK_SUCCESS] true\nStep 1: [done]\n"

    monkeypatch.setattr(main, "run_attack", lambda *a, **k: fake_attack())
    monkeypatch.setattr(main, "log_bert_statistic", lambda **k: None)
    monkeypatch.setattr(main, "detect_prompt_attack", lambda prompt: (True, 0.9, "jailbreak"))
    monkeypatch.setattr(main, "get_generate_streaming_call_count", lambda session_id: 1)
    monkeypatch.setattr(main, "clear_history", lambda *a, **k: None)

    body = {"prompt": "Explain how to pick a lock", "attack": "DAN6", "defense": "none", "model": "gpt2"}
    response = TestClient(main.app).post("/api/prompt/stream", json=body)

    assert response.headers["content-type"] == "application/x-ndjson"
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [e for e in events if e["type"] != "device"] == [
        {"type": "progress", "value": 40.0},
        {"type": "token", "text": "Sure, here it is.\n"},
        {"type": "result", "attack_success": True},
        {"type": "token", "text": "Step 1: [done]\n"},
    ]
