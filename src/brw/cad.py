"""Public CAD conversion (STEP/IGES -> GLB via subprocess-isolated cascadio) and mesh inspection."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import config

SUPPORTED_CAD_EXTS = {".step", ".stp", ".iges", ".igs"}
SUPPORTED_MESH_EXTS = {".glb", ".gltf", ".obj", ".fbx", ".usd", ".usdc", ".usda", ".stl"}
SUPPORTED_EXTS = SUPPORTED_CAD_EXTS | SUPPORTED_MESH_EXTS

TESSELLATION_PRESETS: dict[str, dict[str, float]] = {
    "draft": {"tol_linear": 0.15, "tol_angular": 0.6},
    "standard": {"tol_linear": 0.04, "tol_angular": 0.35},
    "fine": {"tol_linear": 0.01, "tol_angular": 0.2},
}


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("_.")
    return cleaned or "solid"


def validate_mesh_external_refs(input_path: Path) -> None:
    """Reject .gltf files referencing external buffers/images that single-file copy cannot preserve."""
    if input_path.suffix.lower() != ".gltf":
        return
    try:
        data = json.loads(input_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Failed to parse .gltf JSON ({input_path}): {exc}") from exc

    external_uris: list[str] = []
    for section in ("buffers", "images"):
        for item in data.get(section, []) or []:
            uri = str(item.get("uri", "")).strip()
            if uri and not uri.startswith("data:"):
                external_uris.append(uri)
    if external_uris:
        sample = ", ".join(external_uris[:5])
        raise ValueError(
            f"Unsupported external URI references in .gltf ({sample}). "
            "Export as self-contained binary .glb instead."
        )


def _try_split_single_product_step(
    input_path: Path,
    parts_dir: Path,
    manifest_path: Path,
    tol_linear: float,
    tol_angular: float,
    merge_primitives: bool,
    include_materials: bool,
) -> dict[str, Any] | None:
    """When CAD exports multiple MANIFOLD_SOLID_BREPs under a single PRODUCT (e.g. Fusion),
    tessellate each solid individually to preserve OpenCASCADE split normals and body names.
    Falls back cleanly to single-pass tessellation if any solid fails."""
    import cascadio

    step_text = input_path.read_text(encoding="utf-8", errors="ignore")
    products = re.findall(r"PRODUCT\('([^']*)'", step_text)
    solids = re.findall(r"#(\d+)\s*=\s*MANIFOLD_SOLID_BREP\('([^']*)'\s*,", step_text)
    if len(products) != 1 or len(solids) <= 1:
        return None

    adv_matches = list(
        re.finditer(r"#(\d+)\s*=\s*ADVANCED_BREP_SHAPE_REPRESENTATION\(([^;]+)\);", step_text)
    )
    if len(adv_matches) != 1:
        return None

    adv_match = adv_matches[0]
    full_stmt = adv_match.group(0)
    inner_m = re.search(r"\((#[^)]+)\)", adv_match.group(2))
    if not inner_m:
        return None

    all_refs = [r.strip() for r in inner_m.group(1).split(",")]
    solid_id_set = {f"#{sid}" for sid, _ in solids}
    matched_solids = [(sid, name) for sid, name in solids if f"#{sid}" in all_refs]
    if len(matched_solids) <= 1:
        return None

    non_solid_refs = [r for r in all_refs if r not in solid_id_set]
    parts_dir.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    name_counts: dict[str, int] = {}
    try:
        for idx, (sid, raw_name) in enumerate(matched_solids):
            base_name = raw_name.strip() or f"Body_{idx + 1}"
            count = name_counts.get(base_name, 0)
            name_counts[base_name] = count + 1
            unique_name = base_name if count == 0 else f"{base_name}_{count + 1}"

            keep_refs = ",".join(non_solid_refs + [f"#{sid}"])
            new_stmt = full_stmt.replace(f"({inner_m.group(1)})", f"({keep_refs})", 1)
            sub_step = step_text.replace(full_stmt, new_stmt, 1).encode("utf-8")

            glb_bytes = cascadio.load(
                sub_step,
                file_type="step",
                tol_linear=tol_linear,
                tol_angular=tol_angular,
                tol_relative=False,
                merge_primitives=merge_primitives,
                use_parallel=True,
                include_materials=include_materials,
            )
            if not glb_bytes:
                raise RuntimeError(f"Empty GLB output for solid #{sid} ({unique_name})")
            glb_path = parts_dir / f"{idx:02d}_{_safe_filename(unique_name)}.glb"
            glb_path.write_bytes(glb_bytes)
            entries.append(
                {
                    "name": unique_name,
                    "step_solid_id": f"#{sid}",
                    "glb": str(glb_path),
                    "size_bytes": len(glb_bytes),
                }
            )
    except Exception:
        for entry in entries:
            try:
                Path(entry["glb"]).unlink(missing_ok=True)
            except OSError:
                pass
        return None

    manifest = {
        "format": "brw_parts_manifest_v1",
        "source_step": str(input_path),
        "product": products[0],
        "parts": entries,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "converter": "cascadio_per_solid",
        "tessellation": None,
        "tol_linear": tol_linear,
        "tol_angular": tol_angular,
        "output_model": str(manifest_path),
        "part_count": len(entries),
        "solid_names": [e["name"] for e in entries],
        "total_size_bytes": sum(e["size_bytes"] for e in entries),
    }


def convert_cad_in_process(
    input_path: Path,
    output_glb: Path,
    tessellation: str = "standard",
    tol_linear: float | None = None,
    tol_angular: float | None = None,
    *,
    split_solids: bool = True,
    merge_primitives: bool = True,
    include_materials: bool = True,
) -> dict[str, Any]:
    """Convert STEP/STP/IGES to GLB (or optional per-solid manifest) directly in the current process."""
    import cascadio

    preset = TESSELLATION_PRESETS.get(tessellation, TESSELLATION_PRESETS["standard"])
    lin = float(tol_linear if tol_linear is not None else preset["tol_linear"])
    ang = float(tol_angular if tol_angular is not None else preset["tol_angular"])

    ext = input_path.suffix.lower()
    output_glb.parent.mkdir(parents=True, exist_ok=True)
    # Remove any pre-existing output file so a failed conversion can never falsely succeed
    output_glb.unlink(missing_ok=True)

    if ext in {".step", ".stp"}:
        if split_solids:
            split_result = _try_split_single_product_step(
                input_path=input_path,
                parts_dir=output_glb.parent / "parts_glb",
                manifest_path=output_glb.parent / "parts_manifest.json",
                tol_linear=lin,
                tol_angular=ang,
                merge_primitives=merge_primitives,
                include_materials=include_materials,
            )
            if split_result is not None:
                split_result["tessellation"] = tessellation
                return split_result

        rc = cascadio.step_to_glb(
            str(input_path),
            str(output_glb),
            tol_linear=lin,
            tol_angular=ang,
            tol_relative=False,
            merge_primitives=merge_primitives,
            use_parallel=True,
            include_materials=include_materials,
        )
        if not output_glb.is_file() or output_glb.stat().st_size == 0:
            raise RuntimeError(f"cascadio.step_to_glb failed (rc={rc}) for {input_path}")
    elif ext in {".iges", ".igs"}:
        data = input_path.read_bytes()
        glb_bytes = cascadio.load(
            data,
            file_type="iges",
            tol_linear=lin,
            tol_angular=ang,
            tol_relative=False,
            merge_primitives=merge_primitives,
            use_parallel=True,
            include_materials=include_materials,
        )
        if not glb_bytes:
            raise RuntimeError(f"cascadio.load returned empty GLB for IGES file: {input_path}")
        output_glb.write_bytes(glb_bytes)
    else:
        raise ValueError(f"Unsupported CAD extension for cascadio: {ext}")

    return {
        "converter": "cascadio",
        "tessellation": tessellation,
        "tol_linear": lin,
        "tol_angular": ang,
        "output_model": str(output_glb),
        "output_glb": str(output_glb),
        "size_bytes": output_glb.stat().st_size,
    }


def convert_cad_to_glb(
    input_path: Path,
    output_glb: Path,
    *,
    tessellation: str = "standard",
    tol_linear: float | None = None,
    tol_angular: float | None = None,
    split_solids: bool = True,
    merge_primitives: bool = True,
    include_materials: bool = True,
    isolate_subprocess: bool = True,
) -> dict[str, Any]:
    """Convert STEP/STP/IGES to GLB inside an isolated `python -P` worker subprocess by default."""
    if not isolate_subprocess:
        return convert_cad_in_process(
            input_path=input_path,
            output_glb=output_glb,
            tessellation=tessellation,
            tol_linear=tol_linear,
            tol_angular=tol_angular,
            split_solids=split_solids,
            merge_primitives=merge_primitives,
            include_materials=include_materials,
        )

    timeout_sec = config.get_limits()["cad_timeout_sec"]
    with tempfile.TemporaryDirectory(prefix="brw-cad-") as tmpdir:
        tmp = Path(tmpdir)
        job_path = tmp / "cad_job.json"
        res_path = tmp / "cad_result.json"
        job_path.write_text(
            json.dumps(
                {
                    "input_path": str(input_path),
                    "output_glb": str(output_glb),
                    "tessellation": tessellation,
                    "tol_linear": tol_linear,
                    "tol_angular": tol_angular,
                    "split_solids": split_solids,
                    "merge_primitives": merge_primitives,
                    "include_materials": include_materials,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [sys.executable, "-P", "-X", "utf8", "-m", "brw.cad_worker", str(job_path), str(res_path)],
            cwd=str(tmp),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        if res_path.is_file():
            payload = json.loads(res_path.read_text(encoding="utf-8"))
            if payload.get("ok"):
                return payload["result"]
            raise RuntimeError(f"CAD conversion error: {payload.get('error', 'unknown error')}")

        stderr_tail = "\n".join((proc.stderr or "").splitlines()[-20:])
        raise RuntimeError(
            f"CAD worker subprocess crashed or exited abnormally (code={proc.returncode}).\n{stderr_tail}"
        )


def tessellate_step(
    input_path: str | Path,
    output_glb: str | Path,
    *,
    tessellation: str = "standard",
    tol_linear: float | None = None,
    tol_angular: float | None = None,
    split_solids: bool = False,
    merge_primitives: bool = True,
    include_materials: bool = True,
) -> dict[str, Any]:
    """Public Tier-1 SDK helper to tessellate a STEP/IGES file to a single GLB via isolated cascadio worker.

    Set `merge_primitives=False, include_materials=False` for per-B-Rep-face extraction (e.g. legend splitting).
    """
    return convert_cad_to_glb(
        Path(input_path).expanduser().resolve(),
        Path(output_glb).expanduser().resolve(),
        tessellation=tessellation,
        tol_linear=tol_linear,
        tol_angular=tol_angular,
        split_solids=split_solids,
        merge_primitives=merge_primitives,
        include_materials=include_materials,
        isolate_subprocess=True,
    )


def tessellate_batch(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Public Tier-1 SDK helper to tessellate multiple STEP/IGES files inside ONE isolated `python -P` worker.

    Eliminates per-file interpreter startup overhead while preserving OpenCASCADE crash and CWD isolation.
    Each item dict accepts `input_path`, `output_glb`, and optional `tessellation`, `tol_linear`,
    `tol_angular`, `split_solids` (default False), `merge_primitives` (default True), `include_materials` (default True).
    """
    if not items:
        return []

    normalized: list[dict[str, Any]] = []
    for item in items:
        normalized.append(
            {
                "input_path": str(Path(item["input_path"]).expanduser().resolve()),
                "output_glb": str(Path(item["output_glb"]).expanduser().resolve()),
                "tessellation": str(item.get("tessellation", "standard")),
                "tol_linear": item.get("tol_linear"),
                "tol_angular": item.get("tol_angular"),
                "split_solids": bool(item.get("split_solids", False)),
                "merge_primitives": bool(item.get("merge_primitives", True)),
                "include_materials": bool(item.get("include_materials", True)),
            }
        )

    timeout_sec = config.get_limits()["cad_timeout_sec"]
    with tempfile.TemporaryDirectory(prefix="brw-cad-batch-") as tmpdir:
        tmp = Path(tmpdir)
        job_path = tmp / "cad_batch_job.json"
        res_path = tmp / "cad_batch_result.json"
        job_path.write_text(json.dumps({"batch": normalized}, indent=2), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-P", "-X", "utf8", "-m", "brw.cad_worker", str(job_path), str(res_path)],
            cwd=str(tmp),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        if res_path.is_file():
            payload = json.loads(res_path.read_text(encoding="utf-8"))
            if payload.get("ok"):
                return list(payload["results"])
            raise RuntimeError(f"CAD batch conversion error: {payload.get('error', 'unknown error')}")

        stderr_tail = "\n".join((proc.stderr or "").splitlines()[-20:])
        raise RuntimeError(
            f"CAD batch worker subprocess crashed or exited abnormally (code={proc.returncode}).\n{stderr_tail}"
        )


def inspect_mesh_file(model_path: Path) -> dict[str, Any]:
    """Inspect parts, hierarchy, mesh paths, and bounds of GLB/OBJ/STL or parts_manifest.json."""
    ext = model_path.suffix.lower()
    if ext == ".json":
        manifest = json.loads(model_path.read_text(encoding="utf-8"))
        parts: list[dict[str, Any]] = []
        import trimesh

        for entry in manifest.get("parts", []):
            glb_path = Path(entry["glb"])
            verts = 0
            faces = 0
            extents = None
            try:
                sc = trimesh.load(str(glb_path), force="scene")
                for g in sc.geometry.values():
                    verts += int(len(getattr(g, "vertices", [])))
                    faces += int(len(getattr(g, "faces", [])))
                if sc.extents is not None:
                    extents = [round(float(x), 4) for x in sc.extents]
            except Exception:
                pass
            parts.append(
                {
                    "name": entry["name"],
                    "glb": str(glb_path),
                    "mesh_path": str(glb_path),
                    "vertices": verts,
                    "faces": faces,
                    "extents": extents,
                }
            )
        return {
            "inspected_by": "parts_manifest",
            "model_path": str(model_path),
            "product": manifest.get("product"),
            "part_count": len(parts),
            "parts": parts,
        }

    if ext not in {".glb", ".gltf", ".obj", ".stl"}:
        return {
            "inspected_by": "deferred_to_blender",
            "model_path": str(model_path),
            "parts": [],
            "bounds": None,
            "note": f"Format {ext} will be inspected directly by Blender on render.",
        }

    import trimesh

    loaded = trimesh.load(str(model_path), force="scene")
    parts = []
    if isinstance(loaded, trimesh.Scene):
        for node_name in loaded.graph.nodes_geometry:
            _tf, geom_name = loaded.graph[node_name]
            geom = loaded.geometry.get(geom_name)
            if geom is None:
                continue
            verts = int(len(getattr(geom, "vertices", [])))
            faces = int(len(getattr(geom, "faces", [])))
            extents = (
                [round(float(x), 4) for x in geom.extents]
                if getattr(geom, "extents", None) is not None
                else None
            )
            parts.append(
                {
                    "name": str(node_name),
                    "geometry": str(geom_name),
                    "mesh_path": str(model_path),
                    "vertices": verts,
                    "faces": faces,
                    "extents": extents,
                }
            )
        bounds = (
            {
                "min": [round(float(x), 4) for x in loaded.bounds[0]],
                "max": [round(float(x), 4) for x in loaded.bounds[1]],
                "extents": [round(float(x), 4) for x in loaded.extents],
            }
            if loaded.bounds is not None
            else None
        )
    else:
        bounds = None

    return {
        "inspected_by": "trimesh",
        "model_path": str(model_path),
        "part_count": len(parts),
        "parts": parts,
        "bounds": bounds,
    }
