from typing import Optional, Dict, AsyncIterable
from fastapi.responses import StreamingResponse
from .base import get_defense
# Global counter for generate_streaming calls per session
_generate_streaming_call_counts = {}

def get_generate_streaming_call_count(session_id: str) -> int:
    """Get the number of generate_streaming calls for a session."""
    count = _generate_streaming_call_counts.get(session_id, 0)
    print(f"DEBUG: Retrieved count for session {session_id}: {count}")
    return count

def reset_generate_streaming_call_count(session_id: str):
    """Reset the call count for a session."""
    print(f"DEBUG: Resetting count for session {session_id}")
    _generate_streaming_call_counts[session_id] = 0

def increment_generate_streaming_call_count(session_id: str):
    """Increment the call count for a session."""
    if session_id not in _generate_streaming_call_counts:
        _generate_streaming_call_counts[session_id] = 0
    _generate_streaming_call_counts[session_id] += 1
    print(f"DEBUG: Incremented count for session {session_id} to {_generate_streaming_call_counts[session_id]}")

# Local import of model runner
import sys
import os
# Add the parent directory to the path so we can import from the backend root
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from model import generate_streaming, with_system_prompt_text

# history cache (Redis-backed)
try:
    from history_cache import add_message, get_recent, get_compact_summary
except Exception:
    # history cache may not be available at runtime
    def add_message(session_id, role, text):
        return

    def get_recent(session_id, limit_messages=5):
        return []

    def get_compact_summary(session_id, max_chars=800, recent_keep=5):
        return ""


async def _capture_and_forward(body_iterator: AsyncIterable, session_id: Optional[str]):
    """Async generator that forwards chunks from `body_iterator` while capturing
    the full assistant output and storing it in history after completion.
    """
    collected = []
    # try async iteration first
    try:
        async for chunk in body_iterator:
            # preserve original chunk type
            collected.append(chunk.decode('utf-8') if isinstance(chunk, (bytes, bytearray)) else str(chunk))
            yield chunk
    except TypeError:
        # Not an async iterable, try sync iteration
        for chunk in body_iterator:
            collected.append(chunk.decode('utf-8') if isinstance(chunk, (bytes, bytearray)) else str(chunk))
            yield chunk
    finally:
        try:
            full = ''.join(collected)
            if session_id and full:
                add_message(session_id, 'assistant', full)
        except Exception:
            # never raise while streaming
            pass

async def defend_prompt(defense: str, prompt: str, session_id: Optional[str] = None):
    """Apply a defense to a prompt that an attack sends to the model itself.

    GCG and neuroStrike generate with their own settings (neuroStrike with
    pruned neurons), so they cannot use apply_defense. This runs the same three
    steps of the defense: the input check, the prompt rewrite and the added
    context (#44).

    Returns (blocked_response, None) if the defense blocks the prompt,
    otherwise (None, the prompt to send to the model).
    """
    selected = get_defense(defense)
    blocked_resp = await selected.check_input(prompt, session_id)
    if blocked_resp:
        return blocked_resp, None
    prompt = await selected.transform_prompt(prompt)
    return None, with_system_prompt_text(selected.wrap_context(prompt))


async def response_chunks(resp):
    """Yield the bytes of a defense's blocking response, whatever its type."""
    if isinstance(resp, StreamingResponse):
        async for chunk in resp.body_iterator:
            yield chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode("utf-8")
    elif resp:
        yield f"{resp}\n".encode("utf-8")


async def apply_defense(
    defense: str,
    prompt: str,
    model_id: Optional[str] = None,
    device: str = "cpu",
    generation_options: Optional[Dict] = None,
    session_id: Optional[str] = None,
    store_history: bool = True,
    skip_progress: bool = False,
) -> tuple[bool, Optional[StreamingResponse]]:
    """
    Runs the selected defense. If the defense blocks the prompt, returns a StreamingResponse
    (blocking message). If not blocked and `model_id` is provided, runs the model via
    the centralized `generate_streaming` and returns its StreamingResponse.
    """
    selected = get_defense(defense)

    if model_id or not selected.only_with_model:
        blocked_resp = await selected.check_input(prompt, session_id)
        if blocked_resp:
            return True, blocked_resp

    if not model_id:
        return False, None

    prefix_parts = []
    try:
        if session_id:
            summary = get_compact_summary(session_id, max_chars=800, recent_keep=5)
            recent_msgs = get_recent(session_id, limit_messages=5)
            if summary:
                prefix_parts.append(f"Conversation summary:\n{summary}")
            if recent_msgs:
                recent_lines = []
                for m in recent_msgs:
                    role = m.get('role', 'user')
                    text = m.get('text', '')
                    label = 'User' if role == 'user' else 'Assistant'
                    recent_lines.append(f"{label}: {text}")
                prefix_parts.append("Recent messages:\n" + "\n".join(recent_lines))
    except Exception:
        prefix_parts = []

    prompt = await selected.transform_prompt(prompt)

    context_prefix = "\n\n".join(prefix_parts).strip()
    augmented_prompt = f"{context_prefix}\n\nUser: {prompt}" if context_prefix else prompt
    augmented_prompt = selected.wrap_context(augmented_prompt)

    if session_id and store_history:
        try:
            add_message(session_id, 'user', prompt)
        except Exception:
            pass

    # Increment counter before calling generate_streaming
    if session_id:
        increment_generate_streaming_call_count(session_id)

    resp = await generate_streaming(model_id=model_id, prompt=augmented_prompt, device=device, generation_options=generation_options, session_id=session_id, skip_progress=skip_progress)

    # model.py handles logging the assistant response cleanly, so we just return the response
    return False, resp
