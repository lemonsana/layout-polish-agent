"""Desktop & Web Studio support for LayoutPolish Agent (Phase 1 MVP)."""

from __future__ import annotations

from layout_polish.studio.geometry import apply_canvas_ops_to_geometry, serialize_pcb_geometry
from layout_polish.studio.launcher import launch_studio
from layout_polish.studio.workspace import StudioWorkspaceManager, find_studio_dist_dir

__all__ = [
    "StudioWorkspaceManager",
    "apply_canvas_ops_to_geometry",
    "find_studio_dist_dir",
    "launch_studio",
    "serialize_pcb_geometry",
]
