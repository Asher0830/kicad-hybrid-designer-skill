"""KiCad .kicad_pcb, .kicad_sch, and .kicad_pro AST builders."""

from __future__ import annotations

import json
import math
import re
import uuid
from pathlib import Path
from typing import Any

from _sexp import QuotedStr, dump_sexp, parse_sexp

from .contract import CANONICAL_NETCLASSES, _KEEPOUT_KEYS, _rf, _sort_pin_key, new_uuid, validate_and_normalize_contract
from .footprints import adapt_footprint_ast, build_parametric_footprint_ast, find_footprint_dirs, resolve_footprint_file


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


def build_kicad_pcb(
    contract: dict[str, Any],
    *,
    footprint_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
    sch_uuids: dict[str, str] | None = None,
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

    pcb: list[Any] = [
        "kicad_pcb",
        ["version", 20240108],
        ["generator", QuotedStr("scaffold_kicad")],
        ["generator_version", QuotedStr("8.0")],
        ["general", ["thickness", board["thickness_mm"]], ["legacy_teardrops", "no"]],
        ["paper", QuotedStr("A4")],
        _build_layers_node(board["layers"]),
        ["setup", ["pad_to_mask_clearance", 0]],
    ]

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

    for comp in contract["components"]:
        fp_spec = comp["footprint"]
        base_ast = _load_lib_ast(fp_spec)
        if base_ast is None:
            base_ast = build_parametric_footprint_ast(fp_spec, comp["pins"])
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
                pins=comp["pins"],
                net_to_id=net_to_id,
                sch_uuid=sch_uuids.get(comp["ref"]) if sch_uuids else None,
                dnp=comp["dnp"],
                locked=comp["locked"],
            )
        )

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


def build_kicad_sch(
    contract: dict[str, Any],
    *,
    sch_uuids: dict[str, str] | None = None,
) -> tuple[list, dict[str, str]]:
    """Construct the complete KiCad 8/9/10 compatible .kicad_sch S-expression AST."""
    root_uuid = str(uuid.uuid4())
    project = contract["project"]
    components = contract["components"]
    ref_to_sch_uuid: dict[str, str] = dict(sch_uuids) if sch_uuids else {}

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

    lib_layouts: dict[str, tuple[list[tuple[str, float, float, int]], float, float, float]] = {}
    lib_symbols_node: list[Any] = ["lib_symbols"]
    for lid, raw_pin_list in lib_pins.items():
        ordered_pins = sorted(raw_pin_list, key=_sort_pin_key)
        layout = _compute_symbol_pin_layout(ordered_pins)
        lib_layouts[lid] = layout
        pin_placements, body_hw, rect_top, rect_bottom = layout
        part_name = lid.split(":", 1)[-1]
        ref_prefix = lib_ref_prefix[lid]

        sym_def: list[Any] = [
            "symbol",
            QuotedStr(lid),
            ["pin_names", ["offset", 1.016]],
            ["exclude_from_sim", "no"],
            ["in_bom", "yes"],
            ["on_board", "yes"],
            [
                "property",
                QuotedStr("Reference"),
                QuotedStr(ref_prefix),
                ["at", 0, _rf(rect_top + 2.54), 0],
                ["effects", ["font", ["size", 1.27, 1.27]]],
            ],
            [
                "property",
                QuotedStr("Value"),
                QuotedStr(part_name),
                ["at", 0, _rf(rect_bottom - 2.54), 0],
                ["effects", ["font", ["size", 1.27, 1.27]]],
            ],
            [
                "property",
                QuotedStr("Footprint"),
                QuotedStr(""),
                ["at", 0, 0, 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
            ],
            [
                "property",
                QuotedStr("Datasheet"),
                QuotedStr(""),
                ["at", 0, 0, 0],
                ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
            ],
            [
                "symbol",
                QuotedStr(f"{part_name}_0_1"),
                [
                    "rectangle",
                    ["start", -body_hw, rect_top],
                    ["end", body_hw, rect_bottom],
                    ["stroke", ["width", 0.254], ["type", "default"]],
                    ["fill", ["type", "background"]],
                ],
            ],
        ]

        unit_graphics: list[Any] = ["symbol", QuotedStr(f"{part_name}_1_1")]
        for pnum, px, py, prot in pin_placements:
            unit_graphics.append(
                [
                    "pin",
                    "passive",
                    "line",
                    ["at", px, py, prot],
                    ["length", 2.54],
                    ["name", QuotedStr(pnum), ["effects", ["font", ["size", 1.27, 1.27]]]],
                    ["number", QuotedStr(pnum), ["effects", ["font", ["size", 1.27, 1.27]]]],
                ]
            )
        sym_def.append(unit_graphics)
        lib_symbols_node.append(sym_def)

    sch: list[Any] = [
        "kicad_sch",
        ["version", 20231120],
        ["generator", QuotedStr("eeschema")],
        ["generator_version", QuotedStr("8.0")],
        ["uuid", QuotedStr(root_uuid)],
        ["paper", QuotedStr("A4")],
        ["title_block", ["title", QuotedStr(project)]],
        lib_symbols_node,
    ]

    cols = 4
    col_step_mm = 63.5
    x_origin_mm = 50.8
    cur_y_mm = 50.8
    wires_and_labels: list[list] = []

    for row_start in range(0, len(components), cols):
        row_comps = components[row_start : row_start + cols]
        max_span = 0.0
        for comp in row_comps:
            _, _, r_top, r_bot = lib_layouts[comp["lib_id"]]
            max_span = max(max_span, r_top - r_bot)
        row_center_y = _rf(cur_y_mm + math.ceil((max_span * 0.5) / 2.54) * 2.54)

        for col_idx, comp in enumerate(row_comps):
            sx = _rf(x_origin_mm + col_idx * col_step_mm)
            sy = row_center_y
            sym_uuid = ref_to_sch_uuid.setdefault(comp["ref"], str(uuid.uuid4()))
            pin_placements, _, rect_top, rect_bottom = lib_layouts[comp["lib_id"]]

            ref_y = _rf(sy - (rect_top + 2.54))
            val_y = _rf(sy - (rect_bottom - 2.54))

            sym_inst: list[Any] = [
                "symbol",
                ["lib_id", QuotedStr(comp["lib_id"])],
                ["at", sx, sy, 0],
                ["unit", 1],
                ["exclude_from_sim", "no"],
                ["in_bom", "yes"],
                ["on_board", "yes"],
                ["dnp", "yes" if comp["dnp"] else "no"],
                ["uuid", QuotedStr(sym_uuid)],
                [
                    "property",
                    QuotedStr("Reference"),
                    QuotedStr(comp["ref"]),
                    ["at", sx, ref_y, 0],
                    ["effects", ["font", ["size", 1.27, 1.27]]],
                ],
                [
                    "property",
                    QuotedStr("Value"),
                    QuotedStr(comp["value"]),
                    ["at", sx, val_y, 0],
                    ["effects", ["font", ["size", 1.27, 1.27]]],
                ],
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
                    QuotedStr(""),
                    ["at", sx, sy, 0],
                    ["effects", ["font", ["size", 1.27, 1.27]], ["hide", "yes"]],
                ],
            ]

            for pnum, px, py, prot in pin_placements:
                sym_inst.append(["pin", QuotedStr(pnum), ["uuid", new_uuid()]])
                tip_x = _rf(sx + px)
                tip_y = _rf(sy - py)
                net_name = comp["pins"].get(pnum, "")
                if net_name:
                    if prot == 0:
                        lbl_x = _rf(tip_x - 2.54)
                        lbl_rot = 180
                        justify = "right"
                    else:
                        lbl_x = _rf(tip_x + 2.54)
                        lbl_rot = 0
                        justify = "left"
                    wires_and_labels.append(
                        [
                            "wire",
                            ["pts", ["xy", tip_x, tip_y], ["xy", lbl_x, tip_y]],
                            ["stroke", ["width", 0], ["type", "default"]],
                            ["uuid", new_uuid()],
                        ]
                    )
                    wires_and_labels.append(
                        [
                            "global_label",
                            QuotedStr(net_name),
                            ["shape", "passive"],
                            ["at", lbl_x, tip_y, lbl_rot],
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
                    )
                else:
                    wires_and_labels.append(["no_connect", ["at", tip_x, tip_y], ["uuid", new_uuid()]])

            sym_inst.append(
                [
                    "instances",
                    [
                        "project",
                        QuotedStr(project),
                        [
                            "path",
                            QuotedStr(f"/{root_uuid}"),
                            ["reference", QuotedStr(comp["ref"])],
                            ["unit", 1],
                        ],
                    ],
                ]
            )
            sch.append(sym_inst)

        row_step = math.ceil((max_span + 20.32) / 2.54) * 2.54
        cur_y_mm = _rf(cur_y_mm + max(row_step, 30.48))

    sch.extend(wires_and_labels)
    sch.append(["sheet_instances", ["path", QuotedStr("/"), ["page", QuotedStr("1")]]])
    return sch, ref_to_sch_uuid


def build_kicad_pro(contract: dict[str, Any]) -> dict[str, Any]:
    """Build a companion .kicad_pro JSON preserving 'Default' and canonical NetClasses."""
    classes: list[dict[str, str]] = [{"name": "Default"}]
    for nc in CANONICAL_NETCLASSES:
        classes.append({"name": nc})

    assignments: dict[str, list[str]] = {}
    patterns: list[dict[str, str]] = []
    for net_name, nc_name in contract["net_to_class"].items():
        assignments[net_name] = [nc_name]
        patterns.append({"netclass": nc_name, "pattern": net_name})

    return {
        "board": {
            "design_settings": {
                "defaults": {
                    "board_outline_line_width": 0.1,
                }
            }
        },
        "meta": {
            "filename": f"{contract['project_stem']}.kicad_pro",
            "version": 1,
        },
        "net_settings": {
            "classes": classes,
            "netclass_assignments": assignments,
            "netclass_patterns": patterns,
        },
        "sheets": [],
    }


def _write_utf8_no_bom(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def scaffold_from_contract(
    contract_path: Path,
    *,
    out_dir: Path | None = None,
    out_sch: Path | None = None,
    out_pcb: Path | None = None,
    footprints_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
) -> dict[str, Path]:
    """Read JSON Hardware Contract and write .kicad_sch, .kicad_pcb, and optional .kicad_pro."""
    raw_text = contract_path.read_text(encoding="utf-8-sig")
    raw_data = json.loads(raw_text)
    contract = validate_and_normalize_contract(raw_data, default_project=contract_path.stem)

    if out_dir is not None:
        stem = contract["project_stem"]
        sch_path = out_dir / f"{stem}.kicad_sch"
        pcb_path = out_dir / f"{stem}.kicad_pcb"
    elif out_sch is not None and out_pcb is not None:
        sch_path = out_sch
        pcb_path = out_pcb
    else:
        raise ValueError("Specify either out_dir or both out_sch and out_pcb")

    sch_ast, ref_to_sch_uuid = build_kicad_sch(contract)
    resolved_fp_dirs = [] if no_kicad_lib else find_footprint_dirs(footprints_dirs)
    pcb_ast = build_kicad_pcb(
        contract,
        footprint_dirs=resolved_fp_dirs,
        no_kicad_lib=no_kicad_lib,
        sch_uuids=ref_to_sch_uuid,
    )

    _write_utf8_no_bom(sch_path, dump_sexp(sch_ast) + "\n")
    _write_utf8_no_bom(pcb_path, dump_sexp(pcb_ast) + "\n")

    outputs: dict[str, Path] = {"sch": sch_path, "pcb": pcb_path}
    if contract["netclasses"]:
        pro_path = pcb_path.with_suffix(".kicad_pro")
        pro_data = build_kicad_pro(contract)
        _write_utf8_no_bom(pro_path, json.dumps(pro_data, indent=2) + "\n")
        outputs["pro"] = pro_path

    return outputs
