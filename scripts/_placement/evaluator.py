"""Full and incremental placement evaluators (HPWL, MST crossings, Courtyard collisions)."""

from __future__ import annotations

import math

from _sexp import is_gnd_name

from .geometry import (
    _comp_geom,
    _comp_keepout,
    _comp_outline,
    bbox_edge_gap,
    pad_world_xy,
    segments_intersect,
)

MODE_WEIGHTS = {
    "balanced": {"hpwl": 1.0, "cross": 12.0, "area": 0.08, "overlap": 5000.0, "group": 150.0},
    "zero-jumper": {"hpwl": 0.8, "cross": 35.0, "area": 0.03, "overlap": 6000.0, "group": 150.0},
    "compact": {"hpwl": 1.2, "cross": 8.0, "area": 0.25, "overlap": 6000.0, "group": 150.0},
}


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


def _pair_overlap(
    i: int,
    j: int,
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    comps: list[dict],
) -> tuple[bool, float]:
    ci = comps[i]
    cj = comps[j]
    if (ci["locked"] and cj["locked"]) or ci["ref"].upper().startswith("JMP") or cj["ref"].upper().startswith("JMP"):
        return False, 0.0
    sbi = side_bboxes[i]
    sbj = side_bboxes[j]
    hit = False
    pen = 0.0
    for side in ("F.Cu", "B.Cu"):
        bi = sbi.get(side)
        bj = sbj.get(side)
        if bi is None or bj is None:
            continue
        ox = min(bi[2], bj[2]) - max(bi[0], bj[0])
        oy = min(bi[3], bj[3]) - max(bi[1], bj[1])
        if ox > 1e-9 and oy > 1e-9:
            hit = True
            pen += ox * oy + 0.25 * min(ox, oy)
    return hit, pen


def _eval_net(
    pins: list[tuple[int, float, float]],
    comps: list[dict],
    state: list[tuple[float, float, float]],
) -> tuple[float, list[tuple[tuple[float, float], tuple[float, float], int, int, float, float, float, float]]]:
    pts = [(idx, *pad_world_xy(comps[idx], lx, ly, *state[idx])) for idx, lx, ly in pins]
    xs = [p[1] for p in pts]
    ys = [p[2] for p in pts]
    hpwl = (max(xs) - min(xs)) + (max(ys) - min(ys))

    edges: list[tuple[tuple[float, float], tuple[float, float], int, int, float, float, float, float]] = []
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
            edges.append(((x1, y1), (x2, y2), cu, cv, minx, miny, maxx, maxy))
    return hpwl, edges


def _edges_cross_pair(e1: tuple, e2: tuple) -> bool:
    if e1[6] <= e2[4] or e2[6] <= e1[4] or e1[7] <= e2[5] or e2[7] <= e1[5]:
        return False
    u1, v1 = e1[2], e1[3]
    u2, v2 = e2[2], e2[3]
    if u1 == u2 or u1 == v2 or v1 == u2 or v1 == v2:
        return False
    return segments_intersect(e1[0], e1[1], e2[0], e2[1])


def _count_cross_between(edges_a: list[tuple], edges_b: list[tuple]) -> int:
    cnt = 0
    for e1 in edges_a:
        for e2 in edges_b:
            if _edges_cross_pair(e1, e2):
                cnt += 1
    return cnt


def _count_cross_internal(edges: list[tuple]) -> int:
    cnt = 0
    m = len(edges)
    for i in range(m):
        e1 = edges[i]
        for j in range(i + 1, m):
            if _edges_cross_pair(e1, edges[j]):
                cnt += 1
    return cnt


def _active_signal_nets(net_pins: dict[str, list[tuple[int, float, float]]]) -> list[tuple[str, list[tuple[int, float, float]]]]:
    return [
        (net_name, pins)
        for net_name, pins in net_pins.items()
        if not is_gnd_name(net_name) and len(pins) >= 2
    ]


class IncrementalEvaluator:
    """Fast incremental placement evaluator maintaining exact parity with `evaluate_state`."""

    def __init__(
        self,
        problem: dict,
        init_state: list[tuple[float, float, float]],
        weights: dict,
    ) -> None:
        self.problem = problem
        self.comps: list[dict] = problem["components"]
        self.board: tuple[float, float, float, float] = problem["board"]
        self.outline_polygons: list[list[tuple[float, float]]] = problem.get("outline_polygons", [])
        self.keepout_zones: list[dict] = problem.get("keepout_zones", [])
        self.proximity_groups: list[dict] = problem.get("proximity_groups", [])
        self.weights = weights
        self.n = len(self.comps)
        self.state: list[tuple[float, float, float]] = list(init_state)

        self.active_nets = _active_signal_nets(problem["net_pins"])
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

        mov = [i for i, c in enumerate(self.comps) if not c["locked"]]
        self.mov_indices: list[int] = mov if mov else list(range(self.n))
        self.mov_set: set[int] = set(self.mov_indices)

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

        self.active_overlaps: dict[tuple[int, int], float] = {}
        for i in range(self.n):
            for j in range(i + 1, self.n):
                hit, pen = _pair_overlap(i, j, self.side_bboxes, self.comps)
                if hit:
                    self.active_overlaps[(i, j)] = pen

        self.net_hpwl: list[float] = []
        self.net_edges: list[list[tuple]] = []
        for _, pins in self.active_nets:
            nh, nedges = _eval_net(pins, self.comps, self.state)
            self.net_hpwl.append(nh)
            self.net_edges.append(nedges)

        all_edges = [e for edges in self.net_edges for e in edges]
        self.crossings = _count_cross_internal(all_edges)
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
        ev.weights = self.weights
        ev.n = self.n
        ev.state = list(self.state)
        ev.active_nets = self.active_nets
        ev.comp_nets = self.comp_nets
        ev.comp_groups = self.comp_groups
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
        ev.active_overlaps = dict(self.active_overlaps)
        ev.net_hpwl = list(self.net_hpwl)
        ev.net_edges = list(self.net_edges)
        ev.crossings = self.crossings
        ev.area = self.area
        return ev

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
        old_area = self.area
        old_crossings = self.crossings

        dirty_net_set: set[int] = set()
        dirty_group_set: set[int] = set()
        area_dirty = False
        for k, (nx, ny, nrot) in effective.items():
            self.state[k] = (nx, ny, nrot)
            sb, bb = _comp_geom(self.comps[k], nx, ny, nrot)
            self.side_bboxes[k] = sb
            self.bboxes[k] = bb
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
            if k in self.mov_set:
                area_dirty = True

        self.outline_pen = math.fsum(self.outline_pens)
        self.keepout_pen = math.fsum(self.keepout_pens)
        if area_dirty:
            self.area = self._compute_area()

        dirty_groups = sorted(dirty_group_set)
        old_groups = {g_idx: (self.group_hits[g_idx], self.group_pens[g_idx]) for g_idx in dirty_groups}
        if dirty_groups:
            for g_idx in dirty_groups:
                ghit, gpen = _eval_proximity_group(self.proximity_groups[g_idx], self.bboxes, self.comps)
                self.group_violations += ghit - self.group_hits[g_idx]
                self.group_hits[g_idx] = ghit
                self.group_pens[g_idx] = gpen
            self.group_pen = math.fsum(self.group_pens)

        old_overlaps: dict[tuple[int, int], float | None] = {}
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
                hit, pen = _pair_overlap(a, b, self.side_bboxes, self.comps)
                if hit:
                    self.active_overlaps[pair] = pen
                else:
                    self.active_overlaps.pop(pair, None)

        dirty_nets = sorted(dirty_net_set)
        old_net_hpwl = {n_idx: self.net_hpwl[n_idx] for n_idx in dirty_nets}
        old_net_edges = {n_idx: self.net_edges[n_idx] for n_idx in dirty_nets}

        if dirty_nets:
            old_dirty_edges = [e for n_idx in dirty_nets for e in self.net_edges[n_idx]]
            unaffected_edges = [
                e for n_idx, edges in enumerate(self.net_edges) if n_idx not in dirty_net_set for e in edges
            ]
            old_c = _count_cross_between(old_dirty_edges, unaffected_edges) + _count_cross_internal(old_dirty_edges)

            for n_idx in dirty_nets:
                nh, nedges = _eval_net(self.active_nets[n_idx][1], self.comps, self.state)
                self.net_hpwl[n_idx] = nh
                self.net_edges[n_idx] = nedges

            new_dirty_edges = [e for n_idx in dirty_nets for e in self.net_edges[n_idx]]
            new_c = _count_cross_between(new_dirty_edges, unaffected_edges) + _count_cross_internal(new_dirty_edges)
            self.crossings += new_c - old_c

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
            "old_overlaps": old_overlaps,
            "old_net_hpwl": old_net_hpwl,
            "old_net_edges": old_net_edges,
            "old_crossings": old_crossings,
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
        for pair, prev in undo["old_overlaps"].items():
            if prev is None:
                self.active_overlaps.pop(pair, None)
            else:
                self.active_overlaps[pair] = prev
        for n_idx, nh in undo["old_net_hpwl"].items():
            self.net_hpwl[n_idx] = nh
        for n_idx, nedges in undo["old_net_edges"].items():
            self.net_edges[n_idx] = nedges
        self.crossings = undo["old_crossings"]
        self.area = undo["old_area"]

    def raw_metrics(self) -> dict:
        hpwl = math.fsum(self.net_hpwl)
        overlaps = len(self.active_overlaps)
        overlap_pen = math.fsum(self.active_overlaps[k] for k in sorted(self.active_overlaps))
        group_w = self.weights.get("group", 150.0)
        score = (
            self.weights["hpwl"] * hpwl
            + self.weights["cross"] * self.crossings
            + self.weights["area"] * self.area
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
        )
        return {
            "hpwl": hpwl,
            "crossings": self.crossings,
            "area": self.area,
            "overlaps": overlaps,
            "overlap_pen": overlap_pen,
            "outline_violations": self.outline_violations,
            "outline_pen": self.outline_pen,
            "keepout_violations": self.keepout_violations,
            "keepout_pen": self.keepout_pen,
            "group_violations": self.group_violations,
            "group_pen": self.group_pen,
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


def evaluate_state(problem: dict, state: list[tuple[float, float, float]], weights: dict) -> dict:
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

    group_hits: list[int] = []
    group_pens: list[float] = []
    for grp in proximity_groups:
        ghit, gpen = _eval_proximity_group(grp, bboxes, comps)
        group_hits.append(ghit)
        group_pens.append(gpen)
    group_violations = sum(group_hits)
    group_pen = math.fsum(group_pens)

    overlaps = 0
    overlap_pens: list[float] = []
    n = len(comps)
    for i in range(n):
        for j in range(i + 1, n):
            hit, pen = _pair_overlap(i, j, side_bboxes, comps)
            if hit:
                overlaps += 1
                overlap_pens.append(pen)
    overlap_pen = math.fsum(overlap_pens)

    mst_edges: list[tuple] = []
    net_hpwls: list[float] = []
    for _, pins in _active_signal_nets(net_pins):
        nh, nedges = _eval_net(pins, comps, state)
        net_hpwls.append(nh)
        mst_edges.extend(nedges)
    hpwl = math.fsum(net_hpwls)
    crossings = _count_cross_internal(mst_edges)

    mov_boxes = [b for c, b in zip(comps, bboxes) if not c["locked"]] or bboxes
    bbox_w = max(b[2] for b in mov_boxes) - min(b[0] for b in mov_boxes)
    bbox_h = max(b[3] for b in mov_boxes) - min(b[1] for b in mov_boxes)
    area = bbox_w * bbox_h

    group_w = weights.get("group", 150.0)
    score = (
        weights["hpwl"] * hpwl
        + weights["cross"] * crossings
        + weights["area"] * area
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
