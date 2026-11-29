# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender headless photorealistic Cycles studio renderer for blender-render-workbench.

Supports Blender 4.2 LTS+ (initializes material/world node trees cleanly on both 4.x and 5.x).
Invoked by `brw.engine.render_run`:
    blender --background --factory-startup --disable-autoexec --python-exit-code 1 \
            --python render_scene.py -- <job.json>
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import bpy
from mathutils import Euler, Vector

SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
GPU_BACKENDS = ("OPTIX", "CUDA", "HIP", "ONEAPI", "METAL")


def _validate_safe_name(value: str, label: str = "camera_name") -> str:
    raw = str(value).strip()
    if not raw or ".." in raw or raw.endswith(".") or not SAFE_NAME_RE.match(raw):
        raise ValueError(f"Invalid {label}: {value!r}")
    return raw


def _ensure_within(base_dir: Path, target_path: Path) -> Path:
    base_res = base_dir.resolve()
    target_res = target_path.resolve()
    if target_res != base_res and base_res not in target_res.parents:
        raise ValueError(f"Path escapes allowed directory ({base_res}): {target_path}")
    return target_res


def _enable_nodes(datablock: Any) -> Any:
    """Ensure node_tree is initialized across Blender 4.2 LTS (use_nodes=False default) and 5.x."""
    if hasattr(datablock, "use_nodes"):
        datablock.use_nodes = True
    if datablock.node_tree is None:
        raise RuntimeError(f"Failed to initialize node_tree on {datablock!r}")
    return datablock.node_tree


def _parse_job_path() -> Path:
    if "--" not in sys.argv:
        raise SystemExit("Usage: blender -b -P render_scene.py -- <job.json>")
    idx = sys.argv.index("--")
    if idx + 1 >= len(sys.argv):
        raise SystemExit("Missing <job.json> argument after --")
    return Path(sys.argv[idx + 1]).resolve()


def _clear_scene() -> None:
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    if scene.world is None:
        scene.world = bpy.data.worlds.new("BRW_World")


def _configure_cycles_and_gpu(scene: bpy.types.Scene, denoiser: str) -> dict[str, Any]:
    scene.render.engine = "CYCLES"
    prefs = bpy.context.preferences.addons["cycles"].preferences

    force_device = os.environ.get("BRW_DEVICE", "").strip().upper()
    chosen_type = "CPU"
    enabled_devices: list[str] = []

    if force_device != "CPU":
        candidates = (force_device,) if force_device in GPU_BACKENDS else GPU_BACKENDS
        for candidate in candidates:
            try:
                prefs.compute_device_type = candidate
                prefs.get_devices()
                matching = [d for d in prefs.devices if d.type == candidate]
                if matching:
                    for d in prefs.devices:
                        d.use = d.type == candidate
                    chosen_type = candidate
                    enabled_devices = [d.name for d in matching]
                    break
            except Exception:
                continue

    scene.cycles.device = "GPU" if chosen_type != "CPU" else "CPU"
    scene.cycles.use_adaptive_sampling = True
    scene.cycles.adaptive_threshold = 0.01
    scene.cycles.use_denoising = True
    scene.cycles.max_bounces = 12
    scene.cycles.diffuse_bounces = 4
    scene.cycles.glossy_bounces = 6
    scene.cycles.transmission_bounces = 8
    scene.cycles.transparent_max_bounces = 8
    scene.cycles.sample_clamp_indirect = 10.0

    actual_denoiser = denoiser
    try:
        if chosen_type != "OPTIX" and denoiser == "OPTIX":
            actual_denoiser = "OPENIMAGEDENOISE"
        scene.cycles.denoiser = actual_denoiser
    except Exception:
        try:
            scene.cycles.denoiser = "OPENIMAGEDENOISE"
            actual_denoiser = "OPENIMAGEDENOISE"
        except Exception:
            scene.cycles.use_denoising = False
            actual_denoiser = "NONE"

    return {
        "device_mode": scene.cycles.device,
        "compute_device_type": chosen_type,
        "enabled_devices": enabled_devices,
        "denoiser": actual_denoiser,
    }


def _configure_color_management(scene: bpy.types.Scene, render_cfg: dict[str, Any]) -> None:
    vt = render_cfg.get("view_transform", "AgX")
    look = render_cfg.get("look", "AgX - Medium High Contrast")
    exposure = float(render_cfg.get("exposure", 0.0))

    try:
        scene.view_settings.view_transform = vt
    except Exception:
        scene.view_settings.view_transform = "Standard"
    try:
        scene.view_settings.look = look
    except Exception:
        scene.view_settings.look = "None"
    scene.view_settings.exposure = exposure
    scene.view_settings.gamma = 1.0


def _ensure_collection(name: str) -> bpy.types.Collection:
    coll = bpy.data.collections.get(name)
    if coll is None:
        coll = bpy.data.collections.new(name)
        bpy.context.scene.collection.children.link(coll)
    return coll


def _move_to_collection(obj: bpy.types.Object, target: bpy.types.Collection) -> None:
    for c in list(obj.users_collection):
        c.objects.unlink(obj)
    target.objects.link(obj)


def _import_model(model_path: Path, run_dir: Path) -> list[bpy.types.Object]:
    safe_model = _ensure_within(run_dir, model_path)
    before = set(bpy.data.objects)
    ext = safe_model.suffix.lower()

    if ext == ".json":
        manifest = json.loads(safe_model.read_text(encoding="utf-8"))
        product_coll = _ensure_collection("Product")
        all_imported: list[bpy.types.Object] = []
        for entry in manifest.get("parts", []):
            part_name = str(entry["name"])
            part_glb = _ensure_within(run_dir, Path(entry["glb"]))
            part_before = set(bpy.data.objects)
            bpy.ops.import_scene.gltf(filepath=str(part_glb))
            new_objs = [o for o in bpy.data.objects if o not in part_before]
            meshes = [o for o in new_objs if o.type == "MESH"]
            for idx, mobj in enumerate(meshes):
                nm = part_name if idx == 0 else f"{part_name}_{idx + 1}"
                mobj.name = nm
                if mobj.data is not None:
                    mobj.data.name = f"{nm}_Mesh"
            for obj in new_objs:
                _move_to_collection(obj, product_coll)
            all_imported.extend(new_objs)
        return all_imported

    if ext in {".glb", ".gltf"}:
        bpy.ops.import_scene.gltf(filepath=str(safe_model))
    elif ext == ".obj":
        bpy.ops.wm.obj_import(filepath=str(safe_model))
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=str(safe_model))
    elif ext in {".usd", ".usdc", ".usda"}:
        bpy.ops.wm.usd_import(filepath=str(safe_model))
    elif ext == ".stl":
        if hasattr(bpy.ops.wm, "stl_import"):
            bpy.ops.wm.stl_import(filepath=str(safe_model))
        else:
            bpy.ops.import_mesh.stl(filepath=str(safe_model))
    else:
        raise ValueError(f"Unsupported model format for Blender import: {ext}")

    imported = [o for o in bpy.data.objects if o not in before]
    product_coll = _ensure_collection("Product")
    for obj in imported:
        _move_to_collection(obj, product_coll)
    return imported


def _world_bbox(mesh_objects: list[bpy.types.Object]) -> tuple[Vector, Vector]:
    bpy.context.view_layer.update()
    mins = Vector((float("inf"), float("inf"), float("inf")))
    maxs = Vector((float("-inf"), float("-inf"), float("-inf")))
    found = False
    for obj in mesh_objects:
        if obj.type != "MESH" or obj.data is None or len(obj.data.vertices) == 0:
            continue
        found = True
        for corner in obj.bound_box:
            wc = obj.matrix_world @ Vector(corner)
            mins.x = min(mins.x, wc.x)
            mins.y = min(mins.y, wc.y)
            mins.z = min(mins.z, wc.z)
            maxs.x = max(maxs.x, wc.x)
            maxs.y = max(maxs.y, wc.y)
            maxs.z = max(maxs.z, wc.z)
    if not found:
        raise RuntimeError("No valid mesh geometry found in imported model.")
    return mins, maxs


def _unique_object_name(base: str, used: set[str], asm_id: str) -> str:
    if base not in used:
        used.add(base)
        return base
    if asm_id != "primary":
        cand = f"{base}_{asm_id}"
        if cand not in used:
            used.add(cand)
            return cand
    idx = 2
    while f"{base}_{idx}" in used:
        idx += 1
    out = f"{base}_{idx}"
    used.add(out)
    return out


def _apply_prefix(name: str, prefix: str | None) -> str:
    if not prefix:
        return name
    clean = str(prefix).strip().rstrip("_")
    if not clean:
        return name
    if name.lower().startswith(f"{clean.lower()}_"):
        return name
    return f"{clean}_{name}"


def _import_assemblies(assemblies_spec: list[dict[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    used_mesh_names: set[str] = set()
    imported_assemblies: list[dict[str, Any]] = []

    for entry in assemblies_spec:
        asm_id = str(entry.get("id") or "primary")
        prefix = entry.get("prefix")
        model_path = Path(entry["model_path"])
        objs = _import_model(model_path, run_dir)
        meshes = [o for o in objs if o.type == "MESH" and o.data is not None and len(o.data.vertices) > 0]
        for mobj in meshes:
            desired = _apply_prefix(mobj.name, prefix)
            unique = _unique_object_name(desired, used_mesh_names, asm_id)
            if mobj.name != unique:
                mobj.name = unique
            if mobj.data is not None:
                mobj.data.name = f"{unique}_Mesh"
        imported_assemblies.append(
            {
                "id": asm_id,
                "prefix": prefix,
                "objects": objs,
                "meshes": meshes,
            }
        )

    return imported_assemblies


def _normalize_assemblies(
    imported_assemblies: list[dict[str, Any]],
    model_cfg: dict[str, Any],
    recipe: dict[str, Any],
) -> dict[str, Any]:
    product_coll = _ensure_collection("Product")
    root = bpy.data.objects.new("BRW_ProductRoot", None)
    product_coll.objects.link(root)

    asm_recipes = recipe.get("assemblies", {}) if isinstance(recipe.get("assemblies"), dict) else {}
    unit_scale_cfg = model_cfg.get("unit_scale", "auto")

    primary_entry = imported_assemblies[0]
    if not primary_entry["meshes"]:
        raise RuntimeError("Primary imported file contains no mesh objects.")
    prim_min, prim_max = _world_bbox(primary_entry["meshes"])
    prim_extents = prim_max - prim_min
    prim_max_dim = max(prim_extents.x, prim_extents.y, prim_extents.z)
    if unit_scale_cfg == "auto":
        primary_scale = 0.001 if prim_max_dim > 5.0 else 1.0
    else:
        primary_scale = float(unit_scale_cfg)

    visible_mesh_objs: list[bpy.types.Object] = []
    mesh_to_assembly: dict[str, str] = {}
    asm_report: list[dict[str, Any]] = []

    for idx, entry in enumerate(imported_assemblies):
        asm_id = entry["id"]
        objs = entry["objects"]
        meshes = entry["meshes"]
        asm_cfg = asm_recipes.get(asm_id, {}) if isinstance(asm_recipes.get(asm_id), dict) else {}
        visible = bool(asm_cfg.get("visible", True))

        if idx == 0:
            asm_scale = primary_scale
        else:
            sc_cfg = asm_cfg.get("unit_scale", "inherit")
            if sc_cfg == "inherit":
                asm_scale = primary_scale
            elif sc_cfg == "auto":
                if meshes:
                    amin, amax = _world_bbox(meshes)
                    aext = amax - amin
                    asm_scale = 0.001 if max(aext.x, aext.y, aext.z) > 5.0 else 1.0
                else:
                    asm_scale = primary_scale
            else:
                asm_scale = float(sc_cfg)

        asm_rot = list(asm_cfg.get("rotation_deg", [0.0, 0.0, 0.0]))
        asm_off_mm = list(asm_cfg.get("offset_mm", [0.0, 0.0, 0.0]))

        asm_root = bpy.data.objects.new(f"BRW_Asm_{asm_id}", None)
        product_coll.objects.link(asm_root)

        objs_set = set(objs)
        top_level = [o for o in objs if o.parent is None or o.parent not in objs_set]
        for obj in top_level:
            mat = obj.matrix_world.copy()
            obj.parent = asm_root
            obj.matrix_world = mat

        asm_root.scale = (asm_scale, asm_scale, asm_scale)
        asm_root.rotation_euler = Euler(
            (math.radians(asm_rot[0]), math.radians(asm_rot[1]), math.radians(asm_rot[2])),
            "XYZ",
        )
        asm_root.location = Vector(
            (asm_off_mm[0] * 0.001, asm_off_mm[1] * 0.001, asm_off_mm[2] * 0.001)
        )
        asm_root.parent = root

        for mobj in meshes:
            mesh_to_assembly[mobj.name] = asm_id
            if visible:
                visible_mesh_objs.append(mobj)
            else:
                mobj.hide_render = True
                mobj.hide_viewport = True

        asm_report.append(
            {
                "id": asm_id,
                "prefix": entry.get("prefix"),
                "mesh_count": len(meshes),
                "visible": visible,
                "scale_applied": asm_scale,
                "offset_mm": [float(x) for x in asm_off_mm],
                "rotation_deg": [float(x) for x in asm_rot],
            }
        )

    if not visible_mesh_objs:
        raise RuntimeError("No visible mesh objects across assemblies.")

    bpy.context.view_layer.update()
    base_rot_deg = list(model_cfg.get("rotation_deg", [0.0, 0.0, 0.0]))
    base_mesh_locs = {obj.name: obj.location.copy() for obj in visible_mesh_objs}

    def apply_pose(rot_deg: list[float], explode_rules: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        for obj in visible_mesh_objs:
            obj.location = base_mesh_locs[obj.name].copy()
        root.location = Vector((0.0, 0.0, 0.0))
        root.rotation_euler = Euler(
            (math.radians(rot_deg[0]), math.radians(rot_deg[1]), math.radians(rot_deg[2])),
            "XYZ",
        )
        bpy.context.view_layer.update()

        if explode_rules:
            for obj in visible_mesh_objs:
                dz_mm = 0.0
                for rule in explode_rules:
                    pat = rule.get("match", "")
                    if pat and (
                        fnmatch.fnmatch(obj.name.lower(), pat.lower())
                        or fnmatch.fnmatch(obj.data.name.lower(), pat.lower())
                    ):
                        dz_mm = float(rule.get("dz_mm", 0.0))
                        break
                if dz_mm != 0.0:
                    obj.matrix_world.translation.z += dz_mm * 0.001
            bpy.context.view_layer.update()

        bmin, bmax = _world_bbox(visible_mesh_objs)
        shift = Vector(((bmin.x + bmax.x) * 0.5, (bmin.y + bmax.y) * 0.5, bmin.z))
        root.location -= shift
        bpy.context.view_layer.update()

        fmin, fmax = _world_bbox(visible_mesh_objs)
        extents = fmax - fmin
        center = (fmin + fmax) * 0.5
        radius = max(extents.length * 0.5, 0.005)
        return {
            "scale_applied": primary_scale,
            "min": [round(fmin.x, 5), round(fmin.y, 5), round(fmin.z, 5)],
            "max": [round(fmax.x, 5), round(fmax.y, 5), round(fmax.z, 5)],
            "extents": [round(extents.x, 5), round(extents.y, 5), round(extents.z, 5)],
            "center": [round(center.x, 5), round(center.y, 5), round(center.z, 5)],
            "radius": round(radius, 5),
        }

    initial_bounds = apply_pose(base_rot_deg, None)
    initial_bounds["mesh_objects"] = visible_mesh_objs
    initial_bounds["mesh_to_assembly"] = mesh_to_assembly
    initial_bounds["assemblies"] = asm_report
    initial_bounds["base_rot_deg"] = base_rot_deg
    initial_bounds["apply_pose"] = apply_pose
    return initial_bounds


def _set_input_if_exists(node: bpy.types.Node, name: str, value: Any) -> None:
    sock = node.inputs.get(name)
    if sock is not None:
        sock.default_value = value


def _build_pbr_material(name: str, spec: dict[str, Any], default_bevel_mm: float) -> bpy.types.Material:
    mat = bpy.data.materials.new(name=name)
    nt = _enable_nodes(mat)
    nodes = nt.nodes
    links = nt.links
    nodes.clear()

    out = nodes.new("ShaderNodeOutputMaterial")
    out.location = (500, 0)

    bsdf = nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (180, 0)
    links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])

    base_color = spec.get("base_color", [0.75, 0.75, 0.75])
    if len(base_color) == 3:
        base_color = [*base_color, 1.0]
    _set_input_if_exists(bsdf, "Base Color", tuple(base_color))
    _set_input_if_exists(bsdf, "Metallic", float(spec.get("metallic", 0.0)))
    roughness = float(spec.get("roughness", 0.32))
    _set_input_if_exists(bsdf, "Roughness", roughness)
    _set_input_if_exists(bsdf, "IOR", float(spec.get("ior", 1.45)))

    for key, sock_name in (
        ("coat_weight", "Coat Weight"),
        ("coat_roughness", "Coat Roughness"),
        ("anisotropic", "Anisotropic"),
        ("transmission_weight", "Transmission Weight"),
        ("subsurface_weight", "Subsurface Weight"),
        ("specular_ior_level", "Specular IOR Level"),
        ("emission_strength", "Emission Strength"),
    ):
        if key in spec:
            _set_input_if_exists(bsdf, sock_name, float(spec[key]))

    if "emission_color" in spec:
        ec = spec["emission_color"]
        if len(ec) == 3:
            ec = [*ec, 1.0]
        _set_input_if_exists(bsdf, "Emission Color", tuple(ec))

    tex_coord = nodes.new("ShaderNodeTexCoord")
    tex_coord.location = (-780, -100)

    r_var = float(spec.get("roughness_variation", 0.0))
    if r_var > 0.0:
        r_noise = nodes.new("ShaderNodeTexNoise")
        r_noise.location = (-480, 120)
        r_noise.inputs["Scale"].default_value = float(spec.get("roughness_scale", 45.0))
        r_noise.inputs["Detail"].default_value = 6.0
        r_noise.inputs["Roughness"].default_value = 0.6
        links.new(tex_coord.outputs["Object"], r_noise.inputs["Vector"])

        mrange = nodes.new("ShaderNodeMapRange")
        mrange.location = (-200, 120)
        mrange.inputs["From Min"].default_value = 0.25
        mrange.inputs["From Max"].default_value = 0.75
        mrange.inputs["To Min"].default_value = max(0.01, roughness - r_var)
        mrange.inputs["To Max"].default_value = min(0.98, roughness + r_var)
        links.new(r_noise.outputs["Fac"], mrange.inputs["Value"])
        links.new(mrange.outputs["Result"], bsdf.inputs["Roughness"])

    bevel_mm = float(spec.get("bevel_mm", default_bevel_mm))
    normal_output = None

    if bevel_mm > 0.0:
        bevel = nodes.new("ShaderNodeBevel")
        bevel.location = (-420, -240)
        bevel.samples = 4
        bevel.inputs["Radius"].default_value = bevel_mm * 0.001
        normal_output = bevel.outputs["Normal"]

    grain_bump = float(spec.get("grain_bump", 0.0))
    if grain_bump > 0.0:
        g_noise = nodes.new("ShaderNodeTexNoise")
        g_noise.location = (-480, -60)
        g_noise.inputs["Scale"].default_value = float(spec.get("grain_scale", 650.0))
        g_noise.inputs["Detail"].default_value = 8.0
        g_noise.inputs["Roughness"].default_value = 0.65
        links.new(tex_coord.outputs["Object"], g_noise.inputs["Vector"])

        bump = nodes.new("ShaderNodeBump")
        bump.location = (-160, -140)
        bump.inputs["Strength"].default_value = grain_bump
        bump.inputs["Distance"].default_value = 0.00015
        links.new(g_noise.outputs["Fac"], bump.inputs["Height"])
        if normal_output is not None:
            links.new(normal_output, bump.inputs["Normal"])
        normal_output = bump.outputs["Normal"]

    if normal_output is not None:
        links.new(normal_output, bsdf.inputs["Normal"])

    return mat


def _upgrade_existing_cad_material(mat: bpy.types.Material, bevel_mm: float) -> None:
    if mat is None or mat.node_tree is None:
        return
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        return

    r_sock = bsdf.inputs.get("Roughness")
    if r_sock is not None and not r_sock.is_linked:
        if r_sock.default_value > 0.85 or r_sock.default_value < 0.02:
            r_sock.default_value = 0.34

    n_sock = bsdf.inputs.get("Normal")
    if bevel_mm > 0.0 and n_sock is not None and not n_sock.is_linked:
        bevel = nt.nodes.new("ShaderNodeBevel")
        bevel.location = (bsdf.location.x - 240, bsdf.location.y - 260)
        bevel.samples = 4
        bevel.inputs["Radius"].default_value = bevel_mm * 0.001
        nt.links.new(bevel.outputs["Normal"], n_sock)


def _assign_unique_material(obj: bpy.types.Object, mat: bpy.types.Material) -> None:
    """Assign material without mutating sibling objects sharing the same Mesh datablock."""
    if obj.data.users > 1:
        obj.data = obj.data.copy()
    obj.data.materials.clear()
    obj.data.materials.append(mat)


def _apply_materials(
    mesh_objs: list[bpy.types.Object],
    recipe: dict[str, Any],
    presets: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    mat_cfg = recipe.get("materials", {})
    default_mat_name = mat_cfg.get("default", "preserve_cad")
    assignments = mat_cfg.get("assignments", [])
    default_bevel_mm = float(recipe.get("model", {}).get("default_bevel_mm", 0.25))

    cache: dict[str, bpy.types.Material] = {}

    def resolve_material(spec_or_name: Any, cache_key: str) -> bpy.types.Material:
        if cache_key in cache:
            return cache[cache_key]
        if isinstance(spec_or_name, str):
            if spec_or_name not in presets:
                raise KeyError(
                    f"Unknown material preset '{spec_or_name}'. Available: {', '.join(sorted(presets))}"
                )
            spec = presets[spec_or_name]
        elif isinstance(spec_or_name, dict):
            base_name = spec_or_name.get("preset")
            spec = dict(presets[base_name]) if base_name and base_name in presets else {}
            spec.update(spec_or_name)
        else:
            raise ValueError(f"Invalid material definition: {spec_or_name}")
        mat = _build_pbr_material(f"BRW_{cache_key}", spec, default_bevel_mm)
        cache[cache_key] = mat
        return mat

    upgraded_cad: set[str] = set()
    part_report: list[dict[str, Any]] = []

    for obj in mesh_objs:
        matched_rule = None
        for idx, rule in enumerate(assignments):
            pattern = rule.get("match", "")
            if pattern and (
                fnmatch.fnmatch(obj.name.lower(), pattern.lower())
                or fnmatch.fnmatch(obj.data.name.lower(), pattern.lower())
            ):
                matched_rule = (idx, rule)
                break

        assigned_label = "preserve_cad"
        if matched_rule is not None:
            idx, rule = matched_rule
            if "material" in rule:
                spec_or_name = rule["material"]
                key = (
                    spec_or_name
                    if isinstance(spec_or_name, str)
                    else f"custom_{idx}_{obj.name[:24]}"
                )
                mat = resolve_material(spec_or_name, key)
                assigned_label = key
                _assign_unique_material(obj, mat)
        elif default_mat_name != "preserve_cad":
            mat = resolve_material(default_mat_name, default_mat_name)
            assigned_label = default_mat_name
            _assign_unique_material(obj, mat)
        else:
            if len(obj.data.materials) == 0:
                fallback = resolve_material("anodized_alu_silver", "anodized_alu_silver")
                _assign_unique_material(obj, fallback)
                assigned_label = "anodized_alu_silver (fallback)"
            else:
                for slot_mat in obj.data.materials:
                    if slot_mat and slot_mat.name not in upgraded_cad:
                        _upgrade_existing_cad_material(slot_mat, default_bevel_mm)
                        upgraded_cad.add(slot_mat.name)
                assigned_label = f"preserve_cad ({obj.data.materials[0].name})"

        part_report.append(
            {
                "name": obj.name,
                "vertices": len(obj.data.vertices),
                "polygons": len(obj.data.polygons),
                "material": assigned_label,
            }
        )

    return part_report


def _build_cyclorama(
    studio_cfg: dict[str, Any],
    radius: float,
    transparent_bg: bool,
) -> bpy.types.Object:
    studio_coll = _ensure_collection("Studio")
    backdrop_mode = studio_cfg.get("backdrop", "cyclorama")

    if backdrop_mode == "bowl":
        flat_r = max(radius * 12.0, 2.8)
        curve_r = max(radius * 8.0, 2.0)
        wall_h = max(radius * 22.0, 5.0)
        radial_steps = 64

        profile_rz: list[tuple[float, float]] = [(0.0, 0.0), (flat_r, 0.0)]
        curve_segs = 20
        for i in range(1, curve_segs + 1):
            ang = (math.pi * 0.5) * (i / curve_segs)
            r = flat_r + curve_r * math.sin(ang)
            z = curve_r * (1.0 - math.cos(ang))
            profile_rz.append((r, z))
        profile_rz.append((flat_r + curve_r, curve_r + wall_h))

        verts: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
        faces: list[tuple[int, ...]] = []
        ring_starts: list[int] = []
        for r, z in profile_rz[1:]:
            ring_starts.append(len(verts))
            for s in range(radial_steps):
                theta = (2.0 * math.pi * s) / radial_steps
                verts.append((r * math.cos(theta), r * math.sin(theta), z))

        r0 = ring_starts[0]
        for s in range(radial_steps):
            s_next = (s + 1) % radial_steps
            faces.append((0, r0 + s, r0 + s_next))
        for ri in range(len(ring_starts) - 1):
            a0 = ring_starts[ri]
            b0 = ring_starts[ri + 1]
            for s in range(radial_steps):
                s_next = (s + 1) % radial_steps
                faces.append((a0 + s, b0 + s, b0 + s_next, a0 + s_next))
    else:
        width = max(radius * 26.0, 2.5)
        floor_front = max(radius * 9.0, 1.0)
        floor_back = max(radius * 4.5, 0.5)
        curve_r = max(radius * 3.5, 0.35)
        wall_h = max(radius * 12.0, 1.5)

        pts_yz: list[tuple[float, float]] = [(-floor_front, 0.0), (floor_back, 0.0)]
        segments = 24
        for i in range(1, segments + 1):
            ang = (math.pi * 0.5) * (i / segments)
            y = floor_back + curve_r * math.sin(ang)
            z = curve_r * (1.0 - math.cos(ang))
            pts_yz.append((y, z))
        pts_yz.append((floor_back + curve_r, curve_r + wall_h))

        verts = []
        faces = []
        half_w = width * 0.5
        for y, z in pts_yz:
            verts.append((-half_w, y, z))
            verts.append((half_w, y, z))
        for i in range(len(pts_yz) - 1):
            a = i * 2
            b = a + 1
            c = a + 3
            d = a + 2
            faces.append((a, b, c, d))

    mesh = bpy.data.meshes.new("BRW_CycloramaMesh")
    mesh.from_pydata(verts, [], faces)
    for poly in mesh.polygons:
        poly.use_smooth = True
    mesh.update()

    obj = bpy.data.objects.new("BRW_Cyclorama", mesh)
    studio_coll.objects.link(obj)

    if transparent_bg:
        obj.is_shadow_catcher = True

    mat = bpy.data.materials.new("BRW_BackdropMat")
    nt = _enable_nodes(mat)
    bsdf = next(
        (n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"),
        nt.nodes.new("ShaderNodeBsdfPrincipled"),
    )
    col = studio_cfg.get("backdrop_color", [0.84, 0.85, 0.87])
    bsdf.inputs["Base Color"].default_value = (col[0], col[1], col[2], 1.0)
    bsdf.inputs["Roughness"].default_value = float(studio_cfg.get("backdrop_roughness", 0.62))
    _set_input_if_exists(bsdf, "Specular IOR Level", 0.20)
    obj.data.materials.append(mat)
    return obj


def _spherical_to_vec(center: Vector, distance: float, az_deg: float, el_deg: float) -> Vector:
    az = math.radians(az_deg)
    el = math.radians(el_deg)
    cos_el = math.cos(el)
    dx = math.sin(az) * cos_el * distance
    dy = -math.cos(az) * cos_el * distance
    dz = math.sin(el) * distance
    return center + Vector((dx, dy, dz))


def _aim_object_at(obj: bpy.types.Object, target: Vector) -> None:
    direction = target - obj.location
    rot_quat = direction.to_track_quat("-Z", "Y")
    obj.rotation_euler = rot_quat.to_euler()


def _build_negative_fill_flags(studio_cfg: dict[str, Any], center: Vector, radius: float) -> None:
    flags = studio_cfg.get("flags", [])
    if not flags:
        return
    studio_coll = _ensure_collection("Studio")
    for idx, spec in enumerate(flags):
        name = spec.get("name", f"NegFlag_{idx}")
        w = radius * float(spec.get("width_mult", 1.8)) * 0.5
        h = radius * float(spec.get("height_mult", 1.2)) * 0.5
        mesh = bpy.data.meshes.new(f"BRW_{name}_Mesh")
        mesh.from_pydata([(-w, -h, 0.0), (w, -h, 0.0), (w, h, 0.0), (-w, h, 0.0)], [], [(0, 1, 2, 3)])
        mesh.update()
        obj = bpy.data.objects.new(f"BRW_{name}", mesh)
        dist = radius * float(spec.get("distance_mult", 2.8))
        obj.location = _spherical_to_vec(
            center,
            dist,
            float(spec.get("azimuth_deg", -110.0)),
            float(spec.get("elevation_deg", 18.0)),
        )
        _aim_object_at(obj, center)
        obj.visible_camera = False
        obj.visible_shadow = False
        mat = bpy.data.materials.new(f"BRW_{name}_Mat")
        nt = _enable_nodes(mat)
        bsdf = next(
            (n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"),
            nt.nodes.new("ShaderNodeBsdfPrincipled"),
        )
        col = spec.get("color", [0.06, 0.065, 0.075])
        bsdf.inputs["Base Color"].default_value = (col[0], col[1], col[2], 1.0)
        bsdf.inputs["Roughness"].default_value = 0.95
        _set_input_if_exists(bsdf, "Specular IOR Level", 0.0)
        obj.data.materials.append(mat)
        studio_coll.objects.link(obj)


def _setup_world(
    scene: bpy.types.Scene,
    studio_cfg: dict[str, Any],
    resolved_hdri_path: str | None,
) -> dict[str, Any] | None:
    world = scene.world
    if world is None:
        world = bpy.data.worlds.new("BRW_World")
        scene.world = world
    nt = _enable_nodes(world)
    nodes = nt.nodes
    links = nt.links
    nodes.clear()

    out = nodes.new("ShaderNodeOutputWorld")
    out.location = (560, 0)

    wc = studio_cfg.get("world_color", [0.78, 0.80, 0.84])
    world_strength = float(studio_cfg.get("world_strength", 0.28))

    hdri_file = Path(resolved_hdri_path).resolve() if resolved_hdri_path else None
    if hdri_file is not None and not hdri_file.is_file():
        raise FileNotFoundError(f"Resolved HDRI file not found: {hdri_file}")

    if hdri_file is not None:
        tc = nodes.new("ShaderNodeTexCoord")
        tc.location = (-840, 120)
        mapping = nodes.new("ShaderNodeMapping")
        mapping.location = (-640, 120)
        rot_deg = float(studio_cfg.get("hdri_rotation_deg", 0.0))
        mapping.inputs["Rotation"].default_value = (0.0, 0.0, math.radians(rot_deg))

        env = nodes.new("ShaderNodeTexEnvironment")
        env.location = (-380, 120)
        env.image = bpy.data.images.load(str(hdri_file))
        links.new(tc.outputs["Generated"], mapping.inputs["Vector"])
        links.new(mapping.outputs["Vector"], env.inputs["Vector"])

        color_out = env.outputs["Color"]

        sat = float(studio_cfg.get("hdri_saturation", 1.0))
        if abs(sat - 1.0) > 1e-4:
            hsv = nodes.new("ShaderNodeHueSaturation")
            hsv.location = (-140, 140)
            hsv.inputs["Saturation"].default_value = max(0.0, sat)
            links.new(color_out, hsv.inputs["Color"])
            color_out = hsv.outputs["Color"]

        tint = studio_cfg.get("hdri_tint")
        if isinstance(tint, (list, tuple)) and len(tint) >= 3:
            vmul = nodes.new("ShaderNodeVectorMath")
            vmul.operation = "MULTIPLY"
            vmul.location = (20, 140)
            vmul.inputs[1].default_value = (float(tint[0]), float(tint[1]), float(tint[2]))
            links.new(color_out, vmul.inputs[0])
            color_out = vmul.outputs["Vector"]

        hdri_strength = float(studio_cfg.get("hdri_strength", 0.8))
        hdri_bg = nodes.new("ShaderNodeBackground")
        hdri_bg.location = (180, 120)
        hdri_bg.inputs["Strength"].default_value = hdri_strength
        links.new(color_out, hdri_bg.inputs["Color"])

        backdrop_mode = studio_cfg.get("backdrop", "cyclorama")
        camera_visible = bool(studio_cfg.get("hdri_camera_visible", backdrop_mode == "none"))
        if camera_visible:
            links.new(hdri_bg.outputs["Background"], out.inputs["Surface"])
        else:
            cam_bg = nodes.new("ShaderNodeBackground")
            cam_bg.location = (180, -80)
            cam_bg.inputs["Color"].default_value = (wc[0], wc[1], wc[2], 1.0)
            cam_bg.inputs["Strength"].default_value = world_strength

            lp = nodes.new("ShaderNodeLightPath")
            lp.location = (180, 320)

            mix_sh = nodes.new("ShaderNodeMixShader")
            mix_sh.location = (380, 40)
            links.new(lp.outputs["Is Camera Ray"], mix_sh.inputs["Fac"])
            links.new(hdri_bg.outputs["Background"], mix_sh.inputs[1])
            links.new(cam_bg.outputs["Background"], mix_sh.inputs[2])
            links.new(mix_sh.outputs["Shader"], out.inputs["Surface"])

        return {
            "path": str(hdri_file),
            "filename": hdri_file.name,
            "strength": hdri_strength,
            "rotation_deg": rot_deg,
            "saturation": sat,
            "camera_visible": camera_visible,
        }

    bg = nodes.new("ShaderNodeBackground")
    bg.location = (180, 0)
    bg.inputs["Color"].default_value = (wc[0], wc[1], wc[2], 1.0)
    bg.inputs["Strength"].default_value = world_strength
    links.new(bg.outputs["Background"], out.inputs["Surface"])
    return None


def _build_studio_lights(studio_cfg: dict[str, Any], center: Vector, radius: float) -> None:
    studio_coll = _ensure_collection("Studio")
    for spec in studio_cfg.get("lights", []):
        name = spec.get("name", "StudioLight")
        ldata = bpy.data.lights.new(name=f"BRW_{name}", type="AREA")
        ldata.shape = "RECTANGLE"
        dist = radius * float(spec.get("distance_mult", 2.4))
        ldata.size = radius * float(spec.get("size_mult", 1.4))
        ldata.size_y = radius * float(spec.get("size_y_mult", 0.9))
        ldata.energy = float(spec.get("energy_base", 120.0)) * (dist * dist)
        col = spec.get("color", [1.0, 1.0, 1.0])
        ldata.color = (col[0], col[1], col[2])
        if hasattr(ldata, "spread"):
            ldata.spread = math.radians(float(spec.get("spread_deg", 85.0)))

        lobj = bpy.data.objects.new(name=f"BRW_{name}", object_data=ldata)
        lobj.location = _spherical_to_vec(
            center,
            dist,
            float(spec.get("azimuth_deg", 40.0)),
            float(spec.get("elevation_deg", 35.0)),
        )
        _aim_object_at(lobj, center)
        studio_coll.objects.link(lobj)


def _create_camera(
    cam_name: str,
    cam_spec: dict[str, Any],
    center: Vector,
    radius: float,
    aspect: float,
) -> bpy.types.Object:
    cam_coll = _ensure_collection("Cameras")
    cdata = bpy.data.cameras.new(name=f"BRW_Cam_{cam_name}")
    cdata.sensor_width = 36.0
    lens_mm = float(cam_spec.get("lens_mm", 85.0))
    cdata.lens = lens_mm
    cdata.clip_start = max(radius * 0.01, 0.001)
    cdata.clip_end = max(radius * 500.0, 100.0)

    cobj = bpy.data.objects.new(name=f"BRW_Cam_{cam_name}", object_data=cdata)

    if cam_spec.get("mode") == "explicit" and "location" in cam_spec and "target" in cam_spec:
        cobj.location = Vector(cam_spec["location"])
        target = Vector(cam_spec["target"])
    else:
        fill = max(0.2, min(4.0, float(cam_spec.get("frame_fill", 0.72))))
        sensor_min = cdata.sensor_width / max(aspect, 1.0) if aspect >= 1.0 else cdata.sensor_width
        half_fov = math.atan((sensor_min * 0.5) / lens_mm)
        distance = (radius / max(math.sin(half_fov), 0.05)) / fill
        az = float(cam_spec.get("azimuth_deg", 35.0))
        el = float(cam_spec.get("elevation_deg", 24.0))
        t_off = cam_spec.get("target_offset", [0.0, 0.0, 0.0])
        target = center + Vector((float(t_off[0]), float(t_off[1]), float(t_off[2])))
        cobj.location = _spherical_to_vec(target, distance, az, el)

    _aim_object_at(cobj, target)

    if cam_spec.get("dof_enabled", False):
        cdata.dof.use_dof = True
        focus_off = float(cam_spec.get("focus_offset_m", 0.0))
        cdata.dof.focus_distance = max(0.02, (target - cobj.location).length + focus_off)
        cdata.dof.aperture_fstop = float(cam_spec.get("fstop", 5.6))
        cdata.dof.aperture_blades = int(cam_spec.get("aperture_blades", 9))

    cam_coll.objects.link(cobj)
    return cobj


def main() -> None:
    job_path = _parse_job_path()
    job = json.loads(job_path.read_text(encoding="utf-8"))

    run_dir = Path(job["run_dir"]).resolve()
    model_path = Path(job["model_path"])
    recipe = json.loads(Path(job["recipe_path"]).read_text(encoding="utf-8"))
    presets = json.loads(Path(job["materials_path"]).read_text(encoding="utf-8"))
    mode = _validate_safe_name(str(job.get("mode", "preview")), label="mode")
    raw_tag = job.get("output_tag")
    output_tag = _validate_safe_name(str(raw_tag), label="output_tag") if raw_tag else None
    overrides = job.get("overrides", {})

    _clear_scene()
    scene = bpy.context.scene

    render_cfg = recipe.get("render", {})
    mode_cfg = render_cfg.get(mode) or render_cfg.get("preview") or {}

    width = int(overrides.get("width") or mode_cfg.get("width", 1200))
    height = int(overrides.get("height") or mode_cfg.get("height", 900))
    samples = int(overrides["samples"]) if overrides.get("samples") else int(mode_cfg.get("samples", 48))
    denoiser = str(mode_cfg.get("denoiser", "OPTIX"))
    transparent_bg = (
        bool(overrides["transparent_bg"])
        if overrides.get("transparent_bg") is not None
        else bool(render_cfg.get("transparent_bg", False))
    )

    gpu_report = _configure_cycles_and_gpu(scene, denoiser)
    _configure_color_management(scene, render_cfg)

    scene.render.resolution_x = width
    scene.render.resolution_y = height
    scene.render.resolution_percentage = 100
    scene.render.film_transparent = transparent_bg
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA" if transparent_bg else "RGB"
    scene.cycles.samples = samples

    assemblies_spec = job.get("assemblies") or [
        {"id": "primary", "model_path": str(model_path), "prefix": None}
    ]
    imported_assemblies = _import_assemblies(assemblies_spec, run_dir)
    norm = _normalize_assemblies(imported_assemblies, recipe.get("model", {}), recipe)
    part_report = _apply_materials(norm["mesh_objects"], recipe, presets)
    mesh_to_asm = norm.get("mesh_to_assembly", {})
    for p in part_report:
        p["assembly"] = mesh_to_asm.get(p["name"], "primary")

    center = Vector(norm["center"])
    radius = float(norm["radius"])
    studio_cfg = recipe.get("studio", {})

    if studio_cfg.get("backdrop", "cyclorama") != "none":
        _build_cyclorama(studio_cfg, radius, transparent_bg)
    hdri_report = _setup_world(scene, studio_cfg, job.get("resolved_hdri_path"))
    _build_studio_lights(studio_cfg, center, radius)
    _build_negative_fill_flags(studio_cfg, center, radius)

    cam_cfg = recipe.get("cameras", {})
    cam_presets = cam_cfg.get("presets", {"hero": {}})
    default_cam_name = cam_cfg.get("default", "hero")
    requested_cams: list[str] = job.get("cameras") or [default_cam_name]
    if "all" in requested_cams:
        requested_cams = list(cam_presets.keys())

    aspect = width / max(height, 1)
    apply_pose = norm["apply_pose"]
    base_rot_deg = norm["base_rot_deg"]

    cam_objects: dict[str, bpy.types.Object] = {}
    for cname, cspec in cam_presets.items():
        safe_cname = _validate_safe_name(cname, label="camera_name")
        if "model_rotation_deg" in cspec or "explode_z_mm" in cspec:
            pose_bounds = apply_pose(
                cspec.get("model_rotation_deg", base_rot_deg),
                cspec.get("explode_z_mm"),
            )
            c_center = Vector(pose_bounds["center"])
            c_radius = float(pose_bounds["radius"])
        else:
            c_center = center
            c_radius = radius
        cam_objects[safe_cname] = _create_camera(safe_cname, cspec, c_center, c_radius, aspect)

    # Validate all requested cameras before saving or rendering
    validated_requested: list[str] = []
    for cname in requested_cams:
        safe_cname = _validate_safe_name(cname, label="camera_name")
        if safe_cname not in cam_objects:
            raise KeyError(
                f"Unknown camera '{safe_cname}'. Available: {', '.join(sorted(cam_objects))}"
            )
        validated_requested.append(safe_cname)

    apply_pose(base_rot_deg, None)
    scene.camera = cam_objects[validated_requested[0]]

    save_blend = job.get("save_blend")
    if save_blend:
        blend_out = _ensure_within(run_dir, Path(save_blend))
        bpy.ops.wm.save_as_mainfile(filepath=str(blend_out))

    renders_dir = _ensure_within(run_dir, run_dir / "renders")
    renders_dir.mkdir(parents=True, exist_ok=True)
    rendered_files: list[dict[str, Any]] = []

    for safe_cname in validated_requested:
        cspec = cam_presets[safe_cname]
        if "model_rotation_deg" in cspec or "explode_z_mm" in cspec:
            apply_pose(
                cspec.get("model_rotation_deg", base_rot_deg),
                cspec.get("explode_z_mm"),
            )
        else:
            apply_pose(base_rot_deg, None)

        scene.camera = cam_objects[safe_cname]
        png_name = f"{mode}_{output_tag}_{safe_cname}.png" if output_tag else f"{mode}_{safe_cname}.png"
        out_png = _ensure_within(renders_dir, renders_dir / png_name)
        scene.render.filepath = str(out_png)
        t0 = time.perf_counter()
        bpy.ops.render.render(write_still=True)
        dt_sec = round(time.perf_counter() - t0, 2)
        rendered_files.append(
            {
                "camera": safe_cname,
                "path": str(out_png),
                "width": width,
                "height": height,
                "samples": samples,
                "render_seconds": dt_sec,
            }
        )

    report = {
        "ok": True,
        "blender_version": bpy.app.version_string,
        "mode": mode,
        "gpu": gpu_report,
        "hdri": hdri_report,
        "assemblies": norm.get("assemblies", []),
        "transparent_bg": transparent_bg,
        "normalized_bounds_m": {
            "scale_applied": norm["scale_applied"],
            "min": norm["min"],
            "max": norm["max"],
            "extents": norm["extents"],
            "center": norm["center"],
            "radius": norm["radius"],
        },
        "blender_parts": part_report,
        "scene_blend": str(_ensure_within(run_dir, Path(save_blend))) if save_blend else None,
        "outputs": rendered_files,
    }
    Path(job["report_path"]).write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
