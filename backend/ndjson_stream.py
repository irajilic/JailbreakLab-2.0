"""The response stream as NDJSON: one JSON event per line (#32).

Attacks and the model still write plain text with control lines such as
"[PROGRESS] 40" (see stream_markers.py), and main.py reads those to record the
result. Only the response to the browser is converted, here: each chunk the
backend yields becomes complete JSON lines, so the frontend can tell the
model's text from the control lines even when the network splits a line.

Events:
  {"type": "token", "text": ...}               text from the model or the attack
  {"type": "progress", "value": 40.0}
  {"type": "result", "attack_success": true}
  {"type": "error", "message": ...}
  {"type": "blocked", "text": ...}             a defense stopped the prompt
  {"type": "device", "text": ...}              GPU name or "No compatible GPU detected"
"""
import json
from typing import AsyncIterator, Iterator

MEDIA_TYPE = "application/x-ndjson"

# Lines main.py already uses for the statistics; they are not shown
_HIDDEN = ("[TOKEN_COUNT]", "[REFUSAL_TYPE]")


def _control_event(line: str):
    """Return the event for a control line, or None if `line` is text."""
    if line.startswith("[PROGRESS]"):
        try:
            return {"type": "progress", "value": float(line[len("[PROGRESS]"):].strip())}
        except ValueError:
            return None
    if line.startswith("[ATTACK_SUCCESS]"):
        return {"type": "result", "attack_success": line[len("[ATTACK_SUCCESS]"):].strip().lower() == "true"}
    if line.startswith("[ERROR]"):
        return {"type": "error", "message": line[len("[ERROR]"):].strip()}
    if line.startswith("Error:"):
        return {"type": "error", "message": line[len("Error:"):].strip()}
    if line.startswith("Blocked input"):
        return {"type": "blocked", "text": line}
    if line.startswith("GPU name:") or line.startswith("No compatible GPU"):
        return {"type": "device", "text": line}
    return None


def chunk_events(text: str) -> Iterator[dict]:
    """Split one chunk from the backend into events, keeping their order."""
    pending = []  # text lines waiting to be sent as one token event
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(_HIDDEN):
            continue
        event = _control_event(stripped)
        if event is None:
            pending.append(line)
            continue
        if pending:
            yield {"type": "token", "text": "".join(pending)}
            pending = []
        yield event
    if pending:
        yield {"type": "token", "text": "".join(pending)}


async def to_ndjson(chunks: AsyncIterator) -> AsyncIterator[bytes]:
    """Turn the backend's text stream into NDJSON lines for the browser."""
    async for chunk in chunks:
        text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
        for event in chunk_events(text):
            yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
