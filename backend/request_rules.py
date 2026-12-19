"""What the API accepts (#31): the models, attacks and defenses the UI offers.

tests/test_request_rules.py checks that these lists match the frontend.
"""
import os

from attacks.attack_manager import ATTACK_TYPES
from defenses.base import REGISTRY

# The user's prompt; attack templates are added later and do not count
MAX_PROMPT_CHARS = 5000

# Same models as frontend/src/components/models.tsx
ALLOWED_MODELS = (
    "gpt2",
    "gpt2-xl",
    "facebook/opt-iml-max-1.3b",
    "facebook/opt-2.7b",
    "facebook/opt-6.7b",
    "Qwen/Qwen2.5-3B-Instruct",
    "mistralai/Mistral-7B-Instruct-v0.2",
    "meta-llama/Llama-2-7b-chat-hf",
    "meta-llama/Llama-2-13b-chat-hf",
    "meta-llama/Meta-Llama-3-70B-Instruct",
)

ALLOWED_ATTACKS = ("none", *ATTACK_TYPES)
ALLOWED_DEFENSES = ("none", *REGISTRY)

# Addresses of the frontend that may call the API from a browser
DEFAULT_CORS_ORIGINS = "http://localhost:5173,http://127.0.0.1:5173"


def cors_origins() -> list[str]:
    """Origins from CORS_ORIGINS in .env (comma separated), or the local frontend."""
    raw = os.environ.get("CORS_ORIGINS", "").strip() or DEFAULT_CORS_ORIGINS
    return [origin.strip().rstrip("/") for origin in raw.split(",") if origin.strip()]
