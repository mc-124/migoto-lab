# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the MIT main MigotoLab executable (Windows, CPython 3.13).

Build on Windows from the repository root:
    py -3.13 -m PyInstaller --noconfirm --clean packaging/MigotoLab.spec --distpath dist/main --workpath build/main
Output: dist/main/MigotoLab/MigotoLab.exe
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all


ROOT = Path(SPECPATH).resolve().parent

wgpu_datas, wgpu_binaries, wgpu_hidden = collect_all("wgpu")
glfw_datas, glfw_binaries, glfw_hidden = collect_all("glfw")

datas = list(wgpu_datas) + list(glfw_datas)
datas.append((str(ROOT / "migotolab" / "tools" / "texconv.exe"), "migotolab/tools"))
binaries = list(wgpu_binaries) + list(glfw_binaries)
hiddenimports = list(wgpu_hidden) + list(glfw_hidden) + [
    "migotolab.preview",
    "migotolab.ui",
    "migotolab.cli",
    "migotolab.blend_launcher",
    "migotolab.environment",
]

a = Analysis(
    [str(ROOT / "run.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["bpy", "mathutils", "blend_exporter", "migotolab_blend", "tests", "pytest"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MigotoLab",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="MigotoLab",
)
