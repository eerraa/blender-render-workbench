# Third-Party Notices & Licensing Boundaries

## 1. Repository License Breakdown (`MIT AND GPL-3.0-or-later AND CC0-1.0`)

| Component | Path | License | Full Text |
| :--- | :--- | :--- | :--- |
| Core Engine, CLI, MCP Server | `src/brw/*.py` | **MIT** | [`LICENSES/MIT.txt`](LICENSES/MIT.txt) |
| Blender `bpy` Runtime Scripts | `src/brw/blender_runtime/*.py` | **GPL-3.0-or-later** | [`LICENSES/GPL-3.0-or-later.txt`](LICENSES/GPL-3.0-or-later.txt) |
| Built-in Studio Profiles, Material Presets & Catalogs | `src/brw/data/**` | **CC0-1.0** | [`LICENSES/CC0-1.0.txt`](LICENSES/CC0-1.0.txt) |

The outer core, CLI, and MCP server (`src/brw/*.py`) do not import `bpy`; they communicate with user-installed Blender solely via separate subprocess execution and authenticated localhost JSON IPC.

## 2. External Runtime Dependencies (Not Redistributed in Git)

- **Blender** (user-installed binary) — GNU General Public License v3.0 or later (<https://www.blender.org/about/license/>).
- **Poly Haven Studio HDRIs** (optional on-demand download via `brw assets fetch-hdris`) — CC0-1.0 Universal (<https://polyhaven.com/license>). Verified against Poly Haven API MD5, byte size, and OpenEXR magic header (`\x76\x2f\x31\x01`).
- **cascadio / OpenCASCADE Technology (OCCT)** — Installed via PyPI (`cascadio`); OpenCASCADE is licensed under LGPL-2.1-only with OCCT exception.
- **trimesh** — MIT License.
- **mcp** (Model Context Protocol Python SDK) — MIT License.
- **Pillow** — MIT-CMU License.
- **NumPy** — BSD-3-Clause License.
- **platformdirs** — MIT License.
