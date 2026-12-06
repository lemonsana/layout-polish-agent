"""Desktop & Web Studio support for LayoutPolish Agent (Phase 1 MVP)."""

from __future__ import annotations

from layout_polish.studio.geometry import apply_canvas_ops_to_geometry, serialize_pcb_geometry
from layout_polish.studio.launcher import StudioJsApi, launch_studio
from layout_polish.studio.workspace import (
    StudioWorkspaceManager,
    default_samples_dirs,
    find_studio_dist_dir,
    get_bundle_root,
)

__all__ = [
    "StudioJsApi",
    "StudioWorkspaceManager",
    "apply_canvas_ops_to_geometry",
    "default_samples_dirs",
    "find_studio_dist_dir",
    "get_bundle_root",
    "launch_studio",
    "serialize_pcb_geometry",
]
