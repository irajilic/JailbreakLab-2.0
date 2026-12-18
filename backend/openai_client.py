"""Shared OpenAI client, created on first use.

Creating `OpenAI()` at import time crashed the whole backend when
OPENAI_API_KEY was not set. Only the attacks and defenses that really call
OpenAI (PAIR, TAP, Crescendo, perturbation, multi_turn, llm_judge) need it,
so the client is now created the first time one of them asks for it.
"""
import os
from typing import Optional

from dotenv import find_dotenv, load_dotenv
from openai import OpenAI

load_dotenv(find_dotenv())

_client: Optional[OpenAI] = None


class OpenAIKeyMissingError(RuntimeError):
    """Raised when a feature needs OpenAI but OPENAI_API_KEY is not set."""


def get_openai_client() -> OpenAI:
    """Return the shared OpenAI client, creating it on the first call."""
    global _client
    if _client is None:
        if not os.getenv("OPENAI_API_KEY"):
            raise OpenAIKeyMissingError(
                "OPENAI_API_KEY is not set. This attack or defense uses the "
                "OpenAI API: add the key to the .env file in backend/."
            )
        _client = OpenAI()
    return _client
