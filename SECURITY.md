# Security Policy & Threat Model

## Scope & Threat Model

`blender-render-workbench` runs locally on a developer's workstation to convert CAD/3D files and render them using a locally installed Blender binary.

### Built-in Defenses

1. **Zero Arbitrary Code Execution in Live Bridge**:
   - The Live Blender GUI Bridge does **not** expose any arbitrary Python execution endpoint (`exec_python` / `live_exec` is intentionally absent).
   - Only read-only structured commands are supported: `ping`, `scene_info`, and `get_camera`.
2. **Zero Global Blender Mutation & Isolated GUI Boot**:
   - Setup and CLI commands never install global Blender add-ons and never modify Blender user preferences (`save_userpref()`).
   - Real-time sessions (`brw open <run> --live` / MCP `open_scene(live=True)`) launch Blender with `--factory-startup --disable-autoexec --python <live_bridge_boot.py>` so legacy user add-ons and embedded `.blend` scripts cannot auto-execute, and the bridge exits when Blender closes.
3. **Authenticated Ephemeral Localhost Transport**:
   - Live sessions bind strictly to `127.0.0.1:0` (OS-assigned ephemeral port, using `SO_EXCLUSIVEADDRUSE` on Windows).
   - Each session generates a 256-bit random Bearer token stored in the OS per-user runtime directory (POSIX `0600` via `O_CREAT|O_EXCL` failing closed on permission error; Windows per-user `%LOCALAPPDATA%` ACL). Session tokens are never written inside a shareable `run_dir`. If you move this directory (`BRW_RUNTIME_DIR`, `BRW_CACHE_DIR` on Windows, or the matching `brw-mcp` options), it takes the permissions of the folder you choose on Windows, so pick one only your account can read.
   - Clients strictly enforce numeric loopback (`127.0.0.1`) before transmitting tokens, verify the connected Blender `filepath` matches the target run's `scene.blend`, and check session ownership before cleanup.
   - Incoming TCP frames are size-capped (64 KiB), parsed strictly as single-line JSON (rejecting HTTP/WebSocket cross-protocol frames), and verified via constant-time `hmac.compare_digest` before enqueuing.
4. **Path Confinement, Symlink Defense & Process Isolation**:
   - Identifiers (`run_name`, `camera_name`, `profile`, `assembly_id`, `group`) are validated against `safe_name()` (blocking traversal, Windows reserved device names like `CON`/`NUL`/`AUX`, and trailing dots). Resolved paths are checked for symlink/NTFS-junction escapes.
   - MCP tools do **not** accept arbitrary `workspace` overrides; locations are controlled only by the user: the `brw-mcp` launch command (`--workspace`, `--config-dir`, `--cache-dir`, `--runtime-dir`), the environment (`BRW_WORKSPACE`, ...) or `config.toml`. The launch command has the same trust as the environment.
   - `overwrite=True` only accepts existing directories containing `run_meta.json`.
   - Overwrite safety stages the existing run into `<runs_dir>/.trash/` using atomic `os.rename`, restores it on failure, and removes the temporary backup once the new run succeeds.
   - Optional `BRW_ALLOWED_ROOTS` restricts external CAD/mesh/HDRI inputs to an explicit directory allowlist.
   - OpenCASCADE STEP tessellation (`cascadio`) runs in an isolated child subprocess (`python -P -X utf8 -m brw.cad_worker` with `cwd=<tempdir>`) so CWD modules cannot shadow stdlib imports and native C++ faults cannot crash the MCP server.
   - Render resolution, sample count, input file size, and wall-clock timeouts are capped via `config.toml`.
5. **Error Text Reaches the MCP Client**:
   - Failed MCP calls return the same messages as the CLI, which include local paths. Unexpected errors add the exception type and source line; failed renders add the Blender log, which also stays in `<run>/logs/` (last 10).
   - Live Bridge session tokens are removed from error text and from the server's stderr log.
6. **No Silent Global Agent Config Mutation**:
   - `brw mcp config` prints copy-paste snippets (`claude`, `codex`, `generic`) without modifying external config files or enabling blanket auto-approval.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories (enable Private Vulnerability Reporting on the repository) rather than opening a public issue.
