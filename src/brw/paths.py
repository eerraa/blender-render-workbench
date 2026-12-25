"""OS-standard directory resolution, identifier validation, and path confinement guards."""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

from platformdirs import user_cache_dir, user_config_dir, user_data_dir, user_runtime_dir

APP_NAME = "brw"
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def safe_name(value: str, label: str = "identifier") -> str:
    """Validate an identifier used in filenames or directory names.

    Blocks path traversal, leading/trailing dots, control chars, and Windows reserved device names.
    """
    raw = str(value).strip()
    if not raw or ".." in raw or raw.endswith(".") or not SAFE_NAME_RE.match(raw):
        raise ValueError(
            f"Invalid {label} {value!r}. Must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$, "
            "not contain '..', and not end with '.'."
        )
    stem = raw.split(".", 1)[0].upper()
    if stem in WINDOWS_RESERVED_NAMES:
        raise ValueError(f"Invalid {label} {value!r}: reserved OS device name.")
    return raw


def slugify_name(value: str, fallback: str = "run") -> str:
    """Sanitize a free-form stem (e.g. CAD filename) into a valid safe_name."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value).strip())
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("-._")
    cleaned = cleaned[:64].rstrip("-._")
    if not cleaned:
        return fallback
    try:
        return safe_name(cleaned)
    except ValueError:
        return f"{fallback}-{cleaned[:48]}".rstrip("-._")


def is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or a Windows NTFS junction / reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if sys.platform == "win32":
        attrs = getattr(st, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if attrs & reparse_flag:
            return True
    return False


def ensure_within(base_dir: Path, target_path: Path, *, reject_symlinks: bool = True) -> Path:
    """Resolve target_path and verify it stays strictly within base_dir without symlink/junction escape."""
    base_resolved = base_dir.resolve()
    target_resolved = target_path.resolve()

    if target_resolved != base_resolved and base_resolved not in target_resolved.parents:
        raise ValueError(f"Path escapes allowed directory ({base_resolved}): {target_path}")

    if reject_symlinks:
        try:
            rel = target_path.relative_to(base_dir)
            cur = base_dir
            for part in rel.parts:
                cur = cur / part
                if cur.exists() and is_reparse_or_symlink(cur):
                    raise ValueError(f"Symlink or junction not permitted inside workspace: {cur}")
        except ValueError as exc:
            if "Symlink or junction" in str(exc):
                raise
            if target_path.exists() and is_reparse_or_symlink(target_path):
                raise ValueError(f"Symlink or junction not permitted: {target_path}") from exc

    return target_resolved


def check_allowed_input_root(
    input_path: Path, *, extra_allowed_roots: list[Path] | None = None
) -> Path:
    """Resolve input_path and enforce optional BRW_ALLOWED_ROOTS allowlist if configured."""
    resolved = input_path.expanduser().resolve()
    raw_roots = os.environ.get("BRW_ALLOWED_ROOTS", "").strip()
    if not raw_roots:
        return resolved

    allowed = [Path(p).expanduser().resolve() for p in raw_roots.split(os.pathsep) if p.strip()]
    for extra in extra_allowed_roots or []:
        allowed.append(extra.expanduser().resolve())

    for root in allowed:
        if resolved == root or root in resolved.parents:
            return resolved
    raise PermissionError(
        f"Input path {resolved} is outside BRW_ALLOWED_ROOTS ({', '.join(str(r) for r in allowed)})."
    )


def read_json(path: Path, *, encoding: str = "utf-8") -> Any:
    """Parse a JSON file; a parse error keeps its type and text and gains a note naming the file."""
    try:
        return json.loads(path.read_text(encoding=encoding))
    except ValueError as exc:
        exc.add_note(f"While reading {path}")
        raise


def get_package_dir() -> Path:
    return Path(__file__).resolve().parent


def get_data_dir() -> Path:
    return get_package_dir() / "data"


def get_blender_runtime_script(filename: str) -> Path:
    script = get_package_dir() / "blender_runtime" / filename
    if not script.is_file():
        raise FileNotFoundError(f"Blender runtime script missing: {script}")
    return script.resolve()


def get_config_dir() -> Path:
    env = os.environ.get("BRW_CONFIG_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path(user_config_dir(APP_NAME, appauthor=False)).resolve()


def get_config_path() -> Path:
    return get_config_dir() / "config.toml"


def get_cache_dir() -> Path:
    env = os.environ.get("BRW_CACHE_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return Path(user_cache_dir(APP_NAME, appauthor=False)).resolve()


def get_assets_cache_dir() -> Path:
    return get_cache_dir() / "assets"


def get_runtime_dir() -> Path:
    """Return OS per-user runtime directory for authenticated Live Bridge session files."""
    env = os.environ.get("BRW_RUNTIME_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    if sys.platform == "win32":
        return get_cache_dir() / "runtime" / "live"
    return Path(user_runtime_dir(APP_NAME, appauthor=False)).resolve() / "live"


def get_runs_dir(workspace: str | Path | None = None, configured_workspace: str | None = None) -> Path:
    """Resolve runs root: explicit arg > BRW_WORKSPACE > config.workspace > OS user_data_dir/brw/runs."""
    if workspace:
        return Path(workspace).expanduser().resolve()
    env_ws = os.environ.get("BRW_WORKSPACE", "").strip()
    if env_ws:
        return Path(env_ws).expanduser().resolve()
    if configured_workspace:
        return Path(configured_workspace).expanduser().resolve()
    return (Path(user_data_dir(APP_NAME, appauthor=False)) / "runs").resolve()
