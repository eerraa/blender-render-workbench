"""Opt-in hardware GPU (OptiX) + HDRI + multi-assembly render verification."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import trimesh
from PIL import Image

from brw import config, engine

pytestmark = pytest.mark.gpu


def _make_box_glb(path: Path, extents: list[float], z: float, name: str) -> Path:
    scene = trimesh.Scene()
    m = trimesh.creation.box(extents=extents)
    m.apply_translation([0.0, 0.0, z])
    scene.add_geometry(m, node_name=name, geom_name=name)
    scene.export(str(path))
    return path


def test_optix_multi_assembly_and_hdri(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BRW_DEVICE", raising=False)
    info = engine.doctor(probe_gpu=True)
    if not info.get("blender_bin"):
        pytest.skip("Blender not installed")
    gpu_backends = (info.get("cycles_gpu") or {}).get("backends", {})
    if "OPTIX" not in gpu_backends:
        pytest.skip("OPTIX GPU not available on this machine")

    ws = tmp_path / "runs"
    case_glb = _make_box_glb(tmp_path / "case.glb", [160.0, 80.0, 18.0], 9.0, "TopCase_Aluminum")
    pcb_glb = _make_box_glb(tmp_path / "pcb.glb", [148.0, 68.0, 1.6], 14.0, "Board_FR4")

    hdris = config.list_hdris()
    hdri_name = hdris[0]["filename"] if hdris else None

    engine.create_run(case_glb, name="gpu-optix-smoke", profile="studio-clean", hdri=hdri_name, workspace=ws)
    engine.add_assembly(
        "gpu-optix-smoke",
        pcb_glb,
        assembly_id="pcb",
        prefix="pcb",
        offset_mm=[0.0, 0.0, 2.0],
        workspace=ws,
    )
    engine.update_recipe(
        "gpu-optix-smoke",
        {
            "materials": {
                "assignments": [
                    {"match": "*topcase*", "material": "anodized_alu_silver"},
                    {"match": "pcb_board*", "material": "pcb_gloss_red"},
                ]
            }
        },
        workspace=ws,
    )

    report = engine.render_run(
        "gpu-optix-smoke", mode="preview", cameras=["hero"], save_blend=False, samples=24, workspace=ws
    )
    assert report["ok"] is True
    assert report["gpu"]["compute_device_type"] == "OPTIX"
    out_png = Path(report["outputs"][0]["path"])
    assert out_png.is_file()
    assert float(np.asarray(Image.open(out_png)).std()) > 5.0
