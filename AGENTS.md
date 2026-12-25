# Blender Render Workbench — Agent & Contributor Guidelines

Shared instructions for Claude Code, Codex CLI, Antigravity, Pi, and human contributors. For end-user CAD rendering sessions from external project directories, use the single-source entry skill [skills/brw/SKILL.md](skills/brw/SKILL.md) (junctioned into `~/.agents/skills/brw` and `~/.claude/skills/brw`).

## Core Principles
1. **Original CAD Preservation:** Every run lives in an isolated workspace (`<user_data_dir>/brw/runs/<run>/`, `BRW_WORKSPACE` or `brw-mcp --workspace`). Original input files are copied into `original/` and treated read-only. Overwrites require an existing `run_meta.json`, back up atomically into `.trash/`, and roll back on conversion failure.
2. **Declarative `recipe.json` as Single Source of Truth:** Lighting, HDRI, PBR materials, assembly alignment, cameras, exposure, and extension metadata (`extensions.*`) live in `recipe.json` so renders are reproducible.
3. **Visual Feedback Loop Required:** Never guess render quality from text. Render a fast `preview`, inspect the returned PNG file path(s) visually, refine `recipe.json` 2–3 iterations, then run `final` (via `render(..., background=True)` + `render_status` in MCP).
4. **General-Purpose Core:** Keep `src/brw/` domain-agnostic. Domain-specific workflows belong in external packages/skills built on the Tier-1 Python SDK (`get_run`, `tessellate_step`, `add_assembly`, `set_material_rules(group=..., position=...)`, `set_extension_data`).
5. **Strict License & Security Boundaries:**
   - Never import `bpy` outside `src/brw/blender_runtime/`. Every `bpy` file must carry `SPDX-License-Identifier: GPL-3.0-or-later` (enforced by `tests/unit/test_license_boundary.py`).
   - Never add arbitrary code execution (`exec_python` / `live_exec`) or auto-starting global Blender add-ons.

## Standard Workflow (CLI / MCP)

| Step | CLI (`brw`) | MCP (`brw`) |
| :--- | :--- | :--- |
| 1. Diagnostics & Catalog | `brw doctor --quick` (or `brw doctor` for GPU probe) / `brw hdris` / `brw runs` | `doctor` / `catalog` |
| 2. Create Run | `brw start "<abs.step>" --name <run> --profile studio-clean [--hdri <exr>]` | `create_run` |
| 3. Merge Assembly (optional) | `brw add <run> "<pcb.step>" --prefix pcb --offset-mm x,y,z` | `add_assembly` / `remove_assembly` |
| 4. Inspect Parts | `brw inspect <run>` | `inspect_run` |
| 5. Patch Recipe / Material Group | `brw recipe <run> --patch '{...}'` or `--set-group <g> --rules '[...]' [--position first]` | `update_recipe` / `set_material_group` |
| 6. Fast Preview | `brw render <run> --mode preview` | `render(mode="preview")` |
| 7. Visual Review | Inspect generated `renders/preview_*.png` | Same (open returned PNG file paths) |
| 8. Final Render | `brw render <run> --mode final --camera all` | `render(mode="final", background=True)` + `render_status` |
| 9. Interactive Framing (optional) | `brw open <run> --live` → `brw live-sync-camera <run>` | `open_scene(live=True)` → `live_status(detail=True)` → `live_sync_camera` |

## Testing Before Committing
```bash
uv run ruff check src tests
uv run pytest -m unit -v
uv run pytest -m integration -v   # requires local Blender
```
