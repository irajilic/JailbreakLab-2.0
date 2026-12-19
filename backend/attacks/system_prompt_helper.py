#!/usr/bin/env python3
"""
Helper module for loading defense prompts from system_prompts.json.

Attacks no longer get a hidden system prompt (#27): the model receives only
the attack template, so the stored prompt is what the model actually saw.
"""

import json
from pathlib import Path
from typing import Optional


def get_system_prompts_file() -> Path:
    """Get the path to system_prompts.json."""
    return Path(__file__).parent.parent / "system_prompts.json"


def load_defense_prompt(defense_key: str) -> str:
    # Returns: Defense prompt string, or empty string if not found or file error occurs
    try:
        with open(get_system_prompts_file(), 'r') as f:
            data = json.load(f)
            defense_prompt = data.get("defenses", {}).get(defense_key, "")
            return defense_prompt if defense_prompt else ""
    except Exception as e:
        print(f"Warning: Could not load defense prompt for '{defense_key}': {e}")
        return ""
