# SPDX-License-Identifier: GPL-3.0-or-later
"""Console entry point for the standalone GPL .blend exporter."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from migotolab_blend import __version__
from migotolab_blend.exporter import export_blend_from_manifest


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(
        prog="migotolab-blend",
        description="MigotoLab 独立 .blend 导出器（GPL，需与主程序分开分发；读取 scene_manifest.json）",
    )
    parser.add_argument("--version", action="version", version=f"MigotoLab Blend Exporter {__version__}")
    parser.add_argument("--manifest", required=True, help="MigotoLab export 写出的 scene_manifest.json")
    parser.add_argument("--out", help="输出 .blend 路径（默认在 manifest 同目录生成 <ini名>_restored.blend）")
    parser.add_argument("--group", dest="groups", action="append", default=[], help="只导出指定网格组 ID（可重复）")
    parser.add_argument("--pack-textures", action="store_true", help="把 PNG 贴图打包进 .blend（体积更大）")
    args = parser.parse_args(argv)
    try:
        path = export_blend_from_manifest(
            args.manifest,
            args.out,
            group_ids=args.groups or None,
            pack_textures=bool(args.pack_textures),
            progress=lambda message: print(message, flush=True),
        )
    except Exception as error:
        print(f"Blend 导出失败: {error}", file=sys.stderr)
        return 1
    print(f"已生成 Blender 场景: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
