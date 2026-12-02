"""Forward ECO: incrementally sync `design.json` (Contract v2) into existing KiCad project files."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from _sexp import QuotedStr, dump_sexp, find_all_sub, find_sub, parse_sexp

from .common import (
    backup_file,
    extract_footprint_info,
    extract_pcb_board_outline,
    extract_pcb_keepouts,
    extract_pcb_nets,
    extract_pcb_pours,
    write_utf8_no_bom,
)

if __package__ == "scripts._eco":
    from .._placement.geometry import _is_finite_float
    from .._scaffold.contract import _KEEPOUT_KEYS, _rf, new_uuid, validate_and_normalize_contract
    from .._scaffold.footprints import (
        _ensure_justify_mirror,
        _make_property_node,
        adapt_footprint_ast,
        build_parametric_footprint_ast,
        find_footprint_dirs,
        resolve_footprint_file,
    )
    from .._scaffold.generators import _build_kicad_sch_with_meta, build_kicad_pro
else:
    from _placement.geometry import _is_finite_float
    from _scaffold.contract import _KEEPOUT_KEYS, _rf, new_uuid, validate_and_normalize_contract
    from _scaffold.footprints import (
        _ensure_justify_mirror,
        _make_property_node,
        adapt_footprint_ast,
        build_parametric_footprint_ast,
        find_footprint_dirs,
        resolve_footprint_file,
    )
    from _scaffold.generators import _build_kicad_sch_with_meta, build_kicad_pro


def _extract_existing_sch_meta(sch_path: Path | None) -> tuple[str | None, dict[str, str]]:
    if sch_path is None or not sch_path.is_file():
        return None, {}
    try:
        sch_ast = parse_sexp(sch_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None, {}
    if not isinstance(sch_ast, list) or not sch_ast or sch_ast[0] != "kicad_sch":
        return None, {}
    uuid_sub = find_sub(sch_ast, "uuid")
    root_uuid = str(uuid_sub[1]) if uuid_sub and len(uuid_sub) >= 2 else None
    ref_uuids: dict[str, str] = {}
    for sym in find_all_sub(sch_ast, "symbol"):
        sym_uuid_sub = find_sub(sym, "uuid")
        if not sym_uuid_sub or len(sym_uuid_sub) < 2:
            continue
        sym_uuid = str(sym_uuid_sub[1])
        ref = ""
        for prop in find_all_sub(sym, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2])
                break
        if ref and not ref.startswith("#") and ref not in ref_uuids:
            ref_uuids[ref] = sym_uuid
    return root_uuid, ref_uuids


def _load_fp_base_ast(
    fp_spec: str,
    pins: dict[str, str],
    *,
    is_mounting_hole: bool = False,
    drill_mm: float = 3.2,
    pad_mm: float | None = None,
    search_dirs: list[Path],
    no_kicad_lib: bool,
    lib_cache: dict[str, list | None],
) -> list:
    if not no_kicad_lib and fp_spec:
        if fp_spec not in lib_cache:
            mod_path = resolve_footprint_file(fp_spec, search_dirs)
            if mod_path is None:
                lib_cache[fp_spec] = None
            else:
                try:
                    parsed = parse_sexp(mod_path.read_text(encoding="utf-8", errors="ignore"))
                    lib_cache[fp_spec] = (
                        parsed if isinstance(parsed, list) and parsed and parsed[0] == "footprint" else None
                    )
                except (OSError, ValueError):
                    lib_cache[fp_spec] = None
        if lib_cache[fp_spec] is not None:
            return lib_cache[fp_spec]  # type: ignore[return-value]

    return build_parametric_footprint_ast(
        fp_spec,
        pins,
        is_mounting_hole=is_mounting_hole,
        drill_mm=drill_mm,
        pad_mm=pad_mm,
    )


def _patch_footprint_property(
    fp_node: list,
    prop_name: str,
    new_val: str,
    *,
    is_back: bool,
    create_if_missing: bool = False,
) -> bool:
    for child in fp_node[1:]:
        if isinstance(child, list) and len(child) >= 3 and child[0] == "property" and str(child[1]) == prop_name:
            if str(child[2]) != new_val:
                child[2] = QuotedStr(new_val)
                return True
            return False

    legacy_key = prop_name.lower()
    if legacy_key in ("reference", "value"):
        for child in fp_node[1:]:
            if isinstance(child, list) and len(child) >= 3 and child[0] == "fp_text" and str(child[1]) == legacy_key:
                if str(child[2]) != new_val:
                    child[2] = QuotedStr(new_val)
                    return True
                return False

    if create_if_missing and new_val:
        fab_layer = "B.Fab" if is_back else "F.Fab"
        pnode = _make_property_node(prop_name, new_val, 0.0, 0.0, fab_layer, hide=True, size=1.27)
        if is_back:
            _ensure_justify_mirror(pnode)
        fp_node.append(pnode)
        return True
    return False


def _patch_footprint_dnp(fp_node: list, dnp: bool) -> bool:
    attr_sub = find_sub(fp_node, "attr")
    if attr_sub is None:
        if not dnp:
            return False
        has_tht = any(
            isinstance(c, list) and len(c) >= 3 and c[0] == "pad" and str(c[2]) == "thru_hole"
            for c in fp_node[1:]
        )
        fp_node.append(["attr", "through_hole" if has_tht else "smd", "dnp"])
        return True

    tokens = [str(tok) for tok in attr_sub[1:]]
    has_dnp = any(t.lower() == "dnp" for t in tokens)
    if has_dnp == dnp:
        return False
    new_tokens = [t for t in tokens if t.lower() != "dnp"]
    if dnp:
        new_tokens.append("dnp")
    attr_sub[:] = ["attr", *new_tokens]
    return True


def _patch_footprint_pose_in_place(
    fp_node: list,
    *,
    x_mm: float,
    y_mm: float,
    rot_deg: float,
    locked: bool,
) -> bool:
    changed = False
    locked_sub = find_sub(fp_node, "locked")
    has_bare_locked = any(not isinstance(el, list) and str(el).lower() == "locked" for el in fp_node[1:])
    was_locked = has_bare_locked or (
        locked_sub is not None and (len(locked_sub) == 1 or str(locked_sub[1]).lower() not in ("no", "false", "0"))
    )
    if locked != was_locked:
        fp_node[:] = [
            fp_node[0],
            *[
                el
                for el in fp_node[1:]
                if not (
                    (isinstance(el, list) and el and el[0] == "locked")
                    or (not isinstance(el, list) and str(el).lower() == "locked")
                )
            ],
        ]
        if locked:
            fp_node.insert(2, ["locked", "yes"])
        changed = True

    at_sub = find_sub(fp_node, "at")
    if at_sub and len(at_sub) >= 3:
        old_x = _is_finite_float(at_sub[1])[1]
        old_y = _is_finite_float(at_sub[2])[1]
        old_rot = _is_finite_float(at_sub[3])[1] if len(at_sub) >= 4 and _is_finite_float(at_sub[3])[0] else 0.0
        nx, ny, nrot = _rf(x_mm), _rf(y_mm), _rf(rot_deg % 360.0)
        if nrot >= 360.0:
            nrot = 0.0
        if abs(old_x - nx) > 1e-6 or abs(old_y - ny) > 1e-6 or abs((old_rot - nrot) % 360.0) > 1e-6:
            at_sub[1] = nx
            at_sub[2] = ny
            if len(at_sub) == 3:
                at_sub.append(nrot)
            elif _is_finite_float(at_sub[3])[0]:
                at_sub[3] = nrot
            else:
                at_sub.insert(3, nrot)
            delta_rot = (nrot - old_rot) % 360.0
            if 1e-6 < delta_rot < 360.0 - 1e-6:
                for child in fp_node[1:]:
                    if not isinstance(child, list) or not child or child[0] not in ("pad", "property", "fp_text"):
                        continue
                    cat = find_sub(child, "at")
                    if not cat or len(cat) < 3:
                        continue
                    if len(cat) >= 4 and _is_finite_float(cat[3])[0]:
                        cur_r = _is_finite_float(cat[3])[1]
                        cat[3] = _rf((cur_r + delta_rot) % 360.0)
                    else:
                        cat.insert(3, _rf(delta_rot))
            changed = True
    return changed


def _build_edge_cuts_nodes(board: dict[str, Any]) -> list[list]:
    if board["outline"] == "poly":
        pts_node: list[Any] = ["pts"]
        for px, py in board["outline_points_mm"]:
            pts_node.append(["xy", _rf(px), _rf(py)])
        return [
            [
                "gr_poly",
                pts_node,
                ["stroke", ["width", 0.1], ["type", "solid"]],
                ["fill", "no"],
                ["layer", QuotedStr("Edge.Cuts")],
                ["uuid", new_uuid()],
            ]
        ]
    ox, oy = board["origin_mm"]
    ex = _rf(ox + board["width_mm"])
    ey = _rf(oy + board["height_mm"])
    return [
        [
            "gr_rect",
            ["start", _rf(ox), _rf(oy)],
            ["end", ex, ey],
            ["stroke", ["width", 0.1], ["type", "solid"]],
            ["fill", "no"],
            ["layer", QuotedStr("Edge.Cuts")],
            ["uuid", new_uuid()],
        ]
    ]


def _build_keepout_zone_node(ko: dict[str, Any]) -> list:
    disallow_set = set(ko["disallow"])
    ko_pts: list[Any] = ["pts"]
    for px, py in ko["points_mm"]:
        ko_pts.append(["xy", _rf(px), _rf(py)])
    ko_rules: list[Any] = ["keepout"]
    for key in _KEEPOUT_KEYS:
        ko_rules.append([key, "not_allowed" if key in disallow_set else "allowed"])
    return [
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


def _build_pour_zone_node(pour: dict[str, Any], net_to_id: dict[str, int]) -> list:
    pnet = pour["net"]
    pnet_id = net_to_id.get(pnet, 0)
    ppts: list[Any] = ["pts"]
    for px, py in pour["points_mm"]:
        ppts.append(["xy", _rf(px), _rf(py)])
    return [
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


def _board_outline_matches(pcb_outline: dict[str, Any], board: dict[str, Any]) -> bool:
    if not pcb_outline.get("has_outline"):
        return False
    if pcb_outline.get("outline") != board["outline"]:
        return False
    if abs(float(pcb_outline.get("width_mm", 0.0)) - board["width_mm"]) > 1e-3:
        return False
    if abs(float(pcb_outline.get("height_mm", 0.0)) - board["height_mm"]) > 1e-3:
        return False
    ox_p, oy_p = pcb_outline.get("origin_mm", [0.0, 0.0])
    ox_c, oy_c = board["origin_mm"]
    if abs(ox_p - ox_c) > 1e-3 or abs(oy_p - oy_c) > 1e-3:
        return False
    if board["outline"] == "poly":
        pts_p = pcb_outline.get("outline_points_mm", [])
        pts_c = board["outline_points_mm"]
        if len(pts_p) != len(pts_c):
            return False
        for (px, py), (cx, cy) in zip(pts_p, pts_c):
            if abs(px - cx) > 1e-3 or abs(py - cy) > 1e-3:
                return False
    return True


def _keepouts_canonical_signature(keepouts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sig = []
    for ko in keepouts:
        if "points_mm" in ko:
            pts = [[round(float(p[0]), 4), round(float(p[1]), 4)] for p in ko["points_mm"]]
        else:
            x1, y1, x2, y2 = float(ko["x1_mm"]), float(ko["y1_mm"]), float(ko["x2_mm"]), float(ko["y2_mm"])
            pts = [
                [round(x1, 4), round(y1, 4)],
                [round(x2, 4), round(y1, 4)],
                [round(x2, 4), round(y2, 4)],
                [round(x1, 4), round(y2, 4)],
            ]
        sig.append(
            {
                "name": str(ko.get("name", "")),
                "layers": sorted(str(l) for l in ko.get("layers", [])),
                "disallow": sorted(str(d) for d in ko.get("disallow", [])),
                "pts": pts,
            }
        )
    return sig


def run_forward_eco(
    spec_path: Path,
    pcb_path: Path,
    *,
    sch_path: Path | None = None,
    pcb_only: bool = False,
    sync_poses: bool = False,
    keep_orphan_copper: bool = False,
    footprints_dirs: list[Path] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
    dry_run: bool = False,
    no_backup: bool = False,
) -> dict[str, Any]:
    """Incrementally sync `design.json` into `.kicad_pcb` (and `.kicad_sch`/`.pro`/`.dru`), preserving routing."""
    raw_spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    contract = validate_and_normalize_contract(raw_spec, default_project=spec_path.stem)

    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    if not isinstance(pcb_root, list) or not pcb_root or pcb_root[0] != "kicad_pcb":
        raise ValueError(f"Invalid .kicad_pcb S-expression: {pcb_path}")

    if pcb_only:
        eff_sch_path: Path | None = None
    elif sch_path is not None:
        eff_sch_path = sch_path
    else:
        cand_sch = pcb_path.with_suffix(".kicad_sch")
        eff_sch_path = cand_sch if cand_sch.is_file() else None

    existing_nets = extract_pcb_nets(pcb_root)
    existing_sch_root_uuid, existing_sch_uuids = _extract_existing_sch_meta(eff_sch_path)

    # Supplement sch_uuids from existing PCB footprints if schematic wasn't read
    for item in pcb_root:
        if isinstance(item, list) and item and item[0] == "footprint":
            info = extract_footprint_info(item, existing_nets)
            if info["ref"] and info["sch_uuid"] and info["ref"] not in existing_sch_uuids:
                existing_sch_uuids[info["ref"]] = info["sch_uuid"]

    sch_ast, ref_to_sch_uuid, resolved_pins_by_ref, symbol_fallbacks = _build_kicad_sch_with_meta(
        contract,
        sch_uuids=existing_sch_uuids,
        symbols_dirs=symbols_dirs,
        no_kicad_lib=no_kicad_lib,
        root_uuid=existing_sch_root_uuid,
    )

    # Reconcile net IDs without shifting any surviving net IDs
    existing_name_to_id = {name: nid for nid, name in existing_nets.items() if name}
    target_net_names: list[str] = []
    seen_target_nets: set[str] = set()
    for nname in contract["net_to_id"]:
        if nname and nname not in seen_target_nets:
            seen_target_nets.add(nname)
            target_net_names.append(nname)
    for pins_map in resolved_pins_by_ref.values():
        for nname in pins_map.values():
            if nname and nname not in seen_target_nets:
                seen_target_nets.add(nname)
                target_net_names.append(nname)

    eco_net_to_id: dict[str, int] = {"": 0}
    for nname in target_net_names:
        if nname in existing_name_to_id:
            eco_net_to_id[nname] = existing_name_to_id[nname]
    next_net_id = max([0, *eco_net_to_id.values(), *existing_nets.keys()]) + 1
    for nname in target_net_names:
        if nname not in eco_net_to_id:
            eco_net_to_id[nname] = next_net_id
            next_net_id += 1

    removed_nets = sorted(n for n in existing_name_to_id if n not in eco_net_to_id)
    removed_net_ids = {existing_name_to_id[n] for n in removed_nets}
    added_nets = sorted(n for n in eco_net_to_id if n and n not in existing_name_to_id)

    # Copper preservation / orphan pruning for deleted nets
    copper_preserved = {"segment": 0, "arc": 0, "via": 0, "pour_zone": 0}
    copper_pruned = {"segment": 0, "arc": 0, "via": 0, "pour_zone": 0}
    copper_reassigned = {"segment": 0, "arc": 0, "via": 0, "pour_zone": 0}

    # Build target components + mounting holes map
    targets: dict[str, dict[str, Any]] = {}
    target_order: list[str] = []
    for comp in contract["components"]:
        ref = comp["ref"]
        targets[ref] = {
            "kind": "component",
            "data": comp,
            "pins": resolved_pins_by_ref.get(ref, comp["pins"]),
        }
        target_order.append(ref)
    for hole in contract["mounting_holes"]:
        ref = hole["ref"]
        targets[ref] = {
            "kind": "mounting_hole",
            "data": hole,
            "pins": {"1": hole["net"]} if hole["net"] else {},
        }
        target_order.append(ref)

    search_fp_dirs = [] if no_kicad_lib else find_footprint_dirs(footprints_dirs)
    fp_lib_cache: dict[str, list | None] = {}

    added_refs: list[str] = []
    removed_refs: list[str] = []
    updated_entries: list[dict[str, Any]] = []
    unchanged_refs: list[str] = []
    matched_refs: set[str] = set()

    new_root: list[Any] = []
    first_net_idx: int | None = None
    last_fp_out_idx: int | None = None
    explicit_pours = "pours" in raw_spec and raw_spec["pours"] is not None
    explicit_keepouts = "keepouts" in raw_spec and raw_spec["keepouts"] is not None

    for item in pcb_root:
        if not isinstance(item, list) or not item:
            new_root.append(item)
            continue
        tag = item[0]
        if tag == "net":
            if first_net_idx is None:
                first_net_idx = len(new_root)
            continue

        if tag in ("segment", "arc", "via"):
            net_sub = find_sub(item, "net")
            nid = 0
            if net_sub and len(net_sub) >= 2:
                try:
                    nid = int(net_sub[1])
                except (TypeError, ValueError):
                    nid = 0
            if nid in removed_net_ids:
                if keep_orphan_copper:
                    net_sub[1] = 0  # type: ignore[index]
                    copper_reassigned[tag] += 1
                    new_root.append(item)
                else:
                    copper_pruned[tag] += 1
            else:
                copper_preserved[tag] += 1
                new_root.append(item)
            continue

        if tag == "zone" and find_sub(item, "keepout") is None:
            net_sub = find_sub(item, "net")
            nid = 0
            if net_sub and len(net_sub) >= 2:
                try:
                    nid = int(net_sub[1])
                except (TypeError, ValueError):
                    nid = 0
            if nid in removed_net_ids:
                if keep_orphan_copper:
                    if net_sub is not None and len(net_sub) >= 2:
                        net_sub[1] = 0
                    nn_sub = find_sub(item, "net_name")
                    if nn_sub is not None and len(nn_sub) >= 2:
                        nn_sub[1] = QuotedStr("")
                    copper_reassigned["pour_zone"] += 1
                    new_root.append(item)
                else:
                    copper_pruned["pour_zone"] += 1
            else:
                new_root.append(item)
            continue

        if tag == "footprint":
            info = extract_footprint_info(item, existing_nets)
            ref = info["ref"]
            if not ref or ref == "REF**":
                last_fp_out_idx = len(new_root)
                new_root.append(item)
                continue
            if ref not in targets:
                removed_refs.append(ref)
                continue

            matched_refs.add(ref)
            t_entry = targets[ref]
            t_data = t_entry["data"]
            t_pins = t_entry["pins"]
            is_hole = t_entry["kind"] == "mounting_hole"

            t_fp = t_data["footprint"]
            fp_changed = bool(t_fp and t_fp != info["footprint"])
            changes: list[str] = []

            if fp_changed:
                changes.append("footprint")
                use_x = t_data["x_mm"] if sync_poses else info["x_mm"]
                use_y = t_data["y_mm"] if sync_poses else info["y_mm"]
                use_rot = t_data["rot_deg"] if sync_poses else info["rot_deg"]
                use_layer = t_data["layer"] if sync_poses else info["layer"]
                use_locked = t_data["locked"] if sync_poses else info["locked"]
                if sync_poses and (
                    abs(t_data["x_mm"] - info["x_mm"]) > 1e-4
                    or abs(t_data["y_mm"] - info["y_mm"]) > 1e-4
                    or abs((t_data["rot_deg"] - info["rot_deg"]) % 360.0) > 1e-4
                ):
                    changes.append("pose")
                base_ast = _load_fp_base_ast(
                    t_fp,
                    t_pins,
                    is_mounting_hole=is_hole,
                    drill_mm=t_data.get("drill_mm", 3.2),
                    pad_mm=t_data.get("pad_mm"),
                    search_dirs=search_fp_dirs,
                    no_kicad_lib=no_kicad_lib,
                    lib_cache=fp_lib_cache,
                )
                replaced = adapt_footprint_ast(
                    base_ast,
                    fp_spec=t_fp,
                    ref=ref,
                    value=t_data["value"],
                    x_mm=use_x,
                    y_mm=use_y,
                    rot_deg=use_rot,
                    layer=use_layer,
                    pins=t_pins,
                    net_to_id=eco_net_to_id,
                    sch_uuid=(ref_to_sch_uuid.get(ref) or info["sch_uuid"] or None) if not is_hole else None,
                    dnp=t_data.get("dnp", False),
                    locked=use_locked,
                    lcsc=t_data.get("lcsc", ""),
                    mpn=t_data.get("mpn", ""),
                    datasheet=t_data.get("datasheet", ""),
                )
                last_fp_out_idx = len(new_root)
                new_root.append(replaced)
            else:
                if sync_poses and t_data["layer"] != info["layer"]:
                    changes.extend(["layer", "pose"])
                    base_ast = _load_fp_base_ast(
                        t_fp or info["footprint"],
                        t_pins,
                        is_mounting_hole=is_hole,
                        drill_mm=t_data.get("drill_mm", 3.2),
                        pad_mm=t_data.get("pad_mm"),
                        search_dirs=search_fp_dirs,
                        no_kicad_lib=no_kicad_lib,
                        lib_cache=fp_lib_cache,
                    )
                    replaced = adapt_footprint_ast(
                        base_ast,
                        fp_spec=t_fp or info["footprint"],
                        ref=ref,
                        value=t_data["value"],
                        x_mm=t_data["x_mm"],
                        y_mm=t_data["y_mm"],
                        rot_deg=t_data["rot_deg"],
                        layer=t_data["layer"],
                        pins=t_pins,
                        net_to_id=eco_net_to_id,
                        sch_uuid=(ref_to_sch_uuid.get(ref) or info["sch_uuid"] or None) if not is_hole else None,
                        dnp=t_data.get("dnp", False),
                        locked=t_data["locked"],
                        lcsc=t_data.get("lcsc", ""),
                        mpn=t_data.get("mpn", ""),
                        datasheet=t_data.get("datasheet", ""),
                    )
                    last_fp_out_idx = len(new_root)
                    new_root.append(replaced)
                else:
                    fp_node = copy.deepcopy(item)
                    is_back = info["layer"] == "B.Cu"
                    if _patch_footprint_property(fp_node, "Value", t_data["value"], is_back=is_back):
                        changes.append("value")
                    if not is_hole:
                        for prop_k, spec_k in (("Datasheet", "datasheet"), ("LCSC", "lcsc"), ("MPN", "mpn")):
                            new_pv = t_data.get(spec_k, "")
                            if new_pv != info[spec_k]:
                                if _patch_footprint_property(
                                    fp_node, prop_k, new_pv, is_back=is_back, create_if_missing=bool(new_pv)
                                ):
                                    changes.append(spec_k)
                        if _patch_footprint_dnp(fp_node, bool(t_data.get("dnp", False))):
                            changes.append("dnp")
                        if eff_sch_path is not None and ref in ref_to_sch_uuid:
                            new_sch_u = ref_to_sch_uuid[ref]
                            if new_sch_u and new_sch_u != info["sch_uuid"]:
                                psub = find_sub(fp_node, "path")
                                if psub is not None and len(psub) >= 2:
                                    psub[1] = QuotedStr(f"/{new_sch_u}")
                                else:
                                    fp_node.append(["path", QuotedStr(f"/{new_sch_u}")])
                                changes.append("sch_uuid")

                    # Patch pad nets surgically in place
                    pads_changed = False
                    for pad in find_all_sub(fp_node, "pad"):
                        pnum = str(pad[1]).strip() if len(pad) >= 2 else ""
                        ptype = str(pad[2]).lower() if len(pad) >= 3 else ""
                        if not pnum or ptype == "np_thru_hole":
                            continue
                        new_net = t_pins.get(pnum, "")
                        new_nid = eco_net_to_id.get(new_net, 0) if new_net else 0
                        pnet = find_sub(pad, "net")
                        old_nid = 0
                        old_net = ""
                        if pnet is not None:
                            try:
                                old_nid = int(pnet[1]) if len(pnet) >= 2 else 0
                            except (TypeError, ValueError):
                                old_nid = 0
                            old_net = str(pnet[2]) if len(pnet) >= 3 else existing_nets.get(old_nid, "")
                        if old_nid != new_nid or old_net != new_net:
                            if pnet is not None:
                                pnet[:] = ["net", new_nid, QuotedStr(new_net)]
                            else:
                                pad.append(["net", new_nid, QuotedStr(new_net)])
                            pads_changed = True
                    if pads_changed:
                        changes.append("pins")

                    if sync_poses:
                        if _patch_footprint_pose_in_place(
                            fp_node,
                            x_mm=t_data["x_mm"],
                            y_mm=t_data["y_mm"],
                            rot_deg=t_data["rot_deg"],
                            locked=t_data["locked"],
                        ):
                            changes.append("pose")

                    last_fp_out_idx = len(new_root)
                    new_root.append(fp_node)

            if changes:
                updated_entries.append({"ref": ref, "changes": changes})
            else:
                unchanged_refs.append(ref)
            continue

        new_root.append(item)

    # Insert newly added footprints & mounting holes
    new_fp_nodes: list[list] = []
    for ref in target_order:
        if ref in matched_refs:
            continue
        added_refs.append(ref)
        t_entry = targets[ref]
        t_data = t_entry["data"]
        t_pins = t_entry["pins"]
        is_hole = t_entry["kind"] == "mounting_hole"
        fp_spec = t_data["footprint"]
        base_ast = _load_fp_base_ast(
            fp_spec,
            t_pins,
            is_mounting_hole=is_hole,
            drill_mm=t_data.get("drill_mm", 3.2),
            pad_mm=t_data.get("pad_mm"),
            search_dirs=search_fp_dirs,
            no_kicad_lib=no_kicad_lib,
            lib_cache=fp_lib_cache,
        )
        new_fp_nodes.append(
            adapt_footprint_ast(
                base_ast,
                fp_spec=fp_spec,
                ref=ref,
                value=t_data["value"],
                x_mm=t_data["x_mm"],
                y_mm=t_data["y_mm"],
                rot_deg=t_data["rot_deg"],
                layer=t_data["layer"],
                pins=t_pins,
                net_to_id=eco_net_to_id,
                sch_uuid=ref_to_sch_uuid.get(ref) if not is_hole else None,
                dnp=t_data.get("dnp", False),
                locked=t_data["locked"],
                lcsc=t_data.get("lcsc", ""),
                mpn=t_data.get("mpn", ""),
                datasheet=t_data.get("datasheet", ""),
            )
        )

    # Re-insert reconciled `(net ...)` nodes
    net_nodes = [["net", nid, QuotedStr(nname)] for nname, nid in sorted(eco_net_to_id.items(), key=lambda kv: kv[1])]
    if first_net_idx is None:
        insert_net_at = 1
        for idx, it in enumerate(new_root):
            if isinstance(it, list) and it and it[0] in ("version", "generator", "generator_version", "general", "paper", "layers", "setup"):
                insert_net_at = idx + 1
    else:
        insert_net_at = first_net_idx

    new_root[insert_net_at:insert_net_at] = net_nodes
    if last_fp_out_idx is not None and last_fp_out_idx >= insert_net_at:
        last_fp_out_idx += len(net_nodes)

    if new_fp_nodes:
        if last_fp_out_idx is not None:
            insert_fp_at = last_fp_out_idx + 1
        else:
            insert_fp_at = insert_net_at + len(net_nodes)
        new_root[insert_fp_at:insert_fp_at] = new_fp_nodes

    # Board outline & thickness sync (only mutate Edge.Cuts if changed)
    board_changed = False
    pcb_outline = extract_pcb_board_outline(new_root)
    if pcb_outline.get("thickness_mm") is None or abs(float(pcb_outline["thickness_mm"]) - contract["board"]["thickness_mm"]) > 1e-4:
        gen_sub = find_sub(new_root, "general")
        if gen_sub is not None:
            thick_sub = find_sub(gen_sub, "thickness")
            if thick_sub is not None and len(thick_sub) >= 2:
                thick_sub[1] = contract["board"]["thickness_mm"]
            else:
                gen_sub.append(["thickness", contract["board"]["thickness_mm"]])
            board_changed = True

    if not _board_outline_matches(pcb_outline, contract["board"]):
        filtered_root: list[Any] = []
        edge_insert_idx: int | None = None
        for idx, it in enumerate(new_root):
            if (
                isinstance(it, list)
                and it
                and it[0] in ("gr_rect", "gr_poly", "gr_circle", "gr_line", "gr_arc")
                and find_sub(it, "layer") is not None
                and len(find_sub(it, "layer") or []) >= 2
                and str((find_sub(it, "layer") or ["", ""])[1]) == "Edge.Cuts"
            ):
                if edge_insert_idx is None:
                    edge_insert_idx = len(filtered_root)
                continue
            filtered_root.append(it)
        if edge_insert_idx is None:
            edge_insert_idx = insert_net_at + len(net_nodes)
        edge_nodes = _build_edge_cuts_nodes(contract["board"])
        filtered_root[edge_insert_idx:edge_insert_idx] = edge_nodes
        new_root = filtered_root
        board_changed = True

    # Keepouts sync (only when explicitly present in raw design.json)
    keepouts_changed = False
    if explicit_keepouts:
        existing_ko = extract_pcb_keepouts(new_root)
        if _keepouts_canonical_signature(existing_ko) != _keepouts_canonical_signature(contract["keepouts"]):
            new_root = [
                it
                for it in new_root
                if not (isinstance(it, list) and it and it[0] == "zone" and find_sub(it, "keepout") is not None)
            ]
            for ko in contract["keepouts"]:
                new_root.append(_build_keepout_zone_node(ko))
            keepouts_changed = True

    # Pours sync (only when explicitly present in raw design.json; preserves unchanged pours & filled_polygon)
    pours_changed = False
    if explicit_pours:
        existing_pours = extract_pcb_pours(new_root, existing_nets)
        by_key_existing: dict[tuple[str, str], list[tuple[int, dict[str, Any]]]] = {}
        for r_idx, pmeta in existing_pours:
            by_key_existing.setdefault((pmeta["net"], pmeta["layer"]), []).append((r_idx, pmeta))

        remove_zone_indices = {r_idx for r_idx, _ in existing_pours}
        pours_to_append: list[list] = []
        used_existing_indices: set[int] = set()

        for pour in contract["pours"]:
            key = (pour["net"], pour["layer"])
            cand_list = [entry for entry in by_key_existing.get(key, []) if entry[0] not in used_existing_indices]
            matched_idx: int | None = None
            for r_idx, pmeta in cand_list:
                pts_match = len(pmeta["points_mm"]) == len(pour["points_mm"]) and all(
                    abs(a[0] - b[0]) <= 1e-3 and abs(a[1] - b[1]) <= 1e-3
                    for a, b in zip(pmeta["points_mm"], pour["points_mm"])
                )
                if (
                    pts_match
                    and pmeta["priority"] == pour["priority"]
                    and abs(pmeta["clearance_mm"] - pour["clearance_mm"]) <= 1e-4
                ):
                    matched_idx = r_idx
                    break
            if matched_idx is not None:
                used_existing_indices.add(matched_idx)
                remove_zone_indices.discard(matched_idx)
                copper_preserved["pour_zone"] += 1
            else:
                pours_to_append.append(_build_pour_zone_node(pour, eco_net_to_id))
                pours_changed = True

        if remove_zone_indices:
            pours_changed = True
            new_root = [it for idx, it in enumerate(new_root) if idx not in remove_zone_indices]
        new_root.extend(pours_to_append)
    else:
        copper_preserved["pour_zone"] = len(extract_pcb_pours(new_root, existing_nets))

    # Sync .kicad_pro & .kicad_dru
    fab_rules: dict[str, Any] | None = None
    if contract.get("fab"):
        if __package__ == "scripts._eco":
            from .. import calc_impedance
        else:
            import calc_impedance
        fab_rules = calc_impedance.compute_fab_rules(contract)

    pro_path = pcb_path.with_suffix(".kicad_pro")
    pro_data: dict[str, Any] | None = None
    if contract["netclasses"] or fab_rules is not None or pro_path.is_file():
        fresh_pro = build_kicad_pro(contract, fab_rules=fab_rules)
        if pro_path.is_file():
            try:
                existing_pro = json.loads(pro_path.read_text(encoding="utf-8-sig"))
                if isinstance(existing_pro, dict):
                    existing_pro["net_settings"] = fresh_pro["net_settings"]
                    pro_data = existing_pro
            except (OSError, json.JSONDecodeError):
                pro_data = fresh_pro
        else:
            pro_data = fresh_pro

    dru_path = pcb_path.with_suffix(".kicad_dru") if fab_rules is not None else None

    backups: list[str] = []
    written_files: list[str] = []
    if not dry_run:
        if not no_backup:
            for target_f in (pcb_path, eff_sch_path, pro_path if pro_data is not None else None, dru_path):
                if target_f is not None:
                    bak = backup_file(target_f)
                    if bak is not None:
                        backups.append(str(bak))

        write_utf8_no_bom(pcb_path, dump_sexp(new_root) + "\n")
        written_files.append(str(pcb_path))

        if eff_sch_path is not None:
            write_utf8_no_bom(eff_sch_path, dump_sexp(sch_ast) + "\n")
            written_files.append(str(eff_sch_path))

        if pro_data is not None:
            write_utf8_no_bom(pro_path, json.dumps(pro_data, indent=2) + "\n")
            written_files.append(str(pro_path))

        if dru_path is not None and fab_rules is not None:
            write_utf8_no_bom(dru_path, fab_rules["merged_dru"])
            written_files.append(str(dru_path))

    return {
        "direction": "forward",
        "spec": str(spec_path),
        "pcb": str(pcb_path),
        "sch": str(eff_sch_path) if eff_sch_path is not None else None,
        "dry_run": bool(dry_run),
        "sync_poses": bool(sync_poses),
        "keep_orphan_copper": bool(keep_orphan_copper),
        "backups": backups,
        "written_files": written_files,
        "symbol_fallbacks": symbol_fallbacks,
        "nets": {
            "added": added_nets,
            "removed": removed_nets,
            "total": len(eco_net_to_id) - 1,
        },
        "components": {
            "added": added_refs,
            "removed": removed_refs,
            "updated": updated_entries,
            "unchanged": unchanged_refs,
        },
        "board_changed": board_changed,
        "keepouts_changed": keepouts_changed,
        "pours_changed": pours_changed,
        "copper": {
            "preserved": copper_preserved,
            "pruned": copper_pruned,
            "reassigned_net0": copper_reassigned,
        },
    }
