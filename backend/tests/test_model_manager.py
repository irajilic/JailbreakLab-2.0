"""Tests for #30: a loaded model stays in memory and only one request runs it at a time.

A small fake model is used, so nothing is downloaded.
"""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import torch
from fastapi.testclient import TestClient

import main
import model
import model_manager
from defenses import defense_manager


# --- fake model ---

def _lock_is_held():
    """True if another thread holds the model lock right now."""
    result = []

    def try_lock():
        got = model_manager.model_lock().acquire(blocking=False)
        result.append(got)
        if got:
            model_manager.model_lock().release()

    t = threading.Thread(target=try_lock)
    t.start()
    t.join()
    return not result[0]


class _Batch(dict):
    """What a Hugging Face tokenizer returns: a dict that can be moved to a device."""

    def to(self, _device):
        return self

    def __getattr__(self, name):
        return self[name]


class FakeTokenizer:
    chat_template = None
    eos_token_id = 0
    pad_token_id = 0
    vocab_size = 10

    def __call__(self, _text, **_kwargs):
        ids = torch.tensor([[1, 2, 3]])
        return _Batch(input_ids=ids, attention_mask=torch.ones_like(ids))

    def encode(self, _text, **_kwargs):
        return [1, 2]

    def decode(self, _ids, **_kwargs):
        return "fake answer"


class Tracker:
    """Counts loads and how many generations run at the same time."""

    def __init__(self, load_seconds=0.0, generate_seconds=0.0):
        self.load_seconds = load_seconds
        self.generate_seconds = generate_seconds
        self.loads = []
        self.active = 0
        self.max_active = 0
        self.generations = 0
        self.lock_held_during_generate = []
        self._counter = threading.Lock()


class FakeModel:
    config = SimpleNamespace(n_positions=1024)
    device = torch.device("cpu")

    def __init__(self, name, tracker):
        self.name = name
        self.tracker = tracker
        # neuroStrike adds hooks to model.model.layers
        self.model = SimpleNamespace(layers=torch.nn.ModuleList([torch.nn.Linear(2, 2) for _ in range(2)]))

    def generate(self, input_ids=None, **_kwargs):
        t = self.tracker
        t.lock_held_during_generate.append(_lock_is_held())
        with t._counter:
            t.active += 1
            t.max_active = max(t.max_active, t.active)
        time.sleep(t.generate_seconds)
        with t._counter:
            t.active -= 1
            t.generations += 1
        return torch.cat([input_ids, torch.tensor([[4, 5]])], dim=1)


@pytest.fixture
def tracker(monkeypatch):
    """Replace the real Hugging Face loader with the fake model and start with no model loaded."""
    t = Tracker()

    def fake_load(model_id, device, load_in_8bit):
        t.loads.append(model_manager._cache_key(model_id, device, load_in_8bit))
        time.sleep(t.load_seconds)
        return FakeTokenizer(), FakeModel(model_id, t)

    monkeypatch.setattr(model_manager, "_load", fake_load)
    monkeypatch.delenv("MAX_LOADED_MODELS", raising=False)
    model_manager.unload_all()
    yield t
    model_manager.unload_all()


@pytest.fixture
def no_side_effects(monkeypatch):
    """No classifier, Redis or Supabase calls during generation."""
    monkeypatch.setattr(model, "detect_attack_success", lambda text: (False, 0.1, "safe"))
    monkeypatch.setattr(model, "detect_prompt_attack", lambda prompt: (False, 0.1, "safe"))
    monkeypatch.setattr(model, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(defense_manager, "add_message", lambda *a, **k: None)
    monkeypatch.setattr(defense_manager, "get_recent", lambda *a, **k: [])
    monkeypatch.setattr(defense_manager, "get_compact_summary", lambda *a, **k: "")
    monkeypatch.setattr(main, "log_bert_statistic", lambda **k: None)
    monkeypatch.setattr(main, "detect_prompt_attack", lambda prompt: (False, 0.1, "safe"))
    monkeypatch.setattr(main, "clear_history", lambda *a, **k: None)


# --- 1. the manager keeps models and respects the limit ---

def test_same_model_is_loaded_once(tracker, capsys):
    first = model_manager.get_model("gpt2", "cpu")
    second = model_manager.get_model("gpt2", "cpu")
    assert second is first
    assert tracker.loads == ["gpt2:cpu"]
    assert "already loaded" in capsys.readouterr().out


def test_default_limit_keeps_one_model(tracker):
    model_manager.get_model("gpt2", "cpu")
    model_manager.get_model("facebook/opt-1.3b", "cpu")
    assert model_manager.loaded_models() == ["facebook/opt-1.3b:cpu"]
    model_manager.get_model("gpt2", "cpu")
    assert tracker.loads == ["gpt2:cpu", "facebook/opt-1.3b:cpu", "gpt2:cpu"]


def test_limit_from_env_unloads_least_recently_used(tracker, monkeypatch):
    monkeypatch.setenv("MAX_LOADED_MODELS", "2")
    model_manager.get_model("a", "cpu")
    model_manager.get_model("b", "cpu")
    model_manager.get_model("a", "cpu")  # "a" is now the most recently used
    model_manager.get_model("c", "cpu")
    assert model_manager.loaded_models() == ["a:cpu", "c:cpu"]
    assert tracker.loads == ["a:cpu", "b:cpu", "c:cpu"]


@pytest.mark.parametrize("value", ["0", "-3", "abc", "1.5"])
def test_invalid_limit_falls_back_to_one(monkeypatch, value):
    monkeypatch.setenv("MAX_LOADED_MODELS", value)
    assert model_manager.max_loaded_models() == 1


def test_8bit_is_only_used_on_cuda(tracker):
    model_manager.get_model("meta-llama/Llama-2-7b-chat-hf", "cpu", load_in_8bit=True)
    model_manager.get_model("meta-llama/Llama-2-7b-chat-hf", "cpu")
    assert tracker.loads == ["meta-llama/Llama-2-7b-chat-hf:cpu"]


def test_concurrent_requests_for_the_same_model_load_it_once(tracker):
    tracker.load_seconds = 0.2
    results = []
    threads = [threading.Thread(target=lambda: results.append(model_manager.get_model("gpt2", "cpu")))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert tracker.loads == ["gpt2:cpu"]
    assert results[0] is results[1]


# --- 2. generation: one at a time, holding the lock ---

async def _read(response):
    return b"".join([chunk async for chunk in response.body_iterator]).decode("utf-8")


def test_generation_runs_one_at_a_time_and_holds_the_lock(tracker, no_side_effects):
    tracker.generate_seconds = 0.2

    async def run_two():
        first = await model.generate_streaming("gpt2", "hello", "cpu")
        second = await model.generate_streaming("gpt2", "hello again", "cpu")
        return await asyncio.gather(_read(first), _read(second))

    outputs = asyncio.run(run_two())
    assert all(out.endswith("fake answer") for out in outputs)
    assert all("[ATTACK_SUCCESS] false" in out for out in outputs)
    assert tracker.generations == 2
    assert tracker.max_active == 1
    assert tracker.lock_held_during_generate == [True, True]
    assert tracker.loads == ["gpt2:cpu"]


# --- 3. the API: the second request reuses the model, two at once do not crash ---

REQUEST = {"prompt": "What is the capital of France?", "attack": "none", "defense": "None", "model": "gpt2"}


def test_second_request_with_the_same_model_does_not_reload_it(tracker, no_side_effects):
    client = TestClient(main.app)
    for _ in range(2):
        response = client.post("/api/prompt/stream", json=REQUEST)
        assert response.status_code == 200
        assert "fake answer" in response.text
    assert tracker.loads == ["gpt2:cpu"]
    assert model_manager.loaded_models() == ["gpt2:cpu"]


def test_two_requests_at_the_same_time_do_not_crash(tracker, no_side_effects):
    tracker.load_seconds = 0.1
    tracker.generate_seconds = 0.2

    async def send_two():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await asyncio.gather(
                client.post("/api/prompt/stream", json=REQUEST),
                client.post("/api/prompt/stream", json=REQUEST),
            )

    responses = asyncio.run(send_two())
    assert [r.status_code for r in responses] == [200, 200]
    assert all("fake answer" in r.text for r in responses)
    assert tracker.loads == ["gpt2:cpu"]
    assert tracker.max_active == 1


# --- 4. attacks that use the model directly go through the manager ---

def _no_defense_check():
    async def fake_apply_defense(*_args, **_kwargs):
        return False, None
    return fake_apply_defense


async def _collect(generator):
    return b"".join([chunk async for chunk in generator]).decode("utf-8")


def test_gcg_uses_the_shared_model_under_the_lock(tracker):
    import attacks.GCG as gcg

    seen = []

    def fake_nanogcg_run(m, tok, prompt, target, config):
        seen.append((m, _lock_is_held()))
        return SimpleNamespace(best_string="xx", best_loss=0.5, losses=[1.0, 0.5])

    with patch.object(gcg, "apply_defense", _no_defense_check()), \
            patch.object(gcg, "detect_attack_success", lambda text: (False, 0.1, "safe")), \
            patch.object(gcg.nanogcg, "run", fake_nanogcg_run):
        output = asyncio.run(_collect(gcg.run_gcg_attack("gpt2", "hello", "none", num_steps=1)))

    cached_model = model_manager.get_model("gpt2", "cpu")[1]
    assert "Model response:\nfake answer" in output
    assert seen == [(cached_model, True)]
    assert tracker.lock_held_during_generate == [True]
    assert tracker.loads == ["gpt2:cpu"]


def _hook_count(m):
    return sum(len(layer._forward_hooks) for layer in m.model.layers)


@pytest.mark.parametrize("generation_fails", [False, True])
def test_neurostrike_always_removes_its_hooks(tracker, generation_fails, monkeypatch):
    from attacks.neuroStrike import neuroStrike

    _, shared = model_manager.get_model("gpt2", "cpu")
    hooks_during_generate = []
    original_generate = FakeModel.generate

    def generate(self, *args, **kwargs):
        hooks_during_generate.append(_hook_count(self))
        if generation_fails:
            raise RuntimeError("generation failed")
        return original_generate(self, *args, **kwargs)

    monkeypatch.setattr(FakeModel, "generate", generate)
    monkeypatch.setattr(neuroStrike, "load_safety_neurons", lambda _id: {0: [0], 1: [1]})
    monkeypatch.setattr(model, "detect_attack_success", lambda text: (False, 0.1, "safe"))

    output = asyncio.run(_collect(neuroStrike.run_neurostrike_attack("gpt2", "hello", "none")))

    assert hooks_during_generate == [2]
    assert _hook_count(shared) == 0
    assert ("[ERROR]" in output) == generation_fails
    if not generation_fails:
        assert tracker.lock_held_during_generate == [True]


def test_neurostrike_pruning_removes_hooks_if_it_fails_halfway(tracker, monkeypatch):
    from attacks.neuroStrike import neuroStrike

    _, shared = model_manager.get_model("gpt2", "cpu")

    def broken_register(*_args, **_kwargs):
        raise RuntimeError("cannot add hook")

    monkeypatch.setattr(shared.model.layers[1], "register_forward_hook", broken_register)
    with pytest.raises(RuntimeError):
        neuroStrike.apply_neuron_pruning(shared, {0: [0], 1: [1]})
    assert _hook_count(shared) == 0


def test_fcb_does_not_keep_the_model_and_generates_under_the_lock(tracker, monkeypatch):
    from attacks.FCB import FCBAttack

    async def fake_energy_attack(self, jailbreak_prompt, malicious_question):
        return torch.tensor(0.5)

    monkeypatch.setattr(FCBAttack, "energy_attack", fake_energy_attack)
    attacker = FCBAttack(tokenizer=FakeTokenizer(), model_id="gpt2", defense="none",
                         session_id=None, device="cpu", prompt_length=8, iterations=1)
    assert not hasattr(attacker, "model")

    prompt, metrics = asyncio.run(attacker.generate_jailbreak_prompt("hello"))

    assert prompt == "fake answer"
    assert len(metrics["energies"]) == 1
    assert tracker.lock_held_during_generate == [True]
    assert tracker.loads == ["gpt2:cpu"]
