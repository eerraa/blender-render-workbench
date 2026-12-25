# Blender Render Workbench (`brw`)

Photorealistic studio rendering workbench for CAD & 3D assemblies (**STEP / IGES / GLB / OBJ / FBX / USD / STL**) powered by **Blender Cycles**, a **CLI (`brw`)**, a **Model Context Protocol server (`brw-mcp`)**, and an **authenticated session-scoped Live Blender GUI Bridge**.

> **한국어 문서:** [README.ko.md](README.ko.md) · [Security Policy](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Agent Entry Skill](skills/brw/SKILL.md)

## Architecture

```text
STEP / IGES / GLB / OBJ / FBX / USD / STL (+ optional secondary assemblies)
        │
        ▼ (subprocess-isolated cascadio OpenCASCADE tessellation, originals preserved)
<user_data_dir>/brw/runs/<name>/
  ├── original/          (read-only copy of input CAD/mesh files)
  ├── generated/         (extension-generated meshes, e.g. keycaps / decals)
  ├── parts.json         (detected CAD parts & mesh paths)
  ├── recipe.json        (Single Source of Truth: studio, HDRI, PBR materials, cameras, extensions)
  ├── scene.blend        (generated scene, ready to open in Blender GUI)
  ├── logs/              (full Blender logs of the last 10 failed MCP renders)
  └── renders/           (preview_*.png / final_*.png)
        │
        ├──▶ CLI (`brw`) & MCP (`brw-mcp`)
        │       └── Headless Blender Cycles (--background --factory-startup --disable-autoexec)
        │              OPTIX -> CUDA -> HIP -> ONEAPI -> METAL -> CPU + OIDN
        │
        └──▶ Session-Scoped Live Bridge (`brw open <run> --live` / MCP `open_scene`)
                └── Ephemeral 127.0.0.1:0 + 256-bit Bearer token (no global addon, no exec)
                    Read-only viewport/camera sync back into `recipe.json` (`live-sync-camera`)
```

## Platform Support Matrix

| Platform | Status | Notes |
| :--- | :---: | :--- |
| **Windows x64** | **Official** | Verified end-to-end (STEP tessellation + Blender 5.3 Cycles CPU/OIDN & NVIDIA OptiX) |
| **macOS arm64 (Apple Silicon)** | **Experimental** | `cascadio` wheel + Blender `METAL`/CPU fallback supported; awaiting full hardware CI |
| **Linux x64 / arm64 (glibc)** | **Experimental** | `cascadio` `cp312-abi3` wheel + Blender GPU/CPU fallback supported |
| **Windows ARM64 / musl Linux / Intel Mac (Blender 5.x)** | **Unsupported** | Upstream `cascadio` / Blender binary limitations |

Requirements: **Python 3.12+**, **`uv`**, and **Blender 4.2 LTS+** (verified on Blender 5.3).

## Installation

### End Users (`uv tool install`)

```bash
uv tool install git+https://github.com/eerraa/blender-render-workbench.git
brw doctor
brw assets fetch-hdris   # optional: downloads verified CC0 Poly Haven 2K studio HDRIs
```

### Contributors (Local Checkout)

```bash
git clone https://github.com/eerraa/blender-render-workbench.git
cd blender-render-workbench
uv sync --locked --extra dev
uv run brw doctor
```

On Windows PowerShell 7+:

```powershell
pwsh -NoProfile -File setup.ps1 -DownloadHdris
.\brw.ps1 doctor
```

> **Note:** Setup **never** copies add-ons into Blender's global user preferences (`save_userpref()`) and **never** edits your global AI agent MCP configs.

## Quickstart (CLI)

```bash
# 1. Check Blender, GPU backends, and directories
brw doctor

# 2. Create an isolated run from STEP/GLB/OBJ/FBX/USD/STL
brw start /abs/path/to/enclosure.step --name my-part --profile studio-clean

# 3. Optional: merge a secondary assembly (e.g. KiCad PCB STEP)
brw add my-part /abs/path/to/pcb.step --prefix pcb --offset-mm 0,0,4.2

# 4. Inspect detected parts & current recipe.json
brw inspect my-part

# 5. Patch PBR materials / HDRI / cameras
brw recipe my-part --patch '{"materials":{"assignments":[{"match":"*top*","material":"anodized_alu_silver"},{"match":"pcb_*","material":"pcb_gloss_red"}]}}'

# 6. Fast preview render (1200x900) -> inspect PNG visually -> iterate
brw render my-part --mode preview

# 7. High-resolution multi-angle final render (or transparent shadow-catcher PNG)
brw render my-part --mode final --camera all
brw render my-part --mode final --camera hero --transparent

# 8. Optional interactive framing in Blender GUI (safe session-scoped Live Bridge)
brw open my-part --live
brw live-sync-camera my-part --camera-name custom_hero
brw render my-part --mode final --camera custom_hero
```

## MCP Server (`brw-mcp`) for AI Agents

Generate a copy-paste MCP snippet for your agent client (no automatic global config mutation):

```bash
brw mcp config --client claude --scope user
brw mcp config --client codex --scope user
brw mcp config --client generic             # standard mcpServers JSON (Antigravity, Pi, Cursor, VS Code)
```

### Choosing folders in the launch command

`brw-mcp` uses the same folders as the CLI. Some MCP clients pass no environment variables or give each server its own empty user folder; `brw` then no longer sees your runs, `config.toml` and HDRIs, and new results land in that folder. Name the folders in the launch command instead:

```bash
brw-mcp --workspace "/abs/renders" --config-dir "/abs/brw/config" --cache-dir "/abs/brw/cache" --runtime-dir "/abs/brw/live"
```

| Option | Overrides | Holds |
| :--- | :--- | :--- |
| `--workspace` | `BRW_WORKSPACE` | runs and their renders |
| `--config-dir` | `BRW_CONFIG_DIR` | `config.toml`, `profiles/`, `materials/` |
| `--cache-dir` | `BRW_CACHE_DIR` | HDRIs in `assets/` (on Windows also Live Bridge sessions, unless `--runtime-dir` is set) |
| `--runtime-dir` | `BRW_RUNTIME_DIR` | Live Bridge session files; they contain access tokens, so choose a folder only your account can read |

All options are optional and take absolute paths. Omitted ones keep the environment variable, `config.toml` or OS default. `brw mcp config --client <client> --pin-dirs` prints a snippet that names the folders your CLI uses now (add `brw --workspace <dir> mcp config ...` for another runs folder). The `doctor` tool shows the folders in effect. If you choose folders other than the CLI's, set the matching environment variables when you run `brw`, for example `BRW_CACHE_DIR` for `brw assets fetch-hdris`.

### Tools

The `brw` MCP server exposes **13 focused tools**:

- **Discovery:** `doctor`, `catalog` (`profiles`, `materials`, `hdris`, `runs`), `inspect_run`
- **Runs & Recipes:** `create_run`, `add_assembly`, `remove_assembly`, `update_recipe`, `set_material_group`
- **Rendering:** `render` (`background=False` sync preview or `background=True` async final), `render_status` (`cancel=True` kills Blender process tree)
- **Live GUI Framing:** `open_scene`, `live_status` (`detail=True` returns live `scene_info`), `live_sync_camera`

Workflow & concurrency notes:
- `render` writes PNGs into `runs/<name>/renders/` and returns their disk paths so agents with file/image viewing tools inspect the actual PNGs visually.
- A failed call returns the same reason as the CLI, including the available values. An unexpected error also names its type and source line, and its traceback goes to the server's stderr.
- A failed render (waiting or `background=True`) returns the reason first, then the path of the full Blender log in `runs/<name>/logs/` and the log itself (the last 12,000 characters if it is longer).
- Runs are protected by external per-run file locks (`<runs_root>/.locks/<run>.lock`). Keep one active agent per run when iterating on `recipe.json`.
- Environment variables: `BRW_WORKSPACE` (runs root override), `BRW_CONFIG_DIR`, `BRW_CACHE_DIR`, `BRW_RUNTIME_DIR` (see above), `BRW_BLENDER_BIN` (Blender executable path), `BRW_ALLOWED_ROOTS` (optional path-separated allowlist for input CAD files), `BRW_DEVICE` (`OPTIX`/`CUDA`/`HIP`/`ONEAPI`/`METAL`/`CPU`).

## Recipe Semantics & Format Notes

- **`recipe.json` patching:** `update_recipe` uses RFC 7396 merge semantics (`null` deletes a key; lists replace wholesale).
- **Material assignment ordering:** `materials.assignments` is **first-match-wins** (`fnmatch` glob). Use `set_material_group(..., position="first"|"last")` (`brw recipe <run> --set-group <name> --rules ... --position first`) to replace only one tagged group without clobbering other rules.
- **HDRI-only lighting:** Setting `"studio": {"lights": []}` with an `hdri_path` disables the procedural 4-point softboxes and lights solely from the 32-bit EXR studio environment.
- **Input format limitations:** Single-file copies are stored in `runs/<name>/original/`. Self-contained `.step`/`.stp`/`.glb`/`.stl`/`.fbx` files work out of the box; `.gltf` files with external buffer/image URIs are rejected (export as `.glb`), and `.obj`/`.usd` files with external `.mtl`/texture/sublayer references should be flattened or packed (`.usdz`/`.glb`) before import.

## Extensibility (Building Domain Workflows on Top of `brw`)

`blender-render-workbench` intentionally stays a **100% general-purpose CAD studio workbench**. Domain-specific workflows (e.g. mechanical keyboard keycap placement, PCB overlays, packaging labels) build cleanly as standalone packages/CLI tools on top of the **Tier-1 Public Python SDK**:

- `brw.get_run(run_name)` returns stable paths (`run_dir`, `generated_dir`, `renders_dir`, `recipe_path`, per-part `mesh_path`) with zero filesystem side effects.
- `brw.tessellate_step(...)` and `brw.tessellate_batch(items)` convert single or multi-file STEP libraries inside an isolated `python -P` `cascadio` subprocess worker with exact B-Rep face-primitive preservation (`merge_primitives=False, include_materials=False`) when needed.
- `brw.add_assembly(..., overwrite=True)` safely merges generated geometry (referencing files inside `runs/<name>/generated/` directly without duplicating into `original/`, with atomic `.trash` rollback on failure).
- `brw.set_material_rules(run_name, rules, group="<ext>", position="first")` replaces only your extension's material rules and places them ahead of catch-all user rules.
- `brw.set_extension_data(run_name, "<ext>", {...}, merge=True)` stores or deep-merges reproducible metadata inside `recipe["extensions"]["<ext>"]`.
- `brw.render_run(..., output_tag="variant")` (`brw render --tag variant`) writes non-destructive A/B comparison renders (`renders/{mode}_{tag}_{camera}.png`).
- Custom profiles & materials placed in `<user_config_dir>/brw/profiles/*.json` and `<user_config_dir>/brw/materials/*.json` overlay built-in presets automatically.

## Security & Upgrading from Pre-v0.1

See [SECURITY.md](SECURITY.md) for the full threat model. Key guarantees:
- **No `live_exec` / `exec_python`** arbitrary code execution in MCP or Live Bridge.
- **No auto-starting global Blender add-on** — Live Bridge runs per session (`--factory-startup --disable-autoexec`, `127.0.0.1:0`, 256-bit Bearer token in OS per-user runtime dir).
- **Upgrading from pre-v0.1:** If you previously ran the old `setup.ps1`, manually remove the legacy global `brw_live_bridge.py` from Blender's `scripts/addons/` directory.

## Testing

```bash
uv run ruff check src tests
uv run pytest -m unit -v          # Fast pure-Python unit + security + license boundary + MCP schema tests
uv run pytest -m integration -v   # Real STEP -> cascadio worker -> Blender CPU+OIDN PNG + MCP stdio
uv run pytest -m gpu -v           # Opt-in local NVIDIA OptiX hardware test
```

## Licensing

Composite license expression: `MIT AND GPL-3.0-or-later AND CC0-1.0`.

- Outer CLI, MCP server, and core library (`src/brw/*.py`): **MIT License** ([LICENSES/MIT.txt](LICENSES/MIT.txt), [LICENSE](LICENSE)).
- Blender `bpy` runtime scripts (`src/brw/blender_runtime/*.py`): **GNU GPL v3.0 or later** ([LICENSES/GPL-3.0-or-later.txt](LICENSES/GPL-3.0-or-later.txt)).
- Built-in profiles, material presets, and catalogs (`src/brw/data/**`): **CC0-1.0** ([LICENSES/CC0-1.0.txt](LICENSES/CC0-1.0.txt)).
- See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for third-party attributions.
