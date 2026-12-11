"""Geometry, Courtyard, Board Outline, and Coordinate Helpers for PCB placement."""

from __future__ import annotations

import math
from typing import Any

from _sexp import find_sub, parse_xy

_PAD_FALLBACK_MARGIN_MM = 0.25
_DEFAULT_EMPTY_HALF_EXTENT_MM = 1.5
_OUTLINE_CHAIN_TOL_MM = 1e-2


def local_to_board_xy(lx: float, ly: float, fx: float, fy: float, rot: float) -> tuple[float, float]:
    """Transform footprint-local coordinates to board coordinates using KiCad's Y-down CCW rotation."""
    rad = -math.radians(rot)
    ca, sa = math.cos(rad), math.sin(rad)
    return fx + lx * ca - ly * sa, fy + lx * sa + ly * ca


def _arc_geometry(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> tuple[float, float | None, float | None, float, float, float]:
    """Compute exact 3-point circumcircle arc geometry (length, cx, cy, r, a0, signed_sweep)."""
    x1, y1 = start
    xm, ym = mid
    x2, y2 = end
    mx, my = xm - x1, ym - y1
    bx, by = x2 - x1, y2 - y1

    d_sm = math.hypot(mx, my)
    d_me = math.hypot(x2 - xm, y2 - ym)
    chord = math.hypot(bx, by)

    if d_sm < 1e-9 or d_me < 1e-9:
        return chord, None, None, 0.0, 0.0, 0.0

    m2 = mx * mx + my * my
    b2 = bx * bx + by * by
    d = 2.0 * (mx * by - my * bx)

    if abs(d) <= 1e-9 * max(1.0, m2 + b2):
        if chord < 1e-9:
            cx, cy = 0.5 * (x1 + xm), 0.5 * (y1 + ym)
            r = 0.5 * d_sm
            a0 = math.atan2(y1 - cy, x1 - cx)
            return math.pi * d_sm, cx, cy, r, a0, 2.0 * math.pi
        return chord, None, None, 0.0, 0.0, 0.0

    ux = (by * m2 - my * b2) / d
    uy = (mx * b2 - bx * m2) / d
    r = math.hypot(ux, uy)
    cx, cy = x1 + ux, y1 + uy

    tau = 2.0 * math.pi
    a0 = math.atan2(-uy, -ux)
    am = math.atan2(my - uy, mx - ux)
    a1 = math.atan2(by - uy, bx - ux)
    d_mid = (am - a0) % tau
    d_end = (a1 - a0) % tau
    signed_sweep = d_end if d_mid < d_end else -(tau - d_end)
    return r * abs(signed_sweep), cx, cy, r, a0, signed_sweep


def _sample_arc_points(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
    steps: int | None = None,
    max_sagitta_mm: float = 0.01,
    min_steps: int = 12,
    max_steps: int = 256,
) -> list[tuple[float, float]]:
    _, cx, cy, r, a0, signed_sweep = _arc_geometry(start, mid, end)
    if cx is None or cy is None or r <= 0.0:
        return [start, mid, end]
    if steps is None:
        if r > max_sagitta_mm > 0.0:
            cos_half = max(-1.0, 1.0 - max_sagitta_mm / r)
            dtheta_max = 2.0 * math.acos(cos_half)
            if dtheta_max <= 0.0:
                steps = max_steps
            else:
                steps = min(max_steps, max(min_steps, int(math.ceil(abs(signed_sweep) / dtheta_max))))
        else:
            steps = min_steps
    return [
        (cx + r * math.cos(a0 + signed_sweep * (i / steps)), cy + r * math.sin(a0 + signed_sweep * (i / steps)))
        for i in range(steps + 1)
    ]


def _segment_intersects_box_liang_barsky(
    p1: tuple[float, float],
    p2: tuple[float, float],
    x_lo: float,
    y_lo: float,
    x_hi: float,
    y_hi: float,
) -> bool:
    x_lo, x_hi = min(x_lo, x_hi), max(x_lo, x_hi)
    y_lo, y_hi = min(y_lo, y_hi), max(y_lo, y_hi)

    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    t0 = 0.0
    t1 = 1.0
    eps_par = 1e-12
    eps_t = 1e-9

    for p, q in (
        (-dx, p1[0] - x_lo),
        (dx, x_hi - p1[0]),
        (-dy, p1[1] - y_lo),
        (dy, y_hi - p1[1]),
    ):
        if abs(p) <= eps_par:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1 + eps_t:
                    return False
                t0 = max(t0, r)
            else:
                if r < t0 - eps_t:
                    return False
                t1 = min(t1, r)

    return t0 <= t1 + eps_t


def _is_finite_float(val: Any) -> tuple[bool, float]:
    if isinstance(val, bool):
        return False, 0.0
    try:
        f = float(val)
    except (TypeError, ValueError):
        return False, 0.0
    if not math.isfinite(f):
        return False, 0.0
    return True, f


def _parse_at_pose(at_sub: list | None) -> tuple[float, float, float] | None:
    """Parse `(at x y)`, `(at x y rot)`, `(at x y unlocked)`, `(at x y rot unlocked)`."""
    if not isinstance(at_sub, list) or len(at_sub) < 3:
        return None
    ok_x, fx = _is_finite_float(at_sub[1])
    ok_y, fy = _is_finite_float(at_sub[2])
    if not (ok_x and ok_y):
        return None
    frot = 0.0
    if len(at_sub) >= 4:
        ok_r, r_val = _is_finite_float(at_sub[3])
        if ok_r:
            frot = r_val
    return fx, fy, frot


def _is_footprint_locked_native(fp_item: list) -> bool:
    for elem in fp_item[1:]:
        if not isinstance(elem, list):
            if str(elem).lower() == "locked":
                return True
        elif elem and elem[0] == "locked":
            if len(elem) == 1:
                return True
            if str(elem[1]).lower() not in ("no", "false", "0"):
                return True
    return False


def _extract_poly_pts(pts_node: list | None, max_sagitta_mm: float = 0.02) -> list[tuple[float, float]]:
    if not isinstance(pts_node, list):
        return []
    pts: list[tuple[float, float]] = []
    for pt_item in pts_node[1:]:
        if not isinstance(pt_item, list) or not pt_item:
            continue
        pt_tag = pt_item[0]
        if pt_tag == "xy":
            xy = parse_xy(pt_item)
            if xy:
                pts.append(xy)
        elif pt_tag == "arc":
            s = parse_xy(find_sub(pt_item, "start"))
            m = parse_xy(find_sub(pt_item, "mid"))
            e = parse_xy(find_sub(pt_item, "end"))
            if s and m and e:
                arc_pts = _sample_arc_points(s, m, e, max_sagitta_mm=max_sagitta_mm, min_steps=12, max_steps=256)
                if pts and math.hypot(pts[-1][0] - arc_pts[0][0], pts[-1][1] - arc_pts[0][1]) <= 1e-6:
                    pts.extend(arc_pts[1:])
                else:
                    pts.extend(arc_pts)
            elif s and e:
                pts.extend([s, e])
    return pts


def _extract_courtyard_primitives(fp_item: list) -> dict[str, dict[str, list]]:
    sides: dict[str, dict[str, list]] = {
        "F.Cu": {"pts": [], "circles": []},
        "B.Cu": {"pts": [], "circles": []},
    }
    for child in fp_item[1:]:
        if not isinstance(child, list) or not child:
            continue
        ctag = child[0]
        if ctag not in ("fp_rect", "fp_line", "fp_poly", "fp_arc", "fp_circle"):
            continue
        clayer_sub = find_sub(child, "layer")
        if not clayer_sub or len(clayer_sub) < 2:
            continue
        clayer = str(clayer_sub[1])
        if clayer == "F.CrtYd":
            side = "F.Cu"
        elif clayer == "B.CrtYd":
            side = "B.Cu"
        else:
            continue

        if ctag == "fp_rect":
            p1 = parse_xy(find_sub(child, "start"))
            p2 = parse_xy(find_sub(child, "end"))
            if p1 and p2:
                sides[side]["pts"].extend(
                    [(p1[0], p1[1]), (p2[0], p1[1]), (p2[0], p2[1]), (p1[0], p2[1])]
                )
        elif ctag == "fp_line":
            p1 = parse_xy(find_sub(child, "start"))
            p2 = parse_xy(find_sub(child, "end"))
            if p1 and p2:
                sides[side]["pts"].extend([p1, p2])
        elif ctag == "fp_poly":
            poly_pts = _extract_poly_pts(find_sub(child, "pts"), max_sagitta_mm=0.01)
            if poly_pts:
                sides[side]["pts"].extend(poly_pts)
        elif ctag == "fp_arc":
            s = parse_xy(find_sub(child, "start"))
            m = parse_xy(find_sub(child, "mid"))
            e = parse_xy(find_sub(child, "end"))
            if s and m and e:
                sides[side]["pts"].extend(
                    _sample_arc_points(s, m, e, max_sagitta_mm=0.01, min_steps=12, max_steps=128)
                )
            elif s and e:
                sides[side]["pts"].extend([s, e])
        elif ctag == "fp_circle":
            c_pt = parse_xy(find_sub(child, "center")) or parse_xy(find_sub(child, "start"))
            e_pt = parse_xy(find_sub(child, "end"))
            if c_pt and e_pt:
                r = math.hypot(e_pt[0] - c_pt[0], e_pt[1] - c_pt[1])
                sides[side]["circles"].append((c_pt[0], c_pt[1], r))
    return sides


def _rotate_geom_aabb(
    pts: list[tuple[float, float]],
    circles: list[tuple[float, float, float]],
    rot: float,
) -> tuple[float, float, float, float]:
    rad = -math.radians(rot)
    ca, sa = math.cos(rad), math.sin(rad)
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")
    for lx, ly in pts:
        wx = lx * ca - ly * sa
        wy = lx * sa + ly * ca
        if wx < min_x:
            min_x = wx
        if wx > max_x:
            max_x = wx
        if wy < min_y:
            min_y = wy
        if wy > max_y:
            max_y = wy
    for cx, cy, r in circles:
        wcx = cx * ca - cy * sa
        wcy = cx * sa + cy * ca
        if wcx - r < min_x:
            min_x = wcx - r
        if wcx + r > max_x:
            max_x = wcx + r
        if wcy - r < min_y:
            min_y = wcy - r
        if wcy + r > max_y:
            max_y = wcy + r
    if min_x == float("inf"):
        return (
            -_DEFAULT_EMPTY_HALF_EXTENT_MM,
            -_DEFAULT_EMPTY_HALF_EXTENT_MM,
            _DEFAULT_EMPTY_HALF_EXTENT_MM,
            _DEFAULT_EMPTY_HALF_EXTENT_MM,
        )
    return min_x, min_y, max_x, max_y


def _norm_rot_key(rot: float) -> float:
    k = round(float(rot) % 360.0, 6)
    return 0.0 if k >= 360.0 else k


def _chain_polylines(
    polylines: list[list[tuple[float, float]]],
    tol: float = _OUTLINE_CHAIN_TOL_MM,
) -> list[list[tuple[float, float]]]:
    remaining = [list(p) for p in polylines if len(p) >= 2]
    closed: list[list[tuple[float, float]]] = []

    while remaining:
        chain = remaining.pop(0)
        while True:
            if len(chain) >= 3 and math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= tol:
                break
            best_idx = -1
            best_mode = ""
            best_dist = tol
            head = chain[0]
            tail = chain[-1]
            for idx, seg in enumerate(remaining):
                s0, s1 = seg[0], seg[-1]
                d_ts = math.hypot(tail[0] - s0[0], tail[1] - s0[1])
                if d_ts <= best_dist:
                    best_dist, best_idx, best_mode = d_ts, idx, "tail_start"
                d_te = math.hypot(tail[0] - s1[0], tail[1] - s1[1])
                if d_te <= best_dist:
                    best_dist, best_idx, best_mode = d_te, idx, "tail_end"
                d_he = math.hypot(head[0] - s1[0], head[1] - s1[1])
                if d_he <= best_dist:
                    best_dist, best_idx, best_mode = d_he, idx, "head_end"
                d_hs = math.hypot(head[0] - s0[0], head[1] - s0[1])
                if d_hs <= best_dist:
                    best_dist, best_idx, best_mode = d_hs, idx, "head_start"
            if best_idx < 0:
                break
            seg = remaining.pop(best_idx)
            if best_mode == "tail_start":
                chain.extend(seg[1:])
            elif best_mode == "tail_end":
                chain.extend(reversed(seg[:-1]))
            elif best_mode == "head_end":
                chain = seg[:-1] + chain
            elif best_mode == "head_start":
                chain = list(reversed(seg[1:])) + chain

        if len(chain) >= 3 and math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= tol:
            if math.hypot(chain[0][0] - chain[-1][0], chain[0][1] - chain[-1][1]) <= tol:
                chain = chain[:-1]
            cleaned: list[tuple[float, float]] = []
            for pt in chain:
                if not cleaned or math.hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > 1e-9:
                    cleaned.append(pt)
            if len(cleaned) >= 3:
                closed.append(cleaned)
    return closed


def _dist_point_to_segment(
    pt: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    px, py = pt
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 <= 1e-18:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def _min_dist_to_outlines(pt: tuple[float, float], polygons: list[list[tuple[float, float]]]) -> float:
    best = float("inf")
    for poly in polygons:
        m = len(poly)
        if m < 2:
            continue
        for k in range(m):
            d = _dist_point_to_segment(pt, poly[k], poly[(k + 1) % m])
            if d < best:
                best = d
    return 0.0 if best == float("inf") else best


def point_in_outlines(
    pt: tuple[float, float],
    polygons: list[list[tuple[float, float]]],
    eps: float = 1e-6,
) -> bool:
    """Return True if `pt` is inside or on the boundary of the closed `polygons` (even-odd rule)."""
    if not polygons:
        return True
    for poly in polygons:
        m = len(poly)
        if m < 3:
            continue
        for k in range(m):
            if _dist_point_to_segment(pt, poly[k], poly[(k + 1) % m]) <= eps:
                return True

    px, py = pt
    inside = False
    for poly in polygons:
        m = len(poly)
        if m < 3:
            continue
        for k in range(m):
            x1, y1 = poly[k]
            x2, y2 = poly[(k + 1) % m]
            if (y1 > py) != (y2 > py):
                x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
                if px < x_int:
                    inside = not inside
    return inside


def bbox_inside_outlines(
    bbox: tuple[float, float, float, float],
    polygons: list[list[tuple[float, float]]],
) -> bool:
    """Return True if an axis-aligned bbox is completely contained within `polygons`."""
    if not polygons:
        return True
    ax1, ay1, ax2, ay2 = bbox
    cx, cy = 0.5 * (ax1 + ax2), 0.5 * (ay1 + ay2)
    for pt in ((cx, cy), (ax1, ay1), (ax2, ay1), (ax2, ay2), (ax1, ay2)):
        if not point_in_outlines(pt, polygons):
            return False

    eps = 1e-5
    dx_box = ax2 - ax1
    dy_box = ay2 - ay1
    if dx_box > 2e-4 and dy_box > 2e-4:
        ix1, iy1, ix2, iy2 = ax1 + eps, ay1 + eps, ax2 - eps, ay2 - eps
        for poly in polygons:
            m = len(poly)
            if m < 3:
                continue
            for k in range(m):
                if _segment_intersects_box_liang_barsky(poly[k], poly[(k + 1) % m], ix1, iy1, ix2, iy2):
                    return False
    elif dx_box > 2e-4 or dy_box > 2e-4:
        if dx_box > 2e-4:
            seg_a = (ax1 + eps, cy)
            seg_b = (ax2 - eps, cy)
        else:
            seg_a = (cx, ay1 + eps)
            seg_b = (cx, ay2 - eps)
        sdx = seg_b[0] - seg_a[0]
        sdy = seg_b[1] - seg_a[1]
        t_splits = [0.0, 1.0]
        for poly in polygons:
            m = len(poly)
            if m < 3:
                continue
            for k in range(m):
                e1 = poly[k]
                e2 = poly[(k + 1) % m]
                edx = e2[0] - e1[0]
                edy = e2[1] - e1[1]
                denom = sdx * edy - sdy * edx
                if abs(denom) > 1e-12:
                    rx = e1[0] - seg_a[0]
                    ry = e1[1] - seg_a[1]
                    t = (rx * edy - ry * edx) / denom
                    u = (rx * sdy - ry * sdx) / denom
                    if 1e-9 < t < 1.0 - 1e-9 and 1e-9 < u < 1.0 - 1e-9:
                        return False
                    if -1e-9 <= t <= 1.0 + 1e-9 and -1e-9 <= u <= 1.0 + 1e-9:
                        t_splits.append(max(0.0, min(1.0, t)))
        t_splits.sort()
        for idx in range(len(t_splits) - 1):
            ta, tb = t_splits[idx], t_splits[idx + 1]
            if tb - ta > 1e-6:
                tm = 0.5 * (ta + tb)
                if not point_in_outlines((seg_a[0] + tm * sdx, seg_a[1] + tm * sdy), polygons):
                    return False
    return True


def _find_interior_anchor(
    polygons: list[list[tuple[float, float]]],
    board: tuple[float, float, float, float],
) -> tuple[float, float]:
    bx1, by1, bx2, by2 = board
    cx, cy = 0.5 * (bx1 + bx2), 0.5 * (by1 + by2)
    if not polygons:
        return cx, cy
    if point_in_outlines((cx, cy), polygons, eps=0.0) and _min_dist_to_outlines((cx, cy), polygons) > 1e-3:
        return cx, cy

    best_span = -1.0
    best_pt = (cx, cy)
    num_lines = 25
    bh = by2 - by1
    if bh > 1e-9:
        for step in range(num_lines):
            py = by1 + bh * ((step + 0.5) / num_lines)
            xs: list[float] = []
            for poly in polygons:
                m = len(poly)
                for k in range(m):
                    x1, y1 = poly[k]
                    x2, y2 = poly[(k + 1) % m]
                    if (y1 > py) != (y2 > py):
                        xs.append(x1 + (py - y1) * (x2 - x1) / (y2 - y1))
            xs.sort()
            for idx in range(0, len(xs) - 1, 2):
                span = xs[idx + 1] - xs[idx]
                if span > best_span:
                    best_span = span
                    best_pt = (0.5 * (xs[idx] + xs[idx + 1]), py)
    if best_span > 0.0:
        return best_pt

    bw = bx2 - bx1
    if bw > 1e-9:
        for step in range(num_lines):
            px = bx1 + bw * ((step + 0.5) / num_lines)
            ys: list[float] = []
            for poly in polygons:
                m = len(poly)
                for k in range(m):
                    x1, y1 = poly[k]
                    x2, y2 = poly[(k + 1) % m]
                    if (x1 > px) != (x2 > px):
                        ys.append(y1 + (px - x1) * (y2 - y1) / (x2 - x1))
            ys.sort()
            for idx in range(0, len(ys) - 1, 2):
                span = ys[idx + 1] - ys[idx]
                if span > best_span:
                    best_span = span
                    best_pt = (px, 0.5 * (ys[idx] + ys[idx + 1]))
    return best_pt


def pad_world_xy(c: dict, lx: float, ly: float, x: float, y: float, rot: float) -> tuple[float, float]:
    return local_to_board_xy(lx, ly, x, y, rot)


def comp_side_bboxes(
    c: dict,
    x: float,
    y: float,
    rot: float,
) -> dict[str, tuple[float, float, float, float]]:
    """Return world-space Courtyard AABBs per occupied copper layer (`F.Cu` and/or `B.Cu`)."""
    rel_cache = c.get("rel_side_bboxes_by_rot")
    side_geoms = c.get("side_geoms")
    if rel_cache is not None and side_geoms is not None:
        r_key = _norm_rot_key(rot)
        rel_sides = rel_cache.get(r_key)
        if rel_sides is None:
            rel_sides = {
                s: _rotate_geom_aabb(g["pts"], g["circles"], r_key)
                for s, g in side_geoms.items()
            }
            rel_cache[r_key] = rel_sides
        return {
            s: (x + dx1, y + dy1, x + dx2, y + dy2)
            for s, (dx1, dy1, dx2, dy2) in rel_sides.items()
        }

    layer = c.get("layer", "F.Cu")
    cx_off = c.get("cx_off", 0.0)
    cy_off = c.get("cy_off", 0.0)
    hw = c.get("half_w", _DEFAULT_EMPTY_HALF_EXTENT_MM)
    hh = c.get("half_h", _DEFAULT_EMPTY_HALF_EXTENT_MM)
    pts = [
        (cx_off - hw, cy_off - hh),
        (cx_off + hw, cy_off - hh),
        (cx_off + hw, cy_off + hh),
        (cx_off - hw, cy_off + hh),
    ]
    dx1, dy1, dx2, dy2 = _rotate_geom_aabb(pts, [], rot)
    return {layer: (x + dx1, y + dy1, x + dx2, y + dy2)}


def _union_side_bboxes(
    side_bboxes: dict[str, tuple[float, float, float, float]],
) -> tuple[float, float, float, float]:
    if not side_bboxes:
        return (
            -_DEFAULT_EMPTY_HALF_EXTENT_MM,
            -_DEFAULT_EMPTY_HALF_EXTENT_MM,
            _DEFAULT_EMPTY_HALF_EXTENT_MM,
            _DEFAULT_EMPTY_HALF_EXTENT_MM,
        )
    vals = list(side_bboxes.values())
    if len(vals) == 1:
        return vals[0]
    return (
        min(b[0] for b in vals),
        min(b[1] for b in vals),
        max(b[2] for b in vals),
        max(b[3] for b in vals),
    )


def comp_bbox(c: dict, x: float, y: float, rot: float) -> tuple[float, float, float, float]:
    return _union_side_bboxes(comp_side_bboxes(c, x, y, rot))


def _comp_geom(
    c: dict,
    x: float,
    y: float,
    rot: float,
) -> tuple[dict[str, tuple[float, float, float, float]], tuple[float, float, float, float]]:
    sb = comp_side_bboxes(c, x, y, rot)
    return sb, _union_side_bboxes(sb)


def _effective_edge_margin(board: tuple[float, float, float, float]) -> float:
    """Return DFM board-edge inset (mm) keeping movable SMT pads clear of Edge.Cuts (>= 0.50 mm)."""
    bx1, by1, bx2, by2 = board
    board_span = min(max(0.0, bx2 - bx1), max(0.0, by2 - by1))
    return min(0.55, 0.05 * board_span)


def _comp_outline(
    c: dict,
    bbox: tuple[float, float, float, float],
    board: tuple[float, float, float, float],
    outline_polygons: list[list[tuple[float, float]]],
) -> tuple[int, float]:
    if c["locked"]:
        return 0, 0.0
    ax1, ay1, ax2, ay2 = bbox
    bx1, by1, bx2, by2 = board
    em = _effective_edge_margin(board)
    if (ax2 - ax1) + 2.0 * em >= (bx2 - bx1) or (ay2 - ay1) + 2.0 * em >= (by2 - by1):
        em = 0.0
    chk_box = (ax1 - em, ay1 - em, ax2 + em, ay2 + em)
    if outline_polygons:
        if bbox_inside_outlines(chk_box, outline_polygons):
            return 0, 0.0
        cx, cy = 0.5 * (ax1 + ax2), 0.5 * (ay1 + ay2)
        pen = 0.0
        for pt in ((cx, cy), (chk_box[0], chk_box[1]), (chk_box[2], chk_box[1]), (chk_box[2], chk_box[3]), (chk_box[0], chk_box[3])):
            if not point_in_outlines(pt, outline_polygons):
                pen += _min_dist_to_outlines(pt, outline_polygons)
        if pen <= 1e-9:
            max_vert_pen = 0.0
            for poly in outline_polygons:
                for vx, vy in poly:
                    if chk_box[0] < vx < chk_box[2] and chk_box[1] < vy < chk_box[3]:
                        d_in = min(vx - chk_box[0], chk_box[2] - vx, vy - chk_box[1], chk_box[3] - vy)
                        if d_in > max_vert_pen:
                            max_vert_pen = d_in
            pen = max_vert_pen if max_vert_pen > 1e-6 else max(1e-3, 0.5 * min(ax2 - ax1, ay2 - ay1))
        return 1, pen

    dx_out = max(0.0, (bx1 + em) - ax1) + max(0.0, ax2 - (bx2 - em))
    dy_out = max(0.0, (by1 + em) - ay1) + max(0.0, ay2 - (by2 - em))
    if dx_out > 1e-6 or dy_out > 1e-6:
        return 1, dx_out + dy_out
    return 0, 0.0


def clamp_to_board(
    c: dict,
    x: float,
    y: float,
    rot: float,
    board: tuple[float, float, float, float],
    outline_polygons: list[list[tuple[float, float]]] | None = None,
    outline_anchor: tuple[float, float] | None = None,
) -> tuple[float, float]:
    bx1, by1, bx2, by2 = board
    x1, y1, x2, y2 = comp_bbox(c, x, y, rot)
    board_w = max(0.0, bx2 - bx1)
    board_h = max(0.0, by2 - by1)
    board_span = min(board_w, board_h)
    eff_margin = _effective_edge_margin(board) if outline_polygons else min(1.5, 0.25 * board_span)

    comp_w = x2 - x1
    comp_h = y2 - y1
    avail_w = max(0.0, board_w - 2.0 * eff_margin)
    avail_h = max(0.0, board_h - 2.0 * eff_margin)

    if comp_w > avail_w:
        x += 0.5 * (bx1 + bx2) - 0.5 * (x1 + x2)
    elif x1 < bx1 + eff_margin:
        x += (bx1 + eff_margin) - x1
    elif x2 > bx2 - eff_margin:
        x -= x2 - (bx2 - eff_margin)

    if comp_h > avail_h:
        y += 0.5 * (by1 + by2) - 0.5 * (y1 + y2)
    elif y1 < by1 + eff_margin:
        y += (by1 + eff_margin) - y1
    elif y2 > by2 - eff_margin:
        y -= y2 - (by2 - eff_margin)

    if outline_polygons:
        def _inside_with_margin(tx: float, ty: float) -> bool:
            bx_a, by_a, bx_b, by_b = comp_bbox(c, tx, ty, rot)
            em = eff_margin if ((bx_b - bx_a) + 2.0 * eff_margin < board_w and (by_b - by_a) + 2.0 * eff_margin < board_h) else 0.0
            return bbox_inside_outlines((bx_a - em, by_a - em, bx_b + em, by_b + em), outline_polygons)

        if not _inside_with_margin(x, y):
            ax, ay = outline_anchor if outline_anchor is not None else (0.5 * (bx1 + bx2), 0.5 * (by1 + by2))
            if _inside_with_margin(ax, ay):
                lo, hi = 0.0, 1.0
                for _ in range(16):
                    mid = 0.5 * (lo + hi)
                    tx = x + mid * (ax - x)
                    ty = y + mid * (ay - y)
                    if _inside_with_margin(tx, ty):
                        hi = mid
                    else:
                        lo = mid
                return x + hi * (ax - x), y + hi * (ay - y)

            best_pen = float("inf")
            best_xy = (x, y)
            for step in range(17):
                t = step / 16.0
                tx = x + t * (ax - x)
                ty = y + t * (ay - y)
                hit, pen = _comp_outline(c, comp_bbox(c, tx, ty, rot), board, outline_polygons)
                if hit == 0:
                    return tx, ty
                if pen < best_pen:
                    best_pen = pen
                    best_xy = (tx, ty)
            return best_xy

    return x, y


def segments_intersect(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float], p4: tuple[float, float]) -> bool:
    if max(p1[0], p2[0]) <= min(p3[0], p4[0]) or max(p3[0], p4[0]) <= min(p1[0], p2[0]):
        return False
    if max(p1[1], p2[1]) <= min(p3[1], p4[1]) or max(p3[1], p4[1]) <= min(p1[1], p2[1]):
        return False

    def ccw(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (c[1] - a[1]) * (b[0] - a[0]) - (b[1] - a[1]) * (c[0] - a[0])

    d1 = ccw(p1, p2, p3)
    d2 = ccw(p1, p2, p4)
    d3 = ccw(p3, p4, p1)
    d4 = ccw(p3, p4, p2)
    return (d1 * d2 < -1e-6) and (d3 * d4 < -1e-6)


def bbox_edge_gap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
) -> float:
    """Return Euclidean edge-to-edge gap (0.0 if touching or overlapping) between two AABBs."""
    dx = max(0.0, a[0] - b[2], b[0] - a[2])
    dy = max(0.0, a[1] - b[3], b[1] - a[3])
    return math.hypot(dx, dy)


def bbox_intersects_polygon(
    bbox: tuple[float, float, float, float],
    poly: list[tuple[float, float]],
    poly_bbox: tuple[float, float, float, float] | None = None,
    eps: float = 1e-5,
) -> bool:
    """Return True if an axis-aligned `bbox` has interior intersection with closed `poly`."""
    m = len(poly)
    if m < 3:
        return False
    ax1, ay1, ax2, ay2 = bbox
    if poly_bbox is not None:
        if (
            ax2 <= poly_bbox[0] + eps
            or ax1 >= poly_bbox[2] - eps
            or ay2 <= poly_bbox[1] + eps
            or ay1 >= poly_bbox[3] - eps
        ):
            return False

    dx = ax2 - ax1
    dy = ay2 - ay1
    cx, cy = 0.5 * (ax1 + ax2), 0.5 * (ay1 + ay2)
    if dx > 2.0 * eps and dy > 2.0 * eps:
        ix1, iy1, ix2, iy2 = ax1 + eps, ay1 + eps, ax2 - eps, ay2 - eps
        for pt in ((cx, cy), (ix1, iy1), (ix2, iy1), (ix2, iy2), (ix1, iy2)):
            if point_in_outlines(pt, [poly], eps=0.0):
                return True
        for vx, vy in poly:
            if ix1 < vx < ix2 and iy1 < vy < iy2:
                return True
        for k in range(m):
            if _segment_intersects_box_liang_barsky(poly[k], poly[(k + 1) % m], ix1, iy1, ix2, iy2):
                return True
        return False

    if point_in_outlines((cx, cy), [poly], eps=0.0):
        return True
    for k in range(m):
        if _segment_intersects_box_liang_barsky(poly[k], poly[(k + 1) % m], ax1, ay1, ax2, ay2):
            return True
    return False


def _comp_keepout(
    c: dict,
    side_bboxes: dict[str, tuple[float, float, float, float]],
    keepout_zones: list[dict],
) -> tuple[int, float]:
    """Count placement keepout zone intrusions and smooth penetration for a single component."""
    if not keepout_zones or c["locked"] or c["ref"].upper().startswith("JMP"):
        return 0, 0.0
    hits = 0
    pen = 0.0
    for kz in keepout_zones:
        kz_sides = kz["sides"]
        if not kz_sides:
            continue
        poly = kz["polygon"]
        poly_bb = kz["bbox"]
        best_side_pen = 0.0
        zone_hit = False
        for side, bb in side_bboxes.items():
            if side not in kz_sides:
                continue
            if bbox_intersects_polygon(bb, poly, poly_bb):
                zone_hit = True
                ox = max(0.0, min(bb[2], poly_bb[2]) - max(bb[0], poly_bb[0]))
                oy = max(0.0, min(bb[3], poly_bb[3]) - max(bb[1], poly_bb[1]))
                side_pen = max(1e-3, min(ox, oy) + 0.1 * ox * oy)
                if side_pen > best_side_pen:
                    best_side_pen = side_pen
        if zone_hit:
            hits += 1
            pen += best_side_pen
    return hits, pen


def snap_to_grid(val: float, grid_mm: float | None) -> float:
    """Snap `val` to nearest multiple of `grid_mm` when `grid_mm > 0`."""
    if grid_mm is None or grid_mm <= 0.0:
        return float(val)
    snapped = round(round(float(val) / grid_mm) * grid_mm, 6)
    return 0.0 if snapped == 0.0 else snapped
