"""Core workbench engine shared by CLI (`brw`), MCP (`brw-mcp`), and external extensions."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

from . import cad, config, errors, live_client, paths

SCHEMA_VERSION = 1
MAX_KEPT_FAILED_LOGS = 10


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).astimezone().isoformat(timespec="seconds")


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _run_dir(run_name: str, workspace: str | Path | None = None) -> tuple[Path, Path]:
    safe = paths.safe_name(run_name, label="run_name")
    runs_root = config.get_runs_dir(workspace=workspace)
    return runs_root, paths.ensure_within(runs_root, runs_root / safe)


@contextlib.contextmanager
def _run_lock(runs_root: Path, run_name: str, timeout_sec: float = 5.0) -> Iterator[None]:
    """Cross-platform per-run advisory file lock stored OUTSIDE the run dir (`<runs_root>/.locks/`)."""
    safe = paths.safe_name(run_name, label="run_name")
    locks_dir = runs_root / ".locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = paths.ensure_within(locks_dir, locks_dir / f"{safe}.lock")
    fh = lock_path.open("a+b")
    deadline = time.monotonic() + timeout_sec
    locked = False
    try:
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Run '{safe}' is currently locked by another active brw operation."
                    ) from None
                time.sleep(0.1)
        yield
    finally:
        if locked:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Reliably terminate a subprocess and any child processes across Windows and POSIX."""
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=10,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                proc.wait(timeout=3)
            except Exception:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except OSError:
            pass


def _backup_to_trash(target: Path, runs_root: Path) -> Path | None:
    """Atomically move an existing run/assembly dir to `<runs_root>/.trash/` using os.rename."""
    if not target.exists():
        return None
    trash_root = runs_root / ".trash"
    trash_root.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = paths.ensure_within(trash_root, trash_root / f"{target.name}-{stamp}-{uuid.uuid4().hex[:6]}")
    os.rename(target, dest)
    return dest


def _restore_from_trash(trash_backup: Path | None, original: Path) -> None:
    if original.exists():
        shutil.rmtree(original, ignore_errors=True)
    if trash_backup is not None and trash_backup.exists():
        os.rename(trash_backup, original)


def _discard_trash(trash_backup: Path | None) -> None:
    if trash_backup is not None and trash_backup.exists():
        shutil.rmtree(trash_backup, ignore_errors=True)


def _validate_input_file(
    input_path: str | Path, *, extra_allowed_roots: list[Path] | None = None
) -> Path:
    src = paths.check_allowed_input_root(Path(input_path), extra_allowed_roots=extra_allowed_roots)
    if not src.is_file():
        raise FileNotFoundError(f"Input model file not found: {src}")
    ext = src.suffix.lower()
    if ext not in cad.SUPPORTED_EXTS:
        raise ValueError(
            f"Unsupported extension '{ext}'. Supported: {', '.join(sorted(cad.SUPPORTED_EXTS))}"
        )
    max_mb = config.get_limits()["max_input_mb"]
    size_mb = src.stat().st_size / (1024 * 1024)
    if size_mb > max_mb:
        raise ValueError(
            f"Input file size ({size_mb:.1f} MB) exceeds max_input_mb limit ({max_mb} MB)."
        )
    cad.validate_mesh_external_refs(src)
    return src


def get_blender_version(blender_bin: Path) -> str:
    proc = subprocess.run(
        [str(blender_bin), "--version"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    first = (proc.stdout or "").strip().splitlines()
    return first[0] if first else "unknown"


def probe_blender_gpu(blender_bin: Path) -> dict[str, Any]:
    """Run the GPL-isolated `blender_probe.py` script to report Blender version and GPU backends."""
    probe_script = paths.get_blender_runtime_script("blender_probe.py")
    proc = subprocess.run(
        [
            str(blender_bin),
            "--background",
            "--factory-startup",
            "--disable-autoexec",
            "--python-exit-code",
            "1",
            "--python",
            str(probe_script),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    for line in (proc.stdout or "").splitlines():
        if line.startswith("BRW_PROBE_JSON:"):
            return json.loads(line[len("BRW_PROBE_JSON:") :])
    return {"error": (proc.stderr or proc.stdout or "Failed to probe Blender").strip()[:400]}


def doctor(
    probe_gpu: bool = True,
    *,
    quick: bool = False,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    blender_bin = config.find_blender_bin()
    pkgs: dict[str, str] = {}
    for mod in ("cascadio", "trimesh", "mcp", "PIL", "numpy", "platformdirs"):
        try:
            m = __import__(mod)
            pkgs[mod] = getattr(m, "__version__", "installed")
        except Exception as exc:
            pkgs[mod] = f"MISSING ({exc})"

    gpu_info: dict[str, Any] | None = None
    blender_version: str | None = None
    if blender_bin and not quick:
        blender_version = get_blender_version(blender_bin)
        if probe_gpu:
            gpu_info = probe_blender_gpu(blender_bin)

    warnings: list[str] = []
    missing_pkgs = [name for name, val in pkgs.items() if val.startswith("MISSING")]
    if missing_pkgs:
        warnings.append(f"Missing required Python package(s): {', '.join(missing_pkgs)}")
    if not blender_bin:
        warnings.append("Blender executable not found (install Blender 4.2+ or set BRW_BLENDER_BIN).")
    elif not quick and not blender_version:
        warnings.append(f"Failed to query Blender version from '{blender_bin}'.")

    ok = (not missing_pkgs) and (blender_bin is not None) and (quick or bool(blender_version))
    runs_dir = config.get_runs_dir(workspace=workspace)
    return {
        "mode": "quick" if quick else "full",
        "ok": ok,
        "warnings": warnings,
        "version": config.VERSION,
        "python": sys.executable,
        "python_version": sys.version.split()[0],
        "config_path": str(paths.get_config_path()),
        "cache_dir": str(paths.get_assets_cache_dir()),
        "runs_dir": str(runs_dir),
        "runtime_dir": str(paths.get_runtime_dir()),
        "packages": pkgs,
        "limits": config.get_limits(),
        "blender_bin": str(blender_bin) if blender_bin else None,
        "blender_version": blender_version,
        "cycles_gpu": gpu_info,
        "profiles": [p["name"] for p in config.list_profiles()],
        "hdris": [h["filename"] for h in config.list_hdris()],
        "material_presets_count": len(config.load_material_presets()),
        "live_sessions": live_client.list_sessions(),
        "runs_count": len(list_runs(workspace=workspace)),
    }


def list_runs(workspace: str | Path | None = None) -> list[dict[str, Any]]:
    runs_dir = config.get_runs_dir(workspace=workspace)
    if not runs_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not d.is_dir() or d.name.startswith("."):
            continue
        meta_path = d / "run_meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = paths.read_json(meta_path)
        except Exception:
            continue
        renders = (
            sorted(str(p) for p in (d / "renders").glob("*.png")) if (d / "renders").is_dir() else []
        )
        out.append(
            {
                "name": d.name,
                "schema_version": meta.get("schema_version", 0),
                "created_at": meta.get("created_at"),
                "source_file": meta.get("source_file"),
                "profile": meta.get("profile"),
                "render_count": len(renders),
                "path": str(d),
            }
        )
    return out


def _normalize_assemblies_meta(meta: dict[str, Any]) -> list[dict[str, Any]]:
    existing = meta.get("assemblies")
    if isinstance(existing, list) and existing:
        return existing
    return [
        {
            "id": "primary",
            "source_file": meta.get("source_file"),
            "copied_original": meta.get("copied_original"),
            "model_path": meta["model_path"],
            "prefix": None,
            "conversion": meta.get("conversion"),
        }
    ]


def _prepare_assembly(
    rdir: Path,
    src: Path,
    *,
    asm_id: str,
    is_primary: bool,
    prefix: str | None = None,
    tessellation: str = "standard",
    tol_linear: float | None = None,
    tol_angular: float | None = None,
) -> dict[str, Any]:
    ext = src.suffix.lower()
    generated_dir = (rdir / "generated").resolve()
    is_run_generated = (not is_primary) and (generated_dir in src.resolve().parents)

    if is_run_generated:
        # Extension-generated mesh inside this run's `generated/` dir: reference directly without duplicating into original/
        copied_orig = paths.ensure_within(generated_dir, src)
    else:
        orig_dir = paths.ensure_within(rdir, rdir / "original")
        orig_dir.mkdir(parents=True, exist_ok=True)
        if is_primary:
            copied_orig = paths.ensure_within(orig_dir, orig_dir / src.name)
        else:
            copied_orig = paths.ensure_within(orig_dir, orig_dir / f"{asm_id}_{src.name}")
        shutil.copy2(src, copied_orig)

    conversion: dict[str, Any] | None = None
    if ext in cad.SUPPORTED_CAD_EXTS:
        target_dir = rdir if is_primary else paths.ensure_within(rdir, rdir / "assemblies" / asm_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        default_glb = paths.ensure_within(target_dir, target_dir / "model.glb")
        conversion = cad.convert_cad_to_glb(
            copied_orig,
            default_glb,
            tessellation=tessellation,
            tol_linear=tol_linear,
            tol_angular=tol_angular,
            split_solids=True,
            isolate_subprocess=True,
        )
        model_for_blender = paths.ensure_within(target_dir, Path(conversion.get("output_model", str(default_glb))))
    else:
        model_for_blender = copied_orig

    return {
        "id": asm_id,
        "source_file": str(src),
        "copied_original": str(copied_orig),
        "model_path": str(model_for_blender),
        "prefix": prefix,
        "conversion": conversion,
    }


def _apply_part_prefix(name: str, prefix: str | None) -> str:
    if not prefix:
        return name
    clean = prefix.strip().rstrip("_")
    if not clean:
        return name
    if name.lower().startswith(f"{clean.lower()}_"):
        return name
    return f"{clean}_{name}"


def _rebuild_parts_info(assemblies: list[dict[str, Any]]) -> dict[str, Any]:
    if len(assemblies) == 1 and not assemblies[0].get("prefix"):
        info = cad.inspect_mesh_file(Path(assemblies[0]["model_path"]))
        for p in info.get("parts", []):
            p["assembly"] = assemblies[0]["id"]
        info["assembly_count"] = 1
        return info

    combined_parts: list[dict[str, Any]] = []
    asm_summaries: list[dict[str, Any]] = []
    for asm in assemblies:
        info = cad.inspect_mesh_file(Path(asm["model_path"]))
        prefix = asm.get("prefix")
        parts = info.get("parts", [])
        for p in parts:
            entry = dict(p)
            entry["assembly"] = asm["id"]
            if prefix:
                entry["raw_name"] = entry["name"]
                entry["name"] = _apply_part_prefix(str(entry["name"]), prefix)
            combined_parts.append(entry)
        asm_summaries.append(
            {
                "id": asm["id"],
                "model_path": asm["model_path"],
                "prefix": prefix,
                "inspected_by": info.get("inspected_by"),
                "part_count": len(parts),
            }
        )

    return {
        "inspected_by": "multi_assembly",
        "assembly_count": len(assemblies),
        "assemblies": asm_summaries,
        "part_count": len(combined_parts),
        "parts": combined_parts,
    }


def _validate_recipe_cameras(recipe: dict[str, Any]) -> None:
    cams = recipe.get("cameras", {})
    if isinstance(cams, dict):
        presets = cams.get("presets", {})
        if isinstance(presets, dict):
            for cname in presets:
                paths.safe_name(str(cname), label="camera_name")


def _format_hdri_recipe_value(hdri_spec: str) -> str:
    resolved = config.resolve_hdri_path(hdri_spec)
    cache_dir = paths.get_assets_cache_dir()
    if cache_dir in resolved.parents:
        return resolved.name
    return str(resolved)


def create_run(
    input_path: str | Path,
    name: str | None = None,
    profile: str | None = None,
    tessellation: str = "standard",
    tol_linear: float | None = None,
    tol_angular: float | None = None,
    overwrite: bool = False,
    extra_inputs: list[str | Path | dict[str, Any]] | None = None,
    hdri: str | None = None,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Create an isolated render run under an external run lock with atomic .trash rollback."""
    src = _validate_input_file(input_path)
    profile_name = profile or config.get_default_profile()
    recipe = config.load_profile(profile_name)

    hdri_recipe_val: str | None = _format_hdri_recipe_value(hdri) if hdri else None

    if name:
        run_name = paths.safe_name(name, label="run_name")
    else:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        run_name = paths.slugify_name(f"{src.stem}-{stamp}")

    normalized_extras: list[dict[str, Any]] = []
    for item in extra_inputs or []:
        if isinstance(item, dict):
            item_src = _validate_input_file(item.get("input") or item.get("path") or "")
            normalized_extras.append(
                {
                    "src": item_src,
                    "raw_id": item.get("id") or item_src.stem,
                    "prefix": item.get("prefix"),
                    "tessellation": str(item.get("tessellation") or tessellation),
                    "offset_mm": item.get("offset_mm") or [0.0, 0.0, 0.0],
                    "rotation_deg": item.get("rotation_deg") or [0.0, 0.0, 0.0],
                    "unit_scale": item.get("unit_scale", "inherit"),
                }
            )
        else:
            item_src = _validate_input_file(item)
            normalized_extras.append(
                {
                    "src": item_src,
                    "raw_id": item_src.stem,
                    "prefix": None,
                    "tessellation": tessellation,
                    "offset_mm": [0.0, 0.0, 0.0],
                    "rotation_deg": [0.0, 0.0, 0.0],
                    "unit_scale": "inherit",
                }
            )

    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    runs_root.mkdir(parents=True, exist_ok=True)

    with _run_lock(runs_root, run_name):
        if rdir.exists():
            if not overwrite:
                raise FileExistsError(
                    f"Run '{run_name}' already exists at {rdir}. Choose a different run name or set overwrite=True."
                )
            if not (rdir / "run_meta.json").is_file():
                raise ValueError(
                    f"Refusing to overwrite '{rdir}': directory does not contain run_meta.json (not a brw run)."
                )

        trash_backup = _backup_to_trash(rdir, runs_root) if rdir.exists() else None
        try:
            (rdir / "original").mkdir(parents=True, exist_ok=True)
            (rdir / "renders").mkdir(parents=True, exist_ok=True)
            (rdir / "generated").mkdir(parents=True, exist_ok=True)

            primary_asm = _prepare_assembly(
                rdir,
                src,
                asm_id="primary",
                is_primary=True,
                prefix=None,
                tessellation=tessellation,
                tol_linear=tol_linear,
                tol_angular=tol_angular,
            )
            assemblies: list[dict[str, Any]] = [primary_asm]
            used_ids = {"primary"}

            recipe["run_name"] = run_name
            recipe["profile"] = profile_name
            recipe.setdefault("extensions", {})
            if hdri_recipe_val is not None:
                recipe.setdefault("studio", {})["hdri_path"] = hdri_recipe_val

            if normalized_extras:
                recipe_asms = recipe.setdefault("assemblies", {})
                for item in normalized_extras:
                    base_id = paths.slugify_name(str(item["raw_id"]), fallback="asm")
                    asm_id = base_id
                    suffix_idx = 2
                    while asm_id in used_ids:
                        asm_id = f"{base_id}-{suffix_idx}"
                        suffix_idx += 1
                    used_ids.add(asm_id)

                    extra_asm = _prepare_assembly(
                        rdir,
                        item["src"],
                        asm_id=asm_id,
                        is_primary=False,
                        prefix=item["prefix"],
                        tessellation=item["tessellation"],
                        tol_linear=tol_linear,
                        tol_angular=tol_angular,
                    )
                    assemblies.append(extra_asm)
                    recipe_asms[asm_id] = {
                        "visible": True,
                        "unit_scale": item["unit_scale"],
                        "offset_mm": [float(x) for x in item["offset_mm"]],
                        "rotation_deg": [float(x) for x in item["rotation_deg"]],
                    }

            parts_info = _rebuild_parts_info(assemblies)
            meta = {
                "schema_version": SCHEMA_VERSION,
                "name": run_name,
                "created_at": _now_iso(),
                "source_file": primary_asm["source_file"],
                "copied_original": primary_asm["copied_original"],
                "model_path": primary_asm["model_path"],
                "assemblies": assemblies,
                "profile": profile_name,
                "conversion": primary_asm["conversion"],
            }
            _write_json_atomic(rdir / "parts.json", parts_info)
            _write_json_atomic(rdir / "recipe.json", recipe)
            _write_json_atomic(rdir / "run_meta.json", meta)
        except Exception:
            _restore_from_trash(trash_backup, rdir)
            raise

        _discard_trash(trash_backup)
        return {
            "run_name": run_name,
            "run_dir": str(rdir),
            "generated_dir": str(rdir / "generated"),
            "renders_dir": str(rdir / "renders"),
            "meta": meta,
            "parts": parts_info,
            "recipe_path": str(rdir / "recipe.json"),
        }


def add_assembly(
    run_name: str,
    input_path: str | Path,
    *,
    assembly_id: str | None = None,
    prefix: str | None = None,
    tessellation: str = "standard",
    tol_linear: float | None = None,
    tol_angular: float | None = None,
    offset_mm: list[float] | None = None,
    rotation_deg: list[float] | None = None,
    unit_scale: str | float = "inherit",
    overwrite: bool = False,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Merge an additional CAD/mesh assembly into an existing run with atomic rollback on failure."""
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    meta_path = paths.ensure_within(rdir, rdir / "run_meta.json")
    recipe_path = paths.ensure_within(rdir, rdir / "recipe.json")

    with _run_lock(runs_root, rdir.name):
        if not meta_path.is_file() or not recipe_path.is_file():
            raise FileNotFoundError(f"Run '{run_name}' not found at {rdir}")

        # Allow files inside this run's own `generated/` directory even when BRW_ALLOWED_ROOTS is active
        src = _validate_input_file(input_path, extra_allowed_roots=[rdir / "generated"])
        asm_id = (
            paths.safe_name(assembly_id, label="assembly_id")
            if assembly_id
            else paths.slugify_name(src.stem, fallback="asm")
        )
        if asm_id == "primary":
            raise ValueError("assembly_id 'primary' is reserved for the run's base model.")

        meta = paths.read_json(meta_path)
        recipe = paths.read_json(recipe_path)
        assemblies = list(_normalize_assemblies_meta(meta))

        existing_idx = next((i for i, a in enumerate(assemblies) if a["id"] == asm_id), None)
        if existing_idx is not None and not overwrite:
            raise FileExistsError(
                f"Assembly '{asm_id}' already exists in run '{run_name}'. Pass overwrite=True or pick another ID."
            )

        asm_dir = paths.ensure_within(rdir, rdir / "assemblies" / asm_id)
        trash_backup = _backup_to_trash(asm_dir, runs_root) if (existing_idx is not None and asm_dir.exists()) else None
        try:
            added = _prepare_assembly(
                rdir,
                src,
                asm_id=asm_id,
                is_primary=False,
                prefix=prefix,
                tessellation=tessellation,
                tol_linear=tol_linear,
                tol_angular=tol_angular,
            )
            if existing_idx is not None:
                assemblies[existing_idx] = added
            else:
                assemblies.append(added)

            parts_info = _rebuild_parts_info(assemblies)
            meta["assemblies"] = assemblies
            recipe_asms = recipe.setdefault("assemblies", {})
            recipe_asms[asm_id] = {
                "visible": True,
                "unit_scale": unit_scale,
                "offset_mm": [float(x) for x in (offset_mm or [0.0, 0.0, 0.0])],
                "rotation_deg": [float(x) for x in (rotation_deg or [0.0, 0.0, 0.0])],
            }

            _write_json_atomic(meta_path, meta)
            _write_json_atomic(recipe_path, recipe)
            _write_json_atomic(rdir / "parts.json", parts_info)
        except Exception:
            _restore_from_trash(trash_backup, asm_dir)
            raise

        _discard_trash(trash_backup)
        return {
            "run_name": rdir.name,
            "added_assembly": added,
            "assembly_transform": recipe_asms[asm_id],
            "assemblies_count": len(assemblies),
            "parts": parts_info,
            "recipe_path": str(recipe_path),
        }


def remove_assembly(
    run_name: str, assembly_id: str, *, workspace: str | Path | None = None
) -> dict[str, Any]:
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    meta_path = paths.ensure_within(rdir, rdir / "run_meta.json")
    recipe_path = paths.ensure_within(rdir, rdir / "recipe.json")
    asm_id = paths.safe_name(assembly_id, label="assembly_id")
    if asm_id == "primary":
        raise ValueError("Cannot remove the 'primary' assembly.")

    with _run_lock(runs_root, rdir.name):
        if not meta_path.is_file() or not recipe_path.is_file():
            raise FileNotFoundError(f"Run '{run_name}' not found at {rdir}")

        meta = paths.read_json(meta_path)
        recipe = paths.read_json(recipe_path)
        assemblies = list(_normalize_assemblies_meta(meta))

        idx = next((i for i, a in enumerate(assemblies) if a["id"] == asm_id), None)
        if idx is None:
            avail = [a["id"] for a in assemblies if a["id"] != "primary"]
            raise KeyError(
                f"Assembly '{asm_id}' not found in run '{run_name}'. Secondary assemblies: {avail}"
            )

        removed = assemblies.pop(idx)
        parts_info = _rebuild_parts_info(assemblies)
        meta["assemblies"] = assemblies

        if isinstance(recipe.get("assemblies"), dict):
            recipe["assemblies"].pop(asm_id, None)

        _write_json_atomic(meta_path, meta)
        _write_json_atomic(recipe_path, recipe)
        _write_json_atomic(rdir / "parts.json", parts_info)

        asm_dir = paths.ensure_within(rdir, rdir / "assemblies" / asm_id)
        if asm_dir.is_dir():
            shutil.rmtree(asm_dir)

        return {
            "run_name": rdir.name,
            "removed_assembly": removed["id"],
            "assemblies_count": len(assemblies),
            "parts": parts_info,
        }


def get_run(run_name: str, *, workspace: str | Path | None = None) -> dict[str, Any]:
    """Pure read-only Tier-1 API: return resolved run paths, metadata, part meshes, recipe, and renders."""
    _runs_root, rdir = _run_dir(run_name, workspace=workspace)
    if not rdir.is_dir() or not (rdir / "run_meta.json").is_file():
        raise FileNotFoundError(f"Run '{run_name}' not found at {rdir}")
    meta = paths.read_json(rdir / "run_meta.json")
    recipe = paths.read_json(rdir / "recipe.json")
    parts_path = rdir / "parts.json"
    parts = paths.read_json(parts_path) if parts_path.is_file() else {}
    renders_dir = rdir / "renders"
    generated_dir = rdir / "generated"
    renders = sorted(str(p) for p in renders_dir.glob("*.png")) if renders_dir.is_dir() else []
    blend_path = rdir / "scene.blend"
    return {
        "run_name": rdir.name,
        "run_dir": str(rdir),
        "recipe_path": str(rdir / "recipe.json"),
        "generated_dir": str(generated_dir),
        "renders_dir": str(renders_dir),
        "scene_blend": str(blend_path) if blend_path.is_file() else None,
        "meta": meta,
        "parts": parts,
        "recipe": recipe,
        "renders": renders,
    }


def update_recipe(
    run_name: str, patch: dict[str, Any], *, workspace: str | Path | None = None
) -> dict[str, Any]:
    """Deep-merge a dict patch into recipe.json (RFC 7396 null deletion; validates camera names)."""
    if not isinstance(patch, dict):
        raise ValueError("Recipe patch must be a JSON object (dict).")
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    recipe_path = paths.ensure_within(rdir, rdir / "recipe.json")

    with _run_lock(runs_root, rdir.name):
        if not recipe_path.is_file():
            raise FileNotFoundError(f"recipe.json not found for run '{run_name}'")
        current = paths.read_json(recipe_path)
        updated = config.deep_merge(current, patch)
        updated["run_name"] = rdir.name
        updated.setdefault("extensions", {})
        _validate_recipe_cameras(updated)
        _write_json_atomic(recipe_path, updated)
        return {
            "run_name": rdir.name,
            "recipe_path": str(recipe_path),
            "recipe": updated,
        }


def set_material_rules(
    run_name: str,
    rules: list[dict[str, Any]],
    *,
    group: str,
    position: Literal["last", "first"] = "last",
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Public Tier-1 Extension API: atomically replace ONLY material assignments tagged with `group`.

    Use `position="first"` so extension rules take precedence over catch-all user rules (first-match-wins).
    Passing `rules=[]` clears all rules belonging to `group`.
    """
    safe_group = paths.safe_name(group, label="group")
    if position not in {"last", "first"}:
        raise ValueError("position must be 'last' or 'first'")
    if not isinstance(rules, list):
        raise ValueError("rules must be a list of material assignment dicts.")

    tagged_rules: list[dict[str, Any]] = []
    for item in rules:
        if not isinstance(item, dict) or not item.get("match") or "material" not in item:
            raise ValueError(f"Each material rule must have 'match' and 'material' keys, got: {item!r}")
        entry = dict(item)
        entry["group"] = safe_group
        tagged_rules.append(entry)

    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    recipe_path = paths.ensure_within(rdir, rdir / "recipe.json")

    with _run_lock(runs_root, rdir.name):
        if not recipe_path.is_file():
            raise FileNotFoundError(f"recipe.json not found for run '{run_name}'")
        recipe = paths.read_json(recipe_path)
        mat_cfg = recipe.setdefault("materials", {})
        existing = list(mat_cfg.get("assignments", []))
        kept = [r for r in existing if str(r.get("group", "")) != safe_group]
        mat_cfg["assignments"] = (tagged_rules + kept) if position == "first" else (kept + tagged_rules)
        _write_json_atomic(recipe_path, recipe)
        return {
            "run_name": rdir.name,
            "group": safe_group,
            "position": position,
            "group_rule_count": len(tagged_rules),
            "total_rule_count": len(mat_cfg["assignments"]),
            "recipe_path": str(recipe_path),
        }


def set_extension_data(
    run_name: str,
    ext_name: str,
    data: dict[str, Any] | None,
    *,
    merge: bool = False,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Public Tier-1 Extension API: store, deep-merge (`merge=True`), or clear `recipe['extensions'][ext_name]`."""
    safe_ext = paths.safe_name(ext_name, label="ext_name")
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    recipe_path = paths.ensure_within(rdir, rdir / "recipe.json")

    with _run_lock(runs_root, rdir.name):
        if not recipe_path.is_file():
            raise FileNotFoundError(f"recipe.json not found for run '{run_name}'")
        recipe = paths.read_json(recipe_path)
        exts = recipe.setdefault("extensions", {})
        if data is None:
            exts.pop(safe_ext, None)
        elif merge and isinstance(exts.get(safe_ext), dict):
            exts[safe_ext] = config.deep_merge(exts[safe_ext], data)
        else:
            exts[safe_ext] = data
        _write_json_atomic(recipe_path, recipe)
        return {
            "run_name": rdir.name,
            "extension": safe_ext,
            "data": exts.get(safe_ext),
            "recipe_path": str(recipe_path),
        }


def _keep_failed_log(rdir: Path, log_path: Path) -> Path | None:
    """Copy a failed render's Blender log to `<run>/logs/`, keeping only the newest few."""
    try:
        logs_dir = paths.ensure_within(rdir, rdir / "logs")
        logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        kept = paths.ensure_within(logs_dir, logs_dir / f"render_failed_{stamp}.log")
        shutil.copyfile(log_path, kept)
        for old in sorted(logs_dir.glob("render_failed_*.log"))[:-MAX_KEPT_FAILED_LOGS]:
            old.unlink(missing_ok=True)
        return kept
    except (OSError, ValueError):
        return None  # never replace the render failure itself with a logging problem


def render_run(
    run_name: str,
    mode: str = "preview",
    cameras: list[str] | None = None,
    save_blend: bool = True,
    transparent_bg: bool | None = None,
    samples: int | None = None,
    output_tag: str | None = None,
    workspace: str | Path | None = None,
    cancel_event: threading.Event | None = None,
    proc_holder: dict[str, Any] | None = None,
    keep_failed_log: bool = False,
) -> dict[str, Any]:
    """Render a run headless in Blender Cycles with external locking, log-file output (no pipe deadlock), and tree cancellation.

    With `keep_failed_log=True` the full Blender log of a failed or timed-out render stays in `<run>/logs/`.
    """
    blender_bin = config.find_blender_bin()
    if not blender_bin:
        raise RuntimeError(
            "Blender executable not found. Install Blender 4.2+ or set BRW_BLENDER_BIN."
        )
    if mode not in {"preview", "final"}:
        raise ValueError("mode must be 'preview' or 'final'")

    safe_tag = paths.safe_name(output_tag, label="output_tag") if output_tag else None
    limits = config.get_limits()
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    meta_path = paths.ensure_within(rdir, rdir / "run_meta.json")
    recipe_path = paths.ensure_within(rdir, rdir / "recipe.json")

    for cam in cameras or []:
        if cam != "all":
            paths.safe_name(cam, label="camera_name")

    with _run_lock(runs_root, rdir.name):
        if not meta_path.is_file() or not recipe_path.is_file():
            raise FileNotFoundError(f"Run '{run_name}' not found at {rdir}")

        meta = paths.read_json(meta_path)
        recipe = paths.read_json(recipe_path)
        _validate_recipe_cameras(recipe)

        # Match render_scene.py fallback exactly so caps cannot be bypassed
        render_cfg = recipe.get("render", {})
        mode_cfg = render_cfg.get(mode) or render_cfg.get("preview") or {}
        eff_w = int(mode_cfg.get("width", 1200))
        eff_h = int(mode_cfg.get("height", 900))
        eff_samples = int(samples) if samples is not None else int(mode_cfg.get("samples", 48))
        if eff_w <= 0 or eff_h <= 0 or eff_w > limits["max_resolution"] or eff_h > limits["max_resolution"]:
            raise ValueError(
                f"Requested resolution {eff_w}x{eff_h} exceeds max_resolution ({limits['max_resolution']})."
            )
        if eff_samples <= 0 or eff_samples > limits["max_samples"]:
            raise ValueError(
                f"Requested samples {eff_samples} exceeds max_samples ({limits['max_samples']})."
            )

        hdri_spec = recipe.get("studio", {}).get("hdri_path")
        resolved_hdri_str = str(config.resolve_hdri_path(str(hdri_spec))) if hdri_spec else None

        jobs_dir = paths.ensure_within(rdir, rdir / ".jobs")
        jobs_dir.mkdir(parents=True, exist_ok=True)
        uid = uuid.uuid4().hex[:10]
        job_path = jobs_dir / f"job_{uid}.json"
        report_path = jobs_dir / f"report_{uid}.json"
        presets_path = jobs_dir / f"presets_{uid}.json"
        log_path = jobs_dir / f"blender_{uid}.log"

        presets_path.write_text(
            json.dumps(config.load_material_presets(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        blend_path = paths.ensure_within(rdir, rdir / "scene.blend")

        assemblies = _normalize_assemblies_meta(meta)
        # Verify assembly model paths remain inside this run directory
        verified_assemblies: list[dict[str, Any]] = []
        for a in assemblies:
            mp = paths.ensure_within(rdir, Path(a["model_path"]))
            verified_assemblies.append({"id": a["id"], "model_path": str(mp), "prefix": a.get("prefix")})

        job = {
            "run_dir": str(rdir),
            "model_path": verified_assemblies[0]["model_path"],
            "assemblies": verified_assemblies,
            "recipe_path": str(recipe_path),
            "materials_path": str(presets_path),
            "resolved_hdri_path": resolved_hdri_str,
            "mode": mode,
            "output_tag": safe_tag,
            "cameras": cameras or [],
            "save_blend": str(blend_path) if save_blend else None,
            "report_path": str(report_path),
            "overrides": {
                "transparent_bg": transparent_bg,
                "samples": eff_samples,
                "width": eff_w,
                "height": eff_h,
            },
        }
        job_path.write_text(json.dumps(job, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

        render_script = paths.get_blender_runtime_script("render_scene.py")
        popen_kwargs: dict[str, Any] = {}
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True

        t0 = time.perf_counter()
        timeout_sec = limits["render_timeout_sec"]
        try:
            # Write Blender output to a file (eliminates stdout/stderr pipe buffer deadlock!)
            with log_path.open("w", encoding="utf-8", errors="replace") as log_fh:
                proc = subprocess.Popen(
                    [
                        str(blender_bin),
                        "--background",
                        "--factory-startup",
                        "--disable-autoexec",
                        "--python-exit-code",
                        "1",
                        "--python",
                        str(render_script),
                        "--",
                        str(job_path),
                    ],
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    **popen_kwargs,
                )
                if proc_holder is not None:
                    proc_holder["proc"] = proc

                try:
                    deadline = time.monotonic() + timeout_sec
                    while proc.poll() is None:
                        if cancel_event is not None and cancel_event.is_set():
                            terminate_process_tree(proc)
                            raise RuntimeError("Render cancelled.")
                        if time.monotonic() >= deadline:
                            terminate_process_tree(proc)
                            raise errors.BlenderRenderTimeoutError(
                                f"Blender render exceeded timeout ({timeout_sec}s)."
                            )
                        time.sleep(0.15)
                except BaseException:
                    terminate_process_tree(proc)
                    raise
                finally:
                    if proc_holder is not None:
                        proc_holder.pop("proc", None)

            elapsed = round(time.perf_counter() - t0, 2)
            if proc.returncode != 0 or not report_path.is_file():
                log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
                log_tail = "\n".join(log_text.splitlines()[-50:])
                raise errors.BlenderRenderError(
                    f"Blender render failed (exit={proc.returncode}, elapsed={elapsed}s).\n"
                    f"--- BLENDER LOG ---\n{log_tail}",
                    reason=errors.render_failure_reason(log_text, proc.returncode),
                    exit_code=proc.returncode,
                )

            report = json.loads(report_path.read_text(encoding="utf-8"))
            report["total_wall_seconds"] = elapsed

            _write_json_atomic(rdir / "last_render_report.json", report)
            if report.get("blender_parts"):
                parts_path = rdir / "parts.json"
                parts_data = paths.read_json(parts_path) if parts_path.is_file() else {}
                parts_data["blender_objects"] = report["blender_parts"]
                parts_data["normalized_bounds_m"] = report.get("normalized_bounds_m")
                _write_json_atomic(parts_path, parts_data)

            return report
        except (errors.BlenderRenderError, errors.BlenderRenderTimeoutError) as exc:
            cancelled = cancel_event is not None and cancel_event.is_set()
            if keep_failed_log and not cancelled and log_path.is_file():
                exc.log_text = log_path.read_text(encoding="utf-8", errors="replace")
                exc.log_path = _keep_failed_log(rdir, log_path)
            raise
        finally:
            for tmp_file in (job_path, report_path, presets_path, log_path):
                try:
                    tmp_file.unlink(missing_ok=True)
                except OSError:
                    pass


def open_scene(
    run_name: str,
    *,
    live: bool = True,
    wait_ready_sec: float = 8.0,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Open a run's scene.blend in isolated Blender GUI (`--factory-startup --disable-autoexec`), optionally with Live Bridge."""
    blender_bin = config.find_blender_bin()
    if not blender_bin:
        raise RuntimeError("Blender executable not found.")
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    blend_path = paths.ensure_within(rdir, rdir / "scene.blend")
    if not blend_path.is_file():
        raise FileNotFoundError(
            f"{blend_path} does not exist yet. Run `render` first (with save_blend=True)."
        )

    cmd = [str(blender_bin), "--factory-startup", "--disable-autoexec", str(blend_path)]
    env = os.environ.copy()
    session_file: Path | None = None

    if live:
        boot_script = paths.get_blender_runtime_script("live_bridge_boot.py")
        runtime_dir = paths.get_runtime_dir()
        runtime_dir.mkdir(parents=True, exist_ok=True)
        skey = live_client.session_key(rdir.name, runs_root)
        session_file = paths.ensure_within(runtime_dir, runtime_dir / f"{skey}.json")

        env["BRW_LIVE_TOKEN"] = secrets.token_hex(32)
        env["BRW_LIVE_SESSION_ID"] = uuid.uuid4().hex
        env["BRW_LIVE_SESSION_FILE"] = str(session_file)
        env["BRW_LIVE_RUN_NAME"] = rdir.name
        cmd.extend(["--python", str(boot_script)])

    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kwargs)

    live_ready = False
    live_endpoint: str | None = None
    if live and session_file is not None and wait_ready_sec > 0:
        deadline = time.monotonic() + wait_ready_sec
        while time.monotonic() < deadline:
            if session_file.is_file():
                try:
                    ping = live_client.ping_live(run_name=rdir.name, runs_root=runs_root, timeout=1.0)
                    if ping.get("connected"):
                        live_ready = True
                        live_endpoint = f"{ping.get('host')}:{ping.get('port')}"
                        break
                except Exception:
                    pass
            time.sleep(0.25)

    return {
        "launched": True,
        "pid": proc.pid,
        "blender_bin": str(blender_bin),
        "blend_path": str(blend_path),
        "live_enabled": live,
        "live_ready": live_ready,
        "live_endpoint": live_endpoint,
    }


def sync_live_camera(
    run_name: str,
    camera_name: str = "live",
    set_as_default: bool = True,
    *,
    workspace: str | Path | None = None,
) -> dict[str, Any]:
    """Read current camera / 3D viewport from the authenticated live Blender session and save into recipe.json."""
    safe_cam = paths.safe_name(camera_name, label="camera_name")
    runs_root, rdir = _run_dir(run_name, workspace=workspace)
    expected_blend = paths.ensure_within(rdir, rdir / "scene.blend")

    ping = live_client.send_live_command("ping", run_name=rdir.name, runs_root=runs_root, timeout=5.0)
    live_fp = ping.get("filepath")
    if live_fp and Path(live_fp).resolve() != expected_blend:
        raise RuntimeError(
            f"Connected Blender session has '{live_fp}' open, which does not match run '{rdir.name}' ({expected_blend})."
        )

    cam = live_client.send_live_command(
        "get_camera", {"prefer_viewport": True}, run_name=rdir.name, runs_root=runs_root
    )
    cam_preset = {
        "mode": "explicit",
        "location": cam["location"],
        "target": cam["target"],
        "lens_mm": cam["lens_mm"],
        "dof_enabled": cam.get("dof_enabled", False),
        "fstop": cam.get("fstop", 5.6),
    }
    patch: dict[str, Any] = {"cameras": {"presets": {safe_cam: cam_preset}}}
    if set_as_default:
        patch["cameras"]["default"] = safe_cam

    updated = update_recipe(rdir.name, patch, workspace=workspace)
    return {
        "synced_camera": safe_cam,
        "camera_preset": cam_preset,
        "set_as_default": set_as_default,
        "recipe_path": updated["recipe_path"],
    }
