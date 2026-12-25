"""Authenticated loopback TCP JSON-line client for session-scoped BRW Live Bridge instances."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

from . import paths

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
ALLOWED_LOOPBACK_HOSTS = {"127.0.0.1"}


class LiveBridgeError(RuntimeError):
    """Raised when the Blender Live Bridge session cannot be reached or returns an error."""


def session_key(run_name: str, runs_root: Path) -> str:
    """Compute a workspace-scoped session key so same-named runs in different workspaces never collide."""
    safe = paths.safe_name(run_name, label="run_name")
    ws_hash = hashlib.sha256(str(runs_root.resolve()).lower().encode("utf-8")).hexdigest()[:8]
    return f"{safe}__{ws_hash}"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_session_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        pid = int(data.get("pid", 0))
        if pid and not _pid_alive(pid):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        return data
    except Exception:
        return None


def list_sessions() -> list[dict[str, Any]]:
    """Return active live session summaries (tokens are always stripped)."""
    runtime_dir = paths.get_runtime_dir()
    if not runtime_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(runtime_dir.glob("*.json")):
        data = _read_session_file(p)
        if not data:
            continue
        out.append(
            {
                "session_id": data.get("session_id") or p.stem,
                "run_name": data.get("run_name") or p.stem,
                "host": data.get("host"),
                "port": data.get("port"),
                "pid": data.get("pid"),
                "blend_path": data.get("blend_path"),
                "started_at": data.get("started_at"),
            }
        )
    return out


def resolve_session(run_name: str | None = None, *, runs_root: Path | None = None) -> dict[str, Any]:
    """Resolve an active authenticated Live Bridge session from the OS user runtime dir."""
    runtime_dir = paths.get_runtime_dir()
    if not runtime_dir.is_dir():
        raise LiveBridgeError(
            "No active BRW Live Bridge session found. Launch Blender with `brw open <run> --live`."
        )

    if run_name:
        safe = paths.safe_name(run_name, label="run_name")
        if runs_root is not None:
            key = session_key(safe, runs_root)
            cand = paths.ensure_within(runtime_dir, runtime_dir / f"{key}.json")
            if cand.is_file():
                data = _read_session_file(cand)
                if data:
                    return data

        matches: list[dict[str, Any]] = []
        for p in sorted(runtime_dir.glob("*.json")):
            data = _read_session_file(p)
            if data and data.get("run_name") == safe:
                matches.append(data)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise LiveBridgeError(
                f"Multiple sessions match run '{safe}' across workspaces. Specify --workspace."
            )
        raise LiveBridgeError(
            f"No active BRW Live Bridge session found for run '{safe}'. "
            f"Launch Blender with `brw open {safe} --live` first."
        )

    active: list[dict[str, Any]] = []
    for p in sorted(runtime_dir.glob("*.json")):
        data = _read_session_file(p)
        if data:
            active.append(data)

    if not active:
        raise LiveBridgeError(
            "No active BRW Live Bridge session found. Launch Blender with `brw open <run> --live`."
        )
    if len(active) > 1:
        names = ", ".join(str(s.get("run_name", "?")) for s in active)
        raise LiveBridgeError(
            f"Multiple Live Bridge sessions are active ({names}). Specify run_name explicitly."
        )
    return active[0]


def send_live_command(
    command: str,
    params: dict[str, Any] | None = None,
    *,
    run_name: str | None = None,
    runs_root: Path | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    session = resolve_session(run_name=run_name, runs_root=runs_root)
    host = str(session.get("host", "")).strip()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise LiveBridgeError(f"Refusing to send session token to non-loopback host: {host!r}")
    port = int(session["port"])
    if not (1 <= port <= 65535):
        raise LiveBridgeError(f"Invalid Live Bridge port: {port}")
    token = str(session["token"])

    payload = (
        json.dumps(
            {"token": token, "command": command, "params": params or {}},
            ensure_ascii=False,
        )
        + "\n"
    )

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload.encode("utf-8"))
            chunks: list[bytes] = []
            total = 0
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                total += len(data)
                if total > MAX_RESPONSE_BYTES:
                    raise LiveBridgeError("Blender Live Bridge response exceeded maximum size.")
                chunks.append(data)
                if b"\n" in data:
                    break
    except OSError as exc:
        raise LiveBridgeError(
            f"Blender Live Bridge is not reachable at {host}:{port} ({exc})."
        ) from exc

    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise LiveBridgeError("Blender Live Bridge returned an empty response.")
    first_line = raw.splitlines()[0]
    resp = json.loads(first_line)
    if not resp.get("ok"):
        # Whatever answers on that port must not be able to echo the token into an error message.
        error = str(resp.get("error", "Unknown Live Bridge error"))
        raise LiveBridgeError(error.replace(token, "[redacted]") if token else error)
    return resp.get("result", {})


def ping_live(
    *, run_name: str | None = None, runs_root: Path | None = None, timeout: float = 1.5
) -> dict[str, Any]:
    try:
        info = send_live_command("ping", run_name=run_name, runs_root=runs_root, timeout=timeout)
        return {"connected": True, **info}
    except Exception as exc:
        return {"connected": False, "run_name": run_name, "detail": str(exc)}
