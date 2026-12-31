"""Stable visibility preferences for scene groups whose ids change per frame.

Legacy frame-based MODs commonly swap ``ResourceFoo.0``, ``ResourceFoo.1`` …
through CommandLists.  Our reconstructed group id follows the IB resource, so
the id changes on every animation frame even though the logical mesh is the
same.  This module maps such groups to a frame-independent key and preserves
the user's show/hide choices across frames and against wholesale id changes.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping


_FRAME_SUFFIX = re.compile(r"(?:[._-]\d+)$")


def _strip_frame_suffix(value: str) -> str:
    value = value.strip().lower().replace("\\", "/")
    while True:
        updated = _FRAME_SUFFIX.sub("", value)
        if updated == value:
            return value
        value = updated


def group_visibility_key(group: Mapping[str, Any]) -> str:
    """Return a key that is stable across numbered frame-resource swaps."""
    ib = group.get("ib_resource") or group.get("ib_filename") or group.get("id") or group.get("name") or "group"
    ib = _strip_frame_suffix(str(ib))
    # IB resources are unique for a logical group in the common case.  Include
    # the position resource base too, so the same IB used by two vertex
    # variants (for example different body configurations) does not collapse.
    position = group.get("position_resource") or group.get("position_filename") or ""
    position_base = _strip_frame_suffix(str(position)) if position else ""
    return f"{ib}|{position_base}" if position_base else ib


@dataclass
class VisibilityMapping:
    checked_by_id: dict[str, bool]
    key_by_id: dict[str, str]
    preferences: dict[str, bool]


def map_group_visibility(
    groups: Iterable[Mapping[str, Any]],
    preferences: Mapping[str, bool] | None = None,
    *,
    previous_ids: Iterable[str] | None = None,
    previous_checked: Iterable[str] | None = None,
    default_new: bool = True,
) -> VisibilityMapping:
    """Resolve checkbox state for a new scene snapshot.

    Priority:
      1. a remembered preference for the frame-independent group key;
      2. the same stable key was checked in the previous snapshot;
      3. index-order inheritance for wholesale id/template changes;
      4. ``default_new`` (visible by default, so newly appearing parts are not
         silently hidden).
    """
    prefs = dict(preferences or {})
    old_ids = [str(value) for value in (previous_ids or [])]
    old_checked = {str(value) for value in (previous_checked or [])}
    checked_by_id: dict[str, bool] = {}
    key_by_id: dict[str, str] = {}
    key_counts: dict[str, int] = {}
    for index, group in enumerate(groups):
        gid = str(group.get("id"))
        base_key = group_visibility_key(group)
        occurrence = key_counts.get(base_key, 0) + 1
        key_counts[base_key] = occurrence
        key = base_key if occurrence == 1 else f"{base_key}#{occurrence}"
        key_by_id[gid] = key
        if key in prefs:
            checked = bool(prefs[key])
        elif gid in old_checked:
            checked = True
        elif index < len(old_ids):
            # A renumbered IB/resource usually keeps the same order. If the id
            # at this slot changed, carry the previous slot's checkbox state.
            previous_id = old_ids[index]
            checked = (previous_id in old_checked) if previous_id != gid else (gid in old_checked)
        else:
            checked = bool(default_new)
        checked_by_id[gid] = bool(checked)
        prefs[key] = bool(checked)
    return VisibilityMapping(checked_by_id=checked_by_id, key_by_id=key_by_id, preferences=prefs)
