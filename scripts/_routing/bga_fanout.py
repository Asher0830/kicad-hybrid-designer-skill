"""Native BGA dog-bone / inner-ring escape / optional 6L+ via-in-pad fanout engine (stdlib only)."""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from typing import Any

if __package__ == "scripts._routing":
    from .._scaffold.contract import MAX_BGA_BALLS
    from .._sexp import is_gnd_name
else:
    from _scaffold.contract import MAX_BGA_BALLS
    from _sexp import is_gnd_name

MIN_BGA_PITCH_MM = 0.80
MAX_BGA_PITCH_MM = 1.27
_BGA_FP_HINTS = ("BGA", "FTG", "FBGA", "TFBGA", "LFBGA", "CSG", "PBGA")


def _rf(val: float) -> float:
    return round(float(val), 4)


def _cluster_coords(values: list[float], tol: float = 0.06) -> list[float]:
    if not values:
        return []
    vals = sorted(values)
    clusters: list[list[float]] = [[vals[0]]]
    for v in vals[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _nearest_index(coords: list[float], target: float) -> int:
    best_i = 0
    best_d = abs(coords[0] - target)
    for i, c in enumerate(coords[1:], 1):
        d = abs(c - target)
        if d < best_d:
            best_d = d
            best_i = i
    return best_i


def _regular_pitch(coords: list[float]) -> tuple[float | None, float]:
    if len(coords) < 4:
        return None, 0.0
    diffs = [coords[i + 1] - coords[i] for i in range(len(coords) - 1)]
    med = float(statistics.median(diffs))
    if med <= 0.1:
        return None, 0.0
    inliers = sum(1 for d in diffs if abs(d - med) <= 0.08)
    return med, inliers / len(diffs)


def _classify_bga_balls(
    router: Any,
    smd_pads: list[dict[str, Any]],
    xs: list[float],
    ys: list[float],
) -> list[dict[str, Any]]:
    nx, ny = len(xs), len(ys)
    cx, cy = 0.5 * (xs[0] + xs[-1]), 0.5 * (ys[0] + ys[-1])
    balls: list[dict[str, Any]] = []
    for p in smd_pads:
        net = str(p.get("net") or "").strip()
        if not net:
            continue
        ix = _nearest_index(xs, float(p["x"]))
        iy = _nearest_index(ys, float(p["y"]))
        ring_idx = min(ix, nx - 1 - ix, iy, ny - 1 - iy)
        qx = -1 if float(p["x"]) < cx - 1e-4 else 1
        qy = -1 if float(p["y"]) < cy - 1e-4 else 1
        ncs = {c.upper() for c in router.rules.net_classes(net)}
        gnd_flag = is_gnd_name(net)
        pwr_flag = gnd_flag or ("POWER" in ncs)
        is_hs = (net in router.hs_nets) or bool(ncs & {"HS_CLK", "SPI"}) or (net in router.diff_net_to_pair)
        balls.append(
            {
                "pad": p,
                "net": net,
                "ix": ix,
                "iy": iy,
                "ring_idx": ring_idx,
                "quad_x": qx,
                "quad_y": qy,
                "is_gnd": gnd_flag,
                "is_power": pwr_flag,
                "is_hs": is_hs,
                "is_diff": net in router.diff_net_to_pair,
            }
        )
    return balls


def detect_bga_packages(router: Any) -> list[dict[str, Any]]:
    """Detect regular 2D SMD BGA ball arrays and enforce v0.7.0 capability bounds."""
    pads_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in router.pads:
        if p.get("ptype") == "smd":
            pads_by_ref[str(p.get("ref") or "")].append(p)

    results: list[dict[str, Any]] = []
    for ref in sorted(pads_by_ref):
        smd_pads = pads_by_ref[ref]
        if len(smd_pads) < 16:
            continue
        xs = _cluster_coords([float(p["x"]) for p in smd_pads])
        ys = _cluster_coords([float(p["y"]) for p in smd_pads])
        px, frac_x = _regular_pitch(xs)
        py, frac_y = _regular_pitch(ys)
        if px is None or py is None or frac_x < 0.80 or frac_y < 0.80 or abs(px - py) > 0.10:
            continue
        fp_info = router.fp_info.get(ref) or {}
        fp_name = str(fp_info.get("footprint") or "").upper()
        grid_fill = len(smd_pads) / float(len(xs) * len(ys))
        if grid_fill < 0.60 and not any(tok in fp_name for tok in _BGA_FP_HINTS):
            continue

        pitch_mm = round(0.5 * (px + py), 4)
        ball_count = len(smd_pads)
        if pitch_mm < MIN_BGA_PITCH_MM - 1e-4 or pitch_mm > MAX_BGA_PITCH_MM + 1e-4:
            results.append(
                {
                    "ref": ref,
                    "supported": False,
                    "ball_count": ball_count,
                    "pitch_mm": pitch_mm,
                    "reason": (
                        f"BGA pitch {pitch_mm:.3f} mm outside supported range "
                        f"[{MIN_BGA_PITCH_MM:.2f}, {MAX_BGA_PITCH_MM:.2f}] mm"
                    ),
                }
            )
            continue
        if ball_count > MAX_BGA_BALLS:
            results.append(
                {
                    "ref": ref,
                    "supported": False,
                    "ball_count": ball_count,
                    "pitch_mm": pitch_mm,
                    "reason": f"BGA ball count {ball_count} exceeds limit {MAX_BGA_BALLS}",
                }
            )
            continue

        pad_layer = smd_pads[0]["layers"][0] if smd_pads[0].get("layers") else "F.Cu"
        cb = fp_info.get("courtyard_bbox")
        if cb is not None and len(cb) == 4:
            bbox = (float(cb[0]), float(cb[1]), float(cb[2]), float(cb[3]))
        else:
            gx0, gy0, gx1, gy1 = xs[0], ys[0], xs[-1], ys[-1]
            gw, gh = gx1 - gx0, gy1 - gy0
            best_cb = None
            best_area = 1e18
            for fp_ly, cx0, cy0, cx1, cy1 in getattr(router, "fp_courtyards", ()):
                if fp_ly != pad_layer:
                    continue
                if cx0 <= gx0 and cy0 <= gy0 and cx1 >= gx1 and cy1 >= gy1:
                    if (cx1 - cx0) <= gw + 6.0 and (cy1 - cy0) <= gh + 6.0:
                        area = (cx1 - cx0) * (cy1 - cy0)
                        if area < best_area:
                            best_area = area
                            best_cb = (float(cx0), float(cy0), float(cx1), float(cy1))
            bbox = best_cb if best_cb is not None else (gx0 - pitch_mm, gy0 - pitch_mm, gx1 + pitch_mm, gy1 + pitch_mm)

        results.append(
            {
                "ref": ref,
                "supported": True,
                "ball_count": ball_count,
                "pitch_mm": pitch_mm,
                "nx": len(xs),
                "ny": len(ys),
                "cx": 0.5 * (xs[0] + xs[-1]),
                "cy": 0.5 * (ys[0] + ys[-1]),
                "grid_bounds": (xs[0], ys[0], xs[-1], ys[-1]),
                "pad_layer": pad_layer,
                "bbox": bbox,
                "balls": _classify_bga_balls(router, smd_pads, xs, ys),
            }
        )
    return results


def _projects_outside_diff_edge(
    vx: float,
    vy: float,
    grid_bounds: tuple[float, float, float, float] | None,
    diff_edges: set[str] | None,
) -> int:
    if not grid_bounds or not diff_edges:
        return 0
    gx0, gy0, gx1, gy1 = grid_bounds
    if "W" in diff_edges and vx < gx0 - 0.1:
        return 1
    if "E" in diff_edges and vx > gx1 + 0.1:
        return 1
    if "N" in diff_edges and vy < gy0 - 0.1:
        return 1
    if "S" in diff_edges and vy > gy1 + 0.1:
        return 1
    return 0


def _dogbone_offsets(
    qx: int,
    qy: int,
    pitch: float,
    px: float = 0.0,
    py: float = 0.0,
    avoid_signals: list[tuple[float, float, bool]] | None = None,
    avoid_radius: float = 1.1,
    *,
    grid_bounds: tuple[float, float, float, float] | None = None,
    diff_edges: set[str] | None = None,
    diff_sigs: list[tuple[float, float]] | None = None,
) -> list[tuple[float, float]]:
    half = 0.5 * pitch
    cands = [
        (qx * half, qy * half),
        (qx * half, -qy * half),
        (-qx * half, qy * half),
        (-qx * half, -qy * half),
    ]
    if not avoid_signals and not diff_edges and not diff_sigs:
        return [(_rf(dx), _rf(dy)) for dx, dy in cands]

    sigs = avoid_signals or []
    dsigs = diff_sigs or []

    def _score(idx_off: tuple[int, tuple[float, float]]) -> tuple[int, int, int, int, int]:
        idx, (dx, dy) = idx_off
        vx, vy = px + dx, py + dy
        proj_diff = _projects_outside_diff_edge(vx, vy, grid_bounds, diff_edges)
        diff_near = sum(1 for sx, sy in dsigs if math.hypot(vx - sx, vy - sy) <= 1.75)
        hs_hits = sum(1 for sx, sy, is_hs in sigs if is_hs and math.hypot(vx - sx, vy - sy) <= avoid_radius)
        sig_hits = sum(1 for sx, sy, _ in sigs if math.hypot(vx - sx, vy - sy) <= avoid_radius)
        return (proj_diff, diff_near, hs_hits, sig_hits, 0 if idx == 0 else 1)

    return [(_rf(dx), _rf(dy)) for _, (dx, dy) in sorted(enumerate(cands), key=_score)]


def _pick_inner_escape_layers(router: Any, pad_layer: str) -> list[str]:
    preferred = [ly for ly in router.signal_layers if ly != pad_layer and ly not in ("F.Cu", "B.Cu")]
    if "B.Cu" in router.signal_layers and pad_layer != "B.Cu":
        preferred.append("B.Cu")
    if not preferred:
        preferred = [ly for ly in router.signal_layers if ly != pad_layer]
    return preferred or [pad_layer]


def _try_place_ball_via(
    router: Any,
    ball: dict[str, Any],
    pitch: float,
    pad_layer: str,
    w_stub: float,
    *,
    allow_vip: bool,
    target_layer: str,
    avoid_signals: list[tuple[float, float, bool]] | None = None,
    grid_bounds: tuple[float, float, float, float] | None = None,
    diff_edges: set[str] | None = None,
    diff_sigs: list[tuple[float, float]] | None = None,
) -> tuple[float, float, bool] | None:
    pad = ball["pad"]
    net = ball["net"]
    px, py = float(pad["x"]), float(pad["y"])
    hw_stub = 0.5 * w_stub
    if allow_vip and router.point_ok(net, target_layer, px, py, hw_stub, is_via=True, allow_ep_pad=pad, stub_mode=True):
        router.vip_pad_ids.add(id(pad))
        router._static_via_grid = None
        router.commit_polyline(net, pad_layer, [(px, py)], w_stub, vias=[(px, py)], role="fanout")
        return (px, py, True)

    ignore_ids = {id(pad)}
    avoid_r = float(router.via_size) + 0.65
    for dx, dy in _dogbone_offsets(
        ball["quad_x"], ball["quad_y"], pitch, px, py, avoid_signals, avoid_r,
        grid_bounds=grid_bounds, diff_edges=diff_edges, diff_sigs=diff_sigs,
    ):
        vx, vy = _rf(px + dx), _rf(py + dy)
        if not router.point_ok(net, target_layer, vx, vy, hw_stub, is_via=True, stub_mode=True):
            continue
        if not router.seg_ok(net, pad_layer, px, py, vx, vy, hw_stub, stub_mode=True, ignore_pad_ids=ignore_ids):
            continue
        router.commit_polyline(net, pad_layer, [(px, py), (vx, vy)], w_stub, vias=[(vx, vy)], role="fanout")
        return (vx, vy, False)
    return None


def _escape_directions(
    router: Any, net: str, ref: str, vx: float, vy: float, cx: float, cy: float
) -> list[tuple[int, int]]:
    partners = [p for p in (router.net_pads.get(net) or ()) if str(p.get("ref") or "") != ref]
    if partners:
        tx = sum(float(p["x"]) for p in partners) / len(partners)
        ty = sum(float(p["y"]) for p in partners) / len(partners)
        dx, dy = tx - vx, ty - vy
    else:
        dx, dy = vx - cx, vy - cy
    sx = 1 if dx >= 0 else -1
    sy = 1 if dy >= 0 else -1
    if abs(dx) >= abs(dy):
        return [(sx, 0), (0, sy), (0, -sy), (-sx, 0)]
    return [(0, sy), (sx, 0), (-sx, 0), (0, -sy)]


def _collapse_collinear(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if len(pts) <= 2:
        return list(pts)
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        ax, ay = out[-1]
        bx, by = pts[i]
        cx, cy = pts[i + 1]
        if math.hypot(bx - ax, by - ay) < 1e-5:
            continue
        cross = (bx - ax) * (cy - by) - (by - ay) * (cx - bx)
        dot = (bx - ax) * (cx - bx) + (by - ay) * (cy - by)
        if abs(cross) < 1e-6 and dot >= 0.0:
            continue
        out.append((bx, by))
    if math.hypot(pts[-1][0] - out[-1][0], pts[-1][1] - out[-1][1]) > 1e-5:
        out.append(pts[-1])
    return out


def _chamfer_90deg_poly(pts: list[tuple[float, float]], chamfer: float = 0.25) -> list[tuple[float, float]]:
    clean = _collapse_collinear(pts)
    if len(clean) <= 2:
        return clean
    out = [clean[0]]
    for i in range(1, len(clean) - 1):
        ax, ay = out[-1]
        bx, by = clean[i]
        cx, cy = clean[i + 1]
        l1 = math.hypot(bx - ax, by - ay)
        l2 = math.hypot(cx - bx, cy - by)
        if l1 < 1e-5 or l2 < 1e-5:
            continue
        ux1, uy1 = (bx - ax) / l1, (by - ay) / l1
        ux2, uy2 = (cx - bx) / l2, (cy - by) / l2
        dot = ux1 * ux2 + uy1 * uy2
        if abs(dot) < 0.15:
            c = min(chamfer, 0.42 * l1, 0.42 * l2)
            if c >= 0.05:
                out.append((_rf(bx - ux1 * c), _rf(by - uy1 * c)))
                out.append((_rf(bx + ux2 * c), _rf(by + uy2 * c)))
                continue
        out.append((bx, by))
    out.append(clean[-1])
    return _collapse_collinear(out)


def _exits_avoided_edge(
    cx: float,
    cy: float,
    bbox: tuple[float, float, float, float],
    avoid_exit_edges: set[str] | None,
    margin: float,
) -> bool:
    if not avoid_exit_edges:
        return False
    bx0, by0, bx1, by1 = bbox
    if "W" in avoid_exit_edges and cx < bx0 - margin:
        return True
    if "E" in avoid_exit_edges and cx > bx1 + margin:
        return True
    if "N" in avoid_exit_edges and cy < by0 - margin:
        return True
    if "S" in avoid_exit_edges and cy > by1 + margin:
        return True
    return False


def _walk_outer_corridor(
    router: Any,
    net: str,
    layer: str,
    start: tuple[float, float],
    dir_xy: tuple[int, int],
    bbox: tuple[float, float, float, float],
    w_sig: float,
    *,
    ignore_ids: set[int] | None = None,
    allow_via_to: str | None = None,
    avoid_exit_edges: set[str] | None = None,
) -> tuple[list[tuple[float, float]], tuple[float, float] | None, bool]:
    hw = 0.5 * w_sig
    dx, dy = dir_xy
    step = 0.5
    bx0, by0, bx1, by1 = bbox
    margin = 1.0
    pts: list[tuple[float, float]] = [start]
    cx, cy = start
    ign = ignore_ids or set()
    for _ in range(44):
        nx, ny = _rf(cx + dx * step), _rf(cy + dy * step)
        inside = bx0 <= nx <= bx1 and by0 <= ny <= by1
        if not router.seg_ok(net, layer, cx, cy, nx, ny, hw, stub_mode=inside, ignore_pad_ids=ign):
            break
        pts.append((nx, ny))
        cx, cy = nx, ny
        if cx < bx0 - margin or cx > bx1 + margin or cy < by0 - margin or cy > by1 + margin:
            if _exits_avoided_edge(cx, cy, bbox, avoid_exit_edges, margin):
                return pts, None, False
            return pts, None, True
        if allow_via_to and router.point_ok(net, allow_via_to, cx, cy, hw, is_via=True, stub_mode=True):
            return pts, (cx, cy), True
    return pts, None, False


def _bfs_bga_escape(
    router: Any,
    net: str,
    layer: str,
    starts: list[tuple[float, float]],
    step_mm: float,
    bbox: tuple[float, float, float, float],
    w_sig: float,
    dirs: list[tuple[int, int]],
    *,
    ignore_ids: set[int] | None = None,
    allow_via_to: str | None = None,
    avoid_exit_edges: set[str] | None = None,
    max_pops: int = 450,
) -> tuple[list[tuple[float, float]], tuple[float, float] | None, bool]:
    from collections import deque

    if not starts:
        return [], None, False
    hw = 0.5 * w_sig
    bx0, by0, bx1, by1 = bbox
    ign = ignore_ids or set()
    s0 = starts[0]
    q: deque[tuple[int, int]] = deque()
    parent: dict[tuple[int, int], tuple[int, int] | None] = {}
    for sx, sy in starts:
        key = (int(round((sx - s0[0]) / step_mm)), int(round((sy - s0[1]) / step_mm)))
        if key not in parent:
            parent[key] = None
            q.append(key)

    def _xy(k: tuple[int, int]) -> tuple[float, float]:
        return (_rf(s0[0] + k[0] * step_mm), _rf(s0[1] + k[1] * step_mm))

    step_dirs = list(dirs)
    if step_mm < 0.45:
        for ddiag in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
            if ddiag not in step_dirs:
                step_dirs.append(ddiag)
    pops = 0
    while q and pops < max_pops:
        cur = q.popleft()
        pops += 1
        cx, cy = _xy(cur)
        for dx, dy in step_dirs:
            nxt = (cur[0] + dx, cur[1] + dy)
            if nxt in parent:
                continue
            nx, ny = _xy(nxt)
            if nx < bx0 - 1.5 or nx > bx1 + 1.5 or ny < by0 - 1.5 or ny > by1 + 1.5:
                continue
            inside = (bx0 <= nx <= bx1 and by0 <= ny <= by1) or (bx0 <= cx <= bx1 and by0 <= cy <= by1)
            if not router.seg_ok(net, layer, cx, cy, nx, ny, hw, stub_mode=inside, ignore_pad_ids=ign):
                continue
            parent[nxt] = cur
            is_exit = nx < bx0 - 0.8 or nx > bx1 + 0.8 or ny < by0 - 0.8 or ny > by1 + 0.8
            if is_exit and _exits_avoided_edge(nx, ny, bbox, avoid_exit_edges, 0.8):
                is_exit = False
            via_hit = bool(allow_via_to and router.point_ok(net, allow_via_to, nx, ny, hw, is_via=True, stub_mode=True))
            if is_exit or via_hit:
                raw: list[tuple[float, float]] = []
                node: tuple[int, int] | None = nxt
                while node is not None:
                    raw.append(_xy(node))
                    node = parent[node]
                raw.reverse()
                for c_try in (min(0.25, 0.4 * step_mm), 0.20, 0.14):
                    ch = _chamfer_90deg_poly(raw, chamfer=c_try)
                    if all(
                        router.seg_ok(
                            net, layer, a[0], a[1], b[0], b[1], hw,
                            stub_mode=((bx0 <= a[0] <= bx1 and by0 <= a[1] <= by1) or (bx0 <= b[0] <= bx1 and by0 <= b[1] <= by1)),
                            ignore_pad_ids=ign,
                        )
                        for a, b in zip(ch, ch[1:])
                    ):
                        return ch, ((nx, ny) if (via_hit and not is_exit) else None), True
                continue
            q.append(nxt)
    return [], None, False


def _register_bga_escape_anchor(
    router: Any,
    net: str,
    layer: str,
    ax: float,
    ay: float,
    dir_xy: tuple[float, float] | None = None,
) -> None:
    router.bga_escape_anchors[net].append((layer, ax, ay))
    if dir_xy is not None:
        dx, dy = float(dir_xy[0]), float(dir_xy[1])
        dlen = math.hypot(dx, dy)
        if dlen > 1e-6:
            ux, uy = dx / dlen, dy / dlen
            bx, by = _rf(ax + ux * 2.4), _rf(ay + uy * 2.4)
            ray_out = (layer, net, ax, ay, bx, by, False)
            bins = router.fp_corridor_bins
            for gx in range(int((min(ax, bx) - 1.0) // 2), int((max(ax, bx) + 1.0) // 2) + 1):
                for gy in range(int((min(ay, by) - 1.0) // 2), int((max(ay, by) + 1.0) // 2) + 1):
                    bins[(gx, gy)].append(ray_out)
    router._static_via_grid = None


def _try_fcu_interball_escape(
    router: Any,
    ball: dict[str, Any],
    pitch: float,
    pad_layer: str,
    esc_ly: str,
    bbox: tuple[float, float, float, float],
    dirs: list[tuple[int, int]],
    w_sig: float,
    *,
    avoid_exit_edges: set[str] | None = None,
) -> tuple[float, float, bool] | None:
    """Walk 45 deg into an open inter-ball lane on F.Cu until clearing the BGA or finding a via site."""
    pad = ball["pad"]
    net = ball["net"]
    px, py = float(pad["x"]), float(pad["y"])
    hw = 0.5 * w_sig
    half = 0.5 * pitch
    ign = {id(pad)}
    valid_starts: list[tuple[float, float]] = []
    for dir_xy in dirs:
        dx, dy = dir_xy
        for s_side in (1.0, -1.0):
            lx = _rf(px + (dx * half if dx != 0 else s_side * half))
            ly = _rf(py + (s_side * half if dx != 0 else dy * half))
            if not router.seg_ok(net, pad_layer, px, py, lx, ly, hw, stub_mode=True, ignore_pad_ids=ign):
                continue
            if (lx, ly) not in valid_starts:
                valid_starts.append((lx, ly))
            pts, via_xy, reached = _walk_outer_corridor(
                router, net, pad_layer, (lx, ly), dir_xy, bbox, w_sig,
                ignore_ids=ign, allow_via_to=esc_ly, avoid_exit_edges=avoid_exit_edges,
            )
            if reached:
                full = [(px, py), *pts]
                if via_xy is not None:
                    router.commit_polyline(net, pad_layer, full, w_sig, vias=[via_xy], role="fanout")
                    return (via_xy[0], via_xy[1], True)
                router.commit_polyline(net, pad_layer, full, w_sig, role="fanout")
                _register_bga_escape_anchor(router, net, pad_layer, full[-1][0], full[-1][1], dir_xy=dir_xy)
                return (full[-1][0], full[-1][1], False)

    if valid_starts:
        pts, via_xy, reached = _bfs_bga_escape(
            router, net, pad_layer, valid_starts, pitch, bbox, w_sig, dirs,
            ignore_ids=ign, allow_via_to=esc_ly, avoid_exit_edges=avoid_exit_edges,
        )
        if reached and pts:
            full = [(px, py), *pts]
            if via_xy is not None:
                router.commit_polyline(net, pad_layer, full, w_sig, vias=[via_xy], role="fanout")
                return (via_xy[0], via_xy[1], True)
            router.commit_polyline(net, pad_layer, full, w_sig, role="fanout")
            end_dir = (full[-1][0] - full[-2][0], full[-1][1] - full[-2][1]) if len(full) >= 2 else None
            _register_bga_escape_anchor(router, net, pad_layer, full[-1][0], full[-1][1], dir_xy=end_dir)
            return (full[-1][0], full[-1][1], False)
    return None


def _opposite_edge_of(dxy: tuple[int, int]) -> str:
    return {(0, -1): "S", (0, 1): "N", (-1, 0): "E", (1, 0): "W"}.get(dxy, "")


def _dir_to_edge(dxy: tuple[int, int]) -> str:
    return {(0, -1): "N", (0, 1): "S", (-1, 0): "W", (1, 0): "E"}.get(dxy, "")


def _length_group_priority_nets(router: Any) -> tuple[set[str], set[str]]:
    all_nets: set[str] = set()
    prio_nets: set[str] = set()
    for group in (getattr(router, "contract", None) or {}).get("length_groups") or ():
        if not isinstance(group, dict):
            continue
        ref_net = str(group.get("reference_net") or "").strip()
        members = {str(m or "").strip() for m in (group.get("members") or ()) if str(m or "").strip()}
        if ref_net:
            all_nets.add(ref_net)
            prio_nets.add(ref_net)
            for sfx, opp in (("_P", "_N"), ("_N", "_P"), ("+", "-"), ("-", "+")):
                if ref_net.endswith(sfx):
                    comp = ref_net[: -len(sfx)] + opp
                    if comp in members:
                        prio_nets.add(comp)
                    break
        all_nets.update(members)
    return all_nets, prio_nets


def _length_group_nets(router: Any) -> set[str]:
    return _length_group_priority_nets(router)[0]


def _corner_quadrant_dir(
    vx: float,
    vy: float,
    d0: tuple[int, int],
    bbox: tuple[float, float, float, float],
    pitch: float,
    eff_avoid: set[str] | None,
) -> tuple[int, int] | None:
    bx0, by0, bx1, by1 = bbox
    bw, bh = bx1 - bx0, by1 - by0
    if min(bw, bh) < 10.0 * pitch or max(bw, bh) > 1.3 * min(bw, bh) or d0 == (0, 0):
        return None
    if d0[0] != 0:
        d_prim = (vx - bx0) if d0[0] < 0 else (bx1 - vx)
        d_n, d_s = vy - by0, by1 - vy
        perp_dir, d_perp, perp_edge = ((0, -1), d_n, "N") if d_n <= d_s else ((0, 1), d_s, "S")
    else:
        d_prim = (vy - by0) if d0[1] < 0 else (by1 - vy)
        d_w, d_e = vx - bx0, bx1 - vx
        perp_dir, d_perp, perp_edge = ((-1, 0), d_w, "W") if d_w <= d_e else ((1, 0), d_e, "E")
    if d_perp <= d_prim + 0.05 and d_perp <= 3.6 * pitch and perp_edge not in (eff_avoid or ()):
        return perp_dir
    return None


def _edge_blocked_by_diff(
    edge: str,
    px: float,
    py: float,
    diff_edges: set[str],
    diff_sigs: list[tuple[float, float]] | None,
    pitch: float,
) -> bool:
    if edge not in diff_edges:
        return False
    if diff_sigs is None:
        return True
    return any(math.hypot(px - sx, py - sy) <= 1.15 * pitch for sx, sy in diff_sigs)


def _commit_bfs_escape(
    router: Any,
    net: str,
    esc_layer: str,
    bfs_pts: list[tuple[float, float]],
    w_sig: float,
) -> None:
    router.commit_polyline(net, esc_layer, bfs_pts, w_sig, role="fanout")
    bdir = (bfs_pts[-1][0] - bfs_pts[-2][0], bfs_pts[-1][1] - bfs_pts[-2][1])
    _register_bga_escape_anchor(router, net, esc_layer, bfs_pts[-1][0], bfs_pts[-1][1], dir_xy=bdir)


def _route_inner_escape_stub(
    router: Any,
    net: str,
    esc_layer: str,
    vx: float,
    vy: float,
    dirs: list[tuple[int, int]],
    bbox: tuple[float, float, float, float],
    w_sig: float,
    pitch: float = 1.0,
    *,
    avoid_exit_edges: set[str] | None = None,
    pad_layer: str = "F.Cu",
) -> bool:
    eff_avoid = avoid_exit_edges if esc_layer == pad_layer else None
    d0 = dirs[0] if dirs else (0, 0)
    bx0, by0, bx1, by1 = bbox
    bw, bh = bx1 - bx0, by1 - by0
    in_lg = net in _length_group_nets(router)
    far_long_back = (not in_lg) and (
        (d0[0] != 0 and bh > 1.3 * bw and (vx - 0.5 * (bx0 + bx1)) * d0[0] < -0.25 * pitch)
        or (d0[1] != 0 and bw > 1.3 * bh and (vy - 0.5 * (by0 + by1)) * d0[1] < -0.25 * pitch)
    )
    if far_long_back:
        eff_dirs = [(-d0[0], -d0[1]), *(d for d in dirs if d != (-d0[0], -d0[1]))]
    else:
        qdir = None if in_lg else _corner_quadrant_dir(vx, vy, d0, bbox, pitch, avoid_exit_edges)
        if qdir not in dirs[:2]:
            qdir = None
        eff_dirs = [qdir, *(d for d in dirs if d != qdir)] if qdir is not None else list(dirs)
    first_walks = eff_dirs[:1] if (in_lg and not far_long_back) else eff_dirs[:2]
    for dxy in first_walks:
        pts, _, exited = _walk_outer_corridor(
            router, net, esc_layer, (vx, vy), dxy, bbox, w_sig, avoid_exit_edges=eff_avoid
        )
        if exited:
            router.commit_polyline(net, esc_layer, pts, w_sig, role="fanout")
            _register_bga_escape_anchor(router, net, esc_layer, pts[-1][0], pts[-1][1], dir_xy=dxy)
            return True
    opp_edge = "" if far_long_back else (_opposite_edge_of(d0) if dirs else "")
    pref_pops = 2000 if pitch < 0.95 else 900
    fallback_pops = 1200 if pitch < 0.95 else 450
    prim_edge = _opposite_edge_of((-d0[0], -d0[1])) if dirs else ""
    if in_lg and not far_long_back and prim_edge and prim_edge not in (eff_avoid or ()):
        prim_avoid = set(eff_avoid or ()) | ({"N", "S", "E", "W"} - {prim_edge})
        bfs_pts, _, exited = _bfs_bga_escape(
            router, net, esc_layer, [(vx, vy)], max(0.4, 0.5 * pitch), bbox, w_sig, eff_dirs,
            avoid_exit_edges=prim_avoid, max_pops=pref_pops,
        )
        if exited and len(bfs_pts) >= 2:
            _commit_bfs_escape(router, net, esc_layer, bfs_pts, w_sig)
            return True
    if in_lg and not far_long_back:
        for dxy in eff_dirs[1:2]:
            pts, _, exited = _walk_outer_corridor(
                router, net, esc_layer, (vx, vy), dxy, bbox, w_sig, avoid_exit_edges=eff_avoid
            )
            if exited:
                router.commit_polyline(net, esc_layer, pts, w_sig, role="fanout")
                _register_bga_escape_anchor(router, net, esc_layer, pts[-1][0], pts[-1][1], dir_xy=dxy)
                return True
    quad_edges = {
        e for e in (_dir_to_edge(eff_dirs[0]), _dir_to_edge(eff_dirs[1]))
        if e and e not in (eff_avoid or ())
    } if len(eff_dirs) >= 2 else set()
    if not far_long_back and quad_edges:
        quad_avoid = set(eff_avoid or ()) | ({"N", "S", "E", "W"} - quad_edges)
        bfs_pts, _, exited = _bfs_bga_escape(
            router, net, esc_layer, [(vx, vy)], max(0.4, 0.5 * pitch), bbox, w_sig, eff_dirs,
            avoid_exit_edges=quad_avoid, max_pops=pref_pops,
        )
        if exited and len(bfs_pts) >= 2:
            _commit_bfs_escape(router, net, esc_layer, bfs_pts, w_sig)
            return True
    if opp_edge and opp_edge not in (eff_avoid or ()):
        pref_avoid = set(eff_avoid or ()) | {opp_edge}
        bfs_pts, _, exited = _bfs_bga_escape(
            router, net, esc_layer, [(vx, vy)], max(0.4, 0.5 * pitch), bbox, w_sig, eff_dirs,
            avoid_exit_edges=pref_avoid, max_pops=pref_pops,
        )
        if exited and len(bfs_pts) >= 2:
            _commit_bfs_escape(router, net, esc_layer, bfs_pts, w_sig)
            return True
    bfs_pts, _, exited = _bfs_bga_escape(
        router, net, esc_layer, [(vx, vy)], max(0.4, 0.5 * pitch), bbox, w_sig, eff_dirs,
        avoid_exit_edges=eff_avoid, max_pops=fallback_pops,
    )
    if exited and len(bfs_pts) >= 2:
        _commit_bfs_escape(router, net, esc_layer, bfs_pts, w_sig)
        return True
    for dxy in eff_dirs[2:]:
        pts, _, exited = _walk_outer_corridor(
            router, net, esc_layer, (vx, vy), dxy, bbox, w_sig, avoid_exit_edges=eff_avoid
        )
        if exited:
            router.commit_polyline(net, esc_layer, pts, w_sig, role="fanout")
            _register_bga_escape_anchor(router, net, esc_layer, pts[-1][0], pts[-1][1], dir_xy=dxy)
            return True
    return False


def _try_nearby_gnd_stitch(router: Any, vx: float, vy: float, pitch: float, esc_layer: str) -> bool:
    gnd_net = router.primary_gnd_net
    if not gnd_net:
        return False
    for vn, x2, y2, _ in router._near_vias(vx, vy, vx, vy):
        if vn == gnd_net and math.hypot(x2 - vx, y2 - vy) <= 2.0:
            return False
    for sx, sy in ((pitch, 0.0), (-pitch, 0.0), (0.0, pitch), (0.0, -pitch)):
        tx, ty = _rf(vx + sx), _rf(vy + sy)
        if router.point_ok(gnd_net, esc_layer, tx, ty, 0.1, is_via=True, stub_mode=True):
            router.commit_polyline(gnd_net, esc_layer, [(tx, ty)], 0.2, vias=[(tx, ty)], role="stitch")
            router.stitch_vias.append((tx, ty))
            return True
    return False


def _detect_diff_edges(balls: list[dict[str, Any]], nx: int, ny: int) -> set[str]:
    edges: set[str] = set()
    for b in balls:
        if not b["is_diff"]:
            continue
        if b["ix"] <= 1:
            edges.add("W")
        if b["ix"] >= nx - 2:
            edges.add("E")
        if b["iy"] <= 1:
            edges.add("N")
        if b["iy"] >= ny - 2:
            edges.add("S")
    return edges


def _escape_ring0_bga_signal(
    router: Any,
    ball: dict[str, Any],
    nx: int,
    ny: int,
    pad_layer: str,
    w_sig: float,
    diff_edges: set[str],
    bbox: tuple[float, float, float, float] | None = None,
    *,
    diff_sigs: list[tuple[float, float]] | None = None,
    pitch: float = 0.8,
) -> bool:
    pad, net = ball["pad"], ball["net"]
    if ball["ring_idx"] != 0 or ball["is_diff"] or ball["is_power"]:
        return False
    if len(router.net_pads.get(net) or ()) < 2:
        return False
    if (str(pad.get("ref") or ""), str(pad.get("pnum") or "")) in router.locked_pad_nets:
        return False
    px, py = float(pad["x"]), float(pad["y"])
    ix, iy = int(ball["ix"]), int(ball["iy"])
    out_dirs: list[tuple[int, int]] = []
    if ix == 0 and not _edge_blocked_by_diff("W", px, py, diff_edges, diff_sigs, pitch):
        out_dirs.append((-1, 0))
    if ix == nx - 1 and not _edge_blocked_by_diff("E", px, py, diff_edges, diff_sigs, pitch):
        out_dirs.append((1, 0))
    if iy == 0 and not _edge_blocked_by_diff("N", px, py, diff_edges, diff_sigs, pitch):
        out_dirs.append((0, -1))
    if iy == ny - 1 and not _edge_blocked_by_diff("S", px, py, diff_edges, diff_sigs, pitch):
        out_dirs.append((0, 1))
    hw = 0.5 * w_sig
    ign = {id(pad)}
    for odx, ody in out_dirs:
        edge_d = 0.0
        if bbox is not None:
            bx0, by0, bx1, by1 = bbox
            edge_d = max(0.0, (px - bx0) if odx < 0 else (bx1 - px) if odx > 0 else (py - by0) if ody < 0 else (by1 - py))
        dists = [_rf(edge_d + 0.25)] if edge_d > 0.0 else []
        dists.extend(d for d in (1.0, 1.25, 0.75) if all(abs(d - x) > 0.05 for x in dists))
        for dist in dists:
            ex, ey = _rf(px + odx * dist), _rf(py + ody * dist)
            if not router.seg_ok(net, pad_layer, px, py, ex, ey, hw, stub_mode=True, ignore_pad_ids=ign):
                continue
            if not router.point_ok(net, pad_layer, ex, ey, hw):
                continue
            router.commit_polyline(net, pad_layer, [(px, py), (ex, ey)], w_sig, role="fanout")
            _register_bga_escape_anchor(router, net, pad_layer, ex, ey, dir_xy=(odx, ody))
            router.bga_fanned_pad_ids.add(id(pad))
            return True
    return False


def _escape_poured_less_power_ball(router, ball, ref, cx, cy, esc_layers, bbox, w_stub, pitch, diff_edges, pad_layer, vx, vy):
    """Escape a power ball with no plane pour before signal traces can trap it."""
    dirs = _escape_directions(router, ball["net"], ref, float(ball["pad"]["x"]), float(ball["pad"]["y"]), cx, cy)
    for try_ly in esc_layers:
        w_try = min(w_stub, 0.12) if (pitch < 0.95 and try_ly not in ("F.Cu", "B.Cu")) else w_stub
        if _route_inner_escape_stub(
            router, ball["net"], try_ly, vx, vy, dirs, bbox, w_try, pitch=pitch,
            avoid_exit_edges=diff_edges, pad_layer=pad_layer,
        ):
            break


def _fanout_single_bga_signals(router, pkg, eff_vip, stats, esc_layers, diff_edges, diff_sigs):
    """Place signal vias before inner escapes on <0.95 mm BGAs; escape immediately on coarser pitches."""
    ref = pkg["ref"]
    pitch = float(pkg["pitch_mm"])
    pad_layer = str(pkg["pad_layer"])
    bbox = pkg["bbox"]
    grid_bounds = pkg.get("grid_bounds")
    cx, cy = float(pkg["cx"]), float(pkg["cy"])
    nx, ny = int(pkg["nx"]), int(pkg["ny"])
    defer_stubs = pitch < 0.95
    lg_nets, lg_prio = _length_group_priority_nets(router)
    sig_balls = sorted([b for b in pkg["balls"] if not b["is_power"]], key=lambda b: (b["ring_idx"], b["net"], str(b["pad"]["pnum"])))
    pending_stubs = []
    for ball in sig_balls:
        pad, net = ball["pad"], ball["net"]
        if ball["ring_idx"] == 0:
            if _escape_ring0_bga_signal(
                router, ball, nx, ny, pad_layer, float(router.net_track_width(net)),
                diff_edges, bbox=bbox, diff_sigs=diff_sigs, pitch=pitch,
            ):
                stats["escaped_inner_signals"] += 1
                continue
            if ball["is_diff"] or not (eff_vip and pitch < 0.95):
                continue
        if len(router.net_pads.get(net) or ()) < 2:
            continue
        if ball["is_diff"] and (router.forbid_diff_vias or ball["ring_idx"] <= 1):
            continue
        if (ref, str(pad.get("pnum") or "")) in router.locked_pad_nets:
            continue
        partner_lys = [ly for ly, _, _ in (router.bga_escape_anchors.get(net) or ()) if ly in esc_layers]
        if partner_lys:
            pref_ly = partner_lys[0]
            ordered_esc_layers = [pref_ly] + [ly for ly in esc_layers if ly != pref_ly]
        else:
            start_li = (int(ball["ix"]) + int(ball["iy"])) % len(esc_layers)
            ordered_esc_layers = esc_layers[start_li:] + esc_layers[:start_li]
        esc_ly = ordered_esc_layers[0]
        w_sig = float(router.net_track_width(net))
        w_stub = max(0.12, min(w_sig, 0.16))
        dirs = _escape_directions(router, net, ref, float(pad["x"]), float(pad["y"]), cx, cy)
        avoid_edges = None if ball["is_diff"] else diff_edges
        placed = _try_place_ball_via(
            router, ball, pitch, pad_layer, w_stub,
            allow_vip=eff_vip and (ball["ring_idx"] >= 2 or pitch < 0.95),
            target_layer=esc_ly,
            grid_bounds=grid_bounds,
            diff_edges=diff_edges if not ball["is_diff"] else None,
            diff_sigs=diff_sigs if not ball["is_diff"] else None,
        )
        if placed is not None:
            vx, vy, used_vip = placed
            router.bga_fanned_pad_ids.add(id(pad))
            stats["signal_vias"] += 1
            if used_vip:
                stats["vip_vias"] += 1
            router.fanout_vias.append({"ref": ref, "pad": pad["pnum"], "net": net, "x": vx, "y": vy, "vip": used_vip})
            if defer_stubs:
                pending_stubs.append((ball, vx, vy, ordered_esc_layers, dirs, w_sig, avoid_edges))
            else:
                if any(_route_inner_escape_stub(router, net, try_ly, vx, vy, dirs, bbox, w_sig, pitch=pitch, avoid_exit_edges=avoid_edges, pad_layer=pad_layer) for try_ly in ordered_esc_layers):
                    stats["escaped_inner_signals"] += 1
                if ball["is_hs"]:
                    router.pending_stitch.append((vx, vy))
        else:
            esc = _try_fcu_interball_escape(
                router, ball, pitch, pad_layer, esc_ly, bbox, dirs, w_stub, avoid_exit_edges=avoid_edges
            )
            if esc is not None:
                ex, ey, has_via = esc
                router.bga_fanned_pad_ids.add(id(pad))
                stats["escaped_inner_signals"] += 1
                if has_via:
                    stats["signal_vias"] += 1
                    router.fanout_vias.append({"ref": ref, "pad": pad["pnum"], "net": net, "x": ex, "y": ey, "vip": False})
                    if defer_stubs:
                        pending_stubs.append((ball, ex, ey, ordered_esc_layers, dirs, w_sig, avoid_edges))
                    else:
                        for try_ly in ordered_esc_layers:
                            if _route_inner_escape_stub(router, net, try_ly, ex, ey, dirs, bbox, w_sig, pitch=pitch, avoid_exit_edges=avoid_edges, pad_layer=pad_layer):
                                break
                        if ball["is_hs"]:
                            router.pending_stitch.append((ex, ey))
    pending_stubs.sort(
        key=lambda item: (
            0 if item[0]["net"] in lg_prio else (1 if item[0]["net"] in lg_nets else 2),
            -item[0]["ring_idx"] if item[0]["net"] in lg_nets else item[0]["ring_idx"],
            item[0]["net"],
            str(item[0]["pad"]["pnum"]),
        )
    )
    for ball, vx, vy, ordered_esc_layers, dirs, w_sig, avoid_edges in pending_stubs:
        w_esc = min(w_sig, 0.12) if defer_stubs else w_sig
        try_layers = list(ordered_esc_layers)
        if ball["ring_idx"] == 1 and pad_layer not in try_layers:
            net_n = ball["net"]
            p_ancs = router.bga_escape_anchors.get(net_n) or ()
            peer_pads = [p for p in (router.net_pads.get(net_n) or ()) if p.get("ref") != ref]
            local_smd = (not p_ancs) and bool(peer_pads) and all(
                p.get("ptype") == "smd"
                and pad_layer in (p.get("layers") or ())
                and (router.fp_info.get(str(p.get("ref") or "")) or {}).get("pad_count", 0) < 16
                for p in peer_pads
            )
            if local_smd or any(ly == pad_layer for ly, _, _ in p_ancs):
                try_layers.insert(0, pad_layer)
            else:
                try_layers.append(pad_layer)
        if any(
            _route_inner_escape_stub(
                router, ball["net"], try_ly, vx, vy, dirs, bbox, w_esc, pitch=pitch,
                avoid_exit_edges=avoid_edges, pad_layer=pad_layer,
            )
            for try_ly in try_layers
        ):
            stats["escaped_inner_signals"] += 1
        if ball["is_hs"]:
            router.pending_stitch.append((vx, vy))


def _fanout_single_bga(
    router: Any,
    pkg: dict[str, Any],
    *,
    eff_vip: bool,
    stats: dict[str, Any],
) -> None:
    ref = pkg["ref"]
    pitch = float(pkg["pitch_mm"])
    pad_layer = str(pkg["pad_layer"])
    bbox = pkg["bbox"]
    grid_bounds = pkg.get("grid_bounds")
    cx, cy = float(pkg["cx"]), float(pkg["cy"])
    nx, ny = int(pkg["nx"]), int(pkg["ny"])
    balls = list(pkg["balls"])
    esc_layers = _pick_inner_escape_layers(router, pad_layer)
    plane_layers = sorted(router.plane_layers)
    avoid_sigs = [(float(b["pad"]["x"]), float(b["pad"]["y"]), bool(b["is_hs"])) for b in balls if not b["is_power"]]
    diff_sigs = [(float(b["pad"]["x"]), float(b["pad"]["y"])) for b in balls if b["is_diff"]]
    diff_edges = _detect_diff_edges(balls, nx, ny)

    pwr_balls = sorted([b for b in balls if b["is_power"]], key=lambda b: (-b["ring_idx"], b["net"], str(b["pad"]["pnum"])))
    pending_pwr_escapes = []
    for ball in pwr_balls:
        pad, net = ball["pad"], ball["net"]
        if (ref, str(pad.get("pnum") or "")) in router.locked_pad_nets:
            router.bga_fanned_pad_ids.add(id(pad))
            continue
        pours = [pr for pr in (router.pours_by_net.get(net) or ()) if pr.get("layer") in router.plane_layers]
        if not pours and not plane_layers:
            continue
        target_ly = str(pours[0]["layer"]) if pours else plane_layers[0]
        w_stub = min(0.25, max(0.15, float(router.net_track_width(net))))
        if "POWER" in {c.upper() for c in router.rules.net_classes(net)} and router.power_neckdown_width:
            w_stub = min(w_stub, float(router.power_neckdown_width))
        placed = _try_place_ball_via(
            router, ball, pitch, pad_layer, w_stub,
            allow_vip=eff_vip and (ball["ring_idx"] >= 2 or pitch < 0.95),
            target_layer=target_ly,
            avoid_signals=avoid_sigs,
            grid_bounds=grid_bounds,
            diff_edges=diff_edges,
            diff_sigs=diff_sigs,
        )
        if placed is not None:
            vx, vy, used_vip = placed
            router.bga_fanned_pad_ids.add(id(pad))
            stats["power_vias"] += 1
            if used_vip:
                stats["vip_vias"] += 1
            router.fanout_vias.append({"ref": ref, "pad": pad["pnum"], "net": net, "x": vx, "y": vy, "vip": used_vip})
            if not pours:
                pending_pwr_escapes.append((ball, vx, vy, w_stub))
    for ball, vx, vy, w_stub in pending_pwr_escapes:
        _escape_poured_less_power_ball(
            router, ball, ref, cx, cy, esc_layers, bbox, w_stub, pitch, diff_edges, pad_layer, vx, vy,
        )

    _fanout_single_bga_signals(router, pkg, eff_vip, stats, esc_layers, diff_edges, diff_sigs)


def fanout_bga_packages(router: Any, *, enable_vip: bool = False) -> dict[str, Any]:
    """Run power-first signal-aware 4-quadrant dog-bone (and optional 6L+ VIP) fanout on supported BGAs."""
    pkgs = detect_bga_packages(router)
    stats: dict[str, Any] = {
        "detected": [],
        "unsupported": [],
        "power_vias": 0,
        "signal_vias": 0,
        "vip_vias": 0,
        "escaped_inner_signals": 0,
        "warnings": [],
    }
    if not router.allow_vias:
        return stats

    eff_vip = bool(enable_vip) and len(router.layers) >= 6
    if enable_vip and not eff_vip:
        stats["warnings"].append(
            f"enable_vip requested on {len(router.layers)}-layer board; VIP requires >= 6 layers and was disabled."
        )

    for pkg in pkgs:
        if not pkg.get("supported"):
            stats["unsupported"].append(pkg)
            stats["warnings"].append(f"{pkg['ref']}: {pkg['reason']}")
            continue
        if hasattr(router, "bga_bboxes") and isinstance(pkg.get("bbox"), tuple) and len(pkg["bbox"]) == 4:
            router.bga_bboxes.append(tuple(float(v) for v in pkg["bbox"]))
        det_entry: dict[str, Any] = {
            "ref": pkg["ref"],
            "ball_count": pkg["ball_count"],
            "pitch_mm": pkg["pitch_mm"],
            "nx": pkg["nx"],
            "ny": pkg["ny"],
            "vip_enabled": eff_vip,
        }
        if isinstance(pkg.get("bbox"), tuple) and len(pkg["bbox"]) == 4:
            det_entry["bbox"] = [round(float(v), 4) for v in pkg["bbox"]]
        stats["detected"].append(det_entry)
        _fanout_single_bga(router, pkg, eff_vip=eff_vip, stats=stats)

    router.flush_pending_stitch_vias()
    return stats


__all__ = [
    "MAX_BGA_BALLS",
    "MAX_BGA_PITCH_MM",
    "MIN_BGA_PITCH_MM",
    "detect_bga_packages",
    "fanout_bga_packages",
]
