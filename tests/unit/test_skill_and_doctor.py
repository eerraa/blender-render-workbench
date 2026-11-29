"""Unit tests for single-source entry skill contract, compact MCP instructions, and `brw doctor` verdict/quick mode."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from brw import cli, engine, mcp_server

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO / "skills" / "brw"
SKILL_MD = SKILL_DIR / "SKILL.md"
LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")


def _parse_frontmatter(text: str) -> dict[str, str]:
    import yaml

    lines = text.splitlines()
    assert len(lines) >= 3 and lines[0].strip() == "---"
    end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    block = "\n".join(lines[1:end])

    class _NoDupLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen: set[object] = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            assert key not in seen, f"Duplicate YAML frontmatter key: {key!r}"
            seen.add(key)
        return loader.construct_mapping(node, deep=deep)

    _NoDupLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
    loaded = yaml.load(block, Loader=_NoDupLoader)
    assert isinstance(loaded, dict), "SKILL.md frontmatter must parse as a YAML mapping"
    return {str(k): str(v) for k, v in loaded.items()}


def test_entry_skill_is_path_neutral_and_standard_compliant() -> None:
    assert SKILL_MD.is_file(), f"missing SSOT entry skill: {SKILL_MD}"
    assert not (SKILL_DIR / "scripts").exists(), "skills/brw/ must not duplicate CLI commands under scripts/"

    text = SKILL_MD.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert len(lines) <= 100, f"SKILL.md should stay <=100 lines, got {len(lines)}"

    fm = _parse_frontmatter(text)
    assert fm.get("name") == "brw"
    assert fm.get("description")
    assert "when_to_use" not in fm
    assert "Do not use" in fm["description"]

    assert not re.search(r"\{\{[A-Z_]+\}\}", text)
    assert not re.search(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]", text)
    assert not re.search(r"\\\\[A-Za-z0-9_.-]+\\", text)

    skill_root = SKILL_DIR.resolve()
    for raw in LINK_RE.findall(text):
        target = raw.strip().split()[0]
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        path_part = target.split("#", 1)[0]
        if path_part:
            resolved = (SKILL_MD.parent / path_part).resolve()
            assert resolved.is_relative_to(skill_root)
            assert resolved.exists()


def test_mcp_instructions_stay_concise() -> None:
    lines = [ln for ln in mcp_server.INSTRUCTIONS.strip().splitlines() if ln.strip()]
    assert len(lines) <= 6, f"MCP INSTRUCTIONS should stay compact, got {len(lines)} non-empty lines"


def test_doctor_quick_skips_blender_launch_and_cli_exits_nonzero_on_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake_blender = tmp_path / "blender.exe"
    fake_blender.write_bytes(b"")

    def _forbid(*_a: object, **_kw: object) -> None:
        raise AssertionError("doctor --quick must never launch Blender")

    monkeypatch.setattr(engine, "get_blender_version", _forbid)
    monkeypatch.setattr(engine, "probe_blender_gpu", _forbid)
    monkeypatch.setattr(engine.config, "find_blender_bin", lambda: fake_blender)

    rc_ok = cli.main(["--workspace", str(tmp_path / "runs"), "doctor", "--quick"])
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["ok"] is True
    assert out_ok["mode"] == "quick"
    assert out_ok["blender_version"] is None
    assert out_ok["cycles_gpu"] is None

    # Missing Blender must produce ok=False and exit code 1.
    monkeypatch.setattr(engine.config, "find_blender_bin", lambda: None)
    rc_fail = cli.main(["--workspace", str(tmp_path / "runs"), "doctor", "--quick"])
    out_fail = json.loads(capsys.readouterr().out)
    assert rc_fail == 1
    assert out_fail["ok"] is False
    assert any("Blender executable not found" in w for w in out_fail["warnings"])


def test_public_hygiene_and_required_repo_files() -> None:
    for req in (
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "SECURITY.md",
        "CONTRIBUTING.md",
        "CHANGELOG.md",
        "skills/brw/SKILL.md",
    ):
        assert (REPO / req).is_file(), f"missing required public repo file: {req}"

    pat = re.compile(
        r"([A-Za-z]:[\\/]Users[\\/](?!<|user|runner|example|your)[A-Za-z0-9._-]+"
        r"|@[A-Za-z0-9.-]*(?:gmail|naver|daum|hanmail)\.com"
        r"|gh[po]_[A-Za-z0-9]{20,}"
        r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)",
        re.IGNORECASE,
    )
    local_deny = os.environ.get("LOCAL_PRIVACY_DENY_REGEX", "").strip()
    local_pat = re.compile(local_deny, re.IGNORECASE) if local_deny else None
    files = subprocess.check_output(["git", "ls-files"], cwd=REPO, text=True).splitlines()
    hits: list[str] = []
    for rel in files:
        p = REPO / rel
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for idx, line in enumerate(text.splitlines(), 1):
            if pat.search(line) or (local_pat is not None and local_pat.search(line)):
                # Redact line body so CI logs never echo matched secrets/PII
                hits.append(f"{rel}:{idx}")
    assert hits == [], "private/personal strings detected at: " + ", ".join(hits)
