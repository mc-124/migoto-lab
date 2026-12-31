# Windows PyInstaller 构建

主项目和 blend 导出器是**两个独立的可执行文件**，许可证和打包要求也不同：

| 组件 | 入口/规格 | 许可 | 输出 |
|---|---|---|---|
| MIT 主程序 | `packaging/MigotoLab.spec` | MIT | `dist/main/MigotoLab/MigotoLab.exe`（onedir） |
| GPL .blend 导出器 | `blend_exporter/MigotoLabBlend.spec` | GPL-3.0-or-later | `dist/blend/MigotoLabBlend/MigotoLabBlend.exe`（onedir） |

## 一键构建（Windows，系统 CPython 3.13）

```powershell
# 在仓库根目录
.\packaging\build.ps1
```

它会：

1. 安装主程序依赖与 `pyinstaller`；
2. 用 `packaging\MigotoLab.spec` 构建主程序；
3. 调用 `blend_exporter\build.ps1` 构建 GPL 导出器（会安装 `bpy` 和 `pyinstaller`）；
4. 把 `dist\blend\MigotoLabBlend` 复制到 `dist\main\MigotoLab\MigotoLabBlend\`。

只构建主程序、不构建 blend：`.\packaging\build.ps1 -SkipBlend`。
PyInstaller 已安装时可加 `-SkipInstall`。

主程序在运行时按以下顺序寻找 blend 工具：

1. 环境变量 `MIGOTOLAB_BLEND_EXPORTER`（完整 exe 路径）；
2. 主程序 exe 同目录的 `MigotoLabBlend.exe`；
3. 主程序 exe 同级的 `MigotoLabBlend\MigotoLabBlend.exe` 或上一级
   `MigotoLabBlend\MigotoLabBlend.exe`；
4. 开发模式使用 `python -m migotolab_blend`（`PYTHONPATH` 指向 `blend_exporter`）。

因此至少分发 `dist\main\MigotoLab\` 整个目录（其中应包含 `MigotoLabBlend\` 子目录）。

## PyInstaller 适配点

- **独立预览进程**：主程序在 frozen 时启动自身：
  `MigotoLab.exe preview-worker --ini ...`，不会重新打开控制面板。
- **独立导出进程**：UI 用同样的 exe 启动 `MigotoLab.exe export ...`；
  主 CLI 导出 `.ib/.vb/JSON/textures` 后，再启动 `MigotoLabBlend.exe`。
- **texconv**：`texconv.exe` 打包为 `migotolab/tools/texconv.exe` 数据文件；
  `migotolab.textures.texconv_path()` 同时支持源码与 `sys._MEIPASS`。
- **bpy 不进入主 exe**：主项目 spec 明确排除 `bpy/mathutils/migotolab_blend`，
  `requirements.txt` 不再包含 bpy。
- **路径**：主程序用 `migotolab.environment.project_root()` 处理 `_MEIPASS`；
  `MIGOTOLAB_BLEND_EXPORTER` 可覆盖 blend exe 路径。

## 注意

- PyInstaller 不是运行/自动测试的必需依赖。本次开发已在 Windows + CPython 3.13.17
  上用 PyInstaller 实际构建并验证过这两个 spec：
  - `MigotoLab.exe --version/inspect/export/export --blend`；
  - `MigotoLab.exe preview-worker --ini ...`（frozen 预览子进程）；
  - 完整 frozen 控制面板启动后会派生 `preview-worker` 子进程；
  - `MigotoLabBlend.exe --version` 以及由 frozen 主程序触发的完整 `export --blend`。
  `dist/` 与 `build/` 是可再生的、已加入 `.gitignore` 的构建产物，不纳入仓库。
- bpy as a Python module 很大且对 Blender/Python 版本较敏感；`MigotoLabBlend.spec`
  用 `collect_all("bpy")` 收集其 DLL 与数据文件。建议在与运行时相同的
  Windows + CPython 3.13 环境中构建，并在干净机器上做一次启动测试。
- 请勿把 GPL blend 导出器源码复制回 `migotolab/`；它保持为独立
  `blend_exporter/` 目录和独立 exe。两个目录分别带 `LICENSE`。
