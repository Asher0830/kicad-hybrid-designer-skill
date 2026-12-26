"""Pure-Python physical copper connectivity equivalence checker for KiCad PCBs."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

if __package__ == "scripts._pipeline":
    from .._placement.geometry import _extract_poly_pts, point_in_outlines
    from .._routing.common import (
        _pad_matches_layer,
        _segment_to_pad_edge_dist,
        _segments_intersect_inclusive,
        extract_routing_context,
        point_to_segment_dist,
    )
    from .._scaffold.contract import _rf
    from .._sexp import find_all_sub, find_sub, resolve_net_name
else:
    from _placement.geometry import _extract_poly_pts, point_in_outlines
    from _routing.common import (
        _pad_matches_layer,
        _segment_to_pad_edge_dist,
        _segments_intersect_inclusive,
        extract_routing_context,
        point_to_segment_dist,
    )
    from _scaffold.contract import _rf
    from _sexp import find_all_sub, find_sub, resolve_net_name


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _extract_copper_zones(
    pcb_root: list,
    id_to_name: dict[int, str],
    copper_layers: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (filled_zone_polys, unfilled_pour_zones) from non-keepout copper zones."""
    filled_polys: list[dict[str, Any]] = []
    unfilled_zones: list[dict[str, Any]] = []

    for item in pcb_root:
        if not isinstance(item, list) or not item or item[0] != "zone":
            continue
        if find_sub(item, "keepout") is not None:
            continue

        net_sub = find_sub(item, "net")
        net_name_sub = find_sub(item, "net_name")
        net_name = ""
        if net_name_sub and len(net_name_sub) >= 2:
            net_name = str(net_name_sub[1]).strip()
        if not net_name and net_sub and len(net_sub) >= 2:
            net_name = resolve_net_name(str(net_sub[1]), id_to_name)
        if not net_name:
            continue

        zone_layers: list[str] = []
        layer_sub = find_sub(item, "layer")
        if layer_sub and len(layer_sub) >= 2:
            zone_layers.append(str(layer_sub[1]))
        layers_sub = find_sub(item, "layers")
        if layers_sub and len(layers_sub) >= 2:
            for tok in layers_sub[1:]:
                ly = str(tok)
                if ly == "*.Cu":
                    for cu in copper_layers:
                        if cu not in zone_layers:
                            zone_layers.append(cu)
                elif ly not in zone_layers:
                    zone_layers.append(ly)

        filled_nodes = find_all_sub(item, "filled_polygon")
        added_poly = False
        for fp_node in filled_nodes:
            fp_layer_sub = find_sub(fp_node, "layer")
            fp_layer = str(fp_layer_sub[1]) if fp_layer_sub and len(fp_layer_sub) >= 2 else (
                zone_layers[0] if zone_layers else "B.Cu"
            )
            pts = _extract_poly_pts(find_sub(fp_node, "pts"), max_sagitta_mm=0.05)
            if len(pts) >= 3:
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                filled_polys.append(
                    {
                        "net": net_name,
                        "layer": fp_layer,
                        "points": pts,
                        "bbox": (min(xs), min(ys), max(xs), max(ys)),
                    }
                )
                added_poly = True

        if not added_poly:
            unfilled_zones.append(
                {
                    "net": net_name,
                    "layer": ",".join(zone_layers) if zone_layers else "unknown",
                    "hint": "Pour zone has no filled_polygon; run headless zone refill (pcbnew) or press 'B' in KiCad PCB Editor.",
                }
            )

    return filled_polys, unfilled_zones


def _via_layers_for_board(via: dict[str, Any], copper_layers: list[str]) -> list[str]:
    raw_layers = [str(ly) for ly in (via.get("layers") or []) if str(ly).endswith(".Cu")]
    if not copper_layers:
        return raw_layers or ["F.Cu", "B.Cu"]
    if "F.Cu" in raw_layers and "B.Cu" in raw_layers:
        return list(copper_layers)
    if len(raw_layers) >= 2 and raw_layers[0] in copper_layers and raw_layers[1] in copper_layers:
        i0 = copper_layers.index(raw_layers[0])
        i1 = copper_layers.index(raw_layers[1])
        lo, hi = min(i0, i1), max(i0, i1)
        return copper_layers[lo : hi + 1]
    return list(copper_layers)


def _approx_intersection_point(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> list[float]:
    dx1, dy1 = a2[0] - a1[0], a2[1] - a1[1]
    dx2, dy2 = b2[0] - b1[0], b2[1] - b1[1]
    denom = dx1 * dy2 - dy1 * dx2
    if abs(denom) > 1e-9:
        t = ((b1[0] - a1[0]) * dy2 - (b1[1] - a1[1]) * dx2) / denom
        t = max(0.0, min(1.0, t))
        return [_rf(a1[0] + t * dx1), _rf(a1[1] + t * dy1)]
    return [_rf(0.25 * (a1[0] + a2[0] + b1[0] + b2[0])), _rf(0.25 * (a1[1] + a2[1] + b1[1] + b2[1]))]


def _detect_same_layer_shorts(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_layer: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for seg in segments:
        net = seg.get("net") or ""
        if net:
            by_layer[seg["layer"]].append(seg)

    shorts: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    for layer, segs in sorted(by_layer.items()):
        n = len(segs)
        for i in range(n):
            sa = segs[i]
            na = sa["net"]
            a1, a2 = sa["start"], sa["end"]
            for j in range(i + 1, n):
                sb = segs[j]
                nb = sb["net"]
                if na == nb:
                    continue
                b1, b2 = sb["start"], sb["end"]
                wa = float(sa.get("width_mm") or 0.0)
                wb = float(sb.get("width_mm") or 0.0)
                min_edge_dist = min(
                    point_to_segment_dist(a1, b1, b2),
                    point_to_segment_dist(a2, b1, b2),
                    point_to_segment_dist(b1, a1, a2),
                    point_to_segment_dist(b2, a1, a2),
                )
                half_sum = 0.5 * (wa + wb)
                if _segments_intersect_inclusive(a1, a2, b1, b2) or (half_sum > 0.0 and min_edge_dist < half_sum - 1e-4):
                    pair_key = (layer, min(na, nb), max(na, nb))
                    if pair_key not in seen_pairs:
                        seen_pairs.add(pair_key)
                        shorts.append(
                            {
                                "net_a": pair_key[1],
                                "net_b": pair_key[2],
                                "layer": layer,
                                "at_mm": _approx_intersection_point(a1, a2, sb["start"], sb["end"]),
                            }
                        )
    return shorts


def _connect_pads(uf, net_pads, net_segs, net_arcs, net_vias, net_polys, off_s, off_a, off_v, off_z, copper_layers, tol_mm):
    # 1. Pad <-> segment / arc / via
    for pi, pad in enumerate(net_pads):
        for si, seg in enumerate(net_segs):
            if not _pad_matches_layer(seg["layer"], pad):
                continue
            s_tol = tol_mm + 0.5 * float(seg.get("width_mm") or 0.0)
            if _segment_to_pad_edge_dist(seg["start"], seg["end"], pad) <= s_tol:
                uf.union(pi, off_s + si)

        for ai, arc in enumerate(net_arcs):
            if not _pad_matches_layer(arc["layer"], pad):
                continue
            if (
                _segment_to_pad_edge_dist(arc["start"], arc["start"], pad) <= tol_mm
                or _segment_to_pad_edge_dist(arc["end"], arc["end"], pad) <= tol_mm
                or _segment_to_pad_edge_dist(arc["mid"], arc["mid"], pad) <= tol_mm
            ):
                uf.union(pi, off_a + ai)

        for vi, via in enumerate(net_vias):
            v_layers = _via_layers_for_board(via, copper_layers)
            if any(_pad_matches_layer(ly, pad) for ly in v_layers):
                v_tol = tol_mm + 0.5 * float(via.get("size_mm") or 0.0)
                if _segment_to_pad_edge_dist(via["at"], via["at"], pad) <= v_tol:
                    uf.union(pi, off_v + vi)

        for zi, poly in enumerate(net_polys):
            if not _pad_matches_layer(poly["layer"], pad):
                continue
            x0, y0, x1, y1 = poly["bbox"]
            px, py = float(pad["x_mm"]), float(pad["y_mm"])
            pad_r = max(
                0.5 * float(pad.get("size_w_mm") or 0.0),
                0.5 * float(pad.get("size_h_mm") or 0.0),
                0.5 * float(pad.get("drill_mm") or 0.0),
            )
            reach = pad_r + tol_mm
            if x0 - reach <= px <= x1 + reach and y0 - reach <= py <= y1 + reach:
                pts = poly["points"]
                if point_in_outlines((px, py), [pts]) or any(
                    _segment_to_pad_edge_dist(pts[k], pts[(k + 1) % len(pts)], pad) <= tol_mm
                    for k in range(len(pts))
                ):
                    uf.union(pi, off_z + zi)


def _connect_trace_endpoints(uf, net_segs, net_arcs, n_s, n_a, off_s, off_a, tol_mm):
    # 2. Segment <-> segment (same layer, endpoint-to-segment T-junction inclusive)
    for i in range(n_s):
        s1 = net_segs[i]
        ly = s1["layer"]
        a1, a2 = s1["start"], s1["end"]
        for j in range(i + 1, n_s):
            s2 = net_segs[j]
            if s2["layer"] != ly:
                continue
            b1, b2 = s2["start"], s2["end"]
            if (
                _segments_intersect_inclusive(a1, a2, b1, b2)
                or point_to_segment_dist(a1, b1, b2) <= tol_mm
                or point_to_segment_dist(a2, b1, b2) <= tol_mm
                or point_to_segment_dist(b1, a1, a2) <= tol_mm
                or point_to_segment_dist(b2, a1, a2) <= tol_mm
            ):
                uf.union(off_s + i, off_s + j)

    # 3. Arc <-> segment / arc (same layer)
    for ai, arc in enumerate(net_arcs):
        ly = arc["layer"]
        apts = (arc["start"], arc["end"])
        for si, seg in enumerate(net_segs):
            if seg["layer"] != ly:
                continue
            if any(point_to_segment_dist(pt, seg["start"], seg["end"]) <= tol_mm for pt in apts):
                uf.union(off_a + ai, off_s + si)
        for aj in range(ai + 1, n_a):
            arc2 = net_arcs[aj]
            if arc2["layer"] != ly:
                continue
            if any(
                math.hypot(p1[0] - p2[0], p1[1] - p2[1]) <= tol_mm
                for p1 in apts
                for p2 in (arc2["start"], arc2["end"])
            ):
                uf.union(off_a + ai, off_a + aj)


def _connect_vias_and_zones(uf, net_segs, net_arcs, net_vias, net_polys, n_v, off_s, off_a, off_v, off_z, copper_layers, tol_mm):
    # 4. Via <-> segment / arc / via / filled_polygon
    for vi, via in enumerate(net_vias):
        vat = via["at"]
        v_layers = set(_via_layers_for_board(via, copper_layers))
        v_tol = tol_mm + 0.5 * float(via.get("size_mm") or 0.0)
        for si, seg in enumerate(net_segs):
            if seg["layer"] in v_layers and point_to_segment_dist(vat, seg["start"], seg["end"]) <= v_tol:
                uf.union(off_v + vi, off_s + si)
        for ai, arc in enumerate(net_arcs):
            if arc["layer"] in v_layers and any(
                math.hypot(vat[0] - pt[0], vat[1] - pt[1]) <= v_tol for pt in (arc["start"], arc["end"])
            ):
                uf.union(off_v + vi, off_a + ai)
        for vj in range(vi + 1, n_v):
            via2 = net_vias[vj]
            v2_layers = set(_via_layers_for_board(via2, copper_layers))
            if v_layers & v2_layers:
                if math.hypot(vat[0] - via2["at"][0], vat[1] - via2["at"][1]) <= v_tol + 0.5 * float(
                    via2.get("size_mm") or 0.0
                ):
                    uf.union(off_v + vi, off_v + vj)
        for zi, poly in enumerate(net_polys):
            if poly["layer"] not in v_layers:
                continue
            x0, y0, x1, y1 = poly["bbox"]
            if x0 - v_tol <= vat[0] <= x1 + v_tol and y0 - v_tol <= vat[1] <= y1 + v_tol:
                pts = poly["points"]
                if point_in_outlines(vat, [pts]) or any(
                    point_to_segment_dist(vat, pts[k], pts[(k + 1) % len(pts)]) <= v_tol
                    for k in range(len(pts))
                ):
                    uf.union(off_v + vi, off_z + zi)

    # 5. Segment / arc <-> filled_polygon
    for zi, poly in enumerate(net_polys):
        ply = poly["layer"]
        pts = poly["points"]
        for si, seg in enumerate(net_segs):
            if seg["layer"] == ply and (
                point_in_outlines(seg["start"], [pts]) or point_in_outlines(seg["end"], [pts])
            ):
                uf.union(off_s + si, off_z + zi)
        for ai, arc in enumerate(net_arcs):
            if arc["layer"] == ply and (
                point_in_outlines(arc["start"], [pts]) or point_in_outlines(arc["end"], [pts])
            ):
                uf.union(off_a + ai, off_z + zi)


def _summarize_net_islands(net_name, islands_map):
    islands_list = list(islands_map.values())
    islands_summary: list[dict[str, Any]] = []
    for grp in islands_list:
        pad_labels = sorted(f"{p['ref']}.{p['num']}" for p in grp)
        ax = _rf(sum(float(p["x_mm"]) for p in grp) / len(grp))
        ay = _rf(sum(float(p["y_mm"]) for p in grp) / len(grp))
        islands_summary.append({"pads": pad_labels, "anchor_mm": [ax, ay]})
    islands_summary.sort(key=lambda item: item["pads"][0])

    min_gap = float("inf")
    for i in range(len(islands_list)):
        for j in range(i + 1, len(islands_list)):
            for pa in islands_list[i]:
                for pb in islands_list[j]:
                    d = math.hypot(float(pa["x_mm"]) - float(pb["x_mm"]), float(pa["y_mm"]) - float(pb["y_mm"]))
                    if d < min_gap:
                        min_gap = d

    return {
        "net": net_name,
        "islands_count": len(islands_summary),
        "islands": islands_summary,
        "min_gap_mm": round(min_gap, 3) if math.isfinite(min_gap) else 0.0,
        }


def check_pcb_connectivity(pcb_root: list, *, tol_mm: float = 0.05) -> dict[str, Any]:
    """Verify physical copper equivalence (pads, tracks, arcs, vias, filled zones) per net."""
    ctx = extract_routing_context(pcb_root)
    id_to_name: dict[int, str] = ctx["nets"]["id_to_name"]
    copper_layers: list[str] = ctx["copper_layers"] or ["F.Cu", "B.Cu"]

    filled_polys, unfilled_zones = _extract_copper_zones(pcb_root, id_to_name, copper_layers)
    same_layer_shorts = _detect_same_layer_shorts(ctx["segments"])

    pads_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pad in ctx["pads"]:
        if pad.get("is_npth") or not pad.get("net"):
            continue
        pads_by_net[pad["net"]].append(pad)

    segs_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for seg in ctx["segments"]:
        if seg.get("net"):
            segs_by_net[seg["net"]].append(seg)

    arcs_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for arc in ctx["arcs"]:
        if arc.get("net"):
            arcs_by_net[arc["net"]].append(arc)

    vias_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for via in ctx["vias"]:
        if via.get("net"):
            vias_by_net[via["net"]].append(via)

    polys_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for poly in filled_polys:
        polys_by_net[poly["net"]].append(poly)

    checked_nets = 0
    fully_connected_nets = 0
    incomplete_nets: list[dict[str, Any]] = []

    for net_name in sorted(pads_by_net):
        net_pads = pads_by_net[net_name]
        if len(net_pads) < 2:
            continue
        checked_nets += 1

        net_segs = segs_by_net.get(net_name, [])
        net_arcs = arcs_by_net.get(net_name, [])
        net_vias = vias_by_net.get(net_name, [])
        net_polys = polys_by_net.get(net_name, [])

        # Node indexing:
        # [0 .. P-1] = pads
        # [P .. P+S-1] = segments
        # [P+S .. P+S+A-1] = arcs
        # [P+S+A .. P+S+A+V-1] = vias
        # [P+S+A+V .. P+S+A+V+Z-1] = filled_polygons
        n_p = len(net_pads)
        n_s = len(net_segs)
        n_a = len(net_arcs)
        n_v = len(net_vias)
        n_z = len(net_polys)
        uf = _UnionFind(n_p + n_s + n_a + n_v + n_z)

        off_s = n_p
        off_a = off_s + n_s
        off_v = off_a + n_a
        off_z = off_v + n_v

        _connect_pads(uf, net_pads, net_segs, net_arcs, net_vias, net_polys, off_s, off_a, off_v, off_z, copper_layers, tol_mm)
        _connect_trace_endpoints(uf, net_segs, net_arcs, n_s, n_a, off_s, off_a, tol_mm)
        _connect_vias_and_zones(uf, net_segs, net_arcs, net_vias, net_polys, n_v, off_s, off_a, off_v, off_z, copper_layers, tol_mm)
        islands_map: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for pi, pad in enumerate(net_pads):
            islands_map[uf.find(pi)].append(pad)

        if len(islands_map) == 1:
            fully_connected_nets += 1
        else:
            incomplete_nets.append(_summarize_net_islands(net_name, islands_map))

    return {
        "checked_nets": checked_nets,
        "fully_connected_nets": fully_connected_nets,
        "incomplete_nets": incomplete_nets,
        "unfilled_pour_zones": unfilled_zones,
        "same_layer_shorts": same_layer_shorts,
        "all_connected": (len(incomplete_nets) == 0 and len(same_layer_shorts) == 0),
    }


__all__ = ["check_pcb_connectivity"]
