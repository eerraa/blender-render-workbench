"""CI lint enforcing MIT/GPL/CC0 license compliance, bpy boundary, and zero exec_python/live_exec."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
GPL_HEADER = "SPDX-License-Identifier: GPL-3.0-or-later"
BPY_IMPORT_RE = re.compile(
    r"(^\s*(?:import|from)\s+(?:bpy|bmesh|mathutils)\b|\bimport\s+(?:bpy|bmesh|mathutils)\b)",
    re.MULTILINE,
)


def test_required_oss_legal_files_and_verbatim_gpl() -> None:
    for rel in (
        "LICENSE",
        "LICENSES/MIT.txt",
        "LICENSES/GPL-3.0-or-later.txt",
        "LICENSES/CC0-1.0.txt",
        "THIRD_PARTY_NOTICES.md",
        "SECURITY.md",
    ):
        assert (ROOT / rel).is_file(), f"Missing required OSS document: {rel}"

    gpl_text = (ROOT / "LICENSES" / "GPL-3.0-or-later.txt").read_text(encoding="utf-8")
    assert "GNU GENERAL PUBLIC LICENSE" in gpl_text
    assert "Version 3, 29 June 2007" in gpl_text
    assert "END OF TERMS AND CONDITIONS" in gpl_text
    assert len(gpl_text) > 30000

    cc0_text = (ROOT / "LICENSES" / "CC0-1.0.txt").read_text(encoding="utf-8")
    assert "CC0 1.0 Universal" in cc0_text

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["license"] == "MIT AND GPL-3.0-or-later AND CC0-1.0"


def test_removed_legacy_addons_and_plugins_stay_gone() -> None:
    assert not (ROOT / "addons").exists(), "Legacy standalone addons/ must remain removed"
    assert not (ROOT / "src" / "brw" / "plugins.py").exists(), "Removed plugins.py must stay deleted"


def test_bpy_gpl_boundary() -> None:
    gpl_allowed_dir = (ROOT / "src" / "brw" / "blender_runtime").resolve()

    for py_file in (ROOT / "src").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        resolved = py_file.resolve()
        in_gpl_zone = gpl_allowed_dir in resolved.parents

        if in_gpl_zone:
            assert GPL_HEADER in text, f"Missing GPL SPDX header in Blender runtime file: {py_file}"
        else:
            assert not BPY_IMPORT_RE.search(text), (
                f"MIT-licensed file {py_file} must not import or inline `bpy`! Move bpy code to src/brw/blender_runtime/."
            )


def test_no_exec_python_or_live_exec_anywhere_in_src() -> None:
    for py_file in (ROOT / "src").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert 'command == "exec_python"' not in text, f"Forbidden exec_python handler in {py_file}"
        assert "def live_exec(" not in text, f"Forbidden live_exec MCP tool in {py_file}"
