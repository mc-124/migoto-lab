# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone GPL .blend exporter (Windows, CPython 3.13).

Run from blend_exporter/ or via blend_exporter/build.ps1. Example:
    py -3.13 -m PyInstaller --noconfirm --clean MigotoLabBlend.spec --distpath ..\dist\blend --workpath ..\build\blend
Output: dist/blend/MigotoLabBlend/MigotoLabBlend.exe
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all


ROOT = Path(SPECPATH).resolve()

bpy_datas, bpy_binaries, bpy_hidden = collect_all("bpy")

a = Analysis(
    [str(ROOT / "migotolab_blend" / "__main__.py")],
    pathex=[str(ROOT)],
    binaries=list(bpy_binaries),
    datas=list(bpy_datas),
    hiddenimports=list(bpy_hidden) + [
        "migotolab_blend",
        "migotolab_blend.inputs",
        "migotolab_blend.exporter",
        "tomllib",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["migotolab", "tests", "pytest", "PySide6", "wgpu", "glfw"],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MigotoLabBlend",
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
    name="MigotoLabBlend",
)
