"""Scene planning, generic vertex-layout decoding and mesh reconstruction.

HSR MODs in the wild use at least three vertex layouts:

* modern split streams: Position stride 40, Texcoord 20/8/4, Blend 32/4;
* merged legacy streams, stride 32/36, interleaving fp32 position with half
  precision normal/tangent/UV;
* files whose declared stride is stale, where the only consistent record size
  is discovered by comparing the file size with the maximum IB index.

The decoder handles all three and always returns one self-describing unified
vertex record.  It does not assume that a buffer ending in .buf is a position
buffer, nor that its INI stride is correct.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

import numpy as np

from .ini_parser import IniProject, ResourceDef, sanitize_filename
from .runtime import DrawSnapshot, FrameSnapshot, HashTextureBinding, Runtime, RuntimeWarning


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
VERTEX_ITEMSIZE = VERTEX_DTYPE.itemsize
RENDER_STRIDE = 72  # 18 float32: position(3) normal(3) tangent(4) uv0(2) uv1(2) color(4)


@dataclass
class TextureSet:
    roles: dict[str, ResourceDef | None] = field(default_factory=dict)
    aux: list[ResourceDef] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=dict)

    def get(self, role: str) -> ResourceDef | None:
        return self.roles.get(role)

    def signature(self) -> tuple:
        return (
            self.roles.get("diffuse").key if self.roles.get("diffuse") else None,
            self.roles.get("light").key if self.roles.get("light") else None,
            self.roles.get("normal").key if self.roles.get("normal") else None,
            self.roles.get("emission").key if self.roles.get("emission") else None,
            tuple(resource.key for resource in self.aux),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "roles": {role: (resource.filename if resource else None) for role, resource in self.roles.items()},
            "aux": [resource.filename for resource in self.aux],
            "sources": dict(self.sources),
        }


@dataclass
class Submesh:
    name: str
    first_index: int
    index_count: int
    section_name: str
    source_start_index: int
    source_index_count: int
    base_vertex: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "first_index": self.first_index,
            "index_count": self.index_count,
            "section": self.section_name,
            "source_start_index": self.source_start_index,
            "source_index_count": self.source_index_count,
            "base_vertex": self.base_vertex,
        }


@dataclass
class MeshGroup:
    id: str
    name: str
    ib_resource: str
    ib_filename: str
    position_resource: str | None
    position_filename: str | None
    texcoord_resource: str | None
    blend_resource: str | None
    material: TextureSet
    draws: list[DrawSnapshot]
    vertices: np.ndarray | None = None
    indices: np.ndarray | None = None
    submeshes: list[Submesh] = field(default_factory=list)
    vertex_count: int = 0
    triangle_count: int = 0
    bounds_min: np.ndarray | None = None
    bounds_max: np.ndarray | None = None
    layout: str = ""
    position_stride: int = 0
    texcoord_stride: int = 0
    warnings: list[str] = field(default_factory=list)
    estimated_triangles: int = 0
    estimated_vertices: int = 0

    def center_radius(self) -> tuple[np.ndarray, float]:
        if self.bounds_min is None or self.bounds_max is None:
            return np.zeros(3, dtype=np.float32), 1.0
        center = (self.bounds_min + self.bounds_max) * 0.5
        radius = float(np.linalg.norm(self.bounds_max - self.bounds_min) * 0.5)
        return center.astype(np.float32), max(radius, 1e-4)

    def as_dict(self, include_arrays: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "ib_resource": self.ib_resource,
            "ib_filename": self.ib_filename,
            "position_resource": self.position_resource,
            "position_filename": self.position_filename,
            "texcoord_resource": self.texcoord_resource,
            "blend_resource": self.blend_resource,
            "material": self.material.as_dict(),
            "draw_count": len(self.draws),
            "draw_sections": sorted({draw.section_name for draw in self.draws}),
            "vertex_count": self.vertex_count,
            "triangle_count": self.triangle_count,
            "layout": self.layout,
            "position_stride": self.position_stride,
            "texcoord_stride": self.texcoord_stride,
            "warnings": list(self.warnings),
            "submeshes": [submesh.as_dict() for submesh in self.submeshes],
            "bounds_min": [float(x) for x in self.bounds_min] if self.bounds_min is not None else None,
            "bounds_max": [float(x) for x in self.bounds_max] if self.bounds_max is not None else None,
        }
        if include_arrays:
            result["vertices"] = self.vertices.tolist() if self.vertices is not None else None
            result["indices"] = self.indices.tolist() if self.indices is not None else None
        return result


@dataclass
class Scene:
    ini_path: str
    groups: list[MeshGroup]
    warnings: list[RuntimeWarning]
    variables: dict[str, float | int]
    draw_type: int
    time: float
    raw_draw_count: int
    unmatched_draws: list[dict[str, Any]] = field(default_factory=list)

    @property
    def decoded(self) -> bool:
        return all(group.vertices is not None for group in self.groups)

    def summary(self) -> dict[str, Any]:
        return {
            "ini": self.ini_path,
            "draw_type": self.draw_type,
            "time": self.time,
            "raw_draw_count": self.raw_draw_count,
            "group_count": len(self.groups),
            "groups": [group.as_dict() for group in self.groups],
            "warnings": [warning.as_dict() for warning in self.warnings],
            "unmatched_draws": self.unmatched_draws,
            "variables": dict(self.variables),
        }


@dataclass
class _GroupDraft:
    id: str
    name: str
    ib: ResourceDef
    position: ResourceDef
    texcoord: ResourceDef | None
    blend: ResourceDef | None
    material: TextureSet
    draws: list[DrawSnapshot] = field(default_factory=list)

    @property
    def key(self) -> tuple:
        return (
            self.ib.key,
            self.position.key,
            self.texcoord.key if self.texcoord else None,
            self.blend.key if self.blend else None,
            self.material.signature(),
        )


_ROLE_KEYS = ("diffuse", "light", "normal", "emission")
_TEXTURE_ROLE_SUFFIX = re.compile(
    r"(?:(?:high)?lightmap|normalmap|diffusemap|diffuse|materialmap|emissionmap|stockingmap|maskmap|ramp(?:map)?|shadowmap)\d*$",
    re.IGNORECASE,
)


def _texture_family(section_name: str) -> str:
    """Strip TextureOverride, semantic role and single-letter variant suffixes."""
    stem = re.sub(r"(?i)^textureoverride", "", section_name).strip()
    for _ in range(8):
        updated = re.sub(r"(?i)[-_]low\d*$", "", stem)
        updated = _TEXTURE_ROLE_SUFFIX.sub("", updated)
        if updated == stem:
            break
        stem = updated
    variant = re.match(r"^(.+?)([A-Z])$", stem)
    if variant and len(variant.group(1)) >= 3:
        stem = variant.group(1)
    return stem.lower()


def _numeric_families_related(first: str, second: str | None) -> bool:
    if not first or not second:
        return False
    if first == second:
        return True
    if first.startswith(second):
        remainder = first[len(second):]
    elif second.startswith(first):
        remainder = second[len(first):]
    else:
        return False
    # Allow numbered sibling parts (limb -> limb2) but never collapse distinct
    # semantic families such as body/hair/face that only share a prefix.
    return bool(re.fullmatch(r"[._-]?\d+", remainder))


def _families_related(first: str, second: str | None) -> bool:
    """Whether a later draw may inherit the previous draw's material set."""
    if _numeric_families_related(first, second):
        return True
    if not first or not second:
        return False
    common = 0
    for char_a, char_b in zip(first, second):
        if char_a != char_b:
            break
        common += 1
    # Sibling setup sections can use different trailing role words while still
    # sharing a long logical prefix. Require a substantial shared prefix so
    # unrelated parts under a common project prefix never inherit wrongly.
    return common >= 8 and common >= 0.6 * min(len(first), len(second))


def classify_texture_role(name: str) -> str | None:
    lower = name.lower()
    if any(token in lower for token in ("normalmap", "normal_map", "normal-map", "normalmap")):
        return "normal"
    if re.search(r"(^|[_\-.])normal($|[_\-.])", lower):
        return "normal"
    if any(token in lower for token in ("lightmap", "light_map", "light-map", "highlighmap")):
        return "light"
    if re.search(r"(^|[_\-.])ilm($|[_\-.])", lower):
        return "light"
    if any(token in lower for token in ("diffuse", "deffuse", "albedo", "basecolor", "base_color")):
        return "diffuse"
    if any(token in lower for token in ("emissionmap", "emissive", "glowmap")):
        return "emission"
    if any(token in lower for token in ("materialmap", "material_map", "stockingmap", "maskmap", "rampmap", "metalm map")):
        return "aux"
    if any(token in lower for token in ("material", "stocking", "mask", "ramp", "metal", "lut", "specular", "roughness", "occlusion")):
        return "aux"
    if any(token in lower for token in ("faceshadow", "face_shadow", "shadowmap", "shadow")):
        return "light"
    return None


def _dedupe(resources: list[ResourceDef]) -> list[ResourceDef]:
    seen: set[str] = set()
    result: list[ResourceDef] = []
    for resource in resources:
        if resource.key not in seen:
            seen.add(resource.key)
            result.append(resource)
    return result


def _unique_active_hash_textures(snapshot: FrameSnapshot, *, prefer_non_low: bool = True) -> list[HashTextureBinding]:
    active = snapshot.hash_textures
    if prefer_non_low:
        primary = [item for item in active if "-low" not in item.override_section.lower()]
        if primary:
            return primary
    return active


def _infer_texture_set(
    draw: DrawSnapshot,
    snapshot: FrameSnapshot,
    previous: TextureSet | None,
    previous_family: str | None = None,
) -> TextureSet:
    chosen: dict[str, ResourceDef | None] = {role: None for role in _ROLE_KEYS}
    sources: dict[str, str] = {}
    aux: list[ResourceDef] = []
    chosen_keys: set[str] = set()

    def assign(resource: ResourceDef | None, source: str) -> None:
        if resource is None or not resource.is_texture:
            return
        role = classify_texture_role(resource.name + " " + resource.filename)
        if role == "aux":
            if resource.key not in chosen_keys and resource not in aux:
                aux.append(resource)
            return
        if role is None:
            return
        if chosen.get(role) is None and resource.key not in chosen_keys:
            chosen[role] = resource
            chosen_keys.add(resource.key)
            sources[role] = source

    direct_items = [
        (slot, draw.textures[slot])
        for slot in sorted(draw.textures, key=lambda value: int(re.search(r"(\d+)$", value).group(1)))
    ]
    # Explicit ps-tN bindings are the strongest signal: they are the state the
    # INI itself produced for this draw. This matters for legacy animated MODs
    # where dozens of hash sections (Diffuse.0, Diffuse.1, ...) share the same
    # name prefix but a CommandList selects exactly one per frame.
    for slot, resource in direct_items:
        role = classify_texture_role(resource.name + " " + resource.filename)
        if role is not None:
            assign(resource, f"direct:{slot}")

    owner_family = _texture_family(draw.section_name)
    family_pairs = [(item, _texture_family(item.override_section)) for item in snapshot.hash_textures]
    matches = [item for item, family in family_pairs if family == owner_family]
    if not matches:
        # Some character parts reuse the texture set of a numbered sibling
        # (for example limb and limb2); accept only a purely numeric extension.
        matches = [item for item, family in family_pairs if _numeric_families_related(family, owner_family)]
    # If the explicit binding names a numbered frame/channel variant, prefer
    # hash overrides carrying the same suffix (Diffuse.1 -> ...Diffuse.1).
    direct_suffixes = {
        match.group(1)
        for _slot, resource in direct_items
        if (match := re.search(r"(\.\d+)$", resource.name))
    }
    if direct_suffixes:
        suffix_matches = [
            item for item in matches
            if any(item.resource.name.lower().endswith(suffix.lower()) for suffix in direct_suffixes)
        ]
        if suffix_matches:
            matches = suffix_matches
    active_matches = [item for item in matches if "-low" not in item.override_section.lower()]
    if active_matches:
        matches = active_matches
    for item in matches:
        assign(item.resource, "hash:" + item.override_section)

    # Remaining explicit ps-tN resources: unknown names use conventional HSR
    # slots (t0 diffuse, t1 light, higher slots auxiliary).
    for slot, resource in direct_items:
        resource = draw.textures[slot]
        role = classify_texture_role(resource.name + " " + resource.filename)
        if role is not None:
            continue
        index = int(re.search(r"(\d+)$", slot).group(1))
        if index == 0 and chosen.get("diffuse") is None:
            chosen["diffuse"] = resource
            chosen_keys.add(resource.key)
            sources["diffuse"] = f"direct:{slot}"
        elif index == 1 and chosen.get("light") is None:
            chosen["light"] = resource
            chosen_keys.add(resource.key)
            sources["light"] = f"direct:{slot}"
        elif resource.key not in chosen_keys and resource not in aux:
            aux.append(resource)

    # Inherit missing channels from the preceding draw in the same INI. This
    # is how B/C submeshes of one character inherit A's body textures even
    # though they only carry a different IB override.
    if previous is not None and _families_related(owner_family, previous_family):
        for role in _ROLE_KEYS:
            if chosen.get(role) is None and previous.get(role) is not None:
                chosen[role] = previous.get(role)
                chosen_keys.add(previous.get(role).key)
                sources[role] = "inherited"
        for resource in previous.aux:
            if resource.key not in chosen_keys and resource not in aux:
                aux.append(resource)

    # Fill any remaining semantic slots from every active hash texture.
    for item in _unique_active_hash_textures(snapshot):
        resource = item.resource
        if resource.key in chosen_keys or resource in aux:
            continue
        role = classify_texture_role(resource.name + " " + resource.filename)
        if role in _ROLE_KEYS and chosen.get(role) is None:
            chosen[role] = resource
            chosen_keys.add(resource.key)
            sources[role] = "hash-fallback:" + item.override_section
        elif role == "aux":
            aux.append(resource)
        elif role is None:
            if chosen.get("diffuse") is None:
                chosen["diffuse"] = resource
                chosen_keys.add(resource.key)
                sources["diffuse"] = "hash-fallback:" + item.override_section
            elif chosen.get("light") is None:
                chosen["light"] = resource
                chosen_keys.add(resource.key)
                sources["light"] = "hash-fallback:" + item.override_section
            elif resource.key not in chosen_keys and resource not in aux:
                aux.append(resource)

    aux = [resource for resource in _dedupe(aux) if resource.key not in chosen_keys]
    return TextureSet(roles=chosen, aux=aux, sources=sources)


def _ib_item_size(resource: ResourceDef) -> int:
    fmt = resource.format.upper()
    if "R16_UINT" in fmt:
        return 2
    return 4


def _read_indices(runtime: Runtime, draw: DrawSnapshot) -> np.ndarray:
    item_size = _ib_item_size(draw.ib)
    raw = runtime.read_buffer(draw.ib, draw.start_index * item_size, draw.index_count * item_size)
    dtype = "<u2" if item_size == 2 else "<u4"
    count = (len(raw) // item_size) // 3 * 3
    if count == 0:
        return np.empty(0, dtype=np.int64)
    return np.frombuffer(raw[: count * item_size], dtype=dtype).astype(np.int64, copy=False) + int(draw.base_vertex)


def plan_scene(project: IniProject, runtime: Runtime, snapshot: FrameSnapshot) -> tuple[list[_GroupDraft], list[RuntimeWarning], list[dict[str, Any]], list[MeshGroup]]:
    """Resolve draw calls into stable geometry groups and material sets.

    Returns drafts, warnings, unmatched draw diagnostics, and lightweight
    MeshGroup metadata (without vertices/indices).
    """
    drafts: list[_GroupDraft] = []
    warnings = list(snapshot.warnings)
    unmatched: list[dict[str, Any]] = []
    preview_groups: list[MeshGroup] = []
    previous_material: TextureSet | None = None
    previous_family: str | None = None
    seen_draw_keys: set[tuple] = set()
    for draw in snapshot.draws:
        if draw.position is None:
            unmatched.append({"section": draw.section_name, "reason": "没有位置缓冲绑定"})
            continue
        draw_key = (
            draw.section_name, draw.line_no, draw.ib.key, draw.position.key,
            draw.start_index, draw.index_count, draw.base_vertex,
            draw.texcoord.key if draw.texcoord else None, draw.blend.key if draw.blend else None,
            tuple(sorted((slot, resource.key) for slot, resource in draw.textures.items())),
        )
        if draw_key in seen_draw_keys:
            continue
        seen_draw_keys.add(draw_key)
        material = _infer_texture_set(draw, snapshot, previous_material, previous_family)
        previous_material = material
        previous_family = _texture_family(draw.section_name)
        draft = None
        for existing in drafts:
            if (
                existing.ib.key == draw.ib.key
                and existing.position.key == draw.position.key
                and (existing.texcoord.key if existing.texcoord else None) == (draw.texcoord.key if draw.texcoord else None)
                and existing.material.signature() == material.signature()
            ):
                draft = existing
                break
        if draft is None:
            base_name = draw.ib.name
            if base_name.lower().startswith("resource"):
                base_name = base_name[8:]
            if base_name.lower().endswith("ib") and len(base_name) > 2:
                base_name = base_name[:-2]
            base_name = base_name or "mesh"
            used_names = {item.name for item in drafts}
            display_name = base_name
            suffix = 2
            while display_name in used_names:
                display_name = f"{base_name}_{suffix}"
                suffix += 1
            group_id = f"{sanitize_filename(project.name, 30)}__{sanitize_filename(display_name, 48)}"
            used_ids = {item.id for item in drafts}
            base_id = group_id
            id_suffix = 2
            while group_id in used_ids:
                group_id = f"{base_id}_{id_suffix}"
                id_suffix += 1
            draft = _GroupDraft(
                id=group_id,
                name=display_name,
                ib=draw.ib,
                position=draw.position,
                texcoord=draw.texcoord,
                blend=draw.blend,
                material=material,
            )
            drafts.append(draft)
        draft.draws.append(draw)

    draft_ids: dict[int, list[_GroupDraft]] = {}
    for draft in drafts:
        draft_ids.setdefault(id(draft), []).append(draft)

    for draft in drafts:
        index_arrays: list[np.ndarray] = []
        triangles = 0
        for draw in draft.draws:
            indices = _read_indices(runtime, draw)
            if indices.size:
                index_arrays.append(indices)
                triangles += int(indices.size // 3)
        unique_count = 0
        if index_arrays:
            concatenated = np.concatenate(index_arrays)
            if concatenated.size:
                unique_count = int(np.unique(concatenated).size)
        meta = MeshGroup(
            id=draft.id,
            name=draft.name,
            ib_resource=draft.ib.name,
            ib_filename=draft.ib.filename,
            position_resource=draft.position.name,
            position_filename=draft.position.filename,
            texcoord_resource=draft.texcoord.name if draft.texcoord else None,
            blend_resource=draft.blend.name if draft.blend else None,
            material=draft.material,
            draws=list(draft.draws),
            estimated_vertices=unique_count,
            estimated_triangles=triangles,
            triangle_count=triangles,
            vertex_count=unique_count,
            submeshes=[],
        )
        preview_groups.append(meta)
    return drafts, warnings, unmatched, preview_groups


def _candidate_strides(file_size: int, max_index: int, declared_stride: int) -> list[tuple[int, int]]:
    required = max_index + 1
    candidates = []
    for stride in dict.fromkeys([declared_stride, 32, 36, 40, 56, 28, 24, 16]):
        if stride <= 0 or file_size % stride:
            continue
        count = file_size // stride
        if count < required:
            continue
        candidates.append((stride, count))
    if not candidates:
        return []

    def score(item: tuple[int, int]) -> tuple:
        stride, count = item
        exact = count == required
        slack = count - required
        return (
            0 if exact else 1,
            abs(stride - declared_stride) if declared_stride else 99,
            0 if stride == 36 else (1 if stride == 32 else (2 if stride == 40 else (3 if stride == 56 else 4))),
            slack,
            -stride,
        )

    candidates.sort(key=score)
    return candidates


def _decode_merged_vertices(data: bytes, stride: int, indices: np.ndarray, count: int) -> tuple[np.ndarray, str]:
    """Decode legacy interleaved fp32 pos + half4 normal/tangent + half2 UVs."""
    if stride not in (32, 36):
        raise ValueError(f"不支持的旧式合并顶点 stride={stride}")
    if stride == 32:
        dtype = np.dtype(
            {
                "names": ["position", "normal", "tangent", "uv0"],
                "formats": [("<f4", (3,)), ("<f2", (4,)), ("<f2", (4,)), ("<f2", (2,))],
                "offsets": [0, 12, 20, 28],
                "itemsize": 32,
            }
        )
    else:
        # Two 36-byte packings are handled. Layout A stores the normal at +12,
        # tangent at +20 and two UV pairs at +28/+32. Layout B stores its
        # normal at +20, zeros at +12/+28, and has no UV in this stream (other
        # vertex streams may remain on the game's original buffers). Detect
        # which one is present from the data.
        normal12 = np.frombuffer(data[: count * 36], dtype=np.uint8).reshape(count, 36)[:, 12:20]
        half12 = np.frombuffer(np.ascontiguousarray(normal12), dtype="<f2").reshape(-1, 4).astype(np.float32)
        half12 = np.where(np.isfinite(half12), half12, 0.0)
        squared = np.sum(half12[:, :3] ** 2, axis=1)
        has_normal_at_12 = float(np.mean((squared > 0.25) & (squared < 4.0))) > 0.45
        if not has_normal_at_12:
            layout_dtype = np.dtype(
                {
                    "names": ["position", "normal"],
                    "formats": [("<f4", (3,)), ("<f2", (4,))],
                    "offsets": [0, 20],
                    "itemsize": 36,
                }
            )
            records = np.frombuffer(data[: count * 36], dtype=layout_dtype, count=count)
            selected = records[indices]
            vertices = np.zeros(indices.size, dtype=VERTEX_DTYPE)
            vertices["position"] = selected["position"].astype(np.float32)
            vertices["normal"] = selected["normal"][:, :3].astype(np.float32)
            vertices["color"] = 1.0
            return vertices, "legacy-merged36-alt"
        dtype = np.dtype(
            {
                "names": ["position", "normal", "tangent", "uv0", "uv1"],
                "formats": [("<f4", (3,)), ("<f2", (4,)), ("<f2", (4,)), ("<f2", (2,)), ("<f2", (2,))],
                "offsets": [0, 12, 20, 28, 32],
                "itemsize": 36,
            }
        )
    records = np.frombuffer(data[: count * stride], dtype=dtype, count=count)
    selected = records[indices]
    vertices = np.zeros(indices.size, dtype=VERTEX_DTYPE)
    vertices["position"] = selected["position"].astype(np.float32)
    vertices["normal"] = selected["normal"][:, :3].astype(np.float32)
    vertices["tangent"][:, :3] = selected["tangent"][:, :3].astype(np.float32)
    vertices["tangent"][:, 3] = selected["tangent"][:, 3].astype(np.float32)
    vertices["uv0"] = selected["uv0"].astype(np.float32)
    if "uv1" in dtype.names:
        vertices["uv1"] = selected["uv1"].astype(np.float32)
    vertices["color"] = 1.0
    return vertices, "legacy-merged"


def _decode_split_vertices(
    runtime: Runtime,
    draw_position: ResourceDef,
    position_data: bytes,
    texcoord: ResourceDef | None,
    blend: ResourceDef | None,
    indices: np.ndarray,
    count: int,
    position_stride: int = 40,
) -> tuple[np.ndarray, str, int]:
    if position_stride not in (40, 56):
        raise ValueError(f"不支持的拆分位置缓冲 stride={position_stride}")
    # Split streams put position, normal and tangent at the same offsets.
    # Newer 56-byte streams append a full float4 bitangent at offset +40; the
    # unified vertex record does not need it (the tangent w sign is retained).
    pos_dtype = np.dtype(
        {
            "names": ["position", "normal", "tangent"],
            "formats": [("<f4", (3,)), ("<f4", (3,)), ("<f4", (4,))],
            "offsets": [0, 12, 24],
            "itemsize": position_stride,
        }
    )
    records = np.frombuffer(position_data[: count * position_stride], dtype=pos_dtype, count=count)
    selected = records[indices]
    vertices = np.zeros(indices.size, dtype=VERTEX_DTYPE)
    vertices["position"] = selected["position"].astype(np.float32)
    vertices["normal"] = selected["normal"].astype(np.float32)
    vertices["tangent"] = selected["tangent"].astype(np.float32)
    vertices["uv0"] = 0
    vertices["uv1"] = 0
    vertices["color"] = 1
    vertices["weights"] = 0
    vertices["bones"] = 0

    texcoord_stride = texcoord.stride if texcoord is not None else 0
    layout = f"split-position{position_stride}"
    if texcoord is not None:
        raw = runtime.read_buffer(texcoord)
        stride = texcoord_stride
        if stride <= 0 or len(raw) % stride or len(raw) // stride < count:
            for candidate in (28, 20, 8, 4, 16, 12):
                if len(raw) % candidate == 0 and len(raw) // candidate >= count:
                    stride = candidate
                    break
        texcoord_stride = stride
        if stride in (28, 20, 8, 4, 16, 12):
            names = ["uv0", "uv1", "uv2", "uv3", "color"]
            formats: list[Any] = []
            offsets: list[int] = []
            if stride == 20:
                # HSR's common 20-byte stream is packed RGBA colour, then two
                # fp32 UV pairs: [u8x4][float2 UV0][float2 UV1].  It is NOT
                # half-precision (that assumption gives values like 53248).
                names = ["color", "uv0", "uv1"]
                formats = [("u1", (4,)), ("<f4", (2,)), ("<f4", (2,))]
                offsets = [0, 4, 12]
            elif stride == 28:
                # Packed RGBA colour, then three fp32 UV pairs.  The first
                # two pairs are UV0/UV1; a third auxiliary pair follows at
                # +20 and is not part of the unified two-UV record.
                names = ["color", "uv0", "uv1"]
                formats = [("u1", (4,)), ("<f4", (2,)), ("<f4", (2,))]
                offsets = [0, 4, 12]
            elif stride == 16:
                formats = [("<f2", (2,)), ("<f2", (2,)), ("<f2", (2,)), ("<f2", (2,))]
                offsets = [0, 4, 8, 12]  # color is absent; not selected
                names = ["uv0", "uv1", "uv2", "uv3"]
            elif stride == 12:
                # Two encodings are handled:
                #   A: half2 UV0 + half2 UV1 + packed RGBA colour
                #   B: packed RGBA colour + half2 UV0 + half2 UV1
                # Pick the layout whose half-float fields look like real UVs
                # across a sample instead of assuming one fixed ordering.
                sample_records = min(len(raw) // 12, 4096)
                sample = np.frombuffer(raw[: sample_records * 12], dtype=np.uint8).reshape(-1, 12)
                half_values = np.frombuffer(np.ascontiguousarray(sample), dtype="<f2").reshape(-1, 6)
                finite = np.isfinite(half_values)
                in_range = finite & (np.abs(half_values) < 4.0)
                if sample_records:
                    # A uses half indices 0..3; B uses indices 2..5.
                    score_a = float(in_range[:, :4].mean())
                    score_b = float(in_range[:, 2:6].mean())
                else:
                    score_a, score_b = 0.0, 0.0
                if score_b > score_a:
                    names = ["color", "uv0", "uv1"]
                    formats = [("u1", (4,)), ("<f2", (2,)), ("<f2", (2,))]
                    offsets = [0, 4, 8]
                else:
                    names = ["uv0", "uv1", "color"]
                    formats = [("<f2", (2,)), ("<f2", (2,)), ("u1", (4,))]
                    offsets = [0, 4, 8]
            elif stride == 8:
                # Two encodings occur in the test corpus:
                #   (a) half2 UV0 + half2 UV1 (object dumps, blue-ish unused UV1)
                #   (b) packed RGBA colour + half2 UV0
                # Distinguish from the data, not from the filename.
                first_pair = np.frombuffer(raw[: (len(raw) // 8) * 8], dtype="<f2").reshape(-1, 4)[: min(4096, len(raw) // 8), 0:2]
                finite = np.isfinite(first_pair)
                usable = finite.all(axis=1) & (np.abs(first_pair) < 4).all(axis=1)
                likely_uv = float(usable.mean()) if usable.size else 0.0
                uv_std = float(first_pair[usable].std()) if usable.any() else 0.0
                median_abs = float(np.median(np.abs(first_pair[usable]))) if usable.any() else 0.0
                # A colour+UV record begins with a packed RGBA value, whose
                # first two half-float reinterpretations sit around zero for
                # almost every vertex. Real UV pairs have a broad spread.
                is_color_uv = likely_uv < 0.5 or uv_std < 0.01 or median_abs < 0.02
                if is_color_uv:
                    names = ["color", "uv0"]
                    formats = [("u1", (4,)), ("<f2", (2,))]
                    offsets = [0, 4]
                else:
                    names = ["uv0", "uv1"]
                    formats = [("<f2", (2,)), ("<f2", (2,))]
                    offsets = [0, 4]
            elif stride == 4:
                names = ["uv0"]
                formats = [("<f2", (2,))]
                offsets = [0]
            uv_dtype = np.dtype({"names": names, "formats": formats, "offsets": offsets, "itemsize": stride})
            record_count = len(raw) // stride
            uv_records = np.frombuffer(raw[: record_count * stride], dtype=uv_dtype, count=record_count)
            usable = indices < record_count
            safe_indices = np.where(usable, indices, 0)
            for name in ("uv0", "uv1"):
                if name in names:
                    values = uv_records[name].astype(np.float32)[safe_indices]
                    values[~usable] = 0
                    vertices[name] = values
            if "color" in names:
                colors = uv_records["color"].astype(np.float32) / 255.0
                selected_colors = colors[safe_indices]
                selected_colors[~usable] = 1.0
                vertices["color"] = selected_colors
        layout += f"-tex{stride}"
    else:
        layout += "-noTexcoord"

    if blend is not None:
        raw = runtime.read_buffer(blend)
        stride = blend.stride
        if stride <= 0 or len(raw) % stride or len(raw) // stride < count:
            for candidate in (32, 8, 4, 16):
                if len(raw) % candidate == 0 and len(raw) // candidate >= count:
                    stride = candidate
                    break
        record_count = len(raw) // stride if stride > 0 else 0
        if record_count >= count:
            if stride == 32:
                blend_dtype = np.dtype([("weights", "<f4", (4,)), ("bones", "<u4", (4,))])
                records_blend = np.frombuffer(raw[: count * 32], dtype=blend_dtype, count=count)
                selected_blend = records_blend[indices]
                vertices["weights"] = selected_blend["weights"]
                vertices["bones"] = selected_blend["bones"]
            elif stride in (8, 16):
                if stride == 8:
                    blend_dtype = np.dtype([("bones", "u1", (4,)), ("weights", "u1", (4,))])
                else:
                    blend_dtype = np.dtype([("weights", "<f4", (4,)), ("bones", "u1", (4,))])
                # 16-byte variants vary widely; keep only the common packed
                # 8-byte index/weight layout. 16-byte raw data is left zero.
                if stride == 8:
                    records_blend = np.frombuffer(raw[: count * 8], dtype=blend_dtype, count=count)
                    selected_blend = records_blend[indices]
                    vertices["bones"] = selected_blend["bones"].astype(np.uint32)
                    vertices["weights"] = selected_blend["weights"].astype(np.float32) / 255.0
            elif stride == 4:
                values = np.frombuffer(raw[: count * 4], dtype="<u4", count=count)[indices]
                vertices["bones"][:, 0] = values
                vertices["weights"][:, 0] = 1.0
        layout += f"-blend{stride}"
    return vertices, layout, texcoord_stride


def _fix_attributes(vertices: np.ndarray, triangles: np.ndarray, warnings: list[str]) -> None:
    """Normalize normals/tangents and fill missing frames from triangle geometry."""
    normals = vertices["normal"].astype(np.float64)
    lengths = np.linalg.norm(normals, axis=1)
    bad = (~np.isfinite(lengths)) | (lengths < 1e-6)
    good = ~bad
    normals[good] /= lengths[good, None]
    normals[~good] = 0.0

    # Recomputing area-weighted normals is expensive for multi-million-vertex
    # legacy merged streams. Only do it when a non-trivial part of the file
    # actually lacks normals; otherwise the authored normals stay untouched
    # and a few invalid rows receive a deterministic fallback.
    if triangles.size and (bad.mean() > 0.002 or not np.isfinite(normals).all()):
        tri = triangles.reshape(-1, 3)
        pos = vertices["position"].astype(np.float64)
        face = np.cross(pos[tri[:, 1]] - pos[tri[:, 0]], pos[tri[:, 2]] - pos[tri[:, 0]])
        # Guard against bad geometry producing non-finite normals.
        valid_face = np.all(np.isfinite(face), axis=1)
        tri = tri[valid_face]
        face = face[valid_face]
        accumulate = np.zeros_like(normals)
        for corner in range(3):
            np.add.at(accumulate, tri[:, corner], face)
        acc_len = np.linalg.norm(accumulate, axis=1)
        need = bad & (acc_len > 1e-12)
        normals[need] = accumulate[need] / acc_len[need, None]
        still_bad = ~np.isfinite(normals).all(axis=1) | (np.linalg.norm(normals, axis=1) < 1e-6)
        normals[still_bad] = np.array([0.0, 1.0, 0.0])
    else:
        normals[bad] = np.array([0.0, 1.0, 0.0])
    vertices["normal"] = normals.astype(np.float32)

    # Tangents are optional for the HSR textured look, but exporters and
    # Blender benefit from a valid orthonormal frame.
    with np.errstate(invalid="ignore", over="ignore"):
        tangents = vertices["tangent"].astype(np.float64)
    tangents = np.nan_to_num(tangents, nan=0.0, posinf=0.0, neginf=0.0, copy=False)
    tangents[np.abs(tangents) > 1e4] = 0.0
    tangent_xyz = tangents[:, :3]
    n = normals
    dot_nt = np.einsum("ij,ij->i", tangent_xyz, n)
    tangent_xyz = tangent_xyz - n * dot_nt[:, None]
    tangent_len = np.linalg.norm(tangent_xyz, axis=1)
    invalid_tangent = (~np.isfinite(tangent_len)) | (tangent_len < 1e-5)
    # If a MOD writes the normal into the tangent slot (common in object
    # dumps), treat it as missing rather than accepting a zero bitangent.
    nearly_parallel = np.abs(np.einsum("ij,ij->i", tangents[:, :3], n)) > 0.99 * np.maximum(np.linalg.norm(tangents[:, :3], axis=1), 1e-8)
    invalid_tangent |= nearly_parallel
    good_t = ~invalid_tangent
    tangent_xyz[good_t] /= tangent_len[good_t, None]
    if invalid_tangent.any():
        # Axis least aligned with the normal; deterministic and branch-light.
        axis = np.zeros_like(n)
        abs_n = np.abs(n)
        least = np.argmin(abs_n[invalid_tangent], axis=1)
        axis[invalid_tangent, least] = 1.0
        fallback = np.cross(axis, n)
        fallback_len = np.linalg.norm(fallback, axis=1)
        tangent_xyz[invalid_tangent] = fallback[invalid_tangent] / np.maximum(fallback_len[invalid_tangent, None], 1e-12)
    sign = np.where(np.isfinite(tangents[:, 3]) & (np.abs(tangents[:, 3]) > 1e-8), tangents[:, 3], 1.0)
    vertices["tangent"][:, :3] = tangent_xyz.astype(np.float32)
    vertices["tangent"][:, 3] = np.where(sign < 0, -1.0, 1.0).astype(np.float32)
    # Clamp UVs that are NaN/Inf; leaving them in a GPU buffer yields black or
    # driver-dependent garbage.
    for attribute in ("uv0", "uv1", "color", "weights"):
        array = vertices[attribute]
        array[~np.isfinite(array)] = 0.0


def decode_mesh_group(project: IniProject, runtime: Runtime, draft: _GroupDraft) -> MeshGroup:
    """Decode one planned group into compact unified vertices and remapped indices."""
    warnings: list[str] = []
    position = draft.position
    position_data = runtime.read_buffer(position)
    per_draw_indices: list[np.ndarray] = []
    max_index = -1
    for draw in draft.draws:
        values = _read_indices(runtime, draw)
        values = values[values >= 0]
        per_draw_indices.append(values)
        if values.size:
            max_index = max(max_index, int(values.max()))
    if max_index < 0:
        raise ValueError("所有 drawindexed 都为空")

    from_merged = False
    declared = position.stride
    if declared == 32 or declared == 36:
        candidates = _candidate_strides(len(position_data), max_index, declared)
        if not candidates:
            raise ValueError(f"位置缓冲 {position.filename} 的 stride 与文件大小/索引不一致")
        actual_stride, position_count = candidates[0]
        if actual_stride != declared:
            warnings.append(f"INI stride={declared} 与数据不一致，按 {actual_stride} 解析（{position.filename}）")
        from_merged = actual_stride in (32, 36)
    elif declared in (40, 56):
        actual_stride = declared
        position_count = len(position_data) // declared
    elif declared in (0, 12, 20, 24, 28, 48):
        candidates = _candidate_strides(len(position_data), max_index, declared)
        if not candidates:
            raise ValueError(f"无法推断位置缓冲 {position.filename} (declared stride={declared})")
        actual_stride, position_count = candidates[0]
        # Old merged layout and modern split layout are the two supported
        # decoders. A 40-byte stream without split texcoord is still modern.
        from_merged = actual_stride in (32, 36)
        if declared == 24 and actual_stride == 36:
            warnings.append(f"INI stride=24 与文件大小不一致，按 36 解析（{position.filename}）")
    else:
        candidates = _candidate_strides(len(position_data), max_index, declared)
        if not candidates:
            raise ValueError(f"无法解析位置缓冲 {position.filename} (declared stride={declared})")
        actual_stride, position_count = candidates[0]
        from_merged = actual_stride in (32, 36)
    if position_count <= max_index:
        raise ValueError(
            f"{position.filename}: 索引最大值 {max_index} 超过解析出的顶点数 {position_count}"
        )

    valid_per_draw: list[np.ndarray] = []
    dropped_triangles = 0
    for values in per_draw_indices:
        aligned = values[: values.size // 3 * 3]
        if aligned.size == 0:
            valid_per_draw.append(aligned)
            continue
        tri = aligned.reshape(-1, 3)
        valid_tri = np.all((tri >= 0) & (tri < position_count), axis=1)
        dropped = int((~valid_tri).sum())
        dropped_triangles += dropped
        valid_per_draw.append(tri[valid_tri].reshape(-1))
    if dropped_triangles:
        warnings.append(f"丢弃了 {dropped_triangles} 个越界三角形")
    all_effective = np.concatenate(valid_per_draw) if valid_per_draw else np.empty(0, dtype=np.int64)
    if all_effective.size == 0:
        raise ValueError("校正越界索引后没有三角形")
    unique_indices, inverse = np.unique(all_effective, return_inverse=True)
    remapped = inverse.astype(np.uint32)

    if from_merged:
        vertices, layout = _decode_merged_vertices(position_data, actual_stride, unique_indices, position_count)
        texcoord_stride = 0
    else:
        vertices, layout, texcoord_stride = _decode_split_vertices(
            runtime,
            position,
            position_data,
            draft.texcoord,
            draft.blend,
            unique_indices,
            position_count,
            position_stride=actual_stride,
        )
    if not from_merged and draft.texcoord is None:
        warnings.append("MOD 没有提供 Texcoord 顶点流；预览只能把纹理采样在 UV=(0,0)，无法还原原贴图映射。")
    if layout == "legacy-merged36-alt":
        warnings.append("该 36 字节流在 MOD 中没有 UV 字段；贴图映射依赖未随 MOD 提供的原始游戏顶点流。")
    _fix_attributes(vertices, remapped, warnings)

    submeshes: list[Submesh] = []
    cursor = 0
    for index, draw in enumerate(draft.draws):
        values = valid_per_draw[index] if index < len(valid_per_draw) else np.empty(0, dtype=np.int64)
        count = int(values.size)
        if count == 0:
            continue
        submeshes.append(
            Submesh(
                name=f"{draw.section_name}@{draw.line_no}",
                first_index=cursor,
                index_count=count,
                section_name=draw.section_name,
                source_start_index=draw.start_index,
                source_index_count=draw.index_count,
                base_vertex=draw.base_vertex,
            )
        )
        cursor += count

    bounds_min = vertices["position"].min(axis=0) if vertices.size else np.zeros(3, dtype=np.float32)
    bounds_max = vertices["position"].max(axis=0) if vertices.size else np.zeros(3, dtype=np.float32)
    return MeshGroup(
        id=draft.id,
        name=draft.name,
        ib_resource=draft.ib.name,
        ib_filename=draft.ib.filename,
        position_resource=draft.position.name,
        position_filename=draft.position.filename,
        texcoord_resource=draft.texcoord.name if draft.texcoord else None,
        blend_resource=draft.blend.name if draft.blend else None,
        material=draft.material,
        draws=list(draft.draws),
        vertices=vertices,
        indices=remapped,
        submeshes=submeshes,
        vertex_count=int(vertices.size),
        triangle_count=int(remapped.size // 3),
        bounds_min=bounds_min.astype(np.float32),
        bounds_max=bounds_max.astype(np.float32),
        layout=layout,
        position_stride=actual_stride,
        texcoord_stride=texcoord_stride,
        warnings=warnings,
        estimated_vertices=int(vertices.size),
        estimated_triangles=int(remapped.size // 3),
    )


def build_scene(
    project: IniProject,
    runtime: Runtime,
    snapshot: FrameSnapshot,
    *,
    decode: bool = True,
    only_group_ids: set[str] | None = None,
) -> Scene:
    drafts, warnings, unmatched, meta_groups = plan_scene(project, runtime, snapshot)
    result_groups: list[MeshGroup] = []
    for draft, meta in zip(drafts, meta_groups):
        if not decode:
            result_groups.append(meta)
            continue
        if only_group_ids is not None and draft.id not in only_group_ids:
            result_groups.append(meta)
            continue
        try:
            group = decode_mesh_group(project, runtime, draft)
            result_groups.append(group)
        except Exception as error:
            meta.warnings.append(str(error))
            result_groups.append(meta)
    return Scene(
        ini_path=str(project.ini_path),
        groups=result_groups,
        warnings=warnings,
        variables=dict(snapshot.variables),
        draw_type=snapshot.draw_type,
        time=snapshot.time,
        raw_draw_count=len(snapshot.draws),
        unmatched_draws=unmatched,
    )


def gpu_vertex_bytes(vertices: np.ndarray) -> bytes:
    """Pack the render subset of unified vertices into 72-byte GPU records."""
    if vertices.size == 0:
        return b""
    gpu_dtype = np.dtype(
        [
            ("position", "<f4", (3,)),
            ("normal", "<f4", (3,)),
            ("tangent", "<f4", (4,)),
            ("uv0", "<f4", (2,)),
            ("uv1", "<f4", (2,)),
            ("color", "<f4", (4,)),
        ]
    )
    assert gpu_dtype.itemsize == RENDER_STRIDE
    return np.ascontiguousarray(vertices[gpu_dtype.names]).tobytes()
