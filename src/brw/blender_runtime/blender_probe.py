# SPDX-License-Identifier: GPL-3.0-or-later
"""Multi-backend Blender & Cycles GPU probe executed inside headless Blender.

Invoked by `brw.engine.probe_blender_gpu`:
    blender --background --factory-startup --disable-autoexec --python-exit-code 1 \
            --python blender_probe.py
"""

from __future__ import annotations

import json
from typing import Any

import bpy

BACKENDS = ("OPTIX", "CUDA", "HIP", "ONEAPI", "METAL")


def main() -> None:
    prefs = bpy.context.preferences.addons["cycles"].preferences
    backends_found: dict[str, list[dict[str, Any]]] = {}
    recommended_backend = "CPU"
    recommended_devices: list[str] = []

    for backend in BACKENDS:
        try:
            prefs.compute_device_type = backend
            prefs.get_devices()
            matching = [
                {"name": d.name, "type": d.type, "use": bool(d.use)}
                for d in prefs.devices
                if d.type == backend
            ]
            if matching:
                backends_found[backend] = matching
                if recommended_backend == "CPU":
                    recommended_backend = backend
                    recommended_devices = [d["name"] for d in matching]
        except Exception:
            continue

    payload = {
        "version": bpy.app.version_string,
        "version_tuple": list(bpy.app.version),
        "recommended_device_mode": "GPU" if recommended_backend != "CPU" else "CPU",
        "recommended_backend": recommended_backend,
        "recommended_devices": recommended_devices,
        "backends": backends_found,
    }
    print("BRW_PROBE_JSON:" + json.dumps(payload, ensure_ascii=False))


if __name__ == "__main__":
    main()
