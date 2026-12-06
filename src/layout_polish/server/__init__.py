"""On-demand lightweight local HTTP bridge for LayoutPolish Agent."""

from layout_polish.server.app import BridgeBackend, create_server, serve
from layout_polish.server.lifecycle import bridge_status, start_bridge_background, stop_bridge

__all__ = [
    "BridgeBackend",
    "bridge_status",
    "create_server",
    "serve",
    "start_bridge_background",
    "stop_bridge",
]
