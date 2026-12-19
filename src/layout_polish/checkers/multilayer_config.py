"""Multilayer configuration separation + dispatch hook (Phase 4).

Implements DESIGN-DISPATCH-BY-LAYER.md §12 (学长 synthesis, as corrected
by the user in §11): the rules live in a JSON config file, not hard-coded
in the checkers, and the hook cuts on the **role table**, not on layer
count. The defaults below are byte-for-byte the values the code uses
today -- moving a rule into this file changes no behaviour; any threshold
change is a separate, deliberate decision with its own regression run.

Config file format (JSON, stdlib ``json`` only, no new dependency)::

    {
      "version": 1,
      "role_thresholds": {
        "pour_significant_frac": 0.20,
        "pour_dominant_share": 0.80,
        "power_single_net_share": 0.50,
        "connected_frac": 0.80,
        "pour_present_frac": 0.05
      },
      "support": {
        "supported_copper_layer_counts": [2, 4, 6, 8],
        "max_supported_copper_layers": 8
      },
      "stitching": {"stitch_window_mm": 3.0},
      "return_risk": {"enabled": true}
    }

Degradation (explicit, never silent -- §12 constraint):

- No config file passed (``path is None``): the defaults above are used
  and the dispatch records ``config_status="default-no-config-file"``,
  so any report that consumed the dispatch says so.
- An explicitly passed file that is missing, unparseable, the wrong
  version, or carries an unknown key / out-of-range value raises
  ``MultilayerConfigError`` (loud, like ``RoleOverrideError``): a typo
  must never silently fall back to a guessed value.
- The dispatch key is the role table's **declared** copper-layer count
  (from the stackup), never ``len(pcb.active_copper_layers)``: the Lin
  Hai power board declares 4 copper layers but uses only 2, and routing
  it into the 2-layer legacy path would silently drop the whole
  multilayer analysis (DESIGN §3.2). When the stackup is unknown the
  route is ``"unknown"`` -- the legacy path still runs (current
  behaviour, byte-identical), but no multilayer claim is made and the
  dispatch note says so.

Routes (``MultilayerDispatch.route``):

- ``"legacy-2-layer"`` -- declared 2 copper layers: the existing M3/M4/M5
  functions run exactly as today; the hook records nothing in the output.
- ``"multilayer"`` -- declared 4/6/8 (per config): the role-table-driven
  path; M5 attaches the per-module return-risk assessment (Phase 4 item
  1) and the checkers record a dispatch note.
- ``"unsupported"`` -- declared count outside the supported set (> max
  layers, or an odd/non-standard count): the legacy path runs, no
  multilayer claim is made, and the dispatch note records the cap.
- ``"unknown"`` -- stackup unknown, declared count unavailable: same
  handling as ``"unsupported"`` (legacy path, no multilayer claim).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# The config is data, not code: defaults are the values the checkers use
# today (layer_roles thresholds, cross_layer support range, M6c stitch
# window). Changing a default here changes behaviour and needs its own
# regression run (M1-M5 full suite + 2-layer byte comparison).
DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "role_thresholds": {
        "pour_significant_frac": 0.20,
        "pour_dominant_share": 0.80,
        "power_single_net_share": 0.50,
        "connected_frac": 0.80,
        "pour_present_frac": 0.05,
    },
    "support": {
        "supported_copper_layer_counts": [2, 4, 6, 8],
        "max_supported_copper_layers": 8,
    },
    "stitching": {"stitch_window_mm": 3.0},
    "return_risk": {"enabled": True},
}

_CONFIG_VERSION = 1
_ROLE_THRESHOLD_KEYS = (
    "pour_significant_frac",
    "pour_dominant_share",
    "power_single_net_share",
    "connected_frac",
    "pour_present_frac",
)


class MultilayerConfigError(ValueError):
    """A config file was explicitly given but cannot be used as written."""


@dataclass
class MultilayerConfig:
    """Parsed multilayer config; defaults are today's hard-coded values."""

    # Role-identification thresholds (layer_roles._decide_role).
    pour_significant_frac: float = 0.20
    pour_dominant_share: float = 0.80
    power_single_net_share: float = 0.50
    connected_frac: float = 0.80
    pour_present_frac: float = 0.05
    # Support range (cross_layer.layer_count_support).
    supported_copper_layer_counts: frozenset[int] = frozenset({2, 4, 6, 8})
    max_supported_copper_layers: int = 8
    # M6c stitching search window (stitching.assess_layer_change_stitching).
    stitch_window_mm: float = 3.0
    # M5 return-risk assessment (return_risk.assess_module_return_risk).
    return_risk_enabled: bool = True
    # Where this config came from ("defaults" or the file path).
    source: str = "defaults"

    @classmethod
    def defaults(cls) -> "MultilayerConfig":
        return cls()

    @classmethod
    def from_dict(cls, data: Any, *, source: str = "<dict>") -> "MultilayerConfig":
        """Validate a parsed JSON object strictly; anything off raises.

        Unknown keys, missing keys, wrong types and out-of-range values
        are all loud errors -- never a silent fallback to guessed values.
        """
        if not isinstance(data, dict):
            raise MultilayerConfigError(f"{source}: top level must be a JSON object")
        unknown = set(data) - {"version", "role_thresholds", "support", "stitching", "return_risk", "source"}
        if unknown:
            raise MultilayerConfigError(f"{source}: unknown top-level key(s): {sorted(unknown)}")
        # "source" is to_dict() metadata; accepted and ignored here.
        for key in ("version", "role_thresholds", "support", "stitching", "return_risk"):
            if key not in data:
                raise MultilayerConfigError(f"{source}: missing required key: {key!r}")
        if data["version"] != _CONFIG_VERSION or isinstance(data["version"], bool):
            raise MultilayerConfigError(
                f"{source}: unsupported config version {data['version']!r} (expected {_CONFIG_VERSION})"
            )
        thresholds = _section(data["role_thresholds"], "role_thresholds", source)
        unknown = set(thresholds) - set(_ROLE_THRESHOLD_KEYS)
        if unknown:
            raise MultilayerConfigError(f"{source}: unknown role_thresholds key(s): {sorted(unknown)}")
        missing = [k for k in _ROLE_THRESHOLD_KEYS if k not in thresholds]
        if missing:
            raise MultilayerConfigError(f"{source}: missing role_thresholds key(s): {missing}")
        values: dict[str, float] = {}
        for key in _ROLE_THRESHOLD_KEYS:
            values[key] = _fraction(thresholds[key], f"role_thresholds.{key}", source)
        support = _section(data["support"], "support", source)
        unknown = set(support) - {"supported_copper_layer_counts", "max_supported_copper_layers"}
        if unknown:
            raise MultilayerConfigError(f"{source}: unknown support key(s): {sorted(unknown)}")
        if "supported_copper_layer_counts" not in support or "max_supported_copper_layers" not in support:
            raise MultilayerConfigError(f"{source}: support needs both keys")
        counts_raw = support["supported_copper_layer_counts"]
        if not isinstance(counts_raw, list) or not counts_raw:
            raise MultilayerConfigError(f"{source}: supported_copper_layer_counts must be a non-empty list")
        counts: set[int] = set()
        for item in counts_raw:
            if isinstance(item, bool) or not isinstance(item, int) or not 1 <= item <= 16:
                raise MultilayerConfigError(
                    f"{source}: supported_copper_layer_counts entries must be ints 1..16, got {item!r}"
                )
            counts.add(item)
        max_layers = support["max_supported_copper_layers"]
        if isinstance(max_layers, bool) or not isinstance(max_layers, int) or not 2 <= max_layers <= 16:
            raise MultilayerConfigError(
                f"{source}: max_supported_copper_layers must be an int 2..16, got {max_layers!r}"
            )
        stitching = _section(data["stitching"], "stitching", source)
        unknown = set(stitching) - {"stitch_window_mm"}
        if unknown:
            raise MultilayerConfigError(f"{source}: unknown stitching key(s): {sorted(unknown)}")
        if "stitch_window_mm" not in stitching:
            raise MultilayerConfigError(f"{source}: stitching needs 'stitch_window_mm'")
        window = stitching["stitch_window_mm"]
        if isinstance(window, bool) or not isinstance(window, (int, float)) or not window > 0:
            raise MultilayerConfigError(f"{source}: stitch_window_mm must be a number > 0, got {window!r}")
        return_risk = _section(data["return_risk"], "return_risk", source)
        unknown = set(return_risk) - {"enabled"}
        if unknown:
            raise MultilayerConfigError(f"{source}: unknown return_risk key(s): {sorted(unknown)}")
        if "enabled" not in return_risk:
            raise MultilayerConfigError(f"{source}: return_risk needs 'enabled'")
        if not isinstance(return_risk["enabled"], bool):
            raise MultilayerConfigError(f"{source}: return_risk.enabled must be a boolean")
        return cls(
            pour_significant_frac=values["pour_significant_frac"],
            pour_dominant_share=values["pour_dominant_share"],
            power_single_net_share=values["power_single_net_share"],
            connected_frac=values["connected_frac"],
            pour_present_frac=values["pour_present_frac"],
            supported_copper_layer_counts=frozenset(counts),
            max_supported_copper_layers=max_layers,
            stitch_window_mm=float(window),
            return_risk_enabled=return_risk["enabled"],
            source=source,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": _CONFIG_VERSION,
            "role_thresholds": {
                "pour_significant_frac": self.pour_significant_frac,
                "pour_dominant_share": self.pour_dominant_share,
                "power_single_net_share": self.power_single_net_share,
                "connected_frac": self.connected_frac,
                "pour_present_frac": self.pour_present_frac,
            },
            "support": {
                "supported_copper_layer_counts": sorted(self.supported_copper_layer_counts),
                "max_supported_copper_layers": self.max_supported_copper_layers,
            },
            "stitching": {"stitch_window_mm": self.stitch_window_mm},
            "return_risk": {"enabled": self.return_risk_enabled},
            "source": self.source,
        }


def _section(value: Any, name: str, source: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MultilayerConfigError(f"{source}: {name} must be a JSON object")
    return value


def _fraction(value: Any, name: str, source: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 < value <= 1.0:
        raise MultilayerConfigError(f"{source}: {name} must be a number in (0, 1], got {value!r}")
    return float(value)


def load_multilayer_config(
    path: str | Path | MultilayerConfig | None,
) -> tuple[MultilayerConfig, str]:
    """Load a config file, or return the defaults when no path is given.

    Returns ``(config, status)`` where ``status`` is
    ``"default-no-config-file"`` (no path: defaults, recorded explicitly)
    or ``"loaded:<path>"``. An explicitly passed file that is missing or
    invalid raises ``MultilayerConfigError`` -- never a silent fallback.
    A ``MultilayerConfig`` passed in is returned as-is with status
    ``"provided"``.
    """
    if path is None:
        return MultilayerConfig.defaults(), "default-no-config-file"
    if isinstance(path, MultilayerConfig):
        return path, "provided"
    file_path = Path(path)
    if not file_path.is_file():
        raise MultilayerConfigError(f"config file not found: {file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise MultilayerConfigError(f"cannot read config file {file_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise MultilayerConfigError(f"invalid JSON in config file {file_path}: {exc}") from exc
    return MultilayerConfig.from_dict(data, source=str(file_path)), f"loaded:{file_path}"


@dataclass
class MultilayerDispatch:
    """One routing decision from the dispatch hook (role-table keyed).

    ``route`` is one of ``"legacy-2-layer"``, ``"multilayer"``,
    ``"unsupported"``, ``"unknown"``. The hook never routes on
    ``len(pcb.active_copper_layers)``: that counts copper *used*, not
    copper *declared*, and misroutes boards whose inner layers are empty
    (Lin Hai power board: declared 4, used 2).
    """

    route: str
    declared_layer_count: int | None
    config_status: str
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "route": self.route,
            "declared_layer_count": self.declared_layer_count,
            "config_status": self.config_status,
            "notes": list(self.notes),
        }


def dispatch_for_board(
    pcb: Any,
    *,
    config: MultilayerConfig | None = None,
    role_table: Any | None = None,
) -> MultilayerDispatch:
    """Route one board through the multilayer dispatch hook.

    The key is the role table's declared copper-layer count (stackup).
    ``role_table`` may be supplied by the caller to avoid rebuilding it;
    otherwise it is built here (``identify_layer_roles`` -- lazy import,
    this module must not import ``layer_roles`` at module level or the
    two modules import each other).
    """
    from layout_polish.checkers.layer_roles import identify_layer_roles

    cfg = config if config is not None else MultilayerConfig.defaults()
    config_status = "provided" if config is not None else "default-no-config-file"
    table = role_table if role_table is not None else identify_layer_roles(pcb, config=cfg)
    n = table.declared_layer_count
    if n is None:
        return MultilayerDispatch(
            route="unknown",
            declared_layer_count=None,
            config_status=config_status,
            notes=[
                "stackup unknown: declared copper-layer count cannot be "
                "established; the legacy audit path runs and no multilayer "
                "claim is made (never defaulted to the 2-layer route)"
            ],
        )
    if n == 2:
        return MultilayerDispatch(
            route="legacy-2-layer",
            declared_layer_count=2,
            config_status=config_status,
            notes=["declared 2 copper layers: legacy M3/M4/M5 path, unchanged"],
        )
    if n in cfg.supported_copper_layer_counts:
        return MultilayerDispatch(
            route="multilayer",
            declared_layer_count=n,
            config_status=config_status,
            notes=[
                f"declared {n} copper layers (stackup): role-table-driven "
                "multilayer path; reference-plane mapping and return-risk "
                "assessment apply"
            ],
        )
    if n > cfg.max_supported_copper_layers:
        reason = (
            f"{n} copper layers exceeds the {cfg.max_supported_copper_layers}-layer cap"
        )
    else:
        reason = (
            f"{n} copper layers is outside the supported "
            f"{sorted(cfg.supported_copper_layer_counts)}-layer set"
        )
    return MultilayerDispatch(
        route="unsupported",
        declared_layer_count=n,
        config_status=config_status,
        notes=[
            f"{reason}; the legacy audit path runs and no multilayer claim "
            "is made"
        ],
    )


def dispatch_note(dispatch: MultilayerDispatch) -> str | None:
    """One-line dispatch note for an audit summary, or ``None``.

    ``None`` on the legacy 2-layer route (nothing new to record, so the
    2-layer output is byte-identical). On every other route the note
    records the routing decision and the config status, so the degradation
    (unknown stackup, unsupported layer count) is visible in the report
    rather than silent.
    """
    if dispatch.route == "legacy-2-layer":
        return None
    return (
        "多层分派：" + "; ".join(dispatch.notes)
        + f"（配置：{dispatch.config_status}）"
    )


def resolve_multilayer_context(
    pcb: Any,
    *,
    config: MultilayerConfig | str | Path | None = None,
    role_table: Any | None = None,
    role_overrides: Any | None = None,
) -> tuple[MultilayerConfig, Any, MultilayerDispatch]:
    """Build (once) the config + role table + dispatch for one board.

    The three checker entries call this so the role table is built at most
    once per entry and the routing decision is identical everywhere.
    ``config`` may be a path, a ``MultilayerConfig``, or ``None``.
    ``role_overrides`` may be a JSON path, a ``RoleOverrideFile``, or ``None``;
    an explicit bad path or layer outside the board's declared stackup raises
    ``RoleOverrideError`` loudly.
    """
    cfg, status = load_multilayer_config(config)
    ov_file = None
    if role_overrides is not None:
        from layout_polish.checkers.role_overrides import RoleOverrideFile, load_role_overrides

        stackup = getattr(pcb, "stackup", None)
        if isinstance(role_overrides, RoleOverrideFile):
            ov_file = role_overrides
        elif isinstance(role_overrides, (str, Path)):
            ov_file = load_role_overrides(role_overrides, stackup=stackup)
        else:
            raise TypeError(
                f"role_overrides must be a RoleOverrideFile, a path or None, got {type(role_overrides).__name__}"
            )
    if role_table is None:
        from layout_polish.board_context import get_board_context
        from layout_polish.checkers.layer_roles import identify_layer_roles

        bctx = get_board_context(pcb)
        if bctx is not None and config is None and ov_file is None:
            def _build() -> tuple[MultilayerConfig, Any, MultilayerDispatch]:
                table = identify_layer_roles(pcb, config=cfg, role_overrides=None)
                disp = dispatch_for_board(pcb, config=cfg, role_table=table)
                disp.config_status = status
                return cfg, table, disp

            # Locked double-checked build + deep-copied handout; never
            # touch bctx._multilayer_ctx directly (stage1 P1).
            return bctx.get_multilayer_ctx(_build)
        role_table = identify_layer_roles(pcb, config=cfg, role_overrides=ov_file)
    dispatch = dispatch_for_board(pcb, config=cfg, role_table=role_table)
    # dispatch_for_board recomputes the config status from the config
    # object; keep the loader's wording (it knows about file paths).
    dispatch.config_status = status
    if ov_file is not None and len(ov_file) > 0:
        dis_cnt = len(getattr(role_table, "role_disagreements", []) or [])
        dispatch.notes.append(
            f"role overrides applied ({len(ov_file)} layer(s), {dis_cnt} disagreement(s))"
        )
    return cfg, role_table, dispatch
