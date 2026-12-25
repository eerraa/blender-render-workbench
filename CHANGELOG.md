# Changelog

All notable changes to `blender-render-workbench` are documented in this file.

## [0.1.1] - 2026-12-26

### Added
- `brw-mcp` launch options `--workspace`, `--config-dir`, `--cache-dir` and `--runtime-dir`, for MCP clients that pass no environment variables. `brw mcp config --pin-dirs` writes the current folders into the snippet.
- Full Blender logs of failed or timed-out MCP renders in `<run>/logs/` (last 10 per run). Python SDK: `render_run(..., keep_failed_log=True)`, off by default.

### Fixed
- MCP tools return the reason of a failure and the available values, as the CLI does, instead of only `Error executing tool <name>`. Unexpected errors add their type and source line.
- Failed MCP renders, waiting or in the background, put the reason before the Blender log.

## [0.1.0] - 2026-11-29

### Added
- Packaged `src/brw/` layout (`brw` CLI, `brw-mcp` 13-tool stdio MCP server, Tier-1 public Python SDK).
- Isolated `cascadio` subprocess STEP tessellation (`tessellate_step`, `tessellate_batch`), multi-assembly merging (`add_assembly`, `remove_assembly`), tagged material groups (`set_material_rules`), and extension namespaces (`extensions.*`).
- Session-scoped authenticated read-only Live Blender GUI Bridge (`--factory-startup --disable-autoexec`, ephemeral `127.0.0.1:0` + 256-bit Bearer token, no `live_exec`).
- Composite license isolation (`MIT AND GPL-3.0-or-later AND CC0-1.0`) enforced by `tests/unit/test_license_boundary.py`.
- Single-source, path-neutral agent entry skill (`skills/brw/SKILL.md`) for direct junctioning into `~/.agents/skills/brw` and `~/.claude/skills/brw`.
- `brw doctor --quick` mode (skips launching Blender), `ok` verdict field, `warnings` list, and non-zero exit code (`1`) when core prerequisites are missing.
- `CONTRIBUTING.md`, `CHANGELOG.md`, `tests/unit/test_skill_and_doctor.py`, and CI privacy/hygiene gate.

### Changed
- Condensed MCP server `INSTRUCTIONS` into a concise pointer referencing the `brw` skill to reduce always-on context overhead.
