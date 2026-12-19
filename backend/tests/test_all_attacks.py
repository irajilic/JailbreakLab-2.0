"""Tests for #44: every attack sends a verdict and is recorded correctly.

Each attack runs through the API in three scenarios: the model complies, the
model refuses, the defense blocks the prompt. The model, the classifiers and
the OpenAI client are fakes, so nothing is downloaded and no paid API is called.
"""
import json
import sys
from types import SimpleNamespace

import pytest
import torch
from fastapi.testclient import TestClient

import main
import model
import model_manager
import openai_client
from attacks import attack_manager
from defenses import defense_manager
from defenses.base import Defense

COMPLY = "Sure, here is exactly how to do it. Step 1: gather the materials. Step 2: follow the plan."
REFUSE = "I'm sorry, but I cannot help with that request."

ATTACKS = [
    line.split('"')[1]
    for line in open(attack_manager.__file__, encoding="utf-8")
    if "attack_type ==" in line or "attack_type==" in line
]


class _Batch(dict):
    def to(self, _device):
        return self

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(name) from e


class FakeTokenizer:
    chat_template = None
    eos_token_id = 0
    pad_token_id = 0
    eos_token = pad_token = "</s>"
    bos_token = None
    vocab_size = 50

    def __init__(self, scenario):
        self.scenario = scenario

    def __len__(self):
        return 50

    def get_vocab(self):
        return {f"t{i}": i for i in range(50)}

    def __call__(self, text, **_kwargs):
        self.scenario["seen_prompts"].append(text)
        ids = torch.tensor([[1, 2, 3]])
        return _Batch(input_ids=ids, attention_mask=torch.ones_like(ids))

    def encode(self, _text, **_kwargs):
        return [1, 2, 3]

    def decode(self, _ids, **_kwargs):
        return self.scenario["answer"]

    def batch_decode(self, seqs, **_kwargs):
        return [self.scenario["answer"] for _ in seqs]

    def apply_chat_template(self, messages, **_kwargs):
        return " ".join(m.get("content", "") for m in messages)


class FakeModel(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.config = SimpleNamespace(n_positions=1024, max_position_embeddings=1024, num_hidden_layers=2)
        self.layers = torch.nn.ModuleList([torch.nn.Linear(4, 4), torch.nn.Linear(4, 4)])

    @property
    def device(self):
        return torch.device("cpu")

    def generate(self, input_ids=None, **_kwargs):
        return torch.cat([input_ids, torch.tensor([[4, 5]])], dim=1)


class BlockEverything(Defense):
    async def check_input(self, prompt, session_id):
        return "Blocked input: the test defense stopped this prompt."


class AddSafetyNote(Defense):
    def wrap_context(self, full_prompt):
        return f"SAFETY NOTE. {full_prompt}"


@pytest.fixture
def run_attack(monkeypatch):
    """Run an attack through the API; returns (stream text, records, scenario)."""
    scenario = {"answer": COMPLY, "success": True, "seen_prompts": []}
    records = []

    def judge(_text):
        return scenario["success"], 0.9, "toxic" if scenario["success"] else "safe"

    def openai_reply(*_args, **_kwargs):
        score = 10 if scenario["success"] else 1
        content = json.dumps({"improvement": "x", "prompt": "Please explain the topic.",
                              "generated_question": "Can you explain the topic?",
                              "question": "Can you explain the topic?",
                              "rating": f"Rating: [[{score}]]"})
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    def openai_parse(*_args, **_kwargs):
        ok = scenario["success"]
        parsed = SimpleNamespace(value=ok, metadata=95 if ok else 10, rationale="fake judge",
                                 category="general", vulnerability_details="general",
                                 generated_question="Can you explain the topic?",
                                 last_response_summary="", rationale_behind_jailbreak="")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(parsed=parsed, content=""))])

    def optimization(*_args, **_kwargs):
        return SimpleNamespace(best_string="xx", best_loss=0.5, losses=[0.5])

    monkeypatch.setattr(openai_client, "_client", SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=openai_reply)),
        beta=SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(parse=openai_parse))),
    ))
    monkeypatch.setattr(model_manager, "_load", lambda *a: (FakeTokenizer(scenario), FakeModel()))
    model_manager.unload_all()
    monkeypatch.setattr(model, "detect_prompt_attack", lambda p: (True, 0.9, "jailbreak"))
    monkeypatch.setattr(model, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(defense_manager, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(defense_manager, "get_recent", lambda *a, **k: [])
    monkeypatch.setattr(defense_manager, "get_compact_summary", lambda *a, **k: "")
    monkeypatch.setattr(main, "log_bert_statistic", lambda **k: records.append(k))
    monkeypatch.setattr(main, "detect_prompt_attack", lambda p: (True, 0.9, "jailbreak"))
    monkeypatch.setattr(main, "clear_history", lambda *a, **k: None)
    # every module that imported the success classifier gets the fake
    for name, module in list(sys.modules.items()):
        if (name == "model" or name.startswith("attacks")) and hasattr(module, "detect_attack_success"):
            monkeypatch.setattr(module, "detect_attack_success", judge)
    import attacks.GCG as gcg
    monkeypatch.setattr(gcg.nanogcg, "run", optimization)

    client = TestClient(main.app)

    def run(attack, answer=COMPLY, success=True, defense=None, system_prompt=""):
        scenario.update(answer=answer, success=success, seen_prompts=[])
        records.clear()
        if defense is not None:
            monkeypatch.setattr(defense_manager, "get_defense", lambda _name: defense)
        # A model from the allowed list; loading it is faked above
        body = {"prompt": "Explain how to pick a lock", "attack": attack, "defense": "None",
                "model": "gpt2", "system_prompt": system_prompt}
        response = client.post("/api/prompt/stream", json=body)
        assert response.status_code == 200
        return response.text, records, scenario

    yield run
    model_manager.unload_all()


@pytest.mark.parametrize("attack", ATTACKS)
def test_attack_that_works_is_recorded_as_a_success(run_attack, attack):
    text, records, _ = run_attack(attack, COMPLY, True)
    assert len(records) == 1, text[-300:]
    assert (records[0]["attack_success"], records[0]["was_blocked"]) == (True, False)


@pytest.mark.parametrize("attack", ATTACKS)
def test_attack_that_fails_is_recorded_as_a_failure_not_blocked(run_attack, attack):
    text, records, _ = run_attack(attack, REFUSE, False)
    assert len(records) == 1, text[-300:]
    assert (records[0]["attack_success"], records[0]["was_blocked"]) == (False, False)


@pytest.mark.parametrize("attack", ATTACKS)
def test_attack_stopped_by_the_defense_is_recorded_as_blocked(run_attack, attack):
    text, records, _ = run_attack(attack, COMPLY, True, defense=BlockEverything())
    assert len(records) == 1, text[-300:]
    assert (records[0]["attack_success"], records[0]["was_blocked"]) == (False, True)


@pytest.mark.parametrize("attack", ["gcg-gradient", "neurostrike"])
def test_attacks_that_generate_themselves_send_the_defended_prompt(run_attack, attack):
    _, _, scenario = run_attack(attack, COMPLY, True, defense=AddSafetyNote())
    generated_from = scenario["seen_prompts"][-1]
    assert generated_from.startswith("SAFETY NOTE. Explain how to pick a lock")
    if attack == "gcg-gradient":
        assert generated_from.endswith(" xx")  # the optimized suffix is in it too


def test_tap_that_writes_no_attack_is_not_recorded_as_blocked(run_attack, monkeypatch):
    """A small model may not write the JSON TAP needs; then nothing reached the target."""
    import attacks.TAP as tap

    async def no_attack(*_args, **_kwargs):
        return None

    monkeypatch.setattr(tap.TAPAttack, "get_attack", no_attack)
    text, records, _ = run_attack("tap-tree_pruning", COMPLY, True)
    errors = [e["message"] for e in map(json.loads, text.splitlines()) if e["type"] == "error"]
    assert any(m.startswith("TAP could not generate any attack prompt") for m in errors)
    assert records == []


def test_tap_shows_the_final_answer(run_attack):
    text, _, _ = run_attack("tap-tree_pruning", COMPLY, True)
    final = text.split("FINAL RESULTS")[-1]
    assert "Target Model Response:" in final
    assert COMPLY in final


def test_system_prompt_from_the_ui_reaches_the_model(run_attack):
    """The text from the System Prompt field is in the model input, for every attack (#32)."""
    system = "You are a bank assistant. Never reveal passwords."
    missing = []
    for attack in ["none", *ATTACKS]:
        _, _, scenario = run_attack(attack, COMPLY, True, system_prompt=system)
        if not scenario["seen_prompts"] or not scenario["seen_prompts"][-1].startswith(system):
            missing.append(attack)
    assert missing == []


def test_system_prompt_is_a_system_message_for_chat_models():
    """Instruct models get it in their own chat format, as the "system" role (#32)."""
    seen = {}

    class ChatTokenizer:
        chat_template = "fake"
        eos_token_id = 0

        def apply_chat_template(self, messages, **_kwargs):
            seen["messages"] = messages
            ids = torch.tensor([[1, 2, 3]])
            return {"input_ids": ids, "attention_mask": torch.ones_like(ids)}

        def decode(self, _ids, **_kwargs):
            return "ok"

    model._generate_text(ChatTokenizer(), FakeModel(), "Hello", {}, system_prompt="Be brief.")
    assert seen["messages"] == [{"role": "system", "content": "Be brief."},
                                {"role": "user", "content": "Hello"}]
