# SPDX-License-Identifier: GPL-3.0-or-later
"""Read the public MigotoLab scene manifest without importing the MIT package."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

import numpy as np


VERTEX_STRIDE = 104
VERTEX_DTYPE = np.dtype(
    [
        ("position", "<f4", (3,)),
        ("normal", "<f4", (3,)),
        ("tangent", "<f4", (4,)),
        ("uv0", "<f4", (2,)),
        ("uv1", "<f4", (2,)),
        ("color", "<f4", (4,)),
        ("weights", "<f4", (4,)),
        ("bones", "<u4", (4,)),
    ]
)
assert VERTEX_DTYPE.itemsize == VERTEX_STRIDE


class BlendInputError(ValueError):
    pass


@dataclass
class TextureInput:
    role: str
    resource: str
    filename: str
    png_path: Path | None = None


@dataclass
class GroupInput:
    id: str
    name: str
    vertices: np.ndarray
    indices: np.ndarray
    textures: dict[str, TextureInput | None] = field(default_factory=dict)
    aux: list[TextureInput] = field(default_factory=list)
    draw_sections: list[str] = field(default_factory=list)
    layout: str = ""
    warnings: list[str] = field(default_factory=list)
    bounds_min: np.ndarray | None = None
    bounds_max: np.ndarray | None = None

    def center_radius(self) -> tuple[np.ndarray, float]:
        if self.bounds_min is not None and self.bounds_max is not None:
            mins, maxs = self.bounds_min, self.bounds_max
        else:
            mins = self.vertices["position"].astype(np.float64).min(axis=0)
            maxs = self.vertices["position"].astype(np.float64).max(axis=0)
        center = (mins + maxs) * 0.5
        radius = max(float(np.linalg.norm(maxs - mins) * 0.5), 0.1)
        return center, radius


@dataclass
class ManifestInput:
    manifest_path: Path
    ini_path: str
    groups: list[GroupInput]
    raw: dict[str, Any]


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _texture_entry(base: Path, entry: dict[str, Any] | None, role: str | None = None) -> TextureInput | None:
    if not entry:
        return None
    blender_png = entry.get("blend_png")
    png_path: Path | None = None
    if blender_png:
        png_path = _resolve(base, str(blender_png))
    elif str(entry.get("filename", "")).lower().endswith(".png") and entry.get("path"):
        png_path = _resolve(base, str(entry["path"]))
    return TextureInput(
        role=str(entry.get("role") or role or "aux"),
        resource=str(entry.get("resource") or Path(str(entry.get("filename") or "texture")).stem),
        filename=str(entry.get("filename") or ""),
        png_path=png_path,
    )


def load_scene_manifest(manifest_path: str | Path) -> ManifestInput:
    manifest_path = Path(manifest_path).expanduser().resolve()
    if not manifest_path.is_file():
        raise BlendInputError(f"找不到 scene_manifest.json: {manifest_path}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BlendInputError(f"无法读取清单: {error}") from error
    if raw.get("schema") != "migotolab.scene.v1":
        raise BlendInputError(f"不支持的清单 schema: {raw.get('schema')!r}（需要 migotolab.scene.v1）")
    base = manifest_path.parent
    groups: list[GroupInput] = []
    for index, item in enumerate(raw.get("groups") or []):
        group_id = str(item.get("id") or f"group_{index}")
        files = item.get("files") or {}
        ib_path = _resolve(base, str(files.get("ib") or ""))
        vb_path = _resolve(base, str(files.get("vb") or ""))
        if not vb_path.is_file() or not ib_path.is_file():
            raise BlendInputError(f"{group_id}: 缺少 .vb 或 .ib 文件")
        vertices = np.fromfile(vb_path, dtype=VERTEX_DTYPE)
        indices = np.fromfile(ib_path, dtype="<u4")
        declared_vertices = int(item.get("vertex_count") or 0)
        declared_indices = int(item.get("index_count") or 0)
        if declared_vertices and vertices.size != declared_vertices:
            raise BlendInputError(f"{group_id}: .vb 顶点数 {vertices.size} != 清单 {declared_vertices}（请确认 stride=104 的统一布局）")
        if declared_indices and indices.size != declared_indices:
            raise BlendInputError(f"{group_id}: .ib 索引数 {indices.size} != 清单 {declared_indices}")
        if indices.size % 3:
            raise BlendInputError(f"{group_id}: .ib 索引数不是 3 的倍数")
        if indices.size and int(indices.max()) >= vertices.size:
            raise BlendInputError(f"{group_id}: .ib 引用了不存在的顶点 {int(indices.max())} >= {vertices.size}")
        material = item.get("material") or {}
        texture_entries = material.get("textures") or {}
        textures: dict[str, TextureInput | None] = {}
        for role in ("diffuse", "light", "normal", "emission"):
            textures[role] = _texture_entry(base, texture_entries.get(role), role)
        aux = [
            entry for raw_entry in (texture_entries.get("aux") or [])
            if (entry := _texture_entry(base, raw_entry, "aux")) is not None
        ]
        bounds = item.get("bounds") or {}
        bounds_min = np.array(bounds["min"], dtype=np.float32) if bounds.get("min") is not None else None
        bounds_max = np.array(bounds["max"], dtype=np.float32) if bounds.get("max") is not None else None
        source = item.get("source") or {}
        groups.append(
            GroupInput(
                id=group_id,
                name=str(item.get("name") or group_id),
                vertices=np.ascontiguousarray(vertices),
                indices=np.ascontiguousarray(indices, dtype=np.uint32),
                textures=textures,
                aux=aux,
                draw_sections=[str(value) for value in source.get("draw_sections") or []],
                layout=str(source.get("layout") or ""),
                warnings=[str(value) for value in item.get("warnings") or []],
                bounds_min=bounds_min,
                bounds_max=bounds_max,
            )
        )
    return ManifestInput(manifest_path=manifest_path, ini_path=str(raw.get("ini") or ""), groups=groups, raw=raw)
