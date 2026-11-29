"""Stdio MCP server (`brw-mcp`) for blender-render-workbench.

Security & Design Properties:
- 13 focused tools operating strictly inside the server's configured workspace (`BRW_WORKSPACE` or default OS runs dir).
- Headless Cycles recipe-driven pipeline + authenticated session-scoped read-only Live Bridge.
- NO `live_exec` / arbitrary Python execution tool, NO `workspace` escape parameter.
- Sync `render(..., background=False)` for fast previews and non-blocking `render(..., background=True)`
  + `render_status(job_id, cancel=...)` for multi-angle final renders with Blender process-tree cleanup.
"""

from __future__ import annotations

import argparse
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import config, engine, jobs, live_client

INSTRUCTIONS = """\
Blender Render Workbench — CAD/STEP studio rendering via Blender Cycles. Follow the `brw` skill for full workflow guidance.
Key rules: (1) Visual Feedback Loop — `render` writes PNGs to disk (not embedded image bytes); always inspect preview PNGs before `final`. (2) Use `output_tag` for A/B variants and `background=True` + `render_status` for multi-angle `final` renders. (3) `update_recipe` uses RFC 7396 merge (`null` deletes, lists replace); use `set_material_group` for isolated material groups. (4) Originals are read-only; no arbitrary exec exists.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE_SAFE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
WRITE_IDEMPOTENT = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)
DESTRUCTIVE_IDEMPOTENT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)


def create_server() -> MCPServer:
    mcp = MCPServer(name="brw", version=config.VERSION, instructions=INSTRUCTIONS)
    job_manager = jobs.RenderJobManager()

    @mcp.tool(annotations=READ_ONLY)
    def doctor(probe_gpu: bool = True) -> dict[str, Any]:
        """Check Blender binary, GPU backends, Python packages, limits, HDRIs, and active Live sessions."""
        return engine.doctor(probe_gpu=probe_gpu)

    @mcp.tool(annotations=READ_ONLY)
    def catalog(
        kind: Literal["all", "profiles", "materials", "hdris", "runs"] = "all",
    ) -> dict[str, Any]:
        """List built-in + user-overlaid studio profiles, PBR material presets, studio HDRIs, and runs."""
        out: dict[str, Any] = {}
        if kind in {"all", "profiles"}:
            out["profiles"] = config.list_profiles()
        if kind in {"all", "materials"}:
            out["materials"] = config.load_material_presets()
        if kind in {"all", "hdris"}:
            out["hdris"] = config.list_hdris()
        if kind in {"all", "runs"}:
            out["runs"] = engine.list_runs()
        return out

    @mcp.tool(annotations=DESTRUCTIVE)
    def create_run(
        input_path: str,
        name: str | None = None,
        profile: str | None = None,
        tessellation: Literal["draft", "standard", "fine"] = "standard",
        overwrite: bool = False,
        extra_inputs: list[str] | None = None,
        hdri: str | None = None,
    ) -> dict[str, Any]:
        """Create an isolated run from STEP/IGES/GLB/OBJ/FBX/USD/STL with optional extra assemblies and HDRI."""
        return engine.create_run(
            input_path=input_path,
            name=name,
            profile=profile,
            tessellation=tessellation,
            overwrite=overwrite,
            extra_inputs=extra_inputs,
            hdri=hdri,
        )

    @mcp.tool(annotations=DESTRUCTIVE)
    def add_assembly(
        run_name: str,
        input_path: str,
        assembly_id: str | None = None,
        prefix: str | None = None,
        tessellation: Literal["draft", "standard", "fine"] = "standard",
        offset_mm: list[float] | None = None,
        rotation_deg: list[float] | None = None,
        unit_scale: str | float = "inherit",
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Merge an additional CAD/mesh assembly (e.g. PCB STEP) into an existing run."""
        return engine.add_assembly(
            run_name=run_name,
            input_path=input_path,
            assembly_id=assembly_id,
            prefix=prefix,
            tessellation=tessellation,
            offset_mm=offset_mm,
            rotation_deg=rotation_deg,
            unit_scale=unit_scale,
            overwrite=overwrite,
        )

    @mcp.tool(annotations=DESTRUCTIVE)
    def remove_assembly(run_name: str, assembly_id: str) -> dict[str, Any]:
        """Remove a merged secondary assembly from a run."""
        return engine.remove_assembly(run_name=run_name, assembly_id=assembly_id)

    @mcp.tool(annotations=READ_ONLY)
    def inspect_run(run_name: str) -> dict[str, Any]:
        """Inspect a run's resolved paths, metadata, part meshes, recipe.json, scene.blend, and renders."""
        return engine.get_run(run_name=run_name)

    @mcp.tool(annotations=WRITE_IDEMPOTENT)
    def update_recipe(run_name: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Deep-merge a JSON object patch into recipe.json (null deletes a key; lists replace wholesale)."""
        return engine.update_recipe(run_name=run_name, patch=patch)

    @mcp.tool(annotations=WRITE_IDEMPOTENT)
    def set_material_group(
        run_name: str,
        group: str,
        rules: list[dict[str, Any]],
        position: Literal["last", "first"] = "last",
    ) -> dict[str, Any]:
        """Atomically replace only material assignment rules tagged with `group` (empty list clears group)."""
        return engine.set_material_rules(
            run_name=run_name, rules=rules, group=group, position=position
        )

    @mcp.tool(annotations=WRITE_SAFE)
    def render(
        run_name: str,
        mode: Literal["preview", "final"] = "preview",
        cameras: list[str] | None = None,
        save_blend: bool = True,
        transparent_bg: bool | None = None,
        samples: int | None = None,
        output_tag: str | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        """Render a run in headless Blender Cycles. Pass output_tag for A/B variants or background=True for final renders."""
        if background:
            return job_manager.start_job(
                run_name=run_name,
                mode=mode,
                cameras=cameras,
                save_blend=save_blend,
                transparent_bg=transparent_bg,
                samples=samples,
                output_tag=output_tag,
            )
        return engine.render_run(
            run_name=run_name,
            mode=mode,
            cameras=cameras,
            save_blend=save_blend,
            transparent_bg=transparent_bg,
            samples=samples,
            output_tag=output_tag,
        )

    @mcp.tool(annotations=DESTRUCTIVE_IDEMPOTENT)
    def render_status(job_id: str, cancel: bool = False) -> dict[str, Any]:
        """Query the status of a background render job, or pass cancel=True to stop its Blender process tree."""
        if cancel:
            return job_manager.cancel_job(job_id)
        return job_manager.get_status(job_id)

    @mcp.tool(annotations=WRITE_SAFE)
    def open_scene(run_name: str, live: bool = True) -> dict[str, Any]:
        """Open a run's scene.blend in Blender GUI (`--disable-autoexec`), optionally with session-scoped Live Bridge."""
        return engine.open_scene(run_name=run_name, live=live)

    @mcp.tool(annotations=READ_ONLY)
    def live_status(run_name: str | None = None, detail: bool = False) -> dict[str, Any]:
        """Check active Live Bridge session(s), ping a run, or pass detail=True for full live scene_info."""
        runs_root = config.get_runs_dir()
        if detail:
            return live_client.send_live_command("scene_info", run_name=run_name, runs_root=runs_root)
        if run_name:
            return live_client.ping_live(run_name=run_name, runs_root=runs_root)
        return {"sessions": live_client.list_sessions()}

    @mcp.tool(annotations=WRITE_IDEMPOTENT)
    def live_sync_camera(
        run_name: str,
        camera_name: str = "live",
        set_as_default: bool = True,
    ) -> dict[str, Any]:
        """Save the authenticated live Blender GUI viewport/camera angle into a run's recipe.json."""
        return engine.sync_live_camera(
            run_name=run_name,
            camera_name=camera_name,
            set_as_default=set_as_default,
        )

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="brw-mcp", description="Blender Render Workbench stdio MCP server")
    parser.parse_args(argv)
    server = create_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
