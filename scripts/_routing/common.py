"""Shared KiCad AST helpers, DRU/PRO design rules, and geometry utilities for routing."""

from __future__ import annotations

import fnmatch
import json
import math
import re
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

if __package__ == "scripts._routing":
    from .._sexp import (
        QuotedStr,
        find_all_sub,
        find_sub,
        parse_sexp_all,
        parse_xy,
        resolve_net_name,
    )
    from .._eco.common import backup_file, extract_pcb_board_outline, write_utf8_no_bom
    from .._placement.geometry import (
        _dist_point_to_segment,
        _extract_poly_pts,
        _is_finite_float,
        _is_footprint_locked_native,
        _parse_at_pose,
        _segment_intersects_box_liang_barsky,
        local_to_board_xy,
        point_in_outlines,
    )
    from .._scaffold.contract import _rf
else:
    from _sexp import (
        QuotedStr,
        find_all_sub,
        find_sub,
        parse_sexp_all,
        parse_xy,
        resolve_net_name,
    )
    from _eco.common import backup_file, extract_pcb_board_outline, write_utf8_no_bom
    from _placement.geometry import (
        _dist_point_to_segment,
        _extract_poly_pts,
        _is_finite_float,
        _is_footprint_locked_native,
        _parse_at_pose,
        _segment_intersects_box_liang_barsky,
        local_to_board_xy,
        point_in_outlines,
    )
    from _scaffold.contract import _rf

_DEFAULT_BOARD_THICKNESS_MM = 1.6
_IN_LAYER_RE = re.compile(r"^In(\d+)\.Cu$", re.IGNORECASE)


def _copper_stackup_sort_key(entry: tuple[int, str], file_idx: int) -> tuple[int, int, int, int]:
    """Order KiCad copper layers in physical top-to-bottom stackup order (KiCad 8/9/10 ID safe)."""
    ordinal, name = entry
    if name == "F.Cu":
        return (0, 0, ordinal, file_idx)
    m = _IN_LAYER_RE.match(name)
    if m:
        return (1, int(m.group(1)), ordinal, file_idx)
    if name == "B.Cu":
        return (2, 0, ordinal, file_idx)
    return (1, 10000 + ordinal, ordinal, file_idx)
_DRU_LEN_RE = re.compile(r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(mm|mil|in|inch|um)?$", re.IGNORECASE)
_DRU_UNIT_SCALE_MM: dict[str, float] = {
    "": 1.0,
    "mm": 1.0,
    "mil": 0.0254,
    "in": 25.4,
    "inch": 25.4,
    "um": 0.001,
}


def is_item_locked(node: list) -> bool:
    """Return True if a KiCad AST node has native locked flag (list or bare token)."""
    if not isinstance(node, list) or not node:
        return False
    return _is_footprint_locked_native(node)


def make_segment_node(
    start: tuple[float, float],
    end: tuple[float, float],
    width_mm: float,
    layer: str,
    net_id: int,
    *,
    locked: bool = False,
    uid: str | None = None,
) -> list:
    """Build a KiCad 8/9/10 `(segment ...)` S-expression AST node."""
    node: list[Any] = [
        "segment",
        ["start", _rf(start[0]), _rf(start[1])],
        ["end", _rf(end[0]), _rf(end[1])],
        ["width", _rf(width_mm)],
        ["layer", QuotedStr(str(layer))],
        ["net", int(net_id)],
    ]
    if locked:
        node.append(["locked", "yes"])
    node.append(["uuid", QuotedStr(uid or str(uuid.uuid4()))])
    return node


def make_via_node(
    at: tuple[float, float],
    size_mm: float,
    drill_mm: float,
    layers: list[str] | tuple[str, ...],
    net_id: int,
    *,
    locked: bool = False,
    uid: str | None = None,
) -> list:
    """Build a KiCad 8/9/10 `(via ...)` S-expression AST node."""
    via_layers = [QuotedStr(str(ly)) for ly in (layers or ("F.Cu", "B.Cu"))]
    node: list[Any] = [
        "via",
        ["at", _rf(at[0]), _rf(at[1])],
        ["size", _rf(size_mm)],
        ["drill", _rf(drill_mm)],
        ["layers", *via_layers],
        ["net", int(net_id)],
    ]
    if locked:
        node.append(["locked", "yes"])
    node.append(["uuid", QuotedStr(uid or str(uuid.uuid4()))])
    return node


def _extract_uuid_str(node: list) -> str:
    uid_sub = find_sub(node, "uuid")
    if uid_sub and len(uid_sub) >= 2:
        return str(uid_sub[1])
    return ""


def _extract_trace_width_mm(node: list) -> float:
    width_sub = find_sub(node, "width")
    if width_sub is None:
        stroke_sub = find_sub(node, "stroke")
        if stroke_sub is not None:
            width_sub = find_sub(stroke_sub, "width")
    if width_sub and len(width_sub) >= 2:
        ok, val = _is_finite_float(width_sub[1])
        if ok:
            return _rf(abs(val))
    return 0.0


def _extract_net_id_and_name(
    node: list,
    id_to_name: dict[int, str],
    name_to_id: dict[str, int],
) -> tuple[int, str]:
    net_sub = find_sub(node, "net")
    if not net_sub or len(net_sub) < 2:
        return 0, ""
    raw_id = net_sub[1]
    if isinstance(raw_id, bool):
        return 0, ""
    try:
        net_id = int(raw_id)
    except (TypeError, ValueError):
        raw_name = str(raw_id)
        return name_to_id.get(raw_name, 0), raw_name

    if len(net_sub) >= 3:
        net_name = str(net_sub[2])
    else:
        net_name = resolve_net_name(str(net_id), id_to_name) if net_id in id_to_name else ""
    return net_id, net_name


def _extract_drill_mm(pad_node: list) -> float:
    drill_sub = find_sub(pad_node, "drill")
    if not drill_sub or len(drill_sub) < 2:
        return 0.0
    dims: list[float] = []
    for tok in drill_sub[1:]:
        if isinstance(tok, list):
            continue
        ok, val = _is_finite_float(tok)
        if ok and val > 0.0:
            dims.append(abs(val))
    return _rf(max(dims)) if dims else 0.0


def extract_routing_context(pcb_root: list) -> dict[str, Any]:
    """Extract nets, layers, outline, footprints, pads, keepouts, segments, arcs, and vias in one pass."""
    id_to_name: dict[int, str] = {}
    name_to_id: dict[str, int] = {}
    copper_layer_entries: list[tuple[int, str]] = []
    board_thickness_mm = _DEFAULT_BOARD_THICKNESS_MM
    footprints: list[dict[str, Any]] = []
    all_pads: list[dict[str, Any]] = []
    keepout_zones: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    vias: list[dict[str, Any]] = []

    for idx, item in enumerate(pcb_root):
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag == "general":
            thick_sub = find_sub(item, "thickness")
            if thick_sub and len(thick_sub) >= 2:
                ok_t, t_val = _is_finite_float(thick_sub[1])
                if ok_t and t_val > 0.0:
                    board_thickness_mm = _rf(t_val)
        elif tag == "layers":
            for entry in item[1:]:
                if not isinstance(entry, list) or len(entry) < 2 or isinstance(entry[0], bool):
                    continue
                try:
                    ordinal = int(entry[0])
                except (TypeError, ValueError):
                    continue
                lname = str(entry[1])
                ltype = str(entry[2]).lower() if len(entry) >= 3 else ""
                if ltype in ("signal", "power", "mixed") or (lname.endswith(".Cu") and lname != "*.Cu"):
                    copper_layer_entries.append((ordinal, lname))
        elif tag == "net" and len(item) >= 3 and not isinstance(item[1], bool):
            try:
                nid = int(item[1])
            except (TypeError, ValueError):
                continue
            nname = str(item[2])
            id_to_name[nid] = nname
            name_to_id[nname] = nid
        elif tag == "footprint":
            fp_spec = str(item[1]) if len(item) >= 2 else ""
            pose = _parse_at_pose(find_sub(item, "at")) or (0.0, 0.0, 0.0)
            fx, fy, fp_rot = pose[0], pose[1], pose[2] % 360.0
            layer_sub = find_sub(item, "layer")
            raw_layer = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else "F.Cu"
            fp_layer = raw_layer if raw_layer in ("F.Cu", "B.Cu") else "F.Cu"

            ref = ""
            value = ""
            for prop in find_all_sub(item, "property"):
                if len(prop) >= 3:
                    pname = str(prop[1])
                    pval = str(prop[2])
                    if pname == "Reference" and not ref:
                        ref = pval
                    elif pname == "Value" and not value:
                        value = pval
            if not ref or not value:
                for fpt in find_all_sub(item, "fp_text"):
                    if len(fpt) >= 3:
                        ftype = str(fpt[1])
                        fval = str(fpt[2])
                        if ftype == "reference" and not ref:
                            ref = fval
                        elif ftype == "value" and not value:
                            value = fval

            fp_pads: list[dict[str, Any]] = []
            for pad in find_all_sub(item, "pad"):
                at_sub = find_sub(pad, "at")
                pat = parse_xy(at_sub)
                if pat is None:
                    continue
                lx, ly = pat[0], pat[1]
                wx, wy = local_to_board_xy(lx, ly, fx, fy, fp_rot)

                # In KiCad .kicad_pcb, pad (at lx ly [abs_rot]) already stores board-absolute rotation
                # when present (equal to (fp_rot + pad_local_rot) % 360).
                pad_eff_rot = 0.0
                if at_sub and len(at_sub) >= 4:
                    ok_pr, pr_val = _is_finite_float(at_sub[3])
                    if ok_pr:
                        pad_eff_rot = pr_val % 360.0

                pnum = str(pad[1]) if len(pad) >= 2 else ""
                ptype = str(pad[2]).lower() if len(pad) >= 3 else ""
                pshape = str(pad[3]).lower() if len(pad) >= 4 else ""

                size_sub = find_sub(pad, "size")
                sw, sh = 0.0, 0.0
                if size_sub and len(size_sub) >= 2:
                    ok_w, w_val = _is_finite_float(size_sub[1])
                    if ok_w:
                        sw = abs(w_val)
                    if len(size_sub) >= 3:
                        ok_h, h_val = _is_finite_float(size_sub[2])
                        sh = abs(h_val) if ok_h else sw
                    else:
                        sh = sw

                drill_mm = _extract_drill_mm(pad)
                layers_sub = find_sub(pad, "layers")
                pad_layers = [str(tok) for tok in layers_sub[1:]] if layers_sub and len(layers_sub) >= 2 else []
                net_id, net_name = _extract_net_id_and_name(pad, id_to_name, name_to_id)
                is_npth = ptype == "np_thru_hole"
                radius_mm = _rf(0.5 * max(sw, sh, drill_mm))

                pad_dict: dict[str, Any] = {
                    "ref": ref,
                    "num": pnum,
                    "type": ptype,
                    "shape": pshape,
                    "x_mm": _rf(wx),
                    "y_mm": _rf(wy),
                    "local_x_mm": _rf(lx),
                    "local_y_mm": _rf(ly),
                    "rot_deg": _rf(pad_eff_rot),
                    "size_w_mm": _rf(sw),
                    "size_h_mm": _rf(sh),
                    "drill_mm": drill_mm,
                    "layers": pad_layers,
                    "net": net_name,
                    "net_id": net_id,
                    "is_npth": is_npth,
                    "radius_mm": radius_mm,
                }
                fp_pads.append(pad_dict)
                all_pads.append(pad_dict)

            crtyd_xs: list[float] = []
            crtyd_ys: list[float] = []
            crtyd_polys: list[list[tuple[float, float]]] = []
            crtyd_lines: list[tuple[tuple[float, float], tuple[float, float]]] = []
            for g_tag in ("fp_rect", "fp_line", "fp_poly", "fp_circle"):
                for g_node in find_all_sub(item, g_tag):
                    g_layer_sub = find_sub(g_node, "layer")
                    g_layer = str(g_layer_sub[1]) if g_layer_sub and len(g_layer_sub) >= 2 else ""
                    if g_layer not in ("F.CrtYd", "B.CrtYd"):
                        continue
                    g_pts: list[tuple[float, float]] = []
                    if g_tag in ("fp_rect", "fp_line"):
                        s_xy = parse_xy(find_sub(g_node, "start"))
                        e_xy = parse_xy(find_sub(g_node, "end"))
                        if s_xy and e_xy:
                            if g_tag == "fp_rect":
                                g_pts = [(s_xy[0], s_xy[1]), (e_xy[0], s_xy[1]), (e_xy[0], e_xy[1]), (s_xy[0], e_xy[1])]
                            else:
                                g_pts = [s_xy, e_xy]
                    elif g_tag == "fp_circle":
                        c_xy = parse_xy(find_sub(g_node, "center"))
                        e_xy = parse_xy(find_sub(g_node, "end"))
                        if c_xy and e_xy:
                            rad = math.hypot(e_xy[0] - c_xy[0], e_xy[1] - c_xy[1])
                            if rad > 1e-6:
                                g_pts = [
                                    (c_xy[0] + rad * math.cos(2.0 * math.pi * k / 16.0),
                                     c_xy[1] + rad * math.sin(2.0 * math.pi * k / 16.0))
                                    for k in range(16)
                                ]
                    else:
                        g_pts = _extract_poly_pts(find_sub(g_node, "pts"), max_sagitta_mm=0.05)
                    if not g_pts:
                        continue
                    w_pts = [local_to_board_xy(lx_g, ly_g, fx, fy, fp_rot) for lx_g, ly_g in g_pts]
                    for wx_g, wy_g in w_pts:
                        crtyd_xs.append(wx_g)
                        crtyd_ys.append(wy_g)
                    if g_tag == "fp_line" and len(w_pts) == 2:
                        crtyd_lines.append((w_pts[0], w_pts[1]))
                    elif len(w_pts) >= 3:
                        crtyd_polys.append([(_rf(px), _rf(py)) for px, py in w_pts])
            if crtyd_lines:
                rem = list(crtyd_lines)
                while rem:
                    a, b = rem.pop(0)
                    chain = [a, b]
                    changed = True
                    while changed:
                        changed = False
                        for i, (p, q) in enumerate(rem):
                            if math.hypot(chain[-1][0] - p[0], chain[-1][1] - p[1]) <= 0.02:
                                chain.append(q)
                            elif math.hypot(chain[-1][0] - q[0], chain[-1][1] - q[1]) <= 0.02:
                                chain.append(p)
                            elif math.hypot(chain[0][0] - q[0], chain[0][1] - q[1]) <= 0.02:
                                chain.insert(0, p)
                            elif math.hypot(chain[0][0] - p[0], chain[0][1] - p[1]) <= 0.02:
                                chain.insert(0, q)
                            else:
                                continue
                            rem.pop(i)
                            changed = True
                            break
                    if len(chain) >= 4 and math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= 0.05:
                        loop = [(_rf(px), _rf(py)) for px, py in chain[:-1]]
                        dedup: list[tuple[float, float]] = []
                        for pt in loop:
                            if not dedup or math.hypot(pt[0] - dedup[-1][0], pt[1] - dedup[-1][1]) > 1e-4:
                                dedup.append(pt)
                        if len(dedup) >= 3:
                            crtyd_polys.append(dedup)
            has_real_courtyard = bool(crtyd_xs and crtyd_ys)
            if has_real_courtyard:
                courtyard_bbox = [_rf(min(crtyd_xs)), _rf(min(crtyd_ys)), _rf(max(crtyd_xs)), _rf(max(crtyd_ys))]
            elif fp_pads:
                courtyard_bbox = [
                    _rf(min(p["x_mm"] - 0.5 * p["size_w_mm"] for p in fp_pads) - 0.25),
                    _rf(min(p["y_mm"] - 0.5 * p["size_h_mm"] for p in fp_pads) - 0.25),
                    _rf(max(p["x_mm"] + 0.5 * p["size_w_mm"] for p in fp_pads) + 0.25),
                    _rf(max(p["y_mm"] + 0.5 * p["size_h_mm"] for p in fp_pads) + 0.25),
                ]
            else:
                courtyard_bbox = None

            footprints.append(
                {
                    "ref": ref,
                    "value": value,
                    "footprint": fp_spec,
                    "x_mm": _rf(fx),
                    "y_mm": _rf(fy),
                    "rot_deg": _rf(fp_rot),
                    "layer": fp_layer,
                    "locked": is_item_locked(item),
                    "courtyard_bbox": courtyard_bbox,
                    "courtyard_polys": crtyd_polys,
                    "has_real_courtyard": has_real_courtyard,
                    "pads": fp_pads,
                }
            )
        elif tag == "zone":
            ko_sub = find_sub(item, "keepout")
            if ko_sub is None:
                continue
            poly_sub = find_sub(item, "polygon")
            pts = _extract_poly_pts(find_sub(poly_sub, "pts") if poly_sub is not None else None, max_sagitta_mm=0.02)
            if len(pts) < 3:
                continue

            zlayers: list[str] = []
            layer_sub = find_sub(item, "layer")
            if layer_sub and len(layer_sub) >= 2:
                zlayers.append(str(layer_sub[1]))
            layers_sub = find_sub(item, "layers")
            if layers_sub:
                for tok in layers_sub[1:]:
                    ltok = str(tok)
                    if ltok not in zlayers:
                        zlayers.append(ltok)

            def _is_not_allowed(key: str) -> bool:
                sub = find_sub(ko_sub, key)
                return bool(sub and len(sub) >= 2 and str(sub[1]).strip().lower() == "not_allowed")

            name_sub = find_sub(item, "name")
            zname = (
                str(name_sub[1]).strip()
                if name_sub and len(name_sub) >= 2 and str(name_sub[1]).strip()
                else f"KEEPOUT_{len(keepout_zones) + 1}"
            )
            keepout_zones.append(
                {
                    "name": zname,
                    "layers": zlayers,
                    "points": pts,
                    "disallow_tracks": _is_not_allowed("tracks"),
                    "disallow_vias": _is_not_allowed("vias"),
                    "disallow_pads": _is_not_allowed("pads"),
                    "disallow_copperpour": _is_not_allowed("copperpour"),
                    "disallow_footprints": _is_not_allowed("footprints"),
                }
            )
        elif tag == "segment":
            start = parse_xy(find_sub(item, "start"))
            end = parse_xy(find_sub(item, "end"))
            layer_sub = find_sub(item, "layer")
            if start and end and layer_sub and len(layer_sub) >= 2:
                net_id, net_name = _extract_net_id_and_name(item, id_to_name, name_to_id)
                segments.append(
                    {
                        "index": idx,
                        "node": item,
                        "start": (_rf(start[0]), _rf(start[1])),
                        "end": (_rf(end[0]), _rf(end[1])),
                        "width_mm": _extract_trace_width_mm(item),
                        "layer": str(layer_sub[1]),
                        "net_id": net_id,
                        "net": net_name,
                        "locked": is_item_locked(item),
                        "uuid": _extract_uuid_str(item),
                    }
                )
        elif tag == "arc":
            start = parse_xy(find_sub(item, "start"))
            mid = parse_xy(find_sub(item, "mid"))
            end = parse_xy(find_sub(item, "end"))
            layer_sub = find_sub(item, "layer")
            if start and mid and end and layer_sub and len(layer_sub) >= 2:
                net_id, net_name = _extract_net_id_and_name(item, id_to_name, name_to_id)
                arcs.append(
                    {
                        "index": idx,
                        "node": item,
                        "start": (_rf(start[0]), _rf(start[1])),
                        "mid": (_rf(mid[0]), _rf(mid[1])),
                        "end": (_rf(end[0]), _rf(end[1])),
                        "width_mm": _extract_trace_width_mm(item),
                        "layer": str(layer_sub[1]),
                        "net_id": net_id,
                        "net": net_name,
                        "locked": is_item_locked(item),
                        "uuid": _extract_uuid_str(item),
                    }
                )
        elif tag == "via":
            at = parse_xy(find_sub(item, "at"))
            if at is not None:
                size_sub = find_sub(item, "size")
                drill_sub = find_sub(item, "drill")
                size_mm = 0.0
                if size_sub and len(size_sub) >= 2:
                    ok_s, s_val = _is_finite_float(size_sub[1])
                    if ok_s:
                        size_mm = _rf(abs(s_val))
                drill_mm = 0.0
                if drill_sub and len(drill_sub) >= 2:
                    ok_d, d_val = _is_finite_float(drill_sub[1])
                    if ok_d:
                        drill_mm = _rf(abs(d_val))
                layers_sub = find_sub(item, "layers")
                via_layers = [str(tok) for tok in layers_sub[1:]] if layers_sub and len(layers_sub) >= 2 else []
                net_id, net_name = _extract_net_id_and_name(item, id_to_name, name_to_id)
                vias.append(
                    {
                        "index": idx,
                        "node": item,
                        "at": (_rf(at[0]), _rf(at[1])),
                        "size_mm": size_mm,
                        "drill_mm": drill_mm,
                        "layers": via_layers,
                        "net_id": net_id,
                        "net": net_name,
                        "locked": is_item_locked(item),
                        "uuid": _extract_uuid_str(item),
                    }
                )

    id_to_name.setdefault(0, "")
    name_to_id.setdefault("", 0)
    for collection in (all_pads, segments, arcs, vias):
        for rec in collection:
            if not rec["net"] and rec["net_id"] in id_to_name:
                rec["net"] = id_to_name[rec["net_id"]]

    copper_layer_entries = [
        pair
        for _, pair in sorted(
            enumerate(copper_layer_entries),
            key=lambda idx_pair: _copper_stackup_sort_key(idx_pair[1], idx_pair[0]),
        )
    ]
    copper_layers = [name for _, name in copper_layer_entries]
    board_outline = extract_pcb_board_outline(pcb_root)

    return {
        "nets": {
            "id_to_name": id_to_name,
            "name_to_id": name_to_id,
        },
        "copper_layers": copper_layers,
        "board_thickness_mm": board_thickness_mm,
        "board_outline": board_outline,
        "footprints": footprints,
        "pads": all_pads,
        "keepout_zones": keepout_zones,
        "segments": segments,
        "arcs": arcs,
        "vias": vias,
    }


def _parse_dru_length_mm(tok: Any) -> float | None:
    if isinstance(tok, bool):
        return None
    s = str(tok).strip()
    m = _DRU_LEN_RE.match(s)
    if not m:
        return None
    num = float(m.group(1))
    unit = (m.group(2) or "").lower()
    if not math.isfinite(num):
        return None
    return _rf(num * _DRU_UNIT_SCALE_MM[unit])


def _tokenize_dru_expr(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(expr)
    while i < n:
        c = expr[i]
        if c.isspace():
            i += 1
        elif expr.startswith("||", i):
            tokens.append(("OR", "||"))
            i += 2
        elif expr.startswith("&&", i):
            tokens.append(("AND", "&&"))
            i += 2
        elif expr.startswith("==", i):
            tokens.append(("EQ", "=="))
            i += 2
        elif expr.startswith("!=", i):
            tokens.append(("NE", "!="))
            i += 2
        elif c == "!":
            tokens.append(("NOT", "!"))
            i += 1
        elif c in ("(", ")", ","):
            tokens.append((c, c))
            i += 1
        elif c in ("'", '"'):
            quote = c
            j = i + 1
            buf: list[str] = []
            while j < n:
                ch = expr[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(expr[j + 1])
                    j += 2
                elif ch == quote:
                    j += 1
                    break
                else:
                    buf.append(ch)
                    j += 1
            tokens.append(("STR", "".join(buf)))
            i = j
        else:
            j = i
            while j < n and not expr[j].isspace() and expr[j] not in "()!,&|='\"":
                j += 1
            tokens.append(("IDENT", expr[i:j]))
            i = j
    return tokens


class _DruCondParser:
    """Safe recursive-descent evaluator for KiCad DRU LIBEVAL condition strings."""

    def __init__(
        self,
        tokens: list[tuple[str, str]],
        net_a: str,
        classes_a: set[str],
        net_b: str | None,
        classes_b: set[str] | None,
        layer: str | None = None,
    ) -> None:
        self.tokens = tokens
        self.pos = 0
        self.net_a = net_a
        self.classes_a = classes_a
        self.net_b = net_b
        self.classes_b = classes_b or set()
        self.layer = layer

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self, kind: str | None = None) -> tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise ValueError("Unexpected end of DRU condition")
        if kind is not None and tok[0] != kind:
            raise ValueError(f"Expected {kind}, got {tok}")
        self.pos += 1
        return tok

    def parse(self) -> bool:
        if not self.tokens:
            return True
        val = bool(self._parse_or())
        return val

    def _parse_or(self) -> Any:
        left = self._parse_and()
        while self._peek() is not None and self._peek()[0] == "OR":  # type: ignore[index]
            self._consume("OR")
            right = self._parse_and()
            left = bool(left) or bool(right)
        return left

    def _parse_and(self) -> Any:
        left = self._parse_not()
        while self._peek() is not None and self._peek()[0] == "AND":  # type: ignore[index]
            self._consume("AND")
            right = self._parse_not()
            left = bool(left) and bool(right)
        return left

    def _parse_not(self) -> Any:
        if self._peek() is not None and self._peek()[0] == "NOT":  # type: ignore[index]
            self._consume("NOT")
            return not bool(self._parse_not())
        return self._parse_cmp()

    def _parse_cmp(self) -> Any:
        left = self._parse_primary()
        tok = self._peek()
        if tok is not None and tok[0] in ("EQ", "NE"):
            op = self._consume()[0]
            right = self._parse_primary()
            matched = self._eval_eq(left, right)
            return matched if op == "EQ" else not matched
        return left

    def _parse_primary(self) -> Any:
        tok = self._peek()
        if tok is None:
            return False
        if tok[0] == "(":
            self._consume("(")
            val = self._parse_or()
            if self._peek() is not None and self._peek()[0] == ")":  # type: ignore[index]
                self._consume(")")
            return val
        if tok[0] == "STR":
            return ("STR", self._consume("STR")[1])
        if tok[0] == "IDENT":
            ident = self._consume("IDENT")[1]
            if self._peek() is not None and self._peek()[0] == "(":  # type: ignore[index]
                self._consume("(")
                depth = 1
                while self._peek() is not None and depth > 0:
                    nxt = self._consume()[0]
                    if nxt == "(":
                        depth += 1
                    elif nxt == ")":
                        depth -= 1
                # Area-scoped predicates like A.insideArea(...) are spatial, not global net rules.
                return False
            low = ident.lower()
            if low == "true":
                return True
            if low == "false":
                return False
            return ("ATTR", ident)
        self._consume()
        return False

    def _eval_eq(self, left: Any, right: Any) -> bool:
        if isinstance(right, tuple) and right[0] == "ATTR" and not (isinstance(left, tuple) and left[0] == "ATTR"):
            left, right = right, left
        if not (isinstance(left, tuple) and left[0] == "ATTR"):
            return str(left) == str(right)

        attr = left[1]
        pat = right[1] if isinstance(right, tuple) else str(right)
        if attr == "A.NetName":
            return fnmatch.fnmatchcase(self.net_a, pat)
        if attr == "A.NetClass":
            return any(fnmatch.fnmatchcase(c, pat) for c in self.classes_a)
        if attr == "B.NetName":
            if self.net_b is None:
                return False
            return fnmatch.fnmatchcase(self.net_b, pat)
        if attr == "B.NetClass":
            if self.net_b is None:
                return False
            return any(fnmatch.fnmatchcase(c, pat) for c in self.classes_b)
        if attr in ("A.Layer", "B.Layer"):
            return self.layer is not None and fnmatch.fnmatchcase(self.layer, pat)
        return False


def _eval_dru_condition(
    expr: str | None,
    *,
    net_a: str,
    classes_a: set[str],
    net_b: str | None = None,
    classes_b: set[str] | None = None,
    layer: str | None = None,
) -> bool:
    if expr is None or not expr.strip():
        return True
    tokens = _tokenize_dru_expr(expr)
    if net_b is None and any(kind == "IDENT" and val.startswith("B.") for kind, val in tokens):
        return False
    try:
        return _DruCondParser(tokens, net_a, classes_a, net_b, classes_b, layer=layer).parse()
    except ValueError:
        return False


def _parse_constraint_bounds(cnode: list) -> dict[str, float]:
    bounds: dict[str, float] = {}
    for sub in cnode[2:]:
        if isinstance(sub, list) and len(sub) >= 2:
            bkey = str(sub[0]).lower()
            if bkey in ("min", "opt", "max"):
                val = _parse_dru_length_mm(sub[1])
                if val is not None:
                    bounds[bkey] = val
        elif len(cnode) == 3:
            val = _parse_dru_length_mm(sub)
            if val is not None:
                bounds["min"] = val
    return bounds


def parse_dru_rules(dru_path: Path | None) -> dict[str, Any]:
    """Parse a KiCad `.kicad_dru` file into structured rule entries and global layer disallows."""
    empty: dict[str, Any] = {
        "rules": [],
        "disallowed_track_layers": set(),
        "edge_clearance_mm": None,
    }
    if dru_path is None or not dru_path.is_file():
        return empty
    try:
        text = dru_path.read_text(encoding="utf-8-sig")
        forms = parse_sexp_all(text)
    except (OSError, ValueError):
        return empty

    rules: list[dict[str, Any]] = []
    disallowed_track_layers: set[str] = set()
    edge_clearance_mm: float | None = None

    for form in forms:
        if not isinstance(form, list) or not form or form[0] != "rule":
            continue
        rname = str(form[1]) if len(form) >= 2 else ""
        layer_sub = find_sub(form, "layer")
        rlayer = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else None
        cond_sub = find_sub(form, "condition")
        rcond = str(cond_sub[1]) if cond_sub and len(cond_sub) >= 2 else None

        constraints: dict[str, dict[str, float]] = {}
        disallow: list[str] = []
        for cnode in find_all_sub(form, "constraint"):
            if len(cnode) < 2:
                continue
            ctype = str(cnode[1]).lower()
            if ctype == "disallow":
                for tok in cnode[2:]:
                    if not isinstance(tok, list):
                        disallow.append(str(tok).lower())
            else:
                bounds = _parse_constraint_bounds(cnode)
                if bounds:
                    constraints[ctype] = bounds

        if rlayer and rcond is None and any(d in ("track", "tracks") for d in disallow):
            disallowed_track_layers.add(rlayer)

        if "edge_clearance" in constraints and rcond is None:
            ec = constraints["edge_clearance"].get("min")
            if ec is not None:
                edge_clearance_mm = ec if edge_clearance_mm is None else max(edge_clearance_mm, ec)

        rules.append(
            {
                "name": rname,
                "layer": rlayer,
                "condition": rcond,
                "constraints": constraints,
                "disallow": disallow,
            }
        )

    return {
        "rules": rules,
        "disallowed_track_layers": disallowed_track_layers,
        "edge_clearance_mm": edge_clearance_mm,
    }


def load_pro_rules(pro_path: Path | None) -> dict[str, Any]:
    """Load NetClass definitions, assignments, and wildcard patterns from `.kicad_pro`."""
    empty: dict[str, Any] = {
        "classes": {},
        "netclass_assignments": {},
        "netclass_patterns": [],
    }
    if pro_path is None or not pro_path.is_file():
        return empty
    try:
        raw = json.loads(pro_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    net_settings = raw.get("net_settings")
    if not isinstance(net_settings, dict):
        return empty

    classes: dict[str, dict[str, float]] = {}
    raw_classes = net_settings.get("classes")
    if isinstance(raw_classes, list):
        for entry in raw_classes:
            if not isinstance(entry, dict):
                continue
            cname = entry.get("name")
            if not isinstance(cname, str) or not cname.strip():
                continue
            cfg: dict[str, float] = {}
            for field in ("track_width", "clearance", "via_diameter", "via_drill", "diff_pair_width", "diff_pair_gap"):
                if field in entry and entry[field] is not None:
                    ok, val = _is_finite_float(entry[field])
                    if ok and val > 0.0:
                        cfg[field] = _rf(val)
            classes[cname.strip()] = cfg

    assignments: dict[str, set[str]] = defaultdict(set)
    raw_assign = net_settings.get("netclass_assignments")
    if isinstance(raw_assign, dict):
        for net_name, cls_val in raw_assign.items():
            if not isinstance(net_name, str) or not net_name.strip():
                continue
            if isinstance(cls_val, str) and cls_val.strip():
                assignments[net_name].add(cls_val.strip())
            elif isinstance(cls_val, list):
                for cls in cls_val:
                    if isinstance(cls, str) and cls.strip():
                        assignments[net_name].add(cls.strip())

    patterns: list[tuple[str, str]] = []
    raw_patterns = net_settings.get("netclass_patterns")
    if isinstance(raw_patterns, list):
        for entry in raw_patterns:
            if not isinstance(entry, dict):
                continue
            pat = entry.get("pattern")
            nc = entry.get("netclass")
            if isinstance(pat, str) and pat.strip() and isinstance(nc, str) and nc.strip():
                patterns.append((pat.strip(), nc.strip()))

    raw_khd = raw.get("kicad_hybrid_designer")
    prw_raw = raw_khd.get("power_rail_widths") if isinstance(raw_khd, dict) else None
    power_rail_widths: dict[str, dict[str, float]] = {}
    if isinstance(prw_raw, dict):
        for rname, rcfg in prw_raw.items():
            if not isinstance(rname, str) or not rname.strip() or not isinstance(rcfg, dict):
                continue
            cleaned: dict[str, float] = {}
            for k in ("current_a", "outer_oz", "inner_oz", "temp_rise_c", "outer_width_mm", "inner_width_mm"):
                if k in rcfg and rcfg[k] is not None:
                    ok, val = _is_finite_float(rcfg[k])
                    if ok and val > 0.0:
                        cleaned[k] = round(val, 4)
            if cleaned:
                power_rail_widths[rname.strip()] = cleaned

    return {
        "classes": classes,
        "netclass_assignments": dict(assignments),
        "netclass_patterns": patterns,
        "power_rail_widths": power_rail_widths,
    }


class RoutingRules:
    """Unified DRU + `.kicad_pro` + Hardware Contract routing rule evaluator."""

    def __init__(
        self,
        *,
        dru_data: dict[str, Any] | None = None,
        pro_data: dict[str, Any] | None = None,
        contract: dict[str, Any] | None = None,
    ) -> None:
        self.dru_data = dru_data or {"rules": [], "disallowed_track_layers": set(), "edge_clearance_mm": None}
        self.pro_data = pro_data or {"classes": {}, "netclass_assignments": {}, "netclass_patterns": [], "power_rail_widths": {}}
        self.contract = contract or {}
        self.disallowed_track_layers: set[str] = set(self.dru_data.get("disallowed_track_layers") or ())

        self._classes: dict[str, dict[str, float]] = dict(self.pro_data.get("classes") or {})
        self._classes_upper: dict[str, dict[str, float]] = {
            k.upper(): v for k, v in self._classes.items()
        }

        self._assignments: dict[str, set[str]] = defaultdict(set)
        for net_name, cls_set in (self.pro_data.get("netclass_assignments") or {}).items():
            self._assignments[net_name].update(cls_set)
        for net_name, nc_name in (self.contract.get("net_to_class") or {}).items():
            if isinstance(nc_name, str) and nc_name.strip():
                self._assignments[net_name].add(nc_name.strip())
        for nc_name, net_list in (self.contract.get("netclasses") or {}).items():
            if isinstance(net_list, list):
                for nname in net_list:
                    if isinstance(nname, str) and nname.strip():
                        self._assignments[nname.strip()].add(nc_name)

        self._power_rail_widths: dict[str, dict[str, float]] = {
            k: dict(v) for k, v in (self.pro_data.get("power_rail_widths") or {}).items()
            if isinstance(v, dict)
        }
        fab_cfg = self.contract.get("fab") if isinstance(self.contract.get("fab"), dict) else {}
        if fab_cfg and (fab_cfg.get("rail_currents_a") or fab_cfg.get("power_current_a") is not None):
            # Pure IPC-2221 fallback matching calc_impedance.compute_rail_power_widths (no calc_impedance import in _routing).
            board_cfg = self.contract.get("board") if isinstance(self.contract.get("board"), dict) else {}
            layers = int(board_cfg.get("layers") or 2)
            ok_o, out_oz = _is_finite_float(fab_cfg.get("copper_oz", 1.0))
            outer_oz = out_oz if (ok_o and out_oz > 0.0) else 1.0
            raw_in_oz = fab_cfg.get("inner_copper_oz")
            ok_i, in_oz = _is_finite_float(raw_in_oz) if raw_in_oz is not None else (False, 0.0)
            inner_oz = in_oz if (ok_i and in_oz > 0.0) else (0.5 if layers >= 4 else outer_oz)
            ok_dt, dt_v = _is_finite_float(fab_cfg.get("temp_rise_c", 20.0))
            temp_rise_c = dt_v if (ok_dt and dt_v > 0.0) else 20.0
            raw_rails = fab_cfg.get("rail_currents_a") if isinstance(fab_cfg.get("rail_currents_a"), dict) else {}
            ok_g, g_cur = _is_finite_float(fab_cfg.get("power_current_a")) if fab_cfg.get("power_current_a") is not None else (False, 0.0)
            pwr_names = {str(k).strip() for k in raw_rails.keys() if str(k).strip()}
            for n in (self.contract.get("netclasses") or {}).get("POWER") or ():
                if str(n or "").strip():
                    pwr_names.add(str(n).strip())
            for rname in pwr_names:
                if rname in self._power_rail_widths:
                    continue
                ok_c, cur_a = _is_finite_float(raw_rails[rname]) if rname in raw_rails else (ok_g, g_cur)
                if not ok_c or cur_a <= 0.0:
                    continue
                w_out = ((cur_a / (0.048 * (temp_rise_c**0.44))) ** (1.0 / 0.725)) / (outer_oz * 1.378) * 0.0254
                w_in = ((cur_a / (0.024 * (temp_rise_c**0.44))) ** (1.0 / 0.725)) / (inner_oz * 1.378) * 0.0254
                self._power_rail_widths[rname] = {
                    "current_a": round(cur_a, 4),
                    "outer_oz": round(outer_oz, 4),
                    "inner_oz": round(inner_oz, 4),
                    "temp_rise_c": round(temp_rise_c, 4),
                    "outer_width_mm": round(w_out, 4),
                    "inner_width_mm": round(w_in, 4),
                }

        self._patterns: list[tuple[str, str]] = list(self.pro_data.get("netclass_patterns") or [])
        self._explicit_cls_cache: dict[str, frozenset[str]] = {}
        self._pro_field_cache: dict[tuple[str, str], float | None] = {}
        self._dru_cache: dict[tuple[str, str, str | None], float | None] = {}
        self._tw_cache: dict[tuple[str, float], float] = {}
        self._clr_mm_cache: dict[tuple[str, str | None, float], float] = {}

    @classmethod
    def from_sources(
        cls,
        pcb_path: Path | None = None,
        *,
        dru_path: Path | None = None,
        pro_path: Path | None = None,
        contract: dict[str, Any] | None = None,
    ) -> RoutingRules:
        """Build `RoutingRules`, auto-discovering companion `.kicad_dru` and `.kicad_pro` from `pcb_path`."""
        resolved_dru = dru_path
        resolved_pro = pro_path
        if pcb_path is not None:
            if resolved_dru is None:
                cand_dru = pcb_path.with_suffix(".kicad_dru")
                if cand_dru.is_file():
                    resolved_dru = cand_dru
            if resolved_pro is None:
                cand_pro = pcb_path.with_suffix(".kicad_pro")
                if cand_pro.is_file():
                    resolved_pro = cand_pro
        return cls(
            dru_data=parse_dru_rules(resolved_dru),
            pro_data=load_pro_rules(resolved_pro),
            contract=contract,
        )

    def _explicit_classes(self, net_name: str) -> frozenset[str]:
        cached = self._explicit_cls_cache.get(net_name)
        if cached is not None:
            return cached
        out: set[str] = set()
        if net_name in self._assignments:
            out.update(self._assignments[net_name])
        for pat, nc in self._patterns:
            if fnmatch.fnmatchcase(net_name, pat):
                out.add(nc)
        res = frozenset(out)
        self._explicit_cls_cache[net_name] = res
        return res

    def net_classes(self, net_name: str) -> set[str]:
        """Return resolved NetClasses for `net_name`, always including 'Default' / 'DEFAULT'."""
        classes = set(self._explicit_classes(net_name))
        classes.add("Default")
        classes.add("DEFAULT")
        return classes

    def _pro_class_field(self, net_name: str, field: str) -> float | None:
        ckey = (net_name, field)
        if ckey in self._pro_field_cache:
            return self._pro_field_cache[ckey]
        explicit = self._explicit_classes(net_name)
        explicit_vals: list[float] = []
        for cname in explicit:
            cfg = self._classes.get(cname) or self._classes_upper.get(cname.upper())
            if cfg and field in cfg:
                explicit_vals.append(cfg[field])
        if explicit_vals:
            res: float | None = max(explicit_vals)
            self._pro_field_cache[ckey] = res
            return res

        fallback_vals: list[float] = []
        for dname in ("Default", "DEFAULT"):
            cfg = self._classes.get(dname)
            if cfg and field in cfg:
                fallback_vals.append(cfg[field])
        res = max(fallback_vals) if fallback_vals else None
        self._pro_field_cache[ckey] = res
        return res

    def _dru_constraint_max(
        self,
        ctype: str,
        net_a: str,
        net_b: str | None = None,
    ) -> float | None:
        ckey = (ctype, net_a, net_b)
        if ckey in self._dru_cache:
            return self._dru_cache[ckey]
        classes_a = self.net_classes(net_a)
        classes_b = self.net_classes(net_b) if net_b is not None else None
        vals: list[float] = []
        for rule in self.dru_data.get("rules") or ():
            cbounds = rule.get("constraints", {}).get(ctype)
            if not cbounds:
                continue
            rlayer = rule.get("layer")
            if rlayer and rlayer in self.disallowed_track_layers:
                continue
            cond = rule.get("condition")
            if net_b is not None:
                matched = _eval_dru_condition(
                    cond,
                    net_a=net_a,
                    classes_a=classes_a,
                    net_b=net_b,
                    classes_b=classes_b,
                ) or _eval_dru_condition(
                    cond,
                    net_a=net_b,
                    classes_a=classes_b or {"Default", "DEFAULT"},
                    net_b=net_a,
                    classes_b=classes_a,
                )
            else:
                matched = _eval_dru_condition(
                    cond,
                    net_a=net_a,
                    classes_a=classes_a,
                    net_b=None,
                    classes_b=None,
                )
            if not matched:
                continue
            val = cbounds.get("min")
            if val is None:
                val = cbounds.get("opt")
            if val is not None:
                vals.append(val)
        res = max(vals) if vals else None
        self._dru_cache[ckey] = res
        return res

    def track_width_mm(self, net_name: str, default: float = 0.25) -> float:
        """Return the minimum required track width (mm) combining DRU and `.kicad_pro` rules."""
        ckey = (net_name, default)
        cached = self._tw_cache.get(ckey)
        if cached is not None:
            return cached
        cands: list[float] = []
        dru_w = self._dru_constraint_max("track_width", net_name)
        if dru_w is not None:
            cands.append(dru_w)
        pro_w = self._pro_class_field(net_name, "track_width")
        if pro_w is not None:
            cands.append(pro_w)
        res = _rf(max(cands)) if cands else _rf(default)
        self._tw_cache[ckey] = res
        return res

    def clearance_mm(self, net_a: str, net_b: str | None = None, default: float = 0.2) -> float:
        """Return the minimum required clearance (mm) between `net_a` and `net_b`."""
        ckey = (net_a, net_b, default)
        cached = self._clr_mm_cache.get(ckey)
        if cached is not None:
            return cached
        cands: list[float] = []
        dru_c = self._dru_constraint_max("clearance", net_a, net_b)
        if dru_c is not None:
            cands.append(dru_c)
        pro_a = self._pro_class_field(net_a, "clearance")
        if pro_a is not None:
            cands.append(pro_a)
        if net_b is not None:
            pro_b = self._pro_class_field(net_b, "clearance")
            if pro_b is not None:
                cands.append(pro_b)
        res = _rf(max(cands)) if cands else _rf(default)
        self._clr_mm_cache[ckey] = res
        return res

    def center_pitch_mm(
        self,
        net_a: str,
        net_b: str,
        *,
        spacing_mode: str = "dru",
        width_override: float | None = None,
        extra_clearance_mm: float = 0.0,
        pitch_override: float | None = None,
    ) -> float:
        """Compute center-to-center track pitch (mm) for parallel/bus routing."""
        if spacing_mode == "fixed" and pitch_override is not None:
            return _rf(pitch_override)
        w1 = float(width_override) if width_override is not None else self.track_width_mm(net_a)
        w2 = float(width_override) if width_override is not None else self.track_width_mm(net_b)
        clr = self.clearance_mm(net_a, net_b)
        if spacing_mode == "3w":
            clr = max(clr, 3.0 * max(w1, w2))
        return _rf(w1 * 0.5 + clr + w2 * 0.5 + float(extra_clearance_mm))

    def via_spec(self, net_name: str = "") -> tuple[float, float]:
        """Return `(size_mm, drill_mm)` for vias on `net_name`."""
        routing_cfg = self.contract.get("routing") if isinstance(self.contract.get("routing"), dict) else {}
        via_cfg = routing_cfg.get("via") if isinstance(routing_cfg.get("via"), dict) else {}

        size_cands: list[float] = []
        drill_cands: list[float] = []

        dru_sz = self._dru_constraint_max("via_diameter", net_name)
        dru_dr = self._dru_constraint_max("via_drill", net_name)
        if dru_sz is not None:
            size_cands.append(dru_sz)
        if dru_dr is not None:
            drill_cands.append(dru_dr)

        pro_sz = self._pro_class_field(net_name, "via_diameter")
        pro_dr = self._pro_class_field(net_name, "via_drill")
        if pro_sz is not None:
            size_cands.append(pro_sz)
        if pro_dr is not None:
            drill_cands.append(pro_dr)

        if not size_cands and via_cfg.get("size_mm") is not None:
            ok_s, s_val = _is_finite_float(via_cfg["size_mm"])
            if ok_s and s_val > 0.0:
                size_cands.append(s_val)
        if not drill_cands and via_cfg.get("drill_mm") is not None:
            ok_d, d_val = _is_finite_float(via_cfg["drill_mm"])
            if ok_d and d_val > 0.0:
                drill_cands.append(d_val)

        drill_mm = _rf(max(drill_cands)) if drill_cands else 0.3
        size_mm = _rf(max(size_cands)) if size_cands else _rf(max(0.6, drill_mm + 0.3))
        if size_mm <= drill_mm:
            size_mm = _rf(drill_mm + 0.3)
        return size_mm, drill_mm

    def is_single_sided_bcu(self) -> bool:
        """Return True if routing is restricted to single-sided B.Cu."""
        board = self.contract.get("board") if isinstance(self.contract.get("board"), dict) else {}
        fab = self.contract.get("fab") if isinstance(self.contract.get("fab"), dict) else {}
        if board.get("layers") == 1:
            return True
        if str(fab.get("mode") or "").strip().lower() == "diy-water-wash":
            return True
        return "F.Cu" in self.disallowed_track_layers

    def default_signal_layer(self) -> str:
        """Return default signal copper layer for new traces."""
        if self.is_single_sided_bcu():
            return "B.Cu"
        routing_cfg = self.contract.get("routing") if isinstance(self.contract.get("routing"), dict) else {}
        layer = routing_cfg.get("default_layer")
        if isinstance(layer, str) and layer.strip():
            return layer.strip()
        return "F.Cu"

    def power_track_width_mm(self, net_name: str, layer: str, *, default: float = 0.35) -> float:
        """Return layer-aware IPC-2221 target width (mm) for a power rail on outer or inner copper."""
        base_tw = self.track_width_mm(net_name, default=default)
        rcfg = self._power_rail_widths.get(net_name)
        if not isinstance(rcfg, dict):
            return base_tw
        field = "inner_width_mm" if _IN_LAYER_RE.match(str(layer or "")) else "outer_width_mm"
        val = rcfg.get(field)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0:
            return _rf(max(base_tw, float(val)))
        return base_tw

    def rail_current_a(self, net_name: str) -> float | None:
        """Return declared DC current budget (A) for a power rail, or None."""
        rcfg = self._power_rail_widths.get(net_name)
        if isinstance(rcfg, dict):
            val = rcfg.get("current_a")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0:
                return float(val)
        fab = self.contract.get("fab") if isinstance(self.contract.get("fab"), dict) else {}
        raw_rails = fab.get("rail_currents_a") if isinstance(fab.get("rail_currents_a"), dict) else {}
        if net_name in raw_rails:
            ok, v = _is_finite_float(raw_rails[net_name])
            if ok and v > 0.0:
                return float(v)
        if "POWER" in {c.upper() for c in self.net_classes(net_name)} and fab.get("power_current_a") is not None:
            ok, v = _is_finite_float(fab["power_current_a"])
            if ok and v > 0.0:
                return float(v)
        return None

    def power_temp_rise_c(self) -> float:
        """Return allowable DC temperature rise (deg C) for power sizing/vias (default 20.0)."""
        fab = self.contract.get("fab") if isinstance(self.contract.get("fab"), dict) else {}
        if fab.get("temp_rise_c") is not None:
            ok, v = _is_finite_float(fab["temp_rise_c"])
            if ok and v > 0.0:
                return float(v)
        for rcfg in self._power_rail_widths.values():
            val = rcfg.get("temp_rise_c")
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0:
                return float(val)
        return 20.0


def point_to_segment_dist(
    pt: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    """Return minimum Euclidean distance from point `pt` to segment `(a, b)`."""
    px, py = pt
    ax, ay = a
    bx, by = b
    vx = bx - ax
    vy = by - ay
    l2 = vx * vx + vy * vy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * vx + (py - ay) * vy) / l2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _point_on_seg(pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float], eps: float = 1e-9) -> bool:
    px, py = pt
    ax, ay = a
    bx, by = b
    if px < min(ax, bx) - eps or px > max(ax, bx) + eps or py < min(ay, by) - eps or py > max(ay, by) + eps:
        return False
    dx, dy = bx - ax, by - ay
    seg_len = math.hypot(dx, dy)
    if seg_len <= eps:
        return math.hypot(px - ax, py - ay) <= eps
    return abs((px - ax) * dy - (py - ay) * dx) / seg_len <= eps


def _segments_intersect_inclusive(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
    eps: float = 1e-9,
) -> bool:
    if (
        max(p1[0], p2[0]) < min(q1[0], q2[0]) - eps
        or max(q1[0], q2[0]) < min(p1[0], p2[0]) - eps
        or max(p1[1], p2[1]) < min(q1[1], q2[1]) - eps
        or max(q1[1], q2[1]) < min(p1[1], p2[1]) - eps
    ):
        return False

    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    o1 = _orient(p1, p2, q1)
    o2 = _orient(p1, p2, q2)
    o3 = _orient(q1, q2, p1)
    o4 = _orient(q1, q2, p2)

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _point_on_seg(q1, p1, p2, eps=eps):
        return True
    if abs(o2) <= eps and _point_on_seg(q2, p1, p2, eps=eps):
        return True
    if abs(o3) <= eps and _point_on_seg(p1, q1, q2, eps=eps):
        return True
    if abs(o4) <= eps and _point_on_seg(p2, q1, q2, eps=eps):
        return True
    return False


def segment_to_segment_dist(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> float:
    """Return minimum Euclidean distance between segments `(a1, a2)` and `(b1, b2)`."""
    if _segments_intersect_inclusive(a1, a2, b1, b2):
        return 0.0
    return min(
        point_to_segment_dist(a1, b1, b2),
        point_to_segment_dist(a2, b1, b2),
        point_to_segment_dist(b1, a1, a2),
        point_to_segment_dist(b2, a1, a2),
    )


def _zone_matches_layer(layer: str, zlayers: list[str]) -> bool:
    if not zlayers:
        return True
    if layer == "*.Cu":
        return "*.Cu" in zlayers or any(ly.endswith(".Cu") for ly in zlayers)
    if "*.Cu" in zlayers and layer.endswith(".Cu"):
        return True
    return layer in zlayers


def _zone_disallows(zone: dict[str, Any], *, check_tracks: bool, check_vias: bool) -> bool:
    if "disallow_tracks" in zone or "disallow_vias" in zone:
        hit_t = check_tracks and bool(zone.get("disallow_tracks"))
        hit_v = check_vias and bool(zone.get("disallow_vias"))
        return hit_t or hit_v
    raw_disallow = zone.get("disallow")
    if isinstance(raw_disallow, (list, tuple, set, frozenset)):
        dset = {str(x).lower() for x in raw_disallow}
        return (check_tracks and "tracks" in dset) or (check_vias and "vias" in dset)
    return check_tracks or check_vias


def _zone_poly(zone: dict[str, Any]) -> list[tuple[float, float]]:
    raw = zone.get("points")
    if raw is None:
        raw = zone.get("points_mm")
    if not raw:
        return []
    return [(float(p[0]), float(p[1])) for p in raw]


def segment_hits_keepout(
    p1: tuple[float, float],
    p2: tuple[float, float],
    layer: str,
    keepout_zones: list[dict],
    *,
    check_tracks: bool = True,
    check_vias: bool = False,
) -> str | None:
    """Return keepout zone name if segment `(p1, p2)` on `layer` enters a disallowing keepout, else None."""
    for zone in keepout_zones:
        if not _zone_disallows(zone, check_tracks=check_tracks, check_vias=check_vias):
            continue
        if not _zone_matches_layer(layer, zone.get("layers") or []):
            continue
        poly = _zone_poly(zone)
        if len(poly) < 3:
            continue
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        if not _segment_intersects_box_liang_barsky(p1, p2, min(xs), min(ys), max(xs), max(ys)):
            continue
        if point_in_outlines(p1, [poly]) or point_in_outlines(p2, [poly]):
            return str(zone.get("name") or "KEEPOUT")
        m = len(poly)
        for k in range(m):
            if _segments_intersect_inclusive(p1, p2, poly[k], poly[(k + 1) % m]):
                return str(zone.get("name") or "KEEPOUT")
    return None


def point_hits_keepout(
    pt: tuple[float, float],
    layer: str,
    keepout_zones: list[dict],
    *,
    check_tracks: bool = False,
    check_vias: bool = True,
) -> str | None:
    """Return keepout zone name if point `pt` on `layer` lies inside a disallowing keepout, else None."""
    for zone in keepout_zones:
        if not _zone_disallows(zone, check_tracks=check_tracks, check_vias=check_vias):
            continue
        if not _zone_matches_layer(layer, zone.get("layers") or []):
            continue
        poly = _zone_poly(zone)
        if len(poly) >= 3 and point_in_outlines(pt, [poly]):
            return str(zone.get("name") or "KEEPOUT")
    return None


def _pad_matches_layer(layer: str, pad: dict[str, Any]) -> bool:
    pad_layers = pad.get("layers") or []
    if not pad_layers:
        return pad.get("type") in ("thru_hole", "np_thru_hole")
    if layer == "*.Cu":
        return "*.Cu" in pad_layers or any(str(ly).endswith(".Cu") for ly in pad_layers)
    if "*.Cu" in pad_layers and layer.endswith(".Cu"):
        return True
    return layer in pad_layers


def _board_to_pad_local(
    pt: tuple[float, float],
    px: float,
    py: float,
    rot_deg: float,
) -> tuple[float, float]:
    dx = pt[0] - px
    dy = pt[1] - py
    r = rot_deg % 360.0
    if r <= 1e-9 or r >= 360.0 - 1e-9:
        return dx, dy
    if abs(r - 90.0) <= 1e-9:
        return -dy, dx
    if abs(r - 180.0) <= 1e-9:
        return -dx, -dy
    if abs(r - 270.0) <= 1e-9:
        return dy, -dx
    rad = math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return dx * ca - dy * sa, dx * sa + dy * ca


def _dist_segment_to_aabb(
    lp1: tuple[float, float],
    lp2: tuple[float, float],
    hw: float,
    hh: float,
) -> float:
    x1, y1 = lp1
    x2, y2 = lp2
    if x1 == x2:
        dx = (x1 if x1 >= 0.0 else -x1) - hw
        y_lo, y_hi = (y1, y2) if y1 <= y2 else (y2, y1)
        if y_lo <= hh and y_hi >= -hh:
            return 0.0 if dx <= 0.0 else dx
        dy = (y_lo - hh) if y_lo > hh else (-hh - y_hi)
        return dy if dx <= 0.0 else math.hypot(dx, dy)
    if y1 == y2:
        dy = (y1 if y1 >= 0.0 else -y1) - hh
        x_lo, x_hi = (x1, x2) if x1 <= x2 else (x2, x1)
        if x_lo <= hw and x_hi >= -hw:
            return 0.0 if dy <= 0.0 else dy
        dx = (x_lo - hw) if x_lo > hw else (-hw - x_hi)
        return dx if dy <= 0.0 else math.hypot(dx, dy)
    if _segment_intersects_box_liang_barsky(lp1, lp2, -hw, -hh, hw, hh):
        return 0.0
    dx1 = (x1 if x1 >= 0.0 else -x1) - hw
    dy1 = (y1 if y1 >= 0.0 else -y1) - hh
    dx2 = (x2 if x2 >= 0.0 else -x2) - hw
    dy2 = (y2 if y2 >= 0.0 else -y2) - hh
    d1 = math.hypot(dx1 if dx1 > 0.0 else 0.0, dy1 if dy1 > 0.0 else 0.0)
    d2 = math.hypot(dx2 if dx2 > 0.0 else 0.0, dy2 if dy2 > 0.0 else 0.0)
    best = d1 if d1 <= d2 else d2
    vx = x2 - x1
    vy = y2 - y1
    l2 = vx * vx + vy * vy
    if l2 > 1e-12:
        inv_l2 = 1.0 / l2
        for cx, cy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
            t = ((cx - x1) * vx + (cy - y1) * vy) * inv_l2
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
            dc = math.hypot(cx - (x1 + t * vx), cy - (y1 + t * vy))
            if dc < best:
                best = dc
    return best


def _segment_to_pad_edge_dist(
    p1: tuple[float, float],
    p2: tuple[float, float],
    pad: dict[str, Any],
) -> float:
    px = float(pad["x_mm"])
    py = float(pad["y_mm"])
    is_pt = (p1[0] == p2[0]) and (p1[1] == p2[1])
    if pad.get("is_npth"):
        r_hole = 0.5 * max(
            float(pad.get("drill_mm", 0.0)),
            float(pad.get("size_w_mm", 0.0)),
            float(pad.get("size_h_mm", 0.0)),
        )
        return (math.hypot(p1[0] - px, p1[1] - py) if is_pt else point_to_segment_dist((px, py), p1, p2)) - r_hole

    sw = float(pad.get("size_w_mm", 0.0))
    sh = float(pad.get("size_h_mm", 0.0))
    shape = str(pad.get("shape", "")).lower()
    if shape == "circle" or (sw <= 0.0 and sh <= 0.0):
        r_pad = 0.5 * max(sw, sh, float(pad.get("drill_mm", 0.0)))
        return (math.hypot(p1[0] - px, p1[1] - py) if is_pt else point_to_segment_dist((px, py), p1, p2)) - r_pad

    rot_deg = float(pad.get("rot_deg", 0.0))
    lp1 = _board_to_pad_local(p1, px, py, rot_deg)
    if is_pt:
        if shape == "oval" and abs(sw - sh) > 1e-6:
            if sw > sh:
                half_span = 0.5 * (sw - sh)
                return point_to_segment_dist(lp1, (-half_span, 0.0), (half_span, 0.0)) - 0.5 * sh
            half_span = 0.5 * (sh - sw)
            return point_to_segment_dist(lp1, (0.0, -half_span), (0.0, half_span)) - 0.5 * sw
        dx_a = abs(lp1[0]) - 0.5 * sw
        dy_a = abs(lp1[1]) - 0.5 * sh
        if dx_a <= 0.0 and dy_a <= 0.0:
            return 0.0
        return math.hypot(dx_a if dx_a > 0.0 else 0.0, dy_a if dy_a > 0.0 else 0.0)

    lp2 = _board_to_pad_local(p2, px, py, rot_deg)
    if shape == "oval" and abs(sw - sh) > 1e-6:
        if sw > sh:
            half_span = 0.5 * (sw - sh)
            return segment_to_segment_dist(lp1, lp2, (-half_span, 0.0), (half_span, 0.0)) - 0.5 * sh
        half_span = 0.5 * (sh - sw)
        return segment_to_segment_dist(lp1, lp2, (0.0, -half_span), (0.0, half_span)) - 0.5 * sw

    return _dist_segment_to_aabb(lp1, lp2, 0.5 * sw, 0.5 * sh)


def segment_hits_foreign_pad(
    p1: tuple[float, float],
    p2: tuple[float, float],
    width_mm: float,
    layer: str,
    net_name: str,
    pads: list[dict],
    clearance_mm: float,
) -> dict | None:
    """Return the first foreign (or NPTH) pad violating copper clearance to segment `(p1, p2)`, else None."""
    req_edge_dist = 0.5 * float(width_mm) + float(clearance_mm) - 1e-9
    for pad in pads:
        if not pad.get("is_npth") and net_name and pad.get("net") == net_name:
            continue
        if not _pad_matches_layer(layer, pad):
            continue
        if _segment_to_pad_edge_dist(p1, p2, pad) < req_edge_dist:
            return pad
    return None


def detect_pad_fanout_clearance(rules: RoutingRules) -> float | None:
    """Return DRU fine-pitch pad-fanout clearance floor if declared (A.Type == 'Pad' || B.Type == 'Pad')."""
    vals: list[float] = []
    for rule in (rules.dru_data or {}).get("rules") or ():
        cond = str(rule.get("condition") or "")
        if "pad" not in cond.lower():
            continue
        if re.search(r"[AB]\.Type\s*==\s*['\"]Pad['\"]", cond, re.IGNORECASE):
            clr_bounds = (rule.get("constraints") or {}).get("clearance") or {}
            v = clr_bounds.get("min") or clr_bounds.get("opt")
            if v is not None and v > 0.0:
                vals.append(float(v))
    return max(vals) if vals else None


def extract_pcb_pours(root: list, nets: dict[int, str]) -> list[tuple[int, dict[str, Any]]]:
    """Return `(root_idx, pour_meta)` for every non-keepout copper pour `(zone ...)`."""
    pours: list[tuple[int, dict[str, Any]]] = []
    for idx, item in enumerate(root):
        if not isinstance(item, list) or not item or item[0] != "zone":
            continue
        if find_sub(item, "keepout") is not None:
            continue
        net_sub = find_sub(item, "net")
        net_id = 0
        str_net_name = ""
        if net_sub and len(net_sub) >= 2:
            try:
                net_id = int(net_sub[1])
            except (TypeError, ValueError):
                str_net_name = str(net_sub[1]).strip()
                net_id = 0
        net_name_sub = find_sub(item, "net_name")
        net_name = (
            str(net_name_sub[1])
            if (net_name_sub and len(net_name_sub) >= 2)
            else (str_net_name or nets.get(net_id, ""))
        )
        layer_sub = find_sub(item, "layer")
        layer = str(layer_sub[1]) if (layer_sub and len(layer_sub) >= 2) else ""
        if not layer:
            layers_sub = find_sub(item, "layers")
            if layers_sub and len(layers_sub) >= 2:
                layer = str(layers_sub[1])
        poly_sub = find_sub(item, "polygon")
        pts_sub = find_sub(poly_sub, "pts") if poly_sub is not None else None
        pts: list[list[float]] = []
        if pts_sub is not None:
            for ch in pts_sub[1:]:
                if isinstance(ch, list) and ch and ch[0] == "xy":
                    xy = parse_xy(ch)
                    if xy is not None:
                        pts.append([_rf(xy[0]), _rf(xy[1])])
        filled_polygons: list[list[list[float]]] = []
        for fpoly in find_all_sub(item, "filled_polygon"):
            fpts_sub = find_sub(fpoly, "pts")
            if fpts_sub is None:
                continue
            fpts: list[list[float]] = []
            for ch in fpts_sub[1:]:
                if isinstance(ch, list) and ch and ch[0] == "xy":
                    xy = parse_xy(ch)
                    if xy is not None:
                        fpts.append([_rf(xy[0]), _rf(xy[1])])
            if len(fpts) >= 3:
                filled_polygons.append(fpts)
        pours.append(
            (
                idx,
                {
                    "net_id": net_id,
                    "net": net_name,
                    "layer": layer,
                    "points_mm": pts,
                    "filled_polygons": filled_polygons,
                },
            )
        )
    return pours


__all__ = [
    "RoutingRules",
    "backup_file",
    "detect_pad_fanout_clearance",
    "extract_pcb_pours",
    "extract_routing_context",
    "is_item_locked",
    "load_pro_rules",
    "make_segment_node",
    "make_via_node",
    "parse_dru_rules",
    "point_hits_keepout",
    "point_to_segment_dist",
    "segment_hits_foreign_pad",
    "segment_hits_keepout",
    "segment_to_segment_dist",
    "write_utf8_no_bom",
]
