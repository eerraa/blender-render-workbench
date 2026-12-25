# Contributing to `blender-render-workbench`

Thank you for contributing! Please keep `src/brw/` **100% general-purpose** — domain-specific workflows (such as keycap placement or packaging labels) belong in standalone extension packages built on the Tier-1 Python SDK.

## Development Setup

```bash
uv sync --locked --extra dev
uv run brw doctor --quick
```

## Non-Negotiable Boundaries

1. **License isolation:** Never import `bpy` outside `src/brw/blender_runtime/`. Every file under `src/brw/blender_runtime/` must carry `SPDX-License-Identifier: GPL-3.0-or-later` (checked by `tests/unit/test_license_boundary.py`).
2. **Security invariants:** Never add arbitrary code execution (`live_exec` / `exec_python`), never expose workspace-escape arguments in `brw-mcp` tool inputs (folders are set only by the user's launch command, environment or `config.toml`), never let a Live Bridge token into error text or logs, and never mutate global Blender preferences (`save_userpref()`) or global AI host configs automatically.
3. **MCP failures name their cause:** Register tools through the `tool(...)` helper in `src/brw/mcp_server.py`. It turns exceptions into `ToolError` text (`src/brw/errors.py`); the MCP SDK hides the text of every other exception. Keep the exception types and messages seen by the CLI and Python SDK unchanged.
4. **Single-source skill (`skills/brw/SKILL.md`):** Keep `SKILL.md` path-neutral, under 100 lines, without `scripts/` or absolute machine paths, and include anti-triggers in `description`.
5. **No private CAD data or local machine paths:** Never commit proprietary models, rendered user projects (`runs/`), personal usernames, or local drive paths.

## Verification Before Opening a PR

```bash
uv run ruff check src tests
uv run pytest -m unit -v
uv build
```

If Blender is installed locally, also run:

```bash
uv run pytest -m integration -v
```
