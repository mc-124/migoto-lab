# SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone GPL .blend exporter for MigotoLab scene exports.

The main MigotoLab application (MIT) writes .ib/.vb/JSON and invokes this
package in a separate process or executable.  This package uses bpy and is
therefore distributed under GPL-3.0-or-later in its own directory.
"""

from .inputs import ManifestInput, GroupInput, TextureInput, load_scene_manifest
from .exporter import export_blend_from_manifest

__version__ = "0.2.0"
__all__ = [
    "ManifestInput",
    "GroupInput",
    "TextureInput",
    "load_scene_manifest",
    "export_blend_from_manifest",
]
