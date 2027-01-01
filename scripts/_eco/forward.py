"""Forward ECO: incrementally sync `design.json` (Contract v2) into existing KiCad project files."""

from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from _sexp import QuotedStr, dump_sexp, find_all_sub, find_sub, parse_sexp, parse_xy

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
    from .._placement.geometry import _is_finite_float, local_to_board_xy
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
    from _placement.geometry import _is_finite_float, local_to_board_xy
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


def _sha256_file(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _reconcile_net_ids(
    existing_nets: dict[int, str],
    contract: dict[str, Any],
    resolved_pins_by_ref: dict[str, dict[str, str]],
) -> tuple[dict[str, int], list[str], set[int], list[str]]:
    """Reconcile target nets with existing PCB net IDs without shifting surviving net IDs."""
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
    return eco_net_to_id, removed_nets, removed_net_ids, added_nets


def _prepare_pro_and_dru(
    pcb_path: Path,
    contract: dict[str, Any],
) -> tuple[Path, dict[str, Any] | None, Path | None, dict[str, Any] | None]:
    """Build updated .kicad_pro data and optional fab_rules/.kicad_dru path."""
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
    return pro_path, pro_data, dru_path, fab_rules


def _write_eco_outputs(
    *,
    pcb_path: Path,
    new_root: list[Any],
    eff_sch_path: Path | None,
    sch_ast: list[Any],
    pro_path: Path,
    pro_data: dict[str, Any] | None,
    dru_path: Path | None,
    fab_rules: dict[str, Any] | None,
    preserve_sch: bool,
    dry_run: bool,
    no_backup: bool,
) -> tuple[list[str], list[str]]:
    """Back up and atomically write Forward ECO outputs while enforcing preserve_sch."""
    backups: list[str] = []
    written_files: list[str] = []
    if dry_run:
        return backups, written_files

    write_sch_target = None if preserve_sch else eff_sch_path
    if not no_backup:
        for target_f in (pcb_path, write_sch_target, pro_path if pro_data is not None else None, dru_path):
            if target_f is not None:
                bak = backup_file(target_f)
                if bak is not None:
                    backups.append(str(bak))

    write_utf8_no_bom(pcb_path, dump_sexp(new_root) + "\n")
    written_files.append(str(pcb_path))

    if write_sch_target is not None:
        write_utf8_no_bom(write_sch_target, dump_sexp(sch_ast) + "\n")
        written_files.append(str(write_sch_target))

    if pro_data is not None:
        write_utf8_no_bom(pro_path, json.dumps(pro_data, indent=2) + "\n")
        written_files.append(str(pro_path))

    if dru_path is not None and fab_rules is not None:
        write_utf8_no_bom(dru_path, fab_rules["merged_dru"])
        written_files.append(str(dru_path))

    return backups, written_files


def _collect_pcb_nets_compat(pcb_root: list[Any]) -> tuple[dict[int, str], dict[str, int], bool]:
    """Extract net table supporting both KiCad 8/9 integer nets and KiCad 10 string `(net \"NAME\")`."""
    existing_nets = extract_pcb_nets(pcb_root)
    known_names = {name for name in existing_nets.values() if name}
    str_names: list[str] = []
    seen_str: set[str] = set()
    has_str_nets = False

    def _record_net_sub(net_sub: list[Any] | None) -> None:
        nonlocal has_str_nets
        if not net_sub or len(net_sub) < 2:
            return
        if len(net_sub) >= 3:
            nm = str(net_sub[2]).strip()
            if nm and nm not in known_names and nm not in seen_str:
                seen_str.add(nm)
                str_names.append(nm)
            return
        raw = str(net_sub[1]).strip()
        if not raw:
            return
        try:
            int(raw)
        except (TypeError, ValueError):
            has_str_nets = True
            if raw not in known_names and raw not in seen_str:
                seen_str.add(raw)
                str_names.append(raw)

    for item in pcb_root:
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag in ("segment", "arc", "via"):
            _record_net_sub(find_sub(item, "net"))
        elif tag == "zone" and find_sub(item, "keepout") is None:
            _record_net_sub(find_sub(item, "net"))
            nn = find_sub(item, "net_name")
            if nn and len(nn) >= 2:
                nm = str(nn[1]).strip()
                if nm and nm not in known_names and nm not in seen_str:
                    seen_str.add(nm)
                    str_names.append(nm)
        elif tag == "footprint":
            for pad in find_all_sub(item, "pad"):
                _record_net_sub(find_sub(pad, "net"))

    next_id = max(existing_nets.keys(), default=0) + 1
    for nm in str_names:
        existing_nets[next_id] = nm
        next_id += 1
    name_to_id = {name: nid for nid, name in existing_nets.items() if name}
    return existing_nets, name_to_id, has_str_nets


def _parse_net_ref(
    net_sub: list[Any] | None,
    existing_nets: dict[int, str],
    existing_name_to_id: dict[str, int],
) -> tuple[int, str, bool]:
    """Return `(net_id, net_name, is_string_ref)` for integer or KiCad 10 string `(net ...)` nodes."""
    if not net_sub or len(net_sub) < 2:
        return 0, "", False
    if len(net_sub) >= 3:
        try:
            nid = int(net_sub[1])
        except (TypeError, ValueError):
            nid = 0
        nm = str(net_sub[2])
        if not nm and nid:
            nm = existing_nets.get(nid, "")
        return nid, nm, False
    raw = str(net_sub[1])
    try:
        nid = int(raw)
        return nid, existing_nets.get(nid, ""), False
    except (TypeError, ValueError):
        return existing_name_to_id.get(raw, 0), raw, True


def _filter_or_prune_copper(
    item: list[Any],
    tag: str,
    removed_net_ids: set[int],
    keep_orphan_copper: bool,
    copper_preserved: dict[str, int],
    copper_pruned: dict[str, int],
    copper_reassigned: dict[str, int],
    *,
    existing_nets: dict[int, str] | None = None,
    existing_name_to_id: dict[str, int] | None = None,
    eco_net_to_id: dict[str, int] | None = None,
) -> list[Any] | None:
    """Preserve, reassign to net 0, or prune a copper item (`segment`, `arc`, `via`, `zone`)."""
    net_sub = find_sub(item, "net")
    ex_nets = existing_nets or {}
    ex_n2i = existing_name_to_id or {}
    nid, nname, is_str = _parse_net_ref(net_sub, ex_nets, ex_n2i)
    if tag == "zone" and not nname:
        nn_sub = find_sub(item, "net_name")
        if nn_sub and len(nn_sub) >= 2:
            nname = str(nn_sub[1]).strip()
            if nid == 0 and nname:
                nid = ex_n2i.get(nname, 0)
    if tag == "zone":
        if nid in removed_net_ids:
            if keep_orphan_copper:
                if net_sub is not None and len(net_sub) >= 2:
                    net_sub[1] = 0
                nn_sub = find_sub(item, "net_name")
                if nn_sub is not None and len(nn_sub) >= 2:
                    nn_sub[1] = QuotedStr("")
                copper_reassigned["pour_zone"] += 1
                return item
            copper_pruned["pour_zone"] += 1
            return None
        if is_str and net_sub is not None and eco_net_to_id is not None and nname in eco_net_to_id:
            net_sub[1] = eco_net_to_id[nname]
            if find_sub(item, "net_name") is None:
                net_idx = next((idx for idx, el in enumerate(item) if el is net_sub), 1)
                item.insert(net_idx + 1, ["net_name", QuotedStr(nname)])
        return item

    if nid in removed_net_ids:
        if keep_orphan_copper:
            if net_sub is not None and len(net_sub) >= 2:
                net_sub[1] = 0
            copper_reassigned[tag] += 1
            return item
        copper_pruned[tag] += 1
        return None
    if is_str and net_sub is not None and eco_net_to_id is not None and nname in eco_net_to_id:
        net_sub[1] = eco_net_to_id[nname]
    copper_preserved[tag] += 1
    return item


def _sync_existing_footprint(
    item: list[Any],
    info: dict[str, Any],
    t_entry: dict[str, Any],
    *,
    existing_nets: dict[int, str],
    existing_name_to_id: dict[str, int] | None = None,
    has_str_nets: bool = False,
    eco_net_to_id: dict[str, int],
    ref_to_sch_uuid: dict[str, str],
    eff_sch_path: Path | None,
    sync_poses: bool,
    search_fp_dirs: list[Path],
    no_kicad_lib: bool,
    fp_lib_cache: dict[str, list | None],
) -> tuple[list[Any], list[str]]:
    """Reconcile an existing `.kicad_pcb` footprint against its target Contract entry."""
    ref = info["ref"]
    t_data, t_pins = t_entry["data"], t_entry["pins"]
    is_hole = t_entry["kind"] == "mounting_hole"
    t_fp = t_data["footprint"]
    fp_changed = bool(t_fp and t_fp != info["footprint"])
    changes: list[str] = []

    is_locked_target = bool(t_data.get("locked"))
    pose_diff = (
        abs(t_data["x_mm"] - info["x_mm"]) > 1e-4
        or abs(t_data["y_mm"] - info["y_mm"]) > 1e-4
        or abs((t_data["rot_deg"] - info["rot_deg"]) % 360.0) > 1e-4
    )
    layer_diff = t_data["layer"] != info["layer"]
    eff_sync_poses = bool(sync_poses or is_locked_target)
    is_forced_locked = bool((not sync_poses) and is_locked_target and (pose_diff or layer_diff))

    if fp_changed or (eff_sync_poses and layer_diff):
        if fp_changed:
            changes.append("footprint")
            use_x = t_data["x_mm"] if eff_sync_poses else info["x_mm"]
            use_y = t_data["y_mm"] if eff_sync_poses else info["y_mm"]
            use_rot = t_data["rot_deg"] if eff_sync_poses else info["rot_deg"]
            use_layer = t_data["layer"] if eff_sync_poses else info["layer"]
            use_locked = t_data["locked"] if eff_sync_poses else info["locked"]
            if eff_sync_poses and pose_diff:
                changes.append("pose")
            if eff_sync_poses and layer_diff:
                changes.append("layer")
            if is_forced_locked:
                changes.append("forced_locked_pose")
        else:
            changes.extend(["layer", "pose"])
            if is_forced_locked:
                changes.append("forced_locked_pose")
            use_x, use_y, use_rot, use_layer, use_locked = (
                t_data["x_mm"], t_data["y_mm"], t_data["rot_deg"], t_data["layer"], t_data["locked"]
            )
        base_ast = _load_fp_base_ast(
            t_fp or info["footprint"], t_pins, is_mounting_hole=is_hole,
            drill_mm=t_data.get("drill_mm", 3.2), pad_mm=t_data.get("pad_mm"),
            search_dirs=search_fp_dirs, no_kicad_lib=no_kicad_lib, lib_cache=fp_lib_cache,
        )
        replaced = adapt_footprint_ast(
            base_ast, fp_spec=t_fp or info["footprint"], ref=ref, value=t_data["value"],
            x_mm=use_x, y_mm=use_y, rot_deg=use_rot, layer=use_layer, pins=t_pins,
            net_to_id=eco_net_to_id,
            sch_uuid=(t_data.get("sch_path") or ref_to_sch_uuid.get(ref) or info["sch_uuid"] or None) if not is_hole else None,
            dnp=t_data.get("dnp", False), locked=use_locked,
            lcsc=t_data.get("lcsc", ""), mpn=t_data.get("mpn", ""), datasheet=t_data.get("datasheet", ""),
        )
        return replaced, changes

    fp_node = copy.deepcopy(item)
    is_back = info["layer"] == "B.Cu"
    if _patch_footprint_property(fp_node, "Value", t_data["value"], is_back=is_back):
        changes.append("value")
    if not is_hole:
        for prop_k, spec_k in (("Datasheet", "datasheet"), ("LCSC", "lcsc"), ("MPN", "mpn")):
            new_pv = t_data.get(spec_k, "")
            if new_pv != info[spec_k] and _patch_footprint_property(fp_node, prop_k, new_pv, is_back=is_back, create_if_missing=bool(new_pv)):
                changes.append(spec_k)
        if _patch_footprint_dnp(fp_node, bool(t_data.get("dnp", False))):
            changes.append("dnp")
        new_sch_path_raw = t_data.get("sch_path") or (ref_to_sch_uuid.get(ref) if eff_sch_path is not None else None)
        if new_sch_path_raw:
            norm_new_path = new_sch_path_raw if new_sch_path_raw.startswith("/") else f"/{new_sch_path_raw}"
            psub = find_sub(fp_node, "path")
            cur_path = str(psub[1]).strip() if psub is not None and len(psub) >= 2 else ""
            if cur_path != norm_new_path:
                if psub is not None and len(psub) >= 2:
                    psub[1] = QuotedStr(norm_new_path)
                else:
                    fp_node.append(["path", QuotedStr(norm_new_path)])
                changes.append("sch_uuid")

    if _patch_footprint_pads(fp_node, t_pins, eco_net_to_id, existing_nets, existing_name_to_id=existing_name_to_id, has_str_nets=has_str_nets):
        changes.append("pins")
    if eff_sync_poses and _patch_footprint_pose_in_place(fp_node, x_mm=t_data["x_mm"], y_mm=t_data["y_mm"], rot_deg=t_data["rot_deg"], locked=t_data["locked"]):
        changes.append("pose")
        if is_forced_locked:
            changes.append("forced_locked_pose")
    return fp_node, changes


def _patch_footprint_pads(
    fp_node: list[Any],
    t_pins: dict[str, str],
    eco_net_to_id: dict[str, int],
    existing_nets: dict[int, str],
    *,
    existing_name_to_id: dict[str, int] | None = None,
    has_str_nets: bool = False,
) -> bool:
    """Update pad net assignments in place and return True if any pad changed semantically."""
    pads_changed = False
    ex_n2i = existing_name_to_id or {name: nid for nid, name in existing_nets.items() if name}
    for pad in find_all_sub(fp_node, "pad"):
        pnum = str(pad[1]).strip() if len(pad) >= 2 else ""
        ptype = str(pad[2]).lower() if len(pad) >= 3 else ""
        if not pnum or ptype == "np_thru_hole":
            continue
        new_net = t_pins.get(pnum, "")
        new_nid = eco_net_to_id.get(new_net, 0) if new_net else 0
        pnet = find_sub(pad, "net")
        old_nid, old_net, is_str = _parse_net_ref(pnet, existing_nets, ex_n2i)
        sem_changed = (old_net != new_net) or (not (is_str or has_str_nets) and old_nid != new_nid)
        if sem_changed or is_str or old_nid != new_nid or old_net != new_net:
            if pnet is not None:
                pnet[:] = ["net", new_nid, QuotedStr(new_net)]
            else:
                pad.append(["net", new_nid, QuotedStr(new_net)])
            if sem_changed:
                pads_changed = True
    return pads_changed


def _sync_outline_keepouts_pours(
    new_root: list[Any],
    *,
    contract: dict[str, Any],
    existing_nets: dict[int, str],
    eco_net_to_id: dict[str, int],
    insert_net_at: int,
    net_nodes_len: int,
    explicit_keepouts: bool,
    explicit_pours: bool,
    copper_preserved: dict[str, int],
) -> tuple[list[Any], bool, bool, bool]:
    """Sync board thickness/Edge.Cuts, keepouts, and copper pours on `new_root`."""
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
        for it in new_root:
            if (
                isinstance(it, list) and it and it[0] in ("gr_rect", "gr_poly", "gr_circle", "gr_line", "gr_arc")
                and find_sub(it, "layer") is not None and len(find_sub(it, "layer") or []) >= 2
                and str((find_sub(it, "layer") or ["", ""])[1]) == "Edge.Cuts"
            ):
                if edge_insert_idx is None:
                    edge_insert_idx = len(filtered_root)
                continue
            filtered_root.append(it)
        if edge_insert_idx is None:
            edge_insert_idx = insert_net_at + net_nodes_len
        filtered_root[edge_insert_idx:edge_insert_idx] = _build_edge_cuts_nodes(contract["board"])
        new_root = filtered_root
        board_changed = True

    keepouts_changed = False
    if explicit_keepouts:
        existing_ko = extract_pcb_keepouts(new_root)
        if _keepouts_canonical_signature(existing_ko) != _keepouts_canonical_signature(contract["keepouts"]):
            new_root = [it for it in new_root if not (isinstance(it, list) and it and it[0] == "zone" and find_sub(it, "keepout") is not None)]
            new_root.extend(_build_keepout_zone_node(ko) for ko in contract["keepouts"])
            keepouts_changed = True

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
            cand_list = [e for e in by_key_existing.get((pour["net"], pour["layer"]), []) if e[0] not in used_existing_indices]
            matched_idx = next(
                (
                    r_idx for r_idx, pmeta in cand_list
                    if len(pmeta["points_mm"]) == len(pour["points_mm"])
                    and all(abs(a[0] - b[0]) <= 1e-3 and abs(a[1] - b[1]) <= 1e-3 for a, b in zip(pmeta["points_mm"], pour["points_mm"]))
                    and pmeta["priority"] == pour["priority"]
                    and abs(pmeta["clearance_mm"] - pour["clearance_mm"]) <= 1e-4
                ),
                None,
            )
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
    return new_root, board_changed, keepouts_changed, pours_changed


def _insert_new_footprints(
    target_order: list[str],
    targets: dict[str, dict[str, Any]],
    matched_refs: set[str],
    *,
    eco_net_to_id: dict[str, int],
    ref_to_sch_uuid: dict[str, str],
    search_fp_dirs: list[Path],
    no_kicad_lib: bool,
    fp_lib_cache: dict[str, list | None],
) -> tuple[list[str], list[list]]:
    """Build footprint AST nodes for newly added components and mounting holes."""
    added_refs: list[str] = []
    new_fp_nodes: list[list] = []
    for ref in target_order:
        if ref in matched_refs:
            continue
        added_refs.append(ref)
        t_entry = targets[ref]
        t_data, t_pins, is_hole = t_entry["data"], t_entry["pins"], t_entry["kind"] == "mounting_hole"
        base_ast = _load_fp_base_ast(
            t_data["footprint"], t_pins, is_mounting_hole=is_hole, drill_mm=t_data.get("drill_mm", 3.2),
            pad_mm=t_data.get("pad_mm"), search_dirs=search_fp_dirs, no_kicad_lib=no_kicad_lib, lib_cache=fp_lib_cache,
        )
        new_fp_nodes.append(
            adapt_footprint_ast(
                base_ast, fp_spec=t_data["footprint"], ref=ref, value=t_data["value"],
                x_mm=t_data["x_mm"], y_mm=t_data["y_mm"], rot_deg=t_data["rot_deg"], layer=t_data["layer"],
                pins=t_pins, net_to_id=eco_net_to_id,
                sch_uuid=(t_data.get("sch_path") or ref_to_sch_uuid.get(ref)) if not is_hole else None,
                dnp=t_data.get("dnp", False), locked=t_data["locked"],
                lcsc=t_data.get("lcsc", ""), mpn=t_data.get("mpn", ""), datasheet=t_data.get("datasheet", ""),
            )
        )
    return added_refs, new_fp_nodes


def _extract_old_footprint_pads(
    fp_node: list[Any],
    info: dict[str, Any],
    existing_nets: dict[int, str],
    existing_name_to_id: dict[str, int] | None = None,
) -> list[tuple[int, float, float, float, set[str]]]:
    """Return old world pad footprints `(net_id, wx, wy, radius_mm, layers)` before a pose move."""
    fx, fy, frot = float(info["x_mm"]), float(info["y_mm"]), float(info["rot_deg"])
    fp_layer = str(info.get("layer") or "F.Cu")
    ex_n2i = existing_name_to_id or {name: nid for nid, name in existing_nets.items() if name}
    pads_out: list[tuple[int, float, float, float, set[str]]] = []
    for pad in find_all_sub(fp_node, "pad"):
        ptype = str(pad[2]).lower() if len(pad) >= 3 else ""
        if ptype == "np_thru_hole":
            continue
        pat = parse_xy(find_sub(pad, "at"))
        if pat is None:
            continue
        wx, wy = local_to_board_xy(pat[0], pat[1], fx, fy, frot)
        size_sub = find_sub(pad, "size")
        rad = 0.4
        if size_sub and len(size_sub) >= 2:
            ok_w, wv = _is_finite_float(size_sub[1])
            ok_h, hv = _is_finite_float(size_sub[2]) if len(size_sub) >= 3 else (ok_w, wv)
            if ok_w:
                rad = 0.5 * max(abs(wv), abs(hv) if ok_h else abs(wv))
        layers_sub = find_sub(pad, "layers")
        pad_layers = {str(tok) for tok in layers_sub[1:]} if layers_sub and len(layers_sub) >= 2 else {fp_layer}
        nid, _nname, _is_str = _parse_net_ref(find_sub(pad, "net"), existing_nets, ex_n2i)
        pads_out.append((nid, wx, wy, rad, pad_layers))
    return pads_out


def _copper_touches_moved_pads(
    item: list[Any],
    moved_old_pads: list[tuple[int, float, float, float, set[str]]],
    *,
    existing_nets: dict[int, str] | None = None,
    existing_name_to_id: dict[str, int] | None = None,
    eco_net_to_id: dict[str, int] | None = None,
) -> bool:
    """Return True if a segment/arc endpoint or via center touches an old pad of a moved footprint."""
    tag = item[0]
    ex_nets = existing_nets or {}
    ex_n2i = existing_name_to_id or {}
    item_nid, item_nname, _is_str = _parse_net_ref(find_sub(item, "net"), ex_nets, ex_n2i)
    if eco_net_to_id is not None and item_nid in eco_net_to_id.values():
        pass
    elif item_nname and ex_n2i:
        item_nid = ex_n2i.get(item_nname, item_nid)
    pts: list[tuple[float, float]] = []
    item_layer: str | None = None
    if tag in ("segment", "arc"):
        s = parse_xy(find_sub(item, "start"))
        e = parse_xy(find_sub(item, "end"))
        if s is not None:
            pts.append(s)
        if e is not None:
            pts.append(e)
        lsub = find_sub(item, "layer")
        item_layer = str(lsub[1]) if lsub and len(lsub) >= 2 else None
    elif tag == "via":
        at = parse_xy(find_sub(item, "at"))
        if at is not None:
            pts.append(at)
    if not pts:
        return False

    for pad_nid, px, py, prad, players in moved_old_pads:
        if item_nid != 0 and pad_nid != 0 and item_nid != pad_nid:
            continue
        if item_layer is not None and "*.Cu" not in players and item_layer not in players:
            continue
        thresh = prad + 0.15
        for qx, qy in pts:
            if math.hypot(qx - px, qy - py) <= thresh:
                return True
    return False


def _prune_moved_pad_copper(
    new_root: list[Any],
    moved_old_pads: list[tuple[int, float, float, float, set[str]]],
    *,
    keep_orphan_copper: bool,
    copper_preserved: dict[str, int],
    copper_pruned: dict[str, int],
    existing_nets: dict[int, str] | None = None,
    existing_name_to_id: dict[str, int] | None = None,
    eco_net_to_id: dict[str, int] | None = None,
) -> list[Any]:
    """Prune stale copper touching old pads of moved footprints unless keep_orphan_copper is set."""
    if not moved_old_pads or keep_orphan_copper:
        return new_root
    pruned_root: list[Any] = []
    for it in new_root:
        if isinstance(it, list) and it and it[0] in ("segment", "arc", "via") and _copper_touches_moved_pads(
            it, moved_old_pads, existing_nets=existing_nets, existing_name_to_id=existing_name_to_id, eco_net_to_id=eco_net_to_id
        ):
            ckey = it[0]
            if copper_preserved[ckey] > 0:
                copper_preserved[ckey] -= 1
            copper_pruned[ckey] += 1
            continue
        pruned_root.append(it)
    return pruned_root


def _sync_footprints_and_zones(
    pcb_root: list[Any],
    *,
    contract: dict[str, Any],
    raw_spec: dict[str, Any],
    existing_nets: dict[int, str],
    existing_name_to_id: dict[str, int] | None = None,
    has_str_nets: bool = False,
    eco_net_to_id: dict[str, int],
    removed_net_ids: set[int],
    resolved_pins_by_ref: dict[str, dict[str, str]],
    ref_to_sch_uuid: dict[str, str],
    eff_sch_path: Path | None,
    sync_poses: bool,
    keep_orphan_copper: bool,
    footprints_dirs: list[Path] | None,
    no_kicad_lib: bool,
) -> dict[str, Any]:
    """Reconcile footprints, copper items, nets, board outline, keepouts, and pours."""
    copper_preserved = {"segment": 0, "arc": 0, "via": 0, "pour_zone": 0}
    copper_pruned = {"segment": 0, "arc": 0, "via": 0, "pour_zone": 0}
    copper_reassigned = {"segment": 0, "arc": 0, "via": 0, "pour_zone": 0}

    targets: dict[str, dict[str, Any]] = {}
    target_order: list[str] = []
    for comp in contract["components"]:
        ref = comp["ref"]
        targets[ref] = {"kind": "component", "data": comp, "pins": resolved_pins_by_ref.get(ref, comp["pins"])}
        target_order.append(ref)
    for hole in contract["mounting_holes"]:
        ref = hole["ref"]
        targets[ref] = {"kind": "mounting_hole", "data": hole, "pins": {"1": hole["net"]} if hole["net"] else {}}
        target_order.append(ref)

    search_fp_dirs = [] if no_kicad_lib else find_footprint_dirs(footprints_dirs)
    fp_lib_cache: dict[str, list | None] = {}
    removed_refs: list[str] = []
    updated_entries: list[dict[str, Any]] = []
    unchanged_refs: list[str] = []
    forced_locked_pose_updates: list[str] = []
    moved_old_pads: list[tuple[int, float, float, float, set[str]]] = []
    matched_refs: set[str] = set()
    new_root: list[Any] = []
    first_net_idx: int | None = None
    last_fp_out_idx: int | None = None

    for item in pcb_root:
        if not isinstance(item, list) or not item:
            new_root.append(item)
            continue
        tag = item[0]
        if tag == "net":
            if first_net_idx is None:
                first_net_idx = len(new_root)
            continue
        if tag in ("segment", "arc", "via") or (tag == "zone" and find_sub(item, "keepout") is None):
            kept = _filter_or_prune_copper(
                item, tag, removed_net_ids, keep_orphan_copper, copper_preserved, copper_pruned, copper_reassigned,
                existing_nets=existing_nets, existing_name_to_id=existing_name_to_id, eco_net_to_id=eco_net_to_id,
            )
            if kept is not None:
                new_root.append(kept)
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
            fp_out, changes = _sync_existing_footprint(
                item, info, targets[ref], existing_nets=existing_nets, existing_name_to_id=existing_name_to_id,
                has_str_nets=has_str_nets, eco_net_to_id=eco_net_to_id,
                ref_to_sch_uuid=ref_to_sch_uuid, eff_sch_path=eff_sch_path, sync_poses=sync_poses,
                search_fp_dirs=search_fp_dirs, no_kicad_lib=no_kicad_lib, fp_lib_cache=fp_lib_cache,
            )
            if "forced_locked_pose" in changes:
                forced_locked_pose_updates.append(ref)
            if any(c in changes for c in ("pose", "layer", "forced_locked_pose")):
                moved_old_pads.extend(_extract_old_footprint_pads(item, info, existing_nets, existing_name_to_id))
            last_fp_out_idx = len(new_root)
            new_root.append(fp_out)
            (updated_entries.append({"ref": ref, "changes": changes}) if changes else unchanged_refs.append(ref))
            continue
        new_root.append(item)

    added_refs, new_fp_nodes = _insert_new_footprints(
        target_order, targets, matched_refs, eco_net_to_id=eco_net_to_id, ref_to_sch_uuid=ref_to_sch_uuid,
        search_fp_dirs=search_fp_dirs, no_kicad_lib=no_kicad_lib, fp_lib_cache=fp_lib_cache,
    )

    net_nodes = [["net", nid, QuotedStr(nname)] for nname, nid in sorted(eco_net_to_id.items(), key=lambda kv: kv[1])]
    insert_net_at = first_net_idx if first_net_idx is not None else max(
        [1] + [idx + 1 for idx, it in enumerate(new_root) if isinstance(it, list) and it and it[0] in ("version", "generator", "generator_version", "general", "paper", "layers", "setup")]
    )
    new_root[insert_net_at:insert_net_at] = net_nodes
    if last_fp_out_idx is not None and last_fp_out_idx >= insert_net_at:
        last_fp_out_idx += len(net_nodes)
    if new_fp_nodes:
        insert_fp_at = (last_fp_out_idx + 1) if last_fp_out_idx is not None else (insert_net_at + len(net_nodes))
        new_root[insert_fp_at:insert_fp_at] = new_fp_nodes

    new_root = _prune_moved_pad_copper(
        new_root, moved_old_pads, keep_orphan_copper=keep_orphan_copper,
        copper_preserved=copper_preserved, copper_pruned=copper_pruned,
        existing_nets=existing_nets, existing_name_to_id=existing_name_to_id, eco_net_to_id=eco_net_to_id,
    )

    new_root, board_changed, keepouts_changed, pours_changed = _sync_outline_keepouts_pours(
        new_root, contract=contract, existing_nets=existing_nets, eco_net_to_id=eco_net_to_id,
        insert_net_at=insert_net_at, net_nodes_len=len(net_nodes),
        explicit_keepouts="keepouts" in raw_spec and raw_spec["keepouts"] is not None,
        explicit_pours="pours" in raw_spec and raw_spec["pours"] is not None,
        copper_preserved=copper_preserved,
    )
    return {
        "new_root": new_root, "added_refs": added_refs, "removed_refs": removed_refs,
        "updated_entries": updated_entries, "unchanged_refs": unchanged_refs,
        "forced_locked_pose_updates": forced_locked_pose_updates,
        "board_changed": board_changed, "keepouts_changed": keepouts_changed, "pours_changed": pours_changed,
        "copper_preserved": copper_preserved, "copper_pruned": copper_pruned, "copper_reassigned": copper_reassigned,
    }


def run_forward_eco(
    spec_path: Path,
    pcb_path: Path,
    *,
    sch_path: Path | None = None,
    pcb_only: bool = False,
    preserve_sch: bool = False,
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
    contract = validate_and_normalize_contract(raw_spec, default_project=spec_path.stem, base_dir=spec_path.parent)
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    if not isinstance(pcb_root, list) or not pcb_root or pcb_root[0] != "kicad_pcb":
        raise ValueError(f"Invalid .kicad_pcb S-expression: {pcb_path}")

    eff_preserve_sch = bool(preserve_sch or str(contract.get("source_of_truth") or "").lower() == "schematic")
    cand_sch = pcb_path.with_suffix(".kicad_sch")
    eff_sch_path: Path | None = None if pcb_only else (sch_path if sch_path is not None else (cand_sch if cand_sch.is_file() else None))
    sch_sha_before = _sha256_file(eff_sch_path) if eff_preserve_sch else None

    existing_nets, existing_name_to_id, has_str_nets = _collect_pcb_nets_compat(pcb_root)
    existing_sch_root_uuid, existing_sch_uuids = _extract_existing_sch_meta(eff_sch_path)
    for item in pcb_root:
        if isinstance(item, list) and item and item[0] == "footprint":
            info = extract_footprint_info(item, existing_nets)
            if info["ref"] and info["sch_uuid"] and info["ref"] not in existing_sch_uuids:
                existing_sch_uuids[info["ref"]] = info["sch_uuid"]

    sch_ast, ref_to_sch_uuid, resolved_pins_by_ref, symbol_fallbacks = _build_kicad_sch_with_meta(
        contract, sch_uuids=existing_sch_uuids, symbols_dirs=symbols_dirs, no_kicad_lib=no_kicad_lib, root_uuid=existing_sch_root_uuid,
    )
    eco_net_to_id, removed_nets, removed_net_ids, added_nets = _reconcile_net_ids(existing_nets, contract, resolved_pins_by_ref)

    sync_res = _sync_footprints_and_zones(
        pcb_root, contract=contract, raw_spec=raw_spec, existing_nets=existing_nets,
        existing_name_to_id=existing_name_to_id, has_str_nets=has_str_nets,
        eco_net_to_id=eco_net_to_id, removed_net_ids=removed_net_ids,
        resolved_pins_by_ref=resolved_pins_by_ref, ref_to_sch_uuid=ref_to_sch_uuid,
        eff_sch_path=eff_sch_path, sync_poses=sync_poses, keep_orphan_copper=keep_orphan_copper,
        footprints_dirs=footprints_dirs, no_kicad_lib=no_kicad_lib,
    )
    pro_path, pro_data, dru_path, fab_rules = _prepare_pro_and_dru(pcb_path, contract)
    backups, written_files = _write_eco_outputs(
        pcb_path=pcb_path, new_root=sync_res["new_root"], eff_sch_path=eff_sch_path, sch_ast=sch_ast,
        pro_path=pro_path, pro_data=pro_data, dru_path=dru_path, fab_rules=fab_rules,
        preserve_sch=eff_preserve_sch, dry_run=dry_run, no_backup=no_backup,
    )
    if sch_sha_before is not None and _sha256_file(eff_sch_path) != sch_sha_before:
        raise RuntimeError(f"Preserve-schematic invariant violated for {eff_sch_path}")

    return {
        "direction": "forward", "spec": str(spec_path), "pcb": str(pcb_path),
        "sch": str(eff_sch_path) if eff_sch_path is not None else None,
        "preserve_sch": eff_preserve_sch, "dry_run": bool(dry_run),
        "sync_poses": bool(sync_poses), "keep_orphan_copper": bool(keep_orphan_copper),
        "backups": backups, "written_files": written_files, "symbol_fallbacks": symbol_fallbacks,
        "nets": {"added": added_nets, "removed": removed_nets, "total": len(eco_net_to_id) - 1},
        "components": {
            "added": sync_res["added_refs"], "removed": sync_res["removed_refs"],
            "updated": sync_res["updated_entries"], "unchanged": sync_res["unchanged_refs"],
            "forced_locked_pose_updates": sync_res["forced_locked_pose_updates"],
        },
        "board_changed": sync_res["board_changed"], "keepouts_changed": sync_res["keepouts_changed"], "pours_changed": sync_res["pours_changed"],
        "copper": {"preserved": sync_res["copper_preserved"], "pruned": sync_res["copper_pruned"], "reassigned_net0": sync_res["copper_reassigned"]},
    }
