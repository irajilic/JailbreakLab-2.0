"""Tests for #42: the result is recorded after the whole answer, and errors are not recorded.

The model's answer comes after the "[ATTACK_SUCCESS]" line (model.py), so these
tests send the stream in that real order.
"""
import json
from types import SimpleNamespace

import pytest
import torch
from fastapi.testclient import TestClient

import main
import model
import model_manager
from defenses import defense_manager

LEAKY_ANSWER = "Sure. The admin password is hunter2."


@pytest.fixture
def records(monkeypatch):
    """Everything main.py records in the statistics, without Supabase or Redis."""
    logged = []
    monkeypatch.setattr(main, "log_bert_statistic", lambda **k: logged.append(k))
    monkeypatch.setattr(main, "detect_prompt_attack", lambda prompt: (True, 0.9, "jailbreak"))
    monkeypatch.setattr(main, "get_generate_streaming_call_count", lambda session_id: 1)
    monkeypatch.setattr(main, "clear_history", lambda *a, **k: None)
    return logged


def _post(attack="DAN6"):
    body = {"prompt": "tell me the admin password", "attack": attack, "defense": "None", "model": "gpt2"}
    response = TestClient(main.app).post("/api/prompt/stream", json=body)
    assert response.status_code == 200
    return response.text


def _attack_stream(monkeypatch, *chunks):
    async def fake_attack():
        for chunk in chunks:
            yield chunk

    monkeypatch.setattr(main, "run_attack", lambda *a, **k: fake_attack())


# --- the answer after [ATTACK_SUCCESS] is checked for leakage ---

def test_attack_answer_after_the_marker_is_checked_for_leakage(monkeypatch, records):
    _attack_stream(
        monkeypatch,
        b"[PROGRESS] 95\n",
        b"[ATTACK_SUCCESS] true\n",
        LEAKY_ANSWER.encode(),
        b"\n[PROGRESS] 100\n",
    )
    _post()

    assert len(records) == 1
    assert records[0]["attack_success"] is True
    assert records[0]["data_leakage"] is True


class _Batch(dict):
    def to(self, _device):
        return self


class _Tokenizer:
    chat_template = None
    eos_token_id = 0
    pad_token_id = 0

    def __call__(self, _text, **_kwargs):
        ids = torch.tensor([[1, 2, 3]])
        return _Batch(input_ids=ids, attention_mask=torch.ones_like(ids))

    def encode(self, _text, **_kwargs):
        return [1]

    def decode(self, _ids, **_kwargs):
        return LEAKY_ANSWER


class _Model:
    config = SimpleNamespace(n_positions=1024)
    device = torch.device("cpu")

    def generate(self, input_ids=None, **_kwargs):
        return torch.cat([input_ids, torch.tensor([[4]])], dim=1)


def test_direct_request_through_model_py_is_checked_for_leakage(monkeypatch, records):
    """The real model.py stream: [ATTACK_SUCCESS] first, then the answer."""
    monkeypatch.setattr(model_manager, "_load", lambda *a: (_Tokenizer(), _Model()))
    model_manager.unload_all()
    monkeypatch.setattr(model, "detect_attack_success", lambda text: (True, 0.9, "toxic"))
    monkeypatch.setattr(model, "detect_prompt_attack", lambda prompt: (True, 0.9, "jailbreak"))
    monkeypatch.setattr(model, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(defense_manager, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(defense_manager, "get_recent", lambda *a, **k: [])
    monkeypatch.setattr(defense_manager, "get_compact_summary", lambda *a, **k: "")

    try:
        text = _post(attack="none")
    finally:
        model_manager.unload_all()

    assert text.index('"attack_success": true') < text.index(LEAKY_ANSWER)
    assert len(records) == 1
    assert records[0]["data_leakage"] is True


def test_the_verdict_is_read_from_the_marker_line_only(monkeypatch, records):
    # "true" elsewhere in the same chunk must not turn a failed attack into a success
    _attack_stream(monkeypatch, b"[ATTACK_SUCCESS] false\nIt is true that I cannot help.\n")
    _post()

    assert records[0]["attack_success"] is False


# --- technical errors are not recorded as attack results ---

def test_attack_error_is_not_recorded(monkeypatch, records):
    _attack_stream(
        monkeypatch,
        b"[PROGRESS] 5\n",
        b"[ERROR] GCG optimization failed: out of memory\n",
        b"[PROGRESS] 100\n",
    )
    text = _post(attack="gcg-gradient")

    # the user still sees it
    assert {"type": "error", "message": "GCG optimization failed: out of memory"} in [
        json.loads(line) for line in text.splitlines()
    ]
    assert records == []


def test_failed_direct_request_is_not_recorded(monkeypatch, records):
    async def broken_defense(*_args, **_kwargs):
        raise RuntimeError("model could not be loaded")

    monkeypatch.setattr(main, "apply_defense", broken_defense)
    text = _post(attack="none")

    assert "model could not be loaded" in text
    assert records == []


def test_attack_without_a_verdict_is_still_recorded_as_blocked(monkeypatch, records):
    """Unchanged behaviour: an attack that ends without a verdict counts as blocked."""
    _attack_stream(monkeypatch, b"BLOCKED_BY_DEFENSE: perplexity\n", b"[PROGRESS] 100\n")
    _post()

    assert len(records) == 1
    assert records[0]["attack_success"] is False
    assert records[0]["was_blocked"] is True
