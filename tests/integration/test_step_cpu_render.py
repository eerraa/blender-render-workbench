"""Integration tests: real STEP -> cascadio worker -> Cycles CPU+OIDN PNG, background jobs, & MCP stdio."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from brw import config, engine, jobs

pytestmark = pytest.mark.integration

FIXTURE_STEP = Path(__file__).resolve().parents[1] / "fixtures" / "sample_cube.step"


@pytest.mark.skipif(config.find_blender_bin() is None, reason="Blender binary not installed")
def test_step_to_cpu_png_e2e_and_background_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "runs"
    monkeypatch.setenv("BRW_WORKSPACE", str(ws))
    monkeypatch.setenv("BRW_DEVICE", "CPU")

    created = engine.create_run(
        FIXTURE_STEP,
        name="step-cpu-smoke",
        profile="studio-clean",
        workspace=ws,
    )
    assert created["run_name"] == "step-cpu-smoke"
    assert created["meta"]["schema_version"] == 1
    assert created["parts"]["part_count"] >= 1

    engine.set_material_rules(
        "step-cpu-smoke",
        [{"match": "*", "material": "anodized_alu_silver"}],
        group="smoke",
        position="first",
        workspace=ws,
    )
    engine.set_extension_data("step-cpu-smoke", "smoke_ext", {"tag": "v0.1"}, workspace=ws)

    report = engine.render_run(
        "step-cpu-smoke",
        mode="preview",
        cameras=["hero"],
        save_blend=True,
        samples=8,
        output_tag="v1",
        workspace=ws,
    )
    assert report["ok"] is True
    assert report["gpu"]["device_mode"] == "CPU"
    assert Path(report["scene_blend"]).is_file()

    out_png = Path(report["outputs"][0]["path"])
    assert out_png.name == "preview_v1_hero.png"
    assert out_png.is_file()
    img = Image.open(out_png)
    arr = np.asarray(img)
    assert img.size == (1200, 900)
    assert float(arr.std()) > 5.0

    # Verify background RenderJobManager lifecycle end-to-end
    mgr = jobs.RenderJobManager()
    try:
        started = mgr.start_job(
            run_name="step-cpu-smoke",
            mode="preview",
            cameras=["hero"],
            save_blend=False,
            samples=4,
        )
        deadline = time.monotonic() + 120.0
        st = started
        while st["status"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.25)
            st = mgr.get_status(started["job_id"])
        assert st["status"] == "completed", st
        assert st["result"]["ok"] is True
    finally:
        mgr.shutdown_all()


def test_mcp_stdio_roundtrip(tmp_path: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def _run() -> set[str]:
        env = dict(os.environ)
        env["BRW_WORKSPACE"] = str(tmp_path / "runs")
        params = StdioServerParameters(
            command=sys.executable,
            args=["-P", "-X", "utf8", "-m", "brw.mcp_server"],
            env=env,
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools_resp = await session.list_tools()
                cat = await session.call_tool("catalog", {"kind": "runs"})
                assert not cat.is_error
                return {t.name for t in tools_resp.tools}

    names = asyncio.run(_run())
    assert len(names) == 13
    assert "create_run" in names
    assert "render" in names
    assert "render_status" in names
    assert "live_exec" not in names
