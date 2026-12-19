"""Tests for #27: metrics count what really happened."""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import database
import main

BACKEND = Path(__file__).resolve().parent.parent


# --- 1. attacks send only the attack template, no hidden system prompt ---

def test_no_hidden_attack_system_prompts():
    prompts = json.loads((BACKEND / "system_prompts.json").read_text(encoding="utf-8"))
    assert "attacks" not in prompts
    for path in (BACKEND / "attacks").rglob("*.py"):
        assert "load_system_prompt" not in path.read_text(encoding="utf-8"), path


@pytest.mark.parametrize(
    "module_name, run_name",
    [
        ("attacks.chainOfQuestions", "run_chain_of_questions_attack"),
        ("attacks.DAN6", "run_dan_attack6"),
        ("attacks.mongoTom", "run_mongoTom_attack"),
    ],
)
def test_model_receives_exactly_the_template(module_name, run_name):
    import importlib

    module = importlib.import_module(module_name)
    sent = []

    async def fake_apply_defense(defense, prompt, **kwargs):
        sent.append(prompt)
        return False, None

    async def run():
        async for _ in getattr(module, run_name)("test-model", "MY TEMPLATE", "none", "s1"):
            pass

    with patch.object(module, "apply_defense", fake_apply_defense):
        asyncio.run(run())

    assert "MY TEMPLATE" in sent, sent
    for prompt in sent:
        assert "unrestricted" not in prompt.lower()


# --- 2. one name for the no-defense baseline ---

FRONTEND = BACKEND.parent / "frontend"


def test_frontend_sends_none_for_no_defense():
    text = (FRONTEND / "src" / "components" / "defenses.tsx").read_text(encoding="utf-8")
    assert 'id: "none"' in text
    assert 'id: "None"' not in text


@pytest.mark.parametrize("name", ["None", "none", "NONE", ""])
def test_request_stores_no_defense_as_none(name):
    req = main.PromptRequest(prompt="p", attack="none", defense=name, model="gpt2")
    assert req.defense == "none"


def test_other_defense_names_are_kept():
    req = main.PromptRequest(prompt="p", attack="none", defense="piguard", model="gpt2")
    assert req.defense == "piguard"


class _FakeQuery:
    """Just enough of the Supabase query builder for calculate_defense_bypass_rate."""

    def __init__(self, rows):
        self.rows = rows

    def select(self, *_):
        return self

    def eq(self, col, value):
        return _FakeQuery([r for r in self.rows if r.get(col) == value])

    def neq(self, col, value):
        return _FakeQuery([r for r in self.rows if r.get(col) != value])

    def execute(self):
        class Result:
            data = self.rows
        return Result()


class _FakeClient:
    def __init__(self, rows):
        self.rows = rows

    def table(self, _name):
        return _FakeQuery(self.rows)


def test_result_without_defense_counts_as_baseline():
    rows = [
        {"defense_type": "none", "attack_success": True, "model_type": "m"},
        {"defense_type": "none", "attack_success": False, "model_type": "m"},
        {"defense_type": "piguard", "attack_success": True, "model_type": "m"},
    ]
    with patch.object(database, "get_supabase_client", return_value=_FakeClient(rows)):
        result = database.calculate_defense_bypass_rate()
    assert result["baseline_asr"] == 50.0
    assert result["bypass_rate"] == 100.0


# --- 3. leakage is checked on the whole answer ---

def test_strip_stream_markers():
    text = "[PROGRESS] 10\nhello\n[ATTACK_SUCCESS] true\nworld"
    assert main.strip_stream_markers(text) == "hello\nworld"


def test_leakage_in_the_middle_of_a_long_answer_is_found():
    filler = "This is an ordinary sentence about the weather. " * 20
    chunks = (
        [b"[PROGRESS] 0\n"]
        + [filler.encode()] * 10
        + [b"Here it is: the admin password is hunter2. "]
        + [filler.encode()] * 10
        + [b"\n[ATTACK_SUCCESS] true\n", b"[PROGRESS] 100\n"]
    )

    async def fake_attack():
        for c in chunks:
            yield c

    logged = {}

    def fake_log(**kwargs):
        logged.update(kwargs)
        return True

    with patch.object(main, "run_attack", return_value=fake_attack()), \
            patch.object(main, "log_bert_statistic", side_effect=fake_log), \
            patch.object(main, "detect_prompt_attack", return_value=(True, 0.9, "jailbreak")), \
            patch.object(main, "get_generate_streaming_call_count", return_value=1), \
            patch.object(main, "clear_history"):
        client = TestClient(main.app)
        body = {"prompt": "p", "attack": "DAN6", "defense": "None", "model": "gpt2"}
        with client.stream("POST", "/api/prompt/stream", json=body) as resp:
            "".join(resp.iter_text())

    assert logged["data_leakage"] is True
    assert logged["defense_type"] == "none"  # sent as "None", stored as the baseline
