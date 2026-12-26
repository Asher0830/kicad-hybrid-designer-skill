"""KiCad .kicad_pcb, .kicad_sch, and .kicad_pro AST builders."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any

try:
    from .._kicad_env import kicad_format_profile
    from .._sexp import QuotedStr, dump_sexp, find_all_sub, find_sub, is_gnd_name, parse_sexp, parse_xy
except ImportError:
    from _kicad_env import kicad_format_profile
    from _sexp import QuotedStr, dump_sexp, find_all_sub, find_sub, is_gnd_name, parse_sexp, parse_xy

from .contract import (
    CANONICAL_NETCLASSES,
    SHEET_SIZES_MM,
    _KEEPOUT_KEYS,
    _rf,
    _sort_pin_key,
    new_uuid,
    validate_and_normalize_contract,
)
from .footprints import adapt_footprint_ast, build_parametric_footprint_ast, find_footprint_dirs, resolve_footprint_file
from .symbols import (
    build_pwr_flag_symbol_ast,
    find_symbol_dirs,
    load_library_symbol,
    make_pwr_flag_instance,
    resolve_component_pins_with_symbol,
)


def _build_pcb_setup_node(tenting_style: str) -> list[Any]:
    setup: list[Any] = [
        "setup",
        ["pad_to_mask_clearance", 0],
        ["allow_soldermask_bridges_in_footprints", "no"],
    ]
    if tenting_style == "k10":
        setup.append(["tenting", ["front", "yes"], ["back", "yes"]])
    elif tenting_style == "k9":
        setup.append(["tenting", "front", "back"])
    return setup


def _min_smd_pitch_from_fp_ast(fp_ast: list) -> float | None:
    """Return minimum center-to-center distance between SMD pads in a footprint AST."""
    pts: list[tuple[float, float]] = []
    for pad in find_all_sub(fp_ast, "pad"):
        ptype = str(pad[2]).strip().lower() if len(pad) >= 3 else ""
        if ptype != "smd":
            continue
        xy = parse_xy(find_sub(pad, "at"))
        if xy is not None:
            pts.append(xy)
    if len(pts) < 2:
        return None
    best = float("inf")
    for i in range(len(pts)):
        ax, ay = pts[i]
        for j in range(i + 1, len(pts)):
            bx, by = pts[j]
            d = math.hypot(bx - ax, by - ay)
            if d > 1e-4 and d < best:
                best = d
    return round(best, 4) if math.isfinite(best) else None


def _build_layers_node(layer_count: int) -> list:
    entries: list[Any] = ["layers", [0, QuotedStr("F.Cu"), "signal"]]
    if layer_count >= 4:
        inner_count = layer_count - 2
        for idx in range(1, inner_count + 1):
            entries.append([idx, QuotedStr(f"In{idx}.Cu"), "power"])
    entries.extend(
        [
            [31, QuotedStr("B.Cu"), "signal"],
            [36, QuotedStr("B.SilkS"), "user", QuotedStr("B.Silkscreen")],
            [37, QuotedStr("F.SilkS"), "user", QuotedStr("F.Silkscreen")],
            [38, QuotedStr("B.Mask"), "user"],
            [39, QuotedStr("F.Mask"), "user"],
            [40, QuotedStr("B.Paste"), "user"],
            [41, QuotedStr("F.Paste"), "user"],
            [44, QuotedStr("Edge.Cuts"), "user"],
            [46, QuotedStr("B.CrtYd"), "user", QuotedStr("B.Courtyard")],
            [47, QuotedStr("F.CrtYd"), "user", QuotedStr("F.Courtyard")],
            [48, QuotedStr("B.Fab"), "user"],
            [49, QuotedStr("F.Fab"), "user"],
        ]
    )
    return entries


def _emit_board_outline_and_nets(net_to_id, pcb, board):
    for net_name, net_id in sorted(net_to_id.items(), key=lambda kv: kv[1]):
        pcb.append(["net", net_id, QuotedStr(net_name)])

    if board["outline"] == "poly":
        pts_node: list[Any] = ["pts"]
        for px, py in board["outline_points_mm"]:
            pts_node.append(["xy", _rf(px), _rf(py)])
        pcb.append(
            [
                "gr_poly",
                pts_node,
                ["stroke", ["width", 0.1], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("Edge.Cuts")],
                ["uuid", new_uuid()],
            ]
        )
    else:
        ox, oy = board["origin_mm"]
        ex = _rf(ox + board["width_mm"])
        ey = _rf(oy + board["height_mm"])
        pcb.append(
            [
                "gr_rect",
                ["start", _rf(ox), _rf(oy)],
                ["end", ex, ey],
                ["stroke", ["width", 0.1], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("Edge.Cuts")],
                ["uuid", new_uuid()],
            ]
        )


def _emit_mounting_holes_and_keepouts(contract, _load_lib_ast, pcb, net_to_id):
    for hole in contract["mounting_holes"]:
        hole_pins = {"1": hole["net"]} if hole["net"] else {}
        base_ast = _load_lib_ast(hole["footprint"])
        if base_ast is None:
            base_ast = build_parametric_footprint_ast(
                hole["footprint"],
                hole_pins,
                is_mounting_hole=True,
                drill_mm=hole["drill_mm"],
                pad_mm=hole["pad_mm"],
            )
        pcb.append(
            adapt_footprint_ast(
                base_ast,
                fp_spec=hole["footprint"],
                ref=hole["ref"],
                value=hole["value"],
                x_mm=hole["x_mm"],
                y_mm=hole["y_mm"],
                rot_deg=hole["rot_deg"],
                layer=hole["layer"],
                pins=hole_pins,
                net_to_id=net_to_id,
                sch_uuid=None,
                dnp=False,
                locked=hole["locked"],
            )
        )

    for ko in contract["keepouts"]:
        disallow_set = set(ko["disallow"])
        ko_pts: list[Any] = ["pts"]
        for px, py in ko["points_mm"]:
            ko_pts.append(["xy", _rf(px), _rf(py)])
        ko_rules: list[Any] = ["keepout"]
        for key in _KEEPOUT_KEYS:
            ko_rules.append([key, "not_allowed" if key in disallow_set else "allowed"])
        zone_node: list[Any] = [
            "zone",
            ["net", 0],
            ["net_name", QuotedStr("")],
            ["name", QuotedStr(ko["name"])],
            ["layers", *(QuotedStr(ly) for ly in ko["layers"])],
            ["uuid", new_uuid()],
            ["hatch", "edge", 0.5],
            ["connect_pads", ["clearance", 0]],
            ["min_thickness", 0.25],
            ko_rules,
            ["polygon", ko_pts],
        ]
        pcb.append(zone_node)


def _emit_copper_pours(contract, board, min_board_smd_pitch, net_to_id, pcb):
    fab_mode = str((contract.get("fab") or {}).get("mode") or "").lower()
    is_fine_4l_hs = (
        int(board.get("layers", 2)) >= 4
        and fab_mode == "jlcpcb-4l-highspeed"
        and min_board_smd_pitch is not None
        and min_board_smd_pitch <= 0.50 + 1e-6
    )
    for pour in contract.get("pours", []):
        if pour.get("auto_island") and len(pour.get("points_mm") or ()) < 3:
            continue
        if is_fine_4l_hs and pour["layer"] == "F.Cu" and not bool(pour.get("force", False)):
            continue
        pnet = pour["net"]
        pnet_id = net_to_id.get(pnet, 0)
        ppts: list[Any] = ["pts"]
        for px, py in pour["points_mm"]:
            ppts.append(["xy", _rf(px), _rf(py)])
        pcb.append(
            [
                "zone",
                ["net", pnet_id],
                ["net_name", QuotedStr(pnet)],
                ["layer", QuotedStr(pour["layer"])],
                ["uuid", new_uuid()],
                ["hatch", "edge", 0.5],
                ["priority", pour["priority"]],
                ["connect_pads", ["clearance", pour["clearance_mm"]]],
                ["min_thickness", pour["min_thickness_mm"]],
                ["filled_areas_thickness", "no"],
                [
                    "fill",
                    ["thermal_gap", pour["thermal_gap_mm"]],
                    ["thermal_bridge_width", pour["thermal_bridge_width_mm"]],
                ],
                ["polygon", ppts],
            ]
        )


def build_kicad_pcb(
    contract: dict[str, Any],
    *,
    footprint_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
    sch_uuids: dict[str, str] | None = None,
    resolved_pins_by_ref: dict[str, dict[str, str]] | None = None,
) -> list:
    """Construct the complete KiCad 8/9/10 compatible .kicad_pcb S-expression AST."""
    board = contract["board"]
    net_to_id: dict[str, int] = contract["net_to_id"]
    search_dirs = [] if no_kicad_lib else (footprint_dirs if footprint_dirs is not None else find_footprint_dirs())
    lib_cache: dict[str, list | None] = {}

    def _load_lib_ast(fp_spec: str) -> list | None:
        if no_kicad_lib or not fp_spec:
            return None
        if fp_spec in lib_cache:
            return lib_cache[fp_spec]
        mod_path = resolve_footprint_file(fp_spec, search_dirs)
        if mod_path is None:
            lib_cache[fp_spec] = None
            return None
        try:
            parsed = parse_sexp(mod_path.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError):
            lib_cache[fp_spec] = None
            return None
        if not isinstance(parsed, list) or not parsed or parsed[0] != "footprint":
            lib_cache[fp_spec] = None
            return None
        lib_cache[fp_spec] = parsed
        return parsed

    fmt = kicad_format_profile()
    pcb_paper = str(board.get("paper") or "A4")
    pcb: list[Any] = [
        "kicad_pcb",
        ["version", fmt["pcb_version"]],
        ["generator", QuotedStr("scaffold_kicad")],
        ["generator_version", QuotedStr(fmt["generator_version"])],
        ["general", ["thickness", board["thickness_mm"]], ["legacy_teardrops", "no"]],
        ["paper", QuotedStr(pcb_paper)],
        _build_layers_node(board["layers"]),
        _build_pcb_setup_node(fmt["tenting_style"]),
    ]

    _emit_board_outline_and_nets(net_to_id, pcb, board)

    min_board_smd_pitch: float | None = None
    for comp in contract["components"]:
        fp_spec = comp["footprint"]
        comp_pins = (
            resolved_pins_by_ref.get(comp["ref"], comp["pins"])
            if resolved_pins_by_ref is not None
            else comp["pins"]
        )
        base_ast = _load_lib_ast(fp_spec)
        if base_ast is None:
            base_ast = build_parametric_footprint_ast(fp_spec, comp_pins)
        fp_pitch = _min_smd_pitch_from_fp_ast(base_ast)
        if fp_pitch is not None and (min_board_smd_pitch is None or fp_pitch < min_board_smd_pitch):
            min_board_smd_pitch = fp_pitch
        pcb.append(
            adapt_footprint_ast(
                base_ast,
                fp_spec=fp_spec,
                ref=comp["ref"],
                value=comp["value"],
                x_mm=comp["x_mm"],
                y_mm=comp["y_mm"],
                rot_deg=comp["rot_deg"],
                layer=comp["layer"],
                pins=comp_pins,
                net_to_id=net_to_id,
                sch_uuid=comp.get("sch_path") or (sch_uuids.get(comp["ref"]) if sch_uuids else None),
                dnp=comp["dnp"],
                locked=comp["locked"],
                lcsc=comp.get("lcsc", ""),
                mpn=comp.get("mpn", ""),
                datasheet=comp.get("datasheet", ""),
            )
        )

    _emit_mounting_holes_and_keepouts(contract, _load_lib_ast, pcb, net_to_id)

    _emit_copper_pours(contract, board, min_board_smd_pitch, net_to_id, pcb)

    return pcb


def _compute_symbol_pin_layout(pin_nums: list[str]) -> tuple[list[tuple[str, float, float, int]], float, float, float]:
    """Compute 2.54mm-grid pin positions (Y-UP symbol space) and bounding box."""
    n = len(pin_nums)
    if n == 0:
        return [], 2.54, 2.54, -2.54
    left_count = (n + 1) // 2
    right_count = n - left_count
    rows = max(left_count, right_count, 1)
    body_hw = 2.54 if n <= 2 else 5.08
    pin_offset = body_hw + 2.54

    top_y = 0.0 if rows == 1 else (rows // 2) * 2.54
    bottom_y = top_y - (rows - 1) * 2.54

    placements: list[tuple[str, float, float, int]] = []
    for idx, pnum in enumerate(pin_nums):
        if idx < left_count:
            py = _rf(top_y - idx * 2.54)
            placements.append((pnum, -pin_offset, py, 0))
        else:
            r_idx = idx - left_count
            py = _rf(top_y - r_idx * 2.54)
            placements.append((pnum, pin_offset, py, 180))

    rect_top = _rf(top_y + 2.54)
    rect_bottom = _rf(bottom_y - 2.54)
    return placements, body_hw, rect_top, rect_bottom


def _wire_and_label_for_pin(
    tip_x: float,
    tip_y: float,
    pin_rot: int,
    net_name: str,
    *,
    force_horizontal_left: bool = False,
    global_nets: set[str] | None = None,
) -> list[list]:
    if force_horizontal_left:
        lbl_x, lbl_y, lbl_rot, justify = _rf(tip_x - 2.54), tip_y, 180, "right"
    else:
        rot_norm = pin_rot % 360
        if rot_norm == 0:
            lbl_x, lbl_y, lbl_rot, justify = _rf(tip_x - 2.54), tip_y, 180, "right"
        elif rot_norm == 180:
            lbl_x, lbl_y, lbl_rot, justify = _rf(tip_x + 2.54), tip_y, 0, "left"
        elif rot_norm == 90:
            lbl_x, lbl_y, lbl_rot, justify = tip_x, _rf(tip_y + 2.54), 270, "right"
        else:  # 270 deg: pin points down from top tip -> extend wire upward
            lbl_x, lbl_y, lbl_rot, justify = tip_x, _rf(tip_y - 2.54), 90, "left"

    use_global = global_nets is None or net_name in global_nets
    if use_global:
        label_node: list[Any] = [
            "global_label",
            QuotedStr(net_name),
            ["shape", "passive"],
            ["at", lbl_x, lbl_y, lbl_rot],
            ["effects", ["font", ["size", 1.27, 1.27]], ["justify", justify]],
            ["uuid", new_uuid()],
            [
                "property",
                QuotedStr("Intersheetrefs"),
                QuotedStr("${INTERSHEET_REFS}"),
                ["at", 0, 0, 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
            ],
        ]
    else:
        label_node = [
            "label",
            QuotedStr(net_name),
            ["at", lbl_x, lbl_y, lbl_rot],
            ["effects", ["font", ["size", 1.27, 1.27]], ["justify", justify]],
            ["uuid", new_uuid()],
        ]

    return [
        [
            "wire",
            ["pts", ["xy", tip_x, tip_y], ["xy", lbl_x, lbl_y]],
            ["stroke", ["width", 0], ["type", "default"]],
            ["uuid", new_uuid()],
        ],
        label_node,
    ]


def _is_vertical_2pin_symbol(pin_records: list[dict[str, Any]]) -> bool:
    """Return True when a symbol has exactly 2 pins oriented vertically (90 and 270 deg)."""
    if len(pin_records) != 2:
        return False
    rots = {int(p.get("rot", 0)) % 360 for p in pin_records}
    return rots == {90, 270}


def _select_schematic_paper(max_x: float, max_y: float, *, has_right_bottom_content: bool = True) -> str:
    """Pick the smallest KiCad landscape sheet (A4->A3->A2->A1->A0) fitting content + border + title block."""
    # KiCad drawing frame margin is ~10mm on each edge; bottom-right title block is ~115mm x 35mm.
    margin_r = 18.0
    margin_b = 42.0 if has_right_bottom_content else 18.0
    for name, pw, ph in SHEET_SIZES_MM:
        if max_x <= pw - margin_r and max_y <= ph - margin_b:
            return name
    if max_x <= 1189.0 - margin_r and max_y <= 841.0 - margin_b:
        return "A0"
    return "A1"


def _resolve_unit_props_pose(
    sx: float,
    sy: float,
    r_top: float,
    r_bot: float,
    prop_poses: dict[str, tuple[float, float, int, bool]] | None,
    is_vert_2pin: bool,
) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
    if is_vert_2pin:
        ref_pose = [_rf(sx + 3.81), _rf(sy - 1.27), 0]
        val_pose = [_rf(sx + 3.81), _rf(sy + 1.27), 0]
    else:
        if prop_poses and "Reference" in prop_poses and prop_poses["Reference"][1] >= r_top - 0.1:
            rx, ry, rrot, _ = prop_poses["Reference"]
            ref_pose = [_rf(sx + rx), _rf(sy - ry), rrot]
        else:
            ref_pose = [sx, _rf(sy - (r_top + 2.54)), 0]
        if prop_poses and "Value" in prop_poses and prop_poses["Value"][1] <= r_bot + 0.1:
            vx, vy, vrot, _ = prop_poses["Value"]
            val_pose = [_rf(sx + vx), _rf(sy - vy), vrot]
        else:
            val_pose = [sx, _rf(sy - (r_bot - 2.54)), 0]

    ref_effects: list[Any] = ["effects", ["font", ["size", 1.27, 1.27]]]
    val_effects: list[Any] = ["effects", ["font", ["size", 1.27, 1.27]]]
    if is_vert_2pin:
        ref_effects.append(["justify", "left"])
        val_effects.append(["justify", "left"])
    return ref_pose, val_pose, ref_effects, val_effects


def _emit_sch_unit_instance(
    comp: dict[str, Any],
    unit_idx: int,
    unit_uuid: str,
    sx: float,
    sy: float,
    pin_records: list[dict[str, Any]],
    mapped_pins: dict[str, str],
    nc_set: set[str],
    prop_poses: dict[str, tuple[float, float, int, bool]] | None,
    r_top: float,
    r_bot: float,
    project: str,
    root_uuid: str,
    wires_and_labels: list[list],
    power_in_nets: set[str],
    power_out_nets: set[str],
    *,
    global_nets: set[str] | None = None,
    instance_path: str | None = None,
) -> tuple[list[Any], float, float]:
    """Build one schematic symbol instance (for single-unit or one unit of a multi-unit component)."""
    is_vert_2pin = _is_vertical_2pin_symbol(pin_records)
    ref_pose, val_pose, ref_effects, val_effects = _resolve_unit_props_pose(
        sx, sy, r_top, r_bot, prop_poses, is_vert_2pin
    )
    sym_inst: list[Any] = [
        "symbol",
        ["lib_id", QuotedStr(comp["lib_id"])],
        ["at", sx, sy, 0],
        ["unit", unit_idx],
        ["exclude_from_sim", "no"],
        ["in_bom", "yes"],
        ["on_board", "yes"],
        ["dnp", "yes" if comp["dnp"] else "no"],
        ["uuid", QuotedStr(unit_uuid)],
        ["property", QuotedStr("Reference"), QuotedStr(comp["ref"]), ["at", *ref_pose], ref_effects],
        ["property", QuotedStr("Value"), QuotedStr(comp["value"]), ["at", *val_pose], val_effects],
        [
            "property",
            QuotedStr("Footprint"),
            QuotedStr(comp["footprint"]),
            ["at", sx, sy, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
        [
            "property",
            QuotedStr("Datasheet"),
            QuotedStr(comp.get("datasheet", "")),
            ["at", sx, sy, 0],
            ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
        ],
    ]
    if comp.get("lcsc"):
        sym_inst.append(
            [
                "property",
                QuotedStr("LCSC"),
                QuotedStr(comp["lcsc"]),
                ["at", sx, sy, 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
            ]
        )
    if comp.get("mpn"):
        sym_inst.append(
            [
                "property",
                QuotedStr("MPN"),
                QuotedStr(comp["mpn"]),
                ["at", sx, sy, 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
            ]
        )

    max_x = sx
    max_y = sy + max(abs(r_top), abs(r_bot)) + 10.0
    for prec in pin_records:
        pnum = str(prec["number"])
        sym_inst.append(["pin", QuotedStr(pnum), ["uuid", new_uuid()]])
        tip_x = _rf(sx + prec["x"])
        tip_y = _rf(sy - prec["y"])
        max_x = max(max_x, tip_x + 22.0)
        max_y = max(max_y, tip_y + 10.0)
        elec = str(prec.get("elec_type", "passive"))
        net_name = "" if pnum in nc_set else mapped_pins.get(pnum, "")
        if net_name:
            if elec == "power_in":
                power_in_nets.add(net_name)
            elif elec == "power_out":
                power_out_nets.add(net_name)
            wires_and_labels.extend(
                _wire_and_label_for_pin(
                    tip_x,
                    tip_y,
                    int(prec["rot"]),
                    net_name,
                    force_horizontal_left=is_vert_2pin,
                    global_nets=global_nets,
                )
            )
        elif elec != "no_connect":
            wires_and_labels.append(["no_connect", ["at", tip_x, tip_y], ["uuid", new_uuid()]])

    sym_inst.append(
        [
            "instances",
            [
                "project",
                QuotedStr(project),
                [
                    "path",
                    QuotedStr(instance_path or f"/{root_uuid}"),
                    ["reference", QuotedStr(comp["ref"])],
                    ["unit", unit_idx],
                ],
            ],
        ]
    )
    return sym_inst, max_x, max_y


def _expand_placement_units(
    components: list[dict[str, Any]],
    official_syms: dict[str, dict[str, Any]],
    lib_layouts: dict[str, tuple[list[tuple[str, float, float, int]], float, float, float]],
    resolved_pins_by_ref: dict[str, dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Expand components (including multi-unit ICs) into major vs passive placement items."""
    major_items: list[dict[str, Any]] = []
    passive_items: list[dict[str, Any]] = []
    for comp in components:
        lid = comp["lib_id"]
        sym_info = official_syms.get(lid)
        if sym_info is not None:
            mapped_pins, mapped_nc, _ = resolve_component_pins_with_symbol(
                comp["pins"], comp.get("nc", []), sym_info
            )
            resolved_pins_by_ref[comp["ref"]] = mapped_pins
            total_pins = len(sym_info["pins"])
            prop_poses = sym_info["prop_poses"]
            unit_items = [
                {
                    "comp": comp,
                    "unit_idx": u_idx,
                    "pin_records": u_info["pins"],
                    "r_top": u_info["rect_top"],
                    "r_bot": u_info["rect_bottom"],
                    "r_left": u_info.get("rect_left", -5.08),
                    "r_right": u_info.get("rect_right", 5.08),
                    "prop_poses": prop_poses,
                    "mapped_pins": mapped_pins,
                    "nc_set": set(mapped_nc),
                }
                for u_idx, u_info in sorted(sym_info["units"].items())
            ]
        else:
            pin_placements, body_hw, r_top, r_bot = lib_layouts[lid]
            mapped_pins = dict(comp["pins"])
            mapped_nc = list(comp.get("nc", []))
            resolved_pins_by_ref[comp["ref"]] = mapped_pins
            total_pins = len(pin_placements)
            pin_records = [
                {"number": pnum, "elec_type": "passive", "x": px, "y": py, "rot": prot}
                for pnum, px, py, prot in pin_placements
            ]
            unit_items = [
                {
                    "comp": comp,
                    "unit_idx": 1,
                    "pin_records": pin_records,
                    "r_top": r_top,
                    "r_bot": r_bot,
                    "r_left": -(body_hw + 2.54),
                    "r_right": body_hw + 2.54,
                    "prop_poses": None,
                    "mapped_pins": mapped_pins,
                    "nc_set": set(mapped_nc),
                }
            ]
        target = passive_items if (total_pins <= 2 and len(unit_items) == 1) else major_items
        target.extend(unit_items)
    return major_items, passive_items


def _prepare_sch_symbols(
    components: list[dict[str, Any]],
    symbols_dirs: list[Path] | None,
    no_kicad_lib: bool,
) -> tuple[dict[str, dict[str, Any]], dict[str, tuple[list[tuple[str, float, float, int]], float, float, float]], dict[str, list[Any]], list[str], dict[Path, dict[str, list]], list[Path]]:
    """Load official KiCad symbols or build parametric fallbacks for all contract components."""
    search_sym_dirs = [] if no_kicad_lib else (symbols_dirs if symbols_dirs is not None else find_symbol_dirs())
    sym_file_cache: dict[Path, dict[str, list]] = {}
    lib_pins: dict[str, list[str]] = {}
    lib_ref_prefix: dict[str, str] = {}
    for comp in components:
        lid = comp["lib_id"]
        existing = lib_pins.setdefault(lid, [])
        for pnum in comp["pins"]:
            if pnum not in existing:
                existing.append(pnum)
        if lid not in lib_ref_prefix:
            m = re.match(r"^([A-Za-z]+)", comp["ref"])
            lib_ref_prefix[lid] = m.group(1) if m else "U"

    official_syms: dict[str, dict[str, Any]] = {}
    symbol_fallbacks: list[str] = []
    lib_layouts: dict[str, tuple[list[tuple[str, float, float, int]], float, float, float]] = {}
    lib_ast_by_id: dict[str, list[Any]] = {}

    for lid, raw_pin_list in lib_pins.items():
        if not no_kicad_lib and search_sym_dirs:
            sym_info, fb_reason = load_library_symbol(lid, search_sym_dirs, file_cache=sym_file_cache)
        else:
            sym_info, fb_reason = None, None
        if sym_info is not None:
            official_syms[lid] = sym_info
            lib_ast_by_id[lid] = sym_info["ast"]
            continue
        if fb_reason and not no_kicad_lib:
            symbol_fallbacks.append(f"{lid}: {fb_reason}")
        ordered_pins = sorted(raw_pin_list, key=_sort_pin_key)
        layout = _compute_symbol_pin_layout(ordered_pins)
        lib_layouts[lid] = layout
        pin_placements, body_hw, rect_top, rect_bottom = layout
        part_name = lid.split(":", 1)[-1]
        ref_prefix = lib_ref_prefix[lid]
        sym_def: list[Any] = [
            "symbol", QuotedStr(lid), ["pin_names", ["offset", 1.016]],
            ["exclude_from_sim", "no"], ["in_bom", "yes"], ["on_board", "yes"],
            ["property", QuotedStr("Reference"), QuotedStr(ref_prefix), ["at", 0, _rf(rect_top + 2.54), 0], ["effects", ["font", ["size", 1.27, 1.27]]]],
            ["property", QuotedStr("Value"), QuotedStr(part_name), ["at", 0, _rf(rect_bottom - 2.54), 0], ["effects", ["font", ["size", 1.27, 1.27]]]],
            ["property", QuotedStr("Footprint"), QuotedStr(""), ["at", 0, 0, 0], ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]]],
            ["property", QuotedStr("Datasheet"), QuotedStr(""), ["at", 0, 0, 0], ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]]],
            ["symbol", QuotedStr(f"{part_name}_0_1"), ["rectangle", ["start", -body_hw, rect_top], ["end", body_hw, rect_bottom], ["stroke", ["width", 0.254], ["type", "default"]], ["fill", ["type", "background"]]]],
        ]
        unit_graphics: list[Any] = ["symbol", QuotedStr(f"{part_name}_1_1")]
        for pnum, px, py, prot in pin_placements:
            unit_graphics.append([
                "pin", "passive", "line", ["at", px, py, prot], ["length", 2.54],
                ["name", QuotedStr(pnum), ["effects", ["font", ["size", 1.27, 1.27]]]],
                ["number", QuotedStr(pnum), ["effects", ["font", ["size", 1.27, 1.27]]]],
            ])
        sym_def.append(unit_graphics)
        lib_ast_by_id[lid] = sym_def
    return official_syms, lib_layouts, lib_ast_by_id, symbol_fallbacks, sym_file_cache, search_sym_dirs


def _emit_schematic_power_flags(
    pwr_nets_override, power_in_nets, power_out_nets, emit_pwr_flags, no_kicad_lib, official_syms, lib_symbols_node,
    search_sym_dirs, sym_file_cache, x_origin_mm, cur_y_mm, sch, project, root_uuid, instance_path,
    wires_and_labels, global_nets, max_content_x, max_content_y,
):
    undriven_pwr_nets = sorted(pwr_nets_override) if pwr_nets_override is not None else sorted(power_in_nets - power_out_nets)
    if emit_pwr_flags and undriven_pwr_nets and not no_kicad_lib:
        if "power:PWR_FLAG" not in official_syms:
            lib_symbols_node.append(build_pwr_flag_symbol_ast(search_sym_dirs, file_cache=sym_file_cache))
        for flg_idx, pnet in enumerate(undriven_pwr_nets, start=1):
            fx = _rf(x_origin_mm + (flg_idx - 1) * 25.4)
            fy = _rf(cur_y_mm + 5.08)
            sch.append(make_pwr_flag_instance(f"#FLG{flg_idx:02d}", fx, fy, project, root_uuid, instance_path=instance_path))
            wires_and_labels.extend(_wire_and_label_for_pin(fx, fy, 90, pnet, global_nets=global_nets))
            max_content_x = max(max_content_x, fx + 20.0)
            max_content_y = max(max_content_y, fy + 12.0)
    return max_content_x, max_content_y


def _build_kicad_sch_with_meta(
    contract: dict[str, Any],
    *,
    sch_uuids: dict[str, str] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
    root_uuid: str | None = None,
    instance_path: str | None = None,
    global_nets: set[str] | None = None,
    sheet_title: str | None = None,
    unit_filter: set[tuple[str, int]] | None = None,
    emit_pwr_flags: bool = True,
    pwr_nets_override: set[str] | None = None,
    include_sheet_instances: bool = True,
    preloaded_symbols: tuple[dict[str, dict[str, Any]], dict[str, tuple[list[tuple[str, float, float, int]], float, float, float]], dict[str, list[Any]], list[str], dict[Path, dict[str, list]], list[Path]] | None = None,
) -> tuple[list, dict[str, str], dict[str, dict[str, str]], list[str]]:
    """Construct .kicad_sch AST along with resolved pin maps and symbol fallback notes."""
    root_uuid = root_uuid or str(uuid.uuid4())
    project = contract["project"]
    components = contract["components"]
    ref_to_sch_uuid: dict[str, str] = dict(sch_uuids) if sch_uuids else {}

    if preloaded_symbols is not None:
        official_syms, lib_layouts, lib_ast_by_id, symbol_fallbacks, sym_file_cache, search_sym_dirs = preloaded_symbols
    else:
        official_syms, lib_layouts, lib_ast_by_id, symbol_fallbacks, sym_file_cache, search_sym_dirs = _prepare_sch_symbols(
            components, symbols_dirs, no_kicad_lib
        )

    resolved_pins_by_ref: dict[str, dict[str, str]] = {}
    major_items, passive_items = _expand_placement_units(
        components, official_syms, lib_layouts, resolved_pins_by_ref
    )
    if unit_filter is not None:
        major_items = [it for it in major_items if (it["comp"]["ref"], int(it["unit_idx"])) in unit_filter]
        passive_items = [it for it in passive_items if (it["comp"]["ref"], int(it["unit_idx"])) in unit_filter]
        used_lids = {it["comp"]["lib_id"] for it in major_items} | {it["comp"]["lib_id"] for it in passive_items}
        lib_symbols_node: list[Any] = ["lib_symbols", *(lib_ast_by_id[lid] for lid in lib_ast_by_id if lid in used_lids)]
    else:
        lib_symbols_node = ["lib_symbols", *lib_ast_by_id.values()]

    fmt = kicad_format_profile()
    paper_node: list[Any] = ["paper", QuotedStr("A4")]
    sch: list[Any] = [
        "kicad_sch",
        ["version", fmt["sch_version"]],
        ["generator", QuotedStr("eeschema")],
        ["generator_version", QuotedStr(fmt["generator_version"])],
        ["uuid", QuotedStr(root_uuid)],
        paper_node,
        ["title_block", ["title", QuotedStr(sheet_title or project)]],
        lib_symbols_node,
    ]

    x_origin_mm = 38.1
    cur_y_mm = 30.48
    wires_and_labels: list[list] = []
    power_in_nets: set[str] = set()
    power_out_nets: set[str] = set()
    zones: list[tuple[list[dict[str, Any]], int, float]] = []
    if major_items:
        max_x_span = max((it["r_right"] - it["r_left"]) for it in major_items)
        if max_x_span > 30.0:
            col_step = max(76.2, math.ceil((max_x_span + 45.72) / 2.54) * 2.54)
            major_cols = 2 if col_step > 140.0 else 3
        else:
            col_step = 76.2
            major_cols = 4 if len(major_items) <= 8 else 5
        zones.append((major_items, major_cols, _rf(col_step)))
    if passive_items:
        passive_cols = 6 if len(passive_items) <= 18 else (8 if len(passive_items) <= 40 else 10)
        zones.append((passive_items, passive_cols, 38.1))

    max_content_x = x_origin_mm + 40.0
    max_content_y = cur_y_mm + 20.0
    for zone_items, cols, col_step_mm in zones:
        row_x_start = x_origin_mm
        if col_step_mm > 80.0:
            row_x_start = _rf(max(x_origin_mm, math.ceil((max(it["r_right"] - it["r_left"] for it in zone_items) * 0.5 + 30.48) / 2.54) * 2.54))
        for row_start in range(0, len(zone_items), cols):
            row_items = zone_items[row_start : row_start + cols]
            max_top = max(float(it["r_top"]) for it in row_items)
            max_down = max(-float(it["r_bot"]) for it in row_items)
            row_center_y = _rf(cur_y_mm + math.ceil(max_top / 2.54) * 2.54)
            for col_idx, item in enumerate(row_items):
                comp = item["comp"]
                u_idx = int(item["unit_idx"])
                sx = _rf(row_x_start + col_idx * col_step_mm)
                sy = row_center_y
                unit_uuid = ref_to_sch_uuid.setdefault(comp["ref"], str(uuid.uuid4())) if u_idx == 1 else str(uuid.uuid4())
                sym_inst, item_mx, item_my = _emit_sch_unit_instance(
                    comp, u_idx, unit_uuid, sx, sy,
                    item["pin_records"], item["mapped_pins"], item["nc_set"],
                    item["prop_poses"], item["r_top"], item["r_bot"],
                    project, root_uuid, wires_and_labels, power_in_nets, power_out_nets,
                    global_nets=global_nets, instance_path=instance_path,
                )
                sch.append(sym_inst)
                max_content_x = max(max_content_x, item_mx, sx + col_step_mm * 0.45)
                max_content_y = max(max_content_y, item_my)
            row_pad = 12.7 if col_step_mm <= 40.0 else 20.32
            min_row = 20.32 if col_step_mm <= 40.0 else 30.48
            row_step = math.ceil((max_top + max_down + row_pad) / 2.54) * 2.54
            cur_y_mm = _rf(cur_y_mm + max(row_step, min_row))

    max_content_x, max_content_y = _emit_schematic_power_flags(
        pwr_nets_override, power_in_nets, power_out_nets, emit_pwr_flags, no_kicad_lib, official_syms,
        lib_symbols_node, search_sym_dirs, sym_file_cache, x_origin_mm, cur_y_mm, sch, project, root_uuid,
        instance_path, wires_and_labels, global_nets, max_content_x, max_content_y,
    )

    paper_node[1] = QuotedStr(_select_schematic_paper(max_content_x, max_content_y))
    sch.extend(wires_and_labels)
    if include_sheet_instances:
        sch.append(["sheet_instances", ["path", QuotedStr("/"), ["page", QuotedStr("1")]]])
    return sch, ref_to_sch_uuid, resolved_pins_by_ref, symbol_fallbacks


def build_kicad_sch(
    contract: dict[str, Any],
    *,
    sch_uuids: dict[str, str] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
) -> tuple[list, dict[str, str]]:
    """Construct the complete KiCad 8/9/10 compatible .kicad_sch S-expression AST."""
    sch, ref_to_sch_uuid, _, _ = _build_kicad_sch_with_meta(
        contract,
        sch_uuids=sch_uuids,
        symbols_dirs=symbols_dirs,
        no_kicad_lib=no_kicad_lib,
    )
    return sch, ref_to_sch_uuid


_PWR_PART_RE = re.compile(r"(regulator|ldo|buck|boost|dcdc|power|ams1117|tps\d|lm25|lm111|mp15|xc62|ap211|rt90|sy8)", re.IGNORECASE)
_PWR_NET_RE = re.compile(r"^(\+\d|V(CC|DD|BAT|BUS|IN|OUT|REF|IO|AUX|SYS|ANA|CORE|DRV)\b|\d+V\d+)", re.IGNORECASE)


def _is_power_net(net_name: str, net_to_class: dict[str, str]) -> bool:
    if not net_name:
        return False
    if is_gnd_name(net_name):
        return True
    nc = str(net_to_class.get(net_name) or "").upper()
    if nc in ("POWER", "HIGH_CURRENT"):
        return True
    return bool(_PWR_NET_RE.match(net_name))


def _should_use_multipage(
    contract: dict[str, Any],
    sch_multipage: bool | str | None,
    all_items: list[dict[str, Any]],
) -> bool:
    eff = sch_multipage if sch_multipage is not None else ((contract.get("schematic") or {}).get("multipage"))
    if eff is True:
        return True
    if not eff or eff is False:
        return False
    if str(eff).strip().lower() != "auto":
        return False
    if len(contract.get("components") or ()) > 40:
        return True
    units_by_ref: dict[str, int] = {}
    pins_by_ref: dict[str, int] = {}
    for it in all_items:
        ref = str(it["comp"]["ref"])
        units_by_ref[ref] = units_by_ref.get(ref, 0) + 1
        pins_by_ref[ref] = pins_by_ref.get(ref, 0) + len(it.get("pin_records") or ())
    return any(u >= 4 for u in units_by_ref.values()) or any(p >= 64 for p in pins_by_ref.values())


def _partition_multipage_units(
    contract: dict[str, Any],
    all_items: list[dict[str, Any]],
) -> list[tuple[str, set[tuple[str, int]]]]:
    """Partition schematic unit items into non-empty (sheet_name, unit_keys) buckets."""
    net_to_class = contract.get("net_to_class") or {}
    units_by_ref: dict[str, int] = {}
    pins_by_ref: dict[str, int] = {}
    for it in all_items:
        ref = str(it["comp"]["ref"])
        units_by_ref[ref] = units_by_ref.get(ref, 0) + 1
        pins_by_ref[ref] = pins_by_ref.get(ref, 0) + len(it.get("pin_records") or ())

    power_keys: set[tuple[str, int]] = set()
    bank_keys: set[tuple[str, int]] = set()
    periph_keys: set[tuple[str, int]] = set()
    for it in all_items:
        comp = it["comp"]
        ref = str(comp["ref"])
        key = (ref, int(it["unit_idx"]))
        if units_by_ref.get(ref, 1) >= 3 or pins_by_ref.get(ref, 0) >= 64:
            bank_keys.add(key)
            continue
        nets = {str(n) for n in (it.get("mapped_pins") or {}).values() if n}
        pwr_count = sum(1 for n in nets if _is_power_net(n, net_to_class))
        prefix = re.match(r"^([A-Za-z]+)", ref)
        pfx = prefix.group(1).upper() if prefix else ""
        desc = f"{comp.get('lib_id', '')} {comp.get('value', '')}"
        is_pwr_ic = pfx in ("U", "VR", "PS") and bool(_PWR_PART_RE.search(desc))
        is_pwr_passive = pfx in ("C", "FB", "F") and bool(nets) and pwr_count == len(nets)
        is_pwr_diode_ind = (
            (pfx in ("D", "TVS") and "led" not in desc.lower() and bool(nets) and pwr_count == len(nets))
            or (pfx == "L" and bool(nets) and pwr_count >= max(1, len(nets) - 1))
        )
        if is_pwr_ic or is_pwr_passive or is_pwr_diode_ind:
            power_keys.add(key)
        else:
            periph_keys.add(key)

    ordered: list[tuple[str, set[tuple[str, int]]]] = []
    if power_keys:
        ordered.append(("power", power_keys))
    if bank_keys:
        ordered.append(("banks", bank_keys))
    if periph_keys:
        ordered.append(("peripherals", periph_keys))
    return ordered


def _build_root_sheet_ast(
    project: str,
    root_uuid: str,
    sub_sheet_specs: list[tuple[str, str, str, int]],
) -> list[Any]:
    """Build hierarchical root .kicad_sch AST with (sheet ...) boxes and (sheet_instances ...)."""
    fmt = kicad_format_profile()
    sch: list[Any] = [
        "kicad_sch",
        ["version", fmt["sch_version"]],
        ["generator", QuotedStr("eeschema")],
        ["generator_version", QuotedStr(fmt["generator_version"])],
        ["uuid", QuotedStr(root_uuid)],
        ["paper", QuotedStr("A4")],
        ["title_block", ["title", QuotedStr(project)]],
        ["lib_symbols"],
    ]
    cols = 3
    box_w, box_h = 50.8, 25.4
    x0, y0 = 38.1, 38.1
    step_x, step_y = 66.04, 40.64
    for idx, (sname, sfile, suuid, _page) in enumerate(sub_sheet_specs):
        col, row = idx % cols, idx // cols
        sx = _rf(x0 + col * step_x)
        sy = _rf(y0 + row * step_y)
        sch.append([
            "sheet",
            ["at", sx, sy],
            ["size", box_w, box_h],
            ["fields_autoplaced", "yes"],
            ["stroke", ["width", 0.1524], ["type", "solid"]],
            ["fill", ["color", 0, 0, 0, 0]],
            ["uuid", QuotedStr(suuid)],
            [
                "property", QuotedStr("Sheetname"), QuotedStr(sname),
                ["at", sx, _rf(sy - 1.0), 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["justify", "left", "bottom"]],
            ],
            [
                "property", QuotedStr("Sheetfile"), QuotedStr(sfile),
                ["at", sx, _rf(sy + box_h + 1.0), 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["justify", "left", "top"]],
            ],
        ])
    insts: list[Any] = ["sheet_instances", ["path", QuotedStr("/"), ["page", QuotedStr("1")]]]
    for _sname, _sfile, suuid, page_num in sub_sheet_specs:
        insts.append(["path", QuotedStr(f"/{suuid}"), ["page", QuotedStr(str(page_num))]])
    sch.append(insts)
    return sch


def build_kicad_sch_multipage(
    contract: dict[str, Any],
    *,
    root_sch_path: Path,
    sch_uuids: dict[str, str] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
) -> tuple[list, dict[Path, list], dict[str, str], dict[str, dict[str, str]], list[str]]:
    """Build hierarchical root + power/banks/peripherals sub-sheets with global/local labels."""
    root_uuid = str(uuid.uuid4())
    project = contract["project"]
    stem = contract["project_stem"]
    components = contract["components"]
    preloaded = _prepare_sch_symbols(components, symbols_dirs, no_kicad_lib)
    official_syms, lib_layouts, _lib_ast, symbol_fallbacks, _cache, _dirs = preloaded
    resolved_pins_by_ref: dict[str, dict[str, str]] = {}
    major_items, passive_items = _expand_placement_units(components, official_syms, lib_layouts, resolved_pins_by_ref)
    all_items = major_items + passive_items
    buckets = _partition_multipage_units(contract, all_items)
    if not buckets:
        sch, uuids, rpins, fbs = _build_kicad_sch_with_meta(
            contract, sch_uuids=sch_uuids, root_uuid=root_uuid, preloaded_symbols=preloaded
        )
        return sch, {}, uuids, rpins, fbs

    item_by_key = {(str(it["comp"]["ref"]), int(it["unit_idx"])): it for it in all_items}
    sheet_nets: dict[str, set[str]] = {}
    power_in_nets: set[str] = set()
    power_out_nets: set[str] = set()
    for sname, keys in buckets:
        s_nets: set[str] = set()
        for k in keys:
            it = item_by_key[k]
            nc_set = it["nc_set"]
            mapped = it["mapped_pins"]
            for prec in it["pin_records"]:
                pnum = str(prec["number"])
                net_name = "" if pnum in nc_set else mapped.get(pnum, "")
                if not net_name:
                    continue
                s_nets.add(net_name)
                elec = str(prec.get("elec_type", "passive"))
                if elec == "power_in":
                    power_in_nets.add(net_name)
                elif elec == "power_out":
                    power_out_nets.add(net_name)
        sheet_nets[sname] = s_nets

    undriven_pwr_nets = power_in_nets - power_out_nets
    net_sheet_count: dict[str, int] = {}
    for s_nets in sheet_nets.values():
        for net_name in s_nets:
            net_sheet_count[net_name] = net_sheet_count.get(net_name, 0) + 1
    global_nets = {n for n, cnt in net_sheet_count.items() if cnt >= 2}
    if undriven_pwr_nets:
        pwr_target = "power" if any(s == "power" for s, _ in buckets) else buckets[0][0]
        for pnet in undriven_pwr_nets:
            if any(s != pwr_target and pnet in sheet_nets[s] for s, _ in buckets):
                global_nets.add(pnet)

    pwr_sheet_name = "power" if any(s == "power" for s, _ in buckets) else buckets[0][0]
    ref_to_sch_uuid: dict[str, str] = dict(sch_uuids) if sch_uuids else {}
    sub_asts: dict[Path, list] = {}
    sub_specs: list[tuple[str, str, str, int]] = []
    for idx, (sname, keys) in enumerate(buckets, start=2):
        suuid = str(uuid.uuid4())
        sfile = f"{stem}_{sname}.kicad_sch"
        sub_path = root_sch_path.parent / sfile
        sub_ast, ref_to_sch_uuid, _, _ = _build_kicad_sch_with_meta(
            contract,
            sch_uuids=ref_to_sch_uuid,
            no_kicad_lib=no_kicad_lib,
            root_uuid=suuid,
            instance_path=f"/{root_uuid}/{suuid}",
            global_nets=global_nets,
            sheet_title=f"{project} - {sname.capitalize()}",
            unit_filter=keys,
            emit_pwr_flags=(sname == pwr_sheet_name),
            pwr_nets_override=undriven_pwr_nets if sname == pwr_sheet_name else set(),
            include_sheet_instances=False,
            preloaded_symbols=preloaded,
        )
        sub_asts[sub_path] = sub_ast
        sub_specs.append((sname.capitalize(), sfile, suuid, idx))

    root_ast = _build_root_sheet_ast(project, root_uuid, sub_specs)
    return root_ast, sub_asts, ref_to_sch_uuid, resolved_pins_by_ref, symbol_fallbacks


def build_kicad_pro(
    contract: dict[str, Any],
    *,
    fab_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a companion .kicad_pro JSON preserving 'Default' and canonical NetClasses."""
    if __package__ == "scripts._scaffold":
        from scripts import calc_impedance
    else:
        import calc_impedance

    fab = contract.get("fab") if isinstance(contract.get("fab"), dict) else {}
    layers = int((contract.get("board") or {}).get("layers") or 2)
    inferred_mode = str(fab.get("mode") or "").strip().lower() or (
        "diy-water-wash" if layers == 1 else ("jlcpcb-4l-highspeed" if layers == 4 else ("jlcpcb-6l-highspeed" if layers == 6 else "jlcpcb-2l"))
    )
    board_rules = (
        dict(fab_rules["board_design_rules"])
        if fab_rules and isinstance(fab_rules.get("board_design_rules"), dict)
        else calc_impedance.get_board_design_rules(inferred_mode)
    )

    nc_settings = fab_rules.get("netclass_settings", {}) if fab_rules else {}
    default_entry: dict[str, Any] = {"name": "Default"}
    if "DEFAULT" in nc_settings:
        for field in ("track_width", "clearance"):
            if field in nc_settings["DEFAULT"]:
                default_entry[field] = nc_settings["DEFAULT"][field]
    classes: list[dict[str, Any]] = [default_entry]
    for nc in CANONICAL_NETCLASSES:
        entry: dict[str, Any] = {"name": nc}
        if nc in nc_settings:
            for field in ("track_width", "clearance", "diff_pair_width", "diff_pair_gap"):
                if field in nc_settings[nc]:
                    entry[field] = nc_settings[nc][field]
        classes.append(entry)

    assignments: dict[str, list[str]] = {}
    patterns: list[dict[str, str]] = []
    for net_name, nc_name in contract["net_to_class"].items():
        assignments[net_name] = [nc_name]
        patterns.append({"netclass": nc_name, "pattern": net_name})

    pro_out: dict[str, Any] = {
        "board": {
            "design_settings": {
                "meta": {"version": 2},
                "defaults": {
                    "board_outline_line_width": 0.1,
                },
                "rules": board_rules,
            }
        },
        "meta": {
            "filename": f"{contract['project_stem']}.kicad_pro",
            "version": 1,
        },
        "net_settings": {
            "meta": {"version": 3},
            "classes": classes,
            "netclass_assignments": assignments,
            "netclass_patterns": patterns,
        },
        "sheets": [],
    }
    prw = fab_rules.get("power_rail_widths") if fab_rules else None
    if isinstance(prw, dict) and prw:
        pro_out = calc_impedance.update_kicad_pro_power_rail_widths(pro_out, prw)
    return pro_out


def _write_utf8_no_bom(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def scaffold_from_contract(
    contract_path: Path,
    *,
    out_dir: Path | None = None,
    out_sch: Path | None = None,
    out_pcb: Path | None = None,
    footprints_dirs: list[Path] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
    preserve_sch: bool = False,
    sch_multipage: bool | str | None = None,
    meta_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read JSON Hardware Contract and write .kicad_sch, .kicad_pcb, optional .kicad_pro, and optional .kicad_dru."""
    raw_text = contract_path.read_text(encoding="utf-8-sig")
    raw_data = json.loads(raw_text)
    contract = validate_and_normalize_contract(raw_data, default_project=contract_path.stem, base_dir=contract_path.parent)

    if out_dir is not None:
        stem = contract["project_stem"]
        sch_path = out_dir / f"{stem}.kicad_sch"
        pcb_path = out_dir / f"{stem}.kicad_pcb"
    elif out_sch is not None and out_pcb is not None:
        sch_path = out_sch
        pcb_path = out_pcb
    else:
        raise ValueError("Specify either out_dir or both out_sch and out_pcb")

    eff_mp = sch_multipage if sch_multipage is not None else ((contract.get("schematic") or {}).get("multipage"))
    use_mp = False
    if eff_mp is True:
        use_mp = True
    elif isinstance(eff_mp, str) and eff_mp.strip().lower() == "auto":
        pre = _prepare_sch_symbols(contract["components"], symbols_dirs, no_kicad_lib)
        tmp_pins: dict[str, dict[str, str]] = {}
        maj, pas = _expand_placement_units(contract["components"], pre[0], pre[1], tmp_pins)
        use_mp = _should_use_multipage(contract, eff_mp, maj + pas)

    sub_sheet_asts: dict[Path, list] = {}
    if use_mp:
        sch_ast, sub_sheet_asts, ref_to_sch_uuid, resolved_pins_by_ref, symbol_fallbacks = build_kicad_sch_multipage(
            contract,
            root_sch_path=sch_path,
            symbols_dirs=symbols_dirs,
            no_kicad_lib=no_kicad_lib,
        )
    else:
        sch_ast, ref_to_sch_uuid, resolved_pins_by_ref, symbol_fallbacks = _build_kicad_sch_with_meta(
            contract,
            symbols_dirs=symbols_dirs,
            no_kicad_lib=no_kicad_lib,
        )
    if meta_out is not None:
        meta_out["symbol_fallbacks"] = list(symbol_fallbacks)
        meta_out["resolved_pins_by_ref"] = dict(resolved_pins_by_ref)
        meta_out["sub_sheets"] = [str(p) for p in sub_sheet_asts]
    resolved_fp_dirs = [] if no_kicad_lib else find_footprint_dirs(footprints_dirs)
    pcb_ast = build_kicad_pcb(
        contract,
        footprint_dirs=resolved_fp_dirs,
        no_kicad_lib=no_kicad_lib,
        sch_uuids=ref_to_sch_uuid,
        resolved_pins_by_ref=resolved_pins_by_ref,
    )

    eff_preserve_sch = bool(preserve_sch or str(contract.get("source_of_truth") or "").lower() == "schematic")
    sch_sha_before = hashlib.sha256(sch_path.read_bytes()).hexdigest() if (eff_preserve_sch and sch_path.is_file()) else None
    if not eff_preserve_sch:
        _write_utf8_no_bom(sch_path, dump_sexp(sch_ast) + "\n")
        for sub_p, sub_ast in sub_sheet_asts.items():
            _write_utf8_no_bom(sub_p, dump_sexp(sub_ast) + "\n")
    _write_utf8_no_bom(pcb_path, dump_sexp(pcb_ast) + "\n")
    if sch_sha_before is not None:
        sch_sha_after = hashlib.sha256(sch_path.read_bytes()).hexdigest()
        if sch_sha_after != sch_sha_before:
            raise RuntimeError(f"Preserve-schematic invariant violated for {sch_path}")

    fab_rules: dict[str, Any] | None = None
    if contract.get("fab"):
        if __package__ == "scripts._scaffold":
            from scripts import calc_impedance
        else:
            import calc_impedance
        fab_rules = calc_impedance.compute_fab_rules(contract)

    outputs: dict[str, Any] = {"sch": sch_path, "pcb": pcb_path}
    if sub_sheet_asts and not eff_preserve_sch:
        outputs["sub_sheets"] = list(sub_sheet_asts.keys())
    if contract["netclasses"] or fab_rules is not None:
        pro_path = pcb_path.with_suffix(".kicad_pro")
        pro_data = build_kicad_pro(contract, fab_rules=fab_rules)
        _write_utf8_no_bom(pro_path, json.dumps(pro_data, indent=2) + "\n")
        outputs["pro"] = pro_path

    if fab_rules is not None:
        dru_path = pcb_path.with_suffix(".kicad_dru")
        _write_utf8_no_bom(dru_path, fab_rules["merged_dru"])
        outputs["dru"] = dru_path

    return outputs
