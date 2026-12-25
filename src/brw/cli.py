"""CLI entry point (`brw`) for blender-render-workbench."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import config, engine, live_client, paths


def _print_json(data: object) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _parse_vec3(raw: str | None) -> list[float] | None:
    if raw is None:
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) != 3:
        raise ValueError(f"Expected 3 comma-separated numbers (x,y,z), got: {raw!r}")
    return [float(p) for p in parts]


def _parse_scale(raw: str) -> str | float:
    val = raw.strip().lower()
    if val in {"inherit", "auto"}:
        return val
    return float(val)


def _load_json_arg(raw: str) -> Any:
    if raw.startswith("@"):
        return json.loads(Path(raw[1:]).read_text(encoding="utf-8-sig"))
    return json.loads(raw)


def _resolve_mcp_command() -> tuple[str, list[str]]:
    # Keep sys.executable un-resolved: on POSIX venvs it is a symlink into the base Python
    # installation, while its un-resolved parent is the active venv's bin/Scripts directory.
    venv_dir = Path(os.path.abspath(sys.executable)).parent
    exe = shutil.which("brw-mcp")
    if exe:
        exe_path = Path(os.path.abspath(exe))
        # Under `uv run` or an activated repo venv, `brw-mcp` lives inside sys.executable's
        # venv directory (not global PATH). Emit the concrete executable path so external MCP
        # hosts can launch it directly, while global installs (e.g. `uv tool install`) stay
        # portable as bare `"brw-mcp"`.
        if os.path.normcase(str(exe_path.parent)) == os.path.normcase(str(venv_dir)):
            return str(exe_path), []
        return "brw-mcp", []
    venv_exe = venv_dir / ("brw-mcp.exe" if sys.platform == "win32" else "brw-mcp")
    if venv_exe.is_file():
        return str(venv_exe), []
    return sys.executable, ["-P", "-X", "utf8", "-m", "brw.mcp_server"]


def _format_cli_command(parts: list[str]) -> str:
    if sys.platform == "win32":
        return subprocess.list2cmdline(parts)
    return shlex.join(parts)


def _current_location_args(workspace: str | None = None) -> list[str]:
    """Return the `brw-mcp` launch options naming the folders this CLI call uses."""
    return [
        "--workspace",
        str(config.get_runs_dir(workspace=workspace)),
        "--config-dir",
        str(paths.get_config_dir()),
        "--cache-dir",
        str(paths.get_cache_dir()),
        "--runtime-dir",
        str(paths.get_runtime_dir()),
    ]


def format_mcp_config(
    client: str, *, scope: str = "user", server_args: list[str] | None = None
) -> dict[str, Any]:
    """Generate a copy-paste MCP configuration snippet without modifying external files."""
    cmd, args = _resolve_mcp_command()
    args = [*args, *(server_args or [])]
    c = client.strip().lower()

    if c == "codex":
        args_toml = ", ".join(json.dumps(a) for a in args)
        snippet = (
            "# Add to ~/.codex/config.toml (user scope) or <repo>/.codex/config.toml (project scope)\n"
            "[mcp_servers.brw]\n"
            f"command = {json.dumps(cmd)}\n"
            f"args = [{args_toml}]\n"
            "startup_timeout_sec = 60\n"
            "tool_timeout_sec = 1800\n"
            'omit_tools_from = ["direct"]\n'
        )
        return {
            "client": "codex",
            "scope": scope,
            "target_file": "~/.codex/config.toml" if scope == "user" else ".codex/config.toml",
            "format": "toml",
            "snippet": snippet,
            "note": "Keep default approval prompts enabled for write/render tools; do not commit machine-local paths.",
        }

    if c == "claude":
        cli_parts = ["claude", "mcp", "add", "--scope", scope, "brw", "--", cmd, *args]
        mcp_json = {"mcpServers": {"brw": {"command": cmd, "args": args}}}
        return {
            "client": "claude",
            "scope": scope,
            "cli_command": _format_cli_command(cli_parts),
            "target_file": "~/.claude.json" if scope == "user" else ".mcp.json",
            "format": "json",
            "snippet": json.dumps(mcp_json, indent=2),
            "note": "Run cli_command or add snippet to .mcp.json (do not commit absolute paths).",
        }

    if c == "generic":
        payload = {"mcpServers": {"brw": {"command": cmd, "args": args}}}
        return {
            "client": "generic",
            "scope": scope,
            "target_file": "mcp.json",
            "format": "json",
            "snippet": json.dumps(payload, indent=2),
            "note": "Standard mcpServers JSON usable in Antigravity, Pi, Cursor, VS Code, or other stdio MCP clients.",
        }

    raise ValueError(f"Unknown client '{client}'. Supported: claude, codex, generic")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brw",
        description="Blender Render Workbench CLI (STEP/CAD -> Photorealistic Cycles Studio)",
    )
    parser.add_argument("--workspace", help="Override runs directory (default: OS user_data_dir/brw/runs)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_doc = sub.add_parser("doctor", help="Check Blender, GPU backends, Python packages, and Live sessions")
    p_doc.add_argument("--no-gpu-probe", action="store_true", help="Skip Blender GPU probe")
    p_doc.add_argument(
        "--quick",
        action="store_true",
        help="Fast check without launching Blender (checks binary presence, Python packages, paths)",
    )

    sub.add_parser("profiles", help="List available studio profiles (built-in + user overlays)")
    sub.add_parser("materials", help="List available PBR material presets (built-in + user overlays)")
    sub.add_parser("hdris", help="List installed local studio HDRIs")
    sub.add_parser("runs", help="List existing render runs in workspace")

    p_assets = sub.add_parser("assets", help="Manage cached studio assets")
    assets_sub = p_assets.add_subparsers(dest="assets_cmd", required=True)
    p_fetch = assets_sub.add_parser(
        "fetch-hdris", help="Download verified CC0 Poly Haven studio HDRIs into OS cache"
    )
    p_fetch.add_argument("--name", action="append", help="Optional HDRI name/filename filter (repeatable)")
    p_fetch.add_argument("--force", action="store_true", help="Re-download even if cached")

    p_mcp = sub.add_parser("mcp", help="MCP server configuration helpers")
    mcp_sub = p_mcp.add_subparsers(dest="mcp_cmd", required=True)
    p_cfg = mcp_sub.add_parser("config", help="Print copy-paste MCP config snippet for an agent client")
    p_cfg.add_argument("--client", required=True, choices=["claude", "codex", "generic"])
    p_cfg.add_argument("--scope", choices=["user", "project"], default="user")
    p_cfg.add_argument(
        "--pin-dirs",
        action="store_true",
        help="Write the current runs, config, cache and Live session folders into the server's launch command "
        "(for MCP clients that pass no environment or give servers their own user folder)",
    )

    p_start = sub.add_parser("start", help="Create an isolated run from a STEP/GLB/OBJ/FBX/USD/STL model")
    p_start.add_argument("input", help="Path to primary STEP/STP/IGES/GLB/OBJ/FBX/USD/STL file")
    p_start.add_argument(
        "--add",
        action="append",
        help="Optional extra model file to merge into this run (repeatable)",
    )
    p_start.add_argument("--name", help="Run name (default: <stem>-<timestamp>)")
    p_start.add_argument("--profile", default=None, help="Studio profile name")
    p_start.add_argument("--hdri", help="Optional studio HDRI filename/stem/path")
    p_start.add_argument(
        "--tessellation",
        choices=["draft", "standard", "fine"],
        default="standard",
        help="STEP tessellation quality",
    )
    p_start.add_argument("--overwrite", action="store_true", help="Overwrite existing run (safe .trash rollback)")

    p_add = sub.add_parser("add", help="Merge an additional CAD/mesh assembly into an existing run")
    p_add.add_argument("run", help="Existing run name")
    p_add.add_argument("input", help="Path to extra CAD/mesh file")
    p_add.add_argument("--id", dest="assembly_id", help="Assembly ID (default: file stem)")
    p_add.add_argument("--prefix", help="Prefix added to this assembly's part names (e.g. pcb)")
    p_add.add_argument(
        "--tessellation",
        choices=["draft", "standard", "fine"],
        default="standard",
        help="STEP tessellation quality",
    )
    p_add.add_argument("--offset-mm", help="Offset relative to primary assembly in mm: x,y,z")
    p_add.add_argument("--rotation-deg", help="Rotation in degrees (Euler XYZ): rx,ry,rz")
    p_add.add_argument(
        "--scale",
        default="inherit",
        help="Unit scale: 'inherit' (default), 'auto', or float (e.g. 0.001)",
    )
    p_add.add_argument("--overwrite", action="store_true", help="Replace existing assembly of same ID")

    p_rm = sub.add_parser("remove-assembly", help="Remove a merged secondary assembly from a run")
    p_rm.add_argument("run", help="Existing run name")
    p_rm.add_argument("assembly_id", help="Secondary assembly ID to remove")

    p_insp = sub.add_parser("inspect", help="Inspect run paths, metadata, parts, recipe, and renders")
    p_insp.add_argument("run", help="Run name")

    p_rec = sub.add_parser("recipe", help="Patch recipe.json or update a tagged material rule group")
    p_rec.add_argument("run", help="Run name")
    p_rec.add_argument("--patch", help="JSON object string or @path/to/patch.json")
    p_rec.add_argument("--set-group", help="Replace material assignment rules belonging to this group tag")
    p_rec.add_argument("--rules", help="JSON list string or @path/to/rules.json (used with --set-group)")
    p_rec.add_argument(
        "--position",
        choices=["last", "first"],
        default="last",
        help="Where to place the updated material rule group ('first' takes precedence in first-match-wins)",
    )
    p_rec.add_argument("--clear-group", help="Delete all material assignment rules belonging to this group tag")

    p_ren = sub.add_parser("render", help="Render a run using Blender Cycles headless")
    p_ren.add_argument("run", help="Run name")
    p_ren.add_argument("--mode", choices=["preview", "final"], default="preview")
    p_ren.add_argument(
        "--camera",
        action="append",
        help="Camera preset name (repeatable, or 'all'). Defaults to recipe default.",
    )
    p_ren.add_argument("--samples", type=int, help="Override Cycles sample count")
    p_ren.add_argument("--tag", dest="output_tag", help="Optional tag for output filename ({mode}_{tag}_{camera}.png)")
    p_ren.add_argument("--transparent", action="store_true", help="Transparent PNG with shadow catcher")
    p_ren.add_argument("--no-save-blend", action="store_true", help="Do not save scene.blend")

    p_open = sub.add_parser(
        "open", help="Open a run's scene.blend in Blender GUI with an authenticated session-scoped Live Bridge"
    )
    p_open.add_argument("run", help="Run name")
    live_grp = p_open.add_mutually_exclusive_group()
    live_grp.add_argument(
        "--live",
        dest="live",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Launch with authenticated session-scoped Live Bridge (default)",
    )
    live_grp.add_argument(
        "--no-live",
        dest="live",
        action="store_false",
        default=argparse.SUPPRESS,
        help="Open plain Blender GUI without Live Bridge",
    )
    p_open.set_defaults(live=True)

    p_ls = sub.add_parser("live-status", help="Check active authenticated Live Bridge session(s)")
    p_ls.add_argument("--run", dest="run_name", help="Optional run name")
    p_ls.add_argument(
        "--detail",
        action="store_true",
        help="Return detailed live scene_info (objects, cameras, lights) instead of a lightweight ping",
    )

    p_sync = sub.add_parser(
        "live-sync-camera",
        help="Save active camera / 3D viewport view from authenticated live Blender GUI into recipe.json",
    )
    p_sync.add_argument("run", help="Run name")
    p_sync.add_argument("--camera-name", default="live", help="Camera preset name in recipe.json")
    p_sync.add_argument("--no-default", action="store_true", help="Do not set as default camera")

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = _build_parser()
    args = parser.parse_args(argv)
    ws = args.workspace

    try:
        if args.cmd == "doctor":
            doc = engine.doctor(probe_gpu=not args.no_gpu_probe, quick=args.quick, workspace=ws)
            _print_json(doc)
            return 0 if doc.get("ok") else 1
        elif args.cmd == "profiles":
            _print_json(config.list_profiles())
        elif args.cmd == "materials":
            _print_json(config.load_material_presets())
        elif args.cmd == "hdris":
            _print_json(config.list_hdris())
        elif args.cmd == "assets":
            if args.assets_cmd == "fetch-hdris":
                _print_json(config.fetch_hdris(names=args.name, force=args.force))
        elif args.cmd == "mcp":
            if args.mcp_cmd == "config":
                server_args = _current_location_args(ws) if args.pin_dirs else None
                _print_json(format_mcp_config(args.client, scope=args.scope, server_args=server_args))
        elif args.cmd == "runs":
            _print_json(engine.list_runs(workspace=ws))
        elif args.cmd == "start":
            _print_json(
                engine.create_run(
                    args.input,
                    name=args.name,
                    profile=args.profile,
                    tessellation=args.tessellation,
                    overwrite=args.overwrite,
                    extra_inputs=args.add,
                    hdri=args.hdri,
                    workspace=ws,
                )
            )
        elif args.cmd == "add":
            _print_json(
                engine.add_assembly(
                    args.run,
                    args.input,
                    assembly_id=args.assembly_id,
                    prefix=args.prefix,
                    tessellation=args.tessellation,
                    offset_mm=_parse_vec3(args.offset_mm),
                    rotation_deg=_parse_vec3(args.rotation_deg),
                    unit_scale=_parse_scale(args.scale),
                    overwrite=args.overwrite,
                    workspace=ws,
                )
            )
        elif args.cmd == "remove-assembly":
            _print_json(engine.remove_assembly(args.run, args.assembly_id, workspace=ws))
        elif args.cmd == "inspect":
            _print_json(engine.get_run(args.run, workspace=ws))
        elif args.cmd == "recipe":
            if args.clear_group:
                _print_json(engine.set_material_rules(args.run, [], group=args.clear_group, workspace=ws))
            elif args.set_group:
                if not args.rules:
                    raise ValueError("--set-group requires --rules (JSON list or @file.json)")
                rules = _load_json_arg(args.rules)
                _print_json(
                    engine.set_material_rules(
                        args.run,
                        rules,
                        group=args.set_group,
                        position=args.position,
                        workspace=ws,
                    )
                )
            elif args.patch:
                patch = _load_json_arg(args.patch)
                _print_json(engine.update_recipe(args.run, patch, workspace=ws))
            else:
                raise ValueError("Specify one of --patch, --set-group --rules, or --clear-group.")
        elif args.cmd == "render":
            _print_json(
                engine.render_run(
                    args.run,
                    mode=args.mode,
                    cameras=args.camera,
                    save_blend=not args.no_save_blend,
                    transparent_bg=True if args.transparent else None,
                    samples=args.samples,
                    output_tag=args.output_tag,
                    workspace=ws,
                )
            )
        elif args.cmd == "open":
            _print_json(engine.open_scene(args.run, live=args.live, workspace=ws))
        elif args.cmd == "live-status":
            runs_root = config.get_runs_dir(workspace=ws)
            if args.detail:
                _print_json(
                    live_client.send_live_command("scene_info", run_name=args.run_name, runs_root=runs_root)
                )
            elif args.run_name:
                _print_json(live_client.ping_live(run_name=args.run_name, runs_root=runs_root))
            else:
                _print_json({"sessions": live_client.list_sessions()})
        elif args.cmd == "live-sync-camera":
            _print_json(
                engine.sync_live_camera(
                    args.run,
                    camera_name=args.camera_name,
                    set_as_default=not args.no_default,
                    workspace=ws,
                )
            )
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
