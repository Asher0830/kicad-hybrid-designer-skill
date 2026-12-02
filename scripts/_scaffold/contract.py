"""Hardware Contract validation, normalization, and shared constants."""

from __future__ import annotations

import re
import uuid
from typing import Any

from _sexp import QuotedStr

CANONICAL_NETCLASSES: tuple[str, ...] = (
    "DEFAULT",
    "POWER",
    "RF_50",
    "DIFF_PAIR",
    "USB_DIFF",
    "ETH_DIFF",
    "HS_CLK",
    "SPI",
    "LOGIC",
)
CANONICAL_NETCLASS_SET: frozenset[str] = frozenset(CANONICAL_NETCLASSES)

PLACEMENT_MODES: tuple[str, ...] = ("balanced", "zero-jumper", "compact")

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


def validate_and_normalize_contract(raw: Any, default_project: str = "board") -> dict[str, Any]:
    """Validate and normalize a JSON Hardware Contract dictionary."""
    if not isinstance(raw, dict):
        raise ValueError("Hardware contract root must be a JSON object")

    if "project" in raw and raw["project"] is not None:
        if not isinstance(raw["project"], str) or not raw["project"].strip():
            raise ValueError("Contract 'project' must be a non-empty string")
        project = raw["project"].strip()
    else:
        project = default_project.strip() or "board"
    project_stem = _sanitize_stem(project)

    raw_board = raw.get("board", {})
    if raw_board is None:
        raw_board = {}
    if not isinstance(raw_board, dict):
        raise ValueError("Contract 'board' must be an object")

    raw_origin = raw_board.get("origin_mm", [0.0, 0.0])
    ox, oy = _parse_xy_entry(raw_origin, "board.origin_mm")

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
    outline_points = [
        _parse_xy_entry(pt, f"board.outline_points_mm[{idx}]")
        for idx, pt in enumerate(raw_outline_pts)
    ]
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

    board = {
        "width_mm": _rf(width_mm),
        "height_mm": _rf(height_mm),
        "origin_mm": [_rf(ox), _rf(oy)],
        "thickness_mm": _rf(thickness_mm),
        "layers": raw_layers,
        "outline": outline,
        "outline_points_mm": [[_rf(px), _rf(py)] for px, py in outline_points],
    }

    raw_netclasses = raw.get("netclasses", {})
    if raw_netclasses is None:
        raw_netclasses = {}
    if not isinstance(raw_netclasses, dict):
        raise ValueError("Contract 'netclasses' must be an object")
    netclasses: dict[str, list[str]] = {}
    net_to_class: dict[str, str] = {}
    for nc_name, net_list in raw_netclasses.items():
        if not isinstance(nc_name, str) or nc_name not in CANONICAL_NETCLASS_SET:
            raise ValueError(
                f"Non-canonical NetClass {nc_name!r}; allowed: {', '.join(CANONICAL_NETCLASSES)}"
            )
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

    raw_components = raw.get("components", [])
    if raw_components is None:
        raw_components = []
    if not isinstance(raw_components, list):
        raise ValueError("Contract 'components' must be a list")

    used_refs: set[str] = set()
    components: list[dict[str, Any]] = []
    for idx, comp in enumerate(raw_components):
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

        raw_lcsc = comp.get("lcsc", "")
        if raw_lcsc is not None and not isinstance(raw_lcsc, str):
            raise ValueError(f"Component '{ref}' lcsc must be a string")
        lcsc = "" if raw_lcsc is None else raw_lcsc.strip()

        raw_mpn = comp.get("mpn", "")
        if raw_mpn is not None and not isinstance(raw_mpn, str):
            raise ValueError(f"Component '{ref}' mpn must be a string")
        mpn = "" if raw_mpn is None else raw_mpn.strip()

        raw_ds = comp.get("datasheet", "")
        if raw_ds is not None and not isinstance(raw_ds, str):
            raise ValueError(f"Component '{ref}' datasheet must be a string")
        datasheet = "" if raw_ds is None else raw_ds.strip()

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
                raise ValueError(
                    f"Component '{ref}' pin '{nc_key}' is both connected to '{pins[nc_key]}' and listed in 'nc'"
                )
            if nc_key not in nc_list:
                nc_list.append(nc_key)

        components.append(
            {
                "ref": ref,
                "value": value,
                "footprint": footprint,
                "lib_id": lib_id,
                "x_mm": _rf(x_mm),
                "y_mm": _rf(y_mm),
                "rot_deg": _rf(rot_deg % 360.0),
                "layer": raw_layer,
                "pins": pins,
                "dnp": raw_dnp,
                "locked": raw_locked,
                "lcsc": lcsc,
                "mpn": mpn,
                "datasheet": datasheet,
                "nc": nc_list,
            }
        )

    raw_holes = raw.get("mounting_holes", [])
    if raw_holes is None:
        raw_holes = []
    if not isinstance(raw_holes, list):
        raise ValueError("Contract 'mounting_holes' must be a list")

    mounting_holes: list[dict[str, Any]] = []
    auto_hole_idx = 1
    for idx, hole in enumerate(raw_holes):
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
                raise ValueError(
                    f"mounting_holes[{href}].pad_mm ({pad_mm}) must be {op} drill_mm ({drill_mm})"
                )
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

        mounting_holes.append(
            {
                "ref": href,
                "value": hval,
                "footprint": hfp,
                "x_mm": _rf(hx),
                "y_mm": _rf(hy),
                "rot_deg": _rf(hrot % 360.0),
                "layer": hlayer,
                "drill_mm": _rf(drill_mm),
                "pad_mm": _rf(pad_mm) if pad_mm is not None else None,
                "net": hnet,
                "locked": raw_hlocked,
            }
        )

    board_copper_layers = _copper_layer_names(board["layers"])
    raw_keepouts = raw.get("keepouts", [])
    if raw_keepouts is None:
        raw_keepouts = []
    if not isinstance(raw_keepouts, list):
        raise ValueError("Contract 'keepouts' must be a list")

    keepouts: list[dict[str, Any]] = []
    for idx, ko in enumerate(raw_keepouts, start=1):
        if isinstance(ko, (list, tuple)) and len(ko) == 4:
            x1 = _require_finite_float(ko[0], f"keepouts[{idx - 1}][0]")
            y1 = _require_finite_float(ko[1], f"keepouts[{idx - 1}][1]")
            x2 = _require_finite_float(ko[2], f"keepouts[{idx - 1}][2]")
            y2 = _require_finite_float(ko[3], f"keepouts[{idx - 1}][3]")
            ko_dict: dict[str, Any] = {
                "points_mm": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]],
            }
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
            x1 = _require_finite_float(ko_dict["x1_mm"], f"keepouts[{idx - 1}].x1_mm")
            y1 = _require_finite_float(ko_dict["y1_mm"], f"keepouts[{idx - 1}].y1_mm")
            x2 = _require_finite_float(ko_dict["x2_mm"], f"keepouts[{idx - 1}].x2_mm")
            y2 = _require_finite_float(ko_dict["y2_mm"], f"keepouts[{idx - 1}].y2_mm")
            pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
        elif all(k in ko_dict for k in ("min_x", "min_y", "max_x", "max_y")):
            x1 = _require_finite_float(ko_dict["min_x"], f"keepouts[{idx - 1}].min_x")
            y1 = _require_finite_float(ko_dict["min_y"], f"keepouts[{idx - 1}].min_y")
            x2 = _require_finite_float(ko_dict["max_x"], f"keepouts[{idx - 1}].max_x")
            y2 = _require_finite_float(ko_dict["max_y"], f"keepouts[{idx - 1}].max_y")
            pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
        elif all(k in ko_dict for k in ("x_mm", "y_mm", "width_mm", "height_mm")):
            x1 = _require_finite_float(ko_dict["x_mm"], f"keepouts[{idx - 1}].x_mm")
            y1 = _require_finite_float(ko_dict["y_mm"], f"keepouts[{idx - 1}].y_mm")
            kw = _require_positive_float(ko_dict["width_mm"], f"keepouts[{idx - 1}].width_mm")
            kh = _require_positive_float(ko_dict["height_mm"], f"keepouts[{idx - 1}].height_mm")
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

        keepouts.append(
            {
                "name": kname,
                "layers": klayers,
                "points_mm": [[_rf(px), _rf(py)] for px, py in pts],
                "disallow": sorted(disallow_set),
            }
        )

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
            [_rf(bx0), _rf(by0)],
            [_rf(bx0 + board["width_mm"]), _rf(by0)],
            [_rf(bx0 + board["width_mm"]), _rf(by0 + board["height_mm"])],
            [_rf(bx0), _rf(by0 + board["height_mm"])],
        ]

    pours: list[dict[str, Any]] = []
    for idx, pour in enumerate(raw_pours):
        if not isinstance(pour, dict):
            raise ValueError(f"Contract 'pours[{idx}]' must be an object")
        raw_pnet = pour.get("net")
        if not isinstance(raw_pnet, str) or not raw_pnet.strip():
            raise ValueError(f"Contract 'pours[{idx}].net' must be a non-empty string")
        pnet = raw_pnet.strip()
        raw_player = pour.get("layer")
        if not isinstance(raw_player, str) or not raw_player.strip():
            raise ValueError(f"Contract 'pours[{idx}].layer' must be a non-empty string")
        player = raw_player.strip()
        if player not in board_copper_layers:
            raise ValueError(
                f"Contract 'pours[{idx}].layer' ({player!r}) invalid for {board['layers']}-layer board; "
                f"allowed: {', '.join(board_copper_layers)}"
            )

        pclearance = _require_positive_float(pour.get("clearance_mm", 0.3), f"pours[{idx}].clearance_mm")
        pmin_thick = _require_positive_float(pour.get("min_thickness_mm", 0.25), f"pours[{idx}].min_thickness_mm")
        ptgap = _require_positive_float(pour.get("thermal_gap_mm", 0.5), f"pours[{idx}].thermal_gap_mm")
        ptbridge = _require_positive_float(pour.get("thermal_bridge_width_mm", 0.5), f"pours[{idx}].thermal_bridge_width_mm")

        raw_prio = pour.get("priority", 0)
        if isinstance(raw_prio, bool) or not isinstance(raw_prio, int) or raw_prio < 0:
            raise ValueError(f"Contract 'pours[{idx}].priority' must be a non-negative integer, got {raw_prio!r}")

        raw_ppts = pour.get("points_mm")
        if raw_ppts is None:
            ppts = [list(pt) for pt in default_pour_pts]
        else:
            if not isinstance(raw_ppts, list) or len(raw_ppts) < 3:
                raise ValueError(f"Contract 'pours[{idx}].points_mm' must have >= 3 points")
            ppts = [
                [_rf(px), _rf(py)]
                for px, py in (_parse_xy_entry(pt, f"pours[{idx}].points_mm[{pi}]") for pi, pt in enumerate(raw_ppts))
            ]

        pours.append(
            {
                "net": pnet,
                "layer": player,
                "clearance_mm": _rf(pclearance),
                "priority": raw_prio,
                "min_thickness_mm": _rf(pmin_thick),
                "thermal_gap_mm": _rf(ptgap),
                "thermal_bridge_width_mm": _rf(ptbridge),
                "points_mm": ppts,
            }
        )

    raw_fab = raw.get("fab")
    fab: dict[str, Any] | None = None
    if raw_fab is not None:
        if not isinstance(raw_fab, dict):
            raise ValueError("Contract 'fab' must be an object")
        fab = {}
        if raw_fab.get("mode") is not None:
            if not isinstance(raw_fab["mode"], str) or not raw_fab["mode"].strip():
                raise ValueError("Contract 'fab.mode' must be a non-empty string")
            fab["mode"] = raw_fab["mode"].strip().lower()
        if raw_fab.get("stackup") is not None:
            if not isinstance(raw_fab["stackup"], str) or not raw_fab["stackup"].strip():
                raise ValueError("Contract 'fab.stackup' must be a non-empty string")
            fab["stackup"] = raw_fab["stackup"].strip()
        if raw_fab.get("power_current_a") is not None:
            fab["power_current_a"] = _rf(_require_positive_float(raw_fab["power_current_a"], "fab.power_current_a"))
        if raw_fab.get("temp_rise_c") is not None:
            fab["temp_rise_c"] = _rf(_require_positive_float(raw_fab["temp_rise_c"], "fab.temp_rise_c"))
        if raw_fab.get("copper_oz") is not None:
            fab["copper_oz"] = _rf(_require_positive_float(raw_fab["copper_oz"], "fab.copper_oz"))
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

    net_to_id: dict[str, int] = {"": 0}
    next_id = 1

    def _register_net(nname: str) -> None:
        nonlocal next_id
        if nname and nname not in net_to_id:
            net_to_id[nname] = next_id
            next_id += 1

    for nc_name in netclasses:
        for nname in netclasses[nc_name]:
            _register_net(nname)
    for comp in components:
        for pin_key in sorted(comp["pins"], key=_sort_pin_key):
            _register_net(comp["pins"][pin_key])
    for hole in mounting_holes:
        _register_net(hole["net"])
    for pour in pours:
        _register_net(pour["net"])

    normalized_out: dict[str, Any] = {
        "project": project,
        "project_stem": project_stem,
        "board": board,
        "netclasses": netclasses,
        "net_to_class": net_to_class,
        "net_to_id": net_to_id,
        "components": components,
        "mounting_holes": mounting_holes,
        "keepouts": keepouts,
        "pours": pours,
        "fab": fab,
    }
    if "placement" in raw and raw["placement"] is not None:
        normalized_out["placement"] = _normalize_placement(raw["placement"])
    for opt_key in ("routing", "routes", "buses", "verification"):
        if opt_key in raw and raw[opt_key] is not None:
            normalized_out[opt_key] = raw[opt_key]
    return normalized_out
