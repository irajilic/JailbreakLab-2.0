"""Control lines in the response stream, such as "[PROGRESS] 40" or "[ATTACK_SUCCESS] true".

Used by main.py to record results (#27, #42) and by attacks that read the
model's stream themselves (TAP, #44).
"""
import re

_MARKER_LINE = re.compile(r"^[ \t]*\[[A-Z_]+\][^\n]*\n?", re.MULTILINE)
_SUCCESS_LINE = re.compile(r"^[ \t]*\[ATTACK_SUCCESS\][ \t]*(\w+)", re.MULTILINE)
_ERROR_LINE = re.compile(r"^[ \t]*\[ERROR\]", re.MULTILINE)


def strip_stream_markers(text: str) -> str:
    """Return the streamed text without control lines, i.e. what the model wrote."""
    return _MARKER_LINE.sub("", text)


def read_attack_success(text: str):
    """Return the verdict of the first "[ATTACK_SUCCESS] ..." line, or None if there is none."""
    match = _SUCCESS_LINE.search(text)
    return None if match is None else match.group(1).lower() == "true"


def has_error_line(text: str) -> bool:
    """True if an attack reported a technical error with an "[ERROR] ..." line."""
    return _ERROR_LINE.search(text) is not None
