"""Deterministic post-processing placement legalizer (outline, keepout, overlap, proximity, grid)."""

from __future__ import annotations

import math
from collections import defaultdict

from .evaluator import PlacementHyperParams, _eval_proximity_group
from .geometry import (
    _comp_geom,
    _comp_keepout,
    _comp_outline,
    _union_side_bboxes,
    bbox_edge_gap,
    clamp_to_board,
    snap_to_grid,
)


def _poly_area_mm2(poly: list[tuple[float, float]]) -> float:
    if len(poly) < 3:
        return 0.0
    acc = 0.0
    n_p = len(poly)
    for i in range(n_p):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n_p]
        acc += x1 * y2 - x2 * y1
    return 0.5 * abs(acc)


def _board_occupancy_ratio(
    board: tuple[float, float, float, float],
    outline_polygons: list[list[tuple[float, float]]],
    keepout_zones: list[dict],
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    comps: list[dict],
) -> float:
    bx1, by1, bx2, by2 = board
    rect_area = max(1.0, (bx2 - bx1) * (by2 - by1))
    if outline_polygons:
        poly_areas = sorted((_poly_area_mm2(p) for p in outline_polygons), reverse=True)
        outer_area = poly_areas[0] if poly_areas and poly_areas[0] > 1.0 else rect_area
        holes_area = sum(a for a in poly_areas[1:] if a < outer_area * 0.9)
        board_area = max(0.2 * rect_area, outer_area - holes_area)
    else:
        board_area = rect_area

    ko_areas = {"F.Cu": 0.0, "B.Cu": 0.0}
    for kz in keepout_zones:
        ka = _poly_area_mm2(kz.get("polygon") or [])
        if ka <= 0.0:
            kbb = kz["bbox"]
            ka = max(0.0, (kbb[2] - kbb[0]) * (kbb[3] - kbb[1]))
        for side in ("F.Cu", "B.Cu"):
            if side in (kz.get("sides") or ()):
                ko_areas[side] += ka

    comp_areas = {"F.Cu": 0.0, "B.Cu": 0.0}
    for c, sb in zip(comps, side_bboxes):
        if c["ref"].upper().startswith("JMP"):
            continue
        for side in ("F.Cu", "B.Cu"):
            bb = sb.get(side)
            if bb is not None:
                comp_areas[side] += max(0.0, (bb[2] - bb[0]) * (bb[3] - bb[1]))

    occ_max = 0.0
    for side in ("F.Cu", "B.Cu"):
        if comp_areas[side] > 0.0:
            usable = max(0.2 * board_area, board_area - ko_areas[side])
            occ_max = max(occ_max, comp_areas[side] / usable)
    return occ_max


def _pair_clearance_hit(
    i: int,
    j: int,
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    comps: list[dict],
    min_clearance: float = 0.0,
) -> bool:
    ci = comps[i]
    cj = comps[j]
    if (ci["locked"] and cj["locked"]) or ci["ref"].upper().startswith("JMP") or cj["ref"].upper().startswith("JMP"):
        return False
    sbi = side_bboxes[i]
    sbj = side_bboxes[j]
    thresh = 1e-9 - min_clearance
    for side in ("F.Cu", "B.Cu"):
        bi = sbi.get(side)
        bj = sbj.get(side)
        if bi is None or bj is None:
            continue
        ox = min(bi[2], bj[2]) - max(bi[0], bj[0])
        oy = min(bi[3], bj[3]) - max(bi[1], bj[1])
        if ox > thresh and oy > thresh:
            return True
    return False


def _spatial_overlap_pairs(
    side_bboxes: list[dict[str, tuple[float, float, float, float]]],
    bboxes: list[tuple[float, float, float, float]],
    comps: list[dict],
    min_clearance: float = 0.0,
) -> list[tuple[int, int]]:
    n = len(comps)
    if n <= 40:
        pairs: list[tuple[int, int]] = []
        for i in range(n):
            for j in range(i + 1, n):
                if _pair_clearance_hit(i, j, side_bboxes, comps, min_clearance):
                    pairs.append((i, j))
        return pairs

    widths = [max(0.5, b[2] - b[0]) for b in bboxes]
    heights = [max(0.5, b[3] - b[1]) for b in bboxes]
    widths.sort()
    heights.sort()
    margin = max(0.0, min_clearance)
    cell = max(4.0, max(widths[n // 2], heights[n // 2]) * 2.0 + 2.0 * margin)
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for idx, (x1, y1, x2, y2) in enumerate(bboxes):
        for gx in range(math.floor((x1 - margin) / cell), math.floor((x2 + margin) / cell) + 1):
            for gy in range(math.floor((y1 - margin) / cell), math.floor((y2 + margin) / cell) + 1):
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
                if _pair_clearance_hit(pair[0], pair[1], side_bboxes, comps, min_clearance):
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
    *,
    min_clearance: float = 0.0,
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

    thresh = 1e-9 - min_clearance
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
            if min(bi[2], bj[2]) - max(bi[0], bj[0]) > thresh and min(bi[3], bj[3]) - max(bi[1], bj[1]) > thresh:
                return False, sb, bb
    return True, sb, bb


def _separate_overlapping_components(
    max_passes, side_bboxes, bboxes, comps, min_clearance, movable, n, thresh, anchor_set, board, outline_polygons,
    keepout_zones, work, outline_anchor,
):
    for _ in range(max_passes):
        clr_pairs = _spatial_overlap_pairs(side_bboxes, bboxes, comps, min_clearance)
        has_bad_bounds = any(
            _comp_outline(comps[idx], bboxes[idx], board, outline_polygons)[0] > 0
            or _comp_keepout(comps[idx], side_bboxes[idx], keepout_zones)[0] > 0
            for idx in movable
        )
        if not clr_pairs and not has_bad_bounds:
            break

        disp = [[0.0, 0.0] for _ in range(n)]
        for i, j in clr_pairs:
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
                if ox > thresh and oy > thresh:
                    ox_req = ox + min_clearance
                    oy_req = oy + min_clearance
                    side_hits += 1
                    acx_sum += 0.5 * (bi[0] + bi[2])
                    acy_sum += 0.5 * (bi[1] + bi[3])
                    bcx_sum += 0.5 * (bj[0] + bj[2])
                    bcy_sum += 0.5 * (bj[1] + bj[3])
                    if ox_req * oy_req > best_area:
                        best_area = ox_req * oy_req
                        best_ox, best_oy = ox_req, oy_req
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


def _search_legal_poses(
    side_bboxes, bboxes, comps, min_clearance, movable, board, outline_polygons, keepout_zones, n, work,
    outline_anchor,
):
    clr_pairs = _spatial_overlap_pairs(side_bboxes, bboxes, comps, min_clearance)
    viol_set: set[int] = set()
    for i, j in clr_pairs:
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
                            idx, cx, cy, r_cand, comps, side_bboxes, board, outline_polygons, keepout_zones, valid_indices,
                            min_clearance=min_clearance,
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
                            idx, cx, cy, r_cand, comps, side_bboxes, board, outline_polygons, keepout_zones, valid_indices,
                            min_clearance=min_clearance,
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


def _satisfy_proximity_groups(
    proximity_groups, n, min_clearance, comps, bboxes, work, grid_mm, board, outline_polygons, outline_anchor,
    side_bboxes, keepout_zones,
):
    if proximity_groups:
        all_indices = range(n)
        base_c = max(0.15, min_clearance + 0.05) if min_clearance > 0.0 else 0.15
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

                clearances = [
                    c_val
                    for c_val in (base_c, max(base_c, 0.35), max(base_c, 0.65), min(1.2, 0.5 * max_dist), max(0.2, 0.85 * max_dist))
                    if c_val <= max_dist
                ]
                cand_pts: list[tuple[float, float]] = []
                for clr in clearances:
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
                        m_idx, cx, cy, mrot, comps, side_bboxes, board, outline_polygons, keepout_zones, all_indices,
                        min_clearance=min_clearance,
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


def _snap_to_placement_grid(
    grid_mm, n, board, movable, work, comps, side_bboxes, outline_polygons, keepout_zones, min_clearance, bboxes,
):
    if grid_mm is not None and grid_mm > 0.0:
        all_indices = range(n)
        offsets: list[tuple[int, int, int]] = []
        for dx_i in range(-10, 11):
            for dy_i in range(-10, 11):
                offsets.append((dx_i * dx_i + dy_i * dy_i, dx_i, dy_i))
        offsets.sort()

        bx1, by1, bx2, by2 = board
        max_ring = max(
            12,
            int(math.ceil(max(bx2 - bx1, by2 - by1) / max(grid_mm, 0.1))) + 1,
        )

        for idx in movable:
            wx, wy, wrot = work[idx]
            gx0 = snap_to_grid(wx, grid_mm)
            gy0 = snap_to_grid(wy, grid_mm)
            if abs(wx - gx0) <= 1e-6 and abs(wy - gy0) <= 1e-6:
                continue
            placed_on_grid = False
            for _, dx_i, dy_i in offsets:
                tx = round(gx0 + dx_i * grid_mm, 6)
                ty = round(gy0 + dy_i * grid_mm, 6)
                ok, sb, bb = _pose_is_conflict_free(
                    idx, tx, ty, wrot, comps, side_bboxes, board, outline_polygons, keepout_zones, all_indices,
                    min_clearance=min_clearance,
                )
                if ok:
                    work[idx] = (tx, ty, wrot)
                    side_bboxes[idx], bboxes[idx] = sb, bb
                    placed_on_grid = True
                    break
            if not placed_on_grid:
                for ring in range(11, max_ring + 1):
                    ring_pts: list[tuple[int, int, int]] = []
                    for d in range(-ring, ring + 1):
                        ring_pts.append((ring * ring + d * d, ring, d))
                        ring_pts.append((ring * ring + d * d, -ring, d))
                        if abs(d) < ring:
                            ring_pts.append((d * d + ring * ring, d, ring))
                            ring_pts.append((d * d + ring * ring, d, -ring))
                    ring_pts.sort()
                    for _, dx_i, dy_i in ring_pts:
                        tx = round(gx0 + dx_i * grid_mm, 6)
                        ty = round(gy0 + dy_i * grid_mm, 6)
                        if tx < bx1 or tx > bx2 or ty < by1 or ty > by2:
                            continue
                        ok, sb, bb = _pose_is_conflict_free(
                            idx, tx, ty, wrot, comps, side_bboxes, board, outline_polygons, keepout_zones, all_indices,
                            min_clearance=min_clearance,
                        )
                        if ok:
                            work[idx] = (tx, ty, wrot)
                            side_bboxes[idx], bboxes[idx] = sb, bb
                            placed_on_grid = True
                            break
                    if placed_on_grid:
                        break


def _legalize_with_clearance(
    problem: dict,
    state: list[tuple[float, float, float]],
    *,
    grid_mm: float | None,
    max_passes: int,
    min_clearance: float,
) -> tuple[list[tuple[float, float, float]], tuple[int, int, int]]:
    comps = problem["components"]
    movable = [i for i, c in enumerate(comps) if not c["locked"]]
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

    clr_pairs = _spatial_overlap_pairs(side_bboxes, bboxes, comps, min_clearance)
    group_viol = sum(_eval_proximity_group(grp, bboxes, comps)[0] for grp in proximity_groups)

    already_on_grid = True
    if grid_mm is not None and grid_mm > 0.0:
        for idx in movable:
            wx, wy, _ = work[idx]
            if abs(wx - snap_to_grid(wx, grid_mm)) > 1e-6 or abs(wy - snap_to_grid(wy, grid_mm)) > 1e-6:
                already_on_grid = False
                break

    if not clr_pairs and outline_viol == 0 and keepout_viol == 0 and group_viol == 0 and already_on_grid:
        return work, (0, 0, 0)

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
    thresh = 1e-9 - min_clearance

    # Stage L1: Spatial-hash Minimum Translation Vector (MTV) separation with target clearance
    _separate_overlapping_components(
        max_passes, side_bboxes, bboxes, comps, min_clearance, movable, n, thresh, anchor_set, board,
        outline_polygons, keepout_zones, work, outline_anchor,
    )

    # Stage L2: Spiral ring & coarse board-wide empty-slot placement for any residual violators
    _search_legal_poses(
        side_bboxes, bboxes, comps, min_clearance, movable, board, outline_polygons, keepout_zones, n, work,
        outline_anchor,
    )

    # Stage L3: Conflict-free proximity group repair
    _satisfy_proximity_groups(
        proximity_groups, n, min_clearance, comps, bboxes, work, grid_mm, board, outline_polygons, outline_anchor,
        side_bboxes, keepout_zones,
    )

    # Stage L4: Optional conflict-free grid snapping
    _snap_to_placement_grid(
        grid_mm, n, board, movable, work, comps, side_bboxes, outline_polygons, keepout_zones, min_clearance, bboxes,
    )

    final_clr_pairs = len(_spatial_overlap_pairs(side_bboxes, bboxes, comps, min_clearance))
    final_real_ov = len(_spatial_overlap_pairs(side_bboxes, bboxes, comps, 0.0)) if min_clearance > 0.0 else final_clr_pairs
    final_bounds = sum(
        (_comp_outline(comps[idx], bboxes[idx], board, outline_polygons)[0] > 0)
        or (_comp_keepout(comps[idx], side_bboxes[idx], keepout_zones)[0] > 0)
        for idx in movable
    )
    final_grp = sum(_eval_proximity_group(grp, bboxes, comps)[0] for grp in proximity_groups)
    grid_miss = 0
    if grid_mm is not None and grid_mm > 0.0:
        for idx in movable:
            wx, wy, _ = work[idx]
            if abs(wx - snap_to_grid(wx, grid_mm)) > 1e-6 or abs(wy - snap_to_grid(wy, grid_mm)) > 1e-6:
                grid_miss += 1
    return work, (final_clr_pairs, final_real_ov + final_bounds + final_grp + grid_miss, final_grp)


def legalize_placement(
    problem: dict,
    state: list[tuple[float, float, float]],
    weights: dict,
    *,
    grid_mm: float | None = None,
    max_passes: int = 60,
    hparams: PlacementHyperParams | None = None,
) -> list[tuple[float, float, float]]:
    """Deterministically eliminate overlaps, outline/keepout intrusions, and optionally snap to grid."""
    del weights
    hp = hparams or PlacementHyperParams()
    comps = problem["components"]
    if not comps:
        return list(state)

    movable = [i for i, c in enumerate(comps) if not c["locked"]]
    if not movable:
        return list(state)

    board = problem["board"]
    outline_polygons = problem.get("outline_polygons", [])
    keepout_zones = problem.get("keepout_zones", [])
    init_sb = [_comp_geom(c, x, y, r)[0] for c, (x, y, r) in zip(comps, state)]
    occupancy = _board_occupancy_ratio(board, outline_polygons, keepout_zones, init_sb, comps)
    gap0 = max(0.0, float(hp.legalizer_gap_mm))
    tiers = (
        tuple(dict.fromkeys([gap0] + [t for t in (0.35, 0.25, 0.0) if t < gap0 - 1e-9] + ([0.0] if gap0 > 0.0 else [])))
        if occupancy < 0.45
        else (0.35, 0.25, 0.0)
    )

    best_work: list[tuple[float, float, float]] | None = None
    best_key: tuple[int, int] | None = None
    for min_clr in tiers:
        cand_work, (clr_hits, hard_hits, _) = _legalize_with_clearance(
            problem,
            state,
            grid_mm=grid_mm,
            max_passes=max_passes,
            min_clearance=min_clr,
        )
        if clr_hits == 0 and hard_hits == 0:
            return cand_work
        key = (hard_hits, clr_hits)
        if best_key is None or key < best_key:
            best_key = key
            best_work = cand_work
    return best_work if best_work is not None else list(state)
