"""Full and incremental placement evaluators (HPWL, MST crossings, Courtyard collisions)."""

from __future__ import annotations

import math
from dataclasses import dataclass

if __package__ == "scripts._placement":
    from .._sexp import is_gnd_name
else:
    from _sexp import is_gnd_name

from .geometry import (
    _comp_geom,
    _comp_keepout,
    _comp_outline,
    bbox_edge_gap,
    pad_world_xy,
    point_in_outlines,
    segments_intersect,
)

MODE_WEIGHTS = {
    "balanced": {"hpwl": 1.0, "cross": 12.0, "area": 0.01, "overlap": 5000.0, "group": 150.0},
    "zero-jumper": {"hpwl": 0.8, "cross": 35.0, "area": 0.005, "overlap": 6000.0, "group": 150.0},
    "compact": {"hpwl": 1.2, "cross": 8.0, "area": 0.05, "overlap": 6000.0, "group": 150.0},
}

_GRID_COLS = 4
_GRID_ROWS = 3
_GRID_CELLS = _GRID_COLS * _GRID_ROWS
_BREATH_MARGIN_MM = 1.0


@dataclass(frozen=True)
class PlacementHyperParams:
    """Tunable placement hyperparameters with 100% backward-compatible defaults."""

    breathing_gap_weight: float = 1.0
    density_spread_weight: float = 1.0
    crossing_weight: float = 1.0
    legalizer_gap_mm: float = 0.60
    sa_steps_scale: float = 1.0


def _eval_proximity_group(
    group: dict,
    bboxes: list[tuple[float, float, float, float]],
    comps: list[dict],
) -> tuple[int, float]:
    """Count excess edge-to-edge gap violations and smooth penalty for a proximity group."""
    a_idx = group["anchor_idx"]
    max_dist = group["max_dist_mm"]
    weight = group.get("weight", 1.0)
    a_box = bboxes[a_idx]
    a_locked = comps[a_idx]["locked"]
    hits = 0
    pen = 0.0
    for m_idx in group["member_indices"]:
        if a_locked and comps[m_idx]["locked"]:
            continue
        gap = bbox_edge_gap(a_box, bboxes[m_idx])
        excess = gap - max_dist
        if excess > 1e-6:
            hits += 1
            pen += weight * (1.0 + excess + 0.1 * excess * excess)
    return hits, pen


def _pair_overlap_and_breathing(
    i: int,
    j: int,
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    comps: list[dict],
    breath_margin: float = _BREATH_MARGIN_MM,
) -> tuple[bool, float, float]:
    ci = comps[i]
    cj = comps[j]
    if (ci["locked"] and cj["locked"]) or ci["ref"].upper().startswith("JMP") or cj["ref"].upper().startswith("JMP"):
        return False, 0.0, 0.0
    sbi = side_bboxes[i]
    sbj = side_bboxes[j]
    hit = False
    ov_pen = 0.0
    br_pen = 0.0
    for side in ("F.Cu", "B.Cu"):
        bi = sbi.get(side)
        bj = sbj.get(side)
        if bi is None or bj is None:
            continue
        ox = (bi[2] if bi[2] < bj[2] else bj[2]) - (bi[0] if bi[0] > bj[0] else bj[0])
        oy = (bi[3] if bi[3] < bj[3] else bj[3]) - (bi[1] if bi[1] > bj[1] else bj[1])
        if ox > 1e-9 and oy > 1e-9:
            hit = True
            ov_pen += ox * oy + 0.25 * (ox if ox < oy else oy)
            br_pen += 3.0 * breath_margin * breath_margin
        elif ox > -breath_margin and oy > -breath_margin:
            gx = 0.0 if ox >= 0.0 else -ox
            gy = 0.0 if oy >= 0.0 else -oy
            gap = gx if gy == 0.0 else (gy if gx == 0.0 else math.hypot(gx, gy))
            if gap < breath_margin:
                deficit = breath_margin - gap
                br_pen += 3.0 * deficit * deficit
    return hit, ov_pen, br_pen


def _pair_overlap(
    i: int,
    j: int,
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    comps: list[dict],
) -> tuple[bool, float]:
    hit, ov_pen, _ = _pair_overlap_and_breathing(i, j, side_bboxes, comps)
    return hit, ov_pen


def _effective_weights(
    weights: dict,
    outline_polygons: list[list[tuple[float, float]]],
    hparams: PlacementHyperParams | None = None,
) -> tuple[float, float, float]:
    hp = hparams or PlacementHyperParams()
    eff_area_w = 0.0 if outline_polygons else float(weights.get("area", 0.0))
    breath_w = float(weights.get("breathing", 0.5 if float(weights.get("area", 0.01)) >= 0.04 else 1.0)) * hp.breathing_gap_weight
    spread_w = float(weights.get("spread", 0.35 if float(weights.get("area", 0.01)) >= 0.04 else 1.0)) * hp.density_spread_weight
    return eff_area_w, breath_w, spread_w


def _build_spread_grid(
    board: tuple[float, float, float, float],
    outline_polygons: list[list[tuple[float, float]]],
    keepout_zones: list[dict],
) -> dict:
    bx1, by1, bx2, by2 = board
    bw = max(1e-3, bx2 - bx1)
    bh = max(1e-3, by2 - by1)
    cw = bw / _GRID_COLS
    ch = bh / _GRID_ROWS
    cell_area = cw * ch
    all_side_ko = [kz for kz in keepout_zones if "F.Cu" in kz["sides"] and "B.Cu" in kz["sides"]]
    fracs: list[float] = []
    usable_areas: list[float] = []
    active_ids: list[int] = []
    for row in range(_GRID_ROWS):
        cy0 = by1 + row * ch
        for col in range(_GRID_COLS):
            cx0 = bx1 + col * cw
            cid = row * _GRID_COLS + col
            ok_cnt = 0
            for fx, fy in ((0.25, 0.25), (0.75, 0.25), (0.25, 0.75), (0.75, 0.75)):
                sx = cx0 + fx * cw
                sy = cy0 + fy * ch
                if outline_polygons and not point_in_outlines((sx, sy), outline_polygons):
                    continue
                blocked = False
                for kz in all_side_ko:
                    kbb = kz["bbox"]
                    if kbb[0] <= sx <= kbb[2] and kbb[1] <= sy <= kbb[3]:
                        if point_in_outlines((sx, sy), [kz["polygon"]]):
                            blocked = True
                            break
                if not blocked:
                    ok_cnt += 1
            frac = ok_cnt / 4.0
            fracs.append(frac)
            usable_areas.append(cell_area * frac)
            if frac > 0.0:
                active_ids.append(cid)
    if not active_ids:
        fracs = [1.0] * _GRID_CELLS
        usable_areas = [cell_area] * _GRID_CELLS
        active_ids = list(range(_GRID_CELLS))
    total_usable_area = max(1e-3, math.fsum(usable_areas[cid] for cid in active_ids))
    total_frac = max(0.25, math.fsum(fracs[cid] for cid in active_ids))
    return {
        "bx1": bx1,
        "by1": by1,
        "bx2": bx2,
        "by2": by2,
        "cw": cw,
        "ch": ch,
        "fracs": tuple(fracs),
        "usable_areas": tuple(usable_areas),
        "active_ids": tuple(active_ids),
        "total_usable_area": total_usable_area,
        "total_frac": total_frac,
    }


def _comp_grid_contrib(
    comp: dict,
    bb: tuple[float, float, float, float],
    grid_info: dict,
) -> tuple[tuple[int, float, float], ...]:
    if comp["ref"].upper().startswith("JMP"):
        return ()
    bx1 = grid_info["bx1"]
    by1 = grid_info["by1"]
    bx2 = grid_info["bx2"]
    by2 = grid_info["by2"]
    cw = grid_info["cw"]
    ch = grid_info["ch"]
    x1 = bb[0] if bb[0] > bx1 else bx1
    y1 = bb[1] if bb[1] > by1 else by1
    x2 = bb[2] if bb[2] < bx2 else bx2
    y2 = bb[3] if bb[3] < by2 else by2
    if x2 <= x1 + 1e-9 or y2 <= y1 + 1e-9:
        return ()
    total_a = max(1e-6, (x2 - x1) * (y2 - y1))
    c0 = max(0, min(_GRID_COLS - 1, int((x1 - bx1) / cw)))
    c1 = max(0, min(_GRID_COLS - 1, int((x2 - 1e-9 - bx1) / cw)))
    r0 = max(0, min(_GRID_ROWS - 1, int((y1 - by1) / ch)))
    r1 = max(0, min(_GRID_ROWS - 1, int((y2 - 1e-9 - by1) / ch)))
    out: list[tuple[int, float, float]] = []
    for row in range(r0, r1 + 1):
        cy0 = by1 + row * ch
        cy1 = cy0 + ch
        iy = (y2 if y2 < cy1 else cy1) - (y1 if y1 > cy0 else cy0)
        if iy <= 1e-9:
            continue
        for col in range(c0, c1 + 1):
            cx0 = bx1 + col * cw
            cx1 = cx0 + cw
            ix = (x2 if x2 < cx1 else cx1) - (x1 if x1 > cx0 else cx0)
            if ix <= 1e-9:
                continue
            sub_a = ix * iy
            out.append((row * _GRID_COLS + col, sub_a, sub_a / total_a))
    return tuple(out)


def _eval_spread_from_contribs(
    comp_cells: list[tuple[tuple[int, float, float], ...]],
    grid_info: dict,
) -> float:
    active_ids = grid_info["active_ids"]
    if len(active_ids) < 2:
        return 0.0
    cell_a = [0.0] * _GRID_CELLS
    cell_c = [0.0] * _GRID_CELLS
    for contribs in comp_cells:
        for cid, sub_a, cnt_share in contribs:
            cell_a[cid] += sub_a
            cell_c[cid] += cnt_share
    total_a = math.fsum(cell_a[cid] for cid in active_ids)
    total_c = math.fsum(cell_c[cid] for cid in active_ids)
    if total_a <= 1e-6 or total_c <= 1e-6:
        return 0.0
    mean_a_dens = total_a / grid_info["total_usable_area"]
    mean_c_dens = total_c / grid_info["total_frac"]
    usable_areas = grid_info["usable_areas"]
    fracs = grid_info["fracs"]
    area_floor = 0.08 if 0.08 > mean_a_dens else mean_a_dens
    cnt_floor = 1.0 if 1.0 > mean_c_dens else mean_c_dens
    pen = 0.0
    for cid in active_ids:
        ua = usable_areas[cid]
        fr = fracs[cid]
        if ua <= 1e-6 or fr <= 1e-6:
            continue
        a_dens = cell_a[cid] / ua
        c_dens = cell_c[cid] / fr
        ex_a = a_dens - 1.30 * mean_a_dens
        if ex_a > 0.0:
            rel_a = ex_a / area_floor
            pen += 6.0 * rel_a * rel_a
        ex_c = c_dens - 1.35 * mean_c_dens
        if ex_c > 0.0:
            pen += 3.0 * (ex_c * ex_c) / cnt_floor
    return pen


def _eval_interposer(
    constraint: dict,
    comps: list[dict],
    state: list[tuple[float, float, float]],
    bboxes: list[tuple[float, float, float, float]],
) -> float:
    """Soft signal-flow interposer penalty keeping series/termination parts between IC and connector."""
    p_idx = constraint["comp_idx"]
    ic_idx = constraint["ic_idx"]
    conn_idx = constraint["conn_idx"]
    ic_locals = constraint["ic_pin_locals"]
    if ic_locals:
        wpts = [pad_world_xy(comps[ic_idx], lx, ly, *state[ic_idx]) for lx, ly in ic_locals]
        ax = sum(pt[0] for pt in wpts) / len(wpts)
        ay = sum(pt[1] for pt in wpts) / len(wpts)
    else:
        abb = bboxes[ic_idx]
        ax, ay = 0.5 * (abb[0] + abb[2]), 0.5 * (abb[1] + abb[3])
    cbb = bboxes[conn_idx]
    bx, by = 0.5 * (cbb[0] + cbb[2]), 0.5 * (cbb[1] + cbb[3])
    dx, dy = bx - ax, by - ay
    seg_len = math.hypot(dx, dy)
    if seg_len < 2.0:
        return 0.0
    pbb = bboxes[p_idx]
    px, py = 0.5 * (pbb[0] + pbb[2]), 0.5 * (pbb[1] + pbb[3])
    vx, vy = px - ax, py - ay
    t = (vx * dx + vy * dy) / (seg_len * seg_len)
    d_perp = abs(vx * dy - vy * dx) / seg_len
    max_perp = max(6.0, 0.30 * seg_len)

    pen = 0.0
    if t > 0.95:
        excess = (t - 0.95) * seg_len
        pen += 20.0 + 5.0 * excess + 0.15 * excess * excess
    elif t < 0.05:
        excess = (0.05 - t) * seg_len
        pen += 6.0 + 2.0 * excess
    if d_perp > max_perp:
        pen += 2.5 * (d_perp - max_perp)
    return pen * float(constraint.get("weight", 1.0))


def _eval_bus_corridor(
    corridor: dict,
    comps: list[dict],
    state: list[tuple[float, float, float]],
    bboxes: list[tuple[float, float, float, float]],
) -> float:
    """Soft clearance penalty keeping unrelated 2-pin passives out of inter-IC high-speed bus corridors."""
    ic_a = corridor["ic_a"]
    ic_b = corridor["ic_b"]
    pts_a = [pad_world_xy(comps[ic_a], lx, ly, *state[ic_a]) for lx, ly in corridor["pins_a"]]
    pts_b = [pad_world_xy(comps[ic_b], lx, ly, *state[ic_b]) for lx, ly in corridor["pins_b"]]
    ax = sum(p[0] for p in pts_a) / len(pts_a)
    ay = sum(p[1] for p in pts_a) / len(pts_a)
    bx = sum(p[0] for p in pts_b) / len(pts_b)
    by = sum(p[1] for p in pts_b) / len(pts_b)
    dx, dy = bx - ax, by - ay
    seg_len = math.hypot(dx, dy)
    if seg_len < 3.0:
        return 0.0

    hw = float(corridor["corridor_half_w"])
    pen = 0.0
    inv_len2 = 1.0 / (seg_len * seg_len)
    for obs_idx in corridor["obstructor_indices"]:
        obb = bboxes[obs_idx]
        px, py = 0.5 * (obb[0] + obb[2]), 0.5 * (obb[1] + obb[3])
        vx, vy = px - ax, py - ay
        t = (vx * dx + vy * dy) * inv_len2
        if t < 0.05 or t > 0.95:
            continue
        d_perp = abs(vx * dy - vy * dx) / seg_len
        r_obs = 0.5 * min(obb[2] - obb[0], obb[3] - obb[1])
        intrusion = (hw + r_obs) - d_perp
        if intrusion > 1e-6:
            pen += 8.0 * intrusion
    return pen


def _eval_net(
    pins: list[tuple[int, float, float]],
    comps: list[dict],
    state: list[tuple[float, float, float]],
    net_weight: float = 1.0,
) -> tuple[float, list[tuple[tuple[float, float], tuple[float, float], int, int, float, float, float, float, float]]]:
    pts = [(idx, *pad_world_xy(comps[idx], lx, ly, *state[idx])) for idx, lx, ly in pins]
    xs = [p[1] for p in pts]
    ys = [p[2] for p in pts]
    hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))

    edges: list[tuple[tuple[float, float], tuple[float, float], int, int, float, float, float, float, float]] = []
    n_pts = len(pts)
    used_list = [0]
    in_used = [False] * n_pts
    in_used[0] = True
    while len(used_list) < n_pts:
        best_d = float("inf")
        best_u, best_v = 0, 0
        for u in used_list:
            ux, uy = pts[u][1], pts[u][2]
            for v in range(n_pts):
                if in_used[v]:
                    continue
                d = abs(ux - pts[v][1]) + abs(uy - pts[v][2])
                if d < best_d:
                    best_d = d
                    best_u, best_v = u, v
        in_used[best_v] = True
        used_list.append(best_v)
        cu, x1, y1 = pts[best_u]
        cv, x2, y2 = pts[best_v]
        if cu != cv:
            minx, maxx = (x1, x2) if x1 <= x2 else (x2, x1)
            miny, maxy = (y1, y2) if y1 <= y2 else (y2, y1)
            edges.append(((x1, y1), (x2, y2), cu, cv, minx, miny, maxx, maxy, net_weight))
    return hpwl, edges


def _edges_cross_pair(e1: tuple, e2: tuple) -> bool:
    if e1[6] <= e2[4] or e2[6] <= e1[4] or e1[7] <= e2[5] or e2[7] <= e1[5]:
        return False
    u1, v1 = e1[2], e1[3]
    u2, v2 = e2[2], e2[3]
    if u1 == u2 or u1 == v2 or v1 == u2 or v1 == v2:
        return False
    return segments_intersect(e1[0], e1[1], e2[0], e2[1])


def _count_cross_between(edges_a: list[tuple], edges_b: list[tuple]) -> tuple[int, float]:
    cnt = 0
    w_cnt = 0.0
    for e1 in edges_a:
        w1 = e1[8]
        for e2 in edges_b:
            if _edges_cross_pair(e1, e2):
                cnt += 1
                w_cnt += 0.5 * (w1 + e2[8])
    return cnt, w_cnt


def _count_cross_internal(edges: list[tuple]) -> tuple[int, float]:
    cnt = 0
    w_cnt = 0.0
    m = len(edges)
    for i in range(m):
        e1 = edges[i]
        w1 = e1[8]
        for j in range(i + 1, m):
            e2 = edges[j]
            if _edges_cross_pair(e1, e2):
                cnt += 1
                w_cnt += 0.5 * (w1 + e2[8])
    return cnt, w_cnt


def _active_signal_nets(net_pins: dict[str, list[tuple[int, float, float]]]) -> list[tuple[str, list[tuple[int, float, float]]]]:
    return [
        (net_name, pins)
        for net_name, pins in net_pins.items()
        if not is_gnd_name(net_name) and len(pins) >= 2
    ]


class IncrementalEvaluator:
    """Fast incremental placement evaluator maintaining exact parity with `evaluate_state`."""

    def _initialize_component_geometry(self):
        self.side_bboxes: list[dict[str, tuple[float, float, float, float]]] = []
        self.bboxes: list[tuple[float, float, float, float]] = []
        self.outline_hits: list[int] = []
        self.outline_pens: list[float] = []
        self.keepout_hits: list[int] = []
        self.keepout_pens: list[float] = []
        for c, (x, y, r) in zip(self.comps, self.state):
            sb, bb = _comp_geom(c, x, y, r)
            self.side_bboxes.append(sb)
            self.bboxes.append(bb)
            ohit, open_val = _comp_outline(c, bb, self.board, self.outline_polygons)
            self.outline_hits.append(ohit)
            self.outline_pens.append(open_val)
            khit, kpen_val = _comp_keepout(c, sb, self.keepout_zones)
            self.keepout_hits.append(khit)
            self.keepout_pens.append(kpen_val)

        self.outline_violations = sum(self.outline_hits)
        self.outline_pen = math.fsum(self.outline_pens)
        self.keepout_violations = sum(self.keepout_hits)
        self.keepout_pen = math.fsum(self.keepout_pens)

        self.group_hits: list[int] = []
        self.group_pens: list[float] = []
        for grp in self.proximity_groups:
            ghit, gpen = _eval_proximity_group(grp, self.bboxes, self.comps)
            self.group_hits.append(ghit)
            self.group_pens.append(gpen)
        self.group_violations = sum(self.group_hits)
        self.group_pen = math.fsum(self.group_pens)

        self.interp_pens: list[float] = [
            _eval_interposer(con, self.comps, self.state, self.bboxes) for con in self.interposer_constraints
        ]
        self.interposer_pen = math.fsum(self.interp_pens)

        self.corridor_pens: list[float] = [
            _eval_bus_corridor(corr, self.comps, self.state, self.bboxes) for corr in self.bus_corridors
        ]
        self.corridor_pen = math.fsum(self.corridor_pens)

        self.grid_info = _build_spread_grid(self.board, self.outline_polygons, self.keepout_zones)
        self.comp_cells: list[tuple[tuple[int, float, float], ...]] = [
            _comp_grid_contrib(c, bb, self.grid_info) for c, bb in zip(self.comps, self.bboxes)
        ]
        self.spread_pen = _eval_spread_from_contribs(self.comp_cells, self.grid_info)

    def __init__(
        self,
        problem: dict,
        init_state: list[tuple[float, float, float]],
        weights: dict,
        hparams: PlacementHyperParams | None = None,
    ) -> None:
        self.hparams = hparams or PlacementHyperParams()
        self.problem = problem
        self.comps: list[dict] = problem["components"]
        self.board: tuple[float, float, float, float] = problem["board"]
        self.outline_polygons: list[list[tuple[float, float]]] = problem.get("outline_polygons", [])
        self.keepout_zones: list[dict] = problem.get("keepout_zones", [])
        self.proximity_groups: list[dict] = problem.get("proximity_groups", [])
        self.interposer_constraints: list[dict] = problem.get("interposer_constraints", [])
        self.bus_corridors: list[dict] = problem.get("bus_corridors", [])
        self.net_weights_map: dict[str, float] = problem.get("net_weights", {})
        self.weights = weights
        self.n = len(self.comps)
        self.state: list[tuple[float, float, float]] = list(init_state)

        self.active_nets = _active_signal_nets(problem["net_pins"])
        self.active_net_weights: list[float] = [
            float(self.net_weights_map.get(net_name, 1.0)) for net_name, _ in self.active_nets
        ]
        comp_net_sets: list[set[int]] = [set() for _ in range(self.n)]
        for net_idx, (_, pins) in enumerate(self.active_nets):
            for comp_idx, _, _ in pins:
                if 0 <= comp_idx < self.n:
                    comp_net_sets[comp_idx].add(net_idx)
        self.comp_nets: list[tuple[int, ...]] = [tuple(sorted(s)) for s in comp_net_sets]

        comp_group_sets: list[set[int]] = [set() for _ in range(self.n)]
        for g_idx, grp in enumerate(self.proximity_groups):
            comp_group_sets[grp["anchor_idx"]].add(g_idx)
            for m_idx in grp["member_indices"]:
                comp_group_sets[m_idx].add(g_idx)
        self.comp_groups: list[tuple[int, ...]] = [tuple(sorted(s)) for s in comp_group_sets]

        comp_interp_sets: list[set[int]] = [set() for _ in range(self.n)]
        for ip_idx, con in enumerate(self.interposer_constraints):
            comp_interp_sets[con["comp_idx"]].add(ip_idx)
            comp_interp_sets[con["ic_idx"]].add(ip_idx)
            comp_interp_sets[con["conn_idx"]].add(ip_idx)
        self.comp_interposers: list[tuple[int, ...]] = [tuple(sorted(s)) for s in comp_interp_sets]

        comp_corr_sets: list[set[int]] = [set() for _ in range(self.n)]
        for c_idx, corr in enumerate(self.bus_corridors):
            comp_corr_sets[corr["ic_a"]].add(c_idx)
            comp_corr_sets[corr["ic_b"]].add(c_idx)
            for obs_idx in corr["obstructor_indices"]:
                comp_corr_sets[obs_idx].add(c_idx)
        self.comp_corridors: list[tuple[int, ...]] = [tuple(sorted(s)) for s in comp_corr_sets]

        mov = [i for i, c in enumerate(self.comps) if not c["locked"]]
        self.mov_indices: list[int] = mov if mov else list(range(self.n))
        self.mov_set: set[int] = set(self.mov_indices)

        self._initialize_component_geometry()

        self.active_overlaps: dict[tuple[int, int], float] = {}
        self.active_breathing: dict[tuple[int, int], float] = {}
        for i in range(self.n):
            for j in range(i + 1, self.n):
                hit, pen, br_pen = _pair_overlap_and_breathing(i, j, self.side_bboxes, self.comps)
                if hit:
                    self.active_overlaps[(i, j)] = pen
                if br_pen > 0.0:
                    self.active_breathing[(i, j)] = br_pen

        self.net_hpwl: list[float] = []
        self.net_whpwl: list[float] = []
        self.net_edges: list[list[tuple]] = []
        for (_, pins), nw in zip(self.active_nets, self.active_net_weights):
            nh, nedges = _eval_net(pins, self.comps, self.state, nw)
            self.net_hpwl.append(nh)
            self.net_whpwl.append(nh * nw)
            self.net_edges.append(nedges)

        all_edges = [e for edges in self.net_edges for e in edges]
        self.crossings, self.weighted_crossings = _count_cross_internal(all_edges)
        self.area = self._compute_area()

    def _compute_area(self) -> float:
        if not self.mov_indices:
            return 0.0
        min_x = min(self.bboxes[i][0] for i in self.mov_indices)
        min_y = min(self.bboxes[i][1] for i in self.mov_indices)
        max_x = max(self.bboxes[i][2] for i in self.mov_indices)
        max_y = max(self.bboxes[i][3] for i in self.mov_indices)
        return (max_x - min_x) * (max_y - min_y)

    def clone(self) -> IncrementalEvaluator:
        ev = IncrementalEvaluator.__new__(IncrementalEvaluator)
        ev.problem = self.problem
        ev.comps = self.comps
        ev.board = self.board
        ev.outline_polygons = self.outline_polygons
        ev.keepout_zones = self.keepout_zones
        ev.proximity_groups = self.proximity_groups
        ev.interposer_constraints = self.interposer_constraints
        ev.bus_corridors = self.bus_corridors
        ev.net_weights_map = self.net_weights_map
        ev.weights = self.weights
        ev.hparams = self.hparams
        ev.n = self.n
        ev.state = list(self.state)
        ev.active_nets = self.active_nets
        ev.active_net_weights = self.active_net_weights
        ev.comp_nets = self.comp_nets
        ev.comp_groups = self.comp_groups
        ev.comp_interposers = self.comp_interposers
        ev.comp_corridors = self.comp_corridors
        ev.mov_indices = self.mov_indices
        ev.mov_set = self.mov_set
        ev.side_bboxes = list(self.side_bboxes)
        ev.bboxes = list(self.bboxes)
        ev.outline_hits = list(self.outline_hits)
        ev.outline_pens = list(self.outline_pens)
        ev.outline_violations = self.outline_violations
        ev.outline_pen = self.outline_pen
        ev.keepout_hits = list(self.keepout_hits)
        ev.keepout_pens = list(self.keepout_pens)
        ev.keepout_violations = self.keepout_violations
        ev.keepout_pen = self.keepout_pen
        ev.group_hits = list(self.group_hits)
        ev.group_pens = list(self.group_pens)
        ev.group_violations = self.group_violations
        ev.group_pen = self.group_pen
        ev.interp_pens = list(self.interp_pens)
        ev.interposer_pen = self.interposer_pen
        ev.corridor_pens = list(self.corridor_pens)
        ev.corridor_pen = self.corridor_pen
        ev.grid_info = self.grid_info
        ev.comp_cells = list(self.comp_cells)
        ev.spread_pen = self.spread_pen
        ev.active_overlaps = dict(self.active_overlaps)
        ev.active_breathing = dict(self.active_breathing)
        ev.net_hpwl = list(self.net_hpwl)
        ev.net_whpwl = list(self.net_whpwl)
        ev.net_edges = list(self.net_edges)
        ev.crossings = self.crossings
        ev.weighted_crossings = self.weighted_crossings
        ev.area = self.area
        return ev

    def _update_moved_component_geometry(self, effective):
        dirty_net_set: set[int] = set()
        dirty_group_set: set[int] = set()
        dirty_interp_set: set[int] = set()
        dirty_corr_set: set[int] = set()
        area_dirty = False
        for k, (nx, ny, nrot) in effective.items():
            self.state[k] = (nx, ny, nrot)
            sb, bb = _comp_geom(self.comps[k], nx, ny, nrot)
            self.side_bboxes[k] = sb
            self.bboxes[k] = bb
            self.comp_cells[k] = _comp_grid_contrib(self.comps[k], bb, self.grid_info)
            ohit, open_val = _comp_outline(self.comps[k], bb, self.board, self.outline_polygons)
            self.outline_violations += ohit - self.outline_hits[k]
            self.outline_hits[k] = ohit
            self.outline_pens[k] = open_val
            khit, kpen_val = _comp_keepout(self.comps[k], sb, self.keepout_zones)
            self.keepout_violations += khit - self.keepout_hits[k]
            self.keepout_hits[k] = khit
            self.keepout_pens[k] = kpen_val
            dirty_net_set.update(self.comp_nets[k])
            dirty_group_set.update(self.comp_groups[k])
            dirty_interp_set.update(self.comp_interposers[k])
            dirty_corr_set.update(self.comp_corridors[k])
            if k in self.mov_set:
                area_dirty = True

        self.outline_pen = math.fsum(self.outline_pens)
        self.keepout_pen = math.fsum(self.keepout_pens)
        self.spread_pen = _eval_spread_from_contribs(self.comp_cells, self.grid_info)
        if area_dirty:
            self.area = self._compute_area()
        return dirty_net_set, dirty_group_set, dirty_interp_set, dirty_corr_set

    def _update_moved_component_overlaps(self, effective):
        old_overlaps: dict[tuple[int, int], float | None] = {}
        old_breathing: dict[tuple[int, int], float | None] = {}
        changed_set = set(effective.keys())
        for k in effective:
            for j in range(self.n):
                if j == k:
                    continue
                if j in changed_set and j < k:
                    continue
                a, b = (k, j) if k < j else (j, k)
                pair = (a, b)
                old_overlaps[pair] = self.active_overlaps.get(pair)
                old_breathing[pair] = self.active_breathing.get(pair)
                hit, pen, br_pen = _pair_overlap_and_breathing(a, b, self.side_bboxes, self.comps)
                if hit:
                    self.active_overlaps[pair] = pen
                else:
                    self.active_overlaps.pop(pair, None)
                if br_pen > 0.0:
                    self.active_breathing[pair] = br_pen
                else:
                    self.active_breathing.pop(pair, None)
        return old_overlaps, old_breathing

    def apply_moves(self, changes: dict[int, tuple[float, float, float]]) -> dict:
        effective = {k: pose for k, pose in changes.items() if pose != self.state[k]}
        if not effective:
            return {"empty": True}

        old_state = {k: self.state[k] for k in effective}
        old_side_bboxes = {k: self.side_bboxes[k] for k in effective}
        old_bboxes = {k: self.bboxes[k] for k in effective}
        old_outline = {k: (self.outline_hits[k], self.outline_pens[k]) for k in effective}
        old_outline_violations = self.outline_violations
        old_outline_pen = self.outline_pen
        old_keepout = {k: (self.keepout_hits[k], self.keepout_pens[k]) for k in effective}
        old_keepout_violations = self.keepout_violations
        old_keepout_pen = self.keepout_pen
        old_group_violations = self.group_violations
        old_group_pen = self.group_pen
        old_interposer_pen = self.interposer_pen
        old_corridor_pen = self.corridor_pen
        old_comp_cells = {k: self.comp_cells[k] for k in effective}
        old_spread_pen = self.spread_pen
        old_area = self.area
        old_crossings = self.crossings
        old_weighted_crossings = self.weighted_crossings

        dirty_net_set, dirty_group_set, dirty_interp_set, dirty_corr_set = self._update_moved_component_geometry(
            effective,
        )

        dirty_groups = sorted(dirty_group_set)
        old_groups = {g_idx: (self.group_hits[g_idx], self.group_pens[g_idx]) for g_idx in dirty_groups}
        if dirty_groups:
            for g_idx in dirty_groups:
                ghit, gpen = _eval_proximity_group(self.proximity_groups[g_idx], self.bboxes, self.comps)
                self.group_violations += ghit - self.group_hits[g_idx]
                self.group_hits[g_idx] = ghit
                self.group_pens[g_idx] = gpen
            self.group_pen = math.fsum(self.group_pens)

        dirty_interps = sorted(dirty_interp_set)
        old_interps = {ip_idx: self.interp_pens[ip_idx] for ip_idx in dirty_interps}
        if dirty_interps:
            for ip_idx in dirty_interps:
                self.interp_pens[ip_idx] = _eval_interposer(
                    self.interposer_constraints[ip_idx], self.comps, self.state, self.bboxes
                )
            self.interposer_pen = math.fsum(self.interp_pens)

        dirty_corrs = sorted(dirty_corr_set)
        old_corrs = {c_idx: self.corridor_pens[c_idx] for c_idx in dirty_corrs}
        if dirty_corrs:
            for c_idx in dirty_corrs:
                self.corridor_pens[c_idx] = _eval_bus_corridor(
                    self.bus_corridors[c_idx], self.comps, self.state, self.bboxes
                )
            self.corridor_pen = math.fsum(self.corridor_pens)

        old_overlaps, old_breathing = self._update_moved_component_overlaps(effective)

        dirty_nets = sorted(dirty_net_set)
        old_net_hpwl = {n_idx: self.net_hpwl[n_idx] for n_idx in dirty_nets}
        old_net_whpwl = {n_idx: self.net_whpwl[n_idx] for n_idx in dirty_nets}
        old_net_edges = {n_idx: self.net_edges[n_idx] for n_idx in dirty_nets}

        if dirty_nets:
            old_dirty_edges = [e for n_idx in dirty_nets for e in self.net_edges[n_idx]]
            unaffected_edges = [
                e for n_idx, edges in enumerate(self.net_edges) if n_idx not in dirty_net_set for e in edges
            ]
            old_cb, old_wcb = _count_cross_between(old_dirty_edges, unaffected_edges)
            old_ci, old_wci = _count_cross_internal(old_dirty_edges)
            old_c = old_cb + old_ci
            old_wc = old_wcb + old_wci

            for n_idx in dirty_nets:
                nw = self.active_net_weights[n_idx]
                nh, nedges = _eval_net(self.active_nets[n_idx][1], self.comps, self.state, nw)
                self.net_hpwl[n_idx] = nh
                self.net_whpwl[n_idx] = nh * nw
                self.net_edges[n_idx] = nedges

            new_dirty_edges = [e for n_idx in dirty_nets for e in self.net_edges[n_idx]]
            new_cb, new_wcb = _count_cross_between(new_dirty_edges, unaffected_edges)
            new_ci, new_wci = _count_cross_internal(new_dirty_edges)
            new_c = new_cb + new_ci
            new_wc = new_wcb + new_wci
            self.crossings += new_c - old_c
            self.weighted_crossings += new_wc - old_wc

        return {
            "empty": False,
            "old_state": old_state,
            "old_side_bboxes": old_side_bboxes,
            "old_bboxes": old_bboxes,
            "old_outline": old_outline,
            "old_outline_violations": old_outline_violations,
            "old_outline_pen": old_outline_pen,
            "old_keepout": old_keepout,
            "old_keepout_violations": old_keepout_violations,
            "old_keepout_pen": old_keepout_pen,
            "old_groups": old_groups,
            "old_group_violations": old_group_violations,
            "old_group_pen": old_group_pen,
            "old_interps": old_interps,
            "old_interposer_pen": old_interposer_pen,
            "old_corrs": old_corrs,
            "old_corridor_pen": old_corridor_pen,
            "old_comp_cells": old_comp_cells,
            "old_spread_pen": old_spread_pen,
            "old_overlaps": old_overlaps,
            "old_breathing": old_breathing,
            "old_net_hpwl": old_net_hpwl,
            "old_net_whpwl": old_net_whpwl,
            "old_net_edges": old_net_edges,
            "old_crossings": old_crossings,
            "old_weighted_crossings": old_weighted_crossings,
            "old_area": old_area,
        }

    def rollback(self, undo: dict) -> None:
        if undo.get("empty"):
            return
        for k, pose in undo["old_state"].items():
            self.state[k] = pose
        for k, sb in undo["old_side_bboxes"].items():
            self.side_bboxes[k] = sb
        for k, bb in undo["old_bboxes"].items():
            self.bboxes[k] = bb
        for k, (ohit, open_val) in undo["old_outline"].items():
            self.outline_hits[k] = ohit
            self.outline_pens[k] = open_val
        self.outline_violations = undo["old_outline_violations"]
        self.outline_pen = undo["old_outline_pen"]
        for k, (khit, kpen_val) in undo["old_keepout"].items():
            self.keepout_hits[k] = khit
            self.keepout_pens[k] = kpen_val
        self.keepout_violations = undo["old_keepout_violations"]
        self.keepout_pen = undo["old_keepout_pen"]
        for g_idx, (ghit, gpen) in undo["old_groups"].items():
            self.group_hits[g_idx] = ghit
            self.group_pens[g_idx] = gpen
        self.group_violations = undo["old_group_violations"]
        self.group_pen = undo["old_group_pen"]
        for ip_idx, ipen in undo["old_interps"].items():
            self.interp_pens[ip_idx] = ipen
        self.interposer_pen = undo["old_interposer_pen"]
        for c_idx, cpen in undo["old_corrs"].items():
            self.corridor_pens[c_idx] = cpen
        self.corridor_pen = undo["old_corridor_pen"]
        for k, contribs in undo["old_comp_cells"].items():
            self.comp_cells[k] = contribs
        self.spread_pen = undo["old_spread_pen"]
        for pair, prev in undo["old_overlaps"].items():
            if prev is None:
                self.active_overlaps.pop(pair, None)
            else:
                self.active_overlaps[pair] = prev
        for pair, prev_b in undo["old_breathing"].items():
            if prev_b is None:
                self.active_breathing.pop(pair, None)
            else:
                self.active_breathing[pair] = prev_b
        for n_idx, nh in undo["old_net_hpwl"].items():
            self.net_hpwl[n_idx] = nh
        for n_idx, nwh in undo["old_net_whpwl"].items():
            self.net_whpwl[n_idx] = nwh
        for n_idx, nedges in undo["old_net_edges"].items():
            self.net_edges[n_idx] = nedges
        self.crossings = undo["old_crossings"]
        self.weighted_crossings = undo["old_weighted_crossings"]
        self.area = undo["old_area"]

    def raw_metrics(self) -> dict:
        hpwl = math.fsum(self.net_hpwl)
        whpwl = math.fsum(self.net_whpwl)
        overlaps = len(self.active_overlaps)
        overlap_pen = math.fsum(self.active_overlaps[k] for k in sorted(self.active_overlaps))
        breathing_pen = math.fsum(self.active_breathing[k] for k in sorted(self.active_breathing))
        eff_area_w, breath_w, spread_w = _effective_weights(self.weights, self.outline_polygons, self.hparams)
        group_w = self.weights.get("group", 150.0)
        score = (
            self.weights["hpwl"] * whpwl
            + self.weights["cross"] * self.hparams.crossing_weight * self.weighted_crossings
            + eff_area_w * self.area
            + self.weights["overlap"]
            * (
                overlaps
                + 0.05 * overlap_pen
                + self.outline_violations
                + 0.05 * self.outline_pen
                + self.keepout_violations
                + 0.05 * self.keepout_pen
            )
            + group_w * self.group_pen
            + self.interposer_pen
            + self.corridor_pen
            + breath_w * breathing_pen
            + spread_w * self.spread_pen
        )
        return {
            "hpwl": hpwl,
            "weighted_hpwl": whpwl,
            "crossings": self.crossings,
            "weighted_crossings": self.weighted_crossings,
            "area": self.area,
            "overlaps": overlaps,
            "overlap_pen": overlap_pen,
            "breathing_pen": breathing_pen,
            "spread_pen": self.spread_pen,
            "outline_violations": self.outline_violations,
            "outline_pen": self.outline_pen,
            "keepout_violations": self.keepout_violations,
            "keepout_pen": self.keepout_pen,
            "group_violations": self.group_violations,
            "group_pen": self.group_pen,
            "interposer_pen": self.interposer_pen,
            "corridor_pen": self.corridor_pen,
            "score": score,
        }

    def metrics(self) -> dict:
        raw = self.raw_metrics()
        return {
            "hpwl_mm": round(raw["hpwl"], 2),
            "crossings": raw["crossings"],
            "bbox_area_mm2": round(raw["area"], 1),
            "overlaps": raw["overlaps"],
            "outline_violations": raw["outline_violations"],
            "keepout_violations": raw["keepout_violations"],
            "group_violations": raw["group_violations"],
            "score": round(raw["score"], 2),
        }


IncrementalPlacementEvaluator = IncrementalEvaluator


def _evaluate_group_spacing(
    proximity_groups, bboxes, comps, interposer_constraints, bus_corridors, side_bboxes, state,
):
    group_hits: list[int] = []
    group_pens: list[float] = []
    for grp in proximity_groups:
        ghit, gpen = _eval_proximity_group(grp, bboxes, comps)
        group_hits.append(ghit)
        group_pens.append(gpen)
    group_violations = sum(group_hits)
    group_pen = math.fsum(group_pens)

    interposer_pen = math.fsum(
        _eval_interposer(con, comps, state, bboxes) for con in interposer_constraints
    )
    corridor_pen = math.fsum(
        _eval_bus_corridor(corr, comps, state, bboxes) for corr in bus_corridors
    )

    overlaps = 0
    overlap_pens: list[float] = []
    breathing_pens: list[float] = []
    n = len(comps)
    for i in range(n):
        for j in range(i + 1, n):
            hit, pen, br_pen = _pair_overlap_and_breathing(i, j, side_bboxes, comps)
            if hit:
                overlaps += 1
                overlap_pens.append(pen)
            if br_pen > 0.0:
                breathing_pens.append(br_pen)
    overlap_pen = math.fsum(overlap_pens)
    breathing_pen = math.fsum(breathing_pens)
    return group_violations, group_pen, interposer_pen, corridor_pen, overlaps, overlap_pen, breathing_pen


def evaluate_state(
    problem: dict,
    state: list[tuple[float, float, float]],
    weights: dict,
    *,
    hparams: PlacementHyperParams | None = None,
) -> dict:
    hp = hparams or PlacementHyperParams()
    comps = problem["components"]
    if not comps:
        return {
            "hpwl_mm": 0.0,
            "crossings": 0,
            "bbox_area_mm2": 0.0,
            "overlaps": 0,
            "outline_violations": 0,
            "keepout_violations": 0,
            "group_violations": 0,
            "score": 0.0,
        }

    board = problem["board"]
    outline_polygons = problem.get("outline_polygons", [])
    keepout_zones = problem.get("keepout_zones", [])
    proximity_groups = problem.get("proximity_groups", [])
    interposer_constraints = problem.get("interposer_constraints", [])
    bus_corridors = problem.get("bus_corridors", [])
    net_weights_map = problem.get("net_weights", {})
    net_pins = problem["net_pins"]

    side_bboxes: list[dict[str, tuple[float, float, float, float]]] = []
    bboxes: list[tuple[float, float, float, float]] = []
    outline_hits: list[int] = []
    outline_pens: list[float] = []
    keepout_hits: list[int] = []
    keepout_pens: list[float] = []
    for c, (x, y, r) in zip(comps, state):
        sb, bb = _comp_geom(c, x, y, r)
        side_bboxes.append(sb)
        bboxes.append(bb)
        ohit, open_val = _comp_outline(c, bb, board, outline_polygons)
        outline_hits.append(ohit)
        outline_pens.append(open_val)
        khit, kpen_val = _comp_keepout(c, sb, keepout_zones)
        keepout_hits.append(khit)
        keepout_pens.append(kpen_val)

    outline_violations = sum(outline_hits)
    outline_pen = math.fsum(outline_pens)
    keepout_violations = sum(keepout_hits)
    keepout_pen = math.fsum(keepout_pens)

    group_violations, group_pen, interposer_pen, corridor_pen, overlaps, overlap_pen, breathing_pen = _evaluate_group_spacing(
        proximity_groups, bboxes, comps, interposer_constraints, bus_corridors, side_bboxes, state,
    )

    grid_info = _build_spread_grid(board, outline_polygons, keepout_zones)
    comp_cells = [_comp_grid_contrib(c, bb, grid_info) for c, bb in zip(comps, bboxes)]
    spread_pen = _eval_spread_from_contribs(comp_cells, grid_info)

    mst_edges: list[tuple] = []
    net_hpwls: list[float] = []
    net_whpwls: list[float] = []
    for net_name, pins in _active_signal_nets(net_pins):
        nw = float(net_weights_map.get(net_name, 1.0))
        nh, nedges = _eval_net(pins, comps, state, nw)
        net_hpwls.append(nh)
        net_whpwls.append(nh * nw)
        mst_edges.extend(nedges)
    hpwl = math.fsum(net_hpwls)
    whpwl = math.fsum(net_whpwls)
    crossings, weighted_crossings = _count_cross_internal(mst_edges)

    mov_boxes = [b for c, b in zip(comps, bboxes) if not c["locked"]] or bboxes
    bbox_w = max(b[2] for b in mov_boxes) - min(b[0] for b in mov_boxes)
    bbox_h = max(b[3] for b in mov_boxes) - min(b[1] for b in mov_boxes)
    area = bbox_w * bbox_h

    eff_area_w, breath_w, spread_w = _effective_weights(weights, outline_polygons, hp)
    group_w = weights.get("group", 150.0)
    score = (
        weights["hpwl"] * whpwl
        + weights["cross"] * hp.crossing_weight * weighted_crossings
        + eff_area_w * area
        + weights["overlap"]
        * (
            overlaps
            + 0.05 * overlap_pen
            + outline_violations
            + 0.05 * outline_pen
            + keepout_violations
            + 0.05 * keepout_pen
        )
        + group_w * group_pen
        + interposer_pen
        + corridor_pen
        + breath_w * breathing_pen
        + spread_w * spread_pen
    )
    return {
        "hpwl_mm": round(hpwl, 2),
        "crossings": crossings,
        "bbox_area_mm2": round(area, 1),
        "overlaps": overlaps,
        "outline_violations": outline_violations,
        "keepout_violations": keepout_violations,
        "group_violations": group_violations,
        "score": round(score, 2),
    }
