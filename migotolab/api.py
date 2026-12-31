"""High-level library API for the MIT MigotoLab core.

Examples
--------
>>> from migotolab import run_mod, export_mod
>>> result = run_mod(r"mod\\model.ini", variables={"$swapvar": 1})
>>> len(result.scene.groups)
>>> export_mod(r"mod\\model.ini", r"reverse\\model", blend=True)

The UI, renderer and exporter modules remain usable separately if you only want
one layer (``migotolab.runtime``, ``migotolab.render_core`` etc.).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from .exporter import export_scene
from .geometry import Scene, build_scene
from .ini_parser import IniProject
from .runtime import FrameSnapshot, Runtime


@dataclass
class RunResult:
    ini_path: Path
    project: IniProject
    runtime: Runtime
    snapshot: FrameSnapshot
    scene: Scene


def load_mod(ini_path: str | Path) -> IniProject:
    """Parse an INI file without executing it or touching the original files."""
    return IniProject.load(ini_path)


def _runtime_for(
    project: IniProject,
    *,
    variables: Mapping[str, Any] | None = None,
    draw_type: int | None = None,
    use_sidecar: bool = True,
) -> Runtime:
    runtime = Runtime(project, draw_type=draw_type)
    if use_sidecar:
        runtime.apply_overrides(project.read_overrides())
    for name, value in (variables or {}).items():
        runtime.set_variable(str(name), value)
    return runtime


def run_mod(
    ini_path: str | Path,
    *,
    variables: Mapping[str, Any] | None = None,
    time: float = 0.0,
    draw_type: int | None = None,
    use_sidecar: bool = True,
    decode: bool = True,
) -> RunResult:
    """Execute one virtual frame and return the INI state and reconstructed scene.

    ``variables`` are applied after any live-variable sidecar.  This function
    is pure with respect to the MOD: it reads files and never writes to them.
    """
    project = load_mod(ini_path)
    runtime = _runtime_for(project, variables=variables, draw_type=draw_type, use_sidecar=use_sidecar)
    snapshot = runtime.step(max(0.0, float(time)))
    scene = build_scene(project, runtime, snapshot, decode=decode)
    return RunResult(Path(ini_path).expanduser().resolve(), project, runtime, snapshot, scene)


def export_mod(
    ini_path: str | Path,
    out_dir: str | Path,
    *,
    variables: Mapping[str, Any] | None = None,
    time: float = 0.0,
    groups: Iterable[str] | None = None,
    draw_type: int | None = None,
    use_sidecar: bool = True,
    prepare_blend_textures: bool = True,
    blend: bool = False,
    pack_textures: bool = False,
    progress=None,
) -> dict[str, Any]:
    """Run a MOD at one point in time and export .ib/.vb/JSON (+ optional .blend).

    The optional .blend step launches the separate GPL exporter process; this
    library module itself remains MIT and does not import bpy.
    """
    result = run_mod(
        ini_path,
        variables=variables,
        time=time,
        draw_type=draw_type,
        use_sidecar=use_sidecar,
        decode=True,
    )
    exported = export_scene(
        result.scene,
        result.project,
        out_dir,
        group_ids=groups,
        prepare_blend_textures=prepare_blend_textures,
        progress=progress,
    )
    if blend:
        from .blend_launcher import run_blend_exporter

        blend_path = Path(out_dir).expanduser().resolve() / (result.project.name + "_restored.blend")
        exported["blend"] = run_blend_exporter(
            exported["manifest"],
            blend_path,
            pack_textures=pack_textures,
            progress=progress,
        )
        exported["files"].append(exported["blend"])
    return exported
