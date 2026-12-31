"""wgpu scene renderer, camera, GPU groups and texture upload."""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np

import wgpu

from .geometry import MeshGroup, RENDER_STRIDE, Scene
from .ini_parser import IniProject, ResourceDef
from .shaders import SCENE_WGSL
from .textures import texture_preview_png


MATERIAL_MODES = {"hsr": 0, "diffuse": 1, "lightmult": 2, "clay": 3}
MATERIAL_MODE_LABELS = {
    "hsr": "HSR 通道材质（推荐）",
    "diffuse": "仅 Diffuse（无光照）",
    "lightmult": "LightMap RGB 直乘（诊断）",
    "clay": "素模（检查几何/法线）",
}


@dataclass
class RenderSettings:
    material_mode: str = "hsr"
    light_strength: float = 1.0
    ambient: float = 0.10
    emission: float = 0.18
    light_azimuth: float = 35.0
    light_elevation: float = 42.0

    def mode_index(self) -> int:
        return MATERIAL_MODES.get(self.material_mode, 0)

    def update(self, values: dict[str, Any]) -> None:
        for key in ("material_mode", "light_strength", "ambient", "emission", "light_azimuth", "light_elevation"):
            if key not in values:
                continue
            value = values[key]
            if key == "material_mode":
                if value in MATERIAL_MODES:
                    self.material_mode = value
            else:
                try:
                    setattr(self, key, float(value))
                except (TypeError, ValueError):
                    pass
        self.light_strength = max(0.0, min(3.0, self.light_strength))
        self.ambient = max(0.0, min(1.0, self.ambient))
        self.emission = max(0.0, min(2.0, self.emission))
        self.light_elevation = max(-89.0, min(89.0, self.light_elevation))

    def as_dict(self) -> dict[str, Any]:
        return {
            "material_mode": self.material_mode,
            "light_strength": self.light_strength,
            "ambient": self.ambient,
            "emission": self.emission,
            "light_azimuth": self.light_azimuth,
            "light_elevation": self.light_elevation,
        }


@dataclass
class CameraState:
    yaw: float = 0.58
    pitch: float = 0.13
    distance: float = 2.65
    target: np.ndarray = field(default_factory=lambda: np.zeros(3, dtype=np.float64))

    def reset(self) -> None:
        self.yaw = 0.58
        self.pitch = 0.13
        self.distance = 2.65
        self.target = np.zeros(3, dtype=np.float64)

    def eye(self) -> np.ndarray:
        cos_pitch = math.cos(self.pitch)
        return self.target + self.distance * np.array(
            [cos_pitch * math.sin(self.yaw), math.sin(self.pitch), cos_pitch * math.cos(self.yaw)],
            dtype=np.float64,
        )

    def orbit(self, dx: float, dy: float) -> None:
        self.yaw -= dx * 0.006
        self.pitch = max(-1.48, min(1.48, self.pitch + dy * 0.005))

    def pan(self, dx: float, dy: float, viewport_height: int) -> None:
        eye = self.eye()
        forward = self.target - eye
        forward /= max(np.linalg.norm(forward), 1e-9)
        right = np.cross(forward, np.array([0.0, 1.0, 0.0]))
        right_len = np.linalg.norm(right)
        if right_len < 1e-6:
            right = np.array([1.0, 0.0, 0.0])
        else:
            right /= right_len
        up = np.cross(right, forward)
        up /= max(np.linalg.norm(up), 1e-9)
        scale = self.distance * 1.15 / max(viewport_height, 1)
        self.target += (-dx * right + dy * up) * scale

    def zoom(self, wheel_delta: float) -> None:
        self.distance = max(0.06, min(60.0, self.distance * math.exp(-wheel_delta * 0.12)))

    def matrices(self, aspect: float) -> tuple[np.ndarray, np.ndarray]:
        eye = self.eye()
        target = self.target
        up_world = np.array([0.0, 1.0, 0.0], dtype=np.float64)
        forward = target - eye
        forward /= max(np.linalg.norm(forward), 1e-9)
        right = np.cross(forward, up_world)
        if np.linalg.norm(right) < 1e-6:
            right = np.array([1.0, 0.0, 0.0], dtype=np.float64)
        else:
            right /= np.linalg.norm(right)
        up = np.cross(right, forward)
        up /= max(np.linalg.norm(up), 1e-9)
        view_row = np.array(
            [
                [right[0], right[1], right[2], -float(np.dot(right, eye))],
                [up[0], up[1], up[2], -float(np.dot(up, eye))],
                [-forward[0], -forward[1], -forward[2], float(np.dot(forward, eye))],
                [0.0, 0.0, 0.0, 1.0],
            ],
            dtype=np.float64,
        )
        near = 0.01
        far = 100.0
        f = 1.0 / math.tan(math.radians(42.0) * 0.5)
        persp_row = np.array(
            [
                [f / max(aspect, 1e-6), 0.0, 0.0, 0.0],
                [0.0, f, 0.0, 0.0],
                [0.0, 0.0, far / (near - far), far * near / (near - far)],
                [0.0, 0.0, -1.0, 0.0],
            ],
            dtype=np.float64,
        )
        view_proj = persp_row @ view_row
        return view_proj, eye


def _create_white_view(device, srgb: bool):
    texture = device.create_texture(
        label="migotolab-white",
        size=(1, 1, 1),
        format="rgba8unorm-srgb" if srgb else "rgba8unorm",
        usage=wgpu.TextureUsage.TEXTURE_BINDING | wgpu.TextureUsage.COPY_DST,
    )
    device.queue.write_texture(
        {"texture": texture, "mip_level": 0, "origin": (0, 0, 0)},
        bytes([255, 255, 255, 255]),
        {"offset": 0, "bytes_per_row": 4, "rows_per_image": 1},
        (1, 1, 1),
    )
    return texture, texture.create_view()


class TextureManager:
    def __init__(self, device, max_size: int = 1024):
        self.device = device
        self.queue = device.queue
        self.max_size = max_size
        self.project: IniProject | None = None
        self.cache: dict[tuple[str, bool], tuple[Any, Any]] = {}
        self.white_srgb = _create_white_view(device, True)
        self.white_linear = _create_white_view(device, False)
        self.errors: dict[str, str] = {}

    def set_project(self, project: IniProject) -> None:
        self.project = project
        self.clear()

    def clear(self) -> None:
        for texture, _view in self.cache.values():
            try:
                texture.destroy()
            except Exception:
                pass
        self.cache.clear()
        self.errors.clear()

    def view(self, resource: ResourceDef | None, *, srgb: bool) -> Any:
        if resource is None:
            return (self.white_srgb if srgb else self.white_linear)[1]
        return self.entry(resource, srgb=srgb)[1]

    def entry(self, resource: ResourceDef, *, srgb: bool):
        key = (resource.key, bool(srgb))
        if key in self.cache:
            return self.cache[key]
        if self.project is None:
            return self.white_srgb if srgb else self.white_linear
        try:
            png = texture_preview_png(self.project, resource, max_size=self.max_size)
            if png is None:
                raise FileNotFoundError(resource.filename)
            from PIL import Image

            with Image.open(png) as image:
                rgba = np.asarray(image.convert("RGBA"), dtype=np.uint8)
            height, width = rgba.shape[:2]
            if width <= 0 or height <= 0:
                raise ValueError("贴图尺寸为 0")
            texture = self.device.create_texture(
                label="migotolab-" + resource.name,
                size=(width, height, 1),
                format="rgba8unorm-srgb" if srgb else "rgba8unorm",
                usage=wgpu.TextureUsage.TEXTURE_BINDING | wgpu.TextureUsage.COPY_DST,
            )
            self.queue.write_texture(
                {"texture": texture, "mip_level": 0, "origin": (0, 0, 0)},
                np.ascontiguousarray(rgba).tobytes(),
                {"offset": 0, "bytes_per_row": width * 4, "rows_per_image": height},
                (width, height, 1),
            )
            entry = (texture, texture.create_view())
            self.cache[key] = entry
            return entry
        except Exception as error:
            self.errors[resource.filename] = str(error)
            fallback = self.white_srgb if srgb else self.white_linear
            self.cache[key] = fallback
            return fallback


@dataclass
class GpuGroup:
    group_id: str
    name: str
    vertex_buffer: Any
    index_buffer: Any
    index_count: int
    vertex_count: int
    bind_group: Any
    material_signature: tuple
    warnings: list[str] = field(default_factory=list)


class SceneRenderer:
    """Owns the wgpu pipeline and GPU groups; window/IPC lives in preview.py."""

    def __init__(self, device, target_format: str, sample_count: int = 4):
        self.device = device
        self.queue = device.queue
        self.target_format = target_format
        self.sample_count = sample_count
        self.texmgr = TextureManager(device)
        self.globals_layout, self.material_layout = self._create_layouts()
        self.vertex_layout = self._vertex_layout()
        self.pipeline = self._create_pipeline(SCENE_WGSL)
        self.globals_buffer = device.create_buffer(
            label="migotolab-globals",
            size=128,
            usage=wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
        )
        self.globals_bind_group = device.create_bind_group(
            layout=self.globals_layout,
            entries=[{"binding": 0, "resource": {"buffer": self.globals_buffer, "offset": 0, "size": 128}}],
        )
        self.sampler = device.create_sampler(
            mag_filter="linear",
            min_filter="linear",
            mipmap_filter="nearest",
            address_mode_u="clamp-to-edge",
            address_mode_v="clamp-to-edge",
            address_mode_w="clamp-to-edge",
        )
        self.groups: list[GpuGroup] = []
        self.visible_ids: set[str] | None = None
        self.settings = RenderSettings()
        self.camera = CameraState()
        self.scene: Scene | None = None
        self.center = np.zeros(3, dtype=np.float32)
        self.scale = 1.0
        self.last_scene_errors: list[str] = []
        self._depth_texture = None
        self._depth_view = None
        self._msaa_texture = None
        self._msaa_view = None
        self._target_size = (0, 0)
        self._target_format = None
        self.last_render_ms = 0.0

    def _create_layouts(self):
        globals_layout = self.device.create_bind_group_layout(
            label="migotolab-globals-layout",
            entries=[
                {
                    "binding": 0,
                    "visibility": wgpu.ShaderStage.VERTEX | wgpu.ShaderStage.FRAGMENT,
                    "buffer": {"type": "uniform"},
                }
            ],
        )
        material_layout = self.device.create_bind_group_layout(
            label="migotolab-material-layout",
            entries=[
                {"binding": 0, "visibility": wgpu.ShaderStage.FRAGMENT, "buffer": {"type": "uniform"}},
                {"binding": 1, "visibility": wgpu.ShaderStage.FRAGMENT, "sampler": {"type": "filtering"}},
                {"binding": 2, "visibility": wgpu.ShaderStage.FRAGMENT, "texture": {"sample_type": "float", "view_dimension": "2d"}},
                {"binding": 3, "visibility": wgpu.ShaderStage.FRAGMENT, "texture": {"sample_type": "float", "view_dimension": "2d"}},
                {"binding": 4, "visibility": wgpu.ShaderStage.FRAGMENT, "texture": {"sample_type": "float", "view_dimension": "2d"}},
            ],
        )
        return globals_layout, material_layout

    @staticmethod
    def _vertex_layout():
        return {
            "array_stride": RENDER_STRIDE,
            "step_mode": "vertex",
            "attributes": [
                {"shader_location": 0, "offset": 0, "format": "float32x3"},
                {"shader_location": 1, "offset": 12, "format": "float32x3"},
                {"shader_location": 2, "offset": 24, "format": "float32x4"},
                {"shader_location": 3, "offset": 40, "format": "float32x2"},
                {"shader_location": 4, "offset": 48, "format": "float32x2"},
                {"shader_location": 5, "offset": 56, "format": "float32x4"},
            ],
        }

    def _create_pipeline(self, wgsl: str):
        module = self.device.create_shader_module(label="migotolab-scene-shader", code=wgsl)
        layout = self.device.create_pipeline_layout(
            label="migotolab-scene-pipeline-layout",
            bind_group_layouts=[self.globals_layout, self.material_layout],
        )
        return self.device.create_render_pipeline(
            label="migotolab-scene-pipeline",
            layout=layout,
            vertex={
                "module": module,
                "entry_point": "vs_main",
                "buffers": [self.vertex_layout],
            },
            primitive={
                "topology": "triangle-list",
                "cull_mode": "none",
                "front_face": "ccw",
            },
            depth_stencil={
                "format": "depth24plus",
                "depth_write_enabled": True,
                "depth_compare": "less",
            },
            multisample={"count": self.sample_count},
            fragment={
                "module": module,
                "entry_point": "fs_main",
                "targets": [{"format": self.target_format}],
            },
        )

    # ---------------------------------------------------------------- scene
    def _destroy_groups(self) -> None:
        for group in self.groups:
            try:
                group.vertex_buffer.destroy()
                group.index_buffer.destroy()
            except Exception:
                pass
        self.groups.clear()

    def set_scene(self, scene: Scene, visible_ids: set[str] | None = None) -> None:
        self.scene = scene
        if visible_ids is not None:
            self.visible_ids = set(visible_ids)
        self.last_scene_errors = []
        # Project is set separately via set_project(); keep texture cache across
        # variable-only scene rebuilds because resources rarely change.
        decoded = [group for group in scene.groups if group.vertices is not None and group.indices is not None and group.vertex_count > 0]
        for group in scene.groups:
            for warning in group.warnings:
                self.last_scene_errors.append(f"{group.name}: {warning}")
        if not decoded:
            self._destroy_groups()
            return
        mins = np.min([group.bounds_min for group in decoded], axis=0)
        maxs = np.max([group.bounds_max for group in decoded], axis=0)
        center = (mins + maxs) * 0.5
        radius = max(float(np.linalg.norm(maxs - mins) * 0.5), 1e-4)
        self.center = center.astype(np.float32)
        self.scale = 1.0 / radius
        self._destroy_groups()

        for group in decoded:
            try:
                self.groups.append(self._upload_group(group))
            except Exception as error:
                self.last_scene_errors.append(f"{group.name}: GPU 上传失败: {error}")
        if self.visible_ids is not None:
            known = {group.group_id for group in self.groups}
            # ``None`` means all visible; an explicit empty set means hide all
            # (the UI uses this while it is rebuilding its checkbox list).
            requested = set(self.visible_ids)
            selected = requested & known
            if requested and not selected and known:
                # Frame-swapped legacy MODs rename their per-frame IB resources
                # (Foo.0 -> Foo.1), so every previously selected group id may
                # vanish at once.  Falling back to "show current groups" avoids
                # a permanently blank scene until the UI remaps its checkboxes
                # and sends the new visibility set.  A deliberate "hide all"
                # (empty requested set) is still preserved.
                self.visible_ids = None
            else:
                self.visible_ids = selected

    def _material_flags(self, group: MeshGroup) -> list[float]:
        has_diffuse = group.material.get("diffuse") is not None
        has_light = group.material.get("light") is not None
        has_normal = group.material.get("normal") is not None
        uv1 = group.vertices["uv1"]
        has_uv1 = bool(uv1.size and float(np.max(np.abs(uv1))) > 1e-6 and float(np.var(uv1)) > 1e-8)
        return [1.0 if has_diffuse else 0.0, 1.0 if has_light else 0.0, 1.0 if has_normal else 0.0, 1.0 if has_uv1 else 0.0]

    def _upload_group(self, group: MeshGroup) -> GpuGroup:
        assert group.vertices is not None and group.indices is not None
        vertices = group.vertices
        count = int(vertices.size)
        positions = (vertices["position"].astype(np.float32) - self.center) * self.scale
        normals = vertices["normal"].astype(np.float32)
        tangents = vertices["tangent"].astype(np.float32)
        uv0 = vertices["uv0"].astype(np.float32)
        uv1 = vertices["uv1"].astype(np.float32)
        colors = vertices["color"].astype(np.float32)
        gpu = np.empty((count, 18), dtype=np.float32)
        gpu[:, 0:3] = positions
        gpu[:, 3:6] = normals
        gpu[:, 6:10] = tangents
        gpu[:, 10:12] = uv0
        gpu[:, 12:14] = uv1
        gpu[:, 14:18] = colors
        vertex_buffer = self.device.create_buffer(
            label="migotolab-vb-" + group.id,
            size=int(gpu.nbytes),
            usage=wgpu.BufferUsage.VERTEX | wgpu.BufferUsage.COPY_DST,
        )
        self.queue.write_buffer(vertex_buffer, 0, np.ascontiguousarray(gpu).tobytes())
        index_data = group.indices.astype("<u4", copy=False)
        index_buffer = self.device.create_buffer(
            label="migotolab-ib-" + group.id,
            size=int(index_data.nbytes),
            usage=wgpu.BufferUsage.INDEX | wgpu.BufferUsage.COPY_DST,
        )
        self.queue.write_buffer(index_buffer, 0, np.ascontiguousarray(index_data).tobytes())

        flags = self._material_flags(group)
        params_buffer = self.device.create_buffer(
            label="migotolab-material-" + group.id,
            size=32,
            usage=wgpu.BufferUsage.UNIFORM | wgpu.BufferUsage.COPY_DST,
        )
        self.queue.write_buffer(params_buffer, 0, np.array(flags + [0.0, 0.0, 0.0, 0.0], dtype="<f4").tobytes())
        diffuse = group.material.get("diffuse")
        light = group.material.get("light")
        normal = group.material.get("normal")
        bind_group = self.device.create_bind_group(
            label="migotolab-material-bg-" + group.id,
            layout=self.material_layout,
            entries=[
                {"binding": 0, "resource": {"buffer": params_buffer, "offset": 0, "size": 32}},
                {"binding": 1, "resource": self.sampler},
                {"binding": 2, "resource": self.texmgr.view(diffuse, srgb=True)},
                {"binding": 3, "resource": self.texmgr.view(light, srgb=False)},
                {"binding": 4, "resource": self.texmgr.view(normal, srgb=False)},
            ],
        )
        return GpuGroup(
            group_id=group.id,
            name=group.name,
            vertex_buffer=vertex_buffer,
            index_buffer=index_buffer,
            index_count=int(group.indices.size),
            vertex_count=count,
            bind_group=bind_group,
            material_signature=group.material.signature(),
            warnings=list(group.warnings),
        )

    def set_project(self, project: IniProject) -> None:
        self.texmgr.set_project(project)

    def set_visibility(self, group_ids: list[str] | None) -> None:
        if group_ids is None:
            self.visible_ids = None
        else:
            self.visible_ids = set(group_ids)

    def visible_groups(self) -> list[GpuGroup]:
        if self.visible_ids is None:
            return self.groups
        return [group for group in self.groups if group.group_id in self.visible_ids]

    def group_metadata(self) -> list[dict[str, Any]]:
        if self.scene is None:
            return []
        result = []
        for group in self.scene.groups:
            info = group.as_dict()
            info["gpu_ready"] = any(item.group_id == group.id for item in self.groups)
            info["visible"] = self.visible_ids is None or group.id in self.visible_ids
            result.append(info)
        return result

    # --------------------------------------------------------------- render
    def _ensure_targets(self, width: int, height: int, target_format: str) -> None:
        if (
            self._target_size == (width, height)
            and self._target_format == target_format
            and self._msaa_view is not None
            and self._depth_view is not None
        ):
            return
        for item in (self._msaa_texture, self._depth_texture):
            if item is not None:
                try:
                    item.destroy()
                except Exception:
                    pass
        self._target_size = (width, height)
        self._target_format = target_format
        if self.sample_count > 1:
            self._msaa_texture = self.device.create_texture(
                label="migotolab-msaa-color",
                size=(width, height, 1),
                sample_count=self.sample_count,
                format=target_format,
                usage=wgpu.TextureUsage.RENDER_ATTACHMENT,
            )
            self._msaa_view = self._msaa_texture.create_view()
        else:
            self._msaa_texture = None
            self._msaa_view = None
        self._depth_texture = self.device.create_texture(
            label="migotolab-depth",
            size=(width, height, 1),
            sample_count=self.sample_count,
            format="depth24plus",
            usage=wgpu.TextureUsage.RENDER_ATTACHMENT,
        )
        self._depth_view = self._depth_texture.create_view()

    def _write_globals(self, width: int, height: int) -> None:
        view_proj, eye = self.camera.matrices(width / max(height, 1))
        azimuth = math.radians(self.settings.light_azimuth)
        elevation = math.radians(self.settings.light_elevation)
        light = np.array(
            [math.cos(elevation) * math.sin(azimuth), math.sin(elevation), math.cos(elevation) * math.cos(azimuth)],
            dtype=np.float64,
        )
        data = np.zeros(32, dtype="<f4")
        data[0:16] = view_proj.astype(np.float32).T.reshape(-1)
        data[16:19] = eye.astype(np.float32)
        data[19] = 1.0
        data[20:23] = light.astype(np.float32)
        data[23] = 0.0
        data[24] = float(self.settings.mode_index())
        data[25] = float(self.settings.light_strength)
        data[26] = float(self.settings.emission)
        data[27] = float(self.settings.ambient)
        self.queue.write_buffer(self.globals_buffer, 0, data.tobytes())

    def render_to_view(self, target_view, width: int, height: int) -> None:
        start = time.perf_counter()
        self._ensure_targets(width, height, self.target_format)
        self._write_globals(width, height)
        encoder = self.device.create_command_encoder(label="migotolab-render")
        if self.sample_count > 1:
            color_attachment = {
                "view": self._msaa_view,
                "resolve_target": target_view,
                "clear_value": (0.027, 0.032, 0.045, 1.0),
                "load_op": "clear",
                "store_op": "discard",
            }
        else:
            color_attachment = {
                "view": target_view,
                "clear_value": (0.027, 0.032, 0.045, 1.0),
                "load_op": "clear",
                "store_op": "store",
            }
        render_pass = encoder.begin_render_pass(
            label="migotolab-scene-pass",
            color_attachments=[color_attachment],
            depth_stencil_attachment={
                "view": self._depth_view,
                "depth_clear_value": 1.0,
                "depth_load_op": "clear",
                "depth_store_op": "discard",
            },
        )
        render_pass.set_pipeline(self.pipeline)
        render_pass.set_bind_group(0, self.globals_bind_group)
        for group in self.visible_groups():
            render_pass.set_bind_group(1, group.bind_group)
            render_pass.set_vertex_buffer(0, group.vertex_buffer)
            render_pass.set_index_buffer(group.index_buffer, "uint32")
            render_pass.draw_indexed(group.index_count, 1, 0, 0, 0)
        render_pass.end()
        self.queue.submit([encoder.finish()])
        self.last_render_ms = (time.perf_counter() - start) * 1000.0

    def render_offscreen(self, width: int = 640, height: int = 480):
        """Render into an owned RGBA sRGB texture (used by tests and snapshots)."""
        texture = self.device.create_texture(
            label="migotolab-offscreen",
            size=(width, height, 1),
            format="rgba8unorm-srgb",
            usage=wgpu.TextureUsage.RENDER_ATTACHMENT | wgpu.TextureUsage.COPY_SRC,
        )
        view = texture.create_view()
        old_format = self.target_format
        old_pipeline = self.pipeline
        old_sample_count = self.sample_count
        try:
            if old_format != "rgba8unorm-srgb":
                self.target_format = "rgba8unorm-srgb"
                self.pipeline = self._create_pipeline(SCENE_WGSL)
            self.render_to_view(view, width, height)
        finally:
            if old_format != self.target_format:
                self.target_format = old_format
                self.pipeline = old_pipeline
        rgba = self.device.queue.read_texture(
            {"texture": texture, "mip_level": 0, "origin": (0, 0, 0)},
            {"offset": 0, "bytes_per_row": width * 4, "rows_per_image": height},
            (width, height, 1),
        )
        return np.frombuffer(rgba, dtype=np.uint8).reshape(height, width, 4).copy()
