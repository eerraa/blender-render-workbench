"""Workbench configuration (config.toml), Blender discovery, preset overlays, and verified HDRI fetching."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from . import paths

VERSION = "0.1.1"
DEFAULT_PROFILE = "studio-clean"
EXR_MAGIC = b"\x76\x2f\x31\x01"
HDRI_EXTS = {".exr", ".hdr"}

DEFAULT_LIMITS: dict[str, int] = {
    "max_input_mb": 512,
    "max_resolution": 8192,
    "max_samples": 4096,
    "render_timeout_sec": 1800,
    "cad_timeout_sec": 300,
}


def load_config() -> dict[str, Any]:
    """Load user configuration from `<user_config_dir>/brw/config.toml`."""
    cfg_path = paths.get_config_path()
    if not cfg_path.is_file():
        return {}
    try:
        with cfg_path.open("rb") as fh:
            data = tomllib.load(fh)
    except ValueError as exc:
        exc.add_note(f"While reading {cfg_path}")
        raise
    return data if isinstance(data, dict) else {}


def get_limits() -> dict[str, int]:
    """Return effective safety/resource limits (built-in defaults overridden by config.toml `[limits]`)."""
    cfg = load_config()
    limits = dict(DEFAULT_LIMITS)
    cfg_limits = cfg.get("limits")
    if isinstance(cfg_limits, dict):
        for k, v in cfg_limits.items():
            if k in limits:
                if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                    raise ValueError(f"config.toml [limits].{k} must be a positive integer, got: {v!r}")
                limits[k] = v
    return limits


def get_runs_dir(workspace: str | Path | None = None) -> Path:
    cfg = load_config()
    return paths.get_runs_dir(workspace=workspace, configured_workspace=cfg.get("workspace"))


def get_default_profile() -> str:
    cfg = load_config()
    return str(cfg.get("default_profile") or DEFAULT_PROFILE)


def _version_sort_key(path: Path) -> tuple[int, ...]:
    # Extract version numbers only from the Blender folder/binary name (not parent user paths)
    label = f"{path.parent.name}/{path.name}"
    nums = [int(x) for x in re.findall(r"\d+", label)]
    return tuple(nums) if nums else (0,)


def find_blender_bin(explicit: str | None = None) -> Path | None:
    """Discover a local Blender executable across Windows, macOS, and Linux."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_bin = os.environ.get("BRW_BLENDER_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    cfg = load_config()
    if cfg.get("blender_bin"):
        candidates.append(Path(str(cfg["blender_bin"])).expanduser())
    which = shutil.which("blender")
    if which:
        candidates.append(Path(which))

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    found: list[Path] = []
    if sys.platform == "win32":
        search_roots = [
            Path(r"C:\Program Files\Blender Foundation"),
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Blender Foundation",
        ]
        for root in search_roots:
            if root.is_dir():
                for exe in root.glob("*/blender.exe"):
                    if exe.is_file():
                        found.append(exe.resolve())
    elif sys.platform == "darwin":
        for app_bin in (
            Path("/Applications/Blender.app/Contents/MacOS/Blender"),
            Path.home() / "Applications" / "Blender.app" / "Contents" / "MacOS" / "Blender",
        ):
            if app_bin.is_file():
                found.append(app_bin.resolve())
    else:
        for linux_bin in (
            Path("/usr/bin/blender"),
            Path("/usr/local/bin/blender"),
            Path("/snap/bin/blender"),
            Path.home() / ".local" / "bin" / "blender",
        ):
            if linux_bin.is_file():
                found.append(linux_bin.resolve())

    if found:
        found.sort(key=_version_sort_key, reverse=True)
        return found[0]
    return None


def _profile_search_dirs() -> list[Path]:
    dirs: list[Path] = [paths.get_data_dir() / "profiles"]
    user_dir = paths.get_config_dir() / "profiles"
    if user_dir.is_dir():
        dirs.append(user_dir)
    return dirs


def list_profiles() -> list[dict[str, Any]]:
    by_name: dict[str, dict[str, Any]] = {}
    for idx, d in enumerate(_profile_search_dirs()):
        if not d.is_dir():
            continue
        source = "builtin" if idx == 0 else "user"
        for p in sorted(d.glob("*.json")):
            data = paths.read_json(p, encoding="utf-8-sig")
            # Use filename stem as canonical lookup ID so list_profiles() always matches load_profile()
            name = p.stem
            by_name[name] = {
                "name": name,
                "description": data.get("description", ""),
                "source": source,
                "path": str(p),
            }
    return [by_name[k] for k in sorted(by_name)]


def load_profile(name: str) -> dict[str, Any]:
    safe = paths.safe_name(name, label="profile")
    for d in reversed(_profile_search_dirs()):
        if not d.is_dir():
            continue
        cand = paths.ensure_within(d, d / f"{safe}.json")
        if cand.is_file():
            data = paths.read_json(cand, encoding="utf-8-sig")
            data.setdefault("extensions", {})
            return data

    available = [p["name"] for p in list_profiles()]
    raise FileNotFoundError(f"Profile '{safe}' not found. Available: {', '.join(available)}")


def load_material_presets() -> dict[str, dict[str, Any]]:
    """Load built-in CC0 PBR presets overlaid with `<user_config_dir>/brw/materials/*.json`."""
    merged: dict[str, dict[str, Any]] = {}
    builtin_path = paths.get_data_dir() / "materials" / "presets.json"
    if builtin_path.is_file():
        merged.update(json.loads(builtin_path.read_text(encoding="utf-8-sig")))

    user_mat_dir = paths.get_config_dir() / "materials"
    if user_mat_dir.is_dir():
        for p in sorted(user_mat_dir.glob("*.json")):
            overlay = paths.read_json(p, encoding="utf-8-sig")
            if isinstance(overlay, dict):
                merged.update(overlay)

    return merged


def load_hdri_catalog() -> dict[str, Any]:
    catalog_path = paths.get_data_dir() / "catalogs" / "hdri_catalog.json"
    if not catalog_path.is_file():
        return {"hdris": []}
    return json.loads(catalog_path.read_text(encoding="utf-8-sig"))


def list_hdris() -> list[dict[str, Any]]:
    """List installed studio HDRIs (.exr/.hdr) in OS assets cache directory."""
    cat = load_hdri_catalog()
    catalog_by_file: dict[str, dict[str, Any]] = {
        str(item["filename"]).lower(): item for item in cat.get("hdris", []) if item.get("filename")
    }

    cache_dir = paths.get_assets_cache_dir()
    if not cache_dir.is_dir():
        return []

    out: list[dict[str, Any]] = []
    for p in sorted(cache_dir.iterdir()):
        if not p.is_file() or p.suffix.lower() not in HDRI_EXTS:
            continue
        meta = catalog_by_file.get(p.name.lower(), {})
        out.append(
            {
                "name": meta.get("name", p.stem),
                "filename": p.name,
                "path": str(p.resolve()),
                "size_mb": round(p.stat().st_size / (1024 * 1024), 2),
                "description": meta.get("description", ""),
                "recommended_for": meta.get("recommended_for", []),
            }
        )
    return out


def resolve_hdri_path(hdri_spec: str) -> Path:
    """Resolve an HDRI path, filename, or catalog stem with strict cache/allowlist confinement."""
    raw = str(hdri_spec).strip()
    if raw.lower().startswith("hdri:"):
        raw = raw[5:].strip()
    if not raw:
        raise ValueError("HDRI path/name cannot be empty.")

    cand = Path(raw)
    cache_dir = paths.get_assets_cache_dir()

    if cand.is_absolute():
        resolved = paths.check_allowed_input_root(cand)
        if resolved.suffix.lower() not in HDRI_EXTS:
            raise ValueError(f"Unsupported HDRI extension '{resolved.suffix}'. Expected .exr or .hdr.")
        if not resolved.is_file():
            raise FileNotFoundError(f"HDRI file not found: {resolved}")
        return resolved

    # Relative HDRI specs MUST remain strictly inside the OS assets cache directory
    rel_candidates: list[Path] = [cache_dir / cand]
    if cand.parts and cand.parts[0].lower() == "assets" and len(cand.parts) > 1:
        rel_candidates.append(cache_dir / Path(*cand.parts[1:]))
    if not cand.suffix:
        for ext in (".exr", ".hdr"):
            rel_candidates.append(cache_dir / f"{raw}{ext}")
            rel_candidates.append(cache_dir / f"{raw}_2k{ext}")
            rel_candidates.append(cache_dir / f"{raw}_4k{ext}")

    for c in rel_candidates:
        checked = paths.ensure_within(cache_dir, c)
        if checked.is_file() and checked.suffix.lower() in HDRI_EXTS:
            return checked

    for entry in list_hdris():
        if entry["name"].lower() == raw.lower() or entry["filename"].lower() == raw.lower():
            return Path(entry["path"])

    available = [h["filename"] for h in list_hdris()]
    raise FileNotFoundError(
        f"HDRI '{hdri_spec}' not found. Installed: {', '.join(available) or '(none)'}. "
        "Run `brw assets fetch-hdris` to download CC0 studio HDRIs."
    )


def _fetch_polyhaven_exr_metadata(asset_name: str, resolution: str) -> tuple[str, str | None, int | None]:
    api_url = f"https://api.polyhaven.com/files/{asset_name}"
    req = urllib.request.Request(api_url, headers={"User-Agent": "blender-render-workbench/0.1"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    exr_info = data.get("hdri", {}).get(resolution, {}).get("exr", {})
    url = exr_info.get("url")
    md5 = exr_info.get("md5")
    size = exr_info.get("size")
    if not url:
        raise RuntimeError(f"Poly Haven API missing EXR entry for {asset_name} ({resolution})")
    return str(url), (str(md5).lower() if md5 else None), (int(size) if size else None)


def fetch_hdris(names: list[str] | None = None, *, force: bool = False) -> dict[str, Any]:
    """Download CC0 studio HDRIs into OS cache dir with Poly Haven API MD5, size, and EXR header verification."""
    cat = load_hdri_catalog()
    cache_dir = paths.get_assets_cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)

    wanted = {n.lower() for n in names} if names else None
    results: list[dict[str, Any]] = []

    for item in cat.get("hdris", []):
        name = str(item["name"])
        filename = str(item["filename"])
        resolution = str(item.get("resolution", "2k"))
        if wanted and name.lower() not in wanted and filename.lower() not in wanted:
            continue

        dest = paths.ensure_within(cache_dir, cache_dir / filename)
        if dest.is_file() and not force:
            if dest.read_bytes()[:4] == EXR_MAGIC:
                results.append({"name": name, "filename": filename, "path": str(dest), "status": "cached"})
                continue

        url, expected_md5, expected_size = _fetch_polyhaven_exr_metadata(name, resolution)
        req = urllib.request.Request(url, headers={"User-Agent": "blender-render-workbench/0.1"})
        tmp = cache_dir / f"{filename}.{uuid.uuid4().hex[:8]}.tmp"
        hasher = hashlib.md5()
        total_bytes = 0
        magic = b""
        try:
            with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out_fh:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    if len(magic) < 4:
                        magic += chunk[: 4 - len(magic)]
                    hasher.update(chunk)
                    out_fh.write(chunk)
                    total_bytes += len(chunk)

            if magic != EXR_MAGIC:
                raise RuntimeError(f"Downloaded {filename} failed OpenEXR magic header check ({magic!r}).")
            if expected_size is not None and total_bytes != expected_size:
                raise RuntimeError(
                    f"Downloaded {filename} size mismatch: got {total_bytes}, expected {expected_size}."
                )
            actual_md5 = hasher.hexdigest().lower()
            if expected_md5 is not None and actual_md5 != expected_md5:
                raise RuntimeError(
                    f"Downloaded {filename} MD5 mismatch: got {actual_md5}, expected {expected_md5}."
                )

            os.replace(tmp, dest)
            results.append(
                {
                    "name": name,
                    "filename": filename,
                    "path": str(dest),
                    "size_bytes": total_bytes,
                    "md5": actual_md5,
                    "verified_api_md5": expected_md5 is not None,
                    "status": "downloaded",
                }
            )
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    return {"cache_dir": str(cache_dir), "hdris": results}


def _strip_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_nulls(v) for k, v in value.items() if v is not None}
    return copy.deepcopy(value)


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """RFC 7396 JSON Merge Patch: None deletes keys (including inside new dicts); lists replace wholesale."""
    out = copy.deepcopy(base)
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = _strip_nulls(v)
    return out
