"""Unit tests: MCP failures name their cause, failed renders keep their log, launch options set locations."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import trimesh
from mcp.server.mcpserver.exceptions import ToolError

from brw import cli, config, engine, errors, jobs, live_client, mcp_server, paths

pytestmark = pytest.mark.unit

TOKEN = "ab12" * 16
CAMERA_ERROR = "KeyError: Unknown camera 'nope'. Available: front, hero"
CAMERA_LOG = """\
Blender 5.3.0
Traceback (most recent call last):
  File "render_scene.py", line 1137, in <module>
    main()
KeyError: "Unknown camera 'nope'. Available: front, hero"

Error: script failed, file: 'render_scene.py', exiting.
OBJ import took 0.31 ms

Blender quit
"""


def _call(server: Any, tool: str, args: dict[str, Any]) -> Any:
    return asyncio.run(server.call_tool(tool, args))


def _failure(server: Any, tool: str, args: dict[str, Any]) -> str:
    with pytest.raises(ToolError) as info:
        _call(server, tool, args)
    prefix = f"Error executing tool {tool}: "
    assert str(info.value).startswith(prefix)
    return str(info.value).removeprefix(prefix)


@pytest.fixture
def cube(tmp_path: Path) -> Path:
    path = tmp_path / "cube.glb"
    trimesh.Scene(trimesh.creation.box(extents=[1.0, 1.0, 1.0])).export(str(path))
    return path


def _fake_blender(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, log: str, body: str = "sys.exit(1)") -> None:
    (tmp_path / "fake_log.txt").write_text(log, encoding="utf-8")
    script = tmp_path / "fake_blender.py"
    script.write_text(
        "import sys, time\nfrom pathlib import Path\n"
        "sys.stdout.write(Path(__file__).with_name('fake_log.txt').read_text(encoding='utf-8'))\n"
        f"sys.stdout.flush()\n{body}\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper = tmp_path / "fake_blender.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake_blender.sh"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("BRW_BLENDER_BIN", str(wrapper))


def test_mcp_failures_match_the_cli(tmp_path: Path, cube: Path, capsys: pytest.CaptureFixture[str]) -> None:
    note = tmp_path / "note.txt"
    note.write_text("x", encoding="utf-8")
    missing = tmp_path / "none.step"
    engine.create_run(cube, name="cube")
    server = mcp_server.create_server()

    cases: list[tuple[str, dict[str, Any], list[str], str]] = [
        ("inspect_run", {"run_name": "gone"}, ["inspect", "gone"], "Run 'gone' not found"),
        ("create_run", {"input_path": str(missing)}, ["start", str(missing)], "Input model file not found"),
        ("create_run", {"input_path": str(note)}, ["start", str(note)], "Supported: .fbx, .glb"),
        (
            "create_run",
            {"input_path": str(cube), "profile": "studio-cleen"},
            ["start", str(cube), "--profile", "studio-cleen"],
            "Available: studio-clean, studio-dark, studio-warm",
        ),
        (
            "create_run",
            {"input_path": str(cube), "hdri": "no-such"},
            ["start", str(cube), "--hdri", "no-such"],
            "HDRI 'no-such' not found",
        ),
        ("create_run", {"input_path": str(cube), "name": "cube"}, ["start", str(cube), "--name", "cube"], "already exists"),
        (
            "set_material_group",
            {"run_name": "cube", "group": "g", "rules": [{"match": "*"}]},
            ["recipe", "cube", "--set-group", "g", "--rules", '[{"match":"*"}]'],
            "must have 'match' and 'material' keys",
        ),
        (
            "remove_assembly",
            {"run_name": "cube", "assembly_id": "primary"},
            ["remove-assembly", "cube", "primary"],
            "Cannot remove the 'primary' assembly.",
        ),
        (
            "live_status",
            {"run_name": "cube", "detail": True},
            ["live-status", "--run", "cube", "--detail"],
            "No active BRW Live Bridge session found",
        ),
    ]
    for tool, args, command, expected in cases:
        text = _failure(server, tool, args)
        assert expected in text
        capsys.readouterr()
        assert cli.main(command) == 1
        assert text == json.loads(capsys.readouterr().err)["error"]

    # str(KeyError) would wrap these two in quotes.
    assert _failure(server, "render_status", {"job_id": "nope"}) == "Render job 'nope' not found."
    assert _failure(server, "remove_assembly", {"run_name": "cube", "assembly_id": "pcb"}).startswith("Assembly 'pcb'")


def test_every_tool_reports_an_unexpected_failure_with_type_place_and_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(*_a: object, **_kw: object) -> None:
        raise TypeError(f"broken near {TOKEN}")

    for module, names in {
        engine: (
            "doctor create_run add_assembly remove_assembly get_run update_recipe set_material_rules "
            "render_run open_scene sync_live_camera"
        ),
        config: "list_profiles get_runs_dir",
        jobs.RenderJobManager: "get_status",
    }.items():
        for name in names.split():
            monkeypatch.setattr(module, name, _boom)

    sample = {"run_name": "r", "input_path": "x", "assembly_id": "a", "patch": {}, "group": "g", "rules": [], "job_id": "j"}
    server = mcp_server.create_server()
    tools = asyncio.run(server.list_tools())
    assert len(tools) == 13
    for tool in tools:
        caplog.clear()
        text = _failure(server, tool.name, {k: sample[k] for k in tool.input_schema.get("required", [])})
        assert text.startswith("TypeError: broken near [redacted] (at "), tool.name
        assert "Traceback" in caplog.text and "_boom" in caplog.text
        assert TOKEN not in caplog.text


def test_broken_files_and_bare_keys_are_locatable(cube: Path) -> None:
    created = engine.create_run(cube, name="cube")
    server = mcp_server.create_server()

    recipe = Path(created["recipe_path"])
    recipe.write_text('{"a": ', encoding="utf-8")
    text = _failure(server, "inspect_run", {"run_name": "cube"})
    assert text.startswith("JSONDecodeError: Expecting value")
    assert f"While reading {recipe}" in text

    meta = recipe.with_name("run_meta.json")
    recipe.write_text("{}", encoding="utf-8")
    meta.write_text("{}", encoding="utf-8")
    text = _failure(server, "remove_assembly", {"run_name": "cube", "assembly_id": "pcb"})
    assert text.startswith("KeyError: model_path (at engine.py:")

    cfg = paths.get_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("workspace = ", encoding="utf-8")
    assert f"While reading {cfg}" in _failure(server, "inspect_run", {"run_name": "cube"})


def test_live_token_never_reaches_the_client(caplog: pytest.LogCaptureFixture) -> None:
    listener = socket.create_server(("127.0.0.1", 0))

    def _echo() -> None:
        for _ in range(2):
            conn, _addr = listener.accept()
            with conn:
                request = conn.recv(65536).decode("utf-8")
                conn.sendall((json.dumps({"ok": False, "error": f"bad request {request}"}) + "\n").encode())

    thread = threading.Thread(target=_echo, daemon=True)
    thread.start()
    runtime = paths.get_runtime_dir()
    runtime.mkdir(parents=True)
    session = {"run_name": "cube", "host": "127.0.0.1", "port": listener.getsockname()[1], "token": TOKEN}
    (runtime / "cube.json").write_text(json.dumps(session | {"pid": os.getpid()}), encoding="utf-8")

    server = mcp_server.create_server()
    text = _failure(server, "live_status", {"run_name": "cube", "detail": True})
    assert "bad request" in text and "[redacted]" in text
    ping = live_client.ping_live(run_name="cube")
    thread.join(timeout=5)
    listener.close()
    assert "[redacted]" in ping["detail"]
    assert TOKEN not in text + json.dumps(ping) + caplog.text


def test_render_failure_reason_prefers_the_cause() -> None:
    assert errors.render_failure_reason(CAMERA_LOG, 1) == CAMERA_ERROR
    crash = "Read blend\nError   : EXCEPTION_ACCESS_VIOLATION\nAddress : 0x00007FF6\n"
    assert errors.render_failure_reason(crash, 0xC0000005) == "Error   : EXCEPTION_ACCESS_VIOLATION"
    harmless = "00:01.203  cycles | WARNING HIPEW initialization failed: Error opening HIP dynamic library\n"
    assert errors.render_failure_reason(f"Blender 5.3.0\n{harmless}\nBlender quit\n", 0) == (
        "Blender stopped without naming an error"
    )


def test_failed_render_gives_cause_first_and_keeps_the_full_log(
    tmp_path: Path, cube: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = Path(engine.create_run(cube, name="cube")["run_dir"])
    long_log = "first line\n" + "progress\n" * 3000 + CAMERA_LOG
    _fake_blender(tmp_path, monkeypatch, log=long_log)
    server = mcp_server.create_server()

    def _check(text: str) -> None:
        lines = text.splitlines()
        assert lines[0] == f"Blender render failed: {CAMERA_ERROR}"
        assert lines[1] == "Blender exit code: 1"
        kept = Path(lines[2].removeprefix("Full Blender log: "))
        assert kept.parent == run_dir / "logs"
        assert kept.read_text(encoding="utf-8") == long_log
        assert "BLENDER LOG (last" in lines[3]
        assert len(text) < errors.MAX_INLINE_LOG_CHARS + 1000

    _check(_failure(server, "render", {"run_name": "cube"}))

    manager = jobs.RenderJobManager()
    try:
        job = manager.start_job(run_name="cube", mode="preview")
        deadline = time.monotonic() + 30
        while job["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.05)
            job = manager.get_status(job["job_id"])
    finally:
        manager.shutdown_all()
    assert job["status"] == "failed"
    _check(job["error"])

    # The SDK/CLI failure stays a RuntimeError with its old text, and leaves no log behind.
    before = sorted((run_dir / "logs").iterdir())
    with pytest.raises(RuntimeError, match=r"^Blender render failed \(exit=1, elapsed=[\d.]+s\)\.\n--- BLENDER LOG ---\n"):
        engine.render_run("cube")
    assert sorted((run_dir / "logs").iterdir()) == before
    assert not list((run_dir / ".jobs").iterdir())


def test_timed_out_render_keeps_its_log_and_old_logs_are_pruned(
    tmp_path: Path, cube: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = Path(engine.create_run(cube, name="cube")["run_dir"])
    logs_dir = run_dir / "logs"
    logs_dir.mkdir()
    for i in range(engine.MAX_KEPT_FAILED_LOGS):
        (logs_dir / f"render_failed_20000101-0000{i:02d}-000000.log").write_text("old", encoding="utf-8")
    (logs_dir / "mine.txt").write_text("keep", encoding="utf-8")

    cfg = paths.get_config_path()
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("[limits]\nrender_timeout_sec = 2\n", encoding="utf-8")
    _fake_blender(tmp_path, monkeypatch, log="Sample 1/4096\n", body="time.sleep(60)")

    text = _failure(mcp_server.create_server(), "render", {"run_name": "cube"})
    assert text.startswith("Blender render exceeded timeout (2s).\nFull Blender log: ")
    assert text.endswith("Sample 1/4096")
    kept = sorted(p.name for p in logs_dir.glob("render_failed_*.log"))
    assert len(kept) == engine.MAX_KEPT_FAILED_LOGS
    assert "render_failed_20000101-000000-000000.log" not in kept
    assert (logs_dir / "mine.txt").is_file()


def test_launch_options_set_locations_without_environment(tmp_path: Path) -> None:
    """A client that passes no BRW_* variables and an empty user folder still reaches the user's folders."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    dirs = {name: tmp_path / "chosen" / name for name in ("runs", "config", "cache", "live")}
    (dirs["config"] / "profiles").mkdir(parents=True)
    (dirs["config"] / "profiles" / "mine.json").write_text("{}", encoding="utf-8")
    (dirs["cache"] / "assets").mkdir(parents=True)
    (dirs["cache"] / "assets" / "loft.exr").write_bytes(config.EXR_MAGIC)
    dirs["live"].mkdir()
    (dirs["live"] / "s.json").write_text(json.dumps({"run_name": "seen", "pid": os.getpid()}), encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()

    env = {k: v for k, v in os.environ.items() if not k.startswith(("BRW_", "XDG_"))}
    env |= dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"), str(home))
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            *("-P", "-X", "utf8", "-m", "brw.mcp_server"),
            *("--workspace", str(dirs["runs"]), "--config-dir", str(dirs["config"])),
            *("--cache-dir", str(dirs["cache"]), "--runtime-dir", str(dirs["live"])),
        ],
        env=env,
    )

    async def _run() -> tuple[Any, Any, Any]:
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return (
                await session.call_tool("catalog", {}),
                await session.call_tool("live_status", {}),
                await session.call_tool("inspect_run", {"run_name": "gone"}),
            )

    catalog, live, missing = asyncio.run(_run())
    assert "mine" in [p["name"] for p in catalog.structured_content["profiles"]]
    assert [h["filename"] for h in catalog.structured_content["hdris"]] == ["loft.exr"]
    assert [s["run_name"] for s in live.structured_content["sessions"]] == ["seen"]
    assert missing.is_error
    assert str(dirs["runs"] / "gone") in missing.content[0].text


def test_launch_options_override_environment_and_reject_unusable_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mcp_server.MCPServer, "run", lambda *_a, **_kw: None)
    config_before = paths.get_config_dir()
    mcp_server.main([])
    assert config.get_runs_dir() == (tmp_path / "_brw_runs").resolve()
    mcp_server.main(["--workspace", str(tmp_path / "other")])
    assert config.get_runs_dir() == (tmp_path / "other").resolve()
    assert paths.get_config_dir() == config_before

    a_file = tmp_path / "file.txt"
    a_file.write_text("x", encoding="utf-8")
    for bad in ("", "runs", "%LOCALAPPDATA%/brw", str(a_file)):
        with pytest.raises(SystemExit) as info:
            mcp_server.main(["--workspace", bad])
        assert info.value.code == 2
        assert "--workspace" in capsys.readouterr().err


def test_mcp_config_pin_dirs_names_the_folders_in_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def _args(*command: str) -> list[str]:
        assert cli.main(list(command)) == 0
        return json.loads(json.loads(capsys.readouterr().out)["snippet"])["mcpServers"]["brw"]["args"]

    plain = _args("mcp", "config", "--client", "generic")
    pinned = _args("--workspace", str(tmp_path / "mine"), "mcp", "config", "--client", "generic", "--pin-dirs")
    assert "--workspace" not in plain
    options = pinned[len(plain) :]
    assert dict(zip(options[::2], options[1::2], strict=True)) == {
        "--workspace": str((tmp_path / "mine").resolve()),
        "--config-dir": str(paths.get_config_dir()),
        "--cache-dir": str(paths.get_cache_dir()),
        "--runtime-dir": str(paths.get_runtime_dir()),
    }
