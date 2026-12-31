# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a Blender .blend from a MigotoLab scene export (manifest + .ib/.vb).

This module imports bpy lazily.  It never imports the MIT migotolab package;
the only contract is the JSON manifest and compact mesh files.
"""

from __future__ import annotations

import math
from pathlib import Path
import shutil
from typing import Callable, Iterable

import numpy as np

from .inputs import GroupInput, ManifestInput, TextureInput, load_scene_manifest


Progress = Callable[[str], None] | None


def _load_image(bpy, texture: TextureInput | None, textures_dir: Path, pack: bool):
    if texture is None or texture.png_path is None or not texture.png_path.is_file():
        return None
    source = texture.png_path
    destination = textures_dir / (texture.resource.lower() + ".png")
    try:
        same = source.resolve() == destination.resolve()
    except OSError:
        same = False
    if not same and (not destination.exists() or destination.stat().st_size != source.stat().st_size):
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    try:
        image = bpy.data.images.load(str(destination), check_existing=True)
    except RuntimeError:
        return None
    if pack:
        try:
            if not image.packed_file:
                image.pack()
        except RuntimeError:
            pass
    return image


def _new_material(bpy, group: GroupInput, textures_dir: Path, pack_textures: bool):
    material = bpy.data.materials.new(name="ML_" + group.name)
    material.use_nodes = True
    material["migotolab_group"] = group.id
    nodes = material.node_tree.nodes
    links = material.node_tree.links
    nodes.clear()
    output = nodes.new("ShaderNodeOutputMaterial")
    output.location = (760, 40)
    bsdf = nodes.new("ShaderNodeBsdfPrincipled")
    bsdf.location = (440, 40)
    links.new(bsdf.outputs["BSDF"], output.inputs["Surface"])
    bsdf.inputs["Base Color"].default_value = (0.68, 0.68, 0.68, 1.0)
    bsdf.inputs["Roughness"].default_value = 0.68
    bsdf.inputs["Metallic"].default_value = 0.0
    diffuse_entry = group.textures.get("diffuse")
    light_entry = group.textures.get("light")
    normal_entry = group.textures.get("normal")
    diffuse_image = _load_image(bpy, diffuse_entry, textures_dir, pack_textures) if diffuse_entry else None
    light_image = _load_image(bpy, light_entry, textures_dir, pack_textures) if light_entry else None
    normal_image = _load_image(bpy, normal_entry, textures_dir, pack_textures) if normal_entry else None
    diffuse_node = None
    if diffuse_image:
        material["migotolab_diffuse"] = diffuse_entry.filename
        diffuse_node = nodes.new("ShaderNodeTexImage")
        diffuse_node.label = "Diffuse (sRGB)"
        diffuse_node.image = diffuse_image
        diffuse_node.location = (-720, 220)
    if light_image:
        material["migotolab_lightmap"] = light_entry.filename
        light_node = nodes.new("ShaderNodeTexImage")
        light_node.label = "LightMap channels: G=shadow, B=shine (linear)"
        light_node.image = light_image
        light_node.location = (-720, -80)
        separate = nodes.new("ShaderNodeSeparateColor")
        separate.mode = "RGB"
        separate.location = (-440, -80)
        links.new(light_node.outputs["Color"], separate.inputs["Color"])
        ao_map = nodes.new("ShaderNodeMapRange")
        ao_map.label = "LightMap.G shadow mask"
        ao_map.inputs["From Min"].default_value = 0.0
        ao_map.inputs["From Max"].default_value = 1.0
        ao_map.inputs["To Min"].default_value = 0.45
        ao_map.inputs["To Max"].default_value = 1.0
        ao_map.location = (-220, -80)
        links.new(separate.outputs["Green"], ao_map.inputs["Value"])
        roughness = nodes.new("ShaderNodeMapRange")
        roughness.label = "LightMap.B shine -> roughness"
        roughness.inputs["To Min"].default_value = 0.88
        roughness.inputs["To Max"].default_value = 0.36
        roughness.location = (-220, -360)
        links.new(separate.outputs["Blue"], roughness.inputs["Value"])
        links.new(roughness.outputs["Result"], bsdf.inputs["Roughness"])
        if diffuse_node:
            multiply = nodes.new("ShaderNodeMixRGB")
            multiply.blend_type = "MULTIPLY"
            multiply.label = "Diffuse × LightMap.G shade"
            multiply.inputs[0].default_value = 1.0
            multiply.location = (80, 160)
            links.new(diffuse_node.outputs["Color"], multiply.inputs[1])
            links.new(ao_map.outputs["Result"], multiply.inputs[2])
            links.new(multiply.outputs["Color"], bsdf.inputs["Base Color"])
        else:
            gray = nodes.new("ShaderNodeCombineColor")
            gray.location = (80, -120)
            for channel in ("Red", "Green", "Blue"):
                links.new(ao_map.outputs["Result"], gray.inputs[channel])
            links.new(gray.outputs["Color"], bsdf.inputs["Base Color"])
    elif diffuse_node:
        links.new(diffuse_node.outputs["Color"], bsdf.inputs["Base Color"])
    if normal_image:
        material["migotolab_normal"] = normal_entry.filename
        normal_node = nodes.new("ShaderNodeTexImage")
        normal_node.label = "Normal map"
        normal_node.image = normal_image
        normal_node.image.colorspace_settings.name = "Non-Color"
        normal_node.location = (-720, -560)
        normal_map = nodes.new("ShaderNodeNormalMap")
        normal_map.location = (-220, -560)
        links.new(normal_node.outputs["Color"], normal_map.inputs["Color"])
        links.new(normal_map.outputs["Normal"], bsdf.inputs["Normal"])
    material["migotolab_note"] = (
        "Preview material: Diffuse RGB with LightMap.G/B channels. "
        "HSR's game-side ramp, palettes and reflection LUTs are not part of a MOD."
    )
    return material


def _add_vertex_groups(obj, vertices: np.ndarray) -> int:
    weights = vertices["weights"].astype(np.float32)
    bones = vertices["bones"].astype(np.uint32)
    if weights.size == 0 or float(np.max(weights)) <= 1e-7:
        return 0
    quantized = np.clip(np.rint(weights * 255.0), 0, 255).astype(np.uint32)
    combos: dict[int, dict[int, list[int]]] = {}
    for corner in range(4):
        valid = (quantized[:, corner] > 0) & (weights[:, corner] > 1e-7)
        bone_values = bones[valid, corner]
        quant_values = quantized[valid, corner]
        if bone_values.size == 0:
            continue
        combined = bone_values.astype(np.uint64) << np.uint64(8) | quant_values.astype(np.uint64)
        unique, inverse = np.unique(combined, return_inverse=True)
        for index, code in enumerate(unique):
            bone_id = int(code >> 8)
            weight_code = int(code & 0xFF)
            combos.setdefault(bone_id, {}).setdefault(weight_code, []).extend(np.flatnonzero(valid)[inverse == index].tolist())
    groups_added = 0
    for bone_id in sorted(combos):
        vg = obj.vertex_groups.new(name=f"bone_{bone_id:04d}")
        groups_added += 1
        for weight_code in sorted(combos[bone_id]):
            indices = combos[bone_id][weight_code]
            if indices:
                vg.add(indices, weight_code / 255.0, "REPLACE")
    return groups_added


def _create_mesh_object(bpy, group: GroupInput, textures_dir: Path, pack_textures: bool, ini_path: str):
    vertices = group.vertices
    indices = group.indices
    mesh = bpy.data.meshes.new("MLMesh_" + group.name)
    vertex_count = int(vertices.size)
    index_count = int(indices.size)
    triangle_count = index_count // 3
    positions = np.ascontiguousarray(vertices["position"], dtype=np.float32).reshape(-1)
    mesh.vertices.add(vertex_count)
    mesh.vertices.foreach_set("co", positions)
    mesh.loops.add(index_count)
    mesh.loops.foreach_set("vertex_index", indices.astype(np.int32, copy=False))
    mesh.polygons.add(triangle_count)
    mesh.polygons.foreach_set("loop_start", np.arange(0, index_count, 3, dtype=np.int32))
    mesh.polygons.foreach_set("loop_total", np.full(triangle_count, 3, dtype=np.int32))
    mesh.update(calc_edges=True)
    try:
        mesh.polygons.foreach_set("use_smooth", np.ones(triangle_count, dtype=bool))
    except Exception:
        pass
    uv0 = np.ascontiguousarray(vertices["uv0"][indices], dtype=np.float32).reshape(-1)
    uv_layer = mesh.uv_layers.new(name="UVMap")
    uv_layer.data.foreach_set("uv", uv0)
    if float(np.max(np.abs(vertices["uv1"]))) > 1e-8:
        uv1 = np.ascontiguousarray(vertices["uv1"][indices], dtype=np.float32).reshape(-1)
        uv_layer1 = mesh.uv_layers.new(name="UV1")
        uv_layer1.data.foreach_set("uv", uv1)
    colors = np.ascontiguousarray(vertices["color"], dtype=np.float32)
    try:
        color_attr = mesh.color_attributes.new(name="Color", type="FLOAT_COLOR", domain="POINT")
        color_attr.data.foreach_set("color", colors.reshape(-1))
    except Exception:
        pass
    mesh.update()
    obj = bpy.data.objects.new("ML_" + group.name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    material = _new_material(bpy, group, textures_dir, pack_textures)
    mesh.materials.append(material)
    obj["migotolab_group_id"] = group.id
    obj["migotolab_source_ini"] = ini_path
    obj["migotolab_layout"] = group.layout
    obj["migotolab_vertex_count"] = int(vertex_count)
    obj["migotolab_triangle_count"] = int(triangle_count)
    obj["migotolab_draw_sections"] = ", ".join(group.draw_sections)
    obj["migotolab_note"] = "Y-up game coordinates are kept in mesh data; object is rotated +90° X for Blender Z-up."
    obj.rotation_euler[0] = math.radians(90.0)
    groups_added = _add_vertex_groups(obj, vertices)
    obj["migotolab_bone_groups"] = groups_added
    return obj


def export_blend_from_manifest(
    manifest_path: str | Path,
    blend_path: str | Path | None = None,
    *,
    group_ids: Iterable[str] | None = None,
    pack_textures: bool = False,
    progress: Progress = None,
) -> str:
    """Build and save a .blend from a MigotoLab v1 scene manifest.

    bpy is imported lazily so importing the package for inspection is cheap
    and so callers understand that this function initialises Blender's global
    state.  Run it in its own process/executable, as MigotoLab does.
    """
    scene_input = load_scene_manifest(manifest_path)
    wanted = set(group_ids) if group_ids else None
    groups = [group for group in scene_input.groups if wanted is None or group.id in wanted]
    if not groups:
        raise ValueError("没有可写入 .blend 的网格组（检查 --group 参数或清单是否为空）")
    if blend_path is None:
        blend_stem = Path(scene_input.raw.get("ini") or scene_input.manifest_path.parent.name).stem or "scene"
        destination = scene_input.manifest_path.parent / (blend_stem + "_restored.blend")
    else:
        destination = Path(blend_path).expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)

    import bpy
    from mathutils import Vector

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.scene.unit_settings.system = "METRIC"
    textures_dir = destination.parent / "textures"
    objects = []
    for index, group in enumerate(groups, 1):
        if progress:
            progress(f"[{index}/{len(groups)}] 写入 Blender 网格 {group.name} ({group.vertices.size} 顶点)")
        objects.append(
            _create_mesh_object(bpy, group, textures_dir, pack_textures, scene_input.ini_path)
        )
    mins = np.min([group.bounds_min if group.bounds_min is not None else group.vertices["position"].min(axis=0) for group in groups], axis=0)
    maxs = np.max([group.bounds_max if group.bounds_max is not None else group.vertices["position"].max(axis=0) for group in groups], axis=0)
    center = (mins + maxs) * 0.5
    radius = max(float(np.linalg.norm(maxs - mins) * 0.5), 0.1)
    scene_data = bpy.context.scene
    world = bpy.data.worlds.new("MigotoLabWorld")
    world.use_nodes = True
    background = world.node_tree.nodes.get("Background")
    if background:
        background.inputs[0].default_value = (0.035, 0.04, 0.055, 1.0)
        background.inputs[1].default_value = 0.45
    scene_data.world = world
    sun_data = bpy.data.lights.new("ML_KeyLight", type="SUN")
    sun_data.energy = 3.0
    sun = bpy.data.objects.new("ML_KeyLight", sun_data)
    bpy.context.scene.collection.objects.link(sun)
    sun.rotation_euler = (math.radians(35.0), 0.0, math.radians(25.0))
    fill_data = bpy.data.lights.new("ML_FillLight", type="SUN")
    fill_data.energy = 1.3
    fill = bpy.data.objects.new("ML_FillLight", fill_data)
    bpy.context.scene.collection.objects.link(fill)
    fill.rotation_euler = (math.radians(-55.0), 0.0, math.radians(-135.0))
    camera_data = bpy.data.cameras.new("ML_Camera")
    camera = bpy.data.objects.new("ML_Camera", camera_data)
    bpy.context.scene.collection.objects.link(camera)
    direction = Vector((0.75, 1.35, 1.55)).normalized()
    camera.location = Vector(center.tolist()) + direction * radius * 2.6
    target = Vector(center.tolist())
    camera.rotation_euler = (target - camera.location).to_track_quat("-Z", "Y").to_euler()
    camera_data.lens = 50.0
    camera_data.clip_start = max(radius * 0.001, 0.001)
    camera_data.clip_end = max(radius * 100.0, 1000.0)
    scene_data.camera = camera
    scene_data.render.resolution_x = 960
    scene_data.render.resolution_y = 960
    scene_data.render.resolution_percentage = 100
    try:
        scene_data.render.engine = "BLENDER_EEVEE_NEXT"
    except TypeError:
        scene_data.render.engine = "BLENDER_EEVEE"
    scene_data["migotolab_ini"] = scene_input.ini_path
    scene_data["migotolab_group_count"] = len(groups)
    scene_data["migotolab_note"] = (
        "Reconstructed bind-pose mesh. MOD files do not include the game skeleton, "
        "so bone indices are stored as vertex groups without an armature."
    )
    bpy.ops.wm.save_as_mainfile(filepath=str(destination), compress=True)
    if progress:
        progress(f"已保存 .blend: {destination}")
    return str(destination)
