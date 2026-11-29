"""Unit tests for recipe merging, Tier-1 material groups & extensions, overlays, and CAD options."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import trimesh

from brw import cad, config, engine

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_STEP = Path(__file__).resolve().parents[1] / "fixtures" / "sample_cube.step"


def _make_box_glb(path: Path, name: str = "TopCase") -> Path:
    scene = trimesh.Scene()
    scene.add_geometry(trimesh.creation.box(extents=[50.0, 30.0, 10.0]), node_name=name, geom_name=name)
    scene.export(str(path))
    return path


def test_deep_merge_rfc7396_and_empty_lights() -> None:
    base = {
        "studio": {"lights": [{"name": "Key"}], "hdri_path": "a.exr"},
        "render": {"exposure": 0.5},
    }
    merged = config.deep_merge(
        base,
        {
            "studio": {"lights": [], "hdri_path": None},
            "new_obj": {"keep": 1, "drop": None},
        },
    )
    assert merged["studio"]["lights"] == []
    assert "hdri_path" not in merged["studio"]
    assert merged["render"]["exposure"] == 0.5
    assert merged["new_obj"] == {"keep": 1}


def test_material_group_upsert_and_position_first(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "case.glb")
    engine.create_run(glb, name="ext-test", workspace=ws)

    # User sets catch-all case material
    engine.update_recipe(
        "ext-test",
        {"materials": {"assignments": [{"match": "*", "material": "anodized_alu_silver"}]}},
        workspace=ws,
    )

    # Extension prepends its own tagged group ahead of catch-all rule (`position="first"`)
    res1 = engine.set_material_rules(
        "ext-test",
        [
            {"match": "*kc_alpha*", "material": "pbt_matte_offwhite"},
            {"match": "*kc_mod*", "material": "pbt_matte_charcoal"},
        ],
        group="keycaps",
        position="first",
        workspace=ws,
    )
    assert res1["group_rule_count"] == 2
    assert res1["total_rule_count"] == 3
    assert res1["position"] == "first"

    assignments = engine.get_run("ext-test", workspace=ws)["recipe"]["materials"]["assignments"]
    assert [a["match"] for a in assignments] == ["*kc_alpha*", "*kc_mod*", "*"]

    # Extension appends a colorway update with default position="last"
    engine.set_material_rules(
        "ext-test",
        [{"match": "*kc_alpha*", "material": "abs_satin_black"}],
        group="keycaps",
        workspace=ws,
    )
    assignments_last = engine.get_run("ext-test", workspace=ws)["recipe"]["materials"]["assignments"]
    assert [a["match"] for a in assignments_last] == ["*", "*kc_alpha*"]
    assert assignments_last[1]["group"] == "keycaps"

    # Clearing group removes only extension rules
    engine.set_material_rules("ext-test", [], group="keycaps", workspace=ws)
    assignments_after = engine.get_run("ext-test", workspace=ws)["recipe"]["materials"]["assignments"]
    assert len(assignments_after) == 1
    assert assignments_after[0]["match"] == "*"


def test_generated_assembly_allowed_under_restricted_roots_without_duplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "runs"
    cad_root = tmp_path / "cad_inputs"
    cad_root.mkdir()
    glb = _make_box_glb(cad_root / "case.glb")

    monkeypatch.setenv("BRW_ALLOWED_ROOTS", str(cad_root))
    info = engine.create_run(glb, name="gen-sdk", workspace=ws)

    # Simulate an external extension (e.g. keycaps) writing directly to run's generated_dir
    gen_glb = _make_box_glb(Path(info["generated_dir"]) / "keycaps_all.glb", name="KC_A")
    res = engine.add_assembly(
        "gen-sdk",
        gen_glb,
        assembly_id="keycaps",
        overwrite=True,
        workspace=ws,
    )
    assert res["added_assembly"]["id"] == "keycaps"
    assert Path(res["added_assembly"]["model_path"]).resolve() == gen_glb.resolve()
    assert Path(res["added_assembly"]["copied_original"]).resolve() == gen_glb.resolve()
    assert not (ws / "gen-sdk" / "assemblies" / "keycaps" / "original").exists()


def test_get_run_is_pure_read_only(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "case.glb")
    created = engine.create_run(glb, name="readonly-check", workspace=ws)
    gen_dir = Path(created["generated_dir"])
    gen_dir.rmdir()
    assert not gen_dir.exists()

    info = engine.get_run("readonly-check", workspace=ws)
    assert info["generated_dir"] == str(gen_dir)
    assert not gen_dir.exists()


def test_extension_data_merge_run_name_pin_and_tessellate_batch(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "case.glb")
    engine.create_run(glb, name="pub-sdk", workspace=ws)

    # Patching from another run's recipe.json must NEVER corrupt run_name
    engine.update_recipe("pub-sdk", {"run_name": "other-run", "render": {"exposure": -0.2}}, workspace=ws)
    assert engine.get_run("pub-sdk", workspace=ws)["recipe"]["run_name"] == "pub-sdk"

    # set_extension_data(..., merge=True) preserves sibling metadata atomically
    engine.set_extension_data("pub-sdk", "keycaps", {"layout": "60-wkl", "hover_mm": 5.92}, workspace=ws)
    engine.set_extension_data("pub-sdk", "keycaps", {"colorway": "wob"}, merge=True, workspace=ws)
    info = engine.get_run("pub-sdk", workspace=ws)
    assert info["recipe"]["extensions"]["keycaps"] == {
        "layout": "60-wkl",
        "hover_mm": 5.92,
        "colorway": "wob",
    }

    # Keycaps Tier-1 option: single isolated batch worker converts multiple STEP files with custom flags
    out_glb1 = tmp_path / "keycap_single.glb"
    out_glb2 = tmp_path / "keycap_faces.glb"
    batch_res = cad.tessellate_batch(
        [
            {"input_path": FIXTURE_STEP, "output_glb": out_glb1, "tessellation": "draft"},
            {
                "input_path": FIXTURE_STEP,
                "output_glb": out_glb2,
                "tessellation": "draft",
                "merge_primitives": False,
                "include_materials": False,
            },
        ]
    )
    assert len(batch_res) == 2
    assert out_glb1.is_file() and batch_res[0]["size_bytes"] > 0
    assert out_glb2.is_file() and batch_res[1]["size_bytes"] > 0


def test_render_output_tag_validation_and_passthrough(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "case.glb")
    engine.create_run(glb, name="tag-run", workspace=ws)

    fake_bin = tmp_path / "fake_blender"
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setenv("BRW_BLENDER_BIN", str(fake_bin))

    with pytest.raises(ValueError, match="output_tag"):
        engine.render_run("tag-run", output_tag="../escape", workspace=ws)


def test_user_material_overlay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "cfg"
    mat_dir = cfg_dir / "materials"
    mat_dir.mkdir(parents=True)
    (mat_dir / "custom.json").write_text(
        json.dumps({"my_custom_titanium": {"description": "Sandblasted Ti", "metallic": 1.0, "roughness": 0.35}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("BRW_CONFIG_DIR", str(cfg_dir))
    presets = config.load_material_presets()
    assert "anodized_alu_silver" in presets
    assert "my_custom_titanium" in presets


def test_render_scene_has_blender42_use_nodes_and_unique_material_guards() -> None:
    text = (ROOT / "src" / "brw" / "blender_runtime" / "render_scene.py").read_text(encoding="utf-8")
    assert "def _enable_nodes(" in text
    assert "use_nodes" in text
    assert "def _assign_unique_material(" in text
