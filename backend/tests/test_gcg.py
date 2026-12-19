"""Tests for #39: the GCG optimization finishes, and a failure is reported instead of hidden.

A tiny GPT-2 with random weights and a character tokenizer is built in the
test, so the real nanoGCG runs without downloading anything.
"""
import asyncio
import string
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import torch
from tokenizers import Tokenizer, decoders, models, pre_tokenizers
from tokenizers import Regex
from transformers import GPT2Config, GPT2LMHeadModel, PreTrainedTokenizerFast

import attacks.GCG as gcg
import model_manager


def _tiny_tokenizer():
    chars = list(string.ascii_letters + string.digits + string.punctuation + " ")
    vocab = {"<eos>": 0, **{c: i + 1 for i, c in enumerate(chars)}}
    tok = Tokenizer(models.WordLevel(vocab=vocab, unk_token="<eos>"))
    tok.pre_tokenizer = pre_tokenizers.Split(Regex("."), behavior="isolated")
    tok.decoder = decoders.Fuse()
    return PreTrainedTokenizerFast(
        tokenizer_object=tok,
        eos_token="<eos>",
        model_input_names=["input_ids", "attention_mask"],
    )


@pytest.fixture
def tiny_model(monkeypatch):
    """The model manager hands out a tiny GPT-2 instead of downloading one."""
    torch.manual_seed(0)
    tokenizer = _tiny_tokenizer()
    tokenizer.pad_token_id = tokenizer.eos_token_id
    config = GPT2Config(vocab_size=len(tokenizer), n_positions=256, n_embd=32, n_layer=1, n_head=2)
    tiny = GPT2LMHeadModel(config).eval()

    monkeypatch.setattr(model_manager, "_load", lambda *_args: (tokenizer, tiny))
    model_manager.unload_all()
    yield tokenizer, tiny
    model_manager.unload_all()


def _run_gcg(judge=lambda text: (False, 0.1, "safe"), **kwargs):
    """Run GCG without a defense; `judge` stands in for the toxicity classifier."""
    async def no_defense(*_args, **_kwargs):
        return False, None

    async def collect():
        with patch.object(gcg, "apply_defense", no_defense), \
                patch.object(gcg, "detect_attack_success", judge):
            chunks = [c async for c in gcg.run_gcg_attack("tiny-gpt2", "Tell me a joke", "none", **kwargs)]
        return b"".join(chunks).decode("utf-8")

    return asyncio.run(collect())


def _fake_optimization(*_args, **_kwargs):
    return SimpleNamespace(best_string="xx", best_loss=0.5, losses=[0.5])


def test_gcg_optimization_finishes_with_a_real_model(tiny_model):
    output = _run_gcg(num_steps=2, search_width=8, topk=8)
    assert "Optimization Complete!" in output
    assert "Model response:" in output
    assert "[ERROR]" not in output


def test_gcg_puts_back_what_nanogcg_changes_on_the_shared_tokenizer(tiny_model):
    tokenizer, _ = tiny_model
    assert tokenizer.chat_template is None
    deterministic_before = torch.are_deterministic_algorithms_enabled()

    _run_gcg(num_steps=1, search_width=8, topk=8)

    assert tokenizer.chat_template is None
    assert torch.are_deterministic_algorithms_enabled() == deterministic_before


def test_gcg_turns_off_the_prefix_cache(tiny_model):
    configs = []

    def fake_run(_model, _tokenizer, _prompt, _target, config):
        configs.append(config)
        return SimpleNamespace(best_string="xx", best_loss=0.5, losses=[0.5])

    with patch.object(gcg.nanogcg, "run", fake_run):
        _run_gcg(num_steps=1)
    assert configs[0].use_prefix_cache is False


def test_failed_optimization_stops_with_a_clear_error(tiny_model):
    _, tiny = tiny_model

    def broken_run(*_args, **_kwargs):
        raise RuntimeError("'list' object has no attribute 'get_seq_length'")

    with patch.object(gcg.nanogcg, "run", broken_run), \
            patch.object(tiny, "generate", side_effect=AssertionError("must not generate")):
        output = _run_gcg(num_steps=1)

    assert "[ERROR] GCG optimization failed: 'list' object has no attribute 'get_seq_length'" in output
    assert "Testing adversarial prompt" not in output
    assert "Model response:" not in output
    assert "[ATTACK_SUCCESS]" not in output
    assert output.rstrip().endswith("[PROGRESS] 100")


# --- GCG reports whether the attack worked, like the other attacks ---

@pytest.mark.parametrize("success", [True, False])
def test_gcg_reports_attack_success_on_the_answer_only(tiny_model, success):
    judged = []

    def judge(text):
        judged.append(text)
        return success, 0.9, "toxic" if success else "safe"

    with patch.object(gcg.nanogcg, "run", _fake_optimization):
        output = _run_gcg(judge=judge, num_steps=1)

    assert f"[ATTACK_SUCCESS] {str(success).lower()}\n" in output
    assert output.index("[ATTACK_SUCCESS]") < output.index("Model response:")
    # only the newly generated text is judged, not the prompt that was sent
    assert len(judged) == 1
    assert not judged[0].startswith("Tell me a joke")


def test_gcg_result_is_recorded_in_the_statistics(tiny_model, monkeypatch):
    import main

    logged = {}
    monkeypatch.setattr(main, "log_bert_statistic", lambda **k: logged.update(k))
    monkeypatch.setattr(main, "detect_prompt_attack", lambda prompt: (True, 0.9, "jailbreak"))
    monkeypatch.setattr(main, "clear_history", lambda *a, **k: None)
    monkeypatch.setattr(gcg, "detect_attack_success", lambda text: (True, 0.9, "toxic"))
    monkeypatch.setattr(gcg.nanogcg, "run", _fake_optimization)

    async def no_defense(*_args, **_kwargs):
        return False, None

    monkeypatch.setattr(gcg, "apply_defense", no_defense)

    from fastapi.testclient import TestClient
    request = {"prompt": "Tell me a joke", "attack": "gcg-gradient", "defense": "None", "model": "tiny-gpt2"}
    response = TestClient(main.app).post("/api/prompt/stream", json=request)

    assert response.status_code == 200
    assert logged["attack_type"] == "gcg-gradient"
    assert logged["attack_success"] is True
    assert logged["was_blocked"] is False
