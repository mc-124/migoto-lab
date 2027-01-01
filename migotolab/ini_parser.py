"""Loss-preserving parser for 3DMigoto MOD INI files."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
from typing import Iterable


def strip_comment(line: str) -> str:
    """Remove ;/# comments while respecting single and double quoted strings."""
    quote = ""
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote:
            escaped = True
            continue
        if char in ("'", '"'):
            if not quote:
                quote = char
            elif quote == char:
                quote = ""
            continue
        if not quote and char in (";", "#"):
            return line[:index].strip()
    return line.strip()


def split_assignment(line: str) -> tuple[str, str] | None:
    """Split a line at its first '=' outside quoted strings."""
    quote = ""
    for index, char in enumerate(line):
        if char in ("'", '"'):
            quote = "" if quote == char else (quote or char)
        elif char == "=" and not quote:
            return line[:index].strip(), line[index + 1 :].strip()
    return None


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _split_pre_post(key: str) -> tuple[str, str]:
    key = key.strip()
    prefix = ""
    match = re.match(r"(?i)^(pre|post)\s+(.*)$", key)
    if match:
        prefix, key = match.group(1).lower(), match.group(2)
    return prefix, key.strip()


@dataclass
class RawCommand:
    """A cleaned line inside a section, retaining source location."""

    text: str
    line_no: int
    prefix: str = ""
    key: str = ""
    value: str = ""

    @property
    def lower_key(self) -> str:
        return self.key.lower()

    @classmethod
    def from_text(cls, text: str, line_no: int) -> "RawCommand":
        prefix, key = _split_pre_post(text) if "=" in text else ("", "")
        item = cls(text=text, line_no=line_no, prefix=prefix, key=key)
        assignment = split_assignment(key)
        if assignment:
            item.key, item.value = assignment
        return item


@dataclass
class ConstantDecl:
    name: str
    raw_name: str
    value_text: str
    persist: bool
    line_no: int


@dataclass
class KeyBinding:
    name: str
    key: str
    key_type: str
    condition: str
    assignments: list[tuple[str, str, int]] = field(default_factory=list)
    all_lines: list[RawCommand] = field(default_factory=list)


@dataclass
class Section:
    name: str
    line_no: int
    body: list[RawCommand] = field(default_factory=list)
    # Raw command lines also include non-assignment control flow lines.
    lines: list[RawCommand] = field(default_factory=list)
    props: dict[str, str] = field(default_factory=dict)
    props_lower: dict[str, str] = field(default_factory=dict)

    def get(self, key: str, default: str | None = None) -> str | None:
        return self.props_lower.get(key.lower(), default)

    def prop_int(self, key: str, default: int | None = None) -> int | None:
        value = self.get(key)
        if value is None:
            return default
        try:
            return int(value.strip(), 0)
        except ValueError:
            return default


@dataclass
class ResourceDef:
    section: Section
    name: str
    filename: str
    type: str
    stride: int
    format: str
    width: int | None = None
    height: int | None = None
    raw_props: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.name.lower()

    @property
    def is_buffer(self) -> bool:
        return self.type in ("buffer", "structuredbuffer", "byteaddressbuffer", "rwbuffer", "rwstructuredbuffer")

    @property
    def is_texture(self) -> bool:
        return not self.is_buffer


def default_overrides_directory() -> Path:
    """Directory for live-variable files, deliberately outside every MOD folder.

    3DMigoto scans a MOD directory for ``*.ini`` files. Keeping our sidecar in
    the MOD folder makes the game try to load it as another MOD, so overrides
    live in user data instead. ``MIGOTOLAB_OVERRIDE_DIR`` can relocate them.
    """
    override = os.environ.get("MIGOTOLAB_OVERRIDE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "MigotoLab" / "overrides"


def _overrides_path_for(ini_path: Path) -> Path:
    canonical = os.path.normcase(str(ini_path.resolve())).encode("utf-8", "replace")
    digest = hashlib.sha1(canonical).hexdigest()[:16]
    stem = re.sub(r"[^\w.\-]+", "_", ini_path.stem, flags=re.UNICODE).strip("._") or "mod"
    return default_overrides_directory() / f"{stem}-{digest}.ini"


class IniProject:
    """Parsed MOD INI with lazily-resolved files and companion overrides."""

    # Legacy location used by 0.1/0.2.0; read and migrated, never written again.
    OVERRIDE_FILENAME = "_migotolab_overrides.ini"

    def __init__(self, ini_path: str | Path):
        self.ini_path = Path(ini_path).expanduser().resolve()
        self.base_dir = self.ini_path.parent
        self.legacy_overrides_path = self.base_dir / self.OVERRIDE_FILENAME
        self.overrides_path = _overrides_path_for(self.ini_path)
        self.sections: list[Section] = []
        self.sections_by_name: dict[str, Section] = {}
        self.resources: dict[str, ResourceDef] = {}
        self.resource_list: list[ResourceDef] = []
        self.constants: list[ConstantDecl] = []
        self.warnings: list[str] = []
        self.unsupported: dict[str, int] = {}
        self.source_text = ""
        self._resources_by_file: dict[str, ResourceDef] = {}

    @property
    def name(self) -> str:
        return self.ini_path.stem

    def section(self, name: str) -> Section | None:
        return self.sections_by_name.get(name.lower())

    def sections_with_prefix(self, prefix: str) -> list[Section]:
        prefix = prefix.lower()
        return [section for section in self.sections if section.name.lower().startswith(prefix)]

    def texture_overrides(self) -> list[Section]:
        return self.sections_with_prefix("textureoverride")

    def command_lists(self) -> list[Section]:
        return [s for s in self.sections if s.name.lower().startswith(("commandlist", "customshader"))]

    def resource_path(self, resource: ResourceDef | str) -> Path:
        filename = resource.filename if isinstance(resource, ResourceDef) else resource
        filename = unquote(filename).replace("\\", "/")
        path = Path(filename)
        if not path.is_absolute():
            path = self.base_dir / path
        return path.resolve()

    @classmethod
    def load(cls, ini_path: str | Path) -> "IniProject":
        project = cls(ini_path)
        project.reload()
        return project

    def reload(self) -> None:
        if not self.ini_path.is_file():
            raise FileNotFoundError(f"找不到 INI 文件: {self.ini_path}")
        raw = self.ini_path.read_bytes()
        # 3DMigoto INIs commonly use UTF-8, UTF-8 BOM or a ANSI code page.
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
        self.source_text = text
        self.sections.clear()
        self.sections_by_name.clear()
        self.resources.clear()
        self.resource_list.clear()
        self.constants.clear()
        self.warnings.clear()
        self.unsupported.clear()
        self._resources_by_file.clear()

        current: Section | None = None
        for line_no, source_line in enumerate(text.splitlines(), 1):
            clean = strip_comment(source_line)
            if not clean:
                continue
            if clean.startswith("[") and "]" in clean:
                name = clean[1 : clean.index("]")].strip()
                if not name:
                    continue
                current = Section(name=name, line_no=line_no)
                self.sections.append(current)
                self.sections_by_name[name.lower()] = current
                continue
            if current is None:
                # A small convenience for hand-written tests; real MOD INIs
                # never rely on top-level commands.
                item = RawCommand.from_text(clean, line_no)
                if item.key:
                    current = Section(name="__root__", line_no=line_no)
                    self.sections.append(current)
                else:
                    continue
            command = RawCommand.from_text(clean, line_no)
            current.lines.append(command)
            if command.key:
                current.body.append(command)
                key_lower = command.key.lower()
                current.props[key_lower] = command.value
                current.props_lower[key_lower] = command.value

        for section in self.sections:
            lower = section.name.lower()
            if lower == "constants":
                self._parse_constants(section)
            elif lower.startswith("resource"):
                self._parse_resource(section)

    def _parse_constants(self, section: Section) -> None:
        for command in section.body:
            key_lower = command.key.lower()
            if key_lower.startswith("global") or key_lower.startswith("local") or "$" in command.key:
                # Forms: "global persist $x = 1", "global $x", "$x = 1".
                text = command.text
                persist = bool(re.search(r"(?i)\bpersist\b", text))
                assignment = split_assignment(text)
                if not assignment:
                    name_part, value_text = text, "0"
                else:
                    name_part, value_text = assignment
                name_part = re.sub(r"(?i)^(?:global|local)\b", "", name_part)
                name_part = re.sub(r"(?i)\bpersist\b", "", name_part).strip()
                match = re.search(r"\$[^\s=,]+", name_part)
                if not match:
                    continue
                raw_name = match.group(0)
                self.constants.append(
                    ConstantDecl(
                        name=normalize_var(raw_name),
                        raw_name=raw_name,
                        value_text=value_text.strip() or "0",
                        persist=persist,
                        line_no=command.line_no,
                    )
                )

    def _parse_resource(self, section: Section) -> None:
        filename = section.get("filename")
        if not filename:
            return
        filename = unquote(filename)
        res_type = (section.get("type") or self._infer_type(filename)).strip().lower()
        try:
            stride = int((section.get("stride") or "0").strip(), 0)
        except ValueError:
            stride = 0
        resource = ResourceDef(
            section=section,
            name=section.name,
            filename=filename,
            type=res_type,
            stride=max(0, stride),
            format=(section.get("format") or "").strip(),
            width=section.prop_int("width"),
            height=section.prop_int("height"),
            raw_props=dict(section.props_lower),
        )
        self.resources[resource.key] = resource
        self.resource_list.append(resource)
        self._resources_by_file.setdefault(resource.key, resource)

    @staticmethod
    def _infer_type(filename: str) -> str:
        lower = filename.lower()
        if lower.endswith((".dds", ".png", ".jpg", ".jpeg", ".tga", ".bmp", ".webp", ".dds.png")):
            return "texture2d"
        if lower.endswith(".ib") or "buffer" in lower:
            return "buffer"
        return "texture2d"

    def resolve_resource(self, name: str) -> ResourceDef | None:
        name = name.strip()
        if name.startswith("[") and name.endswith("]"):
            name = name[1:-1]
        return self.resources.get(name.lower())

    def resource_for_path(self, path: str | Path) -> ResourceDef | None:
        target = Path(path).resolve()
        for resource in self.resource_list:
            try:
                if self.resource_path(resource) == target:
                    return resource
            except OSError:
                pass
        return None

    @staticmethod
    def _parse_overrides_file(path: Path) -> dict[str, str]:
        if not path.is_file():
            return {}
        result: dict[str, str] = {}
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return {}
        for source_line in text.splitlines():
            clean = strip_comment(source_line)
            if not clean or clean.startswith("["):
                continue
            assignment = split_assignment(clean)
            if not assignment:
                continue
            name, value = assignment
            name = name.strip()
            if name.lower() in ("pre", "post"):
                continue
            if name.startswith("$"):
                result[normalize_var(name)] = value.strip()
        return result

    def read_overrides(self) -> dict[str, str]:
        """Read the optional live-variable file from user data.

        The file is tolerant: variables may be under [Variables] (recommended)
        or under any section / no section at all, and lines look like
        ``$swapvar = 1``. A legacy in-MOD sidecar is read only for backward
        compatibility; the UI/preview migrate and remove it.
        """
        if self.overrides_path.is_file():
            return self._parse_overrides_file(self.overrides_path)
        return self._parse_overrides_file(self.legacy_overrides_path)

    def migrate_legacy_overrides(self) -> bool:
        """Move the old in-MOD sidecar into user data and delete it from the MOD.

        Returns True when a legacy file was migrated or removed. The original
        MOD INI and every other MOD file are never touched.
        """
        legacy = self.legacy_overrides_path
        if not legacy.is_file():
            return False
        try:
            values = self._parse_overrides_file(legacy)
            if not self.overrides_path.exists():
                self.write_overrides(values)
            legacy.unlink()
        except OSError as error:
            self.warnings.append(f"无法迁移旧版实时变量文件 {legacy}: {error}")
            return False
        return True

    def write_overrides(self, values: dict[str, str | int | float]) -> None:
        """Atomically write the sidecar in user data, never inside the MOD."""
        import tempfile

        lines = [
            "; MigotoLab live variables.",
            "; Save this file to apply changes to the running preview. The original MOD INI is not modified.",
            "; This file lives outside the MOD directory so 3DMigoto never loads it.",
            f"; Source INI: {self.ini_path}",
            "; $names are case-insensitive. Values may be numbers or INI expressions.",
            "[Variables]",
        ]
        for name, value in values.items():
            display = name if name.startswith("$") else "$" + name
            lines.append(f"{display} = {value}")
        lines.append("")
        self.overrides_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".migotolab_vars_", suffix=".tmp", dir=str(self.overrides_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write("\n".join(lines))
            os.replace(temp_name, self.overrides_path)
        finally:
            try:
                os.unlink(temp_name)
            except OSError:
                pass

    def ensure_overrides_file(self) -> None:
        if not self.overrides_path.exists():
            self.write_overrides({})

    def companion_inis(self) -> list[Path]:
        """Other MOD INIs in the same folder (useful for switching in the UI)."""
        paths: list[Path] = []
        for path in sorted(self.base_dir.glob("*.ini")):
            if path.name.lower() == self.OVERRIDE_FILENAME.lower() or path.name.lower() == "d3dx.ini":
                continue
            paths.append(path.resolve())
        if self.ini_path not in paths:
            paths.insert(0, self.ini_path)
        return paths

    def value_reference_names(self) -> Iterable[str]:
        for constant in self.constants:
            yield constant.name


def normalize_var(name: str) -> str:
    name = name.strip()
    if not name.startswith("$"):
        name = "$" + name
    return "$" + name[1:].lower()


def sanitize_filename(name: str, max_length: int = 80) -> str:
    name = re.sub(r"[^\w.\-]+", "_", name, flags=re.UNICODE).strip("._")
    if not name:
        name = "mesh"
    return name[:max_length]
