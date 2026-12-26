"""Automatic inner-layer power split island generator (Voronoi + flood-fill + VAL-POUR-002, stdlib only)."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from typing import Any

if __package__ == "scripts._routing":
    from ..calc_impedance import compute_rail_power_widths
    from .common import extract_routing_context
    from .._scaffold._validate_geometry import (
        _min_dist_to_poly_edges_2d,
        _point_in_poly_2d,
        _segs_intersect_2d,
        check_pour_coverage_and_occlusion,
    )
    from .._scaffold.contract import new_uuid
    from .._sexp import QuotedStr, find_all_sub, find_sub, resolve_net_name
else:
    from calc_impedance import compute_rail_power_widths
    from _routing.common import extract_routing_context
    from _scaffold._validate_geometry import (
        _min_dist_to_poly_edges_2d,
        _point_in_poly_2d,
        _segs_intersect_2d,
        check_pour_coverage_and_occlusion,
    )
    from _scaffold.contract import new_uuid
    from _sexp import QuotedStr, find_all_sub, find_sub, resolve_net_name


def _rf(val: float) -> float:
    return round(float(val), 4)


def _via_reaches_layer(via_layers: list[str] | tuple[str, ...], layer: str, copper_layers: list[str]) -> bool:
    if not via_layers or len(via_layers) < 2:
        return True
    if layer in via_layers:
        return True
    a, b = str(via_layers[0]), str(via_layers[1])
    if a in copper_layers and b in copper_layers:
        ia, ib, it = copper_layers.index(a), copper_layers.index(b), copper_layers.index(layer)
        return min(ia, ib) <= it <= max(ia, ib)
    return True


def _collect_layer_ties(
    ctx: dict[str, Any], layer: str, copper_layers: list[str]
) -> tuple[dict[str, list[tuple[float, float, float]]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    ties: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    seen: dict[str, list[tuple[float, float]]] = defaultdict(list)
    world_pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    via_routes: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def _add_tie(net: str, x: float, y: float, rad: float) -> None:
        if not net:
            return
        if any(math.hypot(x - px, y - py) < 0.05 for px, py in seen[net]):
            return
        seen[net].append((x, y))
        ties[net].append((x, y, rad))

    for fp in ctx.get("footprints") or ():
        ref = str(fp.get("ref") or "")
        plist = list(fp.get("pads") or ())
        world_pads_by_ref[ref] = plist
        for p in plist:
            pnet = str(p.get("net") or "").strip()
            if not pnet or p.get("is_npth"):
                continue
            if p.get("type") == "thru_hole" or layer in (p.get("layers") or ()):
                rad = 0.5 * max(float(p.get("size_w_mm") or 0.0), float(p.get("size_h_mm") or 0.0))
                _add_tie(pnet, float(p["x_mm"]), float(p["y_mm"]), rad)

    for v in ctx.get("vias") or ():
        vnet = str(v.get("net") or "").strip()
        if not vnet:
            continue
        vlayers = list(v.get("layers") or ("F.Cu", "B.Cu"))
        if not _via_reaches_layer(vlayers, layer, copper_layers):
            continue
        vx, vy = float(v["at"][0]), float(v["at"][1])
        vsz = float(v.get("size_mm") or 0.45)
        _add_tie(vnet, vx, vy, 0.5 * vsz)
        via_routes[vnet].append({"x_mm": vx, "y_mm": vy, "size_mm": vsz})

    sim_routes = [{"net": n, "layer": "F.Cu", "points_mm": [[0.0, 0.0], [0.1, 0.0]], "vias": vs} for n, vs in via_routes.items()]
    return ties, world_pads_by_ref, sim_routes


def _build_blocked_mask(
    contract: dict[str, Any], layer: str, x0: float, y0: float, nx: int, ny: int, grid_mm: float
) -> bytearray:
    blocked = bytearray(nx * ny)
    board = contract.get("board") or {}
    is_poly = board.get("outline") == "poly" and len(board.get("outline_points_mm") or ()) >= 3
    outline_pts = [[float(p[0]), float(p[1])] for p in (board.get("outline_points_mm") or ())]
    ko_polys: list[list[list[float]]] = []
    for ko in contract.get("keepouts") or ():
        dis = set(ko.get("disallow") or ())
        if "zones" not in dis and "copperpour" not in dis:
            continue
        klayers = set(ko.get("layers") or ())
        if klayers and "*.Cu" not in klayers and layer not in klayers:
            continue
        pts = [[float(p[0]), float(p[1])] for p in (ko.get("points_mm") or ())]
        if len(pts) >= 3:
            ko_polys.append(pts)
    if not is_poly and not ko_polys:
        return blocked
    for ix in range(nx):
        cx = x0 + (ix + 0.5) * grid_mm
        row = ix * ny
        for iy in range(ny):
            cy = y0 + (iy + 0.5) * grid_mm
            if is_poly and (not _point_in_poly_2d(cx, cy, outline_pts) or _min_dist_to_poly_edges_2d(cx, cy, outline_pts) < 0.5):
                blocked[row + iy] = 1
            elif any(_point_in_poly_2d(cx, cy, kp) for kp in ko_polys):
                blocked[row + iy] = 1
    return blocked


def _cell_coords(x0: float, y0: float, ix: int, iy: int, grid_mm: float) -> tuple[float, float]:
    return (x0 + (ix + 0.5) * grid_mm, y0 + (iy + 0.5) * grid_mm)


def _compute_forbidden_mask(
    blocked: bytearray,
    own_ties: list[tuple[float, float, float]],
    foreign_ties: list[tuple[float, float, float]],
    x0: float,
    y0: float,
    nx: int,
    ny: int,
    grid_mm: float,
    keepout_r_extra: float,
) -> bytearray:
    forb = bytearray(blocked)
    if not foreign_ties:
        return forb
    for fx, fy, frad in foreign_ties:
        excl = frad + keepout_r_extra
        if own_ties:
            min_own = min(math.hypot(fx - ox, fy - oy) for ox, oy, _ in own_ties)
            if min_own < excl + 0.28:
                excl = min(excl, max(frad + 0.15, 0.45 * min_own))
        ix0 = max(0, int(math.floor((fx - excl - x0) / grid_mm)))
        ix1 = min(nx - 1, int(math.ceil((fx + excl - x0) / grid_mm)))
        iy0 = max(0, int(math.floor((fy - excl - y0) / grid_mm)))
        iy1 = min(ny - 1, int(math.ceil((fy + excl - y0) / grid_mm)))
        for ix in range(ix0, ix1 + 1):
            cx = x0 + (ix + 0.5) * grid_mm
            row = ix * ny
            for iy in range(iy0, iy1 + 1):
                if forb[row + iy]:
                    continue
                cy = y0 + (iy + 0.5) * grid_mm
                if math.hypot(cx - fx, cy - fy) < excl:
                    forb[row + iy] = 1
    return forb


def _deburr_mask(
    mask: bytearray, tie_cells: set[tuple[int, int]], nx: int, ny: int
) -> None:
    protected = set(tie_cells)
    for tx, ty in tie_cells:
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            if 0 <= tx + dx < nx and 0 <= ty + dy < ny:
                protected.add((tx + dx, ty + dy))
    for _ in range(2):
        drop: list[int] = []
        for ix in range(nx):
            row = ix * ny
            for iy in range(ny):
                idx = row + iy
                if not mask[idx] or (ix, iy) in protected:
                    continue
                nbrs = 0
                if ix > 0 and mask[(ix - 1) * ny + iy]:
                    nbrs += 1
                if ix + 1 < nx and mask[(ix + 1) * ny + iy]:
                    nbrs += 1
                if iy > 0 and mask[row + iy - 1]:
                    nbrs += 1
                if iy + 1 < ny and mask[row + iy + 1]:
                    nbrs += 1
                if nbrs <= 1:
                    drop.append(idx)
        if not drop:
            break
        for idx in drop:
            mask[idx] = 0


def _connected_components(mask: bytearray, nx: int, ny: int) -> list[set[tuple[int, int]]]:
    visited = bytearray(nx * ny)
    comps: list[set[tuple[int, int]]] = []
    for ix in range(nx):
        for iy in range(ny):
            start_i = ix * ny + iy
            if not mask[start_i] or visited[start_i]:
                continue
            comp: set[tuple[int, int]] = set()
            q: deque[tuple[int, int]] = deque([(ix, iy)])
            visited[start_i] = 1
            while q:
                cx, cy = q.popleft()
                comp.add((cx, cy))
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    ax, ay = cx + dx, cy + dy
                    if 0 <= ax < nx and 0 <= ay < ny:
                        ai = ax * ny + ay
                        if mask[ai] and not visited[ai]:
                            visited[ai] = 1
                            q.append((ax, ay))
            comps.append(comp)
    return comps


def _bridge_components(
    mask: bytearray,
    comps: list[set[tuple[int, int]]],
    forb: bytearray,
    claimed: bytearray,
    nx: int,
    ny: int,
) -> tuple[list[set[tuple[int, int]]], bool]:
    if len(comps) <= 1:
        return comps, False
    bridged = False
    remaining = list(comps[1:])
    main_comp = set(comps[0])
    while remaining:
        q: deque[tuple[int, int]] = deque(main_comp)
        parent: dict[tuple[int, int], tuple[int, int] | None] = {c: None for c in main_comp}
        target_map: dict[tuple[int, int], int] = {}
        for r_idx, rc in enumerate(remaining):
            for c in rc:
                target_map[c] = r_idx
        hit_cell: tuple[int, int] | None = None
        while q and hit_cell is None:
            cx, cy = q.popleft()
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                ax, ay = cx + dx, cy + dy
                if not (0 <= ax < nx and 0 <= ay < ny) or (ax, ay) in parent:
                    continue
                ai = ax * ny + ay
                if (ax, ay) in target_map:
                    parent[(ax, ay)] = (cx, cy)
                    hit_cell = (ax, ay)
                    break
                if forb[ai] or claimed[ai]:
                    continue
                parent[(ax, ay)] = (cx, cy)
                q.append((ax, ay))
        if hit_cell is None:
            return [main_comp, *remaining], bridged
        hit_idx = target_map[hit_cell]
        node: tuple[int, int] | None = hit_cell
        while node is not None:
            px, py = node
            mask[px * ny + py] = 1
            main_comp.add((px, py))
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                sx, sy = px + dx, py + dy
                if 0 <= sx < nx and 0 <= sy < ny:
                    si = sx * ny + sy
                    if not forb[si] and not claimed[si]:
                        mask[si] = 1
                        main_comp.add((sx, sy))
            node = parent[node]
        main_comp.update(remaining.pop(hit_idx))
        bridged = True
    return [main_comp], bridged


def _merge_collinear_orth(poly: list[list[float]]) -> list[list[float]]:
    if len(poly) < 3:
        return poly
    pts = [list(p) for p in poly]
    changed = True
    while changed and len(pts) >= 3:
        changed = False
        out: list[list[float]] = []
        n = len(pts)
        for i in range(n):
            a = pts[(i - 1) % n]
            b = pts[i]
            c = pts[(i + 1) % n]
            if math.hypot(b[0] - a[0], b[1] - a[1]) < 1e-6:
                changed = True
                continue
            cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
            if abs(cross) < 1e-6:
                changed = True
                continue
            out.append(b)
        pts = out
    return pts


def _signed_area(poly: list[list[float]]) -> float:
    n = len(poly)
    if n < 3:
        return 0.0
    return 0.5 * sum(poly[i][0] * poly[(i + 1) % n][1] - poly[(i + 1) % n][0] * poly[i][1] for i in range(n))


def _trace_outer_contour(
    comp: set[tuple[int, int]], x0: float, y0: float, grid_mm: float
) -> list[list[float]]:
    adj: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for ix, iy in comp:
        if (ix, iy - 1) not in comp:
            adj[(ix, iy)].append((ix + 1, iy))
        if (ix + 1, iy) not in comp:
            adj[(ix + 1, iy)].append((ix + 1, iy + 1))
        if (ix, iy + 1) not in comp:
            adj[(ix + 1, iy + 1)].append((ix, iy + 1))
        if (ix - 1, iy) not in comp:
            adj[(ix, iy + 1)].append((ix, iy))

    visited: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    best_poly: list[list[float]] = []
    best_area = -1.0
    for u, vs in list(adj.items()):
        for v0 in vs:
            if (u, v0) in visited:
                continue
            loop: list[tuple[int, int]] = [u]
            prev, cur = u, v0
            visited.add((prev, cur))
            for _ in range(len(comp) * 4 + 16):
                if cur == u:
                    break
                loop.append(cur)
                dx_in, dy_in = cur[0] - prev[0], cur[1] - prev[1]
                cands = [w for w in adj.get(cur, ()) if (cur, w) not in visited]
                if not cands:
                    break
                if len(cands) > 1:
                    cands.sort(key=lambda w: (-((w[0] - cur[0]) * dy_in - (w[1] - cur[1]) * dx_in), -((w[0] - cur[0]) * dx_in + (w[1] - cur[1]) * dy_in)))
                nxt = cands[0]
                visited.add((cur, nxt))
                prev, cur = cur, nxt
            if len(loop) >= 4:
                poly = [[_rf(x0 + gx * grid_mm), _rf(y0 + gy * grid_mm)] for gx, gy in loop]
                poly = _merge_collinear_orth(poly)
                area = abs(_signed_area(poly))
                if area > best_area:
                    best_area = area
                    best_poly = poly
    return best_poly


def _poly_is_simple(poly: list[list[float]]) -> bool:
    n = len(poly)
    if n < 4:
        return False
    boxes: list[tuple[float, float, float, float]] = []
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        if math.hypot(bx - ax, by - ay) < 1e-4:
            return False
        boxes.append((min(ax, bx) - 1e-6, min(ay, by) - 1e-6, max(ax, bx) + 1e-6, max(ay, by) + 1e-6))
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        minx1, miny1, maxx1, maxy1 = boxes[i]
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue
            minx2, miny2, maxx2, maxy2 = boxes[j]
            if maxx1 < minx2 or maxx2 < minx1 or maxy1 < miny2 or maxy2 < miny1:
                continue
            cx, cy = poly[j]
            dx, dy = poly[(j + 1) % n]
            if _segs_intersect_2d(ax, ay, bx, by, cx, cy, dx, dy):
                return False
    return True


def _poly_safe(
    poly: list[list[float]],
    own_pts: list[tuple[float, float, float]],
    foreign_pts: list[tuple[float, float, float]],
    bounds: tuple[float, float, float, float],
    margin: float = 0.25,
    *,
    sweep_box: tuple[float, float, float, float] | None = None,
    own_req: list[float] | None = None,
    for_req: list[float] | None = None,
) -> bool:
    x0, y0, x1, y1 = bounds
    for px, py in poly:
        if px < x0 - 1e-4 or px > x1 + 1e-4 or py < y0 - 1e-4 or py > y1 + 1e-4:
            return False
    if sweep_box is not None:
        sx0, sy0, sx1, sy1 = sweep_box
        pad = margin + 0.05
        for idx, (ox, oy, _) in enumerate(own_pts):
            if sx0 - pad <= ox <= sx1 + pad and sy0 - pad <= oy <= sy1 + pad:
                req = own_req[idx] if own_req is not None else (margin - 1e-4)
                if not _point_in_poly_2d(ox, oy, poly) or _min_dist_to_poly_edges_2d(ox, oy, poly) < req:
                    return False
        for idx, (fx, fy, _) in enumerate(foreign_pts):
            if sx0 - pad <= fx <= sx1 + pad and sy0 - pad <= fy <= sy1 + pad:
                req = for_req[idx] if for_req is not None else (margin - 1e-4)
                if _point_in_poly_2d(fx, fy, poly) or _min_dist_to_poly_edges_2d(fx, fy, poly) < req:
                    return False
    else:
        for idx, (ox, oy, _) in enumerate(own_pts):
            req = own_req[idx] if own_req is not None else (margin - 1e-4)
            if not _point_in_poly_2d(ox, oy, poly) or _min_dist_to_poly_edges_2d(ox, oy, poly) < req:
                return False
        for idx, (fx, fy, _) in enumerate(foreign_pts):
            req = for_req[idx] if for_req is not None else (margin - 1e-4)
            if _point_in_poly_2d(fx, fy, poly) or _min_dist_to_poly_edges_2d(fx, fy, poly) < req:
                return False
    return _poly_is_simple(poly)


def _simplify_orth_poly(
    poly: list[list[float]],
    own_pts: list[tuple[float, float, float]],
    foreign_pts: list[tuple[float, float, float]],
    bounds: tuple[float, float, float, float],
    max_verts: int = 30,
) -> list[list[float]]:
    cur = _merge_collinear_orth(poly)
    if len(cur) <= max_verts:
        return cur
    own_req = [max(0.0, min(0.55, _min_dist_to_poly_edges_2d(ox, oy, cur) - 1e-4)) for ox, oy, _ in own_pts]
    for_req = [max(0.10, min(0.24, _min_dist_to_poly_edges_2d(fx, fy, cur) - 1e-4)) for fx, fy, _ in foreign_pts]
    cur_area = abs(_signed_area(cur))
    while len(cur) > max_verts:
        n = len(cur)
        cands: list[tuple[float, tuple[float, float, float, float], list[list[float]]]] = []
        for i in range(n):
            p0, p1, p2, p3 = cur[(i - 1) % n], cur[i], cur[(i + 1) % n], cur[(i + 2) % n]
            is_v = abs(p1[0] - p2[0]) < 1e-5
            is_h = abs(p1[1] - p2[1]) < 1e-5
            if not (is_v or is_h):
                continue
            pts_pair: list[tuple[list[float], list[float]]] = []
            if is_v:
                pts_pair.append(([_rf(p0[0]), _rf(p1[1])], [_rf(p0[0]), _rf(p2[1])]))
                pts_pair.append(([_rf(p3[0]), _rf(p1[1])], [_rf(p3[0]), _rf(p2[1])]))
            else:
                pts_pair.append(([_rf(p1[0]), _rf(p0[1])], [_rf(p2[0]), _rf(p0[1])]))
                pts_pair.append(([_rf(p1[0]), _rf(p3[1])], [_rf(p2[0]), _rf(p3[1])]))
            for np1, np2 in pts_pair:
                cand_raw = list(cur)
                cand_raw[i] = np1
                cand_raw[(i + 1) % n] = np2
                cand = _merge_collinear_orth(cand_raw)
                if len(cand) >= n:
                    continue
                xs = (p1[0], p2[0], np1[0], np2[0])
                ys = (p1[1], p2[1], np1[1], np2[1])
                sbox = (min(xs), min(ys), max(xs), max(ys))
                da = abs(abs(_signed_area(cand)) - cur_area)
                cands.append((da, sbox, cand))
        cands.sort(key=lambda it: (it[0], len(it[2])))
        chosen: list[list[float]] | None = None
        for _da, sbox, cand in cands:
            if _poly_safe(cand, own_pts, foreign_pts, bounds, sweep_box=sbox, own_req=own_req, for_req=for_req):
                chosen = cand
                break
        if chosen is None:
            break
        cur = chosen
        cur_area = abs(_signed_area(cur))

    if len(cur) > max_verts and own_pts:
        ox0 = max(bounds[0], min(p[0] for p in own_pts) - 0.6)
        oy0 = max(bounds[1], min(p[1] for p in own_pts) - 0.6)
        ox1 = min(bounds[2], max(p[0] for p in own_pts) + 0.6)
        oy1 = min(bounds[3], max(p[1] for p in own_pts) + 0.6)
        rect = [[_rf(ox0), _rf(oy0)], [_rf(ox1), _rf(oy0)], [_rf(ox1), _rf(oy1)], [_rf(ox0), _rf(oy1)]]
        if _poly_safe(rect, own_pts, foreign_pts, bounds, own_req=own_req, for_req=for_req):
            return rect
    return cur


def _make_zone_ast(
    net: str,
    net_id: int,
    layer: str,
    pour_cfg: dict[str, Any],
    poly: list[list[float]],
) -> list[Any]:
    pts_node: list[Any] = ["pts", *(["xy", _rf(p[0]), _rf(p[1])] for p in poly)]
    return [
        "zone",
        ["net", net_id],
        ["net_name", QuotedStr(net)],
        ["layer", QuotedStr(layer)],
        ["uuid", new_uuid()],
        ["hatch", "edge", 0.5],
        ["priority", int(pour_cfg.get("priority", 2))],
        ["connect_pads", ["clearance", float(pour_cfg.get("clearance_mm") or 0.18)]],
        ["min_thickness", float(pour_cfg.get("min_thickness_mm") or 0.15)],
        ["filled_areas_thickness", "no"],
        [
            "fill",
            ["thermal_gap", float(pour_cfg.get("thermal_gap_mm") or 0.25)],
            ["thermal_bridge_width", float(pour_cfg.get("thermal_bridge_width_mm") or 0.25)],
        ],
        ["polygon", pts_node],
    ]


def _expand_narrow_cells(mask, grid, bounds, required_width, foreign_ties, clearance):
    """Offer one grid cell beside a narrow corridor. The refill remains authoritative."""
    x0, y0, nx, ny, step = grid
    if required_width <= step or step > 0.5:
        return
    minimum = math.ceil(required_width / step)
    forbidden, claimed = bounds
    candidates = set()
    for idx, occupied in enumerate(mask):
        if not occupied:
            continue
        x, y = divmod(idx, ny)
        for dx, dy in ((1, 0), (0, 1)):
            ends = []
            span = 1
            for sign in (-1, 1):
                ix, iy = x + sign * dx, y + sign * dy
                for _ in range(minimum - 1):
                    if not (0 <= ix < nx and 0 <= iy < ny) or not mask[ix * ny + iy]:
                        break
                    span += 1
                    ix, iy = ix + sign * dx, iy + sign * dy
                ends.append((ix, iy))
            if span >= minimum:
                continue
            # A wider island must not take area needed by a foreign tie or a keepout.
            for ix, iy in ends:
                if not (0 <= ix < nx and 0 <= iy < ny):
                    continue
                cell = ix * ny + iy
                if forbidden[cell] or claimed[cell]:
                    continue
                cx, cy = _cell_coords(x0, y0, ix, iy, step)
                if all(math.hypot(cx - vx, cy - vy) >= r + clearance + step / math.sqrt(2)
                       for vx, vy, r in foreign_ties):
                    candidates.add(cell)
    for cell in candidates:
        mask[cell] = 1


def _island_window(own_ties, x0, y0, nx, ny, grid_mm):
    return (
        max(0, int(math.floor((min(t[0] for t in own_ties) - 2.5 - x0) / grid_mm))),
        min(nx - 1, int(math.ceil((max(t[0] for t in own_ties) + 2.5 - x0) / grid_mm))),
        max(0, int(math.floor((min(t[1] for t in own_ties) - 2.5 - y0) / grid_mm))),
        min(ny - 1, int(math.ceil((max(t[1] for t in own_ties) + 2.5 - y0) / grid_mm))),
    )


def _process_layer_islands(
    layer: str,
    layer_pours: list[dict[str, Any]],
    contract: dict[str, Any],
    ctx: dict[str, Any],
    copper_layers: list[str],
    grid_mm: float, *, widen_corridors: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    board = contract.get("board") or {}
    ox, oy = (board.get("origin_mm") or [0.0, 0.0])[:2]
    bw, bh = float(board.get("width_mm") or 0.0), float(board.get("height_mm") or 0.0)
    x0, y0 = float(ox) + 0.5, float(oy) + 0.5
    x1, y1 = float(ox) + bw - 0.5, float(oy) + bh - 0.5
    bounds = (x0, y0, x1, y1)
    nx = max(1, int(round((x1 - x0) / grid_mm)))
    ny = max(1, int(round((y1 - y0) / grid_mm)))

    ties_by_net, world_pads_by_ref, sim_routes = _collect_layer_ties(ctx, layer, copper_layers)
    blocked = _build_blocked_mask(contract, layer, x0, y0, nx, ny, grid_mm)
    secondary = sorted(
        [p for p in layer_pours if p.get("auto_island") and not p.get("background")],
        key=lambda p: (-int(p.get("priority", 0)), str(p.get("net") or "")),
    )
    all_pour_nets = {str(p.get("net") or "") for p in layer_pours if p.get("net")}
    claimed = bytearray(nx * ny)
    islands_out: list[dict[str, Any]] = []
    warnings_out: list[dict[str, Any]] = []
    sim_pours = [dict(p) for p in layer_pours if not (p.get("auto_island") and not p.get("background"))]

    rail_widths = compute_rail_power_widths(contract) if widen_corridors else {}
    for pr in secondary:
        net = str(pr.get("net") or "")
        own_ties = list(ties_by_net.get(net) or ())
        if not own_ties:
            continue
        foreign_ties = [t for n, ts in ties_by_net.items() if n in all_pour_nets and n != net for t in ts]
        other_pour_ties = [(n, t) for n, ts in ties_by_net.items() if n in all_pour_nets and n != net for t in ts]
        clr = float(pr.get("clearance_mm") or 0.18)
        km = max(0.35, float(pr.get("keepout_margin_mm") or 0.35))
        forb = _compute_forbidden_mask(blocked, own_ties, foreign_ties, x0, y0, nx, ny, grid_mm, km + clr)

        ix0, ix1, iy0, iy1 = _island_window(own_ties, x0, y0, nx, ny, grid_mm)
        mask = bytearray(nx * ny)
        for ix in range(ix0, ix1 + 1):
            row = ix * ny
            for iy in range(iy0, iy1 + 1):
                idx = row + iy
                if forb[idx] or claimed[idx]:
                    continue
                cx, cy = _cell_coords(x0, y0, ix, iy, grid_mm)
                d_own = min(math.hypot(cx - ox_t, cy - oy_t) for ox_t, oy_t, _ in own_ties)
                d_oth = min((math.hypot(cx - tx, cy - ty) for _, (tx, ty, _) in other_pour_ties), default=1e9)
                if d_own <= 0.95 or d_own < d_oth - 1e-4:
                    mask[idx] = 1

        tie_cells: set[tuple[int, int]] = set()
        for ox_t, oy_t, _ in own_ties:
            tx = max(0, min(nx - 1, int(math.floor((ox_t - x0) / grid_mm))))
            ty = max(0, min(ny - 1, int(math.floor((oy_t - y0) / grid_mm))))
            tie_cells.add((tx, ty))
            if not claimed[tx * ny + ty] and not forb[tx * ny + ty]:
                mask[tx * ny + ty] = 1

        width = rail_widths.get(net, {}).get("inner_width_mm", 0.0)
        if width > grid_mm:
            near_ties = [tie for name, ties in ties_by_net.items() if name != net for tie in ties]
            _expand_narrow_cells(mask, (x0, y0, nx, ny, grid_mm), (forb, claimed), width, near_ties, clr)
        _deburr_mask(mask, tie_cells, nx, ny)
        raw_comps = _connected_components(mask, nx, ny)
        tie_comps = [c for c in raw_comps if c & tie_cells]
        if not tie_comps:
            continue
        final_comps, bridged = _bridge_components(mask, tie_comps, forb, claimed, nx, ny)
        if len(final_comps) >= 2:
            warnings_out.append({
                "code": "AUTO_ISLAND_SPLIT",
                "layer": layer,
                "net": net,
                "components": len(final_comps),
                "message": f"auto_island '{net}' on {layer} remains split into {len(final_comps)} disconnected components",
            })

        for comp in final_comps:
            for cx_i, cy_i in comp:
                claimed[cx_i * ny + cy_i] = 1
            comp_ties = [t for t in own_ties if (max(0, min(nx - 1, int(math.floor((t[0] - x0) / grid_mm)))), max(0, min(ny - 1, int(math.floor((t[1] - y0) / grid_mm))))) in comp]
            raw_poly = _trace_outer_contour(comp, x0, y0, grid_mm)
            if len(raw_poly) < 4:
                continue
            poly = _simplify_orth_poly(raw_poly, comp_ties or own_ties, foreign_ties, bounds, max_verts=30)
            islands_out.append({
                "layer": layer,
                "net": net,
                "priority": int(pr.get("priority", 2)),
                "vertices": len(poly),
                "points_mm": poly,
                "tie_count": len(comp_ties),
                "components": len(final_comps),
                "bridged": bridged,
                "pour_cfg": pr,
            })
            sim_p = dict(pr)
            sim_p["points_mm"] = poly
            sim_p["auto_island"] = False
            sim_p["priority"] = max(1, int(pr.get("priority", 2)))
            sim_pours.append(sim_p)

    sim_contract = {
        "board": board,
        "mounting_holes": contract.get("mounting_holes") or [],
        "routes": sim_routes,
        "pours": sim_pours,
    }
    pour_errs: list[dict[str, Any]] = []
    pour_warns: list[dict[str, Any]] = []
    check_pour_coverage_and_occlusion(sim_contract, pour_errs, pour_warns, world_pads_by_ref=world_pads_by_ref)
    return islands_out, warnings_out, pour_errs


def generate_auto_islands(
    pcb_root: list, contract: dict[str, Any], *, grid_mm: float = 0.5
) -> dict[str, Any]:
    """Generate orthogonal inner-layer split-power islands post-routing and inject `(zone ...)` nodes."""
    pours_by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pr in contract.get("pours") or ():
        pours_by_layer[str(pr.get("layer") or "B.Cu")].append(pr)

    target_layers = sorted(ly for ly, ps in pours_by_layer.items() if any(bool(p.get("auto_island")) for p in ps))
    if not target_layers:
        return {"layers": {}, "islands": [], "warnings": [], "val_pour_002_errors": []}

    ctx = extract_routing_context(pcb_root)
    net_to_id = dict(contract.get("net_to_id") or {})
    for nnode in find_all_sub(pcb_root, "net"):
        if len(nnode) >= 3:
            net_to_id[str(nnode[2])] = int(nnode[1])
    copper_layers = [str(ly) for ly in (ctx.get("copper_layers") or ())]
    if not copper_layers:
        n_ly = int((contract.get("board") or {}).get("layers") or 2)
        copper_layers = ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"] if n_ly == 6 else (
            ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"] if n_ly == 4 else ["F.Cu", "B.Cu"]
        )

    all_islands: list[dict[str, Any]] = []
    all_warnings: list[dict[str, Any]] = []
    all_pour_errs: list[dict[str, Any]] = []
    layers_summary: dict[str, Any] = {}
    replaced_keys: set[tuple[str, str]] = set()

    for ly in target_layers:
        isl, warns, errs = _process_layer_islands(ly, pours_by_layer[ly], contract, ctx, copper_layers, grid_mm)
        if errs and (contract.get("fab") or {}).get("rail_currents_a"):
            original = _process_layer_islands(
                ly, pours_by_layer[ly], contract, ctx, copper_layers, grid_mm, widen_corridors=False,
            )
            if len(original[2]) < len(errs):
                isl, warns, errs = original
        for item in isl:
            replaced_keys.add((item["net"], item["layer"]))
        layers_summary[ly] = {
            "count": len(isl),
            "nets": sorted({i["net"] for i in isl}),
            "max_vertices": max((i["vertices"] for i in isl), default=0),
            "val_pour_002_errors": len(errs),
        }
        all_islands.extend(isl)
        all_warnings.extend(warns)
        all_pour_errs.extend(errs)

    if replaced_keys:
        id_to_net = {v: k for k, v in net_to_id.items()}
        kept: list[Any] = []
        for node in pcb_root:
            if isinstance(node, list) and node and node[0] == "zone":
                nn = find_sub(node, "net_name")
                if nn and len(nn) >= 2:
                    znet = str(nn[1])
                else:
                    n_sub = find_sub(node, "net")
                    znet = resolve_net_name(n_sub[1], id_to_net) if (n_sub and len(n_sub) >= 2) else ""
                ly_n = find_sub(node, "layer")
                zly = str(ly_n[1]) if (ly_n and len(ly_n) >= 2) else ""
                if (znet, zly) in replaced_keys:
                    continue
            kept.append(node)
        pcb_root[:] = kept
        for item in all_islands:
            pcb_root.append(
                _make_zone_ast(item["net"], net_to_id.get(item["net"], 0), item["layer"], item["pour_cfg"], item["points_mm"])
            )

    clean_islands = [{k: v for k, v in item.items() if k != "pour_cfg"} for item in all_islands]
    return {
        "layers": layers_summary,
        "islands": clean_islands,
        "warnings": all_warnings,
        "val_pour_002_errors": all_pour_errs,
    }


__all__ = ["generate_auto_islands"]
