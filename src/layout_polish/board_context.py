"""Scoped read-only shared spatial/index cache (`BoardContext`) for one audit pass.

Zero third-party dependencies. Eliminates duplicate construction of expensive
`CopperLayerIndex`, pad/via `SpatialHash2D`, and `SilkscreenObstacleMap` objects
across M1–M6 checkers during a single read-only audit/report/geometry pass.

A context is strictly bound to one `PcbModel` instance (`id(pcb)` + identity
reference so the `PcbModel` cannot be garbage-collected and its id reused).
Mutating optimizers must never reuse a context across a mutation.
"""

from __future__ import annotations

import contextvars
import copy
import threading
from contextlib import contextmanager
from typing import Any, Iterator

from layout_polish.parser.eprj3_loader import PadWorld, PcbModel, ViaItem

_ACTIVE_CTX: contextvars.ContextVar[BoardContext | None] = contextvars.ContextVar(
    "lp_active_board_context",
    default=None,
)


class BoardContext:
    """Shared read-only indices scoped to a single immutable `PcbModel` snapshot."""

    __slots__ = (
        "pcb",
        "_copper_indices",
        "_silk_maps",
        "_pad_grids",
        "_via_grid",
        "_th_pad_grid",
        "_multilayer_ctx",
        "_lock",
    )

    def __init__(self, pcb: PcbModel) -> None:
        self.pcb = pcb
        self._copper_indices: dict[tuple[int, frozenset[str] | None], Any] = {}
        self._silk_maps: dict[tuple[Any, ...], Any] = {}
        self._pad_grids: dict[int, Any] = {}
        self._via_grid: Any = None
        self._th_pad_grid: Any = None
        self._multilayer_ctx: dict[tuple[Any, ...], Any] = {}
        # RLock: get_multilayer_ctx runs its builder under the lock (so
        # concurrent resolvers build exactly once) and the builder may
        # legitimately re-enter other getters on the same thread.
        self._lock = threading.RLock()

    def get_copper_index(
        self,
        layer_id: int,
        allowed_nets: set[str] | frozenset[str] | None = None,
    ) -> Any:
        key = (layer_id, None if allowed_nets is None else frozenset(allowed_nets))
        idx = self._copper_indices.get(key)
        if idx is not None:
            return idx
        with self._lock:
            idx = self._copper_indices.get(key)
            if idx is not None:
                return idx
            from layout_polish.checkers.copper_index import CopperLayerIndex

            # If an unrestricted full-layer index already exists for this layer,
            # we still build/cache a net-filtered index only when requested
            # with allowed_nets so existing `net_at_point` semantics stay 100% identical.
            idx = CopperLayerIndex(
                self.pcb,
                layer_id,
                allowed_nets=set(allowed_nets) if allowed_nets is not None else None,
            )
            self._copper_indices[key] = idx
            return idx

    def get_pad_grid(self, layer_id: int, cell_size: float = 120.0) -> Any:
        grid = self._pad_grids.get(layer_id)
        if grid is not None:
            return grid
        with self._lock:
            grid = self._pad_grids.get(layer_id)
            if grid is not None:
                return grid
            from layout_polish.optimizers.geometry2d import SpatialHash2D, pad_world_aabb

            grid = SpatialHash2D(cell_size)
            for comp in self.pcb.components.values():
                for pad in comp.pads:
                    if pad.is_through_hole or pad.layer_id == layer_id:
                        grid.insert(pad_world_aabb(pad, 0.0), pad)
            self._pad_grids[layer_id] = grid
            return grid

    def get_via_grid(self, cell_size: float = 120.0) -> Any:
        if self._via_grid is not None:
            return self._via_grid
        with self._lock:
            if self._via_grid is not None:
                return self._via_grid
            from layout_polish.optimizers.geometry2d import SpatialHash2D

            grid = SpatialHash2D(cell_size)
            for via in self.pcb.vias:
                r = via.diameter * 0.5
                grid.insert((via.x - r, via.y - r, via.x + r, via.y + r), via)
            self._via_grid = grid
            return self._via_grid

    def get_th_pad_grid(self, cell_size: float = 120.0) -> Any:
        """Spatial grid of layer-12 through-hole pads (used by antipad void checks)."""
        if self._th_pad_grid is not None:
            return self._th_pad_grid
        with self._lock:
            if self._th_pad_grid is not None:
                return self._th_pad_grid
            from layout_polish.optimizers.geometry2d import SpatialHash2D

            grid = SpatialHash2D(cell_size)
            for comp in self.pcb.components.values():
                for pad in comp.pads:
                    if pad.layer_id == 12:
                        r = max(pad.width, pad.height) * 0.5
                        grid.insert((pad.x - r, pad.y - r, pad.x + r, pad.y + r), pad)
            self._th_pad_grid = grid
            return self._th_pad_grid

    def get_multilayer_ctx(self, builder: Any, key: tuple[Any, ...] = ("default",)) -> Any:
        """Return the cached multilayer context for `key`, building it once.

        `builder` is a zero-arg callable returning the
        ``(config, role_table, dispatch)`` triple. It runs under the
        context lock with double-checked lookup, so concurrent resolvers
        share exactly one build (arch audit 2026-12-19 stage1 P1: the
        previous direct ``_multilayer_ctx`` access built once per thread
        and handed each caller a different dispatch).

        The cached triple is pristine and never handed out: every caller
        receives a deep copy, so mutating ``dispatch.notes`` (or the role
        table / config) cannot pollute later resolvers.
        """
        cached = self._multilayer_ctx.get(key)
        if cached is not None:
            return copy.deepcopy(cached)
        with self._lock:
            cached = self._multilayer_ctx.get(key)
            if cached is None:
                cached = builder()
                self._multilayer_ctx[key] = cached
            return copy.deepcopy(cached)

    def get_silkscreen_map(
        self,
        *,
        pad_margin_mil: float = 2.0,
        silk_margin_mil: float = 2.0,
        board_margin_mil: float = 8.0,
        mounting_hole_margin_mil: float = 12.0,
        use_solder_mask_expansion: bool = True,
        locked_designators: list[Any] | None = None,
    ) -> Any:
        # Never cache maps carrying custom locked_designators lists
        if locked_designators:
            from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap

            return SilkscreenObstacleMap(
                self.pcb,
                pad_margin_mil=pad_margin_mil,
                silk_margin_mil=silk_margin_mil,
                board_margin_mil=board_margin_mil,
                mounting_hole_margin_mil=mounting_hole_margin_mil,
                use_solder_mask_expansion=use_solder_mask_expansion,
                locked_designators=locked_designators,
            )
        key = (
            float(pad_margin_mil),
            float(silk_margin_mil),
            float(board_margin_mil),
            float(mounting_hole_margin_mil),
            bool(use_solder_mask_expansion),
        )
        obs = self._silk_maps.get(key)
        if obs is not None:
            return obs
        with self._lock:
            obs = self._silk_maps.get(key)
            if obs is not None:
                return obs
            from layout_polish.optimizers.silkscreen_grid import SilkscreenObstacleMap

            obs = SilkscreenObstacleMap(
                self.pcb,
                pad_margin_mil=pad_margin_mil,
                silk_margin_mil=silk_margin_mil,
                board_margin_mil=board_margin_mil,
                mounting_hole_margin_mil=mounting_hole_margin_mil,
                use_solder_mask_expansion=use_solder_mask_expansion,
            )
            self._silk_maps[key] = obs
            return obs


def get_board_context(pcb: PcbModel) -> BoardContext | None:
    """Return the active `BoardContext` if it matches `pcb` by identity."""
    ctx = _ACTIVE_CTX.get()
    if ctx is not None and ctx.pcb is pcb:
        return ctx
    return None


def get_copper_index(
    pcb: PcbModel,
    layer_id: int,
    allowed_nets: set[str] | frozenset[str] | None = None,
) -> Any:
    """Return a shared `CopperLayerIndex` from active `BoardContext`, or build one."""
    ctx = get_board_context(pcb)
    if ctx is not None:
        return ctx.get_copper_index(layer_id, allowed_nets)
    from layout_polish.checkers.copper_index import CopperLayerIndex

    return CopperLayerIndex(
        pcb,
        layer_id,
        allowed_nets=set(allowed_nets) if allowed_nets is not None else None,
    )


@contextmanager
def board_context(pcb: PcbModel) -> Iterator[BoardContext]:
    """Activate a shared read-only `BoardContext` for `pcb` within this `with` block."""
    existing = _ACTIVE_CTX.get()
    if existing is not None and existing.pcb is pcb:
        yield existing
        return
    ctx = BoardContext(pcb)
    token = _ACTIVE_CTX.set(ctx)
    try:
        yield ctx
    finally:
        _ACTIVE_CTX.reset(token)
