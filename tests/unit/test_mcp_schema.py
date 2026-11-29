"""Unit tests for the simplified 13-tool MCP schema, security invariants, and config snippet generator."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from brw import cli, mcp_server

pytestmark = pytest.mark.unit


EXPECTED_TOOLS = {
    "doctor",
    "catalog",
    "create_run",
    "add_assembly",
    "remove_assembly",
    "inspect_run",
    "update_recipe",
    "set_material_group",
    "render",
    "render_status",
    "open_scene",
    "live_status",
    "live_sync_camera",
}


def test_mcp_tool_schema_count_annotations_and_no_workspace_escape() -> None:
    server = mcp_server.create_server()
    tools = asyncio.run(server.list_tools())
    by_name = {t.name: t for t in tools}

    assert set(by_name) == EXPECTED_TOOLS
    assert len(by_name) == 13
    assert server.version == "0.1.0"
    assert "live_exec" not in by_name
    assert "keycaps" not in by_name
    assert "output_tag" in (by_name["render"].input_schema or {}).get("properties", {})

    for name, tool in by_name.items():
        assert len(f"mcp_brw_brw_{name}") <= 64
        assert len(f"mcp__brw__{name}") <= 64
        props = (tool.input_schema or {}).get("properties", {})
        assert "workspace" not in props, f"MCP tool '{name}' must NOT expose workspace escape arg"

    # Overwrite/cancel/remove tools must truthfully declare destructive_hint=True
    for name in ("create_run", "add_assembly", "remove_assembly", "render_status"):
        assert by_name[name].annotations is not None
        assert by_name[name].annotations.destructive_hint is True

    # update_recipe patch must be a plain object schema (not string union)
    patch_schema = by_name["update_recipe"].input_schema["properties"]["patch"]
    assert patch_schema.get("type") == "object"

    instructions = server.instructions or ""
    assert "Visual Feedback Loop" in instructions
    assert "background=True" in instructions
    assert "not embedded image bytes" in instructions


def test_mcp_config_snippets_simplified_and_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    codex_cfg = cli.format_mcp_config("codex", scope="user")
    assert "default_tools_approval_mode" not in codex_cfg["snippet"]
    assert 'omit_tools_from = ["direct"]' in codex_cfg["snippet"]

    claude_cfg = cli.format_mcp_config("claude", scope="user")
    assert "claude mcp add" in claude_cfg["cli_command"]

    generic_cfg = cli.format_mcp_config("generic")
    assert '"mcpServers"' in generic_cfg["snippet"]

    with pytest.raises(ValueError, match="Unknown client"):
        cli.format_mcp_config("antigravity")

    # Global PATH `brw-mcp` outside sys.executable's venv stays portable ("brw-mcp")
    fake_global = Path(cli.os.path.abspath(cli.sys.executable)).parents[2] / "global-bin" / "brw-mcp"
    monkeypatch.setattr(cli.shutil, "which", lambda _name: str(fake_global))
    cmd_global, args_global = cli._resolve_mcp_command()
    assert cmd_global == "brw-mcp"
    assert args_global == []

    # Venv-local `brw-mcp` (including POSIX symlinked venv where sys.executable is a symlink)
    fake_venv_dir = Path(cli.os.path.abspath(cli.sys.executable)).parent
    fake_venv = fake_venv_dir / "brw-mcp"
    monkeypatch.setattr(cli.shutil, "which", lambda _name: str(fake_venv))
    cmd_venv, args_venv = cli._resolve_mcp_command()
    assert cmd_venv == str(fake_venv)
    assert args_venv == []

    # Simulate POSIX symlinked venv: sys.executable inside /venv/bin/python (distinct from resolved base python)
    fake_posix_py = fake_venv_dir.parent / "simulated-symlink-venv" / "bin" / "python"
    fake_posix_mcp = fake_posix_py.parent / "brw-mcp"
    monkeypatch.setattr(cli.sys, "executable", str(fake_posix_py))
    monkeypatch.setattr(cli.shutil, "which", lambda _name: str(fake_posix_mcp))
    cmd_posix, args_posix = cli._resolve_mcp_command()
    assert cmd_posix == str(fake_posix_mcp)
    assert args_posix == []

    # Fallback command must include -P to isolate CWD imports
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    _cmd, args = cli._resolve_mcp_command()
    assert "-P" in args
    assert "brw.mcp_server" in args
