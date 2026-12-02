"""PCB S-expression extraction and placement AST write-back."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path

from _sexp import find_all_sub, find_sub, parse_sexp, parse_xy, resolve_net_name

from .geometry import (
    _DEFAULT_EMPTY_HALF_EXTENT_MM,
    _OUTLINE_CHAIN_TOL_MM,
    _PAD_FALLBACK_MARGIN_MM,
    _chain_polylines,
    _extract_courtyard_primitives,
    _extract_poly_pts,
    _find_interior_anchor,
    _is_finite_float,
    _is_footprint_locked_native,
    _norm_rot_key,
    _parse_at_pose,
    _rotate_geom_aabb,
    _sample_arc_points,
    local_to_board_xy,
)


def _keepout_rule_status(ko_sub: list, key: str) -> str | None:
    sub = find_sub(ko_sub, key)
    if sub is not None and len(sub) >= 2:
        return str(sub[1]).strip().lower()
    return None


def extract_placement_problem(
    pcb_path: Path,
    lock_refs: set[str],
    proximity_groups: list[dict] | None = None,
) -> dict:
    """Parse a .kicad_pcb file into board outline, keepouts, component courtyards, and net pin map."""
    root = parse_sexp(pcb_path.read_text(encoding="utf-8", errors="ignore"))
    if not root:
        raise ValueError(f"Empty or invalid PCB S-expression: {pcb_path}")

    nets: dict[int, str] = {}
    closed_polygons: list[list[tuple[float, float]]] = []
    open_polylines: list[list[tuple[float, float]]] = []
    raw_edge_pts: list[tuple[float, float]] = []
    components: list[dict] = []
    keepout_zones: list[dict] = []

    for root_idx, item in enumerate(root):
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag == "net" and len(item) >= 3:
            try:
                nets[int(item[1])] = str(item[2])
            except (TypeError, ValueError):
                pass
        elif tag in ("gr_rect", "gr_line", "gr_arc", "gr_poly", "gr_circle"):
            layer_sub = find_sub(item, "layer")
            if not layer_sub or len(layer_sub) < 2 or str(layer_sub[1]) != "Edge.Cuts":
                continue
            if tag == "gr_rect":
                p1 = parse_xy(find_sub(item, "start"))
                p2 = parse_xy(find_sub(item, "end"))
                if p1 and p2:
                    poly = [(p1[0], p1[1]), (p2[0], p1[1]), (p2[0], p2[1]), (p1[0], p2[1])]
                    closed_polygons.append(poly)
                    raw_edge_pts.extend(poly)
            elif tag == "gr_poly":
                poly = _extract_poly_pts(find_sub(item, "pts"), max_sagitta_mm=0.02)
                if len(poly) >= 3:
                    closed_polygons.append(poly)
                raw_edge_pts.extend(poly)
            elif tag == "gr_circle":
                c_pt = parse_xy(find_sub(item, "center")) or parse_xy(find_sub(item, "start"))
                e_pt = parse_xy(find_sub(item, "end"))
                if c_pt and e_pt:
                    r = math.hypot(e_pt[0] - c_pt[0], e_pt[1] - c_pt[1])
                    if r > 1e-6:
                        steps = 64
                        poly = [
                            (
                                c_pt[0] + r * math.cos(2.0 * math.pi * k / steps),
                                c_pt[1] + r * math.sin(2.0 * math.pi * k / steps),
                            )
                            for k in range(steps)
                        ]
                        closed_polygons.append(poly)
                        raw_edge_pts.extend(poly)
            elif tag == "gr_line":
                p1 = parse_xy(find_sub(item, "start"))
                p2 = parse_xy(find_sub(item, "end"))
                if p1 and p2:
                    open_polylines.append([p1, p2])
                    raw_edge_pts.extend([p1, p2])
            elif tag == "gr_arc":
                s = parse_xy(find_sub(item, "start"))
                m = parse_xy(find_sub(item, "mid"))
                e = parse_xy(find_sub(item, "end"))
                if s and m and e:
                    arc_pts = _sample_arc_points(s, m, e, max_sagitta_mm=0.02, min_steps=12, max_steps=256)
                    raw_edge_pts.extend(arc_pts)
                    if (
                        len(arc_pts) >= 3
                        and math.hypot(arc_pts[0][0] - arc_pts[-1][0], arc_pts[0][1] - arc_pts[-1][1])
                        <= _OUTLINE_CHAIN_TOL_MM
                    ):
                        closed_polygons.append(arc_pts[:-1])
                    else:
                        open_polylines.append(arc_pts)
                elif s and e:
                    open_polylines.append([s, e])
                    raw_edge_pts.extend([s, e])
        elif tag == "footprint":
            pose = _parse_at_pose(find_sub(item, "at"))
            if pose is None:
                continue
            fx, fy, frot = pose

            ref = ""
            for prop in find_all_sub(item, "property"):
                if len(prop) >= 3 and prop[1] == "Reference":
                    ref = str(prop[2])
                    break
            if not ref:
                for fpt in find_all_sub(item, "fp_text"):
                    if len(fpt) >= 3 and fpt[1] == "reference":
                        ref = str(fpt[2])
                        break
            if not ref:
                continue

            layer_sub = find_sub(item, "layer")
            raw_layer = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else "F.Cu"
            fp_layer = raw_layer if raw_layer in ("F.Cu", "B.Cu") else "F.Cu"

            pads: list[dict] = []
            pad_xs: list[float] = []
            pad_ys: list[float] = []
            has_tht_pad = False
            for pad in find_all_sub(item, "pad"):
                pad_type = str(pad[2]).lower() if len(pad) >= 3 else ""
                pad_layers_sub = find_sub(pad, "layers")
                pad_layers = {str(ly) for ly in pad_layers_sub[1:]} if pad_layers_sub and len(pad_layers_sub) >= 2 else set()
                if (
                    pad_type in ("thru_hole", "np_thru_hole")
                    or "*.Cu" in pad_layers
                    or ("F.Cu" in pad_layers and "B.Cu" in pad_layers)
                ):
                    has_tht_pad = True
                at_p = find_sub(pad, "at")
                pat = parse_xy(at_p)
                if not pat:
                    continue
                size_sub = find_sub(pad, "size")
                psize = (1.5, 1.5)
                if size_sub and len(size_sub) >= 3:
                    ok_w, pw = _is_finite_float(size_sub[1])
                    ok_h, ph = _is_finite_float(size_sub[2])
                    if ok_w and ok_h:
                        psize = (abs(pw), abs(ph))
                pr_val = 0.0
                if at_p and len(at_p) >= 4:
                    ok_pr, parsed_pr = _is_finite_float(at_p[3])
                    if ok_pr:
                        pr_val = parsed_pr
                pad_local_rot = pr_val - frot

                hw_p, hh_p = psize[0] * 0.5, psize[1] * 0.5
                for cx_p, cy_p in ((-hw_p, -hh_p), (hw_p, -hh_p), (hw_p, hh_p), (-hw_p, hh_p)):
                    px_l, py_l = local_to_board_xy(cx_p, cy_p, pat[0], pat[1], pad_local_rot)
                    pad_xs.append(px_l)
                    pad_ys.append(py_l)

                pnet_sub = find_sub(pad, "net")
                net_name = ""
                if pnet_sub and len(pnet_sub) >= 3:
                    net_name = str(pnet_sub[2])
                elif pnet_sub and len(pnet_sub) == 2:
                    net_name = resolve_net_name(str(pnet_sub[1]), nets)

                pads.append(
                    {
                        "lx": pat[0],
                        "ly": pat[1],
                        "r": max(psize[0], psize[1]) * 0.5 + 0.20,
                        "net": net_name,
                    }
                )

            crtyd_sides = _extract_courtyard_primitives(item)
            has_crtyd = any(
                crtyd_sides[s]["pts"] or crtyd_sides[s]["circles"] for s in ("F.Cu", "B.Cu")
            )
            if not has_crtyd:
                if pad_xs and pad_ys:
                    min_x = min(pad_xs) - _PAD_FALLBACK_MARGIN_MM
                    max_x = max(pad_xs) + _PAD_FALLBACK_MARGIN_MM
                    min_y = min(pad_ys) - _PAD_FALLBACK_MARGIN_MM
                    max_y = max(pad_ys) + _PAD_FALLBACK_MARGIN_MM
                else:
                    min_x = -_DEFAULT_EMPTY_HALF_EXTENT_MM
                    max_x = _DEFAULT_EMPTY_HALF_EXTENT_MM
                    min_y = -_DEFAULT_EMPTY_HALF_EXTENT_MM
                    max_y = _DEFAULT_EMPTY_HALF_EXTENT_MM
                fallback_pts = [
                    (min_x, min_y),
                    (max_x, min_y),
                    (max_x, max_y),
                    (min_x, max_y),
                ]
                if has_tht_pad:
                    crtyd_sides["F.Cu"]["pts"] = list(fallback_pts)
                    crtyd_sides["B.Cu"]["pts"] = list(fallback_pts)
                else:
                    crtyd_sides[fp_layer]["pts"] = fallback_pts

            side_geoms = {
                s: g for s, g in crtyd_sides.items() if g["pts"] or g["circles"]
            }
            rel_side_bboxes_by_rot: dict[float, dict[str, tuple[float, float, float, float]]] = {}
            pre_rots = {0.0, 90.0, 180.0, 270.0, _norm_rot_key(frot)}
            for r_key in pre_rots:
                rel_side_bboxes_by_rot[r_key] = {
                    s: _rotate_geom_aabb(g["pts"], g["circles"], r_key)
                    for s, g in side_geoms.items()
                }

            base_union_boxes = rel_side_bboxes_by_rot[0.0].values()
            u_min_x = min(b[0] for b in base_union_boxes)
            u_min_y = min(b[1] for b in base_union_boxes)
            u_max_x = max(b[2] for b in base_union_boxes)
            u_max_y = max(b[3] for b in base_union_boxes)

            is_hole = bool(re.match(r"^(H|MH|JMP)\d*$", ref, re.IGNORECASE))
            native_locked = _is_footprint_locked_native(item)
            locked = native_locked or is_hole or (ref in lock_refs)

            components.append(
                {
                    "ref": ref,
                    "root_idx": root_idx,
                    "layer": fp_layer,
                    "x": fx,
                    "y": fy,
                    "rot": frot,
                    "half_w": 0.5 * (u_max_x - u_min_x),
                    "half_h": 0.5 * (u_max_y - u_min_y),
                    "cx_off": 0.5 * (u_min_x + u_max_x),
                    "cy_off": 0.5 * (u_min_y + u_max_y),
                    "side_geoms": side_geoms,
                    "rel_side_bboxes_by_rot": rel_side_bboxes_by_rot,
                    "pads": pads,
                    "locked": locked,
                }
            )
        elif tag == "zone":
            ko_sub = find_sub(item, "keepout")
            if ko_sub is None:
                continue
            fp_rule = _keepout_rule_status(ko_sub, "footprints")
            pad_rule = _keepout_rule_status(ko_sub, "pads")
            trk_rule = _keepout_rule_status(ko_sub, "tracks")
            blocks_placement = (
                fp_rule == "not_allowed"
                or pad_rule == "not_allowed"
                or (fp_rule is None and pad_rule is None and trk_rule != "allowed")
            )
            if not blocks_placement:
                continue

            raw_layers: list[str] = []
            layer_sub = find_sub(item, "layer")
            if layer_sub and len(layer_sub) >= 2:
                raw_layers.append(str(layer_sub[1]))
            layers_sub = find_sub(item, "layers")
            if layers_sub:
                for tok in layers_sub[1:]:
                    ltok = str(tok)
                    if ltok not in raw_layers:
                        raw_layers.append(ltok)
            if not raw_layers or "*.Cu" in raw_layers:
                ko_sides = frozenset(("F.Cu", "B.Cu"))
            else:
                ko_sides = frozenset(ly for ly in raw_layers if ly in ("F.Cu", "B.Cu"))
            if not ko_sides:
                continue

            poly_sub = find_sub(item, "polygon")
            pts = _extract_poly_pts(find_sub(poly_sub, "pts") if poly_sub is not None else None, max_sagitta_mm=0.02)
            if len(pts) < 3:
                continue

            k_bbox = (
                min(p[0] for p in pts),
                min(p[1] for p in pts),
                max(p[0] for p in pts),
                max(p[1] for p in pts),
            )
            k_centroid = (
                sum(p[0] for p in pts) / len(pts),
                sum(p[1] for p in pts) / len(pts),
            )
            name_sub = find_sub(item, "name")
            zname = (
                str(name_sub[1]).strip()
                if name_sub and len(name_sub) >= 2 and str(name_sub[1]).strip()
                else f"KEEPOUT_{len(keepout_zones) + 1}"
            )
            keepout_zones.append(
                {
                    "name": zname,
                    "sides": ko_sides,
                    "polygon": pts,
                    "bbox": k_bbox,
                    "centroid": k_centroid,
                }
            )

    if open_polylines:
        closed_polygons.extend(_chain_polylines(open_polylines))

    all_edge_pts = list(raw_edge_pts)
    for poly in closed_polygons:
        all_edge_pts.extend(poly)

    if all_edge_pts:
        board = (
            min(p[0] for p in all_edge_pts),
            min(p[1] for p in all_edge_pts),
            max(p[0] for p in all_edge_pts),
            max(p[1] for p in all_edge_pts),
        )
    else:
        cxs = [c["x"] for c in components] or [0.0, 100.0]
        cys = [c["y"] for c in components] or [0.0, 80.0]
        board = (min(cxs) - 10.0, min(cys) - 10.0, max(cxs) + 10.0, max(cys) + 10.0)

    outline_anchor = _find_interior_anchor(closed_polygons, board)

    net_pins: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    ref_to_idx: dict[str, int] = {}
    for idx, c in enumerate(components):
        if c["ref"] and c["ref"] not in ref_to_idx:
            ref_to_idx[c["ref"]] = idx
        for p in c["pads"]:
            if p["net"]:
                net_pins[p["net"]].append((idx, p["lx"], p["ly"]))

    resolved_groups: list[dict] = []
    unresolved_group_refs: list[str] = []
    for grp in proximity_groups or ():
        anchor_ref = str(grp.get("anchor", "")).strip()
        if not anchor_ref or anchor_ref not in ref_to_idx:
            if anchor_ref and anchor_ref not in unresolved_group_refs:
                unresolved_group_refs.append(anchor_ref)
            continue
        anchor_idx = ref_to_idx[anchor_ref]
        member_indices: list[int] = []
        for raw_m in grp.get("members", ()):
            m_ref = str(raw_m).strip()
            if not m_ref:
                continue
            m_idx = ref_to_idx.get(m_ref)
            if m_idx is None:
                if m_ref not in unresolved_group_refs:
                    unresolved_group_refs.append(m_ref)
                continue
            if m_idx != anchor_idx and m_idx not in member_indices:
                member_indices.append(m_idx)
        if member_indices:
            resolved_groups.append(
                {
                    "anchor_idx": anchor_idx,
                    "anchor_ref": anchor_ref,
                    "member_indices": tuple(member_indices),
                    "max_dist_mm": float(grp.get("max_dist_mm", 5.0)),
                    "weight": float(grp.get("weight", 1.0)),
                }
            )

    return {
        "root": root,
        "board": board,
        "outline_polygons": closed_polygons,
        "outline_anchor": outline_anchor,
        "components": components,
        "net_pins": net_pins,
        "keepout_zones": keepout_zones,
        "proximity_groups": resolved_groups,
        "unresolved_group_refs": unresolved_group_refs,
        "ref_to_idx": ref_to_idx,
    }


def _find_fp_node_fallback(root: list, ref: str, used_indices: set[int]) -> list | None:
    for idx, item in enumerate(root):
        if idx in used_indices or not isinstance(item, list) or not item or item[0] != "footprint":
            continue
        fp_ref = ""
        for prop in find_all_sub(item, "property"):
            if len(prop) >= 3 and prop[1] == "Reference":
                fp_ref = str(prop[2])
                break
        if not fp_ref:
            for fpt in find_all_sub(item, "fp_text"):
                if len(fpt) >= 3 and fpt[1] == "reference":
                    fp_ref = str(fpt[2])
                    break
        if fp_ref == ref:
            used_indices.add(idx)
            return item
    return None


def apply_placement_to_ast(
    root: list,
    problem: dict,
    state: list[tuple[float, float, float]],
) -> list:
    """Mutate movable footprint `(at ...)` nodes in `root` in-place to match `state`."""
    used_indices: set[int] = set()
    for c, (x, y, rot) in zip(problem["components"], state):
        if c["locked"]:
            continue
        fp_node: list | None = None
        root_idx = c.get("root_idx")
        if isinstance(root_idx, int) and 0 <= root_idx < len(root):
            candidate = root[root_idx]
            if isinstance(candidate, list) and candidate and candidate[0] == "footprint":
                fp_node = candidate
                used_indices.add(root_idx)
        if fp_node is None:
            fp_node = _find_fp_node_fallback(root, c["ref"], used_indices)
        if fp_node is None:
            continue

        at_sub = find_sub(fp_node, "at")
        if not at_sub or len(at_sub) < 3:
            continue

        old_pose = _parse_at_pose(at_sub)
        old_rot = old_pose[2] if old_pose is not None else float(c.get("rot", 0.0))

        at_sub[1] = round(float(x), 4)
        at_sub[2] = round(float(y), 4)
        rot_val = round(float(rot) % 360.0, 4)
        if rot_val >= 360.0:
            rot_val = 0.0

        if len(at_sub) == 3:
            at_sub.append(rot_val)
        else:
            is_num, _ = _is_finite_float(at_sub[3])
            if is_num:
                at_sub[3] = rot_val
            else:
                at_sub.insert(3, rot_val)

        delta_rot = (rot_val - old_rot) % 360.0
        if 1e-6 < delta_rot < 360.0 - 1e-6:
            for child in fp_node[1:]:
                if not isinstance(child, list) or not child or child[0] not in ("pad", "property", "fp_text"):
                    continue
                cat = find_sub(child, "at")
                if not cat or len(cat) < 3:
                    continue
                has_rot = len(cat) >= 4 and _is_finite_float(cat[3])[0]
                if has_rot:
                    cur_r = _is_finite_float(cat[3])[1]
                    new_r = round((cur_r + delta_rot) % 360.0, 4)
                    if new_r >= 360.0:
                        new_r = 0.0
                    cat[3] = new_r
                else:
                    should_insert = True
                    if child[0] == "pad":
                        pad_shape = str(child[3]).lower() if len(child) >= 4 else ""
                        size_sub = find_sub(child, "size")
                        drill_sub = find_sub(child, "drill")
                        has_drill_offset = bool(drill_sub and find_sub(drill_sub, "offset") is not None)
                        has_oval_drill = False
                        if drill_sub and len(drill_sub) >= 4 and str(drill_sub[1]).lower() == "oval":
                            ok_dw, dw = _is_finite_float(drill_sub[2])
                            ok_dh, dh = _is_finite_float(drill_sub[3])
                            if not (ok_dw and ok_dh and abs(abs(dw) - abs(dh)) <= 1e-6):
                                has_oval_drill = True
                        if (
                            pad_shape == "circle"
                            and not has_drill_offset
                            and not has_oval_drill
                            and size_sub
                            and len(size_sub) >= 3
                        ):
                            ok_w, pw = _is_finite_float(size_sub[1])
                            ok_h, ph = _is_finite_float(size_sub[2])
                            if ok_w and ok_h and abs(abs(pw) - abs(ph)) <= 1e-6:
                                should_insert = False
                    if should_insert:
                        new_r = round((0.0 + delta_rot) % 360.0, 4)
                        if new_r >= 360.0:
                            new_r = 0.0
                        if abs(new_r) > 1e-9:
                            cat.insert(3, new_r)
    return root
