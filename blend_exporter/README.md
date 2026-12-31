# MigotoLab Blend Exporter（独立 GPL 组件）

这是从 MIT 主项目拆出来的 **独立 `.blend` 导出程序**，许可证为
**GPL-3.0-or-later**（见本目录 `LICENSE`）。它使用 `bpy`（Blender as a
Python module，GPL）把 MigotoLab 主程序导出的 `.ib + .vb + scene_manifest.json`
构建为可编辑的 Blender 场景。

本目录下的代码不属于根目录的 MIT 许可范围。主程序只通过标准输出/清单文件与它
通信，不 `import` 本目录的 Python 包，主程序本身不依赖 `bpy`。

## 输入约定

主程序 `export` 会输出：

- `scene_manifest.json`（`schema = migotolab.scene.v1`）；
- 每个网格组的 `<id>.ib`、`<id>.vb`、`<id>.json`；
- `textures/*.png`：从 MOD 的 DDS/PNG 等解码出的材质贴图副本（最长边 2048），
  在清单中由 `material.textures[role].blend_png` 引用。

`.vb` 是 104 字节统一记录：`position f32x3, normal f32x3, tangent f32x4,
uv0 f32x2, uv1 f32x2, color f32x4, weights f32x4, bones u32x4`，全部小端。
`.ib` 是重映射后的 `uint32` 索引。

## 使用

在源码树中，可直接从仓库根目录运行（主程序的 `export --blend` 也是这样调用）：

```powershell
$env:PYTHONPATH = (Join-Path (Get-Location) "blend_exporter")
py -3.13 -m migotolab_blend `
  --manifest "reverse\example\scene_manifest.json" `
  --out "reverse\example\ExampleMod_restored.blend" `
  --pack-textures
```

或作为库：

```python
from migotolab_blend import export_blend_from_manifest

path = export_blend_from_manifest(
    r"reverse\example\scene_manifest.json",
    r"reverse\example\ExampleMod_restored.blend",
    pack_textures=False,
)
```

参数：

- `--manifest`：主程序写出的 `scene_manifest.json`；
- `--out`：输出 `.blend`；省略时为清单同目录 `<ini名>_restored.blend`；
- `--group <id>`：只导出指定网格组，可重复；
- `--pack-textures`：把 PNG 贴图打包进 `.blend`（体积更大）。

## 生成的内容

- 每个网格组一个 Mesh 对象；
- 位置、法线、UV0 / UV1、顶点颜色写入网格；
- 现代拆分流的权重/骨骼索引量化为 1/255 后写入 `bone_XXXX` 顶点组；
- 材质节点以 Diffuse 为基础色，LightMap.G 作为柔和阴影乘法、LightMap.B 驱动
  粗糙度（这是近似材质，不是游戏卡通着色器的逐像素复刻）；
- 场景灯光、相机、世界背景；
- **没有 Armature、骨骼或动画**：MOD 不包含游戏骨架和动画，只保留绑定姿势
  网格和顶点组。

## 与主程序一起使用

源码目录里：

```powershell
py -3.13 -m migotolab export --ini "path\to\mod.ini" --out "reverse\mod" --blend
```

主程序会先导出 `.ib/.vb/JSON/textures`，再以子进程运行本导出器：

- 开发模式：`sys.executable -m migotolab_blend`（`PYTHONPATH` 指向本目录）；
- 打包后：主程序同目录的 `MigotoLabBlend.exe`（也支持
  `MigotoLabBlend\MigotoLabBlend.exe` 或环境变量 `MIGOTOLAB_BLEND_EXPORTER`）。

## PyInstaller

本目录附带 `MigotoLabBlend.spec` 和 `build.ps1`：

```powershell
cd blend_exporter
.\build.ps1
```

会在仓库根目录生成 `dist\blend\MigotoLabBlend\MigotoLabBlend.exe`（onedir；bpy 的
二进制和资源会一起收集到该目录下的 `_internal`）。把整个 `MigotoLabBlend` 目录
放到主程序 exe 同目录（或作为 `MigotoLabBlend\` 子目录），主程序的 `--blend`
就会找到它；也可以设置 `MIGOTOLAB_BLEND_EXPORTER` 指向该 exe。具体见仓库根目录
的 `packaging\README.md`。

PyInstaller 打包 bpy 体积很大且对版本敏感；请在与运行环境相同的 CPython 3.13 /
Windows 环境中构建。spec 使用 `collect_all("bpy")`。

## 许可

本目录代码：**GPL-3.0-or-later**，完整条款见 `LICENSE`。它链接/使用的
**bpy / Blender** 也是 GPL。主项目 `migotolab/`、UI 与渲染器是独立的 MIT
组件，见根目录 `LICENSE`；请不要把本目录代码合并回 MIT 主包。
