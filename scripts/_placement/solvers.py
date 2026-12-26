"""Force-Directed, Simulated Annealing, and Genetic Algorithm placement solvers."""

from __future__ import annotations

import math
import random
from collections import defaultdict

from _sexp import is_gnd_name

from .evaluator import IncrementalEvaluator, PlacementHyperParams
from .geometry import (
    _union_side_bboxes,
    bbox_edge_gap,
    bbox_intersects_polygon,
    clamp_to_board,
    comp_side_bboxes,
    snap_to_grid,
)


def adaptive_solver_budget(num_movable: int, *, sa_steps_scale: float = 1.0) -> dict[str, int]:
    """Scale FD/SA/GA iteration budgets by movable component count."""
    n = max(0, int(num_movable))
    if n <= 40:
        base_sa = 500
        sa_iters = base_sa if sa_steps_scale == 1.0 else max(1, int(round(base_sa * sa_steps_scale)))
        return {
            "fd_steps": 80,
            "sa_iters": sa_iters,
            "ga_pop_size": 18,
            "ga_generations": 28,
        }
    base_sa = min(3000, max(500, n * 12))
    sa_iters = base_sa if sa_steps_scale == 1.0 else max(1, int(round(base_sa * sa_steps_scale)))
    return {
        "fd_steps": min(160, max(80, int(60 + 0.5 * n))),
        "sa_iters": sa_iters,
        "ga_pop_size": 18 if n <= 60 else (14 if n <= 120 else 10),
        "ga_generations": 28 if n <= 60 else (18 if n <= 120 else 12),
    }


def _spatial_candidate_pairs(
    bboxes: list[tuple[float, float, float, float]],
    margin: float = 0.5,
) -> list[tuple[int, int]]:
    n = len(bboxes)
    if n <= 40:
        return [(i, j) for i in range(n) for j in range(i + 1, n)]
    widths = [max(0.5, b[2] - b[0]) for b in bboxes]
    heights = [max(0.5, b[3] - b[1]) for b in bboxes]
    widths.sort()
    heights.sort()
    med_dim = max(widths[n // 2], heights[n // 2])
    cell = max(4.0, med_dim * 2.0 + 2.0 * margin)
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (x1, y1, x2, y2) in enumerate(bboxes):
        gx0 = math.floor((x1 - margin) / cell)
        gx1 = math.floor((x2 + margin) / cell)
        gy0 = math.floor((y1 - margin) / cell)
        gy1 = math.floor((y2 + margin) / cell)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                grid[(gx, gy)].append(idx)
    pairs: set[tuple[int, int]] = set()
    for bucket in grid.values():
        m = len(bucket)
        if m < 2:
            continue
        for a_i in range(m):
            ia = bucket[a_i]
            for b_i in range(a_i + 1, m):
                ib = bucket[b_i]
                pairs.add((ia, ib) if ia < ib else (ib, ia))
    return sorted(pairs)


def _apply_placement_constraint_forces(
    proximity_groups, bboxes, comps, state, forces, interposer_constraints, side_bboxes, keepout_zones,
):
    for grp in proximity_groups:
        a_idx = grp["anchor_idx"]
        max_dist = grp["max_dist_mm"]
        gw = grp.get("weight", 1.0)
        a_box = bboxes[a_idx]
        a_locked = comps[a_idx]["locked"]
        for m_idx in grp["member_indices"]:
            if a_locked and comps[m_idx]["locked"]:
                continue
            gap = bbox_edge_gap(a_box, bboxes[m_idx])
            target_gap = 0.8 * max_dist
            if gap > target_gap:
                dx = state[a_idx][0] - state[m_idx][0]
                dy = state[a_idx][1] - state[m_idx][1]
                dist = math.hypot(dx, dy)
                if dist > 1e-6:
                    pull = min(12.0, (gap - target_gap) * 1.8 * gw)
                    ux, uy = dx / dist, dy / dist
                    if a_locked:
                        forces[m_idx][0] += pull * ux
                        forces[m_idx][1] += pull * uy
                    else:
                        forces[m_idx][0] += 0.85 * pull * ux
                        forces[m_idx][1] += 0.85 * pull * uy
                        forces[a_idx][0] -= 0.15 * pull * ux
                        forces[a_idx][1] -= 0.15 * pull * uy

    for con in interposer_constraints:
        p_idx = con["comp_idx"]
        if comps[p_idx]["locked"]:
            continue
        ic_bb = bboxes[con["ic_idx"]]
        conn_bb = bboxes[con["conn_idx"]]
        mid_x = 0.5 * (0.5 * (ic_bb[0] + ic_bb[2]) + 0.5 * (conn_bb[0] + conn_bb[2]))
        mid_y = 0.5 * (0.5 * (ic_bb[1] + ic_bb[3]) + 0.5 * (conn_bb[1] + conn_bb[3]))
        forces[p_idx][0] += (mid_x - state[p_idx][0]) * 0.45
        forces[p_idx][1] += (mid_y - state[p_idx][1]) * 0.45

    for i, j in _spatial_candidate_pairs(bboxes, margin=0.5):
        sbi = side_bboxes[i]
        sbj = side_bboxes[j]
        for side in ("F.Cu", "B.Cu"):
            bi = sbi.get(side)
            bj = sbj.get(side)
            if bi is None or bj is None:
                continue
            ox = min(bi[2], bj[2]) - max(bi[0], bj[0])
            oy = min(bi[3], bj[3]) - max(bi[1], bj[1])
            if ox > -0.5 and oy > -0.5:
                acx, acy = 0.5 * (bi[0] + bi[2]), 0.5 * (bi[1] + bi[3])
                bcx, bcy = 0.5 * (bj[0] + bj[2]), 0.5 * (bj[1] + bj[3])
                dx = acx - bcx
                dy = acy - bcy
                if abs(dx) < 1e-3 and abs(dy) < 1e-3:
                    dx, dy = 1.0, 0.5
                dist = math.hypot(dx, dy)
                push = (max(0.5, ox + 1.5) + max(0.5, oy + 1.5)) * 1.4
                fx, fy = push * (dx / dist), push * (dy / dist)
                forces[i][0] += fx
                forces[i][1] += fy
                forces[j][0] -= fx
                forces[j][1] -= fy

    if keepout_zones:
        for i, c in enumerate(comps):
            if c["locked"] or c["ref"].upper().startswith("JMP"):
                continue
            sbi = side_bboxes[i]
            for kz in keepout_zones:
                kz_sides = kz["sides"]
                if not kz_sides:
                    continue
                kbb = kz["bbox"]
                for side, bb in sbi.items():
                    if side not in kz_sides:
                        continue
                    ox = min(bb[2], kbb[2]) - max(bb[0], kbb[0])
                    oy = min(bb[3], kbb[3]) - max(bb[1], kbb[1])
                    if ox <= -0.5 or oy <= -0.5:
                        continue
                    if bbox_intersects_polygon(bb, kz["polygon"], kbb) or (ox > -0.5 and oy > -0.5):
                        bcx, bcy = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
                        kcx, kcy = kz["centroid"]
                        dx, dy = bcx - kcx, bcy - kcy
                        if abs(dx) < 1e-3 and abs(dy) < 1e-3:
                            dx, dy = 0.0, 1.0
                        dist = math.hypot(dx, dy)
                        push = (max(0.5, ox + 1.5) + max(0.5, oy + 1.5)) * 2.5
                        forces[i][0] += push * (dx / dist)
                        forces[i][1] += push * (dy / dist)
                        break


def run_force_directed(
    problem: dict,
    base_state: list[tuple[float, float, float]],
    weights: dict,
    steps: int | None = None,
    *,
    hparams: PlacementHyperParams | None = None,
) -> list[tuple[float, float, float]]:
    del hparams
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    keepout_zones = problem.get("keepout_zones", [])
    proximity_groups = problem.get("proximity_groups", [])
    interposer_constraints = problem.get("interposer_constraints", [])
    net_weights = problem.get("net_weights", {})
    state = list(base_state)
    if not comps:
        return state

    if steps is None:
        movable_cnt = sum(1 for c in comps if not c["locked"])
        steps = adaptive_solver_budget(movable_cnt)["fd_steps"]

    adj: dict[tuple[int, int], float] = defaultdict(float)
    for net_name, pins in problem["net_pins"].items():
        if is_gnd_name(net_name) or len(pins) < 2 or len(pins) > 12:
            continue
        cids = list({p[0] for p in pins})
        w = float(net_weights.get(net_name, 1.0)) / max(1, len(cids) - 1)
        for i in range(len(cids)):
            for j in range(i + 1, len(cids)):
                a, b = min(cids[i], cids[j]), max(cids[i], cids[j])
                adj[(a, b)] += w

    n = len(comps)
    for step in range(steps):
        lr = 0.35 * (1.0 - step / steps) + 0.04
        forces = [[0.0, 0.0] for _ in range(n)]
        for (i, j), w in adj.items():
            dx = state[j][0] - state[i][0]
            dy = state[j][1] - state[i][1]
            forces[i][0] += w * dx * 0.25
            forces[i][1] += w * dy * 0.25
            forces[j][0] -= w * dx * 0.25
            forces[j][1] -= w * dy * 0.25

        side_bboxes = [comp_side_bboxes(c, *s) for c, s in zip(comps, state)]
        bboxes = [_union_side_bboxes(sb) for sb in side_bboxes]

        _apply_placement_constraint_forces(
            proximity_groups, bboxes, comps, state, forces, interposer_constraints, side_bboxes, keepout_zones,
        )

        for i, c in enumerate(comps):
            if c["locked"]:
                continue
            nx = state[i][0] + max(-4.0, min(4.0, forces[i][0] * lr))
            ny = state[i][1] + max(-4.0, min(4.0, forces[i][1] * lr))
            nx, ny = clamp_to_board(c, nx, ny, state[i][2], board, outline_polygons, outline_anchor)
            state[i] = (nx, ny, state[i][2])
    return state


def _propose_annealing_moves(
    rng, group_pairs, ev, grid_mm, step, iters, comps, board, outline_polygons, outline_anchor, keepout_zones,
    movable, temp, t_start,
):
    move_type = rng.random()
    changes: dict[int, tuple[float, float, float]] = {}

    did_targeted = False
    if group_pairs and move_type < 0.12:
        a_idx, m_idx, md = rng.choice(group_pairs)
        a_bb = ev.bboxes[a_idx]
        m_bb = ev.bboxes[m_idx]
        m_hw = 0.5 * (m_bb[2] - m_bb[0])
        m_hh = 0.5 * (m_bb[3] - m_bb[1])
        acx, acy = 0.5 * (a_bb[0] + a_bb[2]), 0.5 * (a_bb[1] + a_bb[3])
        gap_target = rng.uniform(0.2, max(0.3, min(md, 0.85 * md)))
        side_choice = rng.randrange(4)
        if side_choice == 0:
            tx = a_bb[2] + gap_target + m_hw
            ty = rng.uniform(a_bb[1] - m_hh, a_bb[3] + m_hh)
        elif side_choice == 1:
            tx = a_bb[0] - gap_target - m_hw
            ty = rng.uniform(a_bb[1] - m_hh, a_bb[3] + m_hh)
        elif side_choice == 2:
            tx = rng.uniform(a_bb[0] - m_hw, a_bb[2] + m_hw)
            ty = a_bb[3] + gap_target + m_hh
        else:
            tx = rng.uniform(a_bb[0] - m_hw, a_bb[2] + m_hw)
            ty = a_bb[1] - gap_target - m_hh
        pose = ev.state[m_idx]
        m_cx_off = (0.5 * (m_bb[0] + m_bb[2])) - pose[0]
        m_cy_off = (0.5 * (m_bb[1] + m_bb[3])) - pose[1]
        nx = tx - m_cx_off
        ny = ty - m_cy_off
        if grid_mm and step > int(0.7 * iters):
            nx = snap_to_grid(nx, grid_mm)
            ny = snap_to_grid(ny, grid_mm)
        nx, ny = clamp_to_board(comps[m_idx], nx, ny, pose[2], board, outline_polygons, outline_anchor)
        changes[m_idx] = (nx, ny, pose[2])
        did_targeted = True
    elif keepout_zones and ev.keepout_violations > 0 and move_type < 0.22:
        viol_idxs = [idx for idx in movable if ev.keepout_hits[idx] > 0]
        if viol_idxs:
            idx = rng.choice(viol_idxs)
            pose = ev.state[idx]
            bb = ev.bboxes[idx]
            kz = rng.choice(keepout_zones)
            kbb = kz["bbox"]
            hw = 0.5 * (bb[2] - bb[0])
            hh = 0.5 * (bb[3] - bb[1])
            cx_off = 0.5 * (bb[0] + bb[2]) - pose[0]
            cy_off = 0.5 * (bb[1] + bb[3]) - pose[1]
            exit_dir = rng.randrange(4)
            if exit_dir == 0:
                nx, ny = kbb[0] - hw - 0.5 - cx_off, pose[1]
            elif exit_dir == 1:
                nx, ny = kbb[2] + hw + 0.5 - cx_off, pose[1]
            elif exit_dir == 2:
                nx, ny = pose[0], kbb[1] - hh - 0.5 - cy_off
            else:
                nx, ny = pose[0], kbb[3] + hh + 0.5 - cy_off
            nx, ny = clamp_to_board(comps[idx], nx, ny, pose[2], board, outline_polygons, outline_anchor)
            changes[idx] = (nx, ny, pose[2])
            did_targeted = True

    if not did_targeted:
        if move_type < 0.60:
            idx = rng.choice(movable)
            pose = ev.state[idx]
            scale = 8.0 * (temp / t_start) + 1.2
            nx = pose[0] + rng.uniform(-scale, scale)
            ny = pose[1] + rng.uniform(-scale, scale)
            if grid_mm and step > int(0.75 * iters):
                nx = snap_to_grid(nx, grid_mm)
                ny = snap_to_grid(ny, grid_mm)
            nx, ny = clamp_to_board(comps[idx], nx, ny, pose[2], board, outline_polygons, outline_anchor)
            changes[idx] = (nx, ny, pose[2])
        elif move_type < 0.88:
            idx = rng.choice(movable)
            pose = ev.state[idx]
            nrot = rng.choice([0.0, 90.0, 180.0, 270.0])
            nx, ny = clamp_to_board(comps[idx], pose[0], pose[1], nrot, board, outline_polygons, outline_anchor)
            changes[idx] = (nx, ny, nrot)
        else:
            if len(movable) >= 2:
                i1, i2 = rng.sample(movable, 2)
                p1, p2 = ev.state[i1], ev.state[i2]
                x1, y1 = clamp_to_board(comps[i1], p2[0], p2[1], p1[2], board, outline_polygons, outline_anchor)
                x2, y2 = clamp_to_board(comps[i2], p1[0], p1[1], p2[2], board, outline_polygons, outline_anchor)
                changes[i1] = (x1, y1, p1[2])
                changes[i2] = (x2, y2, p2[2])
    return changes


def run_simulated_annealing(
    problem: dict,
    start_state: list[tuple[float, float, float]],
    weights: dict,
    rng: random.Random,
    iters: int | None = None,
    *,
    grid_mm: float | None = None,
    hparams: PlacementHyperParams | None = None,
) -> list[tuple[float, float, float]]:
    hp = hparams or PlacementHyperParams()
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    keepout_zones = problem.get("keepout_zones", [])
    proximity_groups = problem.get("proximity_groups", [])
    movable = [i for i, c in enumerate(comps) if not c["locked"]]
    if not movable:
        return list(start_state)

    if iters is None:
        iters = adaptive_solver_budget(len(movable), sa_steps_scale=hp.sa_steps_scale)["sa_iters"]

    group_pairs: list[tuple[int, int, float]] = []
    for grp in proximity_groups:
        a_idx = grp["anchor_idx"]
        md = grp["max_dist_mm"]
        for m_idx in grp["member_indices"]:
            if not comps[m_idx]["locked"]:
                group_pairs.append((a_idx, m_idx, md))

    ev = IncrementalEvaluator(problem, start_state, weights, hparams=hp)
    init_m = ev.raw_metrics()
    cur_score = init_m["score"]
    best = list(ev.state)
    best_score = cur_score
    best_feasible = (
        init_m["overlaps"] == 0
        and init_m["outline_violations"] == 0
        and init_m["keepout_violations"] == 0
    )
    ref_best_score = best_score
    window = max(15, iters // 40)
    stagnant_windows = 0
    cool_half = int(0.4 * iters)

    t_start, t_end = 120.0, 0.5
    for step in range(iters):
        temp = t_start * ((t_end / t_start) ** (step / max(1, iters - 1)))
        changes = _propose_annealing_moves(
            rng, group_pairs, ev, grid_mm, step, iters, comps, board, outline_polygons, outline_anchor,
            keepout_zones, movable, temp, t_start,
        )

        undo = ev.apply_moves(changes)
        cand_m = ev.raw_metrics()
        cand_score = cand_m["score"]
        delta = cand_score - cur_score
        if delta <= 0 or rng.random() < math.exp(-delta / max(temp, 1e-6)):
            cur_score = cand_score
            if cur_score < best_score:
                best_score = cur_score
                best = list(ev.state)
                best_feasible = (
                    cand_m["overlaps"] == 0
                    and cand_m["outline_violations"] == 0
                    and cand_m["keepout_violations"] == 0
                )
        else:
            ev.rollback(undo)
        if step >= cool_half and (step + 1) % window == 0:
            denom = max(abs(ref_best_score), 1.0)
            if (ref_best_score - best_score) / denom < 0.005:
                stagnant_windows += 1
                if stagnant_windows >= 15 and best_feasible:
                    break
            else:
                ref_best_score = best_score
                stagnant_windows = 0
    return best


def sweep_ic_rotations(
    problem: dict,
    start_state: list[tuple[float, float, float]],
    weights: dict,
    *,
    min_pins: int = 16,
    ignore_overlap_first: bool = False,
    grid_mm: float | None = None,
    hparams: PlacementHyperParams | None = None,
) -> list[tuple[float, float, float]]:
    """Deterministic 4-way rotation sweep (0/90/180/270 deg) for unlocked >=16-pin ICs."""
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    ic_indices = sorted(
        (i for i, c in enumerate(comps) if not c["locked"] and len(c["pads"]) >= min_pins),
        key=lambda i: -len(comps[i]["pads"]),
    )
    if not ic_indices:
        return list(start_state)

    eff_weights = dict(weights)
    if ignore_overlap_first:
        eff_weights["overlap"] = 0.0

    ev = IncrementalEvaluator(problem, start_state, eff_weights, hparams=hparams)
    for _ in range(2):
        improved_any = False
        for idx in ic_indices:
            cur_pose = ev.state[idx]
            best_pose = cur_pose
            best_score = ev.raw_metrics()["score"]
            for rot in (0.0, 90.0, 180.0, 270.0):
                nx, ny = clamp_to_board(comps[idx], cur_pose[0], cur_pose[1], rot, board, outline_polygons, outline_anchor)
                if grid_mm is not None and grid_mm > 0.0:
                    nx = snap_to_grid(nx, grid_mm)
                    ny = snap_to_grid(ny, grid_mm)
                cand_pose = (nx, ny, rot)
                if cand_pose == cur_pose:
                    continue
                undo = ev.apply_moves({idx: cand_pose})
                sc = ev.raw_metrics()["score"]
                ev.rollback(undo)
                if sc < best_score - 1e-6:
                    best_score = sc
                    best_pose = cand_pose
            if best_pose != cur_pose:
                ev.apply_moves({idx: best_pose})
                improved_any = True
        if not improved_any:
            break
    return list(ev.state)


def run_genetic_algorithm(
    problem: dict,
    seeds: list[list[tuple[float, float, float]]],
    weights: dict,
    rng: random.Random,
    pop_size: int | None = None,
    generations: int | None = None,
    *,
    hparams: PlacementHyperParams | None = None,
) -> list[tuple[float, float, float]]:
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    movable = [i for i, c in enumerate(comps) if not c["locked"]]
    if not movable:
        return list(seeds[0])

    budget = adaptive_solver_budget(len(movable))
    if pop_size is None:
        pop_size = budget["ga_pop_size"]
    if generations is None:
        generations = budget["ga_generations"]

    seed_evs = [IncrementalEvaluator(problem, s, weights, hparams=hparams) for s in seeds]
    scored: list[tuple[float, list[tuple[float, float, float]], IncrementalEvaluator]] = []
    for s, ev in zip(seeds, seed_evs):
        scored.append((ev.raw_metrics()["score"], list(s), ev))

    while len(scored) < pop_size:
        s_idx = rng.randrange(len(seeds))
        base_ind = seeds[s_idx]
        ind = list(base_ind)
        diff: dict[int, tuple[float, float, float]] = {}
        for idx in movable:
            if rng.random() < 0.4:
                nx = ind[idx][0] + rng.uniform(-6.0, 6.0)
                ny = ind[idx][1] + rng.uniform(-6.0, 6.0)
                nrot = rng.choice([0.0, 90.0, 180.0, 270.0]) if rng.random() < 0.3 else ind[idx][2]
                nx, ny = clamp_to_board(comps[idx], nx, ny, nrot, board, outline_polygons, outline_anchor)
                pose = (nx, ny, nrot)
                ind[idx] = pose
                if pose != base_ind[idx]:
                    diff[idx] = pose
        ev = seed_evs[s_idx].clone()
        ev.apply_moves(diff)
        scored.append((ev.raw_metrics()["score"], ind, ev))

    tourn_k = min(3, len(scored))
    elite_count = min(2, pop_size)
    ref_best_score = min(t[0] for t in scored)
    stagnant_gens = 0
    for _ in range(generations):
        scored.sort(key=lambda t: t[0])
        cur_best_score = scored[0][0]
        cur_best_m = scored[0][2].raw_metrics()
        cur_feasible = (
            cur_best_m["overlaps"] == 0
            and cur_best_m["outline_violations"] == 0
            and cur_best_m["keepout_violations"] == 0
        )
        denom = max(abs(ref_best_score), 1.0)
        if (ref_best_score - cur_best_score) / denom < 0.005:
            stagnant_gens += 1
            if stagnant_gens >= 15 and cur_feasible:
                break
        else:
            ref_best_score = cur_best_score
            stagnant_gens = 0

        next_scored: list[tuple[float, list[tuple[float, float, float]], IncrementalEvaluator]] = [
            (scored[i][0], list(scored[i][1]), scored[i][2].clone()) for i in range(elite_count)
        ]

        while len(next_scored) < pop_size:
            _, p1, p1_ev = min(rng.sample(scored, tourn_k), key=lambda t: t[0])
            _, p2, _ = min(rng.sample(scored, tourn_k), key=lambda t: t[0])
            child = list(p1)
            diff = {}
            for idx in movable:
                pose = p2[idx] if rng.random() < 0.5 else p1[idx]
                if rng.random() < 0.15:
                    nx = pose[0] + rng.uniform(-5.0, 5.0)
                    ny = pose[1] + rng.uniform(-5.0, 5.0)
                    nrot = rng.choice([0.0, 90.0, 180.0, 270.0]) if rng.random() < 0.25 else pose[2]
                    nx, ny = clamp_to_board(comps[idx], nx, ny, nrot, board, outline_polygons, outline_anchor)
                    pose = (nx, ny, nrot)
                child[idx] = pose
                if pose != p1[idx]:
                    diff[idx] = pose
            child_ev = p1_ev.clone()
            child_ev.apply_moves(diff)
            next_scored.append((child_ev.raw_metrics()["score"], child, child_ev))
        scored = next_scored

    scored.sort(key=lambda t: t[0])
    return scored[0][1]
