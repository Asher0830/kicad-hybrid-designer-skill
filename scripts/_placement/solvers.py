"""Force-Directed, Simulated Annealing, and Genetic Algorithm placement solvers."""

from __future__ import annotations

import math
import random
from collections import defaultdict

from _sexp import is_gnd_name

from .evaluator import IncrementalEvaluator
from .geometry import clamp_to_board, comp_side_bboxes


def run_force_directed(
    problem: dict,
    base_state: list[tuple[float, float, float]],
    weights: dict,
    steps: int = 80,
) -> list[tuple[float, float, float]]:
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    state = list(base_state)
    if not comps:
        return state

    adj: dict[tuple[int, int], float] = defaultdict(float)
    for net_name, pins in problem["net_pins"].items():
        if is_gnd_name(net_name) or len(pins) < 2 or len(pins) > 12:
            continue
        cids = list({p[0] for p in pins})
        w = 1.0 / max(1, len(cids) - 1)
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
        for i in range(n):
            sbi = side_bboxes[i]
            for j in range(i + 1, n):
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

        for i, c in enumerate(comps):
            if c["locked"]:
                continue
            nx = state[i][0] + max(-4.0, min(4.0, forces[i][0] * lr))
            ny = state[i][1] + max(-4.0, min(4.0, forces[i][1] * lr))
            nx, ny = clamp_to_board(c, nx, ny, state[i][2], board, outline_polygons, outline_anchor)
            state[i] = (nx, ny, state[i][2])
    return state


def run_simulated_annealing(
    problem: dict,
    start_state: list[tuple[float, float, float]],
    weights: dict,
    rng: random.Random,
    iters: int = 500,
) -> list[tuple[float, float, float]]:
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    movable = [i for i, c in enumerate(comps) if not c["locked"]]
    if not movable:
        return list(start_state)

    ev = IncrementalEvaluator(problem, start_state, weights)
    cur_score = ev.raw_metrics()["score"]
    best = list(ev.state)
    best_score = cur_score

    t_start, t_end = 120.0, 0.5
    for step in range(iters):
        temp = t_start * ((t_end / t_start) ** (step / max(1, iters - 1)))
        move_type = rng.random()
        changes: dict[int, tuple[float, float, float]] = {}

        if move_type < 0.60:
            idx = rng.choice(movable)
            pose = ev.state[idx]
            scale = 8.0 * (temp / t_start) + 1.2
            nx = pose[0] + rng.uniform(-scale, scale)
            ny = pose[1] + rng.uniform(-scale, scale)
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

        undo = ev.apply_moves(changes)
        cand_score = ev.raw_metrics()["score"]
        delta = cand_score - cur_score
        if delta <= 0 or rng.random() < math.exp(-delta / max(temp, 1e-6)):
            cur_score = cand_score
            if cur_score < best_score:
                best_score = cur_score
                best = list(ev.state)
        else:
            ev.rollback(undo)
    return best


def run_genetic_algorithm(
    problem: dict,
    seeds: list[list[tuple[float, float, float]]],
    weights: dict,
    rng: random.Random,
    pop_size: int = 18,
    generations: int = 28,
) -> list[tuple[float, float, float]]:
    comps = problem["components"]
    board = problem["board"]
    outline_polygons = problem.get("outline_polygons")
    outline_anchor = problem.get("outline_anchor")
    movable = [i for i, c in enumerate(comps) if not c["locked"]]
    if not movable:
        return list(seeds[0])

    seed_evs = [IncrementalEvaluator(problem, s, weights) for s in seeds]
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
    for _ in range(generations):
        scored.sort(key=lambda t: t[0])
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
