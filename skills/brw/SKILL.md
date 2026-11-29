---
name: brw
description: Photorealistic studio rendering of CAD and 3D assemblies (STEP, IGES, GLB, OBJ, FBX, USD, STL) using Blender Cycles via `brw` CLI or `brw` MCP (`brw-mcp`). Use for CAD ingestion, studio lighting, HDRIs, PBR materials, multi-assembly alignment, A/B preview comparisons, and final renders. Do not use for modifying `blender-render-workbench` source code or tests (follow the repository's `AGENTS.md` instead); for mechanical keyboard keycap generation, combine with the `brw-keycaps` skill.
---

# Blender Render Workbench (`brw`)

Render CAD and 3D assemblies in isolated workspaces (`<user_data_dir>/brw/runs/<run>/`, override via `BRW_WORKSPACE`) while keeping source CAD files untouched.

## Responsibility & Risk Profile

| Party | Owns | Boundary |
|---|---|---|
| **Agent** | Visual inspection of rendered PNGs, lighting/HDRI/material/camera iterations, recipe patches | Never judge render quality from text alone; always inspect returned PNG file paths |
| **`brw` (CLI / MCP)** | Isolated `cascadio` STEP tessellation, read-only `original/` copy, headless Cycles (`--factory-startup --disable-autoexec`), atomic `.trash` rollback, session-scoped read-only Live Bridge | Single authoritative oracle is the final Cycles render; viewport/preview shots never substitute for final renders |
| **User** | Creative taste (framing, finish, lighting preference) and optional interactive viewport framing in Blender GUI | No arbitrary code execution (`live_exec`) and no global Blender add-on mutations |

## Non-Negotiable Invariants

1. **Always pass absolute paths** for input CAD/mesh files (`brw start` / `create_run` / `brw add` / `add_assembly`).
2. **Never invoke `blender` directly outside `brw`** or modify Blender's global `userpref`; `brw` isolates every headless and Live GUI launch.
3. **Visual feedback loop is mandatory:** Render fast `preview` first, open and visually inspect the returned PNG file path(s) on disk (not embedded bytes), refine `recipe.json` 2–3 iterations, then render `final`.
4. **Never overwrite comparison renders:** Pass `--tag <variant>` (CLI) or `output_tag="<variant>"` (MCP) when comparing finishes, lighting, or assemblies.
5. **Prevent MCP timeouts on final renders:** In MCP, call `render(run_name, mode="final", cameras=["all"], background=True)` and poll `render_status(job_id)` (or `cancel=True` to stop Blender cleanly).
6. **Respect material rule ownership:** `materials.assignments` is first-match-wins. Use `set_material_group` / `brw recipe --set-group <group> --rules ... --position first|last` to edit one extension/group without clobbering other rules.

## Standard Workflow (CLI & MCP)

1. **Preflight:** Run `brw doctor --quick` (fast check without launching Blender; use `brw doctor` / MCP `doctor` for GPU probe) and `brw profiles` / `brw materials` / `brw hdris` (MCP `catalog`).
2. **Create run:**
   ```bash
   brw start "<abs/path/to/model.step>" --name <run> --profile studio-clean
   ```
   *(MCP: `create_run`; optional extra assembly via `brw add <run> "<abs/path/to/part.step>" --prefix pcb` or MCP `add_assembly`.)*
3. **Inspect parts & recipe:** `brw inspect <run>` (MCP: `inspect_run`).
4. **Patch recipe:** `brw recipe <run> --patch '{"materials":{"assignments":[...]}}'` (RFC 7396 merge: `null` deletes a key, lists replace wholesale, `"studio": {"lights": []}` enables HDRI-only lighting; MCP: `update_recipe` / `set_material_group`).
5. **Preview & visual review:** `brw render <run> --mode preview --tag v1` (MCP: `render(mode="preview", output_tag="v1")`), inspect returned PNG paths, iterate.
6. **Optional interactive framing:** `brw open <run> --live` (MCP: `open_scene(live=True)`), let the user frame the viewport, then `brw live-sync-camera <run>` (MCP: `live_sync_camera`) to store the camera in `recipe.json`.
7. **Final render:** `brw render <run> --mode final --camera all` (MCP: `render(mode="final", cameras=["all"], background=True)` + `render_status`).
