"""Deterministic post-processing placement legalizer (outline, keepout, overlap, proximity, grid)."""

from __future__ import annotations

import math
from collections import defaultdict

from .evaluator import _eval_proximity_group, _pair_overlap
from .geometry import (
    _comp_geom,
    _comp_keepout,
    _comp_outline,
    _union_side_bboxes,
    bbox_edge_gap,
    clamp_to_board,
    snap_to_grid,
)


def _spatial_overlap_pairs(
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    bboxes: list[tuple[float, float, float, float]],
    comps: list[dict],
) -> list[tuple[int, int]]:
    n = len(comps)
    if n <= 40:
        pairs: list[tuple[int, int]] = []
        for i in range(n):
            for j in range(i + 1, n):
                hit, _ = _pair_overlap(i, j, side_bboxes, comps)
                if hit:
                    pairs.append((i, j))
        return pairs

    widths = [max(0.5, b[2] - b[0]) for b in bboxes]
    heights = [max(0.5, b[3] - b[1]) for b in bboxes]
    widths.sort()
    heights.sort()
    cell = max(4.0, max(widths[n // 2], heights[n // 2]) * 2.0)
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (x1, y1, x2, y2) in enumerate(bboxes):
        for gx in range(math.floor(x1 / cell), math.floor(x2 / cell) + 1):
            for gy in range(math.floor(y1 / cell), math.floor(y2 / cell) + 1):
                grid[(gx, gy)].append(idx)

    seen: set[tuple[int, int]] = set()
    pairs = []
    for bucket in grid.values():
        m = len(bucket)
        if m < 2:
            continue
        for ai in range(m):
            ia = bucket[ai]
            for bi in range(ai + 1, m):
                ib = bucket[bi]
                pair = (ia, ib) if ia < ib else (ib, ia)
                if pair in seen:
                    continue
                seen.add(pair)
                hit, _ = _pair_overlap(pair[0], pair[1], side_bboxes, comps)
                if hit:
                    pairs.append(pair)
    pairs.sort()
    return pairs


def _push_out_of_keepouts(
    c: dict,
    x: float,
    y: float,
    rot: float,
    board: tuple[float, float, float, float],
    outline_polygons: list[list[tuple[float, float]]],
    outline_anchor: tuple[float, float] | None,
    keepout_zones: list[dict],
) -> tuple[float, float]:
    if not keepout_zones or c["locked"] or c["ref"].upper().startswith("JMP"):
        return x, y

    cur_x, cur_y = x, y
    for _ in range(4):
        sb, _ = _comp_geom(c, cur_x, cur_y, rot)
        hit_kz: dict | None = None
        for kz in keepout_zones:
            if _comp_keepout(c, sb, [kz])[0] > 0:
                hit_kz = kz
                break
        if hit_kz is None:
            return cur_x, cur_y

        bb = _union_side_bboxes(sb)
        kbb = hit_kz["bbox"]
        margin = 0.1
        cands = [
            (cur_x - (bb[2] - kbb[0] + margin), cur_y),
            (cur_x + (kbb[2] - bb[0] + margin), cur_y),
            (cur_x, cur_y - (bb[3] - kbb[1] + margin)),
            (cur_x, cur_y + (kbb[3] - bb[1] + margin)),
        ]
        kcx, kcy = hit_kz["centroid"]
        bcx, bcy = 0.5 * (bb[0] + bb[2]), 0.5 * (bb[1] + bb[3])
        dx, dy = bcx - kcx, bcy - kcy
        dist = math.hypot(dx, dy)
        if dist > 1e-4:
            step = max(bb[2] - bb[0], bb[3] - bb[1]) + 0.5
            cands.append((cur_x + step * (dx / dist), cur_y + step * (dy / dist)))

        best_legal: tuple[float, float, float] | None = None
        best_fallback: tuple[float, float, float] | None = None
        for cx, cy in cands:
            tx, ty = clamp_to_board(c, cx, cy, rot, board, outline_polygons, outline_anchor)
            tsb, tbb = _comp_geom(c, tx, ty, rot)
            ohit, open_val = _comp_outline(c, tbb, board, outline_polygons)
            khit, kpen = _comp_keepout(c, tsb, keepout_zones)
            move_d = math.hypot(tx - cur_x, ty - cur_y)
            if ohit == 0 and khit == 0:
                if best_legal is None or move_d < best_legal[0]:
                    best_legal = (move_d, tx, ty)
            else:
                cost = (ohit + khit) * 1000.0 + open_val + kpen + 0.01 * move_d
                if best_fallback is None or cost < best_fallback[0]:
                    best_fallback = (cost, tx, ty)

        if best_legal is not None:
            cur_x, cur_y = best_legal[1], best_legal[2]
        elif best_fallback is not None:
            cur_x, cur_y = best_fallback[1], best_fallback[2]
        else:
            break
    return cur_x, cur_y


def _pose_is_conflict_free(
    idx: int,
    x: float,
    y: float,
    rot: float,
    comps: list[dict],
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    board: tuple[float, float, float, float],
    outline_polygons: list[list[tuple[float, float]]],
    keepout_zones: list[dict],
    other_indices: list[int] | set[int] | range,
) -> tuple[bool, dict[str, tuple[float, float, float, float]], tuple[float, float, float, float]]:
    c = comps[idx]
    sb, bb = _comp_geom(c, x, y, rot)
    if _comp_outline(c, bb, board, outline_polygons)[0] > 0:
        return False, sb, bb
    if _comp_keepout(c, sb, keepout_zones)[0] > 0:
        return False, sb, bb

    is_jmp = c["ref"].upper().startswith("JMP")
    if is_jmp:
        return True, sb, bb

    for j in other_indices:
        if j == idx:
            continue
        if comps[j]["ref"].upper().startswith("JMP"):
            continue
        sbj = side_bboxes[j]
        for side in ("F.Cu", "B.Cu"):
            bi = sb.get(side)
            bj = sbj.get(side)
            if bi is None or bj is None:
                continue
            if bi[2] - bj[0] > 1e-9 and bj[2] - bi[0] > 1e-9 and bi[3] - bj[1] > 1e-9 and bj[3] - bi[1] > 1e-9:
                return False, sb, bb
    return True, sb, bb


def legalize_placement(
    problem: dict,
    state: list[tuple[float, float, float]],
    weights: dict,
    *,
    grid_mm: float | None = None,
    max_passes: int = 60,
) -> list[tuple[float, float, float]]:
    """Deterministically eliminate overlaps, outline/keepout intrusions, and optionally snap to grid."""
    del weights
    comps = problem["components"]
    if not comps:
        return list(state)

    movable = [i for i, c in enumerate(comps) if not c["locked"]]
    if not movable:
        return list(state)

    board = problem["board"]
    outline_polygons = problem.get("outline_polygons", [])
    outline_anchor = problem.get("outline_anchor")
    keepout_zones = problem.get("keepout_zones", [])
    proximity_groups = problem.get("proximity_groups", [])

    work = list(state)
    n = len(comps)
    side_bboxes: list[dict[str, tuple[float, float, float, float]]] = []
    bboxes: list[tuple[float, float, float, float]] = []
    outline_viol = 0
    keepout_viol = 0
    for c, (x, y, r) in zip(comps, work):
        sb, bb = _comp_geom(c, x, y, r)
        side_bboxes.append(sb)
        bboxes.append(bb)
        outline_viol += _comp_outline(c, bb, board, outline_polygons)[0]
        keepout_viol += _comp_keepout(c, sb, keepout_zones)[0]

    overlap_pairs = _spatial_overlap_pairs(side_bboxes, bboxes, comps)
    group_viol = sum(_eval_proximity_group(grp, bboxes, comps)[0] for grp in proximity_groups)

    already_on_grid = True
    if grid_mm is not None and grid_mm > 0.0:
        for idx in movable:
            wx, wy, _ = work[idx]
            if abs(wx - snap_to_grid(wx, grid_mm)) > 1e-6 or abs(wy - snap_to_grid(wy, grid_mm)) > 1e-6:
                already_on_grid = False
                break

    if not overlap_pairs and outline_viol == 0 and keepout_viol == 0 and group_viol == 0 and already_on_grid:
        return work

    # Stage L0: Clamp movable components into board outline and out of keepouts
    for idx in movable:
        wx, wy, wrot = work[idx]
        cx, cy = clamp_to_board(comps[idx], wx, wy, wrot, board, outline_polygons, outline_anchor)
        cx, cy = _push_out_of_keepouts(
            comps[idx], cx, cy, wrot, board, outline_polygons, outline_anchor, keepout_zones
        )
        work[idx] = (cx, cy, wrot)
        side_bboxes[idx], bboxes[idx] = _comp_geom(comps[idx], cx, cy, wrot)

    anchor_set = {grp["anchor_idx"] for grp in proximity_groups}

    # Stage L1: Spatial-hash Minimum Translation Vector (MTV) overlap separation
    for _ in range(max_passes):
        overlap_pairs = _spatial_overlap_pairs(side_bboxes, bboxes, comps)
        has_bad_bounds = any(
            _comp_outline(comps[idx], bboxes[idx], board, outline_polygons)[0] > 0
            or _comp_keepout(comps[idx], side_bboxes[idx], keepout_zones)[0] > 0
            for idx in movable
        )
        if not overlap_pairs and not has_bad_bounds:
            break

        disp = [[0.0, 0.0] for _ in range(n)]
        for i, j in overlap_pairs:
            sbi = side_bboxes[i]
            sbj = side_bboxes[j]
            best_ox = 0.0
            best_oy = 0.0
            best_area = -1.0
            acx_sum = 0.0
            acy_sum = 0.0
            bcx_sum = 0.0
            bcy_sum = 0.0
            side_hits = 0
            for side in ("F.Cu", "B.Cu"):
                bi = sbi.get(side)
                bj = sbj.get(side)
                if bi is None or bj is None:
                    continue
                ox = min(bi[2], bj[2]) - max(bi[0], bj[0])
                oy = min(bi[3], bj[3]) - max(bi[1], bj[1])
                if ox > 1e-9 and oy > 1e-9:
                    side_hits += 1
                    acx_sum += 0.5 * (bi[0] + bi[2])
                    acy_sum += 0.5 * (bi[1] + bi[3])
                    bcx_sum += 0.5 * (bj[0] + bj[2])
                    bcy_sum += 0.5 * (bj[1] + bj[3])
                    if ox * oy > best_area:
                        best_area = ox * oy
                        best_ox, best_oy = ox, oy
            if side_hits == 0:
                continue

            acx, acy = acx_sum / side_hits, acy_sum / side_hits
            bcx, bcy = bcx_sum / side_hits, bcy_sum / side_hits
            dx = acx - bcx
            dy = acy - bcy
            margin = 0.05
            if abs(dx) < 1e-4 and abs(dy) < 1e-4:
                ang = ((i * 37 + j * 13) % 16) * (2.0 * math.pi / 16.0)
                push = min(best_ox, best_oy) + margin
                px, py = push * math.cos(ang), push * math.sin(ang)
            elif best_ox <= best_oy:
                sgn = 1.0 if dx >= 0.0 else -1.0
                px, py = sgn * (best_ox + margin), 0.0
            else:
                sgn = 1.0 if dy >= 0.0 else -1.0
                px, py = 0.0, sgn * (best_oy + margin)

            li = comps[i]["locked"]
            lj = comps[j]["locked"]
            if li and not lj:
                wi, wj = 0.0, 1.0
            elif lj and not li:
                wi, wj = 1.0, 0.0
            elif i in anchor_set and j not in anchor_set:
                wi, wj = 0.2, 0.8
            elif j in anchor_set and i not in anchor_set:
                wi, wj = 0.8, 0.2
            else:
                wi, wj = 0.5, 0.5

            disp[i][0] += wi * px
            disp[i][1] += wi * py
            disp[j][0] -= wj * px
            disp[j][1] -= wj * py

        for idx in movable:
            dx = max(-8.0, min(8.0, disp[idx][0]))
            dy = max(-8.0, min(8.0, disp[idx][1]))
            if abs(dx) < 1e-9 and abs(dy) < 1e-9:
                if (
                    _comp_outline(comps[idx], bboxes[idx], board, outline_polygons)[0] == 0
                    and _comp_keepout(comps[idx], side_bboxes[idx], keepout_zones)[0] == 0
                ):
                    continue
            wx, wy, wrot = work[idx]
            nx, ny = clamp_to_board(comps[idx], wx + dx, wy + dy, wrot, board, outline_polygons, outline_anchor)
            nx, ny = _push_out_of_keepouts(
                comps[idx], nx, ny, wrot, board, outline_polygons, outline_anchor, keepout_zones
            )
            work[idx] = (nx, ny, wrot)
            side_bboxes[idx], bboxes[idx] = _comp_geom(comps[idx], nx, ny, wrot)

    # Stage L2: Spiral ring & coarse board-wide empty-slot placement for any residual violators
    overlap_pairs = _spatial_overlap_pairs(side_bboxes, bboxes, comps)
    viol_set: set[int] = set()
    for i, j in overlap_pairs:
        if not comps[i]["locked"] and not comps[j]["locked"]:
            area_i = (bboxes[i][2] - bboxes[i][0]) * (bboxes[i][3] - bboxes[i][1])
            area_j = (bboxes[j][2] - bboxes[j][0]) * (bboxes[j][3] - bboxes[j][1])
            viol_set.add(j if area_i >= area_j else i)
        elif not comps[i]["locked"]:
            viol_set.add(i)
        elif not comps[j]["locked"]:
            viol_set.add(j)

    for idx in movable:
        if (
            _comp_outline(comps[idx], bboxes[idx], board, outline_polygons)[0] > 0
            or _comp_keepout(comps[idx], side_bboxes[idx], keepout_zones)[0] > 0
        ):
            viol_set.add(idx)

    if viol_set:
        valid_indices = {i for i in range(n) if i not in viol_set}
        sorted_violators = sorted(
            viol_set,
            key=lambda idx: -((bboxes[idx][2] - bboxes[idx][0]) * (bboxes[idx][3] - bboxes[idx][1])),
        )
        bx1, by1, bx2, by2 = board
        bw = max(1.0, bx2 - bx1)
        bh = max(1.0, by2 - by1)
        max_r = math.hypot(bw, bh)

        for idx in sorted_violators:
            orig_x, orig_y, orig_rot = work[idx]
            cw = max(0.5, bboxes[idx][2] - bboxes[idx][0])
            ch = max(0.5, bboxes[idx][3] - bboxes[idx][1])
            ring_step = max(0.5, min(2.0, min(cw, ch) * 0.6))
            rots = [orig_rot] + [r for r in (0.0, 90.0, 180.0, 270.0) if abs(r - orig_rot) > 1e-6]
            placed = False

            r = 0.0
            while r <= max_r and not placed:
                angles = [0.0] if r == 0.0 else [2.0 * math.pi * k / 16.0 for k in range(16)]
                best_ring: tuple[float, float, float, float, dict, tuple] | None = None
                for ang in angles:
                    tx = orig_x + r * math.cos(ang)
                    ty = orig_y + r * math.sin(ang)
                    for r_cand in rots[:2]:
                        cx, cy = clamp_to_board(comps[idx], tx, ty, r_cand, board, outline_polygons, outline_anchor)
                        ok, sb, bb = _pose_is_conflict_free(
                            idx, cx, cy, r_cand, comps, side_bboxes, board, outline_polygons, keepout_zones, valid_indices
                        )
                        if ok:
                            d = math.hypot(cx - orig_x, cy - orig_y)
                            if best_ring is None or d < best_ring[0]:
                                best_ring = (d, cx, cy, r_cand, sb, bb)
                if best_ring is not None:
                    _, cx, cy, r_cand, sb, bb = best_ring
                    work[idx] = (cx, cy, r_cand)
                    side_bboxes[idx], bboxes[idx] = sb, bb
                    valid_indices.add(idx)
                    placed = True
                    break
                r += ring_step

            if not placed:
                scan_step = max(0.75, min(cw, ch) * 0.6)
                nx_steps = max(1, int(bw / scan_step))
                ny_steps = max(1, int(bh / scan_step))
                grid_cands: list[tuple[float, float, float]] = []
                for ix in range(nx_steps + 1):
                    gx = bx1 + (ix + 0.5) * (bw / (nx_steps + 1))
                    for iy in range(ny_steps + 1):
                        gy = by1 + (iy + 0.5) * (bh / (ny_steps + 1))
                        grid_cands.append((math.hypot(gx - orig_x, gy - orig_y), gx, gy))
                grid_cands.sort(key=lambda t: t[0])
                for _, gx, gy in grid_cands:
                    for r_cand in rots:
                        cx, cy = clamp_to_board(comps[idx], gx, gy, r_cand, board, outline_polygons, outline_anchor)
                        ok, sb, bb = _pose_is_conflict_free(
                            idx, cx, cy, r_cand, comps, side_bboxes, board, outline_polygons, keepout_zones, valid_indices
                        )
                        if ok:
                            work[idx] = (cx, cy, r_cand)
                            side_bboxes[idx], bboxes[idx] = sb, bb
                            valid_indices.add(idx)
                            placed = True
                            break
                    if placed:
                        break
            if not placed:
                valid_indices.add(idx)

    # Stage L3: Conflict-free proximity group repair
    if proximity_groups:
        all_indices = range(n)
        for grp in proximity_groups:
            a_idx = grp["anchor_idx"]
            max_dist = grp["max_dist_mm"]
            for m_idx in grp["member_indices"]:
                if comps[m_idx]["locked"]:
                    continue
                cur_gap = bbox_edge_gap(bboxes[a_idx], bboxes[m_idx])
                if cur_gap <= max_dist + 1e-6:
                    continue

                a_bb = bboxes[a_idx]
                m_bb = bboxes[m_idx]
                mx, my, mrot = work[m_idx]
                m_hw = 0.5 * (m_bb[2] - m_bb[0])
                m_hh = 0.5 * (m_bb[3] - m_bb[1])
                m_cx_off = 0.5 * (m_bb[0] + m_bb[2]) - mx
                m_cy_off = 0.5 * (m_bb[1] + m_bb[3]) - my
                acx, acy = 0.5 * (a_bb[0] + a_bb[2]), 0.5 * (a_bb[1] + a_bb[3])

                clearances = [0.15, 0.35, 0.65, min(1.2, 0.5 * max_dist), max(0.2, 0.85 * max_dist)]
                cand_pts: list[tuple[float, float]] = []
                for clr in clearances:
                    if clr > max_dist:
                        continue
                    for frac in (0.5, 0.25, 0.75, 0.0, 1.0):
                        y_span = a_bb[1] + frac * (a_bb[3] - a_bb[1])
                        x_span = a_bb[0] + frac * (a_bb[2] - a_bb[0])
                        cand_pts.extend(
                            [
                                (a_bb[2] + clr + m_hw - m_cx_off, y_span - m_cy_off),
                                (a_bb[0] - clr - m_hw - m_cx_off, y_span - m_cy_off),
                                (x_span - m_cx_off, a_bb[3] + clr + m_hh - m_cy_off),
                                (x_span - m_cx_off, a_bb[1] - clr - m_hh - m_cy_off),
                            ]
                        )
                    rx = 0.5 * (a_bb[2] - a_bb[0]) + m_hw + clr
                    ry = 0.5 * (a_bb[3] - a_bb[1]) + m_hh + clr
                    for k in range(12):
                        ang = 2.0 * math.pi * k / 12.0
                        cand_pts.append((acx + rx * math.cos(ang) - m_cx_off, acy + ry * math.sin(ang) - m_cy_off))

                best_cand: tuple[float, float, float, float, float, dict, tuple] | None = None
                for tx, ty in cand_pts:
                    if grid_mm is not None and grid_mm > 0.0:
                        tx = snap_to_grid(tx, grid_mm)
                        ty = snap_to_grid(ty, grid_mm)
                    cx, cy = clamp_to_board(comps[m_idx], tx, ty, mrot, board, outline_polygons, outline_anchor)
                    if grid_mm is not None and grid_mm > 0.0:
                        cx = snap_to_grid(cx, grid_mm)
                        cy = snap_to_grid(cy, grid_mm)
                    ok, sb, bb = _pose_is_conflict_free(
                        m_idx, cx, cy, mrot, comps, side_bboxes, board, outline_polygons, keepout_zones, all_indices
                    )
                    if not ok:
                        continue
                    new_gap = bbox_edge_gap(a_bb, bb)
                    if new_gap < cur_gap - 1e-4:
                        move_d = math.hypot(cx - mx, cy - my)
                        key = (max(0.0, new_gap - max_dist), new_gap, move_d)
                        if best_cand is None or key < best_cand[:3]:
                            best_cand = (*key, cx, cy, sb, bb)

                if best_cand is not None:
                    _, _, _, cx, cy, sb, bb = best_cand
                    work[m_idx] = (cx, cy, mrot)
                    side_bboxes[m_idx], bboxes[m_idx] = sb, bb

    # Stage L4: Optional conflict-free grid snapping
    if grid_mm is not None and grid_mm > 0.0:
        all_indices = range(n)
        offsets: list[tuple[int, int, int]] = []
        for dx_i in range(-10, 11):
            for dy_i in range(-10, 11):
                offsets.append((dx_i * dx_i + dy_i * dy_i, dx_i, dy_i))
        offsets.sort()

        for idx in movable:
            wx, wy, wrot = work[idx]
            gx0 = snap_to_grid(wx, grid_mm)
            gy0 = snap_to_grid(wy, grid_mm)
            if abs(wx - gx0) <= 1e-6 and abs(wy - gy0) <= 1e-6:
                continue
            for _, dx_i, dy_i in offsets:
                tx = round(gx0 + dx_i * grid_mm, 6)
                ty = round(gy0 + dy_i * grid_mm, 6)
                ok, sb, bb = _pose_is_conflict_free(
                    idx, tx, ty, wrot, comps, side_bboxes, board, outline_polygons, keepout_zones, all_indices
                )
                if ok:
                    work[idx] = (tx, ty, wrot)
                    side_bboxes[idx], bboxes[idx] = sb, bb
                    break

    return work
