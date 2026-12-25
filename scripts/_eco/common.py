"""Shared AST snapshot, backup, and geometry helpers for bidirectional ECO."""

from __future__ import annotations

import math
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

if __package__ == "scripts._eco":
    from .._placement.geometry import (
        _OUTLINE_CHAIN_TOL_MM,
        _chain_polylines,
        _extract_poly_pts,
        _is_finite_float,
        _is_footprint_locked_native,
        _parse_at_pose,
        _sample_arc_points,
    )
    from .._scaffold.contract import _KEEPOUT_KEYS, _rf
    from .._sexp import find_all_sub, find_sub, parse_xy, resolve_net_name
else:
    from _placement.geometry import (
        _OUTLINE_CHAIN_TOL_MM,
        _chain_polylines,
        _extract_poly_pts,
        _is_finite_float,
        _is_footprint_locked_native,
        _parse_at_pose,
        _sample_arc_points,
    )
    from _scaffold.contract import _KEEPOUT_KEYS, _rf
    from _sexp import find_all_sub, find_sub, parse_xy, resolve_net_name


def backup_file(path: Path) -> Path | None:
    """Create `<path>.bak` if `path` exists, returning the backup path or None."""
    if not path.is_file():
        return None
    bak_path = path.with_name(path.name + ".bak")
    shutil.copy2(path, bak_path)
    return bak_path


def write_utf8_no_bom(path: Path, text: str) -> None:
    """Atomically write UTF-8 text with Unix LF newlines and no BOM."""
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


def extract_pcb_nets(root: list) -> dict[int, str]:
    """Extract top-level `(net <id> "<name>")` mapping from `.kicad_pcb` AST."""
    nets: dict[int, str] = {}
    for item in root:
        if isinstance(item, list) and len(item) >= 3 and item[0] == "net":
            try:
                nets[int(item[1])] = str(item[2])
            except (TypeError, ValueError):
                continue
    return nets


def extract_footprint_info(fp_node: list, nets: dict[int, str]) -> dict[str, Any]:
    """Extract reference, pose, layer, lock, properties, sch_uuid, and pad nets from a footprint AST."""
    fp_spec = str(fp_node[1]) if len(fp_node) >= 2 else ""
    pose = _parse_at_pose(find_sub(fp_node, "at")) or (0.0, 0.0, 0.0)
    layer_sub = find_sub(fp_node, "layer")
    raw_layer = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else "F.Cu"
    layer = raw_layer if raw_layer in ("F.Cu", "B.Cu") else "F.Cu"

    ref = ""
    value = ""
    props: dict[str, str] = {}
    for prop in find_all_sub(fp_node, "property"):
        if len(prop) >= 3:
            pname = str(prop[1])
            pval = str(prop[2])
            props[pname] = pval
            if pname == "Reference" and not ref:
                ref = pval
            elif pname == "Value" and not value:
                value = pval
    if not ref or not value:
        for fpt in find_all_sub(fp_node, "fp_text"):
            if len(fpt) >= 3:
                ftype = str(fpt[1])
                fval = str(fpt[2])
                if ftype == "reference" and not ref:
                    ref = fval
                elif ftype == "value" and not value:
                    value = fval

    attr_sub = find_sub(fp_node, "attr")
    is_dnp = bool(attr_sub and any(str(tok).lower() == "dnp" for tok in attr_sub[1:]))
    if not is_dnp:
        dnp_sub = find_sub(fp_node, "dnp")
        if dnp_sub and (len(dnp_sub) == 1 or str(dnp_sub[1]).lower() in ("yes", "true", "1")):
            is_dnp = True

    path_sub = find_sub(fp_node, "path")
    sch_uuid = ""
    if path_sub and len(path_sub) >= 2:
        raw_path = str(path_sub[1]).strip()
        sch_uuid = raw_path.rsplit("/", 1)[-1] if "/" in raw_path else raw_path

    pad_nets: dict[str, str] = {}
    for pad in find_all_sub(fp_node, "pad"):
        pnum = str(pad[1]).strip() if len(pad) >= 2 else ""
        ptype = str(pad[2]).lower() if len(pad) >= 3 else ""
        if not pnum or ptype == "np_thru_hole":
            continue
        pnet = find_sub(pad, "net")
        net_name = ""
        if pnet and len(pnet) >= 3:
            net_name = str(pnet[2])
        elif pnet and len(pnet) == 2:
            net_name = resolve_net_name(str(pnet[1]), nets)
        if pnum not in pad_nets:
            pad_nets[pnum] = net_name

    return {
        "ref": ref,
        "value": value,
        "footprint": fp_spec,
        "x_mm": _rf(pose[0]),
        "y_mm": _rf(pose[1]),
        "rot_deg": _rf(pose[2] % 360.0),
        "layer": layer,
        "locked": _is_footprint_locked_native(fp_node),
        "dnp": is_dnp,
        "sch_uuid": sch_uuid,
        "datasheet": props.get("Datasheet", ""),
        "lcsc": props.get("LCSC", ""),
        "mpn": props.get("MPN", ""),
        "pad_nets": pad_nets,
    }


def is_axis_aligned_rect(
    pts: list[tuple[float, float]] | list[list[float]],
    tol: float = 1e-4,
) -> tuple[float, float, float, float] | None:
    """Return `(x1, y1, x2, y2)` if `pts` forms a 4-vertex axis-aligned rectangle, else None."""
    if len(pts) != 4:
        return None
    fpts = [(float(p[0]), float(p[1])) for p in pts]
    xs = [p[0] for p in fpts]
    ys = [p[1] for p in fpts]
    x1, x2 = min(xs), max(xs)
    y1, y2 = min(ys), max(ys)
    if x2 - x1 <= tol or y2 - y1 <= tol:
        return None
    corners = {(round(x1, 4), round(y1, 4)), (round(x2, 4), round(y1, 4)), (round(x2, 4), round(y2, 4)), (round(x1, 4), round(y2, 4))}
    got = {(round(px, 4), round(py, 4)) for px, py in fpts}
    if got != corners:
        return None
    for idx in range(4):
        ax, ay = fpts[idx]
        bx, by = fpts[(idx + 1) % 4]
        if abs(ax - bx) > tol and abs(ay - by) > tol:
            return None
    return (_rf(x1), _rf(y1), _rf(x2), _rf(y2))


def extract_pcb_board_outline(root: list) -> dict[str, Any]:
    """Extract board dimensions, outline type/points, thickness_mm, and copper layer count."""
    thickness_mm: float | None = None
    general_sub = find_sub(root, "general")
    if general_sub is not None:
        thick_sub = find_sub(general_sub, "thickness")
        if thick_sub and len(thick_sub) >= 2:
            ok_t, t_val = _is_finite_float(thick_sub[1])
            if ok_t and t_val > 0.0:
                thickness_mm = _rf(t_val)

    copper_layers: list[str] = []
    layers_sub = find_sub(root, "layers")
    if layers_sub is not None:
        for entry in layers_sub[1:]:
            if isinstance(entry, list) and len(entry) >= 2:
                lname = str(entry[1])
                if lname == "F.Cu" or lname == "B.Cu" or lname.startswith("In") and lname.endswith(".Cu"):
                    copper_layers.append(lname)

    rect_bounds: list[tuple[float, float, float, float]] = []
    closed_polys: list[list[tuple[float, float]]] = []
    open_lines: list[list[tuple[float, float]]] = []

    for item in root:
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag not in ("gr_rect", "gr_poly", "gr_circle", "gr_line", "gr_arc"):
            continue
        layer_sub = find_sub(item, "layer")
        if not layer_sub or len(layer_sub) < 2 or str(layer_sub[1]) != "Edge.Cuts":
            continue
        if tag == "gr_rect":
            p1 = parse_xy(find_sub(item, "start"))
            p2 = parse_xy(find_sub(item, "end"))
            if p1 and p2:
                rx1, rx2 = min(p1[0], p2[0]), max(p1[0], p2[0])
                ry1, ry2 = min(p1[1], p2[1]), max(p1[1], p2[1])
                rect_bounds.append((rx1, ry1, rx2, ry2))
                closed_polys.append([(rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)])
        elif tag == "gr_poly":
            poly = _extract_poly_pts(find_sub(item, "pts"), max_sagitta_mm=0.02)
            if len(poly) >= 3:
                closed_polys.append(poly)
        elif tag == "gr_circle":
            c_pt = parse_xy(find_sub(item, "center")) or parse_xy(find_sub(item, "start"))
            e_pt = parse_xy(find_sub(item, "end"))
            if c_pt and e_pt:
                r = math.hypot(e_pt[0] - c_pt[0], e_pt[1] - c_pt[1])
                if r > 1e-6:
                    steps = 64
                    closed_polys.append(
                        [
                            (
                                c_pt[0] + r * math.cos(2.0 * math.pi * k / steps),
                                c_pt[1] + r * math.sin(2.0 * math.pi * k / steps),
                            )
                            for k in range(steps)
                        ]
                    )
        elif tag == "gr_line":
            p1 = parse_xy(find_sub(item, "start"))
            p2 = parse_xy(find_sub(item, "end"))
            if p1 and p2:
                open_lines.append([p1, p2])
        elif tag == "gr_arc":
            s = parse_xy(find_sub(item, "start"))
            m = parse_xy(find_sub(item, "mid"))
            e = parse_xy(find_sub(item, "end"))
            if s and m and e:
                arc_pts = _sample_arc_points(s, m, e, max_sagitta_mm=0.02, min_steps=12, max_steps=256)
                if (
                    len(arc_pts) >= 3
                    and math.hypot(arc_pts[0][0] - arc_pts[-1][0], arc_pts[0][1] - arc_pts[-1][1])
                    <= _OUTLINE_CHAIN_TOL_MM
                ):
                    closed_polys.append(arc_pts[:-1])
                else:
                    open_lines.append(arc_pts)
            elif s and e:
                open_lines.append([s, e])

    if open_lines:
        closed_polys.extend(_chain_polylines(open_lines))

    info: dict[str, Any] = {
        "thickness_mm": thickness_mm,
        "copper_layers": copper_layers,
        "has_outline": bool(closed_polys),
    }
    if not closed_polys:
        return info

    all_pts = [pt for poly in closed_polys for pt in poly]
    min_x = _rf(min(p[0] for p in all_pts))
    min_y = _rf(min(p[1] for p in all_pts))
    max_x = _rf(max(p[0] for p in all_pts))
    max_y = _rf(max(p[1] for p in all_pts))

    info["origin_mm"] = [min_x, min_y]
    info["width_mm"] = _rf(max_x - min_x)
    info["height_mm"] = _rf(max_y - min_y)

    if len(rect_bounds) == 1 and len(closed_polys) == 1:
        info["outline"] = "rect"
        info["outline_points_mm"] = []
    elif len(closed_polys) == 1 and is_axis_aligned_rect(closed_polys[0]) is not None:
        info["outline"] = "rect"
        info["outline_points_mm"] = []
    else:
        info["outline"] = "poly"
        info["outline_points_mm"] = [[_rf(px), _rf(py)] for px, py in closed_polys[0]]
    return info


def extract_pcb_keepouts(root: list) -> list[dict[str, Any]]:
    """Extract `(zone (keepout ...))` blocks into canonical contract keepout dicts."""
    keepouts: list[dict[str, Any]] = []
    for item in root:
        if not isinstance(item, list) or not item or item[0] != "zone":
            continue
        ko_sub = find_sub(item, "keepout")
        if ko_sub is None:
            continue

        poly_sub = find_sub(item, "polygon")
        pts = _extract_poly_pts(find_sub(poly_sub, "pts") if poly_sub is not None else None, max_sagitta_mm=0.02)
        if len(pts) < 3:
            continue

        layers: list[str] = []
        layer_sub = find_sub(item, "layer")
        if layer_sub and len(layer_sub) >= 2:
            layers.append(str(layer_sub[1]))
        layers_sub = find_sub(item, "layers")
        if layers_sub:
            for tok in layers_sub[1:]:
                ltok = str(tok)
                if ltok not in layers:
                    layers.append(ltok)

        disallow: list[str] = []
        for key in _KEEPOUT_KEYS:
            rule_sub = find_sub(ko_sub, key)
            if rule_sub and len(rule_sub) >= 2 and str(rule_sub[1]).strip().lower() == "not_allowed":
                disallow.append(key)

        name_sub = find_sub(item, "name")
        kname = (
            str(name_sub[1]).strip()
            if name_sub and len(name_sub) >= 2 and str(name_sub[1]).strip()
            else f"KEEPOUT_{len(keepouts) + 1}"
        )

        rect = is_axis_aligned_rect(pts)
        entry: dict[str, Any] = {"name": kname}
        if rect is not None:
            entry["x1_mm"] = rect[0]
            entry["y1_mm"] = rect[1]
            entry["x2_mm"] = rect[2]
            entry["y2_mm"] = rect[3]
        else:
            entry["points_mm"] = [[_rf(px), _rf(py)] for px, py in pts]
        if layers:
            entry["layers"] = layers
        if disallow:
            entry["disallow"] = sorted(disallow)
        keepouts.append(entry)
    return keepouts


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
        raw_net_str = ""
        if net_sub and len(net_sub) >= 2:
            try:
                net_id = int(net_sub[1])
            except (TypeError, ValueError):
                net_id = 0
                raw_net_str = str(net_sub[1]).strip()
        net_name_sub = find_sub(item, "net_name")
        if net_name_sub and len(net_name_sub) >= 2:
            net_name = str(net_name_sub[1])
        elif raw_net_str:
            net_name = raw_net_str
        else:
            net_name = nets.get(net_id, "")

        layer_sub = find_sub(item, "layer")
        layer = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else ""
        if not layer:
            layers_sub = find_sub(item, "layers")
            if layers_sub and len(layers_sub) >= 2:
                layer = str(layers_sub[1])

        prio_sub = find_sub(item, "priority")
        priority = 0
        if prio_sub and len(prio_sub) >= 2:
            try:
                priority = int(prio_sub[1])
            except (TypeError, ValueError):
                priority = 0

        clearance_mm = 0.3
        cp_sub = find_sub(item, "connect_pads")
        clr_sub = find_sub(cp_sub, "clearance") if cp_sub is not None else None
        if clr_sub and len(clr_sub) >= 2:
            ok_c, c_val = _is_finite_float(clr_sub[1])
            if ok_c:
                clearance_mm = _rf(c_val)

        poly_sub = find_sub(item, "polygon")
        pts = _extract_poly_pts(find_sub(poly_sub, "pts") if poly_sub is not None else None, max_sagitta_mm=0.02)
        pours.append(
            (
                idx,
                {
                    "net_id": net_id,
                    "net": net_name,
                    "layer": layer,
                    "priority": priority,
                    "clearance_mm": clearance_mm,
                    "points_mm": [[_rf(px), _rf(py)] for px, py in pts],
                    "has_filled_polygon": find_sub(item, "filled_polygon") is not None,
                },
            )
        )
    return pours
