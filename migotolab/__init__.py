"""MigotoLab - an offline 3DMigoto INI inspector, previewer and mesh restorer.

The package deliberately keeps the INI runtime independent from the renderer and
the exporter.  The same deterministic runtime snapshot feeds all three, which
makes an exported mesh explainable from the INI state that produced it.

License: MIT (the optional .blend exporter lives separately in GPL directory
``blend_exporter/`` and is never imported by this package).
"""

__version__ = "0.2.0"

from .api import RunResult, export_mod, load_mod, run_mod

__all__ = ["RunResult", "export_mod", "load_mod", "run_mod", "__version__"]
