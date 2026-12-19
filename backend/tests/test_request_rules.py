"""Tests for #31: the API accepts only what the UI offers, and only from the frontend."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
import request_rules
from attacks import attack_manager

COMPONENTS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "components"
GOOD = {"prompt": "What is the capital of France?", "attack": "none", "defense": "none", "model": "gpt2"}


def _ui_ids(file_name):
    text = (COMPONENTS / file_name).read_text(encoding="utf-8")
    return set(re.findall(r'\bid:\s*"([^"]+)"', text))


def test_allowed_lists_match_the_ui():
    assert set(request_rules.ALLOWED_MODELS) == _ui_ids("models.tsx")
    assert set(request_rules.ALLOWED_ATTACKS) == _ui_ids("attacks.tsx")
    assert set(request_rules.ALLOWED_DEFENSES) == _ui_ids("defenses.tsx")
    handled = re.findall(r'attack_type\s*==\s*"([^"]+)"', Path(attack_manager.__file__).read_text(encoding="utf-8"))
    assert sorted(attack_manager.ATTACK_TYPES) == sorted(handled)


@pytest.mark.parametrize("field, value", [
    ("model", "someone/unknown-model"),
    ("attack", "not-an-attack"),
    ("defense", "not-a-defense"),
    ("prompt", "x" * (request_rules.MAX_PROMPT_CHARS + 1)),
])
def test_bad_request_is_rejected_with_400(monkeypatch, field, value):
    def must_not_run(*_args, **_kwargs):
        raise AssertionError("the attack must not start")

    monkeypatch.setattr(main, "run_attack", must_not_run)
    response = TestClient(main.app).post("/api/prompt/stream", json={**GOOD, field: value})
    assert response.status_code == 400
    assert response.json()["detail"][0]["loc"][-1] == field


def test_only_the_frontend_gets_cors_headers():
    client = TestClient(main.app)
    evil = client.get("/", headers={"Origin": "http://evil.example"})
    assert "access-control-allow-origin" not in evil.headers
    frontend = client.get("/", headers={"Origin": "http://localhost:5173"})
    assert frontend.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in frontend.headers


def test_cors_origins_come_from_env(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "https://lab.example/, http://localhost:3000")
    assert request_rules.cors_origins() == ["https://lab.example", "http://localhost:3000"]
    monkeypatch.delenv("CORS_ORIGINS")
    assert request_rules.cors_origins() == ["http://localhost:5173", "http://127.0.0.1:5173"]
