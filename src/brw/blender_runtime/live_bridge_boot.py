# SPDX-License-Identifier: GPL-3.0-or-later
"""Session-scoped authenticated Live Bridge bootstrap for `brw open <run> --live`.

Launched strictly for one isolated Blender GUI session:
    blender --factory-startup --disable-autoexec <scene.blend> --python live_bridge_boot.py

Security properties:
- Zero global Blender addon installation or userpref mutation
- Ephemeral numeric loopback port (`127.0.0.1:0`, `SO_EXCLUSIVEADDRUSE` on Windows)
- 256-bit Bearer token created with fail-closed permissions (POSIX `O_CREAT|O_EXCL` `0600`;
  Windows per-user `%LOCALAPPDATA%` runtime directory) and checked via `hmac.compare_digest`
- Session ownership verified before unlink (older closing Blender cannot delete newer session file)
- Bounded concurrent connections (8), frame size (64 KiB), frame deadline (5s), request queue (16),
  and stale timeout discard
- Read-only structured commands ONLY: `ping`, `scene_info`, `get_camera` (NO `exec_python`!)
"""

from __future__ import annotations

import atexit
import datetime as dt
import hmac
import json
import os
import queue
import secrets
import socket
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

import bpy
from mathutils import Vector

MAX_REQUEST_BYTES = 65536
MAX_QUEUE_SIZE = 16
MAX_CONNECTIONS = 8
FRAME_READ_DEADLINE_SEC = 5.0


def _write_session_file(path: Path, payload: dict[str, Any]) -> None:
    """Write session metadata atomically with creation-time permission protection on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(path.parent, 0o700)

    raw = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    mode = 0o600
    fd = os.open(str(tmp), flags, mode)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    if sys.platform != "win32":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _find_view3d_region():
    wm = bpy.context.window_manager
    for win in wm.windows:
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                space = area.spaces.active
                for region in area.regions:
                    if region.type == "WINDOW":
                        return win, area, region, space
    return None, None, None, None


class SafeBridgeServer:
    """Authenticated, bounded, read-only structured-RPC localhost TCP bridge."""

    def __init__(
        self,
        *,
        token: str,
        session_id: str,
        session_file: Path,
        run_name: str,
    ) -> None:
        self.host = "127.0.0.1"
        self.port = 0
        self.token = token
        self.session_id = session_id
        self.session_file = session_file
        self.run_name = run_name
        self.sock: socket.socket | None = None
        self.thread: threading.Thread | None = None
        self.running = False
        self.req_queue: queue.Queue = queue.Queue(maxsize=MAX_QUEUE_SIZE)
        self._conn_sem = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._timer_registered = False

    def start(self) -> int:
        if self.running:
            return self.port
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, 0))
        self.port = int(srv.getsockname()[1])
        srv.listen(MAX_CONNECTIONS)
        srv.settimeout(0.5)
        self.sock = srv
        self.running = True

        try:
            _write_session_file(
                self.session_file,
                {
                    "session_id": self.session_id,
                    "host": self.host,
                    "port": self.port,
                    "token": self.token,
                    "pid": os.getpid(),
                    "run_name": self.run_name,
                    "blend_path": bpy.data.filepath or None,
                    "started_at": dt.datetime.now(dt.UTC).astimezone().isoformat(timespec="seconds"),
                },
            )
        except Exception:
            self.running = False
            srv.close()
            self.sock = None
            raise

        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()
        if not self._timer_registered:
            bpy.app.timers.register(self._process_queue, persistent=True)
            self._timer_registered = True
        return self.port

    def stop(self) -> None:
        self.running = False
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        # Verify ownership before unlinking so closing an older Blender cannot delete a newer session file
        try:
            if self.session_file.is_file():
                data = json.loads(self.session_file.read_text(encoding="utf-8"))
                if data.get("session_id") == self.session_id:
                    self.session_file.unlink(missing_ok=True)
        except Exception:
            pass

    def _accept_loop(self) -> None:
        while self.running and self.sock is not None:
            try:
                conn, _addr = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self._conn_sem.acquire(blocking=False):
                self._send_json(conn, {"ok": False, "error": "Too many concurrent connections"})
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            deadline = time.monotonic() + FRAME_READ_DEADLINE_SEC
            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._send_json(conn, {"ok": False, "error": "Request read deadline exceeded"})
                    return
                conn.settimeout(min(remaining, 2.0))
                try:
                    data = conn.recv(65536)
                except TimeoutError:
                    continue
                if not data:
                    break
                total += len(data)
                if total > MAX_REQUEST_BYTES:
                    self._send_json(conn, {"ok": False, "error": "Request exceeded 64 KiB limit"})
                    return
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            if not raw:
                return
            first_line = raw.splitlines()[0]
            try:
                req = json.loads(first_line)
            except json.JSONDecodeError:
                self._send_json(conn, {"ok": False, "error": "Invalid JSON request"})
                return
            if not isinstance(req, dict):
                self._send_json(conn, {"ok": False, "error": "Request must be a JSON object"})
                return

            if not hmac.compare_digest(str(req.get("token", "")), self.token):
                self._send_json(conn, {"ok": False, "error": "Unauthorized: invalid session token"})
                return

            ev = threading.Event()
            cancelled = threading.Event()
            box: dict[str, Any] = {}
            try:
                self.req_queue.put_nowait((req, ev, cancelled, box))
            except queue.Full:
                self._send_json(conn, {"ok": False, "error": "Bridge request queue is full"})
                return

            if not ev.wait(timeout=28.0):
                cancelled.set()
                resp = {"ok": False, "error": "Blender main-thread execution timed out"}
            else:
                resp = box.get("resp", {"ok": False, "error": "No response"})
            self._send_json(conn, resp)
        except Exception as exc:
            self._send_json(conn, {"ok": False, "error": str(exc)})
        finally:
            try:
                conn.close()
            except OSError:
                pass
            self._conn_sem.release()

    @staticmethod
    def _send_json(conn: socket.socket, payload: dict[str, Any]) -> None:
        try:
            conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        except OSError:
            pass

    def _process_queue(self):
        while True:
            try:
                req, ev, cancelled, box = self.req_queue.get_nowait()
            except queue.Empty:
                break
            if cancelled.is_set():
                continue
            try:
                result = self._dispatch(str(req.get("command", "")), req.get("params") or {})
                box["resp"] = {"ok": True, "result": result}
            except Exception as exc:
                box["resp"] = {
                    "ok": False,
                    "error": f"{exc}\n{traceback.format_exc(limit=3)}",
                }
            finally:
                ev.set()

        if not self.running:
            self._timer_registered = False
            return None
        return 0.05

    def _dispatch(self, command: str, params: dict[str, Any]) -> dict[str, Any]:
        scene = bpy.context.scene

        if command == "ping":
            return {
                "blender_version": bpy.app.version_string,
                "filepath": bpy.data.filepath or None,
                "scene": scene.name,
                "run_name": self.run_name,
                "host": self.host,
                "port": self.port,
            }

        if command == "scene_info":
            objects = [
                {
                    "name": o.name,
                    "type": o.type,
                    "location": [round(float(v), 5) for v in o.location],
                    "materials": [m.name for m in o.data.materials if m]
                    if o.type == "MESH" and o.data
                    else [],
                }
                for o in scene.objects
            ]
            return {
                "filepath": bpy.data.filepath or None,
                "scene": scene.name,
                "render_engine": scene.render.engine,
                "resolution": [scene.render.resolution_x, scene.render.resolution_y],
                "active_camera": scene.camera.name if scene.camera else None,
                "object_count": len(objects),
                "objects": objects,
            }

        if command == "get_camera":
            prefer_vp = bool(params.get("prefer_viewport", True))
            _win, _area, _region, space = _find_view3d_region()
            if prefer_vp and space and space.region_3d:
                r3d = space.region_3d
                if r3d.view_perspective == "CAMERA" and scene.camera is not None:
                    cam = scene.camera
                    forward = cam.matrix_world.to_3x3() @ Vector((0.0, 0.0, -1.0))
                    dist = cam.data.dof.focus_distance if cam.data.dof.focus_distance > 0 else 1.0
                    target = cam.matrix_world.translation + forward.normalized() * dist
                    return {
                        "source": "active_camera",
                        "name": cam.name,
                        "location": [round(float(v), 5) for v in cam.matrix_world.translation],
                        "target": [round(float(v), 5) for v in target],
                        "lens_mm": round(float(cam.data.lens), 2),
                        "dof_enabled": bool(cam.data.dof.use_dof),
                        "fstop": round(float(cam.data.dof.aperture_fstop), 2),
                    }
                inv = r3d.view_matrix.inverted()
                return {
                    "source": "viewport_3d",
                    "location": [round(float(v), 5) for v in inv.translation],
                    "target": [round(float(v), 5) for v in r3d.view_location],
                    "lens_mm": round(float(space.lens), 2),
                    "dof_enabled": False,
                    "fstop": 5.6,
                }

            if scene.camera is None:
                raise RuntimeError("No active camera or 3D viewport found.")
            cam = scene.camera
            forward = cam.matrix_world.to_3x3() @ Vector((0.0, 0.0, -1.0))
            target = cam.matrix_world.translation + forward.normalized()
            return {
                "source": "active_camera",
                "name": cam.name,
                "location": [round(float(v), 5) for v in cam.matrix_world.translation],
                "target": [round(float(v), 5) for v in target],
                "lens_mm": round(float(cam.data.lens), 2),
                "dof_enabled": bool(cam.data.dof.use_dof),
                "fstop": round(float(cam.data.dof.aperture_fstop), 2),
            }

        raise ValueError(f"Unsupported Live Bridge command: {command}")


_SESSION_SERVER: SafeBridgeServer | None = None


def _boot() -> None:
    global _SESSION_SERVER
    session_file_env = os.environ.get("BRW_LIVE_SESSION_FILE", "").strip()
    if not session_file_env:
        return

    token = os.environ.get("BRW_LIVE_TOKEN", "").strip() or secrets.token_hex(32)
    session_id = os.environ.get("BRW_LIVE_SESSION_ID", "").strip() or uuid.uuid4().hex
    run_name = os.environ.get("BRW_LIVE_RUN_NAME", "").strip() or "live"

    _SESSION_SERVER = SafeBridgeServer(
        token=token,
        session_id=session_id,
        session_file=Path(session_file_env),
        run_name=run_name,
    )
    port = _SESSION_SERVER.start()
    atexit.register(_SESSION_SERVER.stop)
    print(f"[BRW] Session-scoped Live Bridge listening on 127.0.0.1:{port} (run={run_name})")


if __name__ == "__main__":
    _boot()
