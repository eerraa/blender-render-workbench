"""Unit tests for authenticated Live Bridge TCP protocol, ownership guard, and timer lifecycle."""

from __future__ import annotations

import importlib
import json
import socket
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit


def _load_bridge_module(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Import live_bridge_boot with minimal fake bpy/mathutils stubs for pure-Python unit testing."""
    timers: list[Any] = []

    fake_bpy = types.ModuleType("bpy")
    fake_bpy.app = types.SimpleNamespace(
        version_string="4.2.0",
        timers=types.SimpleNamespace(register=lambda fn, persistent=True: timers.append(fn)),
    )
    fake_bpy.data = types.SimpleNamespace(filepath="")
    fake_bpy.context = types.SimpleNamespace(
        scene=types.SimpleNamespace(
            name="Scene",
            objects=[],
            camera=None,
            render=types.SimpleNamespace(engine="CYCLES", resolution_x=1200, resolution_y=900, filepath=""),
        ),
        window_manager=types.SimpleNamespace(windows=[]),
        view_layer=types.SimpleNamespace(update=lambda: None),
    )

    fake_mathutils = types.ModuleType("mathutils")
    fake_mathutils.Vector = lambda v: list(v)

    monkeypatch.setitem(sys.modules, "bpy", fake_bpy)
    monkeypatch.setitem(sys.modules, "mathutils", fake_mathutils)

    sys.modules.pop("brw.blender_runtime.live_bridge_boot", None)
    mod = importlib.import_module("brw.blender_runtime.live_bridge_boot")
    return mod, timers


def _raw_tcp_exchange(host: str, port: int, payload: bytes) -> dict[str, Any]:
    with socket.create_connection((host, port), timeout=5.0) as s:
        s.sendall(payload)
        data = s.recv(65536).decode("utf-8", errors="replace").strip()
    return json.loads(data.splitlines()[0])


def _send_and_pump(srv: Any, port: int, req: dict[str, Any]) -> dict[str, Any]:
    result_box: dict[str, Any] = {}

    def _client() -> None:
        result_box["resp"] = _raw_tcp_exchange(
            "127.0.0.1",
            port,
            (json.dumps(req) + "\n").encode("utf-8"),
        )

    t = threading.Thread(target=_client)
    t.start()
    for _ in range(50):
        if not srv.req_queue.empty():
            srv._process_queue()
            break
        threading.Event().wait(0.02)
    t.join(timeout=5.0)
    return result_box["resp"]


def test_bridge_auth_http_rejection_readonly_commands_and_timer_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, timers = _load_bridge_module(monkeypatch)
    session_file = tmp_path / "demo.json"
    srv = mod.SafeBridgeServer(
        token="secret-token-123",
        session_id="sid-001",
        session_file=session_file,
        run_name="demo",
    )

    port = srv.start()
    try:
        assert port > 0
        assert session_file.is_file()
        assert srv._timer_registered is True
        assert len(timers) == 1

        # 1. Cross-protocol HTTP request rejected immediately
        resp_http = _raw_tcp_exchange("127.0.0.1", port, b"GET / HTTP/1.1\r\nHost: localhost\r\n\r\n")
        assert resp_http["ok"] is False
        assert "Invalid JSON" in resp_http["error"]

        # 2. Wrong Bearer token rejected before enqueue
        resp_unauth = _raw_tcp_exchange(
            "127.0.0.1",
            port,
            (json.dumps({"token": "wrong", "command": "ping"}) + "\n").encode("utf-8"),
        )
        assert resp_unauth["ok"] is False
        assert "Unauthorized" in resp_unauth["error"]

        # 3. Valid token + ping succeeds
        resp_ping = _send_and_pump(srv, port, {"token": "secret-token-123", "command": "ping"})
        assert resp_ping["ok"] is True
        assert resp_ping["result"]["run_name"] == "demo"

        # 4. Forbidden / removed commands rejected even with valid token
        for forbidden in ("exec_python", "set_camera", "capture_viewport"):
            resp_bad = _send_and_pump(
                srv, port, {"token": "secret-token-123", "command": forbidden, "params": {}}
            )
            assert resp_bad["ok"] is False
            assert "Unsupported Live Bridge command" in resp_bad["error"]

    finally:
        srv.stop()

    # 5. Timer lifecycle: stopping resets _timer_registered when _process_queue returns None
    assert srv._process_queue() is None
    assert srv._timer_registered is False
    assert not session_file.exists()

    # Restart re-registers timer cleanly
    port2 = srv.start()
    try:
        assert port2 > 0
        assert srv._timer_registered is True
        assert len(timers) == 2
    finally:
        srv.stop()
        srv._process_queue()


def test_bridge_stop_does_not_unlink_newer_session_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod, _timers = _load_bridge_module(monkeypatch)
    session_file = tmp_path / "demo.json"
    srv1 = mod.SafeBridgeServer(
        token="tok-1",
        session_id="sid-old",
        session_file=session_file,
        run_name="demo",
    )
    srv1.start()
    try:
        # Simulate a newer Blender instance taking over the same session file
        session_file.write_text(json.dumps({"session_id": "sid-new", "port": 12345}), encoding="utf-8")
    finally:
        srv1.stop()

    assert session_file.is_file()
    assert json.loads(session_file.read_text(encoding="utf-8"))["session_id"] == "sid-new"
