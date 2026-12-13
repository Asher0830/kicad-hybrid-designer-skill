"""Board-local coordinate bounds, mounting hole clearance, and keepout geometry validation (stdlib only)."""

from __future__ import annotations

import math
from typing import Any, Callable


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


def validate_geometry(
    contract: dict[str, Any],
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
) -> None:
    """Run all geometric boundary and keepout overlap checks."""
    check_route_bounds(contract, errors)
    check_mounting_hole_clearance(contract, errors)
    check_keepout_overlaps(contract, raw_warnings)
