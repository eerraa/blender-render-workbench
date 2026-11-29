"""Shared pytest fixtures isolating BRW OS config/cache/runtime/workspace directories."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_brw_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """Keep tests deterministic and isolated from the developer's personal OS config/runtime/runs."""
    monkeypatch.setenv("BRW_CONFIG_DIR", str(tmp_path / "_brw_config"))
    monkeypatch.setenv("BRW_RUNTIME_DIR", str(tmp_path / "_brw_runtime"))
    monkeypatch.setenv("BRW_WORKSPACE", str(tmp_path / "_brw_runs"))
    monkeypatch.delenv("BRW_ALLOWED_ROOTS", raising=False)
    if request.node.get_closest_marker("gpu") is None:
        monkeypatch.setenv("BRW_CACHE_DIR", str(tmp_path / "_brw_cache"))
