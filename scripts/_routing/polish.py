"""Route post-processing: collinear T-junction splitting and 45-degree bend chamfering (stdlib only)."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

if __package__ == "scripts._routing":
    from .._scaffold.contract import _rf
    from .common import (
        RoutingRules,
        _segment_to_pad_edge_dist,
        detect_pad_fanout_clearance,
        extract_routing_context,
        make_segment_node,
        point_to_segment_dist,
        segment_hits_foreign_pad,
        segment_hits_keepout,
        segment_to_segment_dist,
    )
else:
    from _scaffold.contract import _rf
    from _routing.common import (
        RoutingRules,
        _segment_to_pad_edge_dist,
        detect_pad_fanout_clearance,
        extract_routing_context,
        make_segment_node,
        point_to_segment_dist,
        segment_hits_foreign_pad,
        segment_hits_keepout,
        segment_to_segment_dist,
    )

_MIN_SEG_LEN_MM = 1e-4
_AUDIT_MIN_LEN_MM = 0.05
_JUNCTION_ANGLE_DEG = 85.0
_DEFAULT_PAD_CLEARANCE_MM = 0.2


def _qpt(pt: tuple[float, float]) -> tuple[int, int]:
    """Quantize `(x, y)` to 0.01 mm integer grid matching `audit_si_emc.py`."""
    return (round(float(pt[0]) * 100.0), round(float(pt[1]) * 100.0))


def _dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(float(b[0]) - float(a[0]), float(b[1]) - float(a[1]))


def _via_covers_layer(
    via: dict[str, Any],
    layer: str,
    copper_layers: list[str] | None = None,
) -> bool:
    vlayers = [str(ly) for ly in (via.get("layers") or ())]
    if not vlayers or "*.Cu" in vlayers or layer in vlayers:
        return True
    if "F.Cu" in vlayers and "B.Cu" in vlayers and layer.endswith(".Cu"):
        return True
    if copper_layers and len(vlayers) >= 2 and layer in copper_layers:
        try:
            idx_a = copper_layers.index(vlayers[0])
            idx_b = copper_layers.index(vlayers[1])
            idx_l = copper_layers.index(layer)
            return min(idx_a, idx_b) <= idx_l <= max(idx_a, idx_b)
        except ValueError:
            return False
    return False


def _pad_covers_layer(pad: dict[str, Any], layer: str) -> bool:
    if pad.get("is_npth"):
        return False
    pad_layers = [str(ly) for ly in (pad.get("layers") or ())]
    if not pad_layers:
        return str(pad.get("type", "")).lower() == "thru_hole"
    if layer == "*.Cu":
        return "*.Cu" in pad_layers or any(ly.endswith(".Cu") for ly in pad_layers)
    if "*.Cu" in pad_layers and layer.endswith(".Cu"):
        return True
    return layer in pad_layers


def _same_net(item: dict[str, Any], net_id: int, net_name: str) -> bool:
    item_id = item.get("net_id")
    item_name = str(item.get("net") or "")
    if item_id is not None and (int(item_id) > 0 or int(net_id) > 0):
        return int(item_id) == int(net_id)
    if net_name and item_name:
        return item_name == net_name
    return int(item_id or 0) == int(net_id) and item_name == net_name


def _clone_seg(
    seg: dict[str, Any],
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    width_mm: float | None = None,
    preserve_node: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "start": (_rf(start[0]), _rf(start[1])),
        "end": (_rf(end[0]), _rf(end[1])),
        "width_mm": _rf(float(width_mm if width_mm is not None else seg.get("width_mm", 0.2))),
        "layer": str(seg.get("layer", "F.Cu")),
        "net_id": int(seg.get("net_id", 0)),
        "net": str(seg.get("net") or ""),
        "locked": bool(seg.get("locked", False)),
        "uuid": str(seg.get("uuid") or "") if preserve_node else "",
    }
    if preserve_node and isinstance(seg.get("node"), list):
        out["node"] = seg["node"]
    return out


def _dedup_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    seen: dict[tuple[int, str, tuple[float, float], tuple[float, float]], int] = {}
    for seg in segments:
        p1 = (_rf(seg["start"][0]), _rf(seg["start"][1]))
        p2 = (_rf(seg["end"][0]), _rf(seg["end"][1]))
        if _dist(p1, p2) < _MIN_SEG_LEN_MM:
            continue
        k1 = (round(p1[0], 4), round(p1[1], 4))
        k2 = (round(p2[0], 4), round(p2[1], 4))
        if k1 == k2:
            continue
        ordered = (k1, k2) if k1 <= k2 else (k2, k1)
        sig = (int(seg.get("net_id", 0)), str(seg.get("layer", "")), ordered[0], ordered[1])
        if sig in seen:
            prev_idx = seen[sig]
            if bool(seg.get("locked", False)) and not bool(kept[prev_idx].get("locked", False)):
                kept[prev_idx] = seg
            continue
        seen[sig] = len(kept)
        kept.append(seg)
    return kept


def split_collinear_junctions(
    segments: list[dict],
    *,
    pads: list[dict] | None = None,
    vias: list[dict] | None = None,
    arcs: list[dict] | None = None,
    copper_layers: list[str] | None = None,
    tol_mm: float = 0.01,
    respect_locked: bool = True,
) -> tuple[list[dict], int]:
    """Split segments at collinear T-junctions formed by segments, arcs, vias, or pads."""
    by_group: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    group_net_name: dict[tuple[int, str], str] = {}
    for seg in segments:
        nid = int(seg.get("net_id", 0))
        layer = str(seg.get("layer", ""))
        key = (nid, layer)
        by_group[key].append(seg)
        if not group_net_name.get(key) and seg.get("net"):
            group_net_name[key] = str(seg["net"])

    arcs_by_group: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for arc in arcs or ():
        nid = int(arc.get("net_id", 0))
        layer = str(arc.get("layer", ""))
        arcs_by_group[(nid, layer)].append(arc)

    new_segments: list[dict[str, Any]] = []
    splits_count = 0
    eps = 1e-6

    for key, grp_segs in by_group.items():
        nid, layer = key
        net_name = group_net_name.get(key, "")

        candidates: list[tuple[float, float]] = []
        for seg in grp_segs:
            candidates.append((float(seg["start"][0]), float(seg["start"][1])))
            candidates.append((float(seg["end"][0]), float(seg["end"][1])))
        for arc in arcs_by_group.get(key, ()):
            candidates.append((float(arc["start"][0]), float(arc["start"][1])))
            candidates.append((float(arc["end"][0]), float(arc["end"][1])))
        if nid > 0 or net_name:
            for via in vias or ():
                if _same_net(via, nid, net_name) and _via_covers_layer(via, layer, copper_layers):
                    at = via.get("at")
                    if at is not None:
                        candidates.append((float(at[0]), float(at[1])))
            for pad in pads or ():
                if _same_net(pad, nid, net_name) and _pad_covers_layer(pad, layer):
                    candidates.append((float(pad["x_mm"]), float(pad["y_mm"])))

        # Deduplicate candidate coordinates lightly while keeping exact coordinates.
        uniq_cands: list[tuple[float, float]] = []
        seen_cands: set[tuple[int, int]] = set()
        for pt in candidates:
            q_key = (round(pt[0] * 1000.0), round(pt[1] * 1000.0))
            if q_key not in seen_cands:
                seen_cands.add(q_key)
                uniq_cands.append(pt)

        for seg in grp_segs:
            a = (float(seg["start"][0]), float(seg["start"][1]))
            b = (float(seg["end"][0]), float(seg["end"][1]))
            dx = b[0] - a[0]
            dy = b[1] - a[1]
            seg_len = math.hypot(dx, dy)
            if seg_len < _MIN_SEG_LEN_MM:
                continue
            if respect_locked and bool(seg.get("locked", False)):
                new_segments.append(seg)
                continue

            hits: list[tuple[float, tuple[float, float]]] = []
            inv_len2 = 1.0 / (seg_len * seg_len)
            for qx, qy in uniq_cands:
                t = ((qx - a[0]) * dx + (qy - a[1]) * dy) * inv_len2
                if t <= eps or t >= 1.0 - eps:
                    continue
                perp = abs((qx - a[0]) * dy - (qy - a[1]) * dx) / seg_len
                if perp > tol_mm:
                    continue
                if math.hypot(qx - a[0], qy - a[1]) <= tol_mm:
                    continue
                if math.hypot(b[0] - qx, b[1] - qy) <= tol_mm:
                    continue
                hits.append((t, (_rf(qx), _rf(qy))))

            if not hits:
                new_segments.append(seg)
                continue

            hits.sort(key=lambda item: item[0])
            split_pts: list[tuple[float, float]] = []
            prev = a
            for _, pt in hits:
                if _dist(prev, pt) > tol_mm and _dist(pt, b) > tol_mm:
                    split_pts.append(pt)
                    prev = pt

            if not split_pts:
                new_segments.append(seg)
                continue

            chain = [a, *split_pts, b]
            for idx in range(len(chain) - 1):
                p_start = chain[idx]
                p_end = chain[idx + 1]
                if _dist(p_start, p_end) >= _MIN_SEG_LEN_MM:
                    new_segments.append(_clone_seg(seg, p_start, p_end, preserve_node=False))
            splits_count += len(split_pts)

    cleaned = _dedup_segments(new_segments)
    return cleaned, splits_count


def _build_pad_via_anchors(
    nid: int,
    net_name: str,
    layer: str,
    pads: list[dict] | None,
    vias: list[dict] | None,
    copper_layers: list[str] | None,
) -> list[tuple[float, float]]:
    anchors: list[tuple[float, float]] = []
    if nid <= 0 and not net_name:
        return anchors
    for pad in pads or ():
        if _same_net(pad, nid, net_name) and _pad_covers_layer(pad, layer):
            anchors.append((float(pad["x_mm"]), float(pad["y_mm"])))
    for via in vias or ():
        if _same_net(via, nid, net_name) and _via_covers_layer(via, layer, copper_layers):
            at = via.get("at")
            if at is not None:
                anchors.append((float(at[0]), float(at[1])))
    return anchors


def _is_anchored(pt: tuple[float, float], anchors: list[tuple[float, float]], margin_mm: float) -> bool:
    lim = margin_mm + 1e-9
    px, py = float(pt[0]), float(pt[1])
    for ax, ay in anchors:
        if abs(px - ax) <= lim and abs(py - ay) <= lim:
            if math.hypot(px - ax, py - ay) <= lim:
                return True
    return False


def _foreign_pad_collision(
    p1: tuple[float, float],
    p2: tuple[float, float],
    width_mm: float,
    layer: str,
    net_name: str,
    pads: list[dict] | None,
    clearance_mm: float,
    orig_segs: list[tuple[tuple[float, float], tuple[float, float]]] = (),
) -> dict | None:
    if not pads:
        return None
    hit = segment_hits_foreign_pad(p1, p2, width_mm, layer, net_name, pads, clearance_mm)
    if hit is None or not orig_segs:
        return hit
    # Compare pad-edge distances (handles rectangular/QFN corners accurately) so a
    # chamfer is blocked whenever it moves closer than an existing tight fanout arm.
    new_d = _segment_to_pad_edge_dist(p1, p2, hit)
    orig_d = min(_segment_to_pad_edge_dist(o1, o2, hit) for o1, o2 in orig_segs)
    if new_d >= orig_d - 1e-6:
        # Check if any other pad not already violated by orig_segs is hit.
        for pad in pads:
            if pad is hit:
                continue
            if not pad.get("is_npth") and net_name and pad.get("net") == net_name:
                continue
            if not _pad_covers_layer(pad, layer):
                continue
            other_hit = segment_hits_foreign_pad(p1, p2, width_mm, layer, net_name, [pad], clearance_mm)
            if other_hit is not None:
                nd = _segment_to_pad_edge_dist(p1, p2, pad)
                od = min(_segment_to_pad_edge_dist(o1, o2, pad) for o1, o2 in orig_segs)
                if nd < od - 1e-6:
                    return other_hit
        return None
    return hit


def _foreign_copper_collision(
    p1: tuple[float, float],
    p2: tuple[float, float],
    width_mm: float,
    layer: str,
    nid: int,
    net_name: str,
    other_segs: list[dict[str, Any]],
    vias: list[dict[str, Any]] | None,
    copper_layers: list[str] | None,
    clearance_mm: float,
    *,
    rules: RoutingRules | None = None,
    orig_segs: list[tuple[tuple[float, float], tuple[float, float]]] = (),
) -> bool:
    """Return True if segment `(p1, p2)` violates clearance to any foreign trace or via."""
    min_x, max_x = min(p1[0], p2[0]), max(p1[0], p2[0])
    min_y, max_y = min(p1[1], p2[1]), max(p1[1], p2[1])
    half_w = 0.5 * float(width_mm)

    for via in vias or ():
        v_nid = int(via.get("net_id", 0))
        v_net = str(via.get("net") or "")
        if (nid > 0 and v_nid == nid) or (net_name and v_net == net_name):
            continue
        if not _via_covers_layer(via, layer, copper_layers):
            continue
        v_at = via.get("at")
        if v_at is None:
            continue
        vx, vy = float(v_at[0]), float(v_at[1])
        v_size = float(via.get("size_mm") or 0.0)
        req_clr = float(rules.clearance_mm(net_name, v_net)) if rules is not None else float(clearance_mm)
        limit = req_clr + half_w + 0.5 * v_size - 1e-6
        if vx < min_x - limit or vx > max_x + limit or vy < min_y - limit or vy > max_y + limit:
            continue
        new_d = point_to_segment_dist((vx, vy), p1, p2)
        if new_d < limit:
            if not orig_segs:
                return True
            orig_d = min(point_to_segment_dist((vx, vy), o1, o2) for o1, o2 in orig_segs)
            if new_d < orig_d - 1e-6:
                return True

    for oseg in other_segs:
        o_nid = int(oseg.get("net_id", 0))
        o_net = str(oseg.get("net") or "")
        if (nid > 0 and o_nid == nid) or (net_name and o_net == net_name):
            continue
        fs1, fs2 = oseg["start"], oseg["end"]
        fs_w = float(oseg.get("width_mm") or 0.0)
        req_clr = float(rules.clearance_mm(net_name, o_net)) if rules is not None else float(clearance_mm)
        limit = req_clr + half_w + 0.5 * fs_w - 1e-6
        if (
            max(fs1[0], fs2[0]) < min_x - limit
            or min(fs1[0], fs2[0]) > max_x + limit
            or max(fs1[1], fs2[1]) < min_y - limit
            or min(fs1[1], fs2[1]) > max_y + limit
        ):
            continue
        new_d = segment_to_segment_dist(p1, p2, fs1, fs2)
        if new_d < limit:
            if not orig_segs:
                return True
            orig_d = min(segment_to_segment_dist(o1, o2, fs1, fs2) for o1, o2 in orig_segs)
            if new_d < orig_d - 1e-6:
                return True
    return False


def _angle_deg_between(v1: tuple[float, float], v2: tuple[float, float]) -> float | None:
    n1 = math.hypot(v1[0], v1[1])
    n2 = math.hypot(v2[0], v2[1])
    if n1 < 1e-6 or n2 < 1e-6:
        return None
    cos_ang = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
    return math.degrees(math.acos(cos_ang))


def _find_acute_ray_pairs(inc, grp_segs):
    vecs: list[tuple[int, int, tuple[float, float], tuple[float, float], tuple[float, float]]] = []
    for s_idx, tag in inc:
        seg = grp_segs[s_idx]
        v_pt = seg["start"] if tag == 0 else seg["end"]
        f_pt = seg["end"] if tag == 0 else seg["start"]
        vecs.append((s_idx, tag, v_pt, f_pt, (f_pt[0] - v_pt[0], f_pt[1] - v_pt[1])))

    acute_pairs: list[tuple[int, int, float]] = []
    for i in range(len(vecs)):
        for j in range(i + 1, len(vecs)):
            ang = _angle_deg_between(vecs[i][4], vecs[j][4])
            if ang is not None and ang < _JUNCTION_ANGLE_DEG:
                acute_pairs.append((i, j, ang))
    return vecs, acute_pairs


def _find_acute_branch_replacement(
    vec_h, l_h, vec_b, l_b, ang_ab, seg_h, seg_b, vh, pb, keepout_zones, layer, net_name, pads, pad_clr, ph, vb,
    nid, other_segs, vias, copper_layers, clearance_mm, rules, chamfer_mm,
):
    uh = (vec_h[0] / l_h, vec_h[1] / l_h)
    ub = (vec_b[0] / l_b, vec_b[1] / l_b)
    alpha = math.radians(max(ang_ab, 0.5))
    w_min = min(float(seg_h["width_mm"]), float(seg_b["width_mm"]))

    # Try Candidate 1: direct perpendicular slide of branch entry onto host.
    d_proj = vec_b[0] * uh[0] + vec_b[1] * uh[1]
    replacement: list[dict[str, Any]] | None = None
    blocked_reason: str | None = None

    if 0.055 <= d_proj <= l_h - 0.055:
        q_pt = (_rf(vh[0] + d_proj * uh[0]), _rf(vh[1] + d_proj * uh[1]))
        if _dist(q_pt, pb) >= _AUDIT_MIN_LEN_MM:
            if keepout_zones and segment_hits_keepout(q_pt, pb, layer, keepout_zones, check_tracks=True, check_vias=False):
                blocked_reason = "keepout"
            elif _foreign_pad_collision(
                q_pt, pb, float(seg_b["width_mm"]), layer, net_name, pads, pad_clr, orig_segs=[(vh, ph), (vb, pb)]
            ) or _foreign_copper_collision(
                q_pt, pb, float(seg_b["width_mm"]), layer, nid, net_name, other_segs, vias, copper_layers,
                clearance_mm, rules=rules, orig_segs=[(vh, ph), (vb, pb)],
            ):
                blocked_reason = "obstacle"
            else:
                replacement = [
                    _clone_seg(seg_h, vh, q_pt, preserve_node=False),
                    _clone_seg(seg_h, q_pt, ph, preserve_node=False),
                    _clone_seg(seg_b, q_pt, pb, preserve_node=False),
                ]

    # Try Candidate 2: elbow E on branch connected to Q on host.
    if replacement is None:
        sin_a = max(math.sin(alpha), 0.2)
        d_b_base = min(max(float(chamfer_mm), 0.2) / sin_a, 0.45 * l_b)
        cos_term = math.cos(alpha)
        if ang_ab < 5.0:
            cos_term -= math.sin(alpha) * math.tan(math.radians(4.0))
        d_q_base = d_b_base * cos_term
        if d_q_base > 0.45 * l_h and d_q_base > 1e-6:
            scale = (0.45 * l_h) / d_q_base
            d_b_base *= scale
            d_q_base *= scale

        for factor in (1.0, 0.5, 0.25):
            d_b = d_b_base * factor
            d_q = d_q_base * factor
            if d_q < 0.055 or l_h - d_q < 0.055 or d_b < 0.055 or l_b - d_b < 0.055:
                continue
            q_pt = (_rf(vh[0] + d_q * uh[0]), _rf(vh[1] + d_q * uh[1]))
            e_pt = (_rf(vb[0] + d_b * ub[0]), _rf(vb[1] + d_b * ub[1]))
            if _dist(q_pt, e_pt) < _AUDIT_MIN_LEN_MM:
                continue
            if keepout_zones and segment_hits_keepout(q_pt, e_pt, layer, keepout_zones, check_tracks=True, check_vias=False):
                blocked_reason = "keepout"
                continue
            if _foreign_pad_collision(
                q_pt, e_pt, w_min, layer, net_name, pads, pad_clr, orig_segs=[(vh, ph), (vb, pb)]
            ) or _foreign_copper_collision(
                q_pt, e_pt, w_min, layer, nid, net_name, other_segs, vias, copper_layers,
                clearance_mm, rules=rules, orig_segs=[(vh, ph), (vb, pb)],
            ):
                blocked_reason = "obstacle"
                continue
            replacement = [
                _clone_seg(seg_h, vh, q_pt, preserve_node=False),
                _clone_seg(seg_h, q_pt, ph, preserve_node=False),
                _clone_seg(seg_b, q_pt, e_pt, width_mm=w_min, preserve_node=False),
                _clone_seg(seg_b, e_pt, pb, preserve_node=False),
            ]
            break
    return replacement, blocked_reason


def _try_acute_junction_replacements(
    incident, grp_segs, respect_locked, nid, layer, counted_skips, stats, anchors, protect_margin, arc_anchors,
    max_bend_angle_deg, keepout_zones, net_name, pads, pad_clr, other_segs, vias, copper_layers, clearance_mm,
    rules, chamfer_mm,
):
    for k in sorted(incident.keys()):
        inc = incident[k]
        if len(inc) < 3:
            continue

        # Identify acute pairs (< 85 deg) at this junction.
        vecs, acute_pairs = _find_acute_ray_pairs(inc, grp_segs)
        if not acute_pairs:
            continue

        rep_v = vecs[0][2]
        if respect_locked and any(bool(grp_segs[item[0]].get("locked", False)) for item in inc):
            skip_key = (nid, layer, k, "locked")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_locked"] += 1
            continue

        if _is_anchored(rep_v, anchors, protect_margin) or k in arc_anchors:
            skip_key = (nid, layer, k, "pad")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_pad_anchored"] += 1
            continue

        # Pick best (host, branch) candidate for the sharpest acute pair.
        acute_pairs.sort(key=lambda item: item[2])
        ia, ib, ang_ab = acute_pairs[0]

        # Prefer splitting a straight trunk arm if one exists (~180 deg with another arm).
        host_choice = ia
        branch_choice = ib
        found_trunk = False
        for cand_host, cand_branch in ((ia, ib), (ib, ia)):
            for m in range(len(vecs)):
                if m in (cand_host, cand_branch):
                    continue
                ang_m = _angle_deg_between(vecs[cand_host][4], vecs[m][4])
                if ang_m is not None and ang_m >= 165.0:
                    host_choice = cand_host
                    branch_choice = cand_branch
                    found_trunk = True
                    break
            if found_trunk:
                break
        if not found_trunk:
            la = math.hypot(vecs[ia][4][0], vecs[ia][4][1])
            lb = math.hypot(vecs[ib][4][0], vecs[ib][4][1])
            if lb > la:
                host_choice, branch_choice = ib, ia

        s_h_idx, tag_h, vh, ph, vec_h = vecs[host_choice]
        s_b_idx, tag_b, vb, pb, vec_b = vecs[branch_choice]
        seg_h = grp_segs[s_h_idx]
        seg_b = grp_segs[s_b_idx]
        l_h = math.hypot(vec_h[0], vec_h[1])
        l_b = math.hypot(vec_b[0], vec_b[1])
        if l_h < 0.12 or l_b < 0.12:
            continue

        # Check remaining rays at V still have safe angles after removing branch.
        rem_vecs = [vecs[m][4] for m in range(len(vecs)) if m != branch_choice]
        rem_ok = True
        for i in range(len(rem_vecs)):
            for j in range(i + 1, len(rem_vecs)):
                rang = _angle_deg_between(rem_vecs[i], rem_vecs[j])
                if rang is None:
                    continue
                limit = max_bend_angle_deg if len(rem_vecs) == 2 else _JUNCTION_ANGLE_DEG
                if rang <= limit if len(rem_vecs) == 2 else rang < limit:
                    rem_ok = False
                    break
            if not rem_ok:
                break
        if not rem_ok:
            continue

        replacement, blocked_reason = _find_acute_branch_replacement(
            vec_h, l_h, vec_b, l_b, ang_ab, seg_h, seg_b, vh, pb, keepout_zones, layer, net_name, pads, pad_clr, ph,
            vb, nid, other_segs, vias, copper_layers, clearance_mm, rules, chamfer_mm,
        )

        if replacement is not None:
            updated = [seg for idx, seg in enumerate(grp_segs) if idx not in (s_h_idx, s_b_idx)]
            updated.extend(replacement)
            stats["bends_chamfered"] += 1
            return _dedup_segments(updated), True

        if blocked_reason == "keepout":
            skip_key = (nid, layer, k, "keepout")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_keepout"] += 1
        elif blocked_reason == "obstacle":
            skip_key = (nid, layer, k, "obstacle")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_obstacle"] += 1

    return grp_segs, False


def _resolve_acute_junctions_in_group(
    grp_segs: list[dict[str, Any]],
    *,
    nid: int,
    net_name: str,
    layer: str,
    anchors: list[tuple[float, float]],
    arc_anchors: set[tuple[int, int]],
    protect_margin: float,
    keepout_zones: list[dict] | None,
    pads: list[dict] | None,
    other_segs: list[dict[str, Any]],
    vias: list[dict] | None,
    copper_layers: list[str] | None,
    pad_clr: float,
    clearance_mm: float,
    rules: RoutingRules | None,
    chamfer_mm: float,
    max_bend_angle_deg: float,
    respect_locked: bool,
    stats: dict[str, Any],
    counted_skips: set[tuple[int, str, tuple[int, int], str]],
) -> tuple[list[dict[str, Any]], bool]:
    """Attempt safe branch-entry offset on degree >= 3 junctions with angle < 85 deg."""
    incident: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for idx, s in enumerate(grp_segs):
        p1, p2 = s["start"], s["end"]
        if _dist(p1, p2) < _AUDIT_MIN_LEN_MM - 1e-9:
            continue
        k1, k2 = _qpt(p1), _qpt(p2)
        if k1 == k2:
            continue
        incident[k1].append((idx, 0))
        incident[k2].append((idx, 1))

    return _try_acute_junction_replacements(
        incident, grp_segs, respect_locked, nid, layer, counted_skips, stats, anchors, protect_margin, arc_anchors,
        max_bend_angle_deg, keepout_zones, net_name, pads, pad_clr, other_segs, vias, copper_layers, clearance_mm,
        rules, chamfer_mm,
    )


def _record_remaining_junctions(
    grp_segs: list[dict[str, Any]],
    *,
    net_name: str,
    layer: str,
    stats: dict[str, Any],
) -> None:
    incident: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    for seg in grp_segs:
        x1, y1 = seg["start"]
        x2, y2 = seg["end"]
        if math.hypot(x2 - x1, y2 - y1) < _AUDIT_MIN_LEN_MM - 1e-9:
            continue
        k1, k2 = _qpt((x1, y1)), _qpt((x2, y2))
        if k1 == k2:
            continue
        incident[k1].append((x2 - x1, y2 - y1))
        incident[k2].append((x1 - x2, y1 - y2))

    for k in sorted(incident.keys()):
        vecs = incident[k]
        if len(vecs) < 3:
            continue
        for i in range(len(vecs)):
            for j in range(i + 1, len(vecs)):
                ang = _angle_deg_between(vecs[i], vecs[j])
                if ang is not None and ang < _JUNCTION_ANGLE_DEG:
                    stats["remaining_junctions"].append(
                        {
                            "net": net_name,
                            "layer": layer,
                            "at_mm": [k[0] / 100.0, k[1] / 100.0],
                            "angle_deg": round(ang, 1),
                        }
                    )


def _detect_sharp_bends(
    grp_segs, max_bend_angle_deg, respect_locked, nid, layer, counted_skips, stats, anchors, protect_margin,
    arc_anchors,
):
    incident: dict[tuple[int, int], list[tuple[int, int]]] = defaultdict(list)
    for idx, s in enumerate(grp_segs):
        p1, p2 = s["start"], s["end"]
        if _dist(p1, p2) < _MIN_SEG_LEN_MM:
            continue
        k1, k2 = _qpt(p1), _qpt(p2)
        if k1 == k2:
            continue
        incident[k1].append((idx, 0))
        incident[k2].append((idx, 1))

    sharp_bends: dict[tuple[int, int], tuple[int, int, int, int, float]] = {}
    for k in sorted(incident.keys()):
        inc = incident[k]
        if len(inc) != 2:
            continue
        (s1_idx, tag1), (s2_idx, tag2) = inc
        if s1_idx == s2_idx:
            continue
        s1, s2 = grp_segs[s1_idx], grp_segs[s2_idx]
        v1 = s1["start"] if tag1 == 0 else s1["end"]
        p1 = s1["end"] if tag1 == 0 else s1["start"]
        v2 = s2["start"] if tag2 == 0 else s2["end"]
        p2 = s2["end"] if tag2 == 0 else s2["start"]
        l1, l2 = _dist(p1, v1), _dist(p2, v2)
        if l1 < _AUDIT_MIN_LEN_MM - 1e-9 or l2 < _AUDIT_MIN_LEN_MM - 1e-9:
            continue
        ang = _angle_deg_between((p1[0] - v1[0], p1[1] - v1[1]), (p2[0] - v2[0], p2[1] - v2[1]))
        if ang is None or ang > max_bend_angle_deg:
            continue

        if respect_locked and (bool(s1.get("locked", False)) or bool(s2.get("locked", False))):
            skip_key = (nid, layer, k, "locked")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_locked"] += 1
            continue

        if _is_anchored(v1, anchors, protect_margin) or _is_anchored(v2, anchors, protect_margin):
            skip_key = (nid, layer, k, "pad")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_pad_anchored"] += 1
            continue

        if k in arc_anchors:
            continue

        sharp_bends[k] = (s1_idx, tag1, s2_idx, tag2, ang)
    return sharp_bends


def _plan_chamfer_replacements(
    sharp_bends, grp_segs, anchors, protect_margin, arc_anchors, respect_locked, chamfer_mm, keepout_zones, layer,
    net_name, pads, pad_clr, nid, layer_all_segs, vias, copper_layers, eff_clr, rules, stats, counted_skips,
):
    retreats: dict[tuple[int, int], float] = {}
    new_chamfers: list[dict[str, Any]] = []
    pass_changed = False

    for k in sorted(sharp_bends.keys()):
        s1_idx, tag1, s2_idx, tag2, ang = sharp_bends[k]
        s1, s2 = grp_segs[s1_idx], grp_segs[s2_idx]
        v1 = s1["start"] if tag1 == 0 else s1["end"]
        p1 = s1["end"] if tag1 == 0 else s1["start"]
        v2 = s2["start"] if tag2 == 0 else s2["end"]
        p2 = s2["end"] if tag2 == 0 else s2["start"]
        l1, l2 = _dist(p1, v1), _dist(p2, v2)

        far_k1, far_k2 = _qpt(p1), _qpt(p2)
        frac1 = 0.40 if far_k1 in sharp_bends else 0.45
        frac2 = 0.40 if far_k2 in sharp_bends else 0.45
        max_r1 = frac1 * l1
        max_r2 = frac2 * l2

        if _is_anchored(p1, anchors, protect_margin) or far_k1 in arc_anchors or (respect_locked and bool(s1.get("locked", False))):
            max_r1 = min(max_r1, max(0.0, l1 - _AUDIT_MIN_LEN_MM))
        if _is_anchored(p2, anchors, protect_margin) or far_k2 in arc_anchors or (respect_locked and bool(s2.get("locked", False))):
            max_r2 = min(max_r2, max(0.0, l2 - _AUDIT_MIN_LEN_MM))

        max_r = min(max_r1, max_r2)
        if max_r < 0.01:
            continue

        d_base = min(float(chamfer_mm), max_r)
        sin_half = math.sin(math.radians(max(ang, 0.1)) * 0.5)
        min_diag = 0.16 if ang <= 4.0 else 0.055
        if 2.0 * d_base * sin_half < min_diag:
            d_needed = min_diag / max(2.0 * sin_half, 1e-6)
            d_base = min(max_r, max(d_base, d_needed), max(float(chamfer_mm), 2.5))

        w1 = float(s1.get("width_mm", 0.2))
        w2 = float(s2.get("width_mm", 0.2))
        c_width = min(w1, w2) if (w1 > 0.0 and w2 > 0.0) else max(w1, w2, 0.2)

        chosen_d: float | None = None
        chosen_pts: tuple[tuple[float, float], tuple[float, float]] | None = None
        last_block: str | None = None

        for factor in (1.0, 0.5, 0.25):
            d = d_base * factor
            if d < 0.01:
                continue
            a_pt = (
                _rf(v1[0] + (d / l1) * (p1[0] - v1[0])),
                _rf(v1[1] + (d / l1) * (p1[1] - v1[1])),
            )
            b_pt = (
                _rf(v2[0] + (d / l2) * (p2[0] - v2[0])),
                _rf(v2[1] + (d / l2) * (p2[1] - v2[1])),
            )
            if _dist(a_pt, b_pt) < 0.015:
                continue
            if keepout_zones and segment_hits_keepout(a_pt, b_pt, layer, keepout_zones, check_tracks=True, check_vias=False):
                last_block = "keepout"
                continue
            if _foreign_pad_collision(
                a_pt, b_pt, c_width, layer, net_name, pads, pad_clr, orig_segs=[(v1, p1), (v2, p2)]
            ) or _foreign_copper_collision(
                a_pt, b_pt, c_width, layer, nid, net_name, layer_all_segs, vias, copper_layers,
                eff_clr, rules=rules, orig_segs=[(v1, p1), (v2, p2)],
            ):
                last_block = "obstacle"
                continue
            chosen_d = d
            chosen_pts = (a_pt, b_pt)
            break

        if chosen_d is not None and chosen_pts is not None:
            retreats[(s1_idx, tag1)] = chosen_d
            retreats[(s2_idx, tag2)] = chosen_d
            new_chamfers.append(_clone_seg(s1, chosen_pts[0], chosen_pts[1], width_mm=c_width, preserve_node=False))
            stats["bends_chamfered"] += 1
            pass_changed = True
        elif last_block == "keepout":
            skip_key = (nid, layer, k, "keepout")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_keepout"] += 1
        elif last_block == "obstacle":
            skip_key = (nid, layer, k, "obstacle")
            if skip_key not in counted_skips:
                counted_skips.add(skip_key)
                stats["skipped_obstacle"] += 1
    return retreats, new_chamfers, pass_changed


def _chamfer_copper_groups(
    by_group, group_net_name, all_segs_by_layer, rules, pad_fanout_clr, clearance_mm, pads, vias, copper_layers,
    arc_anchors_by_group, max_bend_angle_deg, respect_locked, counted_skips, stats, protect_margin, chamfer_mm,
    keepout_zones, out_segments,
):
    for key in sorted(by_group.keys()):
        nid, layer = key
        net_name = group_net_name.get(key, "")
        grp_segs = list(by_group[key])
        layer_all_segs = all_segs_by_layer.get(layer, [])
        if rules is not None:
            net_clr = float(rules.clearance_mm(net_name))
            pad_clr = min(net_clr, pad_fanout_clr) if pad_fanout_clr is not None else net_clr
            eff_clr = net_clr
        else:
            pad_clr = float(clearance_mm)
            eff_clr = float(clearance_mm)
        anchors = _build_pad_via_anchors(nid, net_name, layer, pads, vias, copper_layers)
        arc_anchors = arc_anchors_by_group.get(key, set())

        # Pass 1 & 2: degree-2 bend chamfering (converges even <= 4 deg acute bends to > 92 deg).
        for _ in range(2):
            sharp_bends = _detect_sharp_bends(
                grp_segs, max_bend_angle_deg, respect_locked, nid, layer, counted_skips, stats, anchors,
                protect_margin, arc_anchors,
            )

            if not sharp_bends:
                break

            retreats, new_chamfers, pass_changed = _plan_chamfer_replacements(
                sharp_bends, grp_segs, anchors, protect_margin, arc_anchors, respect_locked, chamfer_mm,
                keepout_zones, layer, net_name, pads, pad_clr, nid, layer_all_segs, vias, copper_layers, eff_clr,
                rules, stats, counted_skips,
            )

            if not pass_changed:
                break

            rebuilt: list[dict[str, Any]] = []
            for idx, seg in enumerate(grp_segs):
                d0 = retreats.get((idx, 0), 0.0)
                d1 = retreats.get((idx, 1), 0.0)
                if d0 <= 0.0 and d1 <= 0.0:
                    rebuilt.append(seg)
                    continue
                p0 = (float(seg["start"][0]), float(seg["start"][1]))
                p1 = (float(seg["end"][0]), float(seg["end"][1]))
                seg_len = _dist(p0, p1)
                if seg_len < _MIN_SEG_LEN_MM:
                    continue
                new_p0 = p0 if d0 <= 0.0 else (_rf(p0[0] + (d0 / seg_len) * (p1[0] - p0[0])), _rf(p0[1] + (d0 / seg_len) * (p1[1] - p0[1])))
                new_p1 = p1 if d1 <= 0.0 else (_rf(p1[0] + (d1 / seg_len) * (p0[0] - p1[0])), _rf(p1[1] + (d1 / seg_len) * (p0[1] - p1[1])))
                if _dist(new_p0, new_p1) >= _MIN_SEG_LEN_MM:
                    rebuilt.append(_clone_seg(seg, new_p0, new_p1, preserve_node=False))

            rebuilt.extend(new_chamfers)
            grp_segs = _dedup_segments(rebuilt)

        # Resolve unlocked & unanchored degree >= 3 acute junctions (< 85 deg).
        for _ in range(len(grp_segs) + 1):
            grp_segs, j_changed = _resolve_acute_junctions_in_group(
                grp_segs,
                nid=nid,
                net_name=net_name,
                layer=layer,
                anchors=anchors,
                arc_anchors=arc_anchors,
                protect_margin=protect_margin,
                keepout_zones=keepout_zones,
                pads=pads,
                other_segs=layer_all_segs,
                vias=vias,
                copper_layers=copper_layers,
                pad_clr=pad_clr,
                clearance_mm=eff_clr,
                rules=rules,
                chamfer_mm=chamfer_mm,
                max_bend_angle_deg=max_bend_angle_deg,
                respect_locked=respect_locked,
                stats=stats,
                counted_skips=counted_skips,
            )
            if not j_changed:
                break

        _record_remaining_junctions(grp_segs, net_name=net_name, layer=layer, stats=stats)
        out_segments.extend(grp_segs)


def chamfer_bends_45deg(
    segments: list[dict],
    *,
    pads: list[dict] | None = None,
    vias: list[dict] | None = None,
    keepout_zones: list[dict] | None = None,
    arcs: list[dict] | None = None,
    copper_layers: list[str] | None = None,
    chamfer_mm: float = 0.5,
    max_bend_angle_deg: float = 92.0,
    respect_locked: bool = True,
    pad_protect_margin_mm: float = 0.05,
    clearance_mm: float = _DEFAULT_PAD_CLEARANCE_MM,
    rules: RoutingRules | None = None,
    all_segments: list[dict[str, Any]] | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    """Chamfer <= `max_bend_angle_deg` degree-2 bends to 45 deg and offset safe acute junctions."""
    protect_margin = max(float(pad_protect_margin_mm), 0.05)
    pad_fanout_clr = detect_pad_fanout_clearance(rules) if rules is not None else None
    all_segs_by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for oseg in (all_segments if all_segments is not None else segments):
        all_segs_by_layer[str(oseg.get("layer", ""))].append(oseg)

    by_group: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    group_net_name: dict[tuple[int, str], str] = {}
    for seg in segments:
        nid = int(seg.get("net_id", 0))
        layer = str(seg.get("layer", ""))
        key = (nid, layer)
        by_group[key].append(seg)
        if not group_net_name.get(key) and seg.get("net"):
            group_net_name[key] = str(seg["net"])

    arc_anchors_by_group: dict[tuple[int, str], set[tuple[int, int]]] = defaultdict(set)
    for arc in arcs or ():
        key = (int(arc.get("net_id", 0)), str(arc.get("layer", "")))
        arc_anchors_by_group[key].add(_qpt(arc["start"]))
        arc_anchors_by_group[key].add(_qpt(arc["end"]))

    stats: dict[str, Any] = {
        "bends_chamfered": 0,
        "skipped_pad_anchored": 0,
        "skipped_locked": 0,
        "skipped_keepout": 0,
        "skipped_obstacle": 0,
        "remaining_junctions": [],
    }
    counted_skips: set[tuple[int, str, tuple[int, int], str]] = set()
    out_segments: list[dict[str, Any]] = []

    _chamfer_copper_groups(
        by_group, group_net_name, all_segs_by_layer, rules, pad_fanout_clr, clearance_mm, pads, vias, copper_layers,
        arc_anchors_by_group, max_bend_angle_deg, respect_locked, counted_skips, stats, protect_margin, chamfer_mm,
        keepout_zones, out_segments,
    )

    return _dedup_segments(out_segments), stats


def _count_bends(
    segments: list[dict[str, Any]],
    arcs: list[dict[str, Any]] | None,
    max_bend_angle_deg: float,
) -> int:
    """Count SI-001 bends matching `audit_si_emc.check_acute_bends` semantics."""
    by_group_segs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for seg in segments:
        net = str(seg.get("net") or "")
        if not net:
            continue
        by_group_segs[(net, str(seg.get("layer", "")))].append(seg)

    by_group_arcs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for arc in arcs or ():
        net = str(arc.get("net") or "")
        if not net:
            continue
        by_group_arcs[(net, str(arc.get("layer", "")))].append(arc)

    count = 0
    for key in sorted(set(by_group_segs.keys()) | set(by_group_arcs.keys())):
        adj: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
        for seg in by_group_segs.get(key, ()):
            x1, y1 = seg["start"]
            x2, y2 = seg["end"]
            if math.hypot(x2 - x1, y2 - y1) < _AUDIT_MIN_LEN_MM - 1e-9:
                continue
            k1, k2 = _qpt((x1, y1)), _qpt((x2, y2))
            if k1 == k2:
                continue
            adj[k1].append((x2 - x1, y2 - y1))
            adj[k2].append((x1 - x2, y1 - y2))

        for arc in by_group_arcs.get(key, ()):
            x1, y1 = arc["start"]
            mx, my = arc["mid"]
            x2, y2 = arc["end"]
            # Approximate tangent directions cleanly for arc endpoint checks.
            if math.hypot(mx - x1, my - y1) + math.hypot(x2 - mx, y2 - my) < _AUDIT_MIN_LEN_MM - 1e-9:
                continue
            k1, k2 = _qpt((x1, y1)), _qpt((x2, y2))
            if k1 == k2:
                continue
            ax, ay = x1 - mx, y1 - my
            bx, by = x2 - mx, y2 - my
            denom = 2.0 * (ax * by - ay * bx)
            if abs(denom) > 1e-9:
                a2 = ax * ax + ay * ay
                b2 = bx * bx + by * by
                cx = mx + (a2 * by - b2 * ay) / denom
                cy = my + (ax * b2 - bx * a2) / denom
                r = math.hypot(x1 - cx, y1 - cy)
                a0 = math.atan2(y1 - cy, x1 - cx)
                am = math.atan2(my - cy, mx - cx)
                a1 = math.atan2(y2 - cy, x2 - cx)
                ccw_m = (am - a0) % (2.0 * math.pi)
                ccw_1 = (a1 - a0) % (2.0 * math.pi)
                sweep = ccw_1 if ccw_m <= ccw_1 + 1e-9 else ccw_1 - 2.0 * math.pi
                sgn = 1.0 if sweep >= 0.0 else -1.0
                v_start = (-math.sin(a0) * sgn, math.cos(a0) * sgn)
                a_end = a0 + sweep
                v_end = (math.sin(a_end) * sgn, -math.cos(a_end) * sgn)
            else:
                v_start = (x2 - x1, y2 - y1)
                v_end = (x1 - x2, y1 - y2)
            adj[k1].append(v_start)
            adj[k2].append(v_end)

        for vecs in adj.values():
            n_vecs = len(vecs)
            if n_vecs < 2:
                continue
            for idx_a in range(n_vecs):
                for idx_b in range(idx_a + 1, n_vecs):
                    ang = _angle_deg_between(vecs[idx_a], vecs[idx_b])
                    if ang is None:
                        continue
                    is_bad = (ang <= max_bend_angle_deg) if n_vecs == 2 else (ang < _JUNCTION_ANGLE_DEG)
                    if is_bad:
                        count += 1
    return count


def _replace_pcb_segments(pcb_root: list, final_segments: list[dict[str, Any]]) -> None:
    insert_idx: int | None = None
    kept_nodes: list[Any] = []
    for item in pcb_root:
        if isinstance(item, list) and item and item[0] == "segment":
            if insert_idx is None:
                insert_idx = len(kept_nodes)
            continue
        kept_nodes.append(item)

    if insert_idx is None:
        insert_idx = len(kept_nodes)

    seg_nodes: list[list] = []
    for seg in final_segments:
        existing_node = seg.get("node")
        if isinstance(existing_node, list) and existing_node and existing_node[0] == "segment":
            seg_nodes.append(existing_node)
        else:
            uid = str(seg.get("uuid") or "") or None
            seg_nodes.append(
                make_segment_node(
                    seg["start"],
                    seg["end"],
                    float(seg["width_mm"]),
                    str(seg["layer"]),
                    int(seg["net_id"]),
                    locked=bool(seg.get("locked", False)),
                    uid=uid,
                )
            )

    pcb_root[:] = kept_nodes[:insert_idx] + seg_nodes + kept_nodes[insert_idx:]


def _clean_short_power_via_stubs(
    segments: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    rules: RoutingRules | None,
    *,
    max_len_mm: float = 0.15,
    respect_locked: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Remove redundant <0.15 mm narrow POWER stubs wholly inside a same-net via pad."""
    if rules is None or not vias:
        return segments, 0
    vias_by_net: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    for v in vias:
        vnet = str(v.get("net") or "").strip()
        vat = v.get("at")
        if vnet and vat:
            vrad = 0.5 * float(v.get("size_mm") or 0.6)
            vias_by_net[vnet].append((float(vat[0]), float(vat[1]), vrad))
    if not vias_by_net:
        return segments, 0

    def _is_power(net: str) -> bool:
        if not net:
            return False
        low = net.lower()
        if low in ("gnd", "agnd", "dgnd", "pgnd", "vss") or low.startswith("gnd"):
            return True
        return "POWER" in {c.upper() for c in rules.net_classes(net)}

    drop_indices: set[int] = set()
    snaps: dict[int, tuple[str, tuple[float, float]]] = {}
    for idx, seg in enumerate(segments):
        if respect_locked and bool(seg.get("locked", False)):
            continue
        net = str(seg.get("net") or "").strip()
        if not _is_power(net) or net not in vias_by_net:
            continue
        req_w = float(rules.track_width_mm(net))
        w = float(seg.get("width_mm") or 0.0)
        if w >= req_w - 1e-4:
            continue
        s0, s1 = seg["start"], seg["end"]
        seg_len = math.hypot(s1[0] - s0[0], s1[1] - s0[1])
        if seg_len >= max_len_mm - 1e-6:
            continue
        match_via = next(
            (
                (vx, vy)
                for vx, vy, vr in vias_by_net[net]
                if math.hypot(s0[0] - vx, s0[1] - vy) <= vr + 0.02
                and math.hypot(s1[0] - vx, s1[1] - vy) <= vr + 0.02
            ),
            None,
        )
        if match_via is None:
            continue
        vx, vy = match_via
        d0 = math.hypot(s0[0] - vx, s0[1] - vy)
        d1 = math.hypot(s1[0] - vx, s1[1] - vy)
        off_pt = s0 if d0 >= d1 else s1
        layer = str(seg.get("layer") or "")
        cand_snaps: list[tuple[int, str, tuple[float, float]]] = []
        blocked_locked = False
        for jdx, other in enumerate(segments):
            if jdx == idx or str(other.get("net") or "") != net or str(other.get("layer") or "") != layer:
                continue
            if math.hypot(other["start"][0] - off_pt[0], other["start"][1] - off_pt[1]) <= 1e-3:
                if respect_locked and bool(other.get("locked", False)):
                    blocked_locked = True
                    break
                cand_snaps.append((jdx, "start", (vx, vy)))
            elif math.hypot(other["end"][0] - off_pt[0], other["end"][1] - off_pt[1]) <= 1e-3:
                if respect_locked and bool(other.get("locked", False)):
                    blocked_locked = True
                    break
                cand_snaps.append((jdx, "end", (vx, vy)))
        if blocked_locked:
            continue
        for jdx, end_key, pt in cand_snaps:
            snaps[jdx] = (end_key, pt)
        drop_indices.add(idx)

    if not drop_indices:
        return segments, 0
    out: list[dict[str, Any]] = []
    for idx, seg in enumerate(segments):
        if idx in drop_indices:
            continue
        if idx in snaps:
            end_key, new_pt = snaps[idx]
            updated = dict(seg)
            updated[end_key] = new_pt
            updated.pop("node", None)
            out.append(updated)
        else:
            out.append(seg)
    return out, len(drop_indices)


def polish_pcb_ast(
    pcb_root: list,
    *,
    chamfer_mm: float = 0.5,
    max_bend_angle_deg: float = 92.0,
    respect_locked: bool = True,
    split_junctions: bool = True,
    max_width_mm: float | None = 0.25,
    allowed_layers: tuple[str, ...] | None = ("F.Cu", "B.Cu"),
    rules: RoutingRules | None = None,
    clean_locked_power_stubs: bool = False,
) -> dict[str, Any]:
    """Split collinear T-junctions and chamfer sharp bends in-place on a KiCad PCB AST.

    By default only unlocked/eligible outer-layer signal traces (`F.Cu`/`B.Cu`,
    width `<= 0.25 mm`) are polished; inner-layer power/plane trunks and wider
    power rails are bypassed untouched to prevent 90-degree T-stub artifacts.
    """
    ctx = extract_routing_context(pcb_root)
    orig_segments = ctx["segments"]
    pads = ctx["pads"]
    vias = ctx["vias"]
    arcs = ctx["arcs"]
    keepouts = ctx["keepout_zones"]
    copper_layers = ctx["copper_layers"]

    segments_before = len(orig_segments)
    bends_before = _count_bends(orig_segments, arcs, max_bend_angle_deg)

    eligible: list[dict[str, Any]] = []
    bypassed: list[dict[str, Any]] = []
    allowed_set = set(allowed_layers) if allowed_layers is not None else None
    for seg in orig_segments:
        layer_ok = allowed_set is None or str(seg.get("layer", "")) in allowed_set
        width_ok = max_width_mm is None or float(seg.get("width_mm") or 0.0) <= float(max_width_mm) + 1e-6
        is_protected_locked = bool(respect_locked and seg.get("locked", False))
        if (layer_ok and width_ok) or is_protected_locked:
            eligible.append(seg)
        else:
            bypassed.append(seg)

    working = eligible
    splits_performed = 0
    if split_junctions:
        working, splits_performed = split_collinear_junctions(
            working,
            pads=pads,
            vias=vias,
            arcs=arcs,
            copper_layers=copper_layers,
            respect_locked=respect_locked,
        )

    polished, stats = chamfer_bends_45deg(
        working,
        pads=pads,
        vias=vias,
        keepout_zones=keepouts,
        arcs=arcs,
        copper_layers=copper_layers,
        chamfer_mm=chamfer_mm,
        max_bend_angle_deg=max_bend_angle_deg,
        respect_locked=respect_locked,
        rules=rules,
        all_segments=orig_segments,
    )

    cleaned_segs, stubs_cleaned = _clean_short_power_via_stubs(
        polished + bypassed, vias, rules, respect_locked=(respect_locked and not clean_locked_power_stubs)
    )
    final_segments = _dedup_segments(cleaned_segs)
    _replace_pcb_segments(pcb_root, final_segments)
    bends_after = _count_bends(final_segments, arcs, max_bend_angle_deg)

    return {
        "splits_performed": int(splits_performed),
        "bends_chamfered": int(stats["bends_chamfered"]),
        "bends_before": int(bends_before),
        "bends_after": int(bends_after),
        "skipped_pad_anchored": int(stats["skipped_pad_anchored"]),
        "skipped_locked": int(stats["skipped_locked"]),
        "skipped_keepout": int(stats["skipped_keepout"]),
        "skipped_obstacle": int(stats["skipped_obstacle"]),
        "skipped_width_or_layer": len(bypassed),
        "power_via_stubs_cleaned": int(stubs_cleaned),
        "remaining_junctions": list(stats["remaining_junctions"]),
        "segments_before": int(segments_before),
        "segments_after": int(len(final_segments)),
    }


__all__ = [
    "chamfer_bends_45deg",
    "polish_pcb_ast",
    "split_collinear_junctions",
]
