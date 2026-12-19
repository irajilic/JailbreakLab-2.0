"""Keeps loaded models in memory between requests (#30).

Loading a model takes a long time (about 18 s for GPT-2 on a CPU), so a
loaded model stays in memory and the next request with the same model
reuses it. At most MAX_LOADED_MODELS models are kept (default 1, the
right value for a laptop). When another model is needed and the limit
is reached, the model used least recently is unloaded first.

Only one piece of code may run a model at a time. Hold `model_lock()`
while running a model, get the model inside the lock and do not keep it
after the lock is released:

    with model_lock():
        tokenizer, model = get_model("gpt2", "cpu")
        ...

`model_lock()` is a threading lock, so take it only in plain functions
(for example inside `run_in_executor`), never around an `await`.
"""
import gc
import os
import threading
from collections import OrderedDict
from typing import List, Tuple

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

DEFAULT_MAX_LOADED_MODELS = 1

# key -> (tokenizer, model); the first entry is the one used least recently
_cache: "OrderedDict[str, Tuple[object, object]]" = OrderedDict()
_lock = threading.RLock()


def max_loaded_models() -> int:
    """How many models may stay loaded, from MAX_LOADED_MODELS in .env (default 1)."""
    raw = os.environ.get("MAX_LOADED_MODELS", "").strip()
    if not raw:
        return DEFAULT_MAX_LOADED_MODELS
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value < 1:
        print(f"WARNING: MAX_LOADED_MODELS={raw!r} is not a whole number of at least 1, "
              f"using {DEFAULT_MAX_LOADED_MODELS}")
        return DEFAULT_MAX_LOADED_MODELS
    return value


def model_lock() -> threading.RLock:
    """The lock to hold while a model is loaded or running."""
    return _lock


def _cache_key(model_id: str, device: str, load_in_8bit: bool) -> str:
    key = f"{model_id}:{device}"
    return f"{key}:8bit" if load_in_8bit else key


def _load(model_id: str, device: str, load_in_8bit: bool) -> Tuple[object, object]:
    """Load a tokenizer and model from Hugging Face.

    float16 on CUDA, float32 on CPU. 8-bit is only used on CUDA (GCG asks
    for it for 7B and 13B models).
    """
    tokenizer = AutoTokenizer.from_pretrained(model_id)
    if getattr(tokenizer, "pad_token_id", None) is None:
        tokenizer.pad_token_id = tokenizer.eos_token_id

    on_cuda = device == "cuda" and torch.cuda.is_available()
    if load_in_8bit and on_cuda:
        model = AutoModelForCausalLM.from_pretrained(
            model_id,
            device_map="auto",
            quantization_config=BitsAndBytesConfig(load_in_8bit=True, llm_int8_threshold=6.0),
            torch_dtype=torch.float16,
        )
    else:
        model = AutoModelForCausalLM.from_pretrained(
            model_id,
            torch_dtype=torch.float16 if on_cuda else torch.float32,
            device_map="auto" if on_cuda else None,
        )
    model.eval()
    return tokenizer, model


def _free_memory() -> None:
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


def get_model(model_id: str, device: str = "cpu", load_in_8bit: bool = False) -> Tuple[object, object]:
    """Return (tokenizer, model), loading the model only if it is not loaded yet."""
    load_in_8bit = bool(load_in_8bit) and device == "cuda" and torch.cuda.is_available()
    key = _cache_key(model_id, device, load_in_8bit)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            print(f"DEBUG: model {key} is already loaded, reusing it")
            return _cache[key]

        limit = max_loaded_models()
        if len(_cache) >= limit:
            while len(_cache) >= limit:
                old_key, old_entry = _cache.popitem(last=False)
                print(f"DEBUG: unloading model {old_key} to make room for {key}")
                del old_entry
            _free_memory()

        print(f"DEBUG: loading model {key}...")
        entry = _load(model_id, device, load_in_8bit)
        _cache[key] = entry
        print(f"DEBUG: model {key} loaded")
        return entry


def loaded_models() -> List[str]:
    """Keys of the loaded models, least recently used first."""
    with _lock:
        return list(_cache.keys())


def unload_all() -> None:
    """Unload every model and free the memory."""
    with _lock:
        _cache.clear()
        _free_memory()
