"""Hardware Contract validation, normalization, and shared constants."""

from __future__ import annotations

import copy
import json
import math
import re
import uuid
from pathlib import Path
from typing import Any

if __package__ == "scripts._scaffold":
    from .._sexp import QuotedStr
else:
    from _sexp import QuotedStr

from .netclasses import (
    CANONICAL_NETCLASSES,
    CANONICAL_NETCLASS_SET,
    DEFAULT_HYBRID_LOCK_CLASSES,
)

PLACEMENT_MODES: tuple[str, ...] = ("balanced", "zero-jumper", "compact")
ROUTING_STRATEGIES: tuple[str, ...] = ("auto", "astar", "corridor", "freerouting", "hybrid")
ASTAR_LOCK_MODES: tuple[str, ...] = ("none", "critical", "all")
BUS_SPACING_MODES: tuple[str, ...] = ("dru", "3w", "fixed")
BUS_AXES: tuple[str, ...] = ("auto", "horizontal", "vertical")
FREEROUTING_CLI_PROFILES: tuple[str, ...] = ("auto", "v1.9", "v2.0", "v2.6")
SHEET_SIZES_MM: tuple[tuple[str, float, float], ...] = (
    ("A4", 297.0, 210.0),
    ("A3", 420.0, 297.0),
    ("A2", 594.0, 420.0),
    ("A1", 841.0, 594.0),
)
VALID_SHEET_NAMES: frozenset[str] = frozenset(name for name, _, _ in SHEET_SIZES_MM)

UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)

_KEEPOUT_KEYS = ("tracks", "vias", "pads", "copperpour", "footprints")

_SMD_2PIN_PRESETS: dict[str, tuple[float, float, float, float, float]] = {
    # key: (half_pitch_x, pad_w, pad_h, body_hw, body_hh)
    "0201": (0.28, 0.36, 0.36, 0.30, 0.15),
    "0402": (0.51, 0.54, 0.64, 0.50, 0.25),
    "0603": (0.80, 0.90, 0.95, 0.80, 0.40),
    "0805": (0.9125, 1.025, 1.40, 1.00, 0.625),
    "1206": (1.475, 1.15, 1.80, 1.60, 0.80),
    "1210": (1.475, 1.15, 2.60, 1.60, 1.25),
    "2010": (2.30, 1.40, 2.60, 2.50, 1.25),
    "2512": (2.95, 1.50, 3.30, 3.15, 1.60),
}

_REF_LIB_DEFAULTS: dict[str, str] = {
    "R": "Device:R",
    "C": "Device:C",
    "L": "Device:L",
    "D": "Device:D",
    "Q": "Device:Q_NPN_BEC",
    "Y": "Device:Crystal",
    "F": "Device:Fuse",
}


def new_uuid() -> QuotedStr:
    """Return a fresh UUIDv4 wrapped in QuotedStr for KiCad S-expression serialization."""
    return QuotedStr(str(uuid.uuid4()))


MAX_BGA_BALLS = 256


def _rf(val: float) -> float:
    """Round floating-point coordinates cleanly and normalize -0.0 to 0.0."""
    rounded = round(float(val), 6)
    return 0.0 if rounded == 0.0 else rounded


def _require_finite_float(val: Any, field: str) -> float:
    import math

    if isinstance(val, bool):
        raise ValueError(f"Field '{field}' must be a number, got bool")
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Field '{field}' must be a finite number, got {val!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"Field '{field}' must be finite, got {val!r}")
    return num


def _require_positive_float(val: Any, field: str) -> float:
    num = _require_finite_float(val, field)
    if num <= 0.0:
        raise ValueError(f"Field '{field}' must be > 0, got {num}")
    return num


def _require_non_negative_float(val: Any, field: str) -> float:
    num = _require_finite_float(val, field)
    if num < 0.0:
        raise ValueError(f"Field '{field}' must be >= 0, got {num}")
    return num


def _parse_xy_entry(pt: Any, field: str) -> tuple[float, float]:
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        return (_require_finite_float(pt[0], f"{field}[0]"), _require_finite_float(pt[1], f"{field}[1]"))
    if isinstance(pt, dict):
        if "x_mm" in pt and "y_mm" in pt:
            return (_require_finite_float(pt["x_mm"], f"{field}.x_mm"), _require_finite_float(pt["y_mm"], f"{field}.y_mm"))
        if "x" in pt and "y" in pt:
            return (_require_finite_float(pt["x"], f"{field}.x"), _require_finite_float(pt["y"], f"{field}.y"))
    raise ValueError(f"Invalid 2D point in '{field}': {pt!r}")


def _sanitize_stem(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name.strip()).strip(". ")
    return cleaned or "board"


def _infer_lib_id(ref: str, pin_count: int) -> str:
    m = re.match(r"^([A-Za-z]+)", ref.strip())
    prefix = m.group(1).upper() if m else ""
    if prefix in _REF_LIB_DEFAULTS:
        return _REF_LIB_DEFAULTS[prefix]
    if prefix in ("J", "P", "CN"):
        return f"Connector_Generic:Conn_01x{max(pin_count, 1):02d}"
    if prefix in ("U", "IC"):
        return f"Custom:IC_{max(pin_count, 1)}Pin" if pin_count > 0 else "Custom:IC"
    return f"Custom:Part_{max(pin_count, 1)}Pin" if pin_count > 0 else "Custom:Component"


def _normalize_pins(raw_pins: Any, ref: str) -> dict[str, str]:
    if raw_pins is None:
        return {}
    if isinstance(raw_pins, dict):
        out: dict[str, str] = {}
        for k, v in raw_pins.items():
            pin_num = str(k).strip()
            if not pin_num:
                raise ValueError(f"Component '{ref}' has an empty pin key")
            out[pin_num] = "" if v is None else str(v).strip()
        return out
    if isinstance(raw_pins, list):
        out = {}
        for idx, item in enumerate(raw_pins, start=1):
            if isinstance(item, dict):
                raw_num = item.get("pin", item.get("number", item.get("pad", idx)))
                pin_num = str(raw_num).strip()
                if not pin_num:
                    raise ValueError(f"Component '{ref}' pins[{idx - 1}] has an empty pin number")
                raw_net = item.get("net", item.get("signal", ""))
                out[pin_num] = "" if raw_net is None else str(raw_net).strip()
            elif item is None or isinstance(item, str):
                out[str(idx)] = "" if item is None else item.strip()
            else:
                raise ValueError(f"Component '{ref}' pins[{idx - 1}] must be str, None, or dict")
        return out
    raise ValueError(f"Component '{ref}' pins must be a dict or list")


def _sort_pin_key(pin_num: str) -> tuple[int, int, str]:
    if pin_num.isdigit():
        return (0, int(pin_num), pin_num)
    m = re.match(r"^(\D*)(\d+)$", pin_num)
    if m:
        return (1, int(m.group(2)), m.group(1))
    return (2, 0, pin_num)


def _copper_layer_names(layer_count: int) -> list[str]:
    if layer_count <= 2:
        return ["F.Cu", "B.Cu"]
    if layer_count == 4:
        return ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    return ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"]


def _normalize_placement(raw_placement: Any) -> dict[str, Any]:
    if not isinstance(raw_placement, dict):
        raise ValueError("Contract 'placement' must be an object")
    out: dict[str, Any] = {}
    if raw_placement.get("mode") is not None:
        raw_mode = raw_placement["mode"]
        if not isinstance(raw_mode, str) or not raw_mode.strip():
            raise ValueError("Contract 'placement.mode' must be a non-empty string")
        mode = raw_mode.strip().lower()
        if mode not in PLACEMENT_MODES:
            raise ValueError(
                f"Invalid 'placement.mode' {raw_mode!r}; allowed: {', '.join(PLACEMENT_MODES)}"
            )
        out["mode"] = mode
    if raw_placement.get("seed") is not None:
        raw_seed = raw_placement["seed"]
        if isinstance(raw_seed, bool) or not isinstance(raw_seed, int):
            raise ValueError(f"Contract 'placement.seed' must be an integer, got {raw_seed!r}")
        out["seed"] = raw_seed
    if raw_placement.get("grid_mm") is not None:
        out["grid_mm"] = _rf(_require_positive_float(raw_placement["grid_mm"], "placement.grid_mm"))
    if raw_placement.get("groups") is not None:
        raw_groups = raw_placement["groups"]
        if not isinstance(raw_groups, list):
            raise ValueError("Contract 'placement.groups' must be a list")
        groups: list[dict[str, Any]] = []
        for idx, grp in enumerate(raw_groups):
            if not isinstance(grp, dict):
                raise ValueError(f"Contract 'placement.groups[{idx}]' must be an object")
            raw_anchor = grp.get("anchor")
            if not isinstance(raw_anchor, str) or not raw_anchor.strip():
                raise ValueError(f"Contract 'placement.groups[{idx}].anchor' must be a non-empty string")
            anchor = raw_anchor.strip()

            raw_members = grp.get("members")
            if not isinstance(raw_members, list) or not raw_members:
                raise ValueError(f"Contract 'placement.groups[{idx}].members' must be a non-empty list")
            members: list[str] = []
            for m_idx, raw_m in enumerate(raw_members):
                if not isinstance(raw_m, str) or not raw_m.strip():
                    raise ValueError(
                        f"Contract 'placement.groups[{idx}].members[{m_idx}]' must be a non-empty string"
                    )
                m_ref = raw_m.strip()
                if m_ref == anchor:
                    raise ValueError(
                        f"Contract 'placement.groups[{idx}]' anchor '{anchor}' cannot appear in its own members"
                    )
                if m_ref not in members:
                    members.append(m_ref)

            raw_max_dist = grp.get("max_dist_mm", 5.0)
            max_dist = _rf(
                _require_positive_float(
                    5.0 if raw_max_dist is None else raw_max_dist,
                    f"placement.groups[{idx}].max_dist_mm",
                )
            )
            raw_weight = grp.get("weight", 1.0)
            weight = _rf(
                _require_positive_float(
                    1.0 if raw_weight is None else raw_weight,
                    f"placement.groups[{idx}].weight",
                )
            )
            groups.append(
                {
                    "anchor": anchor,
                    "members": members,
                    "max_dist_mm": max_dist,
                    "weight": weight,
                }
            )
        out["groups"] = groups
    return out


def _validate_copper_layer(
    layer_val: Any,
    field: str,
    board_copper_layers: list[str],
    is_single_sided: bool,
) -> str:
    if not isinstance(layer_val, str) or not layer_val.strip():
        raise ValueError(f"Contract '{field}' must be a non-empty string")
    layer = layer_val.strip()
    if is_single_sided:
        if layer != "B.Cu":
            raise ValueError(
                f"Contract '{field}' ({layer!r}) must be 'B.Cu' on a 1-layer / DIY single-sided board"
            )
    elif layer not in board_copper_layers:
        raise ValueError(
            f"Contract '{field}' ({layer!r}) invalid for copper layers: {', '.join(board_copper_layers)}"
        )
    return layer


def _normalize_enum_str(
    val: Any,
    default: str,
    allowed: tuple[str, ...],
    field: str,
) -> str:
    if val is None:
        return default
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Contract '{field}' must be a non-empty string")
    norm = val.strip().lower()
    if norm not in allowed:
        raise ValueError(f"Invalid '{field}' {val!r}; allowed: {', '.join(allowed)}")
    return norm


def _normalize_bool(val: Any, default: bool, field: str) -> bool:
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"Contract '{field}' must be a boolean, got {val!r}")
    return val


def _normalize_astar_cfg(raw_astar: Any) -> dict[str, Any]:
    if raw_astar is None:
        raw_astar = {}
    if not isinstance(raw_astar, dict):
        raise ValueError("Contract 'routing.astar' must be an object")
    raw_grid = raw_astar.get("grid_mm")
    grid_mm = (
        _rf(_require_positive_float(raw_grid, "routing.astar.grid_mm"))
        if raw_grid is not None
        else None
    )
    lock_mode = _normalize_enum_str(
        raw_astar.get("lock_mode", "none"), "none", ASTAR_LOCK_MODES, "routing.astar.lock_mode"
    )
    skip_plane_trunks = _normalize_bool(
        raw_astar.get("skip_plane_trunks", True), True, "routing.astar.skip_plane_trunks"
    )
    enable_vip = _normalize_bool(raw_astar.get("enable_vip", False), False, "routing.astar.enable_vip")
    allow_in2_short_routing = _normalize_bool(
        raw_astar.get("allow_in2_short_routing", False), False, "routing.astar.allow_in2_short_routing"
    )
    raw_max_exp = raw_astar.get("max_expansions")
    max_expansions: int | None = None
    if raw_max_exp is not None:
        if isinstance(raw_max_exp, bool) or not isinstance(raw_max_exp, int) or raw_max_exp < 100:
            raise ValueError(
                f"Contract 'routing.astar.max_expansions' must be an integer >= 100, got {raw_max_exp!r}"
            )
        max_expansions = int(raw_max_exp)
    return {
        "grid_mm": grid_mm,
        "lock_mode": lock_mode,
        "skip_plane_trunks": skip_plane_trunks,
        "max_expansions": max_expansions,
        "enable_vip": enable_vip,
        "allow_in2_short_routing": allow_in2_short_routing,
    }


def _normalize_bga_cfg(raw_bga: Any) -> dict[str, Any]:
    if raw_bga is None:
        raw_bga = {}
    if not isinstance(raw_bga, dict):
        raise ValueError("Contract 'routing.bga' must be an object")
    return {
        "enable": _normalize_bool(raw_bga.get("enable", True), True, "routing.bga.enable"),
        "enable_vip": _normalize_bool(raw_bga.get("enable_vip", False), False, "routing.bga.enable_vip"),
    }


def _normalize_routing(
    raw_routing: Any,
    board_copper_layers: list[str],
    is_single_sided: bool,
) -> dict[str, Any]:
    """Validate and normalize top-level Contract 'routing' preferences."""
    if not isinstance(raw_routing, dict):
        raise ValueError("Contract 'routing' must be an object")

    strategy = _normalize_enum_str(
        raw_routing.get("strategy", "auto"), "auto", ROUTING_STRATEGIES, "routing.strategy"
    )
    polish_45deg = _normalize_bool(raw_routing.get("polish_45deg", True), True, "routing.polish_45deg")
    raw_chamfer = raw_routing.get("chamfer_mm", 0.5)
    chamfer_mm = _rf(_require_positive_float(0.5 if raw_chamfer is None else raw_chamfer, "routing.chamfer_mm"))

    raw_default_layer = raw_routing.get("default_layer")
    default_layer = (
        _validate_copper_layer(raw_default_layer, "routing.default_layer", board_copper_layers, is_single_sided)
        if raw_default_layer is not None
        else None
    )

    raw_via = raw_routing.get("via")
    if raw_via is None:
        raw_via = {}
    if not isinstance(raw_via, dict):
        raise ValueError("Contract 'routing.via' must be an object")
    raw_v_size = raw_via.get("size_mm", 0.6)
    raw_v_drill = raw_via.get("drill_mm", 0.3)
    via_size = _rf(_require_positive_float(0.6 if raw_v_size is None else raw_v_size, "routing.via.size_mm"))
    via_drill = _rf(_require_positive_float(0.3 if raw_v_drill is None else raw_v_drill, "routing.via.drill_mm"))
    if via_drill >= via_size:
        raise ValueError(f"Contract 'routing.via.drill_mm' ({via_drill}) must be < size_mm ({via_size})")

    raw_fr = raw_routing.get("freerouting")
    if raw_fr is None:
        raw_fr = {}
    if not isinstance(raw_fr, dict):
        raise ValueError("Contract 'routing.freerouting' must be an object")
    raw_passes = raw_fr.get("max_passes", 25)
    max_passes = 25 if raw_passes is None else raw_passes
    if isinstance(max_passes, bool) or not isinstance(max_passes, int) or max_passes < 1:
        raise ValueError(f"Contract 'routing.freerouting.max_passes' must be an integer >= 1, got {raw_passes!r}")
    raw_timeout = raw_fr.get("timeout_sec", 300.0)
    timeout_sec = _rf(
        _require_positive_float(300.0 if raw_timeout is None else raw_timeout, "routing.freerouting.timeout_sec")
    )
    cli_profile = _normalize_enum_str(
        raw_fr.get("cli_profile", "auto"),
        "auto",
        FREEROUTING_CLI_PROFILES,
        "routing.freerouting.cli_profile",
    )
    raw_jar = raw_fr.get("jar")
    fr_jar: str | None = None
    if raw_jar is not None:
        if not isinstance(raw_jar, str) or not raw_jar.strip():
            raise ValueError("Contract 'routing.freerouting.jar' must be a non-empty string when provided")
        fr_jar = raw_jar.strip()
    raw_java = raw_fr.get("java")
    fr_java: str | None = None
    if raw_java is not None:
        if not isinstance(raw_java, str) or not raw_java.strip():
            raise ValueError("Contract 'routing.freerouting.java' must be a non-empty string when provided")
        fr_java = raw_java.strip()

    raw_hybrid = raw_routing.get("hybrid")
    if raw_hybrid is None:
        raw_hybrid = {}
    if not isinstance(raw_hybrid, dict):
        raise ValueError("Contract 'routing.hybrid' must be an object")
    raw_lock_classes = raw_hybrid.get("lock_classes")
    if raw_lock_classes is None:
        hybrid_lock_classes = list(DEFAULT_HYBRID_LOCK_CLASSES)
    else:
        if not isinstance(raw_lock_classes, list):
            raise ValueError("Contract 'routing.hybrid.lock_classes' must be a list of canonical NetClass names")
        hybrid_lock_classes = []
        for lci, lc in enumerate(raw_lock_classes):
            if not isinstance(lc, str) or lc.strip() not in CANONICAL_NETCLASS_SET:
                raise ValueError(
                    f"Contract 'routing.hybrid.lock_classes[{lci}]' ({lc!r}) must be a canonical NetClass"
                )
            lc_s = lc.strip()
            if lc_s not in hybrid_lock_classes:
                hybrid_lock_classes.append(lc_s)

    astar_cfg = _normalize_astar_cfg(raw_routing.get("astar"))
    bga_cfg = _normalize_bga_cfg(raw_routing.get("bga"))

    fr_out: dict[str, Any] = {
        "max_passes": max_passes,
        "timeout_sec": timeout_sec,
        "cli_profile": cli_profile,
    }
    if fr_jar is not None:
        fr_out["jar"] = fr_jar
    if fr_java is not None:
        fr_out["java"] = fr_java

    return {
        "strategy": strategy,
        "polish_45deg": polish_45deg,
        "chamfer_mm": chamfer_mm,
        "default_layer": default_layer,
        "via": {"size_mm": via_size, "drill_mm": via_drill},
        "astar": astar_cfg,
        "bga": bga_cfg,
        "hybrid": {"lock_classes": hybrid_lock_classes},
        "freerouting": fr_out,
    }


def _normalize_routes(
    raw_routes: Any,
    board_copper_layers: list[str],
    is_single_sided: bool,
) -> list[dict[str, Any]]:
    """Validate and normalize declarative Contract 'routes' entries."""
    if not isinstance(raw_routes, list):
        raise ValueError("Contract 'routes' must be a list")

    routes: list[dict[str, Any]] = []
    for idx, route in enumerate(raw_routes):
        if not isinstance(route, dict):
            raise ValueError(f"Contract 'routes[{idx}]' must be an object")
        raw_net = route.get("net")
        if not isinstance(raw_net, str) or not raw_net.strip():
            raise ValueError(f"Contract 'routes[{idx}].net' must be a non-empty string")
        net = raw_net.strip()

        raw_layer = route.get("layer")
        layer = (
            _validate_copper_layer(raw_layer, f"routes[{idx}].layer", board_copper_layers, is_single_sided)
            if raw_layer is not None
            else None
        )

        raw_width = route.get("width_mm")
        width_mm = (
            _rf(_require_positive_float(raw_width, f"routes[{idx}].width_mm"))
            if raw_width is not None
            else None
        )

        raw_pts = route.get("points_mm")
        if not isinstance(raw_pts, list) or len(raw_pts) < 2:
            raise ValueError(f"Contract 'routes[{idx}].points_mm' must be a list with >= 2 points")
        points_mm = [
            [_rf(px), _rf(py)]
            for px, py in (
                _parse_xy_entry(pt, f"routes[{idx}].points_mm[{pi}]") for pi, pt in enumerate(raw_pts)
            )
        ]

        raw_vias = route.get("vias")
        vias: list[dict[str, Any]] = []
        if raw_vias is not None:
            if not isinstance(raw_vias, list):
                raise ValueError(f"Contract 'routes[{idx}].vias' must be a list")
            if is_single_sided and raw_vias:
                raise ValueError(
                    f"Contract 'routes[{idx}].vias' is not allowed on a 1-layer / DIY single-sided board"
                )
            for vi, v in enumerate(raw_vias):
                vx, vy = _parse_xy_entry(v, f"routes[{idx}].vias[{vi}]")
                v_size: float | None = None
                v_drill: float | None = None
                v_layers: list[str] | None = None
                if isinstance(v, dict):
                    if v.get("size_mm") is not None:
                        v_size = _rf(_require_positive_float(v["size_mm"], f"routes[{idx}].vias[{vi}].size_mm"))
                    if v.get("drill_mm") is not None:
                        v_drill = _rf(_require_positive_float(v["drill_mm"], f"routes[{idx}].vias[{vi}].drill_mm"))
                    if v_size is not None and v_drill is not None and v_drill >= v_size:
                        raise ValueError(
                            f"Contract 'routes[{idx}].vias[{vi}].drill_mm' ({v_drill}) must be < size_mm ({v_size})"
                        )
                    raw_vlayers = v.get("layers")
                    if raw_vlayers is not None:
                        if not isinstance(raw_vlayers, list) or len(raw_vlayers) != 2:
                            raise ValueError(
                                f"Contract 'routes[{idx}].vias[{vi}].layers' must be a list of 2 copper layers"
                            )
                        v_layers = [
                            _validate_copper_layer(
                                lyr, f"routes[{idx}].vias[{vi}].layers[{li}]", board_copper_layers, is_single_sided
                            )
                            for li, lyr in enumerate(raw_vlayers)
                        ]
                        if v_layers[0] == v_layers[1]:
                            raise ValueError(
                                f"Contract 'routes[{idx}].vias[{vi}].layers' must specify 2 distinct copper layers"
                            )
                vias.append(
                    {
                        "x_mm": _rf(vx),
                        "y_mm": _rf(vy),
                        "size_mm": v_size,
                        "drill_mm": v_drill,
                        "layers": v_layers,
                    }
                )

        locked = _normalize_bool(route.get("locked", False), False, f"routes[{idx}].locked")
        snap_endpoints = _normalize_bool(
            route.get("snap_endpoints", True), True, f"routes[{idx}].snap_endpoints"
        )

        routes.append(
            {
                "net": net,
                "layer": layer,
                "width_mm": width_mm,
                "points_mm": points_mm,
                "vias": vias,
                "locked": locked,
                "snap_endpoints": snap_endpoints,
            }
        )
    return routes


def _normalize_single_bus(
    bus: Any,
    idx: int,
    board_copper_layers: list[str],
    is_single_sided: bool,
) -> dict[str, Any]:
    """Validate and normalize one declarative Contract 'buses' entry."""
    if not isinstance(bus, dict):
        raise ValueError(f"Contract 'buses[{idx}]' must be an object")

    raw_name = bus.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError(f"Contract 'buses[{idx}].name' must be a non-empty string")
    name = raw_name.strip()

    raw_layer = bus.get("layer")
    layer = (
        _validate_copper_layer(raw_layer, f"buses[{idx}].layer", board_copper_layers, is_single_sided)
        if raw_layer is not None
        else None
    )

    raw_nets = bus.get("nets")
    if not isinstance(raw_nets, list) or not raw_nets:
        raise ValueError(f"Contract 'buses[{idx}].nets' must be a non-empty list of net names")
    nets: list[str] = []
    seen_nets: set[str] = set()
    for ni, raw_net in enumerate(raw_nets):
        if not isinstance(raw_net, str) or not raw_net.strip():
            raise ValueError(f"Contract 'buses[{idx}].nets[{ni}]' must be a non-empty string")
        nname = raw_net.strip()
        if nname in seen_nets:
            raise ValueError(f"Contract 'buses[{idx}].nets' contains duplicate net '{nname}'")
        seen_nets.add(nname)
        nets.append(nname)

    spacing_mode = _normalize_enum_str(bus.get("spacing_mode", "dru"), "dru", BUS_SPACING_MODES, f"buses[{idx}].spacing_mode")
    raw_pitch = bus.get("pitch_mm")
    pitch_mm = _rf(_require_positive_float(raw_pitch, f"buses[{idx}].pitch_mm")) if raw_pitch is not None else None
    if spacing_mode == "fixed" and pitch_mm is None:
        raise ValueError(f"Contract 'buses[{idx}].pitch_mm' is required when spacing_mode is 'fixed'")

    raw_width = bus.get("width_mm")
    width_mm = _rf(_require_positive_float(raw_width, f"buses[{idx}].width_mm")) if raw_width is not None else None
    raw_extra_clr = bus.get("extra_clearance_mm", 0.0)
    extra_clearance_mm = _rf(_require_non_negative_float(0.0 if raw_extra_clr is None else raw_extra_clr, f"buses[{idx}].extra_clearance_mm"))
    axis = _normalize_enum_str(bus.get("axis", "auto"), "auto", BUS_AXES, f"buses[{idx}].axis")
    raw_offset = bus.get("corridor_offset_mm")
    corridor_offset_mm = _rf(_require_finite_float(raw_offset, f"buses[{idx}].corridor_offset_mm")) if raw_offset is not None else None

    raw_waypoints = bus.get("waypoints_mm")
    waypoints_mm: list[list[float]] | None = None
    if raw_waypoints is not None:
        if not isinstance(raw_waypoints, list) or len(raw_waypoints) < 2:
            raise ValueError(f"Contract 'buses[{idx}].waypoints_mm' must be a list with >= 2 points")
        waypoints_mm = [[_rf(px), _rf(py)] for px, py in (_parse_xy_entry(pt, f"buses[{idx}].waypoints_mm[{pi}]") for pi, pt in enumerate(raw_waypoints))]

    def _opt_ref(key: str) -> str | None:
        val = bus.get(key)
        if val is None:
            return None
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"Contract 'buses[{idx}].{key}' must be a non-empty string")
        return val.strip()

    raw_bridges = bus.get("free_bridge_refs")
    free_bridge_refs: list[str] = []
    if raw_bridges is not None:
        if not isinstance(raw_bridges, list):
            raise ValueError(f"Contract 'buses[{idx}].free_bridge_refs' must be a list")
        for bi, raw_b in enumerate(raw_bridges):
            if not isinstance(raw_b, str) or not raw_b.strip():
                raise ValueError(f"Contract 'buses[{idx}].free_bridge_refs[{bi}]' must be a non-empty string")
            bref = raw_b.strip()
            if bref not in free_bridge_refs:
                free_bridge_refs.append(bref)

    return {
        "name": name,
        "layer": layer,
        "nets": nets,
        "spacing_mode": spacing_mode,
        "pitch_mm": pitch_mm,
        "width_mm": width_mm,
        "extra_clearance_mm": extra_clearance_mm,
        "axis": axis,
        "corridor_offset_mm": corridor_offset_mm,
        "waypoints_mm": waypoints_mm,
        "source_ref": _opt_ref("source_ref"),
        "target_ref": _opt_ref("target_ref"),
        "free_bridge_refs": free_bridge_refs,
        "locked": _normalize_bool(bus.get("locked", False), False, f"buses[{idx}].locked"),
    }


def _normalize_buses(
    raw_buses: Any,
    board_copper_layers: list[str],
    is_single_sided: bool,
) -> list[dict[str, Any]]:
    """Validate and normalize declarative Contract 'buses' corridor entries."""
    if not isinstance(raw_buses, list):
        raise ValueError("Contract 'buses' must be a list")
    return [_normalize_single_bus(bus, idx, board_copper_layers, is_single_sided) for idx, bus in enumerate(raw_buses)]


def _included_paths(raw: dict[str, Any]) -> list[str]:
    includes, blocks = raw.get("includes"), raw.get("blocks")
    if includes is not None and not isinstance(includes, list):
        raise ValueError("Contract 'includes' must be a list of relative or absolute JSON paths")
    if blocks is not None and not isinstance(blocks, list):
        raise ValueError("Contract 'blocks' must be a list of built-in block names")
    library = Path(__file__).resolve().parents[2] / "resources" / "blocks"
    known = {path.stem: path for path in library.glob("*.json")}
    paths = list(includes or ())
    for block in blocks or ():
        if not isinstance(block, str) or block not in known:
            raise ValueError(f"Unknown built-in block {block!r}")
        paths.append(str(known[block]))
    return paths


def _load_and_merge_includes(
    raw: dict[str, Any],
    base_dir: Path | None,
    _seen: set[Path] | None = None,
) -> dict[str, Any]:
    """Recursively load and merge top-level `includes` subcircuit block JSON files."""
    inc_list = _included_paths(raw)
    if not inc_list:
        return raw

    seen = set(_seen) if _seen else set()
    merged = copy.deepcopy(raw)
    merged.pop("includes", None)
    merged.pop("blocks", None)

    acc_components: list[Any] = []
    acc_holes: list[Any] = []
    acc_keepouts: list[Any] = []
    acc_pours: list[Any] = []
    acc_routes: list[Any] = []
    acc_buses: list[Any] = []
    acc_groups: list[Any] = []
    acc_netclasses: dict[str, Any] = {}

    for item in inc_list:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"Invalid include entry: {item!r}")
        cand = Path(item.strip())
        if not cand.is_absolute() and base_dir is not None:
            cand = (base_dir / cand).resolve()
        else:
            cand = cand.resolve()
        if not cand.is_file():
            raise ValueError(f"Included contract block not found: {item!r} (resolved: {cand})")
        if cand in seen:
            raise ValueError(f"Circular include detected: {cand}")
        seen.add(cand)
        sub_raw = json.loads(cand.read_text(encoding="utf-8-sig"))
        if not isinstance(sub_raw, dict):
            raise ValueError(f"Included block must be a JSON object: {cand}")
        sub_raw = _load_and_merge_includes(sub_raw, cand.parent, seen)

        acc_components.extend(sub_raw.get("components") or [])
        acc_holes.extend(sub_raw.get("mounting_holes") or [])
        acc_keepouts.extend(sub_raw.get("keepouts") or [])
        acc_pours.extend(sub_raw.get("pours") or [])
        acc_routes.extend(sub_raw.get("routes") or [])
        acc_buses.extend(sub_raw.get("buses") or [])
        sub_place = sub_raw.get("placement")
        if isinstance(sub_place, dict) and isinstance(sub_place.get("groups"), list):
            acc_groups.extend(sub_place["groups"])
        sub_nc = sub_raw.get("netclasses")
        if isinstance(sub_nc, dict):
            for k, v in sub_nc.items():
                if k in acc_netclasses and isinstance(acc_netclasses[k], list) and isinstance(v, list):
                    for n in v:
                        if n not in acc_netclasses[k]:
                            acc_netclasses[k].append(n)
                else:
                    acc_netclasses[k] = copy.deepcopy(v)

    # Check duplicate refs across included blocks + main contract
    main_comps = list(merged.get("components") or [])
    all_comps = acc_components + main_comps
    seen_refs: set[str] = set()
    for c in all_comps:
        if isinstance(c, dict) and c.get("ref"):
            r = str(c["ref"]).strip()
            if r in seen_refs:
                raise ValueError(f"Duplicate component ref '{r}' across contract and included blocks")
            seen_refs.add(r)

    merged["components"] = all_comps
    if acc_holes or merged.get("mounting_holes"):
        merged["mounting_holes"] = acc_holes + list(merged.get("mounting_holes") or [])
    if acc_keepouts or merged.get("keepouts"):
        merged["keepouts"] = acc_keepouts + list(merged.get("keepouts") or [])
    if acc_pours or merged.get("pours"):
        merged["pours"] = acc_pours + list(merged.get("pours") or [])
    if acc_routes or merged.get("routes"):
        merged["routes"] = acc_routes + list(merged.get("routes") or [])
    if acc_buses or merged.get("buses"):
        merged["buses"] = acc_buses + list(merged.get("buses") or [])
    if acc_groups:
        place_obj = merged.get("placement") if isinstance(merged.get("placement"), dict) else {}
        place_obj["groups"] = acc_groups + list(place_obj.get("groups") or [])
        merged["placement"] = place_obj
    if acc_netclasses:
        main_nc = merged.get("netclasses") if isinstance(merged.get("netclasses"), dict) else {}
        combined_nc = copy.deepcopy(acc_netclasses)
        for k, v in main_nc.items():
            if k in combined_nc and isinstance(combined_nc[k], list) and isinstance(v, list):
                for n in v:
                    if n not in combined_nc[k]:
                        combined_nc[k].append(n)
            else:
                combined_nc[k] = copy.deepcopy(v)
        merged["netclasses"] = combined_nc
    return merged


def _build_net_to_id_registry(
    netclasses: dict[str, list[str]],
    components: list[dict[str, Any]],
    mounting_holes: list[dict[str, Any]],
    pours: list[dict[str, Any]],
    routes: list[dict[str, Any]] | None,
    buses: list[dict[str, Any]] | None,
) -> dict[str, int]:
    """Build deterministic net_name -> KiCad net ID registry starting at 1."""
    net_to_id: dict[str, int] = {"": 0}
    next_id = 1

    def _reg(nname: str) -> None:
        nonlocal next_id
        if nname and nname not in net_to_id:
            net_to_id[nname] = next_id
            next_id += 1

    for nc_name in netclasses:
        for nname in netclasses[nc_name]:
            _reg(nname)
    for comp in components:
        for pin_key in sorted(comp["pins"], key=_sort_pin_key):
            _reg(comp["pins"][pin_key])
    for hole in mounting_holes:
        _reg(hole["net"])
    for pour in pours:
        _reg(pour["net"])
    if routes is not None:
        for route in routes:
            _reg(route["net"])
    if buses is not None:
        for bus in buses:
            for nname in bus["nets"]:
                _reg(nname)
    return net_to_id


def _normalize_board(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize Contract 'board' geometry and layer count."""
    raw_board = raw.get("board", {})
    if raw_board is None:
        raw_board = {}
    if not isinstance(raw_board, dict):
        raise ValueError("Contract 'board' must be an object")

    ox, oy = _parse_xy_entry(raw_board.get("origin_mm", [0.0, 0.0]), "board.origin_mm")

    raw_outline = raw_board.get("outline", "rect")
    if not isinstance(raw_outline, str):
        raise ValueError("Contract 'board.outline' must be a string")
    outline_norm = raw_outline.strip().lower()
    if outline_norm in ("poly", "polygon"):
        outline = "poly"
    elif outline_norm == "rect":
        outline = "rect"
    else:
        raise ValueError(f"Invalid 'board.outline': {raw_outline!r} (expected 'rect' or 'poly')")

    raw_outline_pts = raw_board.get("outline_points_mm", [])
    if raw_outline_pts is None:
        raw_outline_pts = []
    if not isinstance(raw_outline_pts, list):
        raise ValueError("Contract 'board.outline_points_mm' must be a list")
    outline_points = [_parse_xy_entry(pt, f"board.outline_points_mm[{idx}]") for idx, pt in enumerate(raw_outline_pts)]
    if outline == "poly" and len(outline_points) < 3:
        raise ValueError("Contract 'board.outline_points_mm' requires >= 3 points when outline is 'poly'")

    if "width_mm" in raw_board and raw_board["width_mm"] is not None:
        width_mm = _require_positive_float(raw_board["width_mm"], "board.width_mm")
    elif outline == "poly" and outline_points:
        xs = [p[0] for p in outline_points]
        width_mm = max(xs) - min(xs)
        if width_mm <= 0.0:
            raise ValueError("Polygonal board outline has zero width")
    else:
        width_mm = 100.0

    if "height_mm" in raw_board and raw_board["height_mm"] is not None:
        height_mm = _require_positive_float(raw_board["height_mm"], "board.height_mm")
    elif outline == "poly" and outline_points:
        ys = [p[1] for p in outline_points]
        height_mm = max(ys) - min(ys)
        if height_mm <= 0.0:
            raise ValueError("Polygonal board outline has zero height")
    else:
        height_mm = 80.0

    thickness_mm = _require_positive_float(raw_board.get("thickness_mm", 1.6), "board.thickness_mm")
    raw_layers = raw_board.get("layers", 2)
    if isinstance(raw_layers, bool) or not isinstance(raw_layers, int):
        raise ValueError(f"Contract 'board.layers' must be an integer, got {raw_layers!r}")
    if raw_layers not in (1, 2, 4, 6):
        raise ValueError(f"Contract 'board.layers' must be 1, 2, 4, or 6, got {raw_layers}")

    center_on_sheet = _normalize_bool(raw_board.get("center_on_sheet", True), True, "board.center_on_sheet")
    raw_paper = raw_board.get("paper")
    paper: str | None = None
    if raw_paper is not None:
        if not isinstance(raw_paper, str) or raw_paper.strip().upper() not in VALID_SHEET_NAMES:
            raise ValueError(
                f"Contract 'board.paper' must be one of {sorted(VALID_SHEET_NAMES)}, got {raw_paper!r}"
            )
        paper = raw_paper.strip().upper()

    return {
        "width_mm": _rf(width_mm),
        "height_mm": _rf(height_mm),
        "origin_mm": [_rf(ox), _rf(oy)],
        "thickness_mm": _rf(thickness_mm),
        "layers": raw_layers,
        "outline": outline,
        "outline_points_mm": [[_rf(px), _rf(py)] for px, py in outline_points],
        "center_on_sheet": center_on_sheet,
        "paper": paper or _select_pcb_sheet_name(width_mm, height_mm),
    }


def _select_pcb_sheet_name(width_mm: float, height_mm: float) -> str:
    """Choose the smallest standard landscape sheet that comfortably fits the board + antenna margin."""
    for name, pw, ph in SHEET_SIZES_MM:
        # Leave >= 20mm horizontal margin each side, >= 35mm top (antenna protrusion) and >= 25mm bottom margin
        if width_mm <= pw - 40.0 and height_mm <= ph - 60.0:
            return name
    return "A1"


def _compute_sheet_centering_offset(board: dict[str, Any]) -> tuple[float, float]:
    """Compute idempotent (dx, dy) centering offset if board.center_on_sheet is active and origin is at (0, 0)."""
    if not board.get("center_on_sheet", True):
        return 0.0, 0.0
    ox, oy = board["origin_mm"]
    if abs(ox) > 1e-6 or abs(oy) > 1e-6:
        return 0.0, 0.0
    if board["outline"] == "poly" and board["outline_points_mm"]:
        min_x = min(pt[0] for pt in board["outline_points_mm"])
        min_y = min(pt[1] for pt in board["outline_points_mm"])
        if abs(min_x) > 1.0 or abs(min_y) > 1.0:
            return 0.0, 0.0

    paper_name = str(board.get("paper") or "A4").upper()
    pw, ph = 297.0, 210.0
    for name, sw, sh in SHEET_SIZES_MM:
        if name == paper_name:
            pw, ph = sw, sh
            break
    w = float(board["width_mm"])
    h = float(board["height_mm"])
    dx = _rf(max(20.0, round((pw - w) / 2.0)))
    dy = _rf(max(35.0, round((ph - h) / 2.0)))
    return dx, dy


def _apply_board_origin_shift(
    dx: float,
    dy: float,
    *,
    board: dict[str, Any],
    components: list[dict[str, Any]],
    mounting_holes: list[dict[str, Any]],
    keepouts: list[dict[str, Any]],
    pours: list[dict[str, Any]],
    routes: list[dict[str, Any]] | None,
    buses: list[dict[str, Any]] | None,
) -> None:
    """Shift all board-local coordinates uniformly by (dx, dy) once during normalization."""
    if abs(dx) <= 1e-9 and abs(dy) <= 1e-9:
        return
    board["origin_mm"] = [_rf(board["origin_mm"][0] + dx), _rf(board["origin_mm"][1] + dy)]
    if board["outline_points_mm"]:
        board["outline_points_mm"] = [[_rf(px + dx), _rf(py + dy)] for px, py in board["outline_points_mm"]]
    for comp in components:
        comp["x_mm"] = _rf(comp["x_mm"] + dx)
        comp["y_mm"] = _rf(comp["y_mm"] + dy)
    for hole in mounting_holes:
        hole["x_mm"] = _rf(hole["x_mm"] + dx)
        hole["y_mm"] = _rf(hole["y_mm"] + dy)
    for ko in keepouts:
        ko["points_mm"] = [[_rf(px + dx), _rf(py + dy)] for px, py in ko["points_mm"]]
    for pour in pours:
        pour["points_mm"] = [[_rf(px + dx), _rf(py + dy)] for px, py in pour["points_mm"]]
    if routes is not None:
        for route in routes:
            route["points_mm"] = [[_rf(px + dx), _rf(py + dy)] for px, py in route["points_mm"]]
            for via in route.get("vias", []):
                via["x_mm"] = _rf(via["x_mm"] + dx)
                via["y_mm"] = _rf(via["y_mm"] + dy)
    if buses is not None:
        for bus in buses:
            if bus.get("waypoints_mm") is not None:
                bus["waypoints_mm"] = [[_rf(px + dx), _rf(py + dy)] for px, py in bus["waypoints_mm"]]


def _normalize_netclasses(raw: dict[str, Any]) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Validate and normalize Contract 'netclasses' and reverse 'net_to_class' map."""
    raw_netclasses = raw.get("netclasses", {})
    if raw_netclasses is None:
        raw_netclasses = {}
    if not isinstance(raw_netclasses, dict):
        raise ValueError("Contract 'netclasses' must be an object")
    netclasses: dict[str, list[str]] = {}
    net_to_class: dict[str, str] = {}
    for nc_name, net_list in raw_netclasses.items():
        if not isinstance(nc_name, str) or nc_name not in CANONICAL_NETCLASS_SET:
            raise ValueError(f"Non-canonical NetClass {nc_name!r}; allowed: {', '.join(CANONICAL_NETCLASSES)}")
        if not isinstance(net_list, list):
            raise ValueError(f"NetClass '{nc_name}' value must be a list of net names")
        cleaned_nets: list[str] = []
        for idx, net_item in enumerate(net_list):
            if not isinstance(net_item, str) or not net_item.strip():
                raise ValueError(f"NetClass '{nc_name}' entry[{idx}] must be a non-empty string")
            nname = net_item.strip()
            if nname not in cleaned_nets:
                cleaned_nets.append(nname)
            net_to_class[nname] = nc_name
        netclasses[nc_name] = cleaned_nets
    return netclasses, net_to_class


def _normalize_single_component(comp: Any, idx: int, used_refs: set[str]) -> dict[str, Any]:
    """Validate and normalize one Contract component entry."""
    if not isinstance(comp, dict):
        raise ValueError(f"Contract 'components[{idx}]' must be an object")
    raw_ref = comp.get("ref")
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise ValueError(f"Contract 'components[{idx}].ref' must be a non-empty string")
    ref = raw_ref.strip()
    if ref in used_refs:
        raise ValueError(f"Duplicate component reference '{ref}'")
    used_refs.add(ref)

    raw_val = comp.get("value", "")
    value = "" if raw_val is None else str(raw_val)
    raw_fp = comp.get("footprint", "")
    if raw_fp is None:
        raw_fp = ""
    if not isinstance(raw_fp, str):
        raise ValueError(f"Component '{ref}' footprint must be a string")
    footprint = raw_fp.strip()
    pins = _normalize_pins(comp.get("pins"), ref)

    raw_lib_id = comp.get("lib_id")
    if raw_lib_id is not None and (not isinstance(raw_lib_id, str) or not raw_lib_id.strip()):
        raise ValueError(f"Component '{ref}' lib_id must be a non-empty string when provided")
    lib_id = raw_lib_id.strip() if isinstance(raw_lib_id, str) else _infer_lib_id(ref, len(pins))

    x_mm = _require_finite_float(comp.get("x_mm", 0.0), f"components[{ref}].x_mm")
    y_mm = _require_finite_float(comp.get("y_mm", 0.0), f"components[{ref}].y_mm")
    rot_deg = _require_finite_float(comp.get("rot_deg", 0.0), f"components[{ref}].rot_deg")

    raw_layer = comp.get("layer", "F.Cu")
    if raw_layer not in ("F.Cu", "B.Cu"):
        raise ValueError(f"Component '{ref}' layer must be 'F.Cu' or 'B.Cu', got {raw_layer!r}")

    raw_dnp = comp.get("dnp", False)
    if not isinstance(raw_dnp, bool):
        raise ValueError(f"Component '{ref}' dnp must be a boolean")
    raw_locked = comp.get("locked", False)
    if not isinstance(raw_locked, bool):
        raise ValueError(f"Component '{ref}' locked must be a boolean")

    def _opt_str(key: str) -> str:
        val = comp.get(key, "")
        if val is not None and not isinstance(val, str):
            raise ValueError(f"Component '{ref}' {key} must be a string")
        return "" if val is None else val.strip()

    raw_sch_path = comp.get("sch_path")
    if raw_sch_path is not None and (not isinstance(raw_sch_path, str) or not raw_sch_path.strip()):
        raise ValueError(f"Component '{ref}' sch_path must be a non-empty string when provided")
    sch_path = raw_sch_path.strip() if isinstance(raw_sch_path, str) else ""

    raw_nc = comp.get("nc", [])
    if raw_nc is None:
        raw_nc = []
    if not isinstance(raw_nc, list):
        raise ValueError(f"Component '{ref}' nc must be a list of pin identifiers")
    nc_list: list[str] = []
    for nc_idx, nc_item in enumerate(raw_nc):
        if isinstance(nc_item, bool) or not isinstance(nc_item, (str, int)):
            raise ValueError(f"Component '{ref}' nc[{nc_idx}] must be a string or integer")
        nc_key = str(nc_item).strip()
        if not nc_key:
            raise ValueError(f"Component '{ref}' nc[{nc_idx}] must not be empty")
        if pins.get(nc_key):
            raise ValueError(f"Component '{ref}' pin '{nc_key}' is both connected to '{pins[nc_key]}' and listed in 'nc'")
        if nc_key not in nc_list:
            nc_list.append(nc_key)

    raw_jlc_rot = comp.get("jlcpcb_rot_offset")
    jlc_rot_offset: float | None = None
    if raw_jlc_rot is not None:
        jlc_rot_offset = _rf(_require_finite_float(raw_jlc_rot, f"components[{ref}].jlcpcb_rot_offset") % 360.0)

    comp_norm: dict[str, Any] = {
        "ref": ref, "value": value, "footprint": footprint, "lib_id": lib_id,
        "x_mm": _rf(x_mm), "y_mm": _rf(y_mm), "rot_deg": _rf(rot_deg % 360.0), "layer": raw_layer,
        "pins": pins, "dnp": raw_dnp, "locked": raw_locked,
        "lcsc": _opt_str("lcsc"), "mpn": _opt_str("mpn"), "datasheet": _opt_str("datasheet"), "nc": nc_list,
    }
    if sch_path:
        comp_norm["sch_path"] = sch_path
    if jlc_rot_offset is not None:
        comp_norm["jlcpcb_rot_offset"] = jlc_rot_offset
    return comp_norm


def _normalize_components(raw: dict[str, Any]) -> tuple[list[dict[str, Any]], set[str]]:
    """Validate and normalize Contract 'components' list."""
    raw_components = raw.get("components", [])
    if raw_components is None:
        raw_components = []
    if not isinstance(raw_components, list):
        raise ValueError("Contract 'components' must be a list")
    used_refs: set[str] = set()
    components = [_normalize_single_component(comp, idx, used_refs) for idx, comp in enumerate(raw_components)]
    return components, used_refs


def _normalize_single_mounting_hole(hole: Any, idx: int, used_refs: set[str], auto_hole_idx: int) -> tuple[dict[str, Any], int]:
    """Validate and normalize one Contract mounting_hole entry."""
    if isinstance(hole, (list, tuple)):
        hx, hy = _parse_xy_entry(hole, f"mounting_holes[{idx}]")
        hole_dict: dict[str, Any] = {"x_mm": hx, "y_mm": hy}
    elif isinstance(hole, dict):
        hole_dict = hole
    else:
        raise ValueError(f"Contract 'mounting_holes[{idx}]' must be an object or [x, y]")

    raw_href = hole_dict.get("ref")
    if raw_href is None or (isinstance(raw_href, str) and not raw_href.strip()):
        while f"H{auto_hole_idx}" in used_refs:
            auto_hole_idx += 1
        href = f"H{auto_hole_idx}"
        auto_hole_idx += 1
    elif isinstance(raw_href, str):
        href = raw_href.strip()
    else:
        raise ValueError(f"Contract 'mounting_holes[{idx}].ref' must be a string")
    if href in used_refs:
        raise ValueError(f"Duplicate reference '{href}' in mounting_holes")
    used_refs.add(href)

    if "x_mm" in hole_dict or "y_mm" in hole_dict:
        hx = _require_finite_float(hole_dict.get("x_mm"), f"mounting_holes[{href}].x_mm")
        hy = _require_finite_float(hole_dict.get("y_mm"), f"mounting_holes[{href}].y_mm")
    elif "x" in hole_dict and "y" in hole_dict:
        hx = _require_finite_float(hole_dict["x"], f"mounting_holes[{href}].x")
        hy = _require_finite_float(hole_dict["y"], f"mounting_holes[{href}].y")
    else:
        raise ValueError(f"Mounting hole '{href}' missing x_mm/y_mm")

    drill_mm = _require_positive_float(hole_dict.get("drill_mm", 3.2), f"mounting_holes[{href}].drill_mm")
    raw_net = hole_dict.get("net", "")
    hnet = "" if raw_net is None else str(raw_net).strip()
    raw_pad_mm = hole_dict.get("pad_mm")
    if raw_pad_mm is not None:
        pad_mm: float | None = _require_positive_float(raw_pad_mm, f"mounting_holes[{href}].pad_mm")
        if pad_mm < drill_mm or (hnet and pad_mm <= drill_mm):
            op = ">" if hnet else ">="
            raise ValueError(f"mounting_holes[{href}].pad_mm ({pad_mm}) must be {op} drill_mm ({drill_mm})")
    elif hnet:
        pad_mm = _rf(drill_mm + 2.4)
    else:
        pad_mm = None

    raw_hfp = hole_dict.get("footprint")
    if isinstance(raw_hfp, str) and raw_hfp.strip():
        hfp = raw_hfp.strip()
    else:
        suffix = "_Pad" if (hnet or (pad_mm is not None and pad_mm > drill_mm)) else ""
        hfp = f"MountingHole:MountingHole_{drill_mm:g}mm_M3{suffix}"

    hlayer = hole_dict.get("layer", "F.Cu")
    if hlayer not in ("F.Cu", "B.Cu"):
        raise ValueError(f"Mounting hole '{href}' layer must be 'F.Cu' or 'B.Cu'")
    hrot = _require_finite_float(hole_dict.get("rot_deg", 0.0), f"mounting_holes[{href}].rot_deg")
    raw_hlocked = hole_dict.get("locked", True)
    if not isinstance(raw_hlocked, bool):
        raise ValueError(f"Mounting hole '{href}' locked must be a boolean")
    raw_hval = hole_dict.get("value")
    hval = f"M{drill_mm:g}" if raw_hval is None or not str(raw_hval).strip() else str(raw_hval).strip()

    return {
        "ref": href, "value": hval, "footprint": hfp, "x_mm": _rf(hx), "y_mm": _rf(hy),
        "rot_deg": _rf(hrot % 360.0), "layer": hlayer, "drill_mm": _rf(drill_mm),
        "pad_mm": _rf(pad_mm) if pad_mm is not None else None, "net": hnet, "locked": raw_hlocked,
    }, auto_hole_idx


def _normalize_mounting_holes(raw: dict[str, Any], used_refs: set[str]) -> list[dict[str, Any]]:
    """Validate and normalize Contract 'mounting_holes' list."""
    raw_holes = raw.get("mounting_holes", [])
    if raw_holes is None:
        raw_holes = []
    if not isinstance(raw_holes, list):
        raise ValueError("Contract 'mounting_holes' must be a list")
    mounting_holes: list[dict[str, Any]] = []
    auto_hole_idx = 1
    for idx, hole in enumerate(raw_holes):
        norm_hole, auto_hole_idx = _normalize_single_mounting_hole(hole, idx, used_refs, auto_hole_idx)
        mounting_holes.append(norm_hole)
    return mounting_holes


def _normalize_single_keepout(ko: Any, idx: int, board_copper_layers: list[str]) -> dict[str, Any]:
    """Validate and normalize one Contract keepout polygon/rectangle entry."""
    if isinstance(ko, (list, tuple)) and len(ko) == 4:
        x1 = _require_finite_float(ko[0], f"keepouts[{idx - 1}][0]")
        y1 = _require_finite_float(ko[1], f"keepouts[{idx - 1}][1]")
        x2 = _require_finite_float(ko[2], f"keepouts[{idx - 1}][2]")
        y2 = _require_finite_float(ko[3], f"keepouts[{idx - 1}][3]")
        ko_dict: dict[str, Any] = {"points_mm": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]}
    elif isinstance(ko, dict):
        ko_dict = ko
    else:
        raise ValueError(f"Contract 'keepouts[{idx - 1}]' must be an object or [x1, y1, x2, y2]")

    if "points_mm" in ko_dict and ko_dict["points_mm"] is not None:
        pts_raw = ko_dict["points_mm"]
        if not isinstance(pts_raw, list) or len(pts_raw) < 3:
            raise ValueError(f"Keepout[{idx - 1}] 'points_mm' must have >= 3 points")
        pts = [_parse_xy_entry(p, f"keepouts[{idx - 1}].points_mm[{pi}]") for pi, p in enumerate(pts_raw)]
    elif all(k in ko_dict for k in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")):
        x1, y1 = _require_finite_float(ko_dict["x1_mm"], f"keepouts[{idx - 1}].x1_mm"), _require_finite_float(ko_dict["y1_mm"], f"keepouts[{idx - 1}].y1_mm")
        x2, y2 = _require_finite_float(ko_dict["x2_mm"], f"keepouts[{idx - 1}].x2_mm"), _require_finite_float(ko_dict["y2_mm"], f"keepouts[{idx - 1}].y2_mm")
        pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    elif all(k in ko_dict for k in ("min_x", "min_y", "max_x", "max_y")):
        x1, y1 = _require_finite_float(ko_dict["min_x"], f"keepouts[{idx - 1}].min_x"), _require_finite_float(ko_dict["min_y"], f"keepouts[{idx - 1}].min_y")
        x2, y2 = _require_finite_float(ko_dict["max_x"], f"keepouts[{idx - 1}].max_x"), _require_finite_float(ko_dict["max_y"], f"keepouts[{idx - 1}].max_y")
        pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    elif all(k in ko_dict for k in ("x_mm", "y_mm", "width_mm", "height_mm")):
        x1, y1 = _require_finite_float(ko_dict["x_mm"], f"keepouts[{idx - 1}].x_mm"), _require_finite_float(ko_dict["y_mm"], f"keepouts[{idx - 1}].y_mm")
        kw, kh = _require_positive_float(ko_dict["width_mm"], f"keepouts[{idx - 1}].width_mm"), _require_positive_float(ko_dict["height_mm"], f"keepouts[{idx - 1}].height_mm")
        pts = [(x1, y1), (x1 + kw, y1), (x1 + kw, y1 + kh), (x1, y1 + kh)]
    else:
        raise ValueError(f"Keepout[{idx - 1}] missing rectangle bounds or points_mm")

    raw_klayers = ko_dict.get("layers")
    if raw_klayers is None and "layer" in ko_dict:
        raw_klayers = [ko_dict["layer"]]
    if raw_klayers is None:
        klayers = list(board_copper_layers)
    elif isinstance(raw_klayers, list) and raw_klayers and all(isinstance(x, str) and x.strip() for x in raw_klayers):
        klayers = [x.strip() for x in raw_klayers]
    else:
        raise ValueError(f"Keepout[{idx - 1}] layers must be a non-empty list of strings")

    kname = str(ko_dict.get("name", f"KEEPOUT_{idx}")).strip() or f"KEEPOUT_{idx}"
    raw_disallow = ko_dict.get("disallow")
    if raw_disallow is None:
        disallow_set = set(_KEEPOUT_KEYS)
    elif isinstance(raw_disallow, list) and all(isinstance(d, str) for d in raw_disallow):
        disallow_set = {d.strip().lower() for d in raw_disallow}
        unknown_d = disallow_set - set(_KEEPOUT_KEYS)
        if unknown_d:
            raise ValueError(f"Keepout[{idx - 1}] unknown disallow keys: {sorted(unknown_d)}")
    else:
        raise ValueError(f"Keepout[{idx - 1}] disallow must be a list of strings")

    return {"name": kname, "layers": klayers, "points_mm": [[_rf(px), _rf(py)] for px, py in pts], "disallow": sorted(disallow_set)}


def _normalize_keepouts(raw: dict[str, Any], board_copper_layers: list[str]) -> list[dict[str, Any]]:
    """Validate and normalize Contract 'keepouts' list."""
    raw_keepouts = raw.get("keepouts", [])
    if raw_keepouts is None:
        raw_keepouts = []
    if not isinstance(raw_keepouts, list):
        raise ValueError("Contract 'keepouts' must be a list")
    return [_normalize_single_keepout(ko, idx, board_copper_layers) for idx, ko in enumerate(raw_keepouts, start=1)]


def _normalize_pours(raw: dict[str, Any], board: dict[str, Any], board_copper_layers: list[str]) -> list[dict[str, Any]]:
    """Validate and normalize Contract 'pours' copper zone definitions."""
    raw_pours = raw.get("pours", [])
    if raw_pours is None:
        raw_pours = []
    if not isinstance(raw_pours, list):
        raise ValueError("Contract 'pours' must be a list")

    if board["outline"] == "poly":
        default_pour_pts = [[_rf(px), _rf(py)] for px, py in board["outline_points_mm"]]
    else:
        bx0, by0 = board["origin_mm"]
        default_pour_pts = [
            [_rf(bx0), _rf(by0)], [_rf(bx0 + board["width_mm"]), _rf(by0)],
            [_rf(bx0 + board["width_mm"]), _rf(by0 + board["height_mm"])], [_rf(bx0), _rf(by0 + board["height_mm"])],
        ]

    pours: list[dict[str, Any]] = []
    for idx, pour in enumerate(raw_pours):
        if not isinstance(pour, dict):
            raise ValueError(f"Contract 'pours[{idx}]' must be an object")
        raw_pnet, raw_player = pour.get("net"), pour.get("layer")
        if not isinstance(raw_pnet, str) or not raw_pnet.strip():
            raise ValueError(f"Contract 'pours[{idx}].net' must be a non-empty string")
        if not isinstance(raw_player, str) or not raw_player.strip():
            raise ValueError(f"Contract 'pours[{idx}].layer' must be a non-empty string")
        pnet, player = raw_pnet.strip(), raw_player.strip()
        if player not in board_copper_layers:
            raise ValueError(
                f"Contract 'pours[{idx}].layer' ({player!r}) invalid for {board['layers']}-layer board; "
                f"allowed: {', '.join(board_copper_layers)}"
            )
        raw_prio = pour.get("priority", 0)
        if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or raw_prio < 0:
            raise ValueError(f"Contract 'pours[{idx}].priority' must be a non-negative integer, got {raw_prio!r}")
        auto_island = _normalize_bool(pour.get("auto_island", False), False, f"pours[{idx}].auto_island")
        background = _normalize_bool(pour.get("background", False), False, f"pours[{idx}].background")
        keepout_margin_mm = _rf(
            _require_positive_float(pour.get("keepout_margin_mm", 0.35), f"pours[{idx}].keepout_margin_mm")
        )
        raw_ppts = pour.get("points_mm")
        if raw_ppts is None:
            ppts = [] if auto_island else [list(pt) for pt in default_pour_pts]
        else:
            if not isinstance(raw_ppts, list) or len(raw_ppts) < 3:
                raise ValueError(f"Contract 'pours[{idx}].points_mm' must have >= 3 points")
            ppts = [[_rf(px), _rf(py)] for px, py in (_parse_xy_entry(pt, f"pours[{idx}].points_mm[{pi}]") for pi, pt in enumerate(raw_ppts))]
        entry_out: dict[str, Any] = {
            "net": pnet, "layer": player,
            "clearance_mm": _rf(_require_positive_float(pour.get("clearance_mm", 0.3), f"pours[{idx}].clearance_mm")),
            "priority": raw_prio,
            "min_thickness_mm": _rf(_require_positive_float(pour.get("min_thickness_mm", 0.25), f"pours[{idx}].min_thickness_mm")),
            "thermal_gap_mm": _rf(_require_positive_float(pour.get("thermal_gap_mm", 0.5), f"pours[{idx}].thermal_gap_mm")),
            "thermal_bridge_width_mm": _rf(_require_positive_float(pour.get("thermal_bridge_width_mm", 0.5), f"pours[{idx}].thermal_bridge_width_mm")),
            "force": _normalize_bool(pour.get("force", False), False, f"pours[{idx}].force"),
            "points_mm": ppts,
        }
        if auto_island or background or pour.get("keepout_margin_mm") is not None:
            entry_out["auto_island"] = auto_island
            entry_out["background"] = background
            entry_out["keepout_margin_mm"] = keepout_margin_mm
        pours.append(entry_out)
    return pours


def _normalize_fab(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and normalize optional Contract 'fab' stackup/impedance configuration."""
    raw_fab = raw.get("fab")
    if raw_fab is None:
        return None
    if not isinstance(raw_fab, dict):
        raise ValueError("Contract 'fab' must be an object")
    fab: dict[str, Any] = {}
    if raw_fab.get("mode") is not None:
        if not isinstance(raw_fab["mode"], str) or not raw_fab["mode"].strip():
            raise ValueError("Contract 'fab.mode' must be a non-empty string")
        fab["mode"] = raw_fab["mode"].strip().lower()
    if raw_fab.get("stackup") is not None:
        if not isinstance(raw_fab["stackup"], str) or not raw_fab["stackup"].strip():
            raise ValueError("Contract 'fab.stackup' must be a non-empty string")
        fab["stackup"] = raw_fab["stackup"].strip()
    for pos_k in ("power_current_a", "temp_rise_c", "copper_oz", "inner_copper_oz", "max_current_density_a_mm2"):
        if raw_fab.get(pos_k) is not None:
            fab[pos_k] = _rf(_require_positive_float(raw_fab[pos_k], f"fab.{pos_k}"))
    if raw_fab.get("rail_currents_a") is not None:
        raw_rc = raw_fab["rail_currents_a"]
        if not isinstance(raw_rc, dict):
            raise ValueError("Contract 'fab.rail_currents_a' must be an object mapping net names to positive amps")
        rc_out: dict[str, float] = {}
        for rname, ramps in raw_rc.items():
            if not isinstance(rname, str) or not rname.strip():
                raise ValueError(f"Contract 'fab.rail_currents_a' keys must be non-empty net names, got {rname!r}")
            rc_out[rname.strip()] = _rf(_require_positive_float(ramps, f"fab.rail_currents_a.{rname.strip()}"))
        fab["rail_currents_a"] = rc_out
    if raw_fab.get("impedance") is not None:
        raw_imp = raw_fab["impedance"]
        if not isinstance(raw_imp, dict):
            raise ValueError("Contract 'fab.impedance' must be an object")
        imp_out: dict[str, Any] = {}
        for pos_k in ("z0_ohm", "zdiff_ohm", "gap_mm", "coplanar_gap_mm"):
            if raw_imp.get(pos_k) is not None:
                imp_out[pos_k] = _rf(_require_positive_float(raw_imp[pos_k], f"fab.impedance.{pos_k}"))
        if raw_imp.get("mode") is not None:
            imode = str(raw_imp["mode"]).strip().lower()
            if imode not in ("microstrip", "cpwg"):
                raise ValueError(f"Contract 'fab.impedance.mode' must be 'microstrip' or 'cpwg', got {imode!r}")
            imp_out["mode"] = imode
        if raw_imp.get("solder_mask_thickness_mm") is not None:
            tsm = _require_finite_float(raw_imp["solder_mask_thickness_mm"], "fab.impedance.solder_mask_thickness_mm")
            if tsm < 0.0:
                raise ValueError("Contract 'fab.impedance.solder_mask_thickness_mm' must be >= 0")
            imp_out["solder_mask_thickness_mm"] = _rf(tsm)
        if raw_imp.get("solder_mask_er") is not None:
            ersm = _require_finite_float(raw_imp["solder_mask_er"], "fab.impedance.solder_mask_er")
            if ersm < 1.0:
                raise ValueError("Contract 'fab.impedance.solder_mask_er' must be >= 1.0")
            imp_out["solder_mask_er"] = _rf(ersm)
        fab["impedance"] = imp_out
    return fab


def _normalize_fab_and_pours(
    raw: dict[str, Any], board: dict[str, Any], board_copper_layers: list[str]
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Validate and normalize Contract 'fab' and 'pours' sections."""
    return _normalize_fab(raw), _normalize_pours(raw, board, board_copper_layers)


def _normalize_schematic(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Validate optional 'schematic' config (multipage: bool | 'auto')."""
    sc = raw.get("schematic")
    if sc is None:
        return None
    if not isinstance(sc, dict):
        raise ValueError("Contract 'schematic' must be an object")
    out: dict[str, Any] = {}
    mp = sc.get("multipage")
    if mp is not None:
        if isinstance(mp, bool):
            out["multipage"] = mp
        elif isinstance(mp, str) and mp.strip().lower() == "auto":
            out["multipage"] = "auto"
        else:
            raise ValueError(f"Contract 'schematic.multipage' must be bool or 'auto', got {mp!r}")
    return out or None


def _normalize_verification(raw: dict[str, Any], normalized_out: dict[str, Any]) -> None:
    """Attach optional 'verification', 'schematic', 'source_of_truth', and 'source_schematic' fields."""
    if "verification" in raw and raw["verification"] is not None:
        normalized_out["verification"] = raw["verification"]
    sch_cfg = _normalize_schematic(raw)
    if sch_cfg is not None:
        normalized_out["schematic"] = sch_cfg
    if raw.get("source_of_truth"):
        sot = str(raw["source_of_truth"]).strip().lower()
        if sot not in ("contract", "schematic"):
            raise ValueError(f"Invalid 'source_of_truth': {raw['source_of_truth']!r} (expected 'contract' or 'schematic')")
        normalized_out["source_of_truth"] = sot
    if raw.get("source_schematic"):
        normalized_out["source_schematic"] = str(raw["source_schematic"]).strip()


def _normalize_length_groups(raw_groups: Any) -> list[dict[str, Any]]:
    """Validate optional experimental DDR3 byte-lane length_groups."""
    if not isinstance(raw_groups, list):
        raise ValueError("Contract 'length_groups' must be a list of objects")
    out: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for idx, item in enumerate(raw_groups):
        if not isinstance(item, dict):
            raise ValueError(f"length_groups[{idx}] must be an object")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError(f"length_groups[{idx}].name must be a non-empty string")
        if name in seen_names:
            raise ValueError(f"Duplicate length_groups name: {name!r}")
        seen_names.add(name)
        ref_net = str(item.get("reference_net") or "").strip()
        if not ref_net:
            raise ValueError(f"length_groups[{idx}].reference_net must be a non-empty string")
        raw_members = item.get("members")
        if not isinstance(raw_members, list) or not raw_members:
            raise ValueError(f"length_groups[{idx}].members must be a non-empty list of net names")
        members: list[str] = []
        for m in raw_members:
            ms = str(m or "").strip()
            if not ms:
                raise ValueError(f"length_groups[{idx}].members entries must be non-empty strings")
            if ms not in members:
                members.append(ms)
        tol = item.get("tolerance_mm", 0.25)
        if isinstance(tol, bool) or not isinstance(tol, (int, float)) or not math.isfinite(float(tol)) or float(tol) <= 0.0:
            raise ValueError(f"length_groups[{idx}].tolerance_mm must be a positive finite number")
        min_amp = item.get("min_amplitude_mm", 0.40)
        if (
            isinstance(min_amp, bool)
            or not isinstance(min_amp, (int, float))
            or not math.isfinite(float(min_amp))
            or float(min_amp) <= 0.0
        ):
            raise ValueError(f"length_groups[{idx}].min_amplitude_mm must be a positive finite number")
        pkg_raw = item.get("package_delay_mm")
        pkg_delay: dict[str, float] = {}
        if pkg_raw is not None:
            if not isinstance(pkg_raw, dict):
                raise ValueError(f"length_groups[{idx}].package_delay_mm must be an object mapping net -> mm")
            for k, v in pkg_raw.items():
                ks = str(k or "").strip()
                if not ks:
                    raise ValueError(f"length_groups[{idx}].package_delay_mm keys must be non-empty strings")
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) or float(v) < 0.0:
                    raise ValueError(f"length_groups[{idx}].package_delay_mm[{ks!r}] must be a non-negative finite number")
                pkg_delay[ks] = round(float(v), 4)
        out.append({
            "name": name,
            "reference_net": ref_net,
            "members": members,
            "tolerance_mm": round(float(tol), 4),
            "min_amplitude_mm": round(float(min_amp), 4),
            "package_delay_mm": pkg_delay,
        })
    return out


def validate_and_normalize_contract(
    raw: Any,
    default_project: str = "board",
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate and normalize a JSON Hardware Contract dictionary (supporting `includes`)."""
    if not isinstance(raw, dict):
        raise ValueError("Hardware contract root must be a JSON object")
    raw = _load_and_merge_includes(raw, base_dir)

    if "project" in raw and raw["project"] is not None:
        if not isinstance(raw["project"], str) or not raw["project"].strip():
            raise ValueError("Contract 'project' must be a non-empty string")
        project = raw["project"].strip()
    else:
        project = default_project.strip() or "board"
    project_stem = _sanitize_stem(project)

    board = _normalize_board(raw)
    board_copper_layers = _copper_layer_names(board["layers"])
    netclasses, net_to_class = _normalize_netclasses(raw)
    components, used_refs = _normalize_components(raw)
    mounting_holes = _normalize_mounting_holes(raw, used_refs)
    keepouts = _normalize_keepouts(raw, board_copper_layers)
    fab, pours = _normalize_fab_and_pours(raw, board, board_copper_layers)

    is_single_sided = (board["layers"] == 1) or (fab is not None and fab.get("mode") == "diy-water-wash")
    routing = _normalize_routing(raw["routing"], board_copper_layers, is_single_sided) if raw.get("routing") is not None else None
    routes = _normalize_routes(raw["routes"], board_copper_layers, is_single_sided) if raw.get("routes") is not None else None
    buses = _normalize_buses(raw["buses"], board_copper_layers, is_single_sided) if raw.get("buses") is not None else None

    # Idempotent one-time centering onto the drawing sheet when origin_mm is [0, 0] and center_on_sheet=True.
    shift_dx, shift_dy = _compute_sheet_centering_offset(board)
    _apply_board_origin_shift(
        shift_dx,
        shift_dy,
        board=board,
        components=components,
        mounting_holes=mounting_holes,
        keepouts=keepouts,
        pours=pours,
        routes=routes,
        buses=buses,
    )

    net_to_id = _build_net_to_id_registry(netclasses, components, mounting_holes, pours, routes, buses)
    normalized_out: dict[str, Any] = {
        "project": project, "project_stem": project_stem, "board": board,
        "netclasses": netclasses, "net_to_class": net_to_class, "net_to_id": net_to_id,
        "components": components, "mounting_holes": mounting_holes,
        "keepouts": keepouts, "pours": pours, "fab": fab,
    }
    if "placement" in raw and raw["placement"] is not None:
        normalized_out["placement"] = _normalize_placement(raw["placement"])
    if routing is not None:
        normalized_out["routing"] = routing
    if routes is not None:
        normalized_out["routes"] = routes
    if buses is not None:
        normalized_out["buses"] = buses
    if raw.get("length_groups") is not None:
        normalized_out["length_groups"] = _normalize_length_groups(raw["length_groups"])
    _normalize_verification(raw, normalized_out)
    return normalized_out
