"""Export reconstructed meshes as compact .ib + unified .vb files and metadata."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from typing import Any, Iterable

from .geometry import MeshGroup, Scene, VERTEX_ITEMSIZE
from .ini_parser import IniProject
from .textures import texture_preview_png
from . import __version__


VERTEX_LAYOUT_DESCRIPTION: dict[str, Any] = {
    "byte_order": "little",
    "stride": VERTEX_ITEMSIZE,
    "fields": [
        {"name": "POSITION", "offset": 0, "format": "float32[3]"},
        {"name": "NORMAL", "offset": 12, "format": "float32[3]"},
        {"name": "TANGENT", "offset": 24, "format": "float32[4]"},
        {"name": "TEXCOORD0", "offset": 40, "format": "float32[2]"},
        {"name": "TEXCOORD1", "offset": 48, "format": "float32[2]"},
        {"name": "COLOR", "offset": 56, "format": "float32[4]"},
        {"name": "BLENDWEIGHT", "offset": 72, "format": "float32[4]"},
        {"name": "BLENDINDICES", "offset": 88, "format": "uint32[4]"},
    ],
}


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(payload)
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _write_json(path: Path, payload: Any) -> None:
    _atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _texture_entry(
    project: IniProject,
    role: str,
    resource,
    out_dir: Path | None = None,
    prepare_png: bool = False,
) -> dict[str, Any] | None:
    if resource is None:
        return None
    path = project.resource_path(resource)
    entry = {
        "role": role,
        "resource": resource.name,
        "filename": resource.filename,
        "path": str(path),
        "exists": path.is_file(),
    }
    if prepare_png and out_dir is not None:
        try:
            png = texture_preview_png(project, resource, max_size=2048)
            if png is not None and Path(png).is_file():
                destination = out_dir / "textures" / (resource.key + ".png")
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = Path(png).resolve()
                if source != destination.resolve():
                    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
                    try:
                        shutil.copyfile(source, temporary)
                        os.replace(temporary, destination)
                    finally:
                        try:
                            temporary.unlink()
                        except OSError:
                            pass
                entry["blend_png"] = destination.relative_to(out_dir).as_posix()
        except Exception as error:
            entry["blend_png_error"] = str(error)
    return entry


def group_manifest(
    project: IniProject,
    group: MeshGroup,
    out_dir: Path,
    *,
    prepare_blend_textures: bool = False,
) -> dict[str, Any]:
    textures = {}
    for role, resource in group.material.roles.items():
        entry = _texture_entry(project, role, resource, out_dir, prepare_blend_textures)
        if entry:
            textures[role] = entry
    textures["aux"] = [
        entry for resource in group.material.aux
        if (entry := _texture_entry(project, "aux", resource, out_dir, prepare_blend_textures)) is not None
    ]
    return {
        "schema": "migotolab.mesh.v1",
        "id": group.id,
        "name": group.name,
        "files": {
            "ib": group.id + ".ib",
            "vb": group.id + ".vb",
            "metadata": group.id + ".json",
        },
        "index_format": "uint32",
        "index_count": group.triangle_count * 3,
        "triangle_count": group.triangle_count,
        "vertex_count": group.vertex_count,
        "vertex_layout": VERTEX_LAYOUT_DESCRIPTION,
        "submeshes": [submesh.as_dict() for submesh in group.submeshes],
        "source": {
            "ini": str(project.ini_path),
            "ib_resource": group.ib_resource,
            "ib_filename": group.ib_filename,
            "position_resource": group.position_resource,
            "position_filename": group.position_filename,
            "texcoord_resource": group.texcoord_resource,
            "blend_resource": group.blend_resource,
            "draw_sections": sorted({draw.section_name for draw in group.draws}),
            "draw_count": len(group.draws),
            "layout": group.layout,
            "position_stride": group.position_stride,
            "texcoord_stride": group.texcoord_stride,
        },
        "material": {
            "textures": textures,
            "sources": dict(group.material.sources),
        },
        "bounds": {
            "min": [float(x) for x in group.bounds_min] if group.bounds_min is not None else None,
            "max": [float(x) for x in group.bounds_max] if group.bounds_max is not None else None,
        },
        "warnings": list(group.warnings),
    }


def export_scene(
    scene: Scene,
    project: IniProject,
    out_dir: str | Path,
    *,
    group_ids: Iterable[str] | None = None,
    prepare_blend_textures: bool = True,
    progress=None,
) -> dict[str, Any]:
    """Write compact uint32 .ib, unified .vb, per-mesh JSON and a scene manifest.

    The .vb stride is 104 bytes (see ``VERTEX_LAYOUT_DESCRIPTION``). PNG copies
    of the resolved material textures are placed in ``<out>/textures`` and
    referenced by ``blend_png`` in the manifest so the separate GPL .blend
    exporter can read the export without importing any MIT-library internals.
    """
    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    wanted = set(group_ids) if group_ids is not None else None
    groups = [group for group in scene.groups if wanted is None or group.id in wanted]
    decoded = [group for group in groups if group.vertices is not None and group.indices is not None]
    if not decoded:
        raise ValueError("没有可导出的已解码网格")

    exported_groups: list[dict[str, Any]] = []
    if progress:
        progress(f"开始导出 {len(decoded)} 个网格到 {out}")
    for index, group in enumerate(decoded, 1):
        ib_name = group.id + ".ib"
        vb_name = group.id + ".vb"
        _atomic_write_bytes(out / ib_name, group.indices.astype("<u4", copy=False).tobytes(order="C"))
        _atomic_write_bytes(out / vb_name, group.vertices.astype(group.vertices.dtype, copy=False).tobytes(order="C"))
        manifest = group_manifest(project, group, out, prepare_blend_textures=prepare_blend_textures)
        _write_json(out / (group.id + ".json"), manifest)
        exported_groups.append(manifest)
        if progress:
            progress(f"[{index}/{len(decoded)}] {group.name}: {group.vertex_count} 顶点, {group.triangle_count} 三角形")

    scene_manifest = {
        "schema": "migotolab.scene.v1",
        "generator": f"MigotoLab {__version__}",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "ini": str(project.ini_path),
        "draw_type": scene.draw_type,
        "time": scene.time,
        "variables": {key: value for key, value in scene.variables.items()},
        "vertex_layout": VERTEX_LAYOUT_DESCRIPTION,
        "groups": exported_groups,
        "warnings": [warning.as_dict() for warning in scene.warnings],
        "unmatched_draws": scene.unmatched_draws,
        "blend_bundle": {
            "contract": "migotolab.blend-input.v1",
            "textures_prepared": bool(prepare_blend_textures),
            "textures_dir": "textures",
        },
        "notes": [
            "IB indices are uint32 little-endian and remapped to the compact VB (base vertex already applied).",
            "VB records are normalized 104-byte interleaved attributes; they are not byte-identical to the game vertex layout.",
            "A MOD normally does not contain the game skeleton; bone weights/indices are preserved as vertex groups only.",
            "The optional .blend exporter is a separate GPL program; it consumes this manifest and the blend_png copies.",
            "Texture paths point at the original MOD files; no copyright-bearing assets were uploaded by MigotoLab.",
        ],
    }
    _write_json(out / "scene_manifest.json", scene_manifest)
    result: dict[str, Any] = {
        "output": str(out),
        "manifest": str(out / "scene_manifest.json"),
        "groups": [group["id"] for group in exported_groups],
        "files": [],
    }
    for group in exported_groups:
        result["files"].extend([str(out / group["files"]["ib"]), str(out / group["files"]["vb"]), str(out / group["files"]["metadata"])])
    if progress:
        progress("导出完成")
    return result
