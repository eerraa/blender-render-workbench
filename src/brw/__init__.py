"""Blender Render Workbench — public Python SDK for CAD/STEP photorealistic Cycles rendering."""

from __future__ import annotations

from .cad import TESSELLATION_PRESETS, tessellate_batch, tessellate_step
from .config import (
    VERSION as __version__,
)
from .config import (
    fetch_hdris,
    list_hdris,
    list_profiles,
    load_config,
    load_material_presets,
)
from .engine import (
    SCHEMA_VERSION,
    add_assembly,
    create_run,
    doctor,
    get_run,
    list_runs,
    open_scene,
    remove_assembly,
    render_run,
    set_extension_data,
    set_material_rules,
    sync_live_camera,
    update_recipe,
)

__all__ = [
    "__version__",
    "SCHEMA_VERSION",
    "TESSELLATION_PRESETS",
    "add_assembly",
    "create_run",
    "doctor",
    "fetch_hdris",
    "get_run",
    "list_hdris",
    "list_profiles",
    "list_runs",
    "load_config",
    "load_material_presets",
    "open_scene",
    "remove_assembly",
    "render_run",
    "set_extension_data",
    "set_material_rules",
    "sync_live_camera",
    "tessellate_batch",
    "tessellate_step",
    "update_recipe",
]
