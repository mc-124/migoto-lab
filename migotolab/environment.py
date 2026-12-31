"""Runtime path/argv helpers shared by the dev and PyInstaller builds."""

from __future__ import annotations

import os
from pathlib import Path
import sys


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def project_root() -> Path:
    """Directory containing the MIT package (source tree or PyInstaller _MEIPASS)."""
    bundle_dir = getattr(sys, "_MEIPASS", None)
    if bundle_dir:
        return Path(bundle_dir).resolve()
    return Path(__file__).resolve().parent.parent


def app_argv(*args: str) -> list[str]:
    """Args for launching this application's CLI, also when frozen as an exe."""
    if is_frozen():
        return [sys.executable, *args]
    return [sys.executable, "-m", "migotolab", *args]


def preview_argv(ini_path: str | Path) -> list[str]:
    """Args for the interactive GLFW/wgpu child process."""
    if is_frozen():
        # The main exe handles this internal command without importing Qt UI.
        return [sys.executable, "preview-worker", "--ini", str(ini_path)]
    return [sys.executable, "-m", "migotolab.preview", "--ini", str(ini_path)]
