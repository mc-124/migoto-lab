"""Bridge from the MIT main program to the separate GPL .blend exporter.

No bpy code lives in (or is imported by) the main package.  In a source
checkout we run ``python -m migotolab_blend`` from ``blend_exporter/``; in a
PyInstaller build we launch ``MigotoLabBlend.exe`` next to the main exe.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Callable

from .environment import is_frozen, project_root


def blend_exporter_command() -> list[str]:
    override = os.environ.get("MIGOTOLAB_BLEND_EXPORTER")
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_file():
            return [str(candidate)]
        raise FileNotFoundError(f"MIGOTOLAB_BLEND_EXPORTER 指向的文件不存在: {candidate}")
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        candidates = [
            exe_dir / "MigotoLabBlend.exe",
            exe_dir / "migotolab_blend.exe",
            exe_dir / "MigotoLabBlend" / "MigotoLabBlend.exe",
            exe_dir.parent / "MigotoLabBlend" / "MigotoLabBlend.exe",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return [str(candidate)]
        raise FileNotFoundError(
            "找不到独立 .blend 导出工具 MigotoLabBlend.exe。"
            "请把它放在主程序同目录（或 .\\MigotoLabBlend\\ 子目录），"
            "也可以设置环境变量 MIGOTOLAB_BLEND_EXPORTER 指向它。"
        )
    return [sys.executable, "-m", "migotolab_blend"]


def blend_exporter_env() -> dict[str, str]:
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONUTF8"] = "1"
    if not is_frozen():
        exporter_root = project_root() / "blend_exporter"
        existing = environment.get("PYTHONPATH", "")
        environment["PYTHONPATH"] = str(exporter_root) + (os.pathsep + existing if existing else "")
    return environment


def run_blend_exporter(
    manifest_path: str | Path,
    blend_path: str | Path,
    *,
    pack_textures: bool = False,
    progress: Callable[[str], None] | None = None,
) -> str:
    """Run the separate exporter and stream its progress lines to ``progress``."""
    manifest = Path(manifest_path).expanduser().resolve()
    destination = Path(blend_path).expanduser().resolve()
    command = [
        *blend_exporter_command(),
        "--manifest", str(manifest),
        "--out", str(destination),
    ]
    if pack_textures:
        command.append("--pack-textures")
    environment = blend_exporter_env()
    creationflags = 0
    startupinfo = None
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    process = subprocess.Popen(
        command,
        cwd=str(manifest.parent),
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
        startupinfo=startupinfo,
    )
    output_tail: list[str] = []
    assert process.stdout is not None
    with process.stdout:
        for line in process.stdout:
            line = line.rstrip()
            if not line:
                continue
            output_tail.append(line)
            if len(output_tail) > 80:
                output_tail.pop(0)
            if progress:
                progress(line)
    return_code = process.wait()
    if return_code != 0:
        raise RuntimeError(
            f"独立 .blend 导出器失败（退出码 {return_code}）: " + " | ".join(output_tail[-6:])
        )
    if not destination.is_file():
        raise RuntimeError(f".blend 导出器正常退出但没有生成文件: {destination}")
    return str(destination)
