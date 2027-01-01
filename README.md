# MigotoLab

一个面向 Windows 的 3DMigoto MOD 离线分析、实时预览与网格还原工具，主要针对 Honkai: Star Rail 的 SRMI / GIMI 风格 MOD。

MigotoLab 把 MOD 的 `.ini` 当作可执行配置来模拟，读取 `.ib`、`.buf` 与贴图，实时重建可预览的 3D 网格，并可导出 `.ib + .vb`、JSON 清单和可编辑的 `.blend` 场景。它不需要启动游戏，也不会修改原始 MOD 文件。

![MigotoLab 控制面板（使用合成演示数据）](docs/ui_control_panel.png)

## 功能概览

- **3DMigoto INI 运行时模拟**：变量、条件分支、`run` 命令列表、`drawindexed`、`[Present]`、缓冲拷贝与 `Region` 动画。
- **实时预览**：独立 wgpu 渲染窗，支持鼠标旋转、平移、缩放，以及主光方向、材质模式和网格组显隐调整。
- **外部变量热更新**：修改 MOD 主 INI 或用户数据目录中的实时变量文件并保存，预览会自动刷新；实时变量文件不会放进 MOD 目录。
- **动画调试**：自动播放默认关闭；可随时开启/暂停，并以 `1/60` 秒为步长单步执行，逐帧查看 `[Present]` 驱动的状态变化。
- **网格还原**：自动识别 40/56 字节的现代拆分位置流、旧式合并顶点流，以及声明错误的 stride。
- **多种导出**：`.ib/.vb/JSON`、PNG 材质贴图副本，以及可选的独立 Blender `.blend` 导出器。
- **可作为库调用**：INI 解析、状态机、几何还原、渲染核心和导出器彼此解耦。
- **Windows 就绪**：附带 PyInstaller 规格文件，可将主程序与 `.blend` 导出器分别打包为独立可执行程序。

## 快速开始

### 环境要求

- Windows 10 / 11 x64
- CPython 3.13（通过 Python Launcher 的 `py -3.13` 调用）

安装主程序依赖：

```powershell
py -3.13 -m pip install -r requirements.txt
```

启动：

```powershell
py -3.13 run.py
# 或
.\run.cmd
```

也可以直接打开一个 MOD 的 INI：

```powershell
py -3.13 run.py --ini "C:\Mods\YourMod\mod.ini"
```

### 基本流程

1. 点击 **“打开 MOD 文件夹…”**，选择包含主 INI 的 MOD 目录。
2. 控制面板会显示变量、网格组和解析诊断，同时打开独立的 3D 预览窗。
3. 在 **“实时变量”** 页修改 `$变量`，按回车或移开焦点即可生效。
4. 在 **“网格组”** 页勾选需要显示的部件。显示/隐藏选择会跟随逻辑组保留，即使动画帧切换时内部资源组 ID 发生变化也不会丢失。
5. 在 **“动画调试”** 中控制自动播放：

   - **自动播放动画默认关闭**：打开 MOD 后停在当前帧，不会自动执行 `[Present]`、时间表达式或帧计数。
   - 勾选 **自动播放动画** 后才会持续播放；取消勾选即可暂停并冻结场景。
   - 点击 **单步执行动画（+1/60 秒）**：执行一帧 `[Present]` 与 Override 逻辑，重建并刷新画面。
   - 暂停期间仍可旋转相机、调整材质和切换网格组显隐。

6. 需要还原时点击 **“选择输出文件夹并导出…”**。

### 预览窗操作

| 操作 | 效果 |
|---|---|
| 左键拖动 | 旋转相机 |
| 右键或中键拖动 | 平移相机 |
| 滚轮 | 缩放 |
| 双击左键、`F`、`Home` | 复位相机 |
| `Esc` | 关闭预览窗 |
| MOD 定义的 `cycle` / `toggle` 按键 | 在渲染窗获得焦点时触发 |

## 实时变量

MigotoLab 提供两层热更新：

1. **MOD 主 INI**：直接修改 `[Constants]` 中的数值并保存，控制面板和渲染进程都会重新加载 INI。
2. **实时变量覆盖文件**：保存在用户数据目录，而不是 MOD 目录：

   ```text
   %LOCALAPPDATA%\MigotoLab\overrides\<INI名>-<路径哈希>.ini
   ```

   控制面板会显示该文件的准确路径，并可一键用默认编辑器打开。这样 3DMigoto 扫描 MOD 目录时不会误加载我们的 `.ini`。旧版本放在 MOD 目录里的 `_migotolab_overrides.ini` 会在首次加载时迁移到该目录并删除。

```ini
; 只写需要覆盖的变量；保存后自动生效
[Variables]
$outfit = 1
```

- 控制面板只把用户修改过的变量写入覆盖文件，不会改写原始 MOD。
- 可以用任意文本编辑器修改该文件，保存后渲染器会自动刷新。
- 删除覆盖文件中的某个变量，会恢复主 INI 中该变量的默认值。
- 支持普通变量以及带命名空间前缀的变量。
- 可用环境变量 `MIGOTOLAB_OVERRIDE_DIR` 重定向该用户数据目录。

## INI 运行时支持范围

当前运行时实现了预览与网格还原所需的常用 INI 语义：

- `[Constants]`：`global`、`persist`、`local` 变量；
- `if / elif / else / else if / endif`；
- `&&`、`||`、`!`、比较、算术、位运算、取模与三元表达式；
- `run = CommandList...`，以及 `CustomShader...` 中的控制流；
- `[Present]` 中每帧执行的变量赋值、`pre/post` 赋值、`copy ... -> Region(...)`；
- `[Key...]` 的 `cycle` 和 `toggle`；
- `vbN`、`ib`、`vs/ps/cs-tN`、`this`、语义化资源槽等绑定；
- `vb0->Stride` 等简单顶点缓冲属性条件，以及按逻辑部件保存的顶点流绑定；
- `TextureOverride` 的 `hash`、`match_first_index`、`filter_index`、`handling`、`drawindexed` 与隐式 draw；
- 现代 SRMI 的 `DRAW_TYPE == 8` 路径与旧式 `DRAW_TYPE == 1` 路径；
- 虚拟缓冲视图及逐帧动画数据。

离线环境无法获取游戏运行时的真实状态，因此采用以下约定：

- INI 中出现 SRMI 缓冲绑定或 `DRAW_TYPE == 8` 时默认使用 `DRAW_TYPE=8`，否则使用 `1`；
- 带有 `filter_index` 的纹理比较使用 INI 中声明的首个索引；
- 非索引 `draw` 与 `CustomShader` 内部的 `drawindexed` 不产生额外可见网格；
- 不翻译或执行任意 HLSL / compute shader。

## 贴图与材质预览

HSR 的 `LightMap` 不是普通颜色贴图。它的四个通道通常分别承担：

| 通道 | 含义 |
|---|---|
| R | 轮廓光 / 边缘光遮罩 |
| G | 阴影 / 环境遮蔽相关遮罩 |
| B | 高光遮罩 |
| A | 材质 ID（用于选择游戏内置的阴影色阶行） |

因此直接把它作为 RGB 乘到 Diffuse 上会得到偏橙的错误观感。MigotoLab 的 **HSR 通道材质** 按通道语义处理 LightMap，并用程序化色阶近似游戏内置的 Ramp；未包含在 MOD 中的游戏 Ramp、调色 LUT、后处理和描边不会完整复现。

材质模式：

- **HSR 通道材质**：推荐的近似预览；
- **仅 Diffuse**：无光照显示基础色；
- **LightMap RGB 直乘（诊断）**：故意展示错误的橙色观感，用于对比；
- **素模**：只显示几何与法线。

预览贴图最长边 1024，按需解码并缓存。4K/6K/8K BC7 DDS 等格式通过随附的 DirectXTex `texconv.exe` 转换为 PNG。

## 导出

### `.ib / .vb / JSON`

每个网格组会导出：

- `<group_id>.ib`：`uint32` 小端索引，已完成 `base_vertex` 加法与紧凑顶点重映射；
- `<group_id>.vb`：104 字节/顶点的统一交换格式；
- `<group_id>.json`：该组的来源、布局、子网格与材质信息；
- `scene_manifest.json`：整个场景的清单；
- `textures/*.png`：材质贴图的 PNG 副本，供 `.blend` 导出器使用。

统一顶点记录：

| 字段 | 偏移 | 类型 |
|---|---:|---|
| `POSITION` | 0 | float32 × 3 |
| `NORMAL` | 12 | float32 × 3 |
| `TANGENT` | 24 | float32 × 4 |
| `TEXCOORD0` | 40 | float32 × 2 |
| `TEXCOORD1` | 48 | float32 × 2 |
| `COLOR` | 56 | float32 × 4 |
| `BLENDWEIGHT` | 72 | float32 × 4 |
| `BLENDINDICES` | 88 | uint32 × 4 |

这是规范化的交换布局，不等同于游戏原始顶点布局。

### `.blend`

`.blend` 导出由独立的 GPL 程序完成，见 [`blend_exporter/`](blend_exporter/README.md)。在主程序导出时勾选 **同时生成 .blend**，或：

```powershell
py -3.13 -m migotolab export `
  --ini "C:\Mods\YourMod\mod.ini" `
  --out "reverse\YourMod" `
  --blend
```

主程序会自动调用：

- 源码模式：`python -m migotolab_blend`；
- 打包模式：同目录或子目录中的 `MigotoLabBlend.exe`。

独立调用：

```powershell
$env:PYTHONPATH = "$PWD\blend_exporter"
py -3.13 -m migotolab_blend `
  --manifest "reverse\YourMod\scene_manifest.json" `
  --out "reverse\YourMod\YourMod_restored.blend" `
  --pack-textures
```

导出内容：

- 每个网格组一个 Blender Mesh 对象；
- 位置、法线、UV0/UV1、顶点颜色与材质槽；
- 1/255 精度量化的 `bone_XXXX` 顶点组；
- 基于 Diffuse 与 LightMap 通道的近似节点材质；
- 相机、主光、补光和世界背景。

可选 `--pack-textures` 将贴图打包进 `.blend`。

## 命令行

```powershell
# 查看解析摘要
py -3.13 -m migotolab inspect --ini "C:\Mods\YourMod\mod.ini"

# 输出机器可读 JSON
py -3.13 -m migotolab inspect --ini "C:\Mods\YourMod\mod.ini" --json > inspect.json

# 只打开独立渲染窗
py -3.13 -m migotolab preview --ini "C:\Mods\YourMod\mod.ini"

# 导出 .ib / .vb / JSON / PNG
py -3.13 -m migotolab export --ini "C:\Mods\YourMod\mod.ini" --out "reverse\YourMod"

# 指定变量、只导出某个网格组并生成 .blend
py -3.13 -m migotolab export `
  --ini "C:\Mods\YourMod\mod.ini" `
  --out "reverse\YourMod_selected" `
  --set "$outfit=1" `
  --group "YourMod__GroupA" `
  --blend

# 批量分析一个目录；只输出文本/JSON 报告
py -3.13 -m migotolab audit --root "C:\Mods" --json-out "audit.json"
```

`--group` 使用 UI 网格组列表中的稳定 ID。其他选项：

- `--no-blend-textures`：只导出网格数据，不准备 PNG 贴图；
- `--pack-textures`：`.blend` 打包贴图；
- `--time <秒>`：在指定模拟时间执行一帧；
- `--draw-type 1|8`：覆盖自动选择的 `DRAW_TYPE`。

## 作为库使用

主包提供简洁的高层 API：

```python
from migotolab import run_mod, export_mod

# 执行一帧状态机并重建网格（只读取 MOD 文件）
result = run_mod(
    r"C:\Mods\YourMod\mod.ini",
    variables={"$outfit": 1},
)
for group in result.scene.groups:
    print(group.name, group.vertex_count, group.triangle_count)

# 不启动 UI，直接导出 .ib/.vb/JSON/PNG
files = export_mod(
    r"C:\Mods\YourMod\mod.ini",
    r"reverse\YourMod",
)

# 可选：调用独立 GPL 导出器生成 .blend
files_with_blend = export_mod(
    r"C:\Mods\YourMod\mod.ini",
    r"reverse\YourMod_blend",
    blend=True,
)
```

更底层可以单独使用：

```python
from migotolab.ini_parser import IniProject
from migotolab.runtime import Runtime
from migotolab.geometry import build_scene
from migotolab.render_core import SceneRenderer
```

主要库模块：

| 模块 | 作用 |
|---|---|
| `migotolab.ini_parser` | 解析 INI 与资源声明 |
| `migotolab.expressions` | 安全的表达式求值 |
| `migotolab.runtime` | 虚拟绑定表与 INI 状态机 |
| `migotolab.geometry` | 贴图角色推断、解码与 `Scene` 构建 |
| `migotolab.exporter` | `.ib/.vb/JSON/textures` 导出 |
| `migotolab.render_core` | wgpu 管线、相机、材质和离屏渲染 |
| `migotolab.preview` | GLFW 窗口、动画时钟、文件监视与 IPC |
| `migotolab.api` | `run_mod` / `export_mod` / `load_mod` 公共 API |

主包不会导入 `bpy`。`.blend` 导出器有独立的清单合约，可单独作为库调用：

```python
from migotolab_blend import export_blend_from_manifest

export_blend_from_manifest(
    r"reverse\YourMod\scene_manifest.json",
    r"reverse\YourMod\YourMod_restored.blend",
    pack_textures=False,
)
```

## 项目结构

```text
migotolab/                 MIT 主程序与库
  api.py                   公共高层 API
  ini_parser.py            INI / 资源 / 覆盖变量解析
  expressions.py           INI 表达式解析求值
  runtime.py               虚拟 D3D11 状态与命令执行
  geometry.py              顶点流识别与网格重建
  visibility.py            动画帧间稳定的网格组显隐映射
  textures.py              DDS → PNG 缓存与 texconv 调用
  exporter.py              .ib/.vb/JSON/textures 导出
  blend_launcher.py        调用独立 .blend 导出器
  environment.py           源码 / PyInstaller 路径与参数
  render_core.py           wgpu 渲染器、相机与材质
  shaders.py               WGSL 着色器
  preview.py               独立预览进程与动画调试
  ui.py                    PySide6 控制面板
  cli.py                   命令行入口
  tools/texconv.exe        随附的 DirectXTex 纹理解码器

blend_exporter/            独立 GPL-3.0-or-later .blend 导出器
  migotolab_blend/         清单读取与 bpy 场景构建
  MigotoLabBlend.spec      PyInstaller 规格
  build.ps1                独立构建脚本
  LICENSE                  GPL-3.0

packaging/                 MIT 主程序的 PyInstaller 规格与构建脚本
docs/ui_control_panel.png  使用合成数据的控制面板截图
```

## 构建 Windows 可执行文件

仓库为两个独立程序提供了 PyInstaller 规格：

| 程序 | 规格 | 输出（onedir） |
|---|---|---|
| MIT 主程序 | `packaging/MigotoLab.spec` | `dist/main/MigotoLab/MigotoLab.exe` |
| GPL `.blend` 导出器 | `blend_exporter/MigotoLabBlend.spec` | `dist/blend/MigotoLabBlend/MigotoLabBlend.exe` |

一键构建：

```powershell
.\packaging\build.ps1
```

它会构建两个程序，并把 `MigotoLabBlend` 目录复制到主程序目录下。完成后可分发整个 `dist\main\MigotoLab\` 文件夹。

更多细节见 [`packaging/README.md`](packaging/README.md)。

## 许可证

- 根目录主项目代码与文档：**MIT**，见 [`LICENSE`](LICENSE)。
- `blend_exporter/`：**GPL-3.0-or-later**，见 [`blend_exporter/LICENSE`](blend_exporter/LICENSE)。该目录依赖 GPL 的 Blender/bpy，因此作为独立源码目录与独立可执行文件分发。
- 第三方组件与许可证：[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 已知限制

- 这是离线预览与还原工具，不是完整的游戏运行时，也不执行任意 HLSL / compute shader。
- SRMI 的 GPU 蒙皮路径不会真正执行；还原使用 MOD 中的 Position / Blend 数据，得到绑定姿势网格。
- 不执行 compute shader；若 MOD 用 compute shader 实时写入形变后的 Position，预览保留文件中的静态位置。
- MOD 通常不包含游戏骨架，因此 `.blend` 只包含网格与顶点组，不包含 Armature 或动画曲线。
- 仅靠纹理 hash 关联材质的 MOD 使用语义和命名启发式匹配贴图；复杂情形可能需要人工调整。
- 部分旧式 MOD 的顶点缓冲不包含 UV，此时只能显示固定 UV 采样结果。
- `.blend` 材质是编辑用近似，不是游戏着色器的逐像素复刻。
- 半透明排序、自定义混合状态、描边与后处理没有完整模拟。
- 对于数千万字节、数百万顶点的超大型 MOD，首次解码和场景重建需要数秒并占用较多内存。
- 仅支持 Windows。
