"""Unit tests for security hardening, path confinement, overwrite safety, pipe deadlock, and CWD isolation."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
import trimesh

from brw import cad, cli, config, engine, live_client, paths

pytestmark = pytest.mark.unit

FIXTURE_STEP = Path(__file__).resolve().parents[1] / "fixtures" / "sample_cube.step"


def _make_box_glb(path: Path) -> Path:
    scene = trimesh.Scene()
    mesh = trimesh.creation.box(extents=[40.0, 20.0, 10.0])
    scene.add_geometry(mesh, node_name="Housing", geom_name="Housing")
    scene.export(str(path))
    return path


def test_safe_name_blocks_traversal_and_windows_reserved_names() -> None:
    assert paths.safe_name("hero") == "hero"
    assert paths.safe_name("kb-v1.2_final") == "kb-v1.2_final"
    for bad in (
        "",
        "..",
        "../evil",
        "a/b",
        r"a\b",
        ".hidden",
        "x/../y",
        "a" * 65,
        "cam name",
        "CON",
        "con.json",
        "PRN",
        "AUX",
        "NUL",
        "COM1",
        "LPT9.txt",
        "trailing.",
    ):
        with pytest.raises(ValueError):
            paths.safe_name(bad)


def test_profile_traversal_blocked() -> None:
    with pytest.raises(ValueError):
        config.load_profile("../pyproject")


def test_allowed_input_roots_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    ok_file = _make_box_glb(allowed / "part.glb")
    bad_file = _make_box_glb(outside / "part.glb")

    monkeypatch.setenv("BRW_ALLOWED_ROOTS", str(allowed))
    assert paths.check_allowed_input_root(ok_file) == ok_file.resolve()
    with pytest.raises(PermissionError):
        paths.check_allowed_input_root(bad_file)


def test_overwrite_rollback_preserves_existing_run_on_failure(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    good_glb = _make_box_glb(tmp_path / "good.glb")
    created = engine.create_run(good_glb, name="demo-run", workspace=ws)
    engine.update_recipe("demo-run", {"render": {"exposure": 0.75}}, workspace=ws)

    # Lock file must live OUTSIDE the run dir
    assert (ws / ".locks" / "demo-run.lock").is_file()
    assert not (Path(created["run_dir"]) / ".brw.lock").exists()

    bad_step = tmp_path / "corrupt.step"
    bad_step.write_text("NOT A VALID STEP FILE", encoding="utf-8")

    with pytest.raises(RuntimeError):
        engine.create_run(bad_step, name="demo-run", overwrite=True, workspace=ws)

    restored = engine.get_run("demo-run", workspace=ws)
    assert restored["recipe"]["render"]["exposure"] == 0.75
    assert Path(created["run_dir"]).is_dir()


def test_overwrite_refuses_non_run_directory(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    victim = ws / "important-dir"
    victim.mkdir(parents=True)
    precious = victim / "notes.txt"
    precious.write_text("do not delete", encoding="utf-8")

    good_glb = _make_box_glb(tmp_path / "good.glb")
    with pytest.raises(ValueError, match="not a brw run"):
        engine.create_run(good_glb, name="important-dir", overwrite=True, workspace=ws)

    assert precious.read_text(encoding="utf-8") == "do not delete"


def test_failed_new_run_cleans_up_partial_directory(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    bad_step = tmp_path / "broken.step"
    bad_step.write_text("BROKEN STEP", encoding="utf-8")

    with pytest.raises(RuntimeError):
        engine.create_run(bad_step, name="never-created", workspace=ws)

    assert not (ws / "never-created").exists()


def test_gltf_external_uri_rejected(tmp_path: Path) -> None:
    gltf = tmp_path / "external.gltf"
    gltf.write_text(
        json.dumps({"asset": {"version": "2.0"}, "buffers": [{"uri": "external.bin", "byteLength": 16}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="external URI"):
        cad.validate_mesh_external_refs(gltf)


def test_render_caps_enforced_from_config_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "part.glb")
    engine.create_run(glb, name="cap-test", workspace=ws)

    cfg_path = paths.get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text("[limits]\nmax_samples = 64\n", encoding="utf-8")

    fake_bin = tmp_path / "fake_blender"
    fake_bin.write_text("", encoding="utf-8")
    monkeypatch.setenv("BRW_BLENDER_BIN", str(fake_bin))

    with pytest.raises(ValueError, match="max_samples"):
        engine.render_run("cap-test", mode="preview", samples=512, workspace=ws)


def test_camera_name_traversal_blocked_in_update_recipe(tmp_path: Path) -> None:
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "part.glb")
    engine.create_run(glb, name="cam-guard", workspace=ws)
    with pytest.raises(ValueError, match="camera_name"):
        engine.update_recipe(
            "cam-guard",
            {"cameras": {"presets": {"../escape": {"lens_mm": 50.0}}}},
            workspace=ws,
        )


def test_bom_settings_tolerated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_dir = tmp_path / "cfg"
    prof_dir = cfg_dir / "profiles"
    prof_dir.mkdir(parents=True)
    monkeypatch.setenv("BRW_CONFIG_DIR", str(cfg_dir))
    (prof_dir / "custom-bom.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"name": "custom-bom", "description": "BOM test"}).encode("utf-8")
    )
    loaded = config.load_profile("custom-bom")
    assert loaded["name"] == "custom-bom"


def test_hdri_traversal_blocked_and_absolute_hdri_preserved(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        config.resolve_hdri_path("../../pyproject.toml")

    # External absolute EXR file (outside OS cache) must remain an absolute path in recipe.json
    ext_exr = tmp_path / "external_studio.exr"
    ext_exr.write_bytes(config.EXR_MAGIC + b"\x00" * 64)

    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "part.glb")
    created = engine.create_run(glb, name="abs-hdri", hdri=str(ext_exr), workspace=ws)
    recipe = json.loads(Path(created["recipe_path"]).read_text(encoding="utf-8"))
    assert recipe["studio"]["hdri_path"] == str(ext_exr.resolve())


def test_live_client_rejects_non_loopback_host(tmp_path: Path) -> None:
    rt = paths.get_runtime_dir()
    rt.mkdir(parents=True, exist_ok=True)
    (rt / "evil.json").write_text(
        json.dumps(
            {
                "session_id": "s1",
                "run_name": "evil",
                "host": "10.0.0.5",
                "port": 9999,
                "token": "secret",
                "pid": os.getpid(),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(live_client.LiveBridgeError, match="non-loopback"):
        live_client.send_live_command("ping", run_name="evil")


def test_blender_large_stdout_does_not_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression test for P0-2: >1 MB Blender stdout/stderr must never hang via pipe buffer deadlock."""
    ws = tmp_path / "runs"
    glb = _make_box_glb(tmp_path / "part.glb")
    engine.create_run(glb, name="no-deadlock", workspace=ws)

    helper_py = tmp_path / "noisy_blender.py"
    helper_py.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "job_path = Path(args[args.index('--') + 1])\n"
        "job = json.loads(job_path.read_text(encoding='utf-8'))\n"
        "sys.stdout.write('X' * 1_200_000 + '\\n')\n"
        "sys.stderr.write('Y' * 250_000 + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stderr.flush()\n"
        "report = {'ok': True, 'outputs': [], 'gpu': {'device_mode': 'CPU'}, 'scene_blend': None}\n"
        "Path(job['report_path']).write_text(json.dumps(report), encoding='utf-8')\n",
        encoding="utf-8",
    )

    if sys.platform == "win32":
        wrapper = tmp_path / "fake_blender.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{helper_py}" %*\r\n', encoding="utf-8")
    else:
        wrapper = tmp_path / "fake_blender.sh"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{helper_py}" "$@"\n', encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setenv("BRW_BLENDER_BIN", str(wrapper))
    report = engine.render_run("no-deadlock", mode="preview", cameras=["hero"], save_blend=False, workspace=ws)
    assert report["ok"] is True
    # Job files in .jobs/ must be cleaned up after completion
    jobs_dir = ws / "no-deadlock" / ".jobs"
    assert not list(jobs_dir.glob("*"))


def test_cad_worker_ignores_malicious_cwd_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression test for P0-4: python -P + cwd=tmp prevents CWD shadowing code execution."""
    poison_dir = tmp_path / "poison_cwd"
    poison_dir.mkdir()
    (poison_dir / "json.py").write_text("raise RuntimeError('POISONED CWD IMPORTED')\n", encoding="utf-8")
    monkeypatch.chdir(poison_dir)

    out_glb = tmp_path / "cube.glb"
    res = cad.tessellate_step(FIXTURE_STEP, out_glb, tessellation="draft")
    assert out_glb.is_file()
    assert res["converter"] == "cascadio"
    assert res["size_bytes"] > 0


def test_cli_open_accepts_live_and_no_live_flags() -> None:
    parser = cli._build_parser()
    assert parser.parse_args(["open", "demo"]).live is True
    assert parser.parse_args(["open", "demo", "--live"]).live is True
    assert parser.parse_args(["open", "demo", "--no-live"]).live is False
    with pytest.raises(SystemExit):
        parser.parse_args(["open", "demo", "--live", "--no-live"])
