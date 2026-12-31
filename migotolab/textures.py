"""Texture inspection and DDS -> PNG cache for the preview/Blender exporter."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
from typing import Any

from .ini_parser import IniProject, ResourceDef


_TEXCONV_LOCK = threading.Lock()
_CACHE_ROOT_ENV = "MIGOTOLAB_CACHE"


@dataclass(frozen=True)
class DdsInfo:
    width: int
    height: int
    dxgi_format: int | None
    fourcc: str
    mip_count: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "dxgi_format": self.dxgi_format,
            "fourcc": self.fourcc,
            "mip_count": self.mip_count,
        }


def texconv_path() -> Path:
    override = os.environ.get("MIGOTOLAB_TEXCONV")
    if override:
        path = Path(override)
        if path.is_file():
            return path
    candidate = Path(__file__).resolve().parent / "tools" / "texconv.exe"
    if candidate.is_file():
        return candidate
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        bundled = Path(bundle_dir) / "migotolab" / "tools" / "texconv.exe"
        if bundled.is_file():
            return bundled
    return candidate


def cache_directory() -> Path:
    override = os.environ.get(_CACHE_ROOT_ENV)
    if override:
        path = Path(override)
    else:
        root = os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or str(Path.home())
        path = Path(root) / "MigotoLab" / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def dds_info(path: str | Path) -> DdsInfo | None:
    """Parse the small, fixed part of a DDS header needed for resizing."""
    try:
        with open(path, "rb") as handle:
            header = handle.read(148)
    except OSError:
        return None
    if len(header) < 128 or header[:4] != b"DDS ":
        return None
    height, width = struct.unpack_from("<II", header, 12)
    mip_count = struct.unpack_from("<I", header, 28)[0] or 1
    fourcc = header[84:88]
    dxgi = None
    if fourcc == b"DX10" and len(header) >= 148:
        dxgi = struct.unpack_from("<I", header, 128)[0]
    return DdsInfo(width=int(width), height=int(height), dxgi_format=dxgi, fourcc=fourcc.decode("ascii", "replace"), mip_count=int(mip_count))


def _run_texconv(arguments: list[str], cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess:
    tool = texconv_path()
    if not tool.is_file():
        raise FileNotFoundError(f"找不到 DirectXTex texconv: {tool}")
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return subprocess.run(
        [str(tool), *arguments],
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=creationflags,
        startupinfo=startupinfo,
        timeout=timeout,
        check=False,
    )


def _png_cache_path(source: Path, max_size: int) -> Path:
    stat = source.stat()
    key = hashlib.sha1(
        f"{source.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{max_size}|v3".encode("utf-8", "replace")
    ).hexdigest()[:24]
    directory = cache_directory() / "textures"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{key}.png"


def texture_preview_png(project: IniProject, resource: ResourceDef, *, max_size: int = 2048, refresh: bool = False) -> Path | None:
    """Return a PNG that Pillow/wgpu/Blender can read.

    DDS files are decoded by Microsoft DirectXTex's texconv.exe, which is
    bundled with the app.  The preview is capped at 2048 px on its long edge
    so 6K/8K BC7 MOD textures do not consume hundreds of MB of VRAM.
    """
    source = project.resource_path(resource)
    if not source.is_file():
        return None
    suffix = source.suffix.lower()
    if suffix in (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tga"):
        return source
    if suffix != ".dds":
        return None
    target = _png_cache_path(source, max_size)
    if target.is_file() and target.stat().st_size > 0 and not refresh:
        return target
    info = dds_info(source)
    width = info.width if info else 2048
    height = info.height if info else 2048
    long_edge = max(width, height, 1)
    scale = min(1.0, max_size / float(long_edge))
    out_w = max(1, int(round(width * scale)))
    out_h = max(1, int(round(height * scale)))
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.stem}.{os.getpid()}.tmp")
    temporary.mkdir(parents=True, exist_ok=True)
    try:
        with _TEXCONV_LOCK:
            result = _run_texconv(
                [
                    "-nologo", "-y", "-ft", "png",
                    "-w", str(out_w), "-h", str(out_h),
                    "-o", str(temporary),
                    str(source),
                ],
                cwd=temporary,
            )
        candidates = list(temporary.glob("*.png"))
        if result.returncode != 0 or not candidates:
            log = (result.stdout or b"").decode("utf-8", "replace")[-700:]
            raise RuntimeError(f"texconv 解码失败 ({source.name}): {log}")
        os.replace(candidates[0], target)
        return target
    finally:
        try:
            for item in temporary.glob("*"):
                item.unlink(missing_ok=True)
            temporary.rmdir()
        except OSError:
            pass


def convert_dds(source: Path, destination_dir: Path, *, max_size: int | None = None) -> Path:
    """CLI helper: convert one DDS texture to PNG in destination_dir."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    args = ["-nologo", "-y", "-ft", "png", "-o", str(destination_dir), str(source)]
    if max_size:
        info = dds_info(source)
        if info:
            scale = min(1.0, max_size / float(max(info.width, info.height, 1)))
            args[4:4] = ["-w", str(max(1, int(info.width * scale))), "-h", str(max(1, int(info.height * scale)))]
    with _TEXCONV_LOCK:
        result = _run_texconv(args, cwd=destination_dir)
    if result.returncode != 0:
        raise RuntimeError((result.stdout or b"").decode("utf-8", "replace")[-700:])
    return destination_dir / (source.stem + ".png")
