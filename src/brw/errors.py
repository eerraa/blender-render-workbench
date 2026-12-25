"""Failure texts for MCP callers: the cause first, then what helps to look further.

The CLI and the Python SDK keep raising and printing the original exceptions. The MCP server needs its own
wording because the MCP SDK forwards only `ToolError` text and hides every other exception from the client.
"""

from __future__ import annotations

import ast
import logging
import re
import traceback
from pathlib import Path

from .live_client import LiveBridgeError

logger = logging.getLogger("brw")

PACKAGE_DIR = Path(__file__).resolve().parent
MAX_INLINE_LOG_CHARS = 12_000

# Types brw raises on purpose, with a message written for the caller.
_DELIBERATE_TYPES = (
    ValueError,
    FileNotFoundError,
    FileExistsError,
    KeyError,
    RuntimeError,
    TimeoutError,
    PermissionError,
    LiveBridgeError,
)
_LIVE_TOKEN_RE = re.compile(r"(?<![0-9A-Za-z])[0-9a-f]{64}(?![0-9A-Za-z])")
_LOG_ERROR_RE = re.compile(
    r"\b(?:error|fatal|exception(?:_\w+)?|segmentation fault|out of memory)\b", re.IGNORECASE
)
# Blender's closing remark after a script error, and warnings such as a missing GPU library on a healthy PC.
_LOG_NOISE_RE = re.compile(r"^Error: script failed, file:|\bwarning\b", re.IGNORECASE)


class BlenderRenderError(RuntimeError):
    """Headless Blender ended without a render report. `str()` stays the plain SDK/CLI message."""

    def __init__(self, message: str, *, reason: str, exit_code: int) -> None:
        super().__init__(message)
        self.reason = reason
        self.exit_code = exit_code
        self.log_text = ""
        self.log_path: Path | None = None


class BlenderRenderTimeoutError(TimeoutError):
    """Headless Blender was stopped at `render_timeout_sec`."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.log_text = ""
        self.log_path: Path | None = None


def redact(text: str) -> str:
    """Remove anything shaped like a Live Bridge session token (`secrets.token_hex(32)`)."""
    return _LIVE_TOKEN_RE.sub("[redacted]", text)


def render_failure_reason(log_text: str, exit_code: int) -> str:
    """Pick the one line of a Blender log that names the failure."""
    lines = log_text.splitlines()

    # `--python-exit-code 1` turns an uncaught script exception into exit code 1.
    if exit_code == 1:
        starts = [i for i, ln in enumerate(lines) if ln.startswith("Traceback (most recent call last):")]
        if starts:
            message: list[str] = []
            for line in lines[starts[-1] + 1 :]:
                if message and not line.strip():
                    break
                if message or (line.strip() and not line[0].isspace()):
                    message.append(line.rstrip())
            if message:
                return _unquote_key_error("\n".join(message))

    for line in reversed(lines):
        if _LOG_ERROR_RE.search(line) and not _LOG_NOISE_RE.search(line):
            return line.strip()
    return "Blender stopped without naming an error"


def _unquote_key_error(text: str) -> str:
    kind, sep, rest = text.partition(": ")
    if sep and kind == "KeyError":
        try:
            value = ast.literal_eval(rest)
        except (ValueError, SyntaxError):
            return text
        if isinstance(value, str):
            return f"{kind}: {value}"
    return text


def _message(exc: BaseException) -> str:
    # str(KeyError("text")) is repr("text"), which wraps a readable message in quotes.
    if isinstance(exc, KeyError) and len(exc.args) == 1 and isinstance(exc.args[0], str):
        return exc.args[0]
    return str(exc)


def _is_deliberate(exc: BaseException) -> bool:
    """True when brw itself raised `exc` with a message meant for the caller."""
    if type(exc) not in _DELIBERATE_TYPES or not _message(exc).strip():
        return False
    if isinstance(exc, OSError) and exc.errno is not None:
        return False  # raised by the operating system
    if isinstance(exc, KeyError) and " " not in _message(exc):
        return False  # a bare missing key, not a sentence
    frames = traceback.extract_tb(exc.__traceback__)
    return not frames or PACKAGE_DIR in Path(frames[-1].filename).resolve().parents


def _location(exc: BaseException) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return ""
    own = [f for f in frames if PACKAGE_DIR in Path(f.filename).resolve().parents]
    frame = (own or frames)[-1]
    return f" (at {Path(frame.filename).name}:{frame.lineno} in {frame.name})"


def _exit_code_text(code: int) -> str:
    return f"{code} (0x{code:08X})" if code > 255 else str(code)


def _describe_render_failure(exc: BlenderRenderError | BlenderRenderTimeoutError) -> str:
    if isinstance(exc, BlenderRenderError):
        head = [f"Blender render failed: {exc.reason}", f"Blender exit code: {_exit_code_text(exc.exit_code)}"]
    else:
        head = [str(exc)]

    log = exc.log_text.strip()
    head.append(f"Full Blender log: {exc.log_path}" if exc.log_path else "The Blender log could not be saved.")
    if not log:
        return "\n".join([*head, "Blender wrote no log output."])
    if len(log) > MAX_INLINE_LOG_CHARS:
        title = f"--- BLENDER LOG (last {MAX_INLINE_LOG_CHARS} of {len(log)} characters) ---"
        log = log[-MAX_INLINE_LOG_CHARS:]
    else:
        title = "--- BLENDER LOG ---"
    return "\n".join([*head, title, log])


def report_failure(exc: Exception, action: str) -> str:
    """Return the text an MCP caller sees for `exc`; log the traceback of an unexpected one to stderr."""
    if isinstance(exc, (BlenderRenderError, BlenderRenderTimeoutError)):
        return redact(_describe_render_failure(exc))

    text = _message(exc).strip()
    if not _is_deliberate(exc):
        text = f"{type(exc).__name__}: {text or 'no message'}{_location(exc)}"
        trace = "".join(traceback.format_exception(exc))
        logger.error("Unexpected failure in %s\n%s", action, redact(trace))
    return redact("\n".join([text, *getattr(exc, "__notes__", [])]))
