"""Board-local coordinate bounds, mounting hole clearance, and keepout geometry validation (stdlib only)."""

from __future__ import annotations

import math
import re
from typing import Any, Callable

from .netclasses import (
    DIFF_PAIR_NETCLASSES as _DIFF_CLASSES,
    HS_RETURN_VIA_NETCLASSES as _HS_DIFF_CLASSES,
)
_EDGE_PART_REF_RE = re.compile(r"^(?:J|CN|CON|P|USB|HDMI|ANT|RF|H|MH)\d*", re.IGNORECASE)
_EDGE_PART_FP_TOKENS = ("RF_MODULE", "ANTENNA", "CONNECTOR", "USB", "HDMI", "RJ45", "MOUNTINGHOLE", "PINHEADER")


def _point_to_seg_dist_2d(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-18:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _point_in_poly_2d(px: float, py: float, poly: list[list[float]]) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    for i in range(n):
        ax, ay = float(poly[i][0]), float(poly[i][1])
        bx, by = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        if _point_to_seg_dist_2d(px, py, ax, ay, bx, by) <= 1e-6:
            return True
        if ((ay > py) != (by > py)) and (px < (bx - ax) * (py - ay) / ((by - ay) or 1e-18) + ax):
            inside = not inside
    return inside


def _min_dist_to_poly_edges_2d(px: float, py: float, poly: list[list[float]]) -> float:
    n = len(poly)
    if n < 2:
        return 0.0
    return min(
        _point_to_seg_dist_2d(
            px, py, float(poly[i][0]), float(poly[i][1]), float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        )
        for i in range(n)
    )


def _segs_intersect_2d(
    ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float
) -> bool:
    def _orient(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    if max(ax, bx) < min(cx, dx) - 1e-9 or max(cx, dx) < min(ax, bx) - 1e-9:
        return False
    if max(ay, by) < min(cy, dy) - 1e-9 or max(cy, dy) < min(ay, by) - 1e-9:
        return False
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    return (o1 * o2 <= 0.0) and (o3 * o4 <= 0.0)


def _seg_intersects_poly_2d(ax: float, ay: float, bx: float, by: float, poly: list[list[float]]) -> bool:
    if len(poly) < 3:
        return False
    if _point_in_poly_2d(ax, ay, poly) or _point_in_poly_2d(bx, by, poly):
        return True
    n = len(poly)
    for i in range(n):
        cx, cy = float(poly[i][0]), float(poly[i][1])
        dx, dy = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        if _segs_intersect_2d(ax, ay, bx, by, cx, cy, dx, dy):
            return True
    return False


def _make_board_bounds_checker(board: dict[str, Any]) -> tuple[Callable[[float, float, float], bool], dict[str, Any]]:
    origin = board.get("origin_mm") or [0.0, 0.0]
    ox, oy = float(origin[0]), float(origin[1])
    bw, bh = float(board.get("width_mm") or 0.0), float(board.get("height_mm") or 0.0)
    is_poly = board.get("outline") == "poly" and len(board.get("outline_points_mm") or ()) >= 3
    poly_pts = board.get("outline_points_mm") or []

    def _pt_in_board(px: float, py: float, tol: float = 0.05) -> bool:
        if is_poly:
            return _point_in_poly_2d(px, py, poly_pts) or _min_dist_to_poly_edges_2d(px, py, poly_pts) <= tol
        return (ox - tol) <= px <= (ox + bw + tol) and (oy - tol) <= py <= (oy + bh + tol)

    meta = {"ox": ox, "oy": oy, "bw": bw, "bh": bh, "is_poly": is_poly, "poly_pts": poly_pts}
    return _pt_in_board, meta


def check_route_bounds(contract: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    """Validate manual route polyline vertices and vias lie inside board bounds (VAL-COORD-001)."""
    board = contract.get("board") or {}
    pt_in_board, meta = _make_board_bounds_checker(board)
    ox, oy, bw, bh = meta["ox"], meta["oy"], meta["bw"], meta["bh"]
    for r_idx, route in enumerate(contract.get("routes") or ()):
        rnet = str(route.get("net") or f"routes[{r_idx}]")
        for p_idx, pt in enumerate(route.get("points_mm") or ()):
            px, py = float(pt[0]), float(pt[1])
            if not pt_in_board(px, py, 0.05):
                errors.append(
                    {
                        "rule_id": "VAL-COORD-001",
                        "severity": "error",
                        "net": rnet,
                        "target": f"{rnet}.points_mm[{p_idx}]",
                        "message": (
                            f"Route '{rnet}' point [{px}, {py}] falls outside board bounds "
                            f"[{ox}..{ox + bw}, {oy}..{oy + bh}] (check board-local coordinates before center_on_sheet)"
                        ),
                    }
                )
        for v_idx, via in enumerate(route.get("vias") or ()):
            vx, vy = float(via["x_mm"]), float(via["y_mm"])
            if not pt_in_board(vx, vy, 0.05):
                errors.append(
                    {
                        "rule_id": "VAL-COORD-001",
                        "severity": "error",
                        "net": rnet,
                        "target": f"{rnet}.vias[{v_idx}]",
                        "message": f"Route '{rnet}' via [{vx}, {vy}] falls outside board bounds",
                    }
                )


def check_mounting_hole_clearance(contract: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    """Validate mounting hole outer pad clearance to board edge >= 0.30 mm (VAL-MECH-001)."""
    board = contract.get("board") or {}
    _, meta = _make_board_bounds_checker(board)
    ox, oy, bw, bh = meta["ox"], meta["oy"], meta["bw"], meta["bh"]
    is_poly, poly_pts = meta["is_poly"], meta["poly_pts"]
    for hole in contract.get("mounting_holes") or ():
        href = str(hole.get("ref") or "H")
        hx, hy = float(hole["x_mm"]), float(hole["y_mm"])
        r_out = 0.5 * float(hole.get("pad_mm") or hole["drill_mm"])
        edge_clr = 0.30
        if is_poly:
            inside = _point_in_poly_2d(hx, hy, poly_pts)
            edge_dist = _min_dist_to_poly_edges_2d(hx, hy, poly_pts) if inside else -1.0
        else:
            edge_dist = min(hx - ox, (ox + bw) - hx, hy - oy, (oy + bh) - hy)
            inside = edge_dist >= 0.0
        if (not inside) or edge_dist < r_out + edge_clr - 1e-6:
            errors.append(
                {
                    "rule_id": "VAL-MECH-001",
                    "severity": "error",
                    "ref": href,
                    "target": href,
                    "message": (
                        f"Mounting hole '{href}' edge clearance {round(edge_dist, 3)} mm < required "
                        f"{round(r_out + edge_clr, 3)} mm (outer radius {round(r_out, 3)} + 0.30 mm)"
                    ),
                }
            )


def _keepout_poly_points(ko: dict[str, Any]) -> list[list[float]]:
    pts = ko.get("points_mm")
    if isinstance(pts, list) and len(pts) >= 3:
        return [[float(p[0]), float(p[1])] for p in pts]
    if all(k in ko for k in ("x1_mm", "y1_mm", "x2_mm", "y2_mm")):
        x1, y1 = float(ko["x1_mm"]), float(ko["y1_mm"])
        x2, y2 = float(ko["x2_mm"]), float(ko["y2_mm"])
        return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]
    return []


def check_keepout_overlaps(contract: dict[str, Any], raw_warnings: list[dict[str, Any]]) -> None:
    """Warn if explicitly placed components, mounting holes, or manual routes overlap keepout zones (VAL-KO-001)."""
    keepouts = contract.get("keepouts") or []
    if not keepouts:
        return
    for k_idx, ko in enumerate(keepouts):
        ko_name = str(ko.get("name") or f"keepout_{k_idx + 1}")
        poly = _keepout_poly_points(ko)
        if len(poly) < 3:
            continue
        ko_layers = set(ko.get("layers") or ["F.Cu", "B.Cu"])

        for comp in contract.get("components") or ():
            if comp.get("dnp"):
                continue
            cx, cy = comp.get("x_mm"), comp.get("y_mm")
            if cx is None or cy is None:
                continue
            clayer = str(comp.get("layer") or "F.Cu")
            if ko_layers and clayer not in ko_layers:
                continue
            if _point_in_poly_2d(float(cx), float(cy), poly):
                ref = str(comp.get("ref") or "")
                raw_warnings.append(
                    {
                        "rule_id": "VAL-KO-001",
                        "severity": "warning",
                        "ref": ref,
                        "target": f"{ref}:{ko_name}",
                        "message": f"Component '{ref}' center ({cx}, {cy}) lies inside keepout '{ko_name}' on {clayer}",
                    }
                )

        for hole in contract.get("mounting_holes") or ():
            hx, hy = float(hole["x_mm"]), float(hole["y_mm"])
            if _point_in_poly_2d(hx, hy, poly):
                href = str(hole.get("ref") or "H")
                raw_warnings.append(
                    {
                        "rule_id": "VAL-KO-001",
                        "severity": "warning",
                        "ref": href,
                        "target": f"{href}:{ko_name}",
                        "message": f"Mounting hole '{href}' center ({hx}, {hy}) lies inside keepout '{ko_name}'",
                    }
                )

        for r_idx, route in enumerate(contract.get("routes") or ()):
            rnet = str(route.get("net") or f"routes[{r_idx}]")
            rlayer = str(route.get("layer") or "F.Cu")
            if ko_layers and rlayer not in ko_layers:
                continue
            pts = route.get("points_mm") or []
            hit = False
            for i in range(len(pts) - 1):
                if _seg_intersects_poly_2d(
                    float(pts[i][0]), float(pts[i][1]), float(pts[i + 1][0]), float(pts[i + 1][1]), poly
                ):
                    hit = True
                    break
            if not hit:
                for via in route.get("vias") or ():
                    if _point_in_poly_2d(float(via["x_mm"]), float(via["y_mm"]), poly):
                        hit = True
                        break
            if hit:
                raw_warnings.append(
                    {
                        "rule_id": "VAL-KO-001",
                        "severity": "warning",
                        "net": rnet,
                        "target": f"{rnet}:{ko_name}",
                        "message": f"Manual route '{rnet}' ({rlayer}) intersects keepout '{ko_name}'",
                    }
                )


def _seg_to_seg_dist_2d(
    ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float
) -> float:
    if _segs_intersect_2d(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        _point_to_seg_dist_2d(ax, ay, cx, cy, dx, dy),
        _point_to_seg_dist_2d(bx, by, cx, cy, dx, dy),
        _point_to_seg_dist_2d(cx, cy, ax, ay, bx, by),
        _point_to_seg_dist_2d(dx, dy, ax, ay, bx, by),
    )


def _seg_intersection_point_2d(
    ax: float, ay: float, bx: float, by: float, cx: float, cy: float, dx: float, dy: float
) -> tuple[float, float] | None:
    if not _segs_intersect_2d(ax, ay, bx, by, cx, cy, dx, dy):
        return None
    r_x, r_y = bx - ax, by - ay
    s_x, s_y = dx - cx, dy - cy
    denom = r_x * s_y - r_y * s_x
    if abs(denom) <= 1e-12:
        return (0.5 * (max(min(ax, bx), min(cx, dx)) + min(max(ax, bx), max(cx, dx))),
                0.5 * (max(min(ay, by), min(cy, dy)) + min(max(ay, by), max(cy, dy))))
    t = ((cx - ax) * s_y - (cy - ay) * s_x) / denom
    t = max(0.0, min(1.0, t))
    return (ax + t * r_x, ay + t * r_y)


def _board_to_local_pad_pt(px: float, py: float, cx: float, cy: float, rot_deg: float) -> tuple[float, float]:
    dx, dy = px - cx, py - cy
    r = rot_deg % 360.0
    if r <= 1e-9 or abs(r - 360.0) <= 1e-9:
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


def _seg_to_pad_edge_dist_2d(ax: float, ay: float, bx: float, by: float, pad: dict[str, Any]) -> float:
    px, py = float(pad["x_mm"]), float(pad["y_mm"])
    if pad.get("is_npth"):
        r_hole = 0.5 * max(float(pad.get("drill_mm", 0.0)), float(pad.get("size_w_mm", 0.0)), float(pad.get("size_h_mm", 0.0)))
        return _point_to_seg_dist_2d(px, py, ax, ay, bx, by) - r_hole
    sw, sh = float(pad.get("size_w_mm", 0.0)), float(pad.get("size_h_mm", 0.0))
    shape = str(pad.get("shape", "")).lower()
    if shape == "circle" or (sw <= 0.0 and sh <= 0.0):
        r_pad = 0.5 * max(sw, sh, float(pad.get("drill_mm", 0.0)))
        return _point_to_seg_dist_2d(px, py, ax, ay, bx, by) - r_pad
    rot = float(pad.get("rot_deg", 0.0))
    lp1 = _board_to_local_pad_pt(ax, ay, px, py, rot)
    lp2 = _board_to_local_pad_pt(bx, by, px, py, rot)
    if shape == "oval" and abs(sw - sh) > 1e-6:
        if sw > sh:
            hs = 0.5 * (sw - sh)
            return _seg_to_seg_dist_2d(lp1[0], lp1[1], lp2[0], lp2[1], -hs, 0.0, hs, 0.0) - 0.5 * sh
        hs = 0.5 * (sh - sw)
        return _seg_to_seg_dist_2d(lp1[0], lp1[1], lp2[0], lp2[1], 0.0, -hs, 0.0, hs) - 0.5 * sw
    hw, hh = 0.5 * sw, 0.5 * sh
    if lp1[0] == lp2[0] and lp1[1] == lp2[1]:
        return math.hypot(max(0.0, abs(lp1[0]) - hw), max(0.0, abs(lp1[1]) - hh))
    poly = [[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]]
    if _seg_intersects_poly_2d(lp1[0], lp1[1], lp2[0], lp2[1], poly):
        return 0.0
    d1 = math.hypot(max(0.0, abs(lp1[0]) - hw), max(0.0, abs(lp1[1]) - hh))
    d2 = math.hypot(max(0.0, abs(lp2[0]) - hw), max(0.0, abs(lp2[1]) - hh))
    best = min(d1, d2)
    for cx, cy in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
        dc = _point_to_seg_dist_2d(cx, cy, lp1[0], lp1[1], lp2[0], lp2[1])
        if dc < best:
            best = dc
    return best


def _pad_on_layer(pad: dict[str, Any], layer: str) -> bool:
    layers = pad.get("layers") or []
    return ("*.Cu" in layers) or (layer in layers) or (not layers and pad.get("type") in ("thru_hole", "np_thru_hole"))


def _obb_overlap_xy(
    obb_a: list[tuple[float, float]],
    obb_b: list[tuple[float, float]],
    aabb_a: tuple[float, float, float, float],
    aabb_b: tuple[float, float, float, float],
) -> tuple[bool, float, float]:
    """Return `(overlaps, overlap_x_mm, overlap_y_mm)` via AABB prefilter + 2D SAT for OBBs."""
    ov_x = min(aabb_a[2], aabb_b[2]) - max(aabb_a[0], aabb_b[0])
    ov_y = min(aabb_a[3], aabb_b[3]) - max(aabb_a[1], aabb_b[1])
    if ov_x <= 0.0 or ov_y <= 0.0:
        return False, 0.0, 0.0
    axes: list[tuple[float, float]] = []
    for poly in (obb_a, obb_b):
        for i in range(2):
            ex, ey = poly[(i + 1) % 4][0] - poly[i][0], poly[(i + 1) % 4][1] - poly[i][1]
            ln = math.hypot(ex, ey)
            if ln > 1e-9:
                axes.append((-ey / ln, ex / ln))
    for ax, ay in axes:
        pa = [p[0] * ax + p[1] * ay for p in obb_a]
        pb = [p[0] * ax + p[1] * ay for p in obb_b]
        if max(pa) <= min(pb) + 1e-9 or max(pb) <= min(pa) + 1e-9:
            return False, 0.0, 0.0
    return True, ov_x, ov_y


def _route_clearance_floors(contract: dict[str, Any]) -> tuple[float, float]:
    fab_mode = str((contract.get("fab") or {}).get("mode") or "").lower()
    layers = int((contract.get("board") or {}).get("layers") or 2)
    if fab_mode == "diy-water-wash" or layers == 1:
        return 0.40, 0.35
    if layers >= 4:
        return 0.12, 0.11
    return 0.15, 0.14


def _check_route_angles(
    rnet: str, r_idx: int, pts: list, is_hs_or_diff: bool, errors: list[dict[str, Any]], raw_warnings: list[dict[str, Any]]
) -> None:
    for i in range(len(pts) - 1):
        ax, ay, bx, by = float(pts[i][0]), float(pts[i][1]), float(pts[i + 1][0]), float(pts[i + 1][1])
        if math.hypot(bx - ax, by - ay) > 0.05:
            ang = math.degrees(math.atan2(by - ay, bx - ax)) % 45.0
            dev = min(ang, 45.0 - ang)
            if dev > 2.0:
                raw_warnings.append({
                    "rule_id": "VAL-ROUTE-001", "severity": "warning", "net": rnet,
                    "target": f"{rnet}.seg[{i}]", "at_mm": [round(0.5 * (ax + bx), 3), round(0.5 * (ay + by), 3)],
                    "message": f"Route '{rnet}' (routes[{r_idx}]) segment {i} is off-45deg grid by {round(dev, 1)} deg",
                    "suggested_action": "Snap manual route segment to 0/45/90 degree orientation.",
                })
    for i in range(1, len(pts) - 1):
        p0, p1, p2 = pts[i - 1], pts[i], pts[i + 1]
        v1x, v1y = float(p0[0]) - float(p1[0]), float(p0[1]) - float(p1[1])
        v2x, v2y = float(p2[0]) - float(p1[0]), float(p2[1]) - float(p1[1])
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 <= 1e-4 or l2 <= 1e-4:
            continue
        cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
        deg = math.degrees(math.acos(cos_a))
        at_pt = [round(float(p1[0]), 3), round(float(p1[1]), 3)]
        if deg < 88.0:
            errors.append({
                "rule_id": "VAL-ROUTE-001", "severity": "error", "net": rnet,
                "target": f"{rnet}.points_mm[{i}]", "at_mm": at_pt,
                "message": f"Route '{rnet}' has acute {round(deg, 1)} deg bend (< 88 deg) at {at_pt}",
                "suggested_action": f"Chamfer or reroute acute corner of '{rnet}' at {at_pt} to >= 135 deg.",
            })
        elif is_hs_or_diff and deg < 133.0:
            raw_warnings.append({
                "rule_id": "VAL-ROUTE-001", "severity": "warning", "net": rnet,
                "target": f"{rnet}.points_mm[{i}]", "at_mm": at_pt,
                "message": f"High-speed/diff route '{rnet}' has sharp {round(deg, 1)} deg bend (< 135 deg) at {at_pt}",
                "suggested_action": f"Replace sharp bend on '{rnet}' at {at_pt} with 45 deg miter segments.",
            })


def _check_route_seg_pairs(
    segs: list[tuple[str, str, float, float, float, float, float, str]],
    min_clr: float,
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
) -> None:
    for i in range(len(segs)):
        ly1, n1, w1, ax, ay, bx, by, c1 = segs[i]
        for j in range(i + 1, len(segs)):
            ly2, n2, w2, cx, cy, dx, dy, c2 = segs[j]
            if ly1 != ly2 or n1 == n2:
                continue
            max_reach = 0.5 * (w1 + w2) + max(min_clr, 3.0 * max(w1, w2)) + 0.05
            if (
                (ax if ax >= bx else bx) + max_reach < (cx if cx <= dx else dx)
                or (cx if cx >= dx else dx) + max_reach < (ax if ax <= bx else bx)
                or (ay if ay >= by else by) + max_reach < (cy if cy <= dy else dy)
                or (cy if cy >= dy else dy) + max_reach < (ay if ay <= by else by)
            ):
                continue
            ix = _seg_intersection_point_2d(ax, ay, bx, by, cx, cy, dx, dy)
            if ix is not None:
                at_pt = [round(ix[0], 3), round(ix[1], 3)]
                errors.append({
                    "rule_id": "VAL-ROUTE-001", "severity": "error", "net": n1,
                    "target": f"{n1} x {n2}", "at_mm": at_pt,
                    "message": f"Manual routes '{n1}' and '{n2}' cross on {ly1} at {at_pt}",
                    "suggested_action": f"Reroute '{n1}' or '{n2}' around {at_pt} or transition layers with a via.",
                })
                continue
            d_edge = _seg_to_seg_dist_2d(ax, ay, bx, by, cx, cy, dx, dy) - 0.5 * (w1 + w2)
            if d_edge < min_clr - 1e-4:
                mid = [round(0.25 * (ax + bx + cx + dx), 3), round(0.25 * (ay + by + cy + dy), 3)]
                errors.append({
                    "rule_id": "VAL-ROUTE-001", "severity": "error", "net": n1,
                    "target": f"{n1} vs {n2}", "at_mm": mid,
                    "message": f"Routes '{n1}' and '{n2}' on {ly1} clearance {round(d_edge, 3)} mm < {min_clr} mm",
                    "suggested_action": f"Increase spacing between '{n1}' and '{n2}' on {ly1} near {mid}.",
                })
            elif (c1 in _DIFF_CLASSES and c2 == "POWER") or (c2 in _DIFF_CLASSES and c1 == "POWER"):
                w_diff = w1 if c1 in _DIFF_CLASSES else w2
                if d_edge < 3.0 * w_diff - 1e-4:
                    mid = [round(0.25 * (ax + bx + cx + dx), 3), round(0.25 * (ay + by + cy + dy), 3)]
                    raw_warnings.append({
                        "rule_id": "VAL-ROUTE-001", "severity": "warning", "net": n1 if c1 in _DIFF_CLASSES else n2,
                        "target": f"{n1} vs {n2}", "at_mm": mid,
                        "message": f"Diff-pair vs POWER 3W spacing warning on {ly1}: {round(d_edge, 3)} mm < {round(3.0 * w_diff, 3)} mm",
                        "suggested_action": "Increase diff-pair to power-rail separation to >= 3W.",
                    })


def _collect_route_check_pads(
    contract: dict[str, Any], world_pads_by_ref: dict[str, list[dict[str, Any]]] | None
) -> list[dict[str, Any]]:
    pads: list[dict[str, Any]] = []
    if world_pads_by_ref:
        for plist in world_pads_by_ref.values():
            for p in plist:
                if p.get("source") == "kicad_mod":
                    pads.append(p)
    for hole in contract.get("mounting_holes") or ():
        h_pad = float(hole.get("pad_mm") or hole.get("drill_mm") or 0.0)
        h_net = str(hole.get("net") or "")
        pads.append({
            "ref": str(hole.get("ref") or "H"), "num": "1",
            "type": "thru_hole" if h_net else "np_thru_hole", "shape": "circle",
            "x_mm": float(hole["x_mm"]), "y_mm": float(hole["y_mm"]), "rot_deg": 0.0,
            "size_w_mm": h_pad, "size_h_mm": h_pad, "drill_mm": float(hole.get("drill_mm") or 0.0),
            "layers": ["*.Cu"], "net": h_net, "is_npth": not bool(h_net), "source": "mounting_hole",
        })
    return pads


def check_manual_routes_geometry(
    contract: dict[str, Any],
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
    *,
    world_pads_by_ref: dict[str, list[dict[str, Any]]] | None = None,
) -> None:
    """Validate manual routes for crossings, angles, foreign/no-net/NPTH pad clearances, and 3W (VAL-ROUTE-001)."""
    routes = contract.get("routes") or []
    if not routes:
        return
    min_clr, pad_clr = _route_clearance_floors(contract)
    net_to_class = contract.get("net_to_class") or {}
    default_via_r = 0.5 * float(((contract.get("routing") or {}).get("via") or {}).get("size_mm") or 0.6)
    segs: list[tuple[str, str, float, float, float, float, float, str]] = []
    vias: list[tuple[str, float, float, float]] = []

    for r_idx, route in enumerate(routes):
        rnet = str(route.get("net") or f"routes[{r_idx}]")
        rlayer = str(route.get("layer") or "F.Cu")
        rw = float(route.get("width_mm") or 0.2)
        ncls = str(net_to_class.get(rnet) or "DEFAULT").upper()
        pts = route.get("points_mm") or []
        _check_route_angles(rnet, r_idx, pts, ncls in _HS_DIFF_CLASSES, errors, raw_warnings)
        for i in range(len(pts) - 1):
            segs.append((rlayer, rnet, rw, float(pts[i][0]), float(pts[i][1]), float(pts[i + 1][0]), float(pts[i + 1][1]), ncls))
        for v in route.get("vias") or ():
            vr = 0.5 * float(v.get("size_mm") or 2.0 * default_via_r)
            vias.append((rnet, float(v["x_mm"]), float(v["y_mm"]), vr))

    _check_route_seg_pairs(segs, min_clr, errors, raw_warnings)
    chk_pads = _collect_route_check_pads(contract, world_pads_by_ref)
    if not chk_pads:
        return
    for p in chk_pads:
        p_net, is_npth = str(p.get("net") or ""), bool(p.get("is_npth"))
        px, py = float(p["x_mm"]), float(p["y_mm"])
        p_reach = 0.5 * max(float(p["size_w_mm"]), float(p["size_h_mm"]), float(p.get("drill_mm", 0.0)))
        req_clr = max(0.25, pad_clr) if is_npth else pad_clr
        ptag = f"{p['ref']}.{p['num'] or 'NPTH'}"
        for ly, rnet, rw, ax, ay, bx, by, _ in segs:
            if (not is_npth and p_net and p_net == rnet) or not _pad_on_layer(p, ly):
                continue
            need = 0.5 * rw + req_clr
            if max(ax, bx) < px - p_reach - need or min(ax, bx) > px + p_reach + need:
                continue
            if max(ay, by) < py - p_reach - need or min(ay, by) > py + p_reach + need:
                continue
            d_edge = _seg_to_pad_edge_dist_2d(ax, ay, bx, by, p)
            if d_edge < need - 1e-4:
                errors.append({
                    "rule_id": "VAL-ROUTE-001", "severity": "error", "net": rnet, "ref": p["ref"],
                    "target": f"{rnet} vs {ptag}", "at_mm": [round(px, 3), round(py, 3)],
                    "message": f"Route '{rnet}' ({ly}) violates clearance to {ptag} ({p_net or '<no net>'}): edge {round(d_edge, 3)} mm < {round(need, 3)} mm",
                    "suggested_action": f"Reroute '{rnet}' away from {ptag} at [{round(px, 3)}, {round(py, 3)}].",
                })
        for vnet, vx, vy, vr in vias:
            if not is_npth and p_net and p_net == vnet:
                continue
            need = vr + req_clr
            if abs(vx - px) > p_reach + need or abs(vy - py) > p_reach + need:
                continue
            d_edge = _seg_to_pad_edge_dist_2d(vx, vy, vx, vy, p)
            if d_edge < need - 1e-4:
                errors.append({
                    "rule_id": "VAL-ROUTE-001", "severity": "error", "net": vnet, "ref": p["ref"],
                    "target": f"{vnet}.via vs {ptag}", "at_mm": [round(vx, 3), round(vy, 3)],
                    "message": f"Via '{vnet}' at [{round(vx, 3)}, {round(vy, 3)}] violates clearance to {ptag} ({p_net or '<no net>'}): {round(d_edge, 3)} mm < {round(need, 3)} mm",
                    "suggested_action": f"Relocate '{vnet}' via away from {ptag} at [{round(px, 3)}, {round(py, 3)}].",
                })


def _nearest_poly_edge_dir(px: float, py: float, poly: list[list[float]]) -> str:
    n = len(poly)
    best_d, best_nx, best_ny = float("inf"), 0.0, 0.0
    for i in range(n):
        ax, ay = float(poly[i][0]), float(poly[i][1])
        bx, by = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        t = 0.0 if l2 <= 1e-18 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        qx, qy = ax + t * dx, ay + t * dy
        d = math.hypot(qx - px, qy - py)
        if d < best_d:
            best_d, best_nx, best_ny = d, qx - px, qy - py
    dirs: list[str] = []
    if abs(best_nx) >= 1e-3:
        dirs.append("+X" if best_nx > 0 else "-X")
    if abs(best_ny) >= 1e-3:
        dirs.append("+Y" if best_ny > 0 else "-Y")
    return "/".join(dirs) if dirs else "outward"


def _resolve_pour_polys(contract: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    board = contract.get("board") or {}
    ox, oy = (board.get("origin_mm") or [0.0, 0.0])[:2]
    bw, bh = float(board.get("width_mm") or 0.0), float(board.get("height_mm") or 0.0)
    full_poly = [[ox + 0.5, oy + 0.5], [ox + bw - 0.5, oy + 0.5], [ox + bw - 0.5, oy + bh - 0.5], [ox + 0.5, oy + bh - 0.5]]
    by_layer: dict[str, list[dict[str, Any]]] = {}
    for pr in contract.get("pours") or ():
        raw_pts = pr.get("points_mm") or []
        if pr.get("auto_island") and len(raw_pts) < 3:
            continue
        is_custom = len(raw_pts) >= 3
        poly = [[float(p[0]), float(p[1])] for p in raw_pts] if is_custom else full_poly
        if is_custom and len(poly) == 4:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            if (max(xs) - min(xs)) >= 0.9 * bw and (max(ys) - min(ys)) >= 0.9 * bh:
                is_custom = False
        by_layer.setdefault(str(pr.get("layer") or "B.Cu"), []).append({
            "net": str(pr.get("net") or ""),
            "priority": int(pr.get("priority", 0)),
            "poly": poly,
            "is_custom": is_custom,
        })
    return by_layer


def _collect_pour_tie_points(
    contract: dict[str, Any], world_pads_by_ref: dict[str, list[dict[str, Any]]] | None
) -> tuple[dict[str, list[tuple[float, float, str]]], dict[str, list[tuple[float, float, str]]]]:
    thru_pts: dict[str, list[tuple[float, float, str]]] = {}
    smd_pts: dict[str, list[tuple[float, float, str]]] = {}
    for hole in contract.get("mounting_holes") or ():
        hnet = str(hole.get("net") or "")
        if hnet:
            thru_pts.setdefault(hnet, []).append((float(hole["x_mm"]), float(hole["y_mm"]), str(hole.get("ref") or "H")))
    for route in contract.get("routes") or ():
        rnet = str(route.get("net") or "")
        for idx, v in enumerate(route.get("vias") or ()):
            thru_pts.setdefault(rnet, []).append((float(v["x_mm"]), float(v["y_mm"]), f"{rnet}.via[{idx}]"))
    if world_pads_by_ref:
        for plist in world_pads_by_ref.values():
            for p in plist:
                pnet = str(p.get("net") or "")
                if not pnet or p.get("is_npth"):
                    continue
                label = f"{p['ref']}.{p['num']}"
                if p.get("type") == "thru_hole":
                    thru_pts.setdefault(pnet, []).append((float(p["x_mm"]), float(p["y_mm"]), label))
                elif p.get("type") == "smd":
                    smd_pts.setdefault(pnet, []).append((float(p["x_mm"]), float(p["y_mm"]), label))
    return thru_pts, smd_pts


def check_pour_coverage_and_occlusion(
    contract: dict[str, Any],
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
    *,
    world_pads_by_ref: dict[str, list[dict[str, Any]]] | None = None,
    raw_infos: list[dict[str, Any]] | None = None,
) -> None:
    """Validate custom pour polygon coverage and higher-priority foreign island occlusion (VAL-POUR-002)."""
    pours_by_layer = _resolve_pour_polys(contract)
    if not pours_by_layer:
        return
    del raw_warnings
    thru_pts, smd_pts = _collect_pour_tie_points(contract, world_pads_by_ref)
    margin = 0.25

    for layer, plist in pours_by_layer.items():
        by_net: dict[str, list[dict[str, Any]]] = {}
        for entry in plist:
            by_net.setdefault(entry["net"], []).append(entry)
        for net, own_pours in by_net.items():
            pts = thru_pts.get(net) or []
            all_custom = all(ep["is_custom"] for ep in own_pours)
            for px, py, label in pts:
                covering = [ep for ep in own_pours if _point_in_poly_2d(px, py, ep["poly"])]
                if not covering:
                    if all_custom:
                        d_near = min(_min_dist_to_poly_edges_2d(px, py, ep["poly"]) for ep in own_pours)
                        errors.append({
                            "rule_id": "VAL-POUR-002", "severity": "error", "net": net,
                            "target": f"{layer}:{net}:{label}", "at_mm": [round(px, 3), round(py, 3)],
                            "message": f"Pour '{net}' ({layer}) polygon misses {label} at [{round(px, 3)}, {round(py, 3)}] (edge dist {round(d_near, 3)} mm)",
                            "suggested_action": f"Expand '{net}' pour polygon on {layer} to enclose {label} with >= {margin} mm margin.",
                        })
                    continue
                if all_custom and max(_min_dist_to_poly_edges_2d(px, py, ep["poly"]) for ep in covering) < margin - 1e-4:
                    d_edge = max(_min_dist_to_poly_edges_2d(px, py, ep["poly"]) for ep in covering)
                    errors.append({
                        "rule_id": "VAL-POUR-002", "severity": "error", "net": net,
                        "target": f"{layer}:{net}:{label}", "at_mm": [round(px, 3), round(py, 3)],
                        "message": f"Pour '{net}' ({layer}) boundary is only {round(d_edge, 3)} mm from {label} (< {margin} mm margin)",
                        "suggested_action": f"Pull '{net}' pour boundary outward around {label} by >= {margin} mm.",
                    })
                low_prio = max(ep["priority"] for ep in covering)
                for other in plist:
                    if other["net"] == net or other["priority"] <= low_prio:
                        continue
                    if _point_in_poly_2d(px, py, other["poly"]) or _min_dist_to_poly_edges_2d(px, py, other["poly"]) < margin - 1e-4:
                        tdir = _nearest_poly_edge_dir(px, py, other["poly"])
                        errors.append({
                            "rule_id": "VAL-POUR-002", "severity": "error", "net": net,
                            "target": f"{layer}:{net} occluded by {other['net']}", "at_mm": [round(px, 3), round(py, 3)],
                            "message": f"Higher-priority pour '{other['net']}' (prio {other['priority']}) on {layer} occludes '{net}' (prio {low_prio}) at {label} [{round(px, 3)}, {round(py, 3)}]",
                            "suggested_action": f"Trim '{other['net']}' polygon on {layer} away from [{round(px, 3)}, {round(py, 3)}] toward {tdir}.",
                        })
            if raw_infos is not None and layer not in ("F.Cu", "B.Cu"):
                for px, py, label in smd_pts.get(net) or ():
                    if any(math.hypot(px - vx, py - vy) <= 2.0 for vx, vy, _ in pts):
                        continue
                    for other in plist:
                        if other["net"] != net and other["priority"] > max(ep["priority"] for ep in own_pours):
                            if _point_in_poly_2d(px, py, other["poly"]):
                                raw_infos.append({
                                    "rule_id": "VAL-POUR-002", "severity": "info", "net": net,
                                    "target": f"{layer}:{net}:{label}", "at_mm": [round(px, 3), round(py, 3)],
                                    "message": f"SMD pad {label} ({net}) sits over higher-priority '{other['net']}' island on {layer}; ensure fanout via escapes cleanly.",
                                })
                                break


def _is_edge_allowed_part(ref: str, footprint: str) -> bool:
    if _EDGE_PART_REF_RE.match(ref):
        return True
    fp_up = footprint.upper()
    return any(tok in fp_up for tok in _EDGE_PART_FP_TOKENS)


def _polys_overlap_xy(
    sa: dict[str, Any], sb: dict[str, Any]
) -> tuple[bool, float, float]:
    ax0, ay0, ax1, ay1 = sa["aabb"]
    bx0, by0, bx1, by1 = sb["aabb"]
    aabb_ox = min(ax1, bx1) - max(ax0, bx0)
    aabb_oy = min(ay1, by1) - max(ay0, by0)
    if aabb_ox <= 0.05 or aabb_oy <= 0.05:
        return False, 0.0, 0.0
    pa_list = sa.get("polys") or [sa["obb"]]
    pb_list = sb.get("polys") or [sb["obb"]]
    is_rect_a = len(pa_list) == 1 and len(pa_list[0]) == 4
    is_rect_b = len(pb_list) == 1 and len(pb_list[0]) == 4
    if is_rect_a and is_rect_b:
        return _obb_overlap_xy(sa["obb"], sb["obb"], sa["aabb"], sb["aabb"])

    w_xs: list[float] = []
    w_ys: list[float] = []
    for pa in pa_list:
        for pb in pb_list:
            for vx, vy in pa:
                if _point_in_poly_2d(vx, vy, pb):
                    w_xs.append(vx)
                    w_ys.append(vy)
            for vx, vy in pb:
                if _point_in_poly_2d(vx, vy, pa):
                    w_xs.append(vx)
                    w_ys.append(vy)
            na, nb = len(pa), len(pb)
            for ia in range(na):
                ax, ay = pa[ia]
                bx, by = pa[(ia + 1) % na]
                for ib in range(nb):
                    cx, cy = pb[ib]
                    dx, dy = pb[(ib + 1) % nb]
                    hit = _seg_intersection_point_2d(ax, ay, bx, by, cx, cy, dx, dy)
                    if hit is not None:
                        w_xs.append(hit[0])
                        w_ys.append(hit[1])
    if not w_xs:
        return False, 0.0, 0.0
    ov_x = max(w_xs) - min(w_xs)
    ov_y = max(w_ys) - min(w_ys)
    return (ov_x > 0.05 and ov_y > 0.05), ov_x, ov_y


def _build_mounting_hole_courtyard_entries(contract: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert contract mounting_holes[] into locked 16-gon courtyard entries on F.Cu and B.Cu."""
    entries: list[dict[str, Any]] = []
    for hole in contract.get("mounting_holes") or ():
        if not isinstance(hole, dict):
            continue
        href = str(hole.get("ref") or "H")
        hx = float(hole["x_mm"])
        hy = float(hole["y_mm"])
        r = max(float(hole.get("pad_mm") or 0.0), float(hole.get("drill_mm") or 0.0) + 0.5) * 0.5
        if r <= 0.0:
            continue
        ring = [
            (hx + r * math.cos(2.0 * math.pi * k / 16.0), hy + r * math.sin(2.0 * math.pi * k / 16.0))
            for k in range(16)
        ]
        aabb = (hx - r, hy - r, hx + r, hy + r)
        obb = [(hx - r, hy - r), (hx + r, hy - r), (hx + r, hy + r), (hx - r, hy + r)]
        geom = {"aabb": aabb, "obb": obb, "polys": [ring]}
        entries.append(
            {
                "ref": href,
                "footprint": "MountingHole",
                "layer": "F.Cu",
                "x_mm": hx,
                "y_mm": hy,
                "rot_deg": 0.0,
                "locked": True,
                "dnp": False,
                "sides": {"F.Cu": geom, "B.Cu": geom},
                "source": "mounting_hole",
                "exact": True,
                "is_mounting_hole": True,
            }
        )
    return entries


def check_courtyard_collisions_and_bounds(
    contract: dict[str, Any],
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
    *,
    world_courtyards_by_ref: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Enforce rotated/concave courtyard collision & board-edge checks (VAL-MECH-002)."""
    hole_entries = _build_mounting_hole_courtyard_entries(contract)
    if not world_courtyards_by_ref and not hole_entries:
        return
    board = contract.get("board") or {}
    pt_in_board, meta = _make_board_bounds_checker(board)
    ox, oy, bw, bh = meta["ox"], meta["oy"], meta["bw"], meta["bh"]
    items = [cy for cy in (world_courtyards_by_ref or {}).values() if not cy.get("dnp")]
    items.extend(hole_entries)

    for i in range(len(items)):
        a = items[i]
        for j in range(i + 1, len(items)):
            b = items[j]
            if (not a["locked"]) and (not b["locked"]):
                continue
            both_locked = bool(a["locked"] and b["locked"])
            both_exact = bool(a.get("exact") and b.get("exact"))
            if (not both_locked) and (not both_exact):
                continue
            for side in ("F.Cu", "B.Cu"):
                sa, sb = a["sides"].get(side), b["sides"].get(side)
                if not sa or not sb:
                    continue
                hit, ov_x, ov_y = _polys_overlap_xy(sa, sb)
                if not hit:
                    continue
                cx = round(0.5 * (max(sa["aabb"][0], sb["aabb"][0]) + min(sa["aabb"][2], sb["aabb"][2])), 3)
                cy = round(0.5 * (max(sa["aabb"][1], sb["aabb"][1]) + min(sa["aabb"][3], sb["aabb"][3])), 3)
                is_err = both_locked and both_exact
                entry = {
                    "rule_id": "VAL-MECH-002", "severity": "error" if is_err else "warning",
                    "ref": f"{a['ref']},{b['ref']}", "target": f"{a['ref']}:{b['ref']}", "at_mm": [cx, cy],
                    "message": (
                        f"Courtyard overlap between '{a['ref']}' and '{b['ref']}' on {side}: "
                        f"dx={round(ov_x, 3)} mm, dy={round(ov_y, 3)} mm"
                    ),
                    "suggested_action": f"Separate '{a['ref']}' and '{b['ref']}' on {side} by >= {round(min(ov_x, ov_y) + 0.25, 2)} mm.",
                }
                (errors if is_err else raw_warnings).append(entry)
                break

    for comp in items:
        if comp.get("is_mounting_hole"):
            continue
        cx, cy = comp["x_mm"], comp["y_mm"]
        at_orig = abs(cx - ox) <= 1e-4 and abs(cy - oy) <= 1e-4
        if (comp["locked"] or not at_orig) and not pt_in_board(cx, cy, 0.05):
            errors.append({
                "rule_id": "VAL-MECH-002", "severity": "error", "ref": comp["ref"],
                "target": comp["ref"], "at_mm": [round(cx, 3), round(cy, 3)],
                "message": f"Component '{comp['ref']}' center [{round(cx, 3)}, {round(cy, 3)}] lies outside board bounds [{ox}..{ox + bw}, {oy}..{oy + bh}]",
                "suggested_action": f"Move '{comp['ref']}' inside board bounds.",
            })
            continue
        if comp["locked"] and comp.get("exact") and (not at_orig) and not _is_edge_allowed_part(comp["ref"], comp.get("footprint", "")):
            for side, sgeom in comp["sides"].items():
                verts = [pt for ring in (sgeom.get("polys") or [sgeom["obb"]]) for pt in ring]
                if any(not pt_in_board(px, py, 0.05) for px, py in verts):
                    errors.append({
                        "rule_id": "VAL-MECH-002", "severity": "error", "ref": comp["ref"],
                        "target": comp["ref"], "at_mm": [round(cx, 3), round(cy, 3)],
                        "message": f"Locked component '{comp['ref']}' courtyard on {side} extends outside board bounds",
                        "suggested_action": f"Move '{comp['ref']}' inward so its courtyard stays inside Edge.Cuts.",
                    })
                    break


_FINE_PITCH_FP_TOKENS = ("LQFP", "TQFP", "QFN", "VQFN", "TSSOP", "MSOP", "BGA", "WLCSP")


def check_routing_density(
    contract: dict[str, Any],
    raw_warnings: list[dict[str, Any]],
    *,
    min_smd_pitch_by_ref: dict[str, float] | None = None,
) -> None:
    """Warn on overcrowded 4-layer boards with only 2 signal layers before placement/routing (VAL-ROUTE-002)."""
    board = contract.get("board") or {}
    layers = int(board.get("layers") or 2)
    if layers != 4:
        return
    astar_cfg = ((contract.get("routing") or {}).get("astar") or {}) if isinstance(contract.get("routing"), dict) else {}
    if bool(astar_cfg.get("allow_in2_short_routing", False)):
        return
    area_cm2 = max(1e-3, float(board.get("width_mm") or 0.0) * float(board.get("height_mm") or 0.0) / 100.0)
    comps = [c for c in (contract.get("components") or ()) if not c.get("dnp")]
    comp_count = len(comps)
    total_pins = sum(len(c.get("pins") or {}) + len(c.get("nc") or ()) for c in comps)
    inner_plane_layers = {
        str(p.get("layer") or "")
        for p in (contract.get("pours") or ())
        if isinstance(p, dict) and str(p.get("layer") or "").startswith("In")
    }
    if not inner_plane_layers:
        inner_plane_layers = {"In1.Cu", "In2.Cu"}
    signal_layers = max(1, layers - len(inner_plane_layers))
    if signal_layers > 2:
        return

    fp_pitch = min_smd_pitch_by_ref or {}
    fine_pitch_count = 0
    for comp in comps:
        ref = str(comp.get("ref") or "")
        fp_up = str(comp.get("footprint") or "").upper()
        pin_cnt = len(comp.get("pins") or {}) + len(comp.get("nc") or ())
        pitch = fp_pitch.get(ref)
        if (pitch is not None and pitch <= 0.55 + 1e-6) or (
            pin_cnt >= 16 and any(tok in fp_up for tok in _FINE_PITCH_FP_TOKENS)
        ):
            fine_pitch_count += 1

    comp_per_cm2 = comp_count / area_cm2
    pins_per_cm2 = total_pins / area_cm2
    if (comp_per_cm2 >= 2.5 and fine_pitch_count >= 3) or comp_per_cm2 >= 3.0 or (
        pins_per_cm2 >= 10.0 and fine_pitch_count >= 2
    ):
        raw_warnings.append(
            {
                "rule_id": "VAL-ROUTE-002",
                "severity": "warning",
                "target": f"4L:{comp_count}comps",
                "message": (
                    f"High-density 4-layer board ({comp_count} components, {fine_pitch_count} fine-pitch ICs, "
                    f"{total_pins} pins in {area_cm2:.1f} cm^2; {comp_per_cm2:.2f} comps/cm^2, "
                    f"{pins_per_cm2:.1f} pins/cm^2) has only {signal_layers} signal layers."
                ),
                "suggested_action": (
                    "Choose one: (1) set routing.astar.allow_in2_short_routing=true to allow <=8 mm non-HS "
                    "escape traces on In2.Cu, (2) enlarge the board outline, or (3) upgrade to 6 layers."
                ),
            }
        )


def validate_geometry(
    contract: dict[str, Any],
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
    *,
    world_pads_by_ref: dict[str, list[dict[str, Any]]] | None = None,
    world_courtyards_by_ref: dict[str, dict[str, Any]] | None = None,
    raw_infos: list[dict[str, Any]] | None = None,
    min_smd_pitch_by_ref: dict[str, float] | None = None,
) -> None:
    """Run all geometric boundary, keepout, route, pour, courtyard, and density checks."""
    check_route_bounds(contract, errors)
    check_mounting_hole_clearance(contract, errors)
    check_keepout_overlaps(contract, raw_warnings)
    check_manual_routes_geometry(contract, errors, raw_warnings, world_pads_by_ref=world_pads_by_ref)
    check_pour_coverage_and_occlusion(
        contract, errors, raw_warnings, world_pads_by_ref=world_pads_by_ref, raw_infos=raw_infos
    )
    check_courtyard_collisions_and_bounds(contract, errors, raw_warnings, world_courtyards_by_ref=world_courtyards_by_ref)
    check_routing_density(contract, raw_warnings, min_smd_pitch_by_ref=min_smd_pitch_by_ref)
