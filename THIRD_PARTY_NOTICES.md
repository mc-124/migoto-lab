# Third-party notices

MigotoLab is a local Windows application with two separately licensed pieces:
the **MIT main program** (`migotolab/`, UI, renderer, libraries) and the
**GPL-3.0-or-later `.blend` exporter** (`blend_exporter/`, its own program).
It uses the following third-party packages/tools at runtime (installed
separately unless noted):

- **NumPy** — BSD-3-Clause — array decoding, geometry and matrix math.
- **Pillow** — HPND license — PNG decoding for preview textures / synthetic tests.
- **PySide6 / Qt for Python** — LGPL-3.0 (with Qt's other applicable licenses) — control panel UI.
- **wgpu-py / wgpu-native** — BSD-2-Clause / MIT/Apache-2.0 — WebGPU rendering on D3D12.
- **GLFW** — zlib/libpng license — windowing and input.
- **Microsoft DirectXTex texconv.exe 2024.6.5.1** — MIT license — bundled at `migotolab/tools/texconv.exe`; decodes BC1–BC7 DDS textures to PNG. Source: https://github.com/microsoft/DirectXTex

Additional dependency used **only** by the independent GPL exporter:

- **bpy (Blender as a Python module)** — GPL-3.0-or-later — builds `.blend` files. bpy is never imported by the main MIT program; it lives in `blend_exporter/requirements.txt` and in the separate `MigotoLabBlend.exe` / `python -m migotolab_blend` subprocess.

No third-party MOD textures, meshes, or other MOD assets are redistributed in
this project. The only screenshot in the repository uses automatically
generated synthetic control-panel data.
