"""Command line entry points for the MigotoLab GUI, preview, inspection and export."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time
from typing import Any

from . import __version__
from .blend_launcher import run_blend_exporter
from .exporter import export_scene
from .geometry import build_scene, plan_scene
from .ini_parser import IniProject
from .runtime import Runtime


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _parse_set_argument(text: str) -> tuple[str, str]:
    if "=" not in text:
        raise argparse.ArgumentTypeError(f"--set 需要 NAME=VALUE，收到 {text!r}")
    name, value = text.split("=", 1)
    name = name.strip()
    if not name:
        raise argparse.ArgumentTypeError("--set 变量名不能为空")
    return name, value.strip()


def _apply_sets(runtime: Runtime, sets: list[tuple[str, str]] | None) -> None:
    for name, value in sets or []:
        runtime.set_variable(name, value)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migotolab",
        description="MigotoLab — 3DMigoto MOD INI 模拟、实时预览、网格还原与 .blend 导出",
    )
    parser.add_argument("--version", action="version", version=f"MigotoLab {__version__}")
    sub = parser.add_subparsers(dest="command")

    gui = sub.add_parser("gui", help="打开 PySide6 控制面板（默认）")
    gui.add_argument("--ini", help="启动时直接打开的 MOD INI")

    preview = sub.add_parser("preview", help="仅打开独立 wgpu/GLFW 预览窗口")
    preview.add_argument("--ini", required=True)
    preview.add_argument("--max-texture-size", type=int, default=1024)
    # Internal entry point used when the main UI was compiled by PyInstaller.
    # It lets the main .exe act as the preview child without starting Qt again.
    worker = sub.add_parser("preview-worker", help=argparse.SUPPRESS)
    worker.add_argument("--ini", required=True)
    worker.add_argument("--max-texture-size", type=int, default=1024)

    inspect = sub.add_parser("inspect", help="解析 INI 并打印 draw 调用、网格组与变量摘要")
    inspect.add_argument("--ini", required=True)
    inspect.add_argument("--json", action="store_true", help="输出完整机器可读 JSON")
    inspect.add_argument("--decode", action="store_true", help="同时解码全部顶点缓冲（较慢）")
    inspect.add_argument("--set", dest="sets", action="append", type=_parse_set_argument, default=[], metavar="NAME=VALUE")
    inspect.add_argument("--time", type=float, default=0.0)
    inspect.add_argument("--draw-type", type=int, choices=[1, 8], help="覆盖自动选择的 DRAW_TYPE")

    export = sub.add_parser("export", help="导出 .ib/.vb/JSON；--blend 会调用独立 GPL .blend 导出器")
    export.add_argument("--ini", required=True)
    export.add_argument("--out", required=True, help="输出文件夹（会创建）")
    export.add_argument("--group", dest="groups", action="append", default=[], help="只导出指定网格组 ID（可重复）")
    export.add_argument("--blend", action="store_true", help="导出后调用独立 GPL 程序/MigotoLabBlend.exe 生成 .blend")
    export.add_argument("--pack-textures", action="store_true", help="让独立 .blend 导出器把贴图打包进 .blend")
    export.add_argument("--no-blend-textures", action="store_true", help="不把材质贴图转成 PNG 放进 <out>/textures（这样之后无法单独运行 blend 工具）")
    export.add_argument("--set", dest="sets", action="append", type=_parse_set_argument, default=[], metavar="NAME=VALUE")
    export.add_argument("--time", type=float, default=0.0, help="执行 [Present]/动画表达式所用的时间（秒）")
    export.add_argument("--draw-type", type=int, choices=[1, 8])
    export.add_argument("--quiet", action="store_true")

    audit = sub.add_parser("audit", help="批量解析目录中的 MOD INI，输出可还原性报告（不保存图片）")
    audit.add_argument("--root", required=True, help="包含多个 MOD 子目录的目录")
    audit.add_argument("--json-out", help="可选，把报告写入 JSON 文件")
    audit.add_argument("--quick", action="store_true", help="不下载/解码贴图、不解码顶点（仅运行 INI 状态机）")

    sub.add_parser("selftest", help="运行内置自动测试（python -m unittest）")
    return parser


def cmd_inspect(args: argparse.Namespace) -> int:
    project = IniProject.load(args.ini)
    runtime = Runtime(project, draw_type=args.draw_type)
    runtime.apply_overrides(project.read_overrides())
    _apply_sets(runtime, args.sets)
    snapshot = runtime.step(args.time)
    scene = build_scene(project, runtime, snapshot, decode=bool(args.decode))
    summary = scene.summary()
    summary["constants"] = [
        {"name": c.raw_name, "default": c.value_text, "persist": c.persist}
        for c in project.constants
    ]
    summary["resources"] = [
        {
            "name": r.name,
            "filename": r.filename,
            "type": r.type,
            "stride": r.stride,
            "format": r.format,
            "exists": project.resource_path(r).is_file(),
        }
        for r in project.resource_list
    ]
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print(f"INI: {project.ini_path}")
    print(f"常量: {len(project.constants)}  资源: {len(project.resource_list)}  DRAW_TYPE: {snapshot.draw_type}")
    print(f"索引绘制调用: {len(snapshot.draws)}  →  网格组: {len(scene.groups)}")
    for group in scene.groups:
        role = group.material.roles
        print(
            f"  - {group.name}: {group.vertex_count or group.estimated_vertices:,} 顶点估算 / "
            f"{group.triangle_count or group.estimated_triangles:,} 三角形 / {len(group.draws)} 次绘制"
        )
        print(f"      IB={group.ib_filename}  POS={group.position_filename}  layout={group.layout or '(未解码)'}")
        print(
            f"      Diffuse={role.get('diffuse').filename if role.get('diffuse') else '—'}  "
            f"LightMap={role.get('light').filename if role.get('light') else '—'}  "
            f"Normal={role.get('normal').filename if role.get('normal') else '—'}  aux={len(group.material.aux)}"
        )
        for warning in group.warnings:
            print(f"      ! {warning}")
    if snapshot.warnings:
        print("解析提示:")
        for warning in snapshot.warnings[:40]:
            print(f"  - [{warning.category}] {warning.message}")
    if scene.unmatched_draws:
        print(f"未形成网格的绘制: {len(scene.unmatched_draws)}")
    print("当前变量:")
    for name, value in sorted(snapshot.variables.items()):
        print(f"  {name} = {value}")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    started = time.perf_counter()
    project = IniProject.load(args.ini)
    runtime = Runtime(project, draw_type=args.draw_type)
    runtime.apply_overrides(project.read_overrides())
    _apply_sets(runtime, args.sets)
    snapshot = runtime.step(max(0.0, float(args.time)))
    scene = build_scene(project, runtime, snapshot, decode=True)
    if args.quiet:
        progress = None
    else:
        def progress(message: str) -> None:
            print(message, flush=True)
    result = export_scene(
        scene,
        project,
        args.out,
        group_ids=args.groups or None,
        prepare_blend_textures=not bool(args.no_blend_textures),
        progress=progress,
    )
    if args.blend:
        blend_path = Path(args.out).expanduser().resolve() / (project.name + "_restored.blend")
        try:
            result["blend"] = run_blend_exporter(
                result["manifest"],
                blend_path,
                pack_textures=bool(args.pack_textures),
                progress=progress,
            )
            result["files"].append(result["blend"])
        except Exception as error:
            print(f".blend 导出失败: {error}", file=sys.stderr)
            return 2
    if args.quiet:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(
            f"完成: {len(result['groups'])} 个网格组 → {result['output']}  "
            f"({time.perf_counter() - started:.1f}s)"
        )
        if result.get("blend"):
            print(f"Blender: {result['blend']}")
    return 0


def _iter_mod_inis(root: Path) -> list[Path]:
    result: list[Path] = []
    for path in sorted(root.rglob("*.ini")):
        if path.name.lower() in (IniProject.OVERRIDE_FILENAME.lower(), "d3dx.ini"):
            continue
        if "reverse" in [part.lower() for part in path.parts]:
            continue
        result.append(path)
    return result


def cmd_audit(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    inis = _iter_mod_inis(root)
    rows: list[dict[str, Any]] = []
    for ini in inis:
        entry: dict[str, Any] = {"ini": str(ini.relative_to(root)), "ok": False}
        started = time.perf_counter()
        try:
            project = IniProject.load(ini)
            runtime = Runtime(project)
            snapshot = runtime.step(0.0)
            if args.quick:
                drafts, warnings, unmatched, metas = plan_scene(project, runtime, snapshot)
                entry.update(
                    {
                        "ok": bool(metas),
                        "draw_type": runtime.draw_type,
                        "draw_calls": len(snapshot.draws),
                        "groups": len(metas),
                        "group_summaries": [
                            {
                                "name": group.name,
                                "vertex_count": group.estimated_vertices,
                                "triangle_count": group.estimated_triangles,
                                "layout": group.layout,
                                "diffuse": group.material.roles.get("diffuse").filename if group.material.roles.get("diffuse") else None,
                                "light": group.material.roles.get("light").filename if group.material.roles.get("light") else None,
                            }
                            for group in metas
                        ],
                        "warnings": [warning.message for warning in warnings],
                    }
                )
            else:
                scene = build_scene(project, runtime, snapshot, decode=True)
                decoded = [g for g in scene.groups if g.vertices is not None]
                entry.update(
                    {
                        "ok": bool(decoded),
                        "draw_type": runtime.draw_type,
                        "draw_calls": len(snapshot.draws),
                        "groups": len(scene.groups),
                        "decoded_groups": len(decoded),
                        "vertices": sum(int(g.vertex_count) for g in decoded),
                        "triangles": sum(int(g.triangle_count) for g in decoded),
                        "group_summaries": [
                            {
                                "name": group.name,
                                "vertex_count": group.vertex_count,
                                "triangle_count": group.triangle_count,
                                "layout": group.layout or ("FAILED"),
                                "stride": group.position_stride,
                                "diffuse": group.material.roles.get("diffuse").filename if group.material.roles.get("diffuse") else None,
                                "light": group.material.roles.get("light").filename if group.material.roles.get("light") else None,
                                "warnings": group.warnings,
                            }
                            for group in scene.groups
                        ],
                        "warnings": [warning.message for warning in scene.warnings],
                    }
                )
        except Exception as error:
            entry["error"] = f"{type(error).__name__}: {error}"
        entry["seconds"] = round(time.perf_counter() - started, 2)
        rows.append(entry)
        print(
            f"[{'OK' if entry.get('ok') else 'FAIL'}] {entry['ini']}: "
            f"groups={entry.get('decoded_groups', entry.get('groups', 0))}, "
            f"draws={entry.get('draw_calls', 0)}, {entry['seconds']}s"
            + (f"  ERROR={entry.get('error')}" if entry.get("error") else ""),
            flush=True,
        )
    report = {
        "root": str(root),
        "total": len(rows),
        "ok": sum(1 for row in rows if row.get("ok")),
        "failed": sum(1 for row in rows if not row.get("ok")),
        "quick": bool(args.quick),
        "results": rows,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写入 {args.json_out}")
    print(f"总计 {report['total']} 个 INI：成功 {report['ok']}，失败 {report['failed']}")
    return 0 if report["total"] and report["failed"] == 0 else 1


def cmd_selftest(_args: argparse.Namespace) -> int:
    import unittest

    root = Path(__file__).resolve().parent.parent
    suite = unittest.defaultTestLoader.discover(str(root / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def normalize_argv(argv: list[str]) -> list[str]:
    """Let `MigotoLab --ini X`, `X.ini` and plain GUI invocation all work."""
    argv = list(argv)
    if argv and argv[0] in ("--ini", "-i") and len(argv) >= 2:
        return ["gui", "--ini", argv[1], *argv[2:]]
    if argv and argv[0].startswith("--ini="):
        return ["gui", "--ini", argv[0].split("=", 1)[1], *argv[1:]]
    # No subcommand means GUI; also let a bare .ini path work.
    if argv and not argv[0].startswith("-") and argv[0].lower() not in (
        "gui", "preview", "preview-worker", "render", "inspect", "export", "audit", "selftest", "version",
    ):
        candidate = Path(argv[0])
        if candidate.suffix.lower() == ".ini" or candidate.is_dir():
            return ["gui", "--ini", str(candidate), *argv[1:]]
    return argv


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    argv = normalize_argv(list(sys.argv[1:] if argv is None else argv))
    parser = _build_parser()
    args = parser.parse_args(argv)
    command = args.command or "gui"
    if command == "gui":
        from .ui import launch_ui

        initial = getattr(args, "ini", None)
        if initial and Path(initial).is_dir():
            # Let the UI's folder picker handle directories through a small
            # helper: choose the first INI directly (same order as the picker).
            folder = Path(initial)
            candidates = sorted(folder.glob("*.ini"))
            initial = str(candidates[0]) if candidates else None
        return launch_ui(initial)
    if command in ("preview", "preview-worker", "render"):
        from .preview import run_preview

        return run_preview(args.ini, max_texture_size=max(64, int(args.max_texture_size)))
    if command == "inspect":
        return cmd_inspect(args)
    if command == "export":
        return cmd_export(args)
    if command == "audit":
        return cmd_audit(args)
    if command == "selftest":
        return cmd_selftest(args)
    if command == "version":
        print(__version__)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
