"""Offline execution engine for the parts of 3DMigoto that matter to MOD meshes.

The engine is a deliberately small virtual D3D11 state machine. It executes
the INI control flow (``if``/``elif``/``else``/``endif``, ``run``, variable
assignments and ``[Present]``), keeps a binding table for vertex/index/texture
resources, applies the live-variable sidecar and reports every draw call that
the INI asks for. It does not try to run game shaders or arbitrary HLSL.

Where 3DMigoto would only know a value from the running game (DRAW_TYPE or the
hash of a bound original texture) the offline engine uses the same conventions
as SRMI MOD templates: modern MODs take DRAW_TYPE=8 (StructuredBuffer/SRMI
path), old MODs take DRAW_TYPE=1, and texture-slot comparisons use the first
``filter_index`` declared by a texture override. Both choices are exposed on
the Runtime object for diagnostics and tests.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Iterable

from .expressions import evaluate_condition, evaluate_expression, normalize_variable_name
from .ini_parser import IniProject, RawCommand, ResourceDef, Section, split_assignment


_BINDING_KEY_RE = re.compile(
    r"^(?:ib|this|vb\d+|(?:vs|ps|gs|hs|ds|cs)-(?:t|u|cb|s)\d+|o\d+|resource\\[^=]+)$",
    re.IGNORECASE,
)
_DRAWINDEXED_RE = re.compile(r"(?im)^\s*(?:pre\s+|post\s+)?drawindexed\s*=")
_SRMI_POS = "resource\\srmi\\positionbuffer"
_SRMI_BLEND = "resource\\srmi\\blendbuffer"
_SRMI_VERTEX_COUNT = "$\\srmi\\vertex_count"


@dataclass
class BufferSlice:
    """A virtual buffer view produced by ``copy Source->Region(offset,size)``."""

    base: str
    offset: int = 0
    length: int | None = None


@dataclass
class DrawSnapshot:
    section_name: str
    line_no: int
    hash_value: str
    match_first_index: int | None
    index_count: int
    start_index: int
    base_vertex: int
    ib: ResourceDef
    position: ResourceDef | None = None
    texcoord: ResourceDef | None = None
    blend: ResourceDef | None = None
    textures: dict[str, ResourceDef] = field(default_factory=dict)
    position_mode: str = "vb0"
    explicit_draw: bool = True

    @property
    def owner(self) -> str:
        return self.section_name

    def as_dict(self) -> dict[str, Any]:
        def resource_info(resource: ResourceDef | None) -> dict[str, Any] | None:
            if resource is None:
                return None
            return {
                "name": resource.name,
                "filename": resource.filename,
                "stride": resource.stride,
                "type": resource.type,
            }

        return {
            "section": self.section_name,
            "line": self.line_no,
            "hash": self.hash_value,
            "match_first_index": self.match_first_index,
            "index_count": self.index_count,
            "start_index": self.start_index,
            "base_vertex": self.base_vertex,
            "ib": resource_info(self.ib),
            "position": resource_info(self.position),
            "texcoord": resource_info(self.texcoord),
            "blend": resource_info(self.blend),
            "position_mode": self.position_mode,
            "explicit_draw": self.explicit_draw,
            "textures": {slot: resource.filename for slot, resource in self.textures.items()},
        }


@dataclass
class HashTextureBinding:
    override_section: str
    hash_value: str
    resource: ResourceDef
    line_no: int

    @property
    def key(self) -> str:
        return self.override_section.lower()


@dataclass
class RuntimeWarning:
    category: str
    message: str
    section: str = ""
    line_no: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "message": self.message,
            "section": self.section,
            "line": self.line_no,
        }


@dataclass
class FrameSnapshot:
    time: float
    draw_type: int
    draws: list[DrawSnapshot]
    variables: dict[str, float | int]
    hash_textures: list[HashTextureBinding]
    warnings: list[RuntimeWarning]

    def as_dict(self) -> dict[str, Any]:
        return {
            "time": self.time,
            "draw_type": self.draw_type,
            "draws": [draw.as_dict() for draw in self.draws],
            "variables": dict(self.variables),
            "hash_textures": [
                {"section": item.override_section, "hash": item.hash_value, "filename": item.resource.filename}
                for item in self.hash_textures
            ],
            "warnings": [warning.as_dict() for warning in self.warnings],
        }


@dataclass
class _ExecStats:
    emitted: int = 0
    draw_command_seen: bool = False
    ib_written: bool = False
    this_written: bool = False
    vertex_written: set[str] = field(default_factory=set)


@dataclass
class _VertexProfile:
    """Vertex-stream bindings collected from setup overrides of one logical part."""

    stem: str
    source_section: str
    bindings: dict[str, Any] = field(default_factory=dict)
    mode: str | None = None


@dataclass
class _IfFrame:
    parent_active: bool
    matched: bool
    active: bool


class Runtime:
    """Deterministic INI execution state."""

    def __init__(self, project: IniProject, *, draw_type: int | None = None):
        self.project = project
        self.draw_type_override = draw_type
        self.draw_type = (draw_type if draw_type is not None else (8 if self._looks_modern() else 1))
        self.variables: dict[str, float | int] = {}
        self.buffer_views: dict[str, BufferSlice] = {}
        self._file_cache: dict[Path, bytes] = {}
        self._warnings: list[RuntimeWarning] = []
        self._warning_counts: Counter[tuple[str, str, str, int]] = Counter()
        self._hash_textures: list[HashTextureBinding] = []
        self.time = 0.0
        self.frame_number = 0
        self.filter_hints: dict[str, int] = {}
        self.texture_variant = 0
        self._key_sections: list[Section] = []
        self._state: dict[str, Any] = {}
        self._stats = _ExecStats()
        self._draws: list[DrawSnapshot] = []
        self._current_override: Section | None = None
        self._vertex_profiles: dict[str, _VertexProfile] = {}
        self.reset()

    def _looks_modern(self) -> bool:
        text = self.project.source_text.lower()
        return ("resource\\srmi\\positionbuffer" in text) or bool(re.search(r"draw_type\s*==\s*8\b", text))

    def reset(self) -> None:
        """Restore constants and virtual buffer views, e.g. after a file reload."""
        self.variables.clear()
        self.buffer_views.clear()
        self._file_cache.clear()
        self._hash_textures.clear()
        self.frame_number = 0
        self.time = 0.0
        self._warning_counts.clear()
        self._warnings.clear()
        if self.draw_type_override is None:
            self.draw_type = 8 if self._looks_modern() else 1
        else:
            self.draw_type = self.draw_type_override
        self._key_sections = [s for s in self.project.sections if s.name.lower().startswith("key")]
        self._build_filter_hints()
        for constant in self.project.constants:
            self.variables[constant.name] = evaluate_expression(
                constant.value_text, self.variables, self._base_builtins()
            )
        for resource in self.project.resource_list:
            if resource.is_buffer:
                self.buffer_views[resource.key] = BufferSlice(resource.key)

    def _build_filter_hints(self) -> None:
        self.filter_hints.clear()
        for section in self.project.texture_overrides():
            filter_index = self._parse_int(section.get("filter_index"))
            if filter_index is None:
                continue
            for slot in ("ps-t0", "ps-t1", "ps-t2", "ps-t3", "ps-t4", "ps-t5", "ps-t6", "ps-t7", "ps-t8", "ps-t9"):
                self.filter_hints.setdefault(slot, filter_index)

    @staticmethod
    def _parse_int(value: str | None) -> int | None:
        if value is None:
            return None
        try:
            return int(value.strip(), 0)
        except (ValueError, AttributeError):
            return None

    def _base_builtins(self, **extra: float | int) -> dict[str, float | int]:
        result: dict[str, float | int] = {
            "time": self.time,
            "draw_type": self.draw_type,
            "first_index": 0,
            "index_count": 0,
            "vertex_count": 0,
            "instance_count": 0,
            "draw_call_index": 0,
            "cpu_time": self.time,
        }
        # A no-match texture slot is zero. Declared filter indices are the
        # only offline-safe values for conditions like `if ps-t0 == 37`.
        for slot in ("ps", "vs", "cs"):
            for index in range(0, 16):
                result.setdefault(f"{slot}-t{index}", 0)
        for slot, filter_index in self.filter_hints.items():
            if self.texture_variant > 0:
                variants = sorted(set(self.filter_hints.values()))
                filter_index = variants[min(self.texture_variant, len(variants) - 1)]
            result[slot] = filter_index
        result.update({key.lower(): value for key, value in extra.items()})
        return result

    # ------------------------------------------------------------------ vars
    def set_variable(self, name: str, value: float | int | str) -> None:
        key = normalize_variable_name(name)
        if not key.startswith("$"):
            key = "$" + key
        if isinstance(value, str):
            text = value.strip()
            value = evaluate_expression(text, self.variables, self._base_builtins()) if text else 0
        self.variables[key] = value

    def set_variables(self, values: dict[str, float | int | str]) -> None:
        for name, value in values.items():
            self.set_variable(name, value)

    def apply_overrides(self, overrides: dict[str, str], *, only: Iterable[str] | None = None) -> list[str]:
        """Apply the live-variable sidecar. ``only`` limits to changed names."""
        only_set = {normalize_variable_name(name) for name in only} if only is not None else None
        changed: list[str] = []
        for name, text in overrides.items():
            if only_set is not None and name not in only_set:
                continue
            self.set_variable(name, text)
            changed.append(name)
        return changed

    # ------------------------------------------------------------- resource IO
    def _warn(self, category: str, message: str, section: str = "", line_no: int = 0) -> None:
        ident = (category, message, section, line_no)
        self._warning_counts[ident] += 1
        if self._warning_counts[ident] == 1:
            self._warnings.append(RuntimeWarning(category, message, section, line_no))

    def _read_disk(self, path: Path) -> bytes:
        if path not in self._file_cache:
            try:
                self._file_cache[path] = path.read_bytes()
            except OSError as error:
                self._warn("file", f"无法读取 {path}: {error}")
                self._file_cache[path] = b""
        return self._file_cache[path]

    def buffer_slice(self, resource: ResourceDef | str) -> BufferSlice:
        key = resource.key if isinstance(resource, ResourceDef) else str(resource).lower()
        return self.buffer_views.get(key, BufferSlice(key))

    def resolve_buffer_view(self, resource: ResourceDef | str) -> tuple[ResourceDef | None, BufferSlice]:
        key = resource.key if isinstance(resource, ResourceDef) else str(resource).lower()
        current = self.buffer_views.get(key, BufferSlice(key))
        seen: set[str] = set()
        while current.base != key and key not in seen:
            seen.add(key)
            key = current.base
            parent = self.buffer_views.get(key)
            if parent is None:
                break
            current = BufferSlice(parent.base, parent.offset + current.offset, current.length)
        return self.project.resources.get(current.base), current

    def read_buffer(self, resource: ResourceDef | str, offset: int = 0, length: int | None = None) -> bytes:
        """Read bytes from the current virtual view of a buffer resource."""
        base, view = self.resolve_buffer_view(resource)
        if base is None:
            return b""
        data = self._read_disk(self.project.resource_path(base))
        inner_offset = max(0, offset)
        start = view.offset + inner_offset
        if start >= len(data):
            return b""
        available = len(data) - start
        view_remaining = available if view.length is None else max(0, view.length - inner_offset)
        count = min(available, view_remaining)
        if length is not None:
            count = min(count, max(0, length))
        return data[start : start + count]

    def buffer_length(self, resource: ResourceDef | str) -> int:
        base, view = self.resolve_buffer_view(resource)
        if base is None:
            return 0
        size = len(self._read_disk(self.project.resource_path(base)))
        remaining = max(0, size - view.offset)
        return remaining if view.length is None else min(remaining, max(0, view.length))

    # ----------------------------------------------------------- expressions
    def _eval_value(self, text: str, builtins: dict[str, float | int] | None = None) -> float | int:
        text = text.strip()
        if not text:
            return 0
        try:
            return evaluate_expression(text, self.variables, builtins or self._base_builtins())
        except Exception:
            return 0

    def evaluate(
        self,
        text: str,
        builtins: dict[str, float | int] | None = None,
        state: dict[str, Any] | None = None,
    ) -> bool:
        """Evaluate a condition, including simple 3DMigoto property reads.

        Some templates gate callbacks with ``if vb0->Stride == 40``.  Property
        reads are rewritten to internal builtin names before parsing, and the
        current virtual state supplies the stride.  When the original game VB
        is not present in an offline MOD, the normal HSR 40-byte stream is
        assumed so that generic callbacks remain discoverable.
        """
        scope_builtins = dict(builtins or self._base_builtins())
        if state is not None:
            for index in range(0, 8):
                resource = state.get(f"vb{index}")
                if isinstance(resource, ResourceDef):
                    scope_builtins[f"prop_vb{index}__stride"] = float(resource.stride)
        scope_builtins.setdefault("prop_vb0__stride", 40.0)
        normalized = re.sub(
            r"\b([A-Za-z_][A-Za-z0-9_]*)\s*->\s*([A-Za-z_][A-Za-z0-9_]*)",
            lambda match: f"prop_{match.group(1).lower()}__{match.group(2).lower()}",
            text,
        )
        try:
            return evaluate_condition(normalized, self.variables, scope_builtins)
        except Exception:
            return False

    @staticmethod
    def _profile_stem(section_name: str) -> str:
        stem = re.sub(r"(?i)^textureoverride", "", section_name)
        role_suffix = re.compile(
            r"(?:vertexlimit(?:raise|draw)?|positions?|texcoords?|blend|draw|ib)$",
            re.IGNORECASE,
        )
        while True:
            updated = role_suffix.sub("", stem)
            if updated == stem:
                break
            stem = updated
        return (stem or section_name).lower()

    @staticmethod
    def _profile_owner_remainder(section_name: str) -> str:
        return re.sub(r"(?i)^textureoverride", "", section_name).strip().lower()

    @staticmethod
    def _is_vertex_binding_key(key: str) -> bool:
        key = key.lower()
        return key in (_SRMI_POS, _SRMI_BLEND) or bool(re.match(r"^vb\d+$", key))

    def _match_vertex_profile(self, section_name: str) -> _VertexProfile | None:
        owner = self._profile_owner_remainder(section_name)
        best: _VertexProfile | None = None
        for stem, profile in self._vertex_profiles.items():
            if stem and owner.startswith(stem) and (best is None or len(stem) > len(best.stem)):
                best = profile
        return best

    def _apply_vertex_profile(self, state: dict[str, Any], profile: _VertexProfile | None) -> None:
        if profile is None:
            return
        # A profile describes the complete vertex-stream set of one logical
        # part.  Clear managed slots that this profile does not define so a
        # previous part's texcoord/blend buffer cannot leak into it (for
        # example a crown with no texcoord stream must not inherit hair UVs).
        managed = set(profile.bindings)
        managed.update(key for key in state if self._is_vertex_binding_key(key))
        for key in managed:
            if key not in profile.bindings:
                state[key] = None
        for key, value in profile.bindings.items():
            state[key] = value
        if profile.mode in ("srmi", "vb0"):
            state["__position_mode__"] = profile.mode

    def _record_vertex_profile(self, override: Section, state: dict[str, Any], stats: _ExecStats) -> None:
        if not stats.vertex_written:
            return
        stem = self._profile_stem(override.name)
        profile = self._vertex_profiles.get(stem)
        if profile is None:
            profile = _VertexProfile(stem=stem, source_section=override.name)
            self._vertex_profiles[stem] = profile
        for key in stats.vertex_written:
            profile.bindings[key] = state.get(key)
        profile.mode = state.get("__position_mode__", profile.mode)
        profile.source_section = override.name

    # -------------------------------------------------------------- execution
    def step(self, time_seconds: float) -> FrameSnapshot:
        """Execute one offline frame: [Present], callbacks and draw discovery."""
        self.time = max(0.0, float(time_seconds))
        self.frame_number += 1
        self._warnings = []
        self._warning_counts.clear()
        self._hash_textures = []
        self._draws = []
        self._state = {}
        self._vertex_profiles = {}

        present = self.project.section("Present")
        if present is not None:
            self._stats = _ExecStats()
            self._execute_lines(
                present.lines,
                section=present.name,
                state={},
                builtins=self._base_builtins(),
                stats=self._stats,
                emit_draws=False,
                recursion=set(),
            )

        ai_section = self._build_ai_section()
        if ai_section is not None:
            self._stats = _ExecStats()
            self._execute_lines(
                ai_section.lines,
                section=ai_section.name,
                state=self._state,
                builtins=self._base_builtins(),
                stats=self._stats,
                emit_draws=False,
                recursion=set(),
            )

        for override in self.project.texture_overrides():
            self._stats = _ExecStats()
            self._current_override = override
            match_first = self._parse_int(override.get("match_first_index")) or 0
            vertex_count = self._parse_int(override.get("override_vertex_count")) or 0
            builtins = self._base_builtins(first_index=match_first, index_count=0, vertex_count=vertex_count)
            # Setup callbacks (…Blend / …Texcoord / …Position) and draw
            # callbacks are often not adjacent in complex MODs.  Re-apply the
            # vertex profile belonging to this logical part so an earlier draw
            # or a later setup section cannot contaminate its SRMI/vb0/vb1/vb2
            # bindings.
            self._apply_vertex_profile(self._state, self._match_vertex_profile(override.name))
            self._execute_lines(
                override.lines,
                section=override.name,
                state=self._state,
                builtins=builtins,
                stats=self._stats,
                emit_draws=True,
                recursion=set(),
            )
            self._record_vertex_profile(override, self._state, self._stats)
            if self._stats.this_written:
                resource = self._state.get("this")
                if isinstance(resource, ResourceDef) and resource.is_texture and resource.filename:
                    self._hash_textures.append(
                        HashTextureBinding(override.name, (override.get("hash") or "").lower(), resource, override.line_no)
                    )
            # A TextureOverride that doesn't skip the caller's draw lets the
            # original API draw continue. Static reconstruction only knows its
            # extent when the section has no drawindexed command at all; a
            # conditional draw section (optional body part) must not be
            # resurrected by a guessed implicit draw.
            handling = (override.get("handling") or "").strip().lower()
            has_drawindexed_command = bool(_DRAWINDEXED_RE.search(self._section_source(override)))
            if (
                self._stats.ib_written
                and self._stats.emitted == 0
                and not has_drawindexed_command
                and handling != "skip"
                and isinstance(self._state.get("ib"), ResourceDef)
            ):
                self._emit_draw(override, None, 0, 0, explicit=False)

        valid: list[DrawSnapshot] = []
        for draw in self._draws:
            size = self.buffer_length(draw.ib)
            if size <= 0:
                self._warn("geometry", f"{draw.section_name}: 索引缓冲为空或文件缺失 ({draw.ib.filename})", draw.section_name, draw.line_no)
                continue
            item_size = self._index_item_size(draw.ib)
            max_indices = size // item_size
            if draw.start_index >= max_indices:
                self._warn(
                    "geometry",
                    f"{draw.section_name}: 索引起点 {draw.start_index} 超出 {draw.ib.filename} 的长度 {max_indices}",
                    draw.section_name,
                    draw.line_no,
                )
                continue
            if draw.start_index + draw.index_count > max_indices:
                self._warn(
                    "geometry",
                    f"{draw.section_name}: 索引范围 {draw.start_index}+{draw.index_count} 超出 {draw.ib.filename} 的 {max_indices}，已截断",
                    draw.section_name,
                    draw.line_no,
                )
                draw.index_count = (max_indices - draw.start_index) // 3 * 3
            if draw.index_count > 0:
                valid.append(draw)

        return FrameSnapshot(
            time=self.time,
            draw_type=self.draw_type,
            draws=valid,
            variables=dict(self.variables),
            hash_textures=list(self._hash_textures),
            warnings=list(self._warnings),
        )

    def _section_source(self, section: Section) -> str:
        return "\n".join(command.text for command in section.lines)

    @staticmethod
    def _index_item_size(resource: ResourceDef) -> int:
        return 2 if "R16_UINT" in (resource.format or "").upper() else 4

    def _build_ai_section(self) -> Section | None:
        """Synthesize the automatic $active=1 assignment of 3DMigoto.

        Key callbacks normally run inside the auto-managed CommandList that
        sets $active. In every frame a [Present] reset sets it back to zero, so
        doing the two operations in that order reproduces the gating used by
        ``[Key*] condition = $active == 1`` sections.
        """
        if "$active" not in self.variables:
            return None
        text = "$active = 1"
        command = RawCommand.from_text(text, 0)
        return Section(name="__MigotoLabAutoActive", line_no=0, body=[command], lines=[command])

    def _resolve_resource(self, raw: str, state: dict[str, Any]) -> ResourceDef | None:
        name = re.sub(r"(?i)^(?:ref|copy)\s+", "", raw.strip())
        name = re.sub(r"(?i)\s+(?:unless_null|raw|stereo|mono|resolve_msaa)\b.*$", "", name).strip()
        direct = self.project.resolve_resource(name)
        if direct is not None:
            return direct
        bound = state.get(name.lower())
        if isinstance(bound, ResourceDef):
            return bound
        return None

    def _bind(self, key: str, raw_value: str, state: dict[str, Any], *, stats: _ExecStats) -> None:
        key_lower = key.lower()
        if self._is_vertex_binding_key(key_lower):
            stats.vertex_written.add(key_lower)
        if re.match(r"(?i)^(?:null|none)$", raw_value.strip()):
            state[key_lower] = None
            if key_lower == "this":
                stats.this_written = True
            if key_lower == "ib":
                stats.ib_written = True
            return
        resource = self._resolve_resource(raw_value, state)
        if resource is None:
            state[key_lower] = None
            return
        state[key_lower] = resource
        if key_lower == _SRMI_POS:
            state["__position_mode__"] = "srmi"
        elif key_lower == "vb0" and resource.is_buffer:
            state["__position_mode__"] = "vb0"
        if key_lower == "ib":
            stats.ib_written = True
        if key_lower == "this":
            stats.this_written = True
            if resource.is_buffer and _looks_like_legacy_vertex_resource(resource):
                # Old HSR/GIMI object MODs bind a merged vertex buffer through
                # `this = ResourceX` instead of `vb0 = ...`.
                state["vb0"] = resource
                stats.vertex_written.add("vb0")
                state["__position_mode__"] = "vb0"

    @staticmethod
    def _value_without_flags(value: str) -> str:
        return re.sub(r"(?i)\s+(?:unless_null|raw|stereo|mono|resolve_msaa)\b.*$", "", value.strip()).strip()

    def _is_binding_key(self, key: str) -> bool:
        key_lower = key.lower()
        return bool(_BINDING_KEY_RE.match(key_lower)) or key_lower.startswith("resource")

    def _execute_lines(
        self,
        lines: list[RawCommand],
        *,
        section: str,
        state: dict[str, Any],
        builtins: dict[str, float | int],
        stats: _ExecStats,
        emit_draws: bool,
        recursion: set[str],
    ) -> None:
        frames: list[_IfFrame] = []

        def is_active() -> bool:
            return all(frame.active for frame in frames)

        for command in lines:
            text = command.text.strip()
            if not text:
                continue
            lower = text.lower()
            if lower.startswith("if "):
                parent = is_active()
                matched = parent and self.evaluate(text[3:].strip(), builtins, state)
                frames.append(_IfFrame(parent, bool(matched), bool(matched)))
                continue
            if lower.startswith("elif ") or lower.startswith("else if "):
                if not frames:
                    self._warn("control", f"孤立的 elif: {text}", section, command.line_no)
                    continue
                expression = text[5:].strip() if lower.startswith("elif ") else text[8:].strip()
                frame = frames[-1]
                matched = frame.parent_active and not frame.matched and self.evaluate(expression, builtins, state)
                frame.active = bool(matched)
                frame.matched = frame.matched or bool(matched)
                continue
            if lower == "else":
                if not frames:
                    self._warn("control", "孤立的 else", section, command.line_no)
                    continue
                frame = frames[-1]
                frame.active = frame.parent_active and not frame.matched
                frame.matched = True
                continue
            if lower in ("endif", "end if"):
                if frames:
                    frames.pop()
                else:
                    self._warn("control", "孤立的 endif", section, command.line_no)
                continue
            if not is_active():
                continue

            plain = re.sub(r"(?i)^(?:pre|post)\s+", "", text, count=1).strip()
            assignment = split_assignment(plain)
            if assignment is None:
                self._warn("command", f"未识别的命令: {text}", section, command.line_no)
                continue
            key, value = assignment
            key_lower = key.lower().strip()

            if key_lower == "run":
                target_name = self._value_without_flags(value)
                target = self.project.section(target_name)
                if target is None and not target_name.lower().startswith(("commandlist", "customshader")):
                    target = self.project.section("CommandList" + target_name) or self.project.section("CustomShader" + target_name)
                if target is None:
                    self._warn("control", f"run 目标不存在: {target_name}", section, command.line_no)
                    continue
                target_key = target.name.lower()
                if target_key in recursion:
                    self._warn("control", f"检测到 run 递归，已跳过: {target.name}", section, command.line_no)
                    continue
                is_custom = target_key.startswith("customshader")
                recursion.add(target_key)
                self._execute_lines(
                    target.lines,
                    section=target.name,
                    state=state,
                    builtins=builtins,
                    stats=stats,
                    emit_draws=emit_draws and not is_custom,
                    recursion=recursion,
                )
                recursion.remove(target_key)
                continue

            if key_lower == "drawindexed":
                stats.draw_command_seen = True
                if emit_draws:
                    args = self._parse_drawindexed(value, builtins, section, command.line_no)
                    if args is not None:
                        self._emit_draw(
                            self._current_override or self.project.section(section) or Section(section, 0),
                            *args,
                            explicit=True,
                        )
                continue

            if key_lower in ("draw", "dispatch", "drawauto"):
                # Non-indexed `draw` in old HSR templates is a pre-pass / SRMI
                # helper rather than the visible index-submesh draw.
                stats.draw_command_seen = True
                continue

            if key_lower.startswith("$"):
                self.variables[normalize_variable_name(key)] = self._eval_value(value, builtins)
                continue

            if "->region(" in value.lower() and key_lower.startswith("resource"):
                self._apply_region_copy(key_lower, value, builtins)
                continue

            if key_lower.startswith("resource") and self._is_project_buffer(key_lower):
                self._apply_buffer_assignment(key_lower, value, state)
                self._bind(key, value, state, stats=stats)
                continue

            if self._is_binding_key(key):
                self._bind(key, value, state, stats=stats)
                continue

            if key_lower not in (
                "hash", "handling", "match_first_index", "match_priority", "filter_index",
                "condition", "type", "key", "wrap", "smart", "override_vertex_count",
                "override_byte_stride", "uav_byte_stride", "checktextureoverride",
                "topology", "cull", "blend", "blend_factor[0]", "blend_factor[1]",
                "blend_factor[2]", "blend_factor[3]", "depthtest", "depthwrite",
                "depthclip", "stencil", "x88", "x87", "y87", "z87", "w87",
                "ps", "vs", "cs", "o0", "array", "data",
            ) and not key_lower.startswith(("x8", "x9", "y8", "z8", "w8", "blend_factor", "ps-t", "vs-t")):
                self._warn("command", f"未模拟的命令（已忽略）: {key} = {value}", section, command.line_no)

    def _is_project_buffer(self, key_lower: str) -> bool:
        resource = self.project.resources.get(key_lower)
        return resource is not None and resource.is_buffer

    def _apply_buffer_assignment(self, target_key: str, value: str, state: dict[str, Any]) -> None:
        source_text = re.sub(r"(?i)^(?:copy|ref)\s+", "", value.strip())
        source_resource = self._resolve_resource(source_text, state)
        if source_resource is None or not source_resource.is_buffer:
            return
        if target_key == source_resource.key:
            return
        source_view = self.buffer_views.get(source_resource.key, BufferSlice(source_resource.key))
        self.buffer_views[target_key] = BufferSlice(source_view.base, source_view.offset, source_view.length)

    def _apply_region_copy(
        self,
        target_key: str,
        value: str,
        builtins: dict[str, float | int],
    ) -> None:
        match = re.match(
            r"(?is)^(?:copy|ref)\s+(.+?)\s*->\s*region\s*\(\s*(.*?)\s*,\s*(.*?)\s*\)\s*$",
            value.strip(),
        )
        if not match:
            self._warn("resource-copy", f"无法解析 Region 拷贝: {value}")
            return
        source_name, offset_expr, size_expr = match.groups()
        source_resource = self.project.resolve_resource(source_name.strip())
        if source_resource is None or not source_resource.is_buffer:
            self._warn("resource-copy", f"Region 拷贝源不是 Buffer: {source_name}")
            return
        offset = int(self._eval_value(offset_expr, builtins))
        size = int(self._eval_value(size_expr, builtins))
        source_view = self.buffer_views.get(source_resource.key, BufferSlice(source_resource.key))
        base_resource = self.project.resources.get(source_view.base) or source_resource
        total = len(self._read_disk(self.project.resource_path(base_resource)))
        absolute = source_view.offset + max(0, offset)
        allowed = max(0, total - absolute)
        if source_view.length is not None:
            allowed = min(allowed, max(0, source_view.length - max(0, offset)))
        size = min(max(0, size), allowed)
        self.buffer_views[target_key] = BufferSlice(source_view.base, absolute, size)

    def _parse_drawindexed(
        self,
        value: str,
        builtins: dict[str, float | int],
        section: str,
        line_no: int,
    ) -> tuple[int, int, int] | None:
        text = value.strip()
        if not text:
            return None
        if re.match(r"(?i)^(?:auto|from_caller)$", text):
            ib = self._state.get("ib")
            if not isinstance(ib, ResourceDef):
                return None
            return max(0, self.buffer_length(ib) // self._index_item_size(ib)), 0, 0
        args = [item.strip() for item in text.split(",")]
        nums = [int(self._eval_value(item, builtins)) for item in args[:3]]
        while len(nums) < 3:
            nums.append(0)
        return nums[0], nums[1], nums[2]

    def _emit_draw(
        self,
        override: Section,
        index_count: int | None,
        start_index: int,
        base_vertex: int,
        *,
        explicit: bool,
    ) -> None:
        state = self._state
        ib = state.get("ib")
        if not isinstance(ib, ResourceDef) or not ib.is_buffer:
            return
        mode = state.get("__position_mode__", "vb0")
        position: ResourceDef | None = None
        if mode == "srmi":
            candidate = state.get(_SRMI_POS)
            if isinstance(candidate, ResourceDef) and candidate.is_buffer:
                position = candidate
        if position is None:
            candidate = state.get("vb0")
            if isinstance(candidate, ResourceDef) and candidate.is_buffer:
                position = candidate
        if position is None:
            candidate = state.get(_SRMI_POS)
            if isinstance(candidate, ResourceDef) and candidate.is_buffer:
                position = candidate
        if position is None:
            self._warn("geometry", f"{override.name}: 有索引绘制但无顶点位置资源", override.name, 0)
            return
        texcoord = state.get("vb1")
        if not isinstance(texcoord, ResourceDef) or not texcoord.is_buffer:
            texcoord = None
        blend = state.get(_SRMI_BLEND) if mode == "srmi" else None
        if not isinstance(blend, ResourceDef) or not blend.is_buffer:
            blend = state.get("vb2")
            if not isinstance(blend, ResourceDef) or not blend.is_buffer:
                blend = None
        textures = {
            key: value
            for key, value in state.items()
            if re.match(r"^ps-t\d+$", key) and isinstance(value, ResourceDef) and value.is_texture
        }
        if index_count is None or index_count < 0:
            index_count = max(0, self.buffer_length(ib) // self._index_item_size(ib))
        index_count = index_count // 3 * 3
        if index_count <= 0:
            return
        self._draws.append(
            DrawSnapshot(
                section_name=override.name,
                line_no=override.line_no,
                hash_value=(override.get("hash") or "").lower(),
                match_first_index=self._parse_int(override.get("match_first_index")),
                index_count=index_count,
                start_index=max(0, start_index),
                base_vertex=base_vertex,
                ib=ib,
                position=position,
                texcoord=texcoord,
                blend=blend,
                textures=textures,
                position_mode=mode,
                explicit_draw=explicit,
            )
        )
        self._stats.emitted += 1

    # ------------------------------------------------------------------ keys
    def press_key(self, key: str, modifiers: set[str] | None = None) -> list[str]:
        """Apply simple cycle/toggle Key* bindings; returns changed variable names."""
        modifiers = {item.lower() for item in (modifiers or set())}
        key_lower = key.lower()
        changed: list[str] = []
        for section in self._key_sections:
            binding = (section.get("key") or "").strip().lower()
            if not binding:
                continue
            tokens = binding.split()
            required: set[str] = set()
            forbidden: set[str] = set()
            primary = ""
            for token in tokens:
                if token.startswith("no_"):
                    forbidden.add(token[3:])
                elif token in ("ctrl", "alt", "shift", "win"):
                    required.add(token)
                else:
                    primary = token
            if primary != key_lower:
                continue
            if not required.issubset(modifiers) or forbidden.intersection(modifiers) or (required and modifiers != required):
                continue
            condition = section.get("condition")
            if condition and not self.evaluate(condition):
                continue
            key_type = (section.get("type") or "default").strip().lower()
            for command in section.body:
                key_name = command.key.strip()
                if not key_name.startswith("$"):
                    continue
                values = [item.strip() for item in command.value.split(",")]
                if key_type == "cycle" and values:
                    current = self.variables.get(normalize_variable_name(key_name), 0)
                    chosen = values[0]
                    for index, candidate in enumerate(values):
                        candidate_value = self._eval_value(candidate)
                        if abs(float(candidate_value) - float(current)) < 1e-6:
                            chosen = values[(index + 1) % len(values)]
                            break
                    self.set_variable(key_name, chosen)
                    changed.append(normalize_variable_name(key_name))
                elif key_type == "toggle":
                    current = float(self.variables.get(normalize_variable_name(key_name), 0))
                    self.set_variable(key_name, values[-1] if current == 0 and len(values) > 1 else values[0])
                    changed.append(normalize_variable_name(key_name))
        return changed


def _looks_like_legacy_vertex_resource(resource: ResourceDef) -> bool:
    """Heuristic for old ``this = ResourceFoo`` merged vertex-buffer bindings."""
    if resource.stride < 16:
        return False
    lower = resource.filename.lower()
    if lower.endswith(".ib"):
        return False
    fmt = resource.format.lower()
    if "r32_uint" in fmt or "r16_uint" in fmt:
        return False
    return True
