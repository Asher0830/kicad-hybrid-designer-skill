"""Generic data-driven 3-tuple A* PCB router with EP-aware fanout, SI-003 stitching, and SI-002 meandering (stdlib only)."""

from __future__ import annotations

import fnmatch
import heapq
import math
import re
from collections import defaultdict
from typing import Any

if __package__ == "scripts._routing":
    from .._sexp import find_all_sub, find_sub, is_gnd_name, parse_xy
    from .common import (
        RoutingRules,
        _pad_matches_layer,
        _segment_to_pad_edge_dist,
        extract_routing_context,
        make_segment_node,
        make_via_node,
        point_hits_keepout,
        point_to_segment_dist,
        segment_hits_keepout,
        segment_to_segment_dist,
    )
else:
    from _sexp import find_all_sub, find_sub, is_gnd_name, parse_xy
    from _routing.common import (
        RoutingRules,
        _pad_matches_layer,
        _segment_to_pad_edge_dist,
        extract_routing_context,
        make_segment_node,
        make_via_node,
        point_hits_keepout,
        point_to_segment_dist,
        segment_hits_keepout,
        segment_to_segment_dist,
    )


def _rf(val: float) -> float:
    return round(float(val), 4)


def _dist_point_to_segment(
    pt: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    return point_to_segment_dist(pt, a, b)


def point_in_outlines(pt: tuple[float, float], polys: list[list[tuple[float, float]]]) -> bool:
    """Return True if `pt` lies inside or on the boundary of any polygon in `polys`."""
    px, py = pt
    for poly in polys:
        n = len(poly)
        if n < 3:
            continue
        inside = False
        for i in range(n):
            a = poly[i]
            b = poly[(i + 1) % n]
            if point_to_segment_dist(pt, a, b) <= 1e-6:
                return True
            x1, y1 = a
            x2, y2 = b
            if ((y1 > py) != (y2 > py)) and (px < (x2 - x1) * (py - y1) / ((y2 - y1) or 1e-18) + x1):
                inside = not inside
        if inside:
            return True
    return False


def extract_pcb_pours(root: list, nets: dict[int, str]) -> list[tuple[int, dict[str, Any]]]:
    """Return `(root_idx, pour_meta)` for every non-keepout copper pour `(zone ...)`."""
    pours: list[tuple[int, dict[str, Any]]] = []
    for idx, item in enumerate(root):
        if not isinstance(item, list) or not item or item[0] != "zone":
            continue
        if find_sub(item, "keepout") is not None:
            continue
        net_sub = find_sub(item, "net")
        net_id = 0
        if net_sub and len(net_sub) >= 2:
            try:
                net_id = int(net_sub[1])
            except (TypeError, ValueError):
                net_id = 0
        net_name_sub = find_sub(item, "net_name")
        net_name = str(net_name_sub[1]) if (net_name_sub and len(net_name_sub) >= 2) else nets.get(net_id, "")
        layer_sub = find_sub(item, "layer")
        layer = str(layer_sub[1]) if (layer_sub and len(layer_sub) >= 2) else ""
        if not layer:
            layers_sub = find_sub(item, "layers")
            if layers_sub and len(layers_sub) >= 2:
                layer = str(layers_sub[1])
        poly_sub = find_sub(item, "polygon")
        pts_sub = find_sub(poly_sub, "pts") if poly_sub is not None else None
        pts: list[list[float]] = []
        if pts_sub is not None:
            for ch in pts_sub[1:]:
                if isinstance(ch, list) and ch and ch[0] == "xy":
                    xy = parse_xy(ch)
                    if xy is not None:
                        pts.append([_rf(xy[0]), _rf(xy[1])])
        pours.append((idx, {"net_id": net_id, "net": net_name, "layer": layer, "points_mm": pts}))
    return pours

_HS_RETURN_CLASSES = frozenset({"HS_CLK", "SPI", "RF_50", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF"})
_DIFF_CLASSES = frozenset({"DIFF_PAIR", "USB_DIFF", "ETH_DIFF"})
_DIFF_SKEW_DEFAULT: dict[str, float] = {
    "USB_DIFF": 1.0,
    "ETH_DIFF": 1.5,
    "DIFF_PAIR": 0.5,
}
_HS_KEYWORDS = (
    "CLK", "SCK", "SCLK", "SPI", "QSPI", "USB", "D+", "D-", "DP", "DM",
    "MOSI", "MISO", "ETH", "LVDS", "CAN", "MIPI", "TX", "RX", "RF", "ANT",
)
_NON_DIFF_BASE_NO_SEP = frozenset({"E", "I", "VI", "CS", "BT", "PI", "O", "R", "S", "T"})
_NON_DIFF_BASE_TOKENS = frozenset({"LED", "BTN", "DIS", "KEY", "SW"})
_NON_DIFF_TOKEN_RE = re.compile(r"^(?:LED|BTN|DIS|KEY|SW)\d*$")
_EP_PAD_NAMES = frozenset({"EP", "EPAD", "THERMAL", "GND_EP", "PAD_EP", "0"})
_DIRS = (
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, 1.41421356),
    (1, -1, 1.41421356),
    (-1, 1, 1.41421356),
    (-1, -1, 1.41421356),
)
_DIRS_NORM = tuple((dx, dy, sm, dx / sm, dy / sm) for dx, dy, sm in _DIRS)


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


def _is_non_diff_base(base: str, explicit_sep: bool) -> bool:
    upper = base.upper()
    if not explicit_sep and (len(base) < 2 or upper in _NON_DIFF_BASE_NO_SEP):
        return True
    tokens = [tok for tok in upper.split("_") if tok]
    if any(_NON_DIFF_TOKEN_RE.match(tok) for tok in tokens):
        return True
    if not explicit_sep and any(upper.startswith(pfx) for pfx in _NON_DIFF_BASE_TOKENS):
        return True
    return False


def _extract_diff_pairs(
    net_names: list[str] | set[str],
    rules: RoutingRules,
) -> dict[str, dict[str, str]]:
    """Identify differential pairs dynamically using NetClasses (or fallback suffix heuristics)."""
    candidates: dict[str, dict[str, str]] = defaultdict(dict)
    has_sep: dict[str, bool] = {}
    for name in sorted(str(n) for n in net_names if str(n).strip()):
        m = re.match(r"^(.*?)(?:(_)(P|N)|([+-])|(P|N))$", name, re.IGNORECASE)
        if not m:
            continue
        base = m.group(1)
        if not base:
            continue
        explicit_sep = bool(m.group(2) or m.group(4))
        pol = (m.group(3) or m.group(4) or m.group(5)).upper()
        pol_norm = "P" if pol in ("P", "+") else "N"
        candidates[base][pol_norm] = name
        has_sep[base] = has_sep.get(base, False) or explicit_sep

    has_explicit_nc = bool(getattr(rules, "_assignments", None) or getattr(rules, "_patterns", None))
    pairs: dict[str, dict[str, str]] = {}
    for base, sides in candidates.items():
        if "P" not in sides or "N" not in sides:
            continue
        if has_explicit_nc:
            cls_p = {c.upper() for c in rules.net_classes(sides["P"])}
            cls_n = {c.upper() for c in rules.net_classes(sides["N"])}
            if not ((cls_p & _DIFF_CLASSES) or (cls_n & _DIFF_CLASSES)):
                continue
        elif _is_non_diff_base(base, has_sep.get(base, False)):
            continue
        pairs[base] = sides
    return pairs


def _pad_eff_half_extents(pad: dict[str, Any]) -> tuple[float, float]:
    """Axis-aligned half-extents (hw, hh) in board coordinates accounting for pad rotation."""
    sw = float(pad.get("size_w_mm", 0.5))
    sh = float(pad.get("size_h_mm", 0.5))
    rot = math.radians(float(pad.get("rot_deg", 0.0)))
    ca, sa = abs(math.cos(rot)), abs(math.sin(rot))
    bw = sw * ca + sh * sa
    bh = sw * sa + sh * ca
    return 0.5 * bw, 0.5 * bh


def _pad_outer_aabb(pad: dict[str, Any]) -> tuple[float, float, float, float]:
    px, py = float(pad["x_mm"]), float(pad["y_mm"])
    hw, hh = _pad_eff_half_extents(pad)
    return px - hw, py - hh, px + hw, py + hh


def _pad_edge_dist(p: dict[str, Any], q: dict[str, Any]) -> float:
    """Approximate minimum copper-to-copper outer bounding-box distance between two pads."""
    ax0, ay0, ax1, ay1 = _pad_outer_aabb(p)
    bx0, by0, bx1, by1 = _pad_outer_aabb(q)
    dx = max(0.0, bx0 - ax1, ax0 - bx1)
    dy = max(0.0, by0 - ay1, ay0 - by1)
    return math.hypot(dx, dy)


def _rect_point_dist(px: float, py: float, rx: float, ry: float, hw: float, hh: float) -> float:
    dx = max(0.0, abs(px - rx) - hw)
    dy = max(0.0, abs(py - ry) - hh)
    return math.hypot(dx, dy)


def _min_dist_to_poly_edges(pt: tuple[float, float], poly: list[tuple[float, float]]) -> float:
    m = len(poly)
    if m < 2:
        return float("inf")
    best = float("inf")
    for k in range(m):
        d = _dist_point_to_segment(pt, poly[k], poly[(k + 1) % m])
        if d < best:
            best = d
    return best


def _seg_to_poly_edges_dist(p1: tuple[float, float], p2: tuple[float, float], poly: list[tuple[float, float]]) -> float:
    m = len(poly)
    if m < 2:
        return float("inf")
    best = float("inf")
    for k in range(m):
        d = segment_to_segment_dist(p1, p2, poly[k], poly[(k + 1) % m])
        if d < best:
            best = d
            if best <= 1e-9:
                return 0.0
    return best


def _detect_pad_fanout_clearance(rules: RoutingRules) -> float | None:
    """Return DRU fine-pitch pad-fanout clearance floor if declared (A.Type == 'Pad' || B.Type == 'Pad')."""
    vals: list[float] = []
    for rule in (rules.dru_data or {}).get("rules") or ():
        cond = str(rule.get("condition") or "")
        if "pad" not in cond.lower():
            continue
        if re.search(r"[AB]\.Type\s*==\s*['\"]Pad['\"]", cond, re.IGNORECASE):
            clr_bounds = (rule.get("constraints") or {}).get("clearance") or {}
            v = clr_bounds.get("min") or clr_bounds.get("opt")
            if v is not None and v > 0.0:
                vals.append(float(v))
    return max(vals) if vals else None


def _resolve_diff_skew_limit(base: str, sides: dict[str, str], rules: RoutingRules) -> float:
    """Resolve differential pair skew limit (mm) from DRU rules or NetClass defaults."""
    dru_val = rules._dru_constraint_max("skew", sides["P"], None)
    if dru_val is None:
        dru_val = rules._dru_constraint_max("skew", sides["N"], None)
    # Check max bound as well since DRU skew constraints use `(constraint skew (max ...))`
    for rule in (rules.dru_data or {}).get("rules") or ():
        s_bounds = (rule.get("constraints") or {}).get("skew") or {}
        vmax = s_bounds.get("max") or s_bounds.get("min")
        if vmax is None:
            continue
        cond = rule.get("condition")
        cls_p = rules.net_classes(sides["P"])
        cls_n = rules.net_classes(sides["N"])
        from .common import _eval_dru_condition  # local import avoids circular issues
        if _eval_dru_condition(cond, net_a=sides["P"], classes_a=cls_p) or _eval_dru_condition(
            cond, net_a=sides["N"], classes_a=cls_n
        ):
            dru_val = float(vmax)
    if dru_val is not None and dru_val > 0.0:
        return float(dru_val)

    classes = {c.upper() for c in (rules.net_classes(sides["P"]) | rules.net_classes(sides["N"]))}
    for nc in ("ETH_DIFF", "USB_DIFF", "DIFF_PAIR"):
        if nc in classes:
            return _DIFF_SKEW_DEFAULT[nc]
    up = base.upper()
    if up.startswith("ETH") or "RGMII" in up or "MDI" in up:
        return _DIFF_SKEW_DEFAULT["ETH_DIFF"]
    if up.startswith("USB"):
        return _DIFF_SKEW_DEFAULT["USB_DIFF"]
    return _DIFF_SKEW_DEFAULT["DIFF_PAIR"]


def _resolve_diff_gap_mm(sides: dict[str, str], rules: RoutingRules) -> float:
    cands: list[float] = []
    for net in (sides["P"], sides["N"]):
        gap = rules._pro_class_field(net, "diff_pair_gap")
        if gap is not None and gap > 0.0:
            cands.append(float(gap))
        dru_g = rules._dru_constraint_max("diff_pair_gap", net, None)
        if dru_g is not None and dru_g > 0.0:
            cands.append(float(dru_g))
    return min(cands) if cands else 0.15


def detect_exposed_pad(fp: dict[str, Any]) -> dict[str, Any]:
    """Detect whether a footprint has an interior Exposed Pad (EP) or thermal pad array.

    When `has_ep` is True, fine-pitch fanout and escape routines MUST force outward-only
    routing so signal vias never punch through the central thermal pad.
    """
    pads = [p for p in (fp.get("pads") or ()) if not p.get("is_npth")]
    smd_pads = [p for p in pads if str(p.get("type", "")).lower() == "smd"]
    if len(smd_pads) < 3:
        ep_named = [p for p in smd_pads if str(p.get("num", "")).strip().upper() in _EP_PAD_NAMES]
        return {
            "ref": str(fp.get("ref") or ""),
            "has_ep": bool(ep_named),
            "has_belly_room": False,
            "belly_bbox": None,
            "min_pitch_mm": None,
            "ep_pads": ep_named,
            "periph_pads": [p for p in smd_pads if p not in ep_named],
            "interior_bbox": _compute_interior_bbox(ep_named) if ep_named else None,
        }

    xs = [float(p["x_mm"]) for p in smd_pads]
    ys = [float(p["y_mm"]) for p in smd_pads]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    cx, cy = 0.5 * (min_x + max_x), 0.5 * (min_y + max_y)
    half_w = max(0.5 * (max_x - min_x), 0.1)
    half_h = max(0.5 * (max_y - min_y), 0.1)

    areas = [float(p.get("size_w_mm", 0.4)) * float(p.get("size_h_mm", 0.4)) for p in smd_pads]
    sorted_areas = sorted(areas)
    median_area = sorted_areas[len(sorted_areas) // 2] if sorted_areas else 0.25

    # Estimate minimum center-to-center pitch along peripheral edges
    periph_cands: list[dict[str, Any]] = []
    interior_cands: list[dict[str, Any]] = []
    for p in smd_pads:
        px, py = float(p["x_mm"]), float(p["y_mm"])
        parea = float(p.get("size_w_mm", 0.4)) * float(p.get("size_h_mm", 0.4))
        pname = str(p.get("num", "")).strip().upper()
        on_outer_x = half_w > 0.5 and abs(abs(px - cx) - half_w) <= max(0.45, 0.22 * half_w)
        on_outer_y = half_h > 0.5 and abs(abs(py - cy) - half_h) <= max(0.45, 0.22 * half_h)
        is_interior = (
            pname in _EP_PAD_NAMES
            or parea >= max(2.8 * median_area, 1.2)
            or (half_w > 0.8 and half_h > 0.8 and (not on_outer_x) and (not on_outer_y))
        )
        if is_interior:
            interior_cands.append(p)
        else:
            periph_cands.append(p)

    # Calculate min pitch among peripheral pads
    min_pitch = float("inf")
    src_for_pitch = periph_cands if len(periph_cands) >= 2 else smd_pads
    for i in range(len(src_for_pitch)):
        ax, ay = float(src_for_pitch[i]["x_mm"]), float(src_for_pitch[i]["y_mm"])
        for j in range(i + 1, len(src_for_pitch)):
            bx, by = float(src_for_pitch[j]["x_mm"]), float(src_for_pitch[j]["y_mm"])
            d = math.hypot(bx - ax, by - ay)
            if 0.15 <= d < min_pitch:
                min_pitch = d
    pitch_val = _rf(min_pitch) if math.isfinite(min_pitch) else None

    ep_pads: list[dict[str, Any]] = []
    for p in interior_cands:
        parea = float(p.get("size_w_mm", 0.4)) * float(p.get("size_h_mm", 0.4))
        max_dim = max(float(p.get("size_w_mm", 0.4)), float(p.get("size_h_mm", 0.4)))
        pname = str(p.get("num", "")).strip().upper()
        if (
            pname in _EP_PAD_NAMES
            or parea >= max(2.8 * median_area, 1.2)
            or (pitch_val is not None and max_dim >= 2.0 * pitch_val)
            or len(interior_cands) >= 2
        ):
            ep_pads.append(p)

    has_ep = bool(ep_pads)
    interior_bbox: tuple[float, float, float, float] | None = None
    if has_ep:
        interior_bbox = _compute_interior_bbox(ep_pads)
        if len(periph_cands) >= 4:
            # Guard full interior region spanned by peripheral inner edges
            px0 = min(float(p["x_mm"]) + _pad_eff_half_extents(p)[0] for p in periph_cands if float(p["x_mm"]) < cx) if any(float(p["x_mm"]) < cx for p in periph_cands) else interior_bbox[0]
            px1 = max(float(p["x_mm"]) - _pad_eff_half_extents(p)[0] for p in periph_cands if float(p["x_mm"]) > cx) if any(float(p["x_mm"]) > cx for p in periph_cands) else interior_bbox[2]
            py0 = min(float(p["y_mm"]) + _pad_eff_half_extents(p)[1] for p in periph_cands if float(p["y_mm"]) < cy) if any(float(p["y_mm"]) < cy for p in periph_cands) else interior_bbox[1]
            py1 = max(float(p["y_mm"]) - _pad_eff_half_extents(p)[1] for p in periph_cands if float(p["y_mm"]) > cy) if any(float(p["y_mm"]) > cy for p in periph_cands) else interior_bbox[3]
            ix0, iy0, ix1, iy1 = interior_bbox
            if px0 < px1 and py0 < py1:
                interior_bbox = (min(ix0, px0), min(iy0, py0), max(ix1, px1), max(iy1, py1))

    has_belly_room = False
    belly_bbox: tuple[float, float, float, float] | None = None
    if (not has_ep) and len(interior_cands) == 0 and len(periph_cands) >= 6:
        # Check no through-hole pins obstruct the empty center belly region
        p_xs = [float(p["x_mm"]) for p in periph_cands]
        p_ys = [float(p["y_mm"]) for p in periph_cands]
        r_x0, r_x1 = min(p_xs), max(p_xs)
        r_y0, r_y1 = min(p_ys), max(p_ys)
        has_inner_pth = any(
            str(p.get("type", "")).lower() == "thru_hole"
            and (r_x0 + 0.5) <= float(p["x_mm"]) <= (r_x1 - 0.5)
            and (r_y0 + 0.5) <= float(p["y_mm"]) <= (r_y1 - 0.5)
            for p in pads
        )
        if not has_inner_pth:
            l_edges: list[float] = []
            r_edges: list[float] = []
            t_edges: list[float] = []
            b_edges: list[float] = []
            for p in periph_cands:
                px, py = float(p["x_mm"]), float(p["y_mm"])
                phw, phh = _pad_eff_half_extents(p)
                dx, dy = px - cx, py - cy
                if abs(dx) >= abs(dy):
                    if dx < 0:
                        l_edges.append(px + phw)
                    else:
                        r_edges.append(px - phw)
                else:
                    if dy < 0:
                        t_edges.append(py + phh)
                    else:
                        b_edges.append(py - phh)
            bx0 = max(l_edges) if l_edges else min(float(p["x_mm"]) + _pad_eff_half_extents(p)[0] for p in periph_cands)
            bx1 = min(r_edges) if r_edges else max(float(p["x_mm"]) - _pad_eff_half_extents(p)[0] for p in periph_cands)
            by0 = max(t_edges) if t_edges else min(float(p["y_mm"]) - _pad_eff_half_extents(p)[1] for p in periph_cands)
            by1 = min(b_edges) if b_edges else max(float(p["y_mm"]) + _pad_eff_half_extents(p)[1] for p in periph_cands)
            if bx1 - bx0 >= 2.0 and by1 - by0 >= 2.0:
                has_belly_room = True
                belly_bbox = (_rf(bx0), _rf(by0), _rf(bx1), _rf(by1))

    return {
        "ref": str(fp.get("ref") or ""),
        "has_ep": has_ep,
        "has_belly_room": has_belly_room,
        "belly_bbox": belly_bbox,
        "min_pitch_mm": pitch_val,
        "ep_pads": ep_pads,
        "periph_pads": [p for p in smd_pads if p not in ep_pads],
        "interior_bbox": interior_bbox,
        "center_xy": (cx, cy),
    }


def _compute_interior_bbox(pads: list[dict[str, Any]]) -> tuple[float, float, float, float] | None:
    if not pads:
        return None
    aabbs = [_pad_outer_aabb(p) for p in pads]
    return (
        min(b[0] for b in aabbs),
        min(b[1] for b in aabbs),
        max(b[2] for b in aabbs),
        max(b[3] for b in aabbs),
    )


def deduplicate_close_pads(
    pads: list[dict[str, Any]],
    *,
    threshold_mm: float = 0.15,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Merge overlapping or closely spaced (< threshold_mm) same-component, same-net pads.

    Returns `(primary_pads, clusters)` where `clusters` records each merged group and
    recommended collinear bridge segments for non-overlapping adjacent pads.
    """
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    passthrough: list[dict[str, Any]] = []
    for p in pads:
        if p.get("is_npth") or not p.get("net"):
            passthrough.append(p)
            continue
        by_key[(str(p.get("ref") or ""), str(p["net"]))].append(p)

    primary_pads: list[dict[str, Any]] = list(passthrough)
    clusters: list[dict[str, Any]] = []

    for (ref, net), grp in sorted(by_key.items()):
        n = len(grp)
        if n == 1:
            primary_pads.append(grp[0])
            continue

        uf = _UnionFind(n)
        for i in range(n):
            li = set(grp[i].get("layers") or ())
            for j in range(i + 1, n):
                lj = set(grp[j].get("layers") or ())
                if li and lj and not (li & lj) and "*.Cu" not in li and "*.Cu" not in lj:
                    continue
                if _pad_edge_dist(grp[i], grp[j]) < threshold_mm - 1e-6:
                    uf.union(i, j)

        comp_map: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for idx, p in enumerate(grp):
            comp_map[uf.find(idx)].append(p)

        for members in comp_map.values():
            if len(members) == 1:
                primary_pads.append(members[0])
                continue

            cx = sum(float(m["x_mm"]) for m in members) / len(members)
            cy = sum(float(m["y_mm"]) for m in members) / len(members)
            primary = min(
                members,
                key=lambda m: (
                    math.hypot(float(m["x_mm"]) - cx, float(m["y_mm"]) - cy),
                    str(m.get("num") or ""),
                ),
            )
            primary_pads.append(primary)

            # Determine copper layer for internal bridge segments
            layer_sets = [set(m.get("layers") or ()) for m in members]
            bridge_layer = "F.Cu"
            for cand_l in ("F.Cu", "B.Cu"):
                if all(cand_l in ls or "*.Cu" in ls or not ls for ls in layer_sets):
                    bridge_layer = cand_l
                    break

            xs_round = sorted({round(float(m["x_mm"]), 2) for m in members})
            ys_round = sorted({round(float(m["y_mm"]), 2) for m in members})
            bridge_polylines: list[list[tuple[float, float]]] = []
            if len(members) >= 4 and len(xs_round) >= 2 and len(ys_round) >= 2:
                # 2D thermal pad array: horizontal bars + central vertical spine (no 2-way 90° corners)
                for yr in ys_round:
                    row_pts = sorted(
                        [(float(m["x_mm"]), float(m["y_mm"])) for m in members if round(float(m["y_mm"]), 2) == yr]
                    )
                    if len(row_pts) >= 2:
                        bridge_polylines.append([row_pts[0], row_pts[-1]])
                mx = xs_round[len(xs_round) // 2]
                col_pts = sorted(
                    [(float(m["x_mm"]), float(m["y_mm"])) for m in members if round(float(m["x_mm"]), 2) == mx],
                    key=lambda pt: pt[1],
                )
                if len(col_pts) >= 2:
                    bridge_polylines.append([col_pts[0], col_pts[-1]])
                else:
                    bridge_polylines.append([(mx, ys_round[0]), (mx, ys_round[-1])])
            else:
                # Check if any pads do not physically overlap (`edge_dist > 0.005`) and bridge cleanly
                ordered = sorted(members, key=lambda m: (float(m["x_mm"]), float(m["y_mm"])))
                for a, b in zip(ordered, ordered[1:]):
                    if _pad_edge_dist(a, b) > 0.005:
                        bridge_polylines.append(
                            [(float(a["x_mm"]), float(a["y_mm"])), (float(b["x_mm"]), float(b["y_mm"]))]
                        )

            clusters.append(
                {
                    "ref": ref,
                    "net": net,
                    "primary": primary,
                    "members": members,
                    "bridge_layer": bridge_layer,
                    "bridge_polylines": bridge_polylines,
                }
            )

    return primary_pads, clusters


class BoardRouter:
    """Data-driven 3-tuple `(layer, ix, iy)` A* router with 2x2mm spatial hashing."""

    def __init__(
        self,
        pcb_root: list,
        rules: RoutingRules,
        contract: dict[str, Any] | None = None,
        *,
        grid_mm: float | None = None,
        lock_mode: str = "none",
        forbid_diff_vias: bool = False,
        skip_plane_trunks: bool = True,
        max_expansions: int | None = None,
        allowed_layers: list[str] | None = None,
        allow_vias: bool | None = None,
    ) -> None:
        self.pcb_root = pcb_root
        self.rules = rules
        self.contract = contract or {}
        self.lock_mode = lock_mode if lock_mode in ("none", "critical", "all") else "none"
        self.forbid_diff_vias = bool(forbid_diff_vias)
        self.skip_plane_trunks = bool(skip_plane_trunks)
        self.max_expansions_override = max_expansions

        self.ctx = extract_routing_context(pcb_root)
        self.id_to_name: dict[int, str] = dict(self.ctx["nets"]["id_to_name"])
        self.name_to_id: dict[str, int] = dict(self.ctx["nets"]["name_to_id"])

        # Layer configuration with DIY / single-sided hard enforcement
        board_layers = list(self.ctx["copper_layers"] or ["F.Cu", "B.Cu"])
        self.is_single_sided = bool(rules.is_single_sided_bcu() or len(board_layers) == 1)
        if self.is_single_sided:
            self.layers = ["B.Cu"]
            self.allow_vias = False
        else:
            req_layers = [ly for ly in (allowed_layers or board_layers) if ly in board_layers]
            self.layers = req_layers if req_layers else board_layers
            self.allow_vias = (len(self.layers) > 1) if allow_vias is None else (bool(allow_vias) and len(self.layers) > 1)

        self.board_thickness_mm = float(self.ctx.get("board_thickness_mm") or 1.6)
        self.layer_index = {ly: idx for idx, ly in enumerate(self.layers)}

        # Grid step: 0.25 mm for DIY / coarse clearance, 0.20 mm for standard SMD
        if grid_mm is not None and grid_mm > 0.0:
            self.grid_mm = float(grid_mm)
        elif self.is_single_sided or rules.clearance_mm("DEFAULT") >= 0.50:
            self.grid_mm = 0.25
        else:
            self.grid_mm = 0.20

        # Dynamic board outline
        outline = dict(self.ctx.get("board_outline") or {})
        board_cfg = self.contract.get("board") if isinstance(self.contract.get("board"), dict) else {}
        if not outline.get("has_outline"):
            ox, oy = (board_cfg.get("origin_mm") or [0.0, 0.0])[:2]
            w_mm = float(board_cfg.get("width_mm") or 100.0)
            h_mm = float(board_cfg.get("height_mm") or 80.0)
            outline = {
                "has_outline": True,
                "origin_mm": [float(ox), float(oy)],
                "width_mm": w_mm,
                "height_mm": h_mm,
                "outline": "rect",
                "outline_points_mm": [],
            }
        self.origin_x = float((outline.get("origin_mm") or [0.0, 0.0])[0])
        self.origin_y = float((outline.get("origin_mm") or [0.0, 0.0])[1])
        self.board_w = float(outline.get("width_mm") or 100.0)
        self.board_h = float(outline.get("height_mm") or 80.0)
        self.max_x = self.origin_x + self.board_w
        self.max_y = self.origin_y + self.board_h
        self.nx = max(4, int(round(self.board_w / self.grid_mm)) + 1)
        self.ny = max(4, int(round(self.board_h / self.grid_mm)) + 1)

        raw_poly = outline.get("outline_points_mm") or []
        self.outline_polys: list[list[tuple[float, float]]] = []
        self.is_rect_outline = True
        if str(outline.get("outline") or "rect") == "poly" and len(raw_poly) >= 3:
            poly_pts = [(float(p[0]), float(p[1])) for p in raw_poly]
            self.outline_polys = [poly_pts]
            self.is_rect_outline = False
            if len(poly_pts) == 4:
                corners = {
                    (round(self.origin_x, 3), round(self.origin_y, 3)),
                    (round(self.max_x, 3), round(self.origin_y, 3)),
                    (round(self.max_x, 3), round(self.max_y, 3)),
                    (round(self.origin_x, 3), round(self.max_y, 3)),
                }
                if {(round(px, 3), round(py, 3)) for px, py in poly_pts} == corners:
                    edges_ok = all(
                        abs(poly_pts[i][0] - poly_pts[(i + 1) % 4][0]) < 1e-3
                        or abs(poly_pts[i][1] - poly_pts[(i + 1) % 4][1]) < 1e-3
                        for i in range(4)
                    )
                    if edges_ok:
                        self.is_rect_outline = True

        self._clr_cache: dict[tuple[str, str], float] = {}

        dru_edge = (rules.dru_data or {}).get("edge_clearance_mm")
        self.edge_clearance_mm = max(float(dru_edge) if dru_edge is not None else 0.35, 0.30)

        # Keepout zones (precompute AABB and polygon tuples for fast O(1) rejection)
        self.keepout_zones: list[dict[str, Any]] = list(self.ctx.get("keepout_zones") or [])
        self._compiled_keepouts: list[tuple[list[tuple[float, float]], tuple[float, float, float, float], set[str], bool, bool]] = []
        for zone in self.keepout_zones:
            poly = [(float(p[0]), float(p[1])) for p in (zone.get("points") or zone.get("points_mm") or [])]
            if len(poly) < 3:
                continue
            xs_k = [pt[0] for pt in poly]
            ys_k = [pt[1] for pt in poly]
            zlayers = {str(ly) for ly in (zone.get("layers") or [])}
            self._compiled_keepouts.append((
                poly,
                (min(xs_k), min(ys_k), max(xs_k), max(ys_k)),
                zlayers,
                bool(zone.get("disallow_tracks", True)),
                bool(zone.get("disallow_vias", True)),
            ))

        # Copper pours (for inner-layer plane detection)
        self.pours_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.plane_layers: set[str] = set()
        for _, pour_meta in extract_pcb_pours(pcb_root, self.id_to_name):
            p_net = str(pour_meta.get("net") or "").strip()
            p_layer = str(pour_meta.get("layer") or "").strip()
            if p_net and p_layer in self.layers:
                self.pours_by_net[p_net].append(pour_meta)
                if p_layer not in ("F.Cu", "B.Cu"):
                    self.plane_layers.add(p_layer)

        self.signal_layers = [ly for ly in self.layers if ly not in self.plane_layers]
        if not self.signal_layers:
            self.signal_layers = list(self.layers)

        # Via spec & pad-fanout rule detection
        self.via_size, self.via_drill = rules.via_spec("")
        self.via_radius = 0.5 * self.via_size
        self.pad_fanout_clr = _detect_pad_fanout_clearance(rules)
        self.base_clearance = float(rules.clearance_mm("DEFAULT"))

        # Separate NPTH and electrical pads
        self.pads: list[dict[str, Any]] = []
        self.npth: list[tuple[float, float, float]] = []
        self.fp_info: dict[str, dict[str, Any]] = {}
        for pad in self.ctx["pads"]:
            if pad.get("is_npth"):
                r_hole = 0.5 * max(
                    float(pad.get("drill_mm", 0.0)),
                    float(pad.get("size_w_mm", 0.0)),
                    float(pad.get("size_h_mm", 0.0)),
                )
                self.npth.append((float(pad["x_mm"]), float(pad["y_mm"]), r_hole))
                continue
            p_copy = dict(pad)
            p_copy["layers"] = self._resolve_pad_layers(p_copy)
            hw, hh = _pad_eff_half_extents(p_copy)
            p_copy["hw"] = hw
            p_copy["hh"] = hh
            p_copy["x"] = float(p_copy["x_mm"])
            p_copy["y"] = float(p_copy["y_mm"])
            p_copy["pnum"] = str(p_copy.get("num") or "")
            p_copy["ptype"] = str(p_copy.get("type") or "smd").lower()
            self.pads.append(p_copy)

        # Detect EP and fine-pitch info per footprint
        self.fp_ep_info: dict[str, dict[str, Any]] = {}
        self.fine_pitch_refs: set[str] = set()
        self.ep_pad_ids: set[int] = set()
        pads_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in self.pads:
            pads_by_ref[str(p.get("ref") or "")].append(p)

        for fp in self.ctx["footprints"]:
            ref = str(fp.get("ref") or "")
            fp_copy = dict(fp)
            fp_copy["pads"] = pads_by_ref.get(ref, [])
            ep_res = detect_exposed_pad(fp_copy)
            self.fp_ep_info[ref] = ep_res
            self.fp_info[ref] = {
                "x_mm": float(fp["x_mm"]),
                "y_mm": float(fp["y_mm"]),
                "rot_deg": float(fp.get("rot_deg", 0.0)),
                "has_ep": ep_res["has_ep"],
                "has_belly_room": ep_res.get("has_belly_room", False),
                "belly_bbox": ep_res.get("belly_bbox"),
                "min_pitch_mm": ep_res["min_pitch_mm"],
                "interior_bbox": ep_res["interior_bbox"],
            }
            for ep in ep_res["ep_pads"]:
                self.ep_pad_ids.add(id(ep))
            if ep_res["min_pitch_mm"] is not None and ep_res["min_pitch_mm"] <= 0.65:
                self.fine_pitch_refs.add(ref)

        # Net classifications, diff pairs & high-speed sets
        all_net_names = set(self.name_to_id.keys()) | {p["net"] for p in self.pads if p.get("net")}
        all_net_names.discard("")
        self.all_nets = sorted(all_net_names)

        self.diff_pairs = _extract_diff_pairs(self.all_nets, rules)
        self.pair_partner: dict[str, str] = {}
        self.diff_net_to_pair: dict[str, str] = {}
        self.diff_skew_limits: dict[str, float] = {}
        self.diff_pair_gaps: dict[str, float] = {}
        for base, sides in self.diff_pairs.items():
            pn, nn = sides["P"], sides["N"]
            self.pair_partner[pn] = nn
            self.pair_partner[nn] = pn
            self.diff_net_to_pair[pn] = base
            self.diff_net_to_pair[nn] = base
            self.diff_skew_limits[base] = _resolve_diff_skew_limit(base, sides, rules)
            self.diff_pair_gaps[base] = _resolve_diff_gap_mm(sides, rules)

        self.hs_nets: set[str] = set()
        has_explicit_nc = bool(getattr(rules, "_assignments", None) or getattr(rules, "_patterns", None))
        for n in self.all_nets:
            if is_gnd_name(n):
                continue
            ncs = {c.upper() for c in rules.net_classes(n)}
            if ncs & _HS_RETURN_CLASSES:
                self.hs_nets.add(n)
            elif not has_explicit_nc and any(kw in n.upper() for kw in _HS_KEYWORDS):
                self.hs_nets.add(n)

        self.gnd_net_names: set[str] = {n for n in self.all_nets if is_gnd_name(n)}
        self.primary_gnd_net: str = "GND" if "GND" in self.gnd_net_names else (
            sorted(self.gnd_net_names)[0] if self.gnd_net_names else "GND"
        )

        # Active net_pads (populated after close-pad deduplication or direct init)
        self.net_pads: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in self.pads:
            if p.get("net"):
                self.net_pads[p["net"]].append(p)

        # Spatial hashes (2mm x 2mm buckets)
        self.pad_grid: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
        for p in self.pads:
            self._index_pad(p)

        self.segs: dict[str, list[tuple]] = {ly: [] for ly in self.layers}
        self.seg_grid: dict[str, dict[tuple[int, int], list[tuple]]] = {ly: defaultdict(list) for ly in self.layers}
        self.vias: list[tuple[str, float, float, float]] = []  # (net, x, y, radius)
        self.via_grid: dict[tuple[int, int], list[tuple[str, float, float, float]]] = defaultdict(list)
        self.node_vecs: dict[tuple[str, str, int, int], list[tuple[float, float]]] = defaultdict(list)

        # Track newly generated objects (preloaded existing copper is NOT re-emitted)
        self.new_segments: list[dict[str, Any]] = []
        self.new_vias: list[dict[str, Any]] = []
        self.routes_out: list[dict[str, Any]] = []
        self.stitch_vias: list[tuple[float, float]] = []
        self.pending_stitch: list[tuple[float, float]] = []
        self.pad_escape_map: dict[int, tuple[float, float]] = {}
        self.close_pad_clusters: list[dict[str, Any]] = []
        self.plane_nets_via_only: set[str] = set()
        self.fanout_vias: list[dict[str, Any]] = []
        self.belly_vias: list[dict[str, Any]] = []
        self.adjacent_shared_bridges: int = 0
        self.failed_connections: list[dict[str, Any]] = []

        self._preload_existing_copper()

    def _resolve_pad_layers(self, pad: dict[str, Any]) -> list[str]:
        raw = [str(ly) for ly in (pad.get("layers") or ())]
        if not raw:
            if str(pad.get("type", "")).lower() == "thru_hole":
                return list(self.layers)
            return [self.layers[0]]
        if "*.Cu" in raw:
            return list(self.layers)
        out = [ly for ly in raw if ly in self.layers]
        return out if out else ([self.layers[0]] if str(pad.get("type", "")).lower() == "thru_hole" else [])

    def _index_pad(self, p: dict[str, Any]) -> None:
        x0 = int((p["x"] - p["hw"] - 1.5) // 2)
        x1 = int((p["x"] + p["hw"] + 1.5) // 2)
        y0 = int((p["y"] - p["hh"] - 1.5) // 2)
        y1 = int((p["y"] + p["hh"] + 1.5) // 2)
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                self.pad_grid[(gx, gy)].append(p)

    def _index_seg(self, layer: str, seg: tuple) -> None:
        _, x1, y1, x2, y2, hw = seg
        pad_box = hw + 1.0
        gx0 = int((min(x1, x2) - pad_box) // 2)
        gx1 = int((max(x1, x2) + pad_box) // 2)
        gy0 = int((min(y1, y2) - pad_box) // 2)
        gy1 = int((max(y1, y2) + pad_box) // 2)
        g = self.seg_grid[layer]
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                g[(gx, gy)].append(seg)

    def _remove_seg_from_grid(self, layer: str, seg: tuple) -> None:
        _, x1, y1, x2, y2, hw = seg
        pad_box = hw + 1.0
        gx0 = int((min(x1, x2) - pad_box) // 2)
        gx1 = int((max(x1, x2) + pad_box) // 2)
        gy0 = int((min(y1, y2) - pad_box) // 2)
        gy1 = int((max(y1, y2) + pad_box) // 2)
        g = self.seg_grid[layer]
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                bucket = g.get((gx, gy))
                if bucket:
                    g[(gx, gy)] = [s for s in bucket if s is not seg]

    def _index_via(self, net: str, vx: float, vy: float, vrad: float) -> None:
        entry = (net, vx, vy, vrad)
        self.vias.append(entry)
        gx0 = int((vx - vrad - 1.0) // 2)
        gx1 = int((vx + vrad + 1.0) // 2)
        gy0 = int((vy - vrad - 1.0) // 2)
        gy1 = int((vy + vrad + 1.0) // 2)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                self.via_grid[(gx, gy)].append(entry)

    def _preload_existing_copper(self) -> None:
        for seg in self.ctx["segments"]:
            ly = str(seg.get("layer") or "")
            if ly not in self.segs:
                continue
            net = str(seg.get("net") or "")
            x1, y1 = float(seg["start"][0]), float(seg["start"][1])
            x2, y2 = float(seg["end"][0]), float(seg["end"][1])
            hw = 0.5 * float(seg.get("width_mm") or 0.2)
            rec = (net, x1, y1, x2, y2, hw)
            self.segs[ly].append(rec)
            self._index_seg(ly, rec)
            L = math.hypot(x2 - x1, y2 - y1)
            if L > 1e-6 and net:
                ux, uy = (x2 - x1) / L, (y2 - y1) / L
                self.node_vecs[(net, ly, round(x1 * 100), round(y1 * 100))].append((ux, uy))
                self.node_vecs[(net, ly, round(x2 * 100), round(y2 * 100))].append((-ux, -uy))

        for v in self.ctx["vias"]:
            net = str(v.get("net") or "")
            vx, vy = float(v["at"][0]), float(v["at"][1])
            vsz = float(v.get("size_mm") or self.via_size)
            self._index_via(net, vx, vy, 0.5 * vsz)

    def snap_x(self, x: float) -> int:
        return int(round((x - self.origin_x) / self.grid_mm))

    def snap_y(self, y: float) -> int:
        return int(round((y - self.origin_y) / self.grid_mm))

    def pt_mm(self, ix: int, iy: int) -> tuple[float, float]:
        return round(self.origin_x + ix * self.grid_mm, 4), round(self.origin_y + iy * self.grid_mm, 4)

    def net_track_width(self, net: str) -> float:
        base_w = float(self.rules.track_width_mm(net, default=0.8 if self.is_single_sided else 0.2))
        if net in self.diff_net_to_pair:
            dw = self.rules._pro_class_field(net, "diff_pair_width")
            if dw is not None and dw > 0.0:
                return max(base_w, float(dw))
        return base_w

    def req_clearance(self, net_a: str, net_b: str) -> float:
        key = (net_a, net_b)
        cached = self._clr_cache.get(key)
        if cached is not None:
            return cached
        base_b = net_b if net_b else None
        if base_b and self.pair_partner.get(net_a) == base_b:
            pair_base = self.diff_net_to_pair.get(net_a, "")
            gap = self.diff_pair_gaps.get(pair_base, 0.15)
            val = max(gap - 0.002, 0.12)
        else:
            val = float(self.rules.clearance_mm(net_a, base_b, default=self.base_clearance))
        self._clr_cache[key] = val
        return val

    def _pad_clearance(self, net: str, pad: dict[str, Any], *, stub_mode: bool = False) -> float:
        clr = self.req_clearance(net, str(pad.get("net") or ""))
        if self.pad_fanout_clr is not None:
            floor = self.pad_fanout_clr if stub_mode else max(self.pad_fanout_clr, 0.16)
            return min(clr, floor + 0.01)
        return clr

    def _in_board_margin(self, x: float, y: float, r_check: float) -> bool:
        margin = self.edge_clearance_mm + r_check
        if x < self.origin_x + margin or x > self.max_x - margin:
            return False
        if y < self.origin_y + margin or y > self.max_y - margin:
            return False
        if self.outline_polys and not self.is_rect_outline:
            if not point_in_outlines((x, y), self.outline_polys):
                return False
            for poly in self.outline_polys:
                if _min_dist_to_poly_edges((x, y), poly) < margin - 1e-6:
                    return False
        return True

    def _seg_in_board_margin(self, x1: float, y1: float, x2: float, y2: float, r_check: float) -> bool:
        if not (self._in_board_margin(x1, y1, r_check) and self._in_board_margin(x2, y2, r_check)):
            return False
        if self.outline_polys and not self.is_rect_outline:
            margin = self.edge_clearance_mm + r_check
            mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
            if not point_in_outlines((mx, my), self.outline_polys):
                return False
            for poly in self.outline_polys:
                if _seg_to_poly_edges_dist((x1, y1), (x2, y2), poly) < margin - 1e-6:
                    return False
        return True

    def in_keepout_point(self, x: float, y: float, layer: str, r_check: float, *, is_via: bool = False) -> bool:
        if not self._in_board_margin(x, y, r_check):
            return True
        if not self._compiled_keepouts:
            return False
        chk_layers = self.layers if is_via else [layer]
        margin = r_check + 0.02
        for poly, (bx0, by0, bx1, by1), zlayers, dis_t, dis_v in self._compiled_keepouts:
            if is_via and not dis_v:
                continue
            if (not is_via) and not dis_t:
                continue
            if x < bx0 - margin or x > bx1 + margin or y < by0 - margin or y > by1 + margin:
                continue
            if zlayers and "*.Cu" not in zlayers and not any(cl in zlayers for cl in chk_layers):
                continue
            if point_in_outlines((x, y), [poly]) or _min_dist_to_poly_edges((x, y), poly) < margin:
                return True
        return False

    def in_keepout_seg(self, x1: float, y1: float, x2: float, y2: float, layer: str, hw: float) -> bool:
        if not self._seg_in_board_margin(x1, y1, x2, y2, hw):
            return True
        if not self._compiled_keepouts:
            return False
        margin = hw + 0.02
        sx0, sx1 = min(x1, x2) - margin, max(x1, x2) + margin
        sy0, sy1 = min(y1, y2) - margin, max(y1, y2) + margin
        for poly, (bx0, by0, bx1, by1), zlayers, dis_t, _ in self._compiled_keepouts:
            if not dis_t:
                continue
            if sx1 < bx0 or sx0 > bx1 or sy1 < by0 or sy0 > by1:
                continue
            if zlayers and "*.Cu" not in zlayers and layer not in zlayers:
                continue
            if (
                point_in_outlines((x1, y1), [poly])
                or point_in_outlines((x2, y2), [poly])
                or _seg_to_poly_edges_dist((x1, y1), (x2, y2), poly) < margin
            ):
                return True
        return False

    def _near_pads(self, x1: float, y1: float, x2: float, y2: float) -> list[dict[str, Any]]:
        seen: set[int] = set()
        out: list[dict[str, Any]] = []
        gx0 = int((min(x1, x2) - 1.5) // 2)
        gx1 = int((max(x1, x2) + 1.5) // 2)
        gy0 = int((min(y1, y2) - 1.5) // 2)
        gy1 = int((max(y1, y2) + 1.5) // 2)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for p in self.pad_grid.get((gx, gy), ()):
                    pid = id(p)
                    if pid not in seen:
                        seen.add(pid)
                        out.append(p)
        return out

    def _near_segs(self, layer: str, x1: float, y1: float, x2: float, y2: float) -> list[tuple]:
        seen: set[int] = set()
        out: list[tuple] = []
        g = self.seg_grid.get(layer)
        if not g:
            return out
        gx0 = int((min(x1, x2) - 1.5) // 2)
        gx1 = int((max(x1, x2) + 1.5) // 2)
        gy0 = int((min(y1, y2) - 1.5) // 2)
        gy1 = int((max(y1, y2) + 1.5) // 2)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for s in g.get((gx, gy), ()):
                    sid = id(s)
                    if sid not in seen:
                        seen.add(sid)
                        out.append(s)
        return out

    def _near_vias(self, x1: float, y1: float, x2: float, y2: float) -> list[tuple[str, float, float, float]]:
        seen: set[int] = set()
        out: list[tuple[str, float, float, float]] = []
        gx0 = int((min(x1, x2) - 1.5) // 2)
        gx1 = int((max(x1, x2) + 1.5) // 2)
        gy0 = int((min(y1, y2) - 1.5) // 2)
        gy1 = int((max(y1, y2) + 1.5) // 2)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                for v in self.via_grid.get((gx, gy), ()):
                    vid = id(v)
                    if vid not in seen:
                        seen.add(vid)
                        out.append(v)
        return out

    def _via_hits_ep_interior(
        self,
        x: float,
        y: float,
        r_via: float,
        *,
        allow_ep_ref: str | None = None,
        net: str | None = None,
    ) -> bool:
        for ref, info in self.fp_ep_info.items():
            if not info.get("has_ep") or ref == allow_ep_ref:
                continue
            if net and any(str(ep.get("net") or "") == net for ep in (info.get("ep_pads") or ())):
                continue
            ib = info.get("interior_bbox")
            if ib is None:
                continue
            ix0, iy0, ix1, iy1 = ib
            margin = r_via + 0.15
            if (ix0 - margin) <= x <= (ix1 + margin) and (iy0 - margin) <= y <= (iy1 + margin):
                return True
        return False

    def point_ok(
        self,
        net: str,
        layer: str,
        x: float,
        y: float,
        hw: float,
        *,
        is_via: bool = False,
        allow_ep_pad: dict[str, Any] | None = None,
        stub_mode: bool = False,
    ) -> bool:
        r_check = self.via_radius if is_via else hw
        if self.in_keepout_point(x, y, layer, r_check, is_via=is_via):
            return False
        if is_via and self._via_hits_ep_interior(
            x, y, r_check, allow_ep_ref=str(allow_ep_pad["ref"]) if allow_ep_pad else None, net=net
        ):
            return False
        for hx, hy, hr in self.npth:
            if math.hypot(x - hx, y - hy) < hr + r_check + max(0.30, self.base_clearance):
                return False

        for p in self._near_pads(x, y, x, y):
            if allow_ep_pad is not None and p is allow_ep_pad:
                continue
            if is_via and p["ptype"] == "smd" and p["net"] == net:
                # Same-net thermal via inside an EP pad is legal; regular SMD pads forbid via-in-pad.
                if id(p) in self.ep_pad_ids:
                    continue
                if _segment_to_pad_edge_dist((x, y), (x, y), p) < r_check + 0.05:
                    return False
                continue
            if p["net"] == net:
                continue
            if not is_via and layer not in p["layers"]:
                continue
            d = _segment_to_pad_edge_dist((x, y), (x, y), p)
            clr = self._pad_clearance(net, p, stub_mode=stub_mode)
            if is_via:
                clr = max(clr, self.pad_fanout_clr or self.base_clearance)
                drill_min = 0.5 * self.via_drill + 0.26
                if d < drill_min:
                    return False
                if p["ptype"] == "thru_hole":
                    p_drill = float(p.get("drill_mm") or 0.0)
                    if p_drill > 0.0 and math.hypot(x - p["x"], y - p["y"]) < 0.5 * self.via_drill + 0.5 * p_drill + 0.26:
                        return False
            if d < r_check + clr:
                return False

        for vn, vx, vy, vrad in self._near_vias(x, y, x, y):
            d_via = math.hypot(x - vx, y - vy)
            if vn == net:
                if is_via and 1e-4 < d_via < vrad + r_check + 0.15:
                    return False
                continue
            if d_via < vrad + r_check + self.req_clearance(net, vn):
                return False

        chk_layers = self.layers if is_via else [layer]
        for cl in chk_layers:
            for sn, sx1, sy1, sx2, sy2, shw in self._near_segs(cl, x, y, x, y):
                if sn == net:
                    continue
                if point_to_segment_dist((x, y), (sx1, sy1), (sx2, sy2)) < shw + r_check + self.req_clearance(net, sn):
                    return False
        return True

    def seg_ok(
        self,
        net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        hw: float,
        *,
        stub_mode: bool = False,
        ignore_pad_ids: set[int] | None = None,
    ) -> bool:
        if self.in_keepout_seg(x1, y1, x2, y2, layer, hw):
            return False
        for hx, hy, hr in self.npth:
            if point_to_segment_dist((hx, hy), (x1, y1), (x2, y2)) < hr + hw + max(0.30, self.base_clearance):
                return False

        cx_m, cy_m = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        half_dx, half_dy = 0.5 * abs(x2 - x1), 0.5 * abs(y2 - y1)
        pad_reach = hw + max(0.75, self.base_clearance + 0.15)
        for p in self._near_pads(x1, y1, x2, y2):
            if ignore_pad_ids and id(p) in ignore_pad_ids:
                continue
            if p["net"] == net or layer not in p["layers"]:
                continue
            if abs(p["x"] - cx_m) > half_dx + p["hw"] + pad_reach:
                continue
            if abs(p["y"] - cy_m) > half_dy + p["hh"] + pad_reach:
                continue
            d = _segment_to_pad_edge_dist((x1, y1), (x2, y2), p)
            clr = self._pad_clearance(net, p, stub_mode=stub_mode)
            if d < hw + clr:
                return False

        for vn, vx, vy, vrad in self._near_vias(x1, y1, x2, y2):
            if vn == net:
                continue
            if abs(vx - cx_m) > half_dx + vrad + 1.2 or abs(vy - cy_m) > half_dy + vrad + 1.2:
                continue
            clr_v = self.req_clearance(net, vn)
            if stub_mode and layer in self.plane_layers:
                clr_v = min(clr_v, 0.20)
            if point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) < vrad + hw + clr_v:
                return False

        seg_min_x, seg_max_x = min(x1, x2), max(x1, x2)
        seg_min_y, seg_max_y = min(y1, y2), max(y1, y2)
        for sn, sx1, sy1, sx2, sy2, shw in self._near_segs(layer, x1, y1, x2, y2):
            if sn == net:
                continue
            clr = self.req_clearance(net, sn)
            reach = hw + shw + clr + 0.05
            if seg_max_x + reach < min(sx1, sx2) or seg_min_x - reach > max(sx1, sx2):
                continue
            if seg_max_y + reach < min(sy1, sy2) or seg_min_y - reach > max(sy1, sy2):
                continue
            if segment_to_segment_dist((x1, y1), (x2, y2), (sx1, sy1), (sx2, sy2)) < shw + hw + clr:
                return False
        return True

    def angle_ok(self, net: str, layer: str, x: float, y: float, vx: float, vy: float, min_deg: float = 94.0) -> bool:
        nv = math.hypot(vx, vy)
        if nv < 1e-6:
            return True
        k = (net, layer, round(x * 100), round(y * 100))
        for ex, ey in self.node_vecs.get(k, ()):
            ne = math.hypot(ex, ey)
            if ne < 1e-6:
                continue
            cos_a = max(-1.0, min(1.0, (vx * ex + vy * ey) / (nv * ne)))
            if math.degrees(math.acos(cos_a)) < min_deg:
                return False
        return True

    def _should_lock(self, net: str, role: str) -> bool:
        if self.lock_mode == "all":
            return True
        if self.lock_mode == "critical":
            if role in ("fanout", "plane_via", "stitch", "diff", "hs"):
                return True
            if net in self.hs_nets or net in self.diff_net_to_pair:
                return True
        return False

    def commit_polyline(
        self,
        net: str,
        layer: str,
        pts: list[tuple[float, float]],
        width: float,
        *,
        vias: list[tuple[float, float]] | None = None,
        role: str = "signal",
        skip_checks_for_bridge: bool = False,
    ) -> None:
        if len(pts) < 2 and not vias:
            return
        hw = width * 0.5
        locked = self._should_lock(net, role)

        clean: list[tuple[float, float]] = [(_rf(pts[0][0]), _rf(pts[0][1]))]
        for p in pts[1:]:
            rp = (_rf(p[0]), _rf(p[1]))
            if math.hypot(rp[0] - clean[-1][0], rp[1] - clean[-1][1]) > 1e-4:
                clean.append(rp)

        if len(clean) >= 3:
            clean2 = [clean[0]]
            for idx in range(1, len(clean) - 1):
                ax, ay = clean2[-1]
                bx, by = clean[idx]
                cx, cy = clean[idx + 1]
                v1x, v1y = bx - ax, by - ay
                v2x, v2y = cx - bx, cy - by
                n1, n2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                if n1 > 1e-6 and n2 > 1e-6 and abs((v1x * v2x + v1y * v2y) / (n1 * n2) - 1.0) < 1e-5:
                    continue
                clean2.append((bx, by))
            clean2.append(clean[-1])
            clean = clean2

        if len(clean) >= 3 and not skip_checks_for_bridge:
            via_set = {(round(vx, 3), round(vy, 3)) for vx, vy in (vias or ())}
            smoothed = [clean[0]]
            for idx in range(1, len(clean) - 1):
                ax, ay = smoothed[-1]
                bx, by = clean[idx]
                cx, cy = clean[idx + 1]
                if (round(bx, 3), round(by, 3)) in via_set:
                    smoothed.append((bx, by))
                    continue
                v1x, v1y = ax - bx, ay - by
                v2x, v2y = cx - bx, cy - by
                l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                chamfered = False
                if l1 > 1e-4 and l2 > 1e-4:
                    cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
                    ang_deg = math.degrees(math.acos(cos_a))
                    if ang_deg <= 94.0:
                        max_d = 0.44 * min(l1, l2)
                        for d in (0.28, 0.20, 0.14, 0.09, 0.06, 0.04):
                            if d <= max_d:
                                p1 = (_rf(bx + v1x * d / l1), _rf(by + v1y * d / l1))
                                p2 = (_rf(bx + v2x * d / l2), _rf(by + v2y * d / l2))
                                if self.seg_ok(net, layer, p1[0], p1[1], p2[0], p2[1], hw, stub_mode=(l1 < 1.2 or l2 < 1.2)):
                                    smoothed.append(p1)
                                    smoothed.append(p2)
                                    chamfered = True
                                    break
                if not chamfered:
                    smoothed.append((bx, by))
            smoothed.append(clean[-1])
            clean = smoothed

        for a, b in zip(clean, clean[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-4:
                continue
            seg = (net, a[0], a[1], b[0], b[1], hw)
            self.segs[layer].append(seg)
            self._index_seg(layer, seg)
            L = math.hypot(b[0] - a[0], b[1] - a[1])
            if L > 1e-6:
                ux, uy = (b[0] - a[0]) / L, (b[1] - a[1]) / L
                self.node_vecs[(net, layer, round(a[0] * 100), round(a[1] * 100))].append((ux, uy))
                self.node_vecs[(net, layer, round(b[0] * 100), round(b[1] * 100))].append((-ux, -uy))
            self.new_segments.append(
                {
                    "net": net,
                    "layer": layer,
                    "start": a,
                    "end": b,
                    "width_mm": _rf(width),
                    "locked": locked,
                }
            )

        route_obj: dict[str, Any] = {
            "net": net,
            "layer": layer,
            "width_mm": round(width, 4),
            "points_mm": [[round(x, 4), round(y, 4)] for x, y in clean],
            "locked": locked,
            "role": role,
        }
        if vias and self.allow_vias:
            via_layers = [self.layers[0], self.layers[-1]]
            route_obj["vias"] = [[round(vx, 4), round(vy, 4)] for vx, vy in vias]
            for vx, vy in vias:
                rx, ry = _rf(vx), _rf(vy)
                self._index_via(net, rx, ry, self.via_radius)
                self.new_vias.append(
                    {
                        "net": net,
                        "at": (rx, ry),
                        "size_mm": self.via_size,
                        "drill_mm": self.via_drill,
                        "layers": via_layers,
                        "locked": locked,
                        "role": role,
                    }
                )
        self.routes_out.append(route_obj)

    def _pad_exit_dir(self, pad: dict[str, Any], *, inward: bool = False) -> tuple[str, float, float, float]:
        """Return `(side_name, ux, uy, ext_half_dim)` for an SMD pad relative to its footprint center."""
        if pad["ptype"] == "thru_hole":
            return ("", 0.0, 0.0, 0.0)
        ref = str(pad.get("ref") or "")
        info = self.fp_info.get(ref)
        if not info:
            return ("", 0.0, 0.0, 0.0)
        if info.get("has_ep"):
            inward = False
        fx, fy = info["x_mm"], info["y_mm"]
        dx, dy = pad["x"] - fx, pad["y"] - fy
        if pad["hw"] > pad["hh"] * 1.15:
            side = "left" if dx < 0 else "right"
            ux = (-1.0 if dx < 0 else 1.0) * (-1.0 if inward else 1.0)
            return (side, ux, 0.0, pad["hw"])
        if pad["hh"] > pad["hw"] * 1.15:
            side = "top" if dy < 0 else "bottom"
            uy = (-1.0 if dy < 0 else 1.0) * (-1.0 if inward else 1.0)
            return (side, 0.0, uy, pad["hh"])
        if abs(dx) >= abs(dy) and abs(dx) > 0.1:
            side = "left" if dx < 0 else "right"
            ux = (-1.0 if dx < 0 else 1.0) * (-1.0 if inward else 1.0)
            return (side, ux, 0.0, pad["hw"])
        if abs(dy) > 0.1:
            side = "top" if dy < 0 else "bottom"
            uy = (-1.0 if dy < 0 else 1.0) * (-1.0 if inward else 1.0)
            return (side, 0.0, uy, pad["hh"])
        return ("", 0.0, 0.0, 0.0)

    def _pad_wide_entry_point(
        self,
        pad: dict[str, Any],
        net: str,
        hw: float,
        *,
        inward: bool = False,
    ) -> tuple[float, float]:
        """Shift wide-track pad exit point toward the pad tip so it clears tight neighbor pads."""
        px, py = pad["x"], pad["y"]
        if pad["ptype"] != "smd" or not pad["layers"]:
            return (px, py)
        pad_layer = pad["layers"][0]
        ref = str(pad.get("ref") or "")
        side, ux, uy, ext = self._pad_exit_dir(pad, inward=inward)
        if not side:
            return (px, py)

        foreign = [
            q for q in self._near_pads(px - 1.5, py - 1.5, px + 1.5, py + 1.5)
            if q.get("ref") == ref and q.get("net") != net and pad_layer in q["layers"]
        ]
        if not foreign:
            return (px, py)

        def _clears(tx: float, ty: float) -> bool:
            for q in foreign:
                clr = self._pad_clearance(net, q, stub_mode=True)
                if _segment_to_pad_edge_dist((tx, ty), (tx, ty), q) < hw + clr + 0.002:
                    return False
            return True

        if _clears(px, py):
            return (px, py)

        max_delta = max(0.0, hw - 0.025)
        steps = max(1, int(round(max_delta / 0.02)))
        for k in range(steps + 1):
            delta = min(max_delta, k * 0.02)
            cx = _rf(px + ux * (ext + delta))
            cy = _rf(py + uy * (ext + delta))
            if _clears(cx, cy):
                return (cx, cy)
        return (px, py)

    def _bridge_adjacent_same_side_pads(
        self,
        net: str,
        smd_pads: list[dict[str, Any]],
        w_stub: float,
        hw_stub: float,
        *,
        role: str = "plane_via",
    ) -> list[dict[str, Any]]:
        """Bridge consecutive same-side pads (`<= 1.2 * pitch`) so each run shares 1 via."""
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        passthrough: list[dict[str, Any]] = []
        for p in smd_pads:
            if id(p) in self.ep_pad_ids or not p["layers"]:
                passthrough.append(p)
                continue
            ref = str(p.get("ref") or "")
            ep_info = self.fp_ep_info.get(ref) or {}
            pitch = ep_info.get("min_pitch_mm")
            side, _, _, _ = self._pad_exit_dir(p, inward=False)
            if not pitch or pitch <= 0.0 or not side:
                passthrough.append(p)
                continue
            grouped[(ref, side, p["layers"][0])].append(p)

        reps: list[dict[str, Any]] = list(passthrough)
        for (ref, side, pad_layer), grp in sorted(grouped.items()):
            if len(grp) == 1:
                reps.append(grp[0])
                continue
            ep_info = self.fp_ep_info.get(ref) or {}
            pitch = float(ep_info["min_pitch_mm"])
            has_belly = bool(ep_info.get("has_belly_room")) and not bool(ep_info.get("has_ep"))
            grp.sort(key=lambda q: q["y"] if side in ("left", "right") else q["x"])
            runs: list[list[dict[str, Any]]] = [[grp[0]]]
            for q in grp[1:]:
                prev = runs[-1][-1]
                if math.hypot(q["x"] - prev["x"], q["y"] - prev["y"]) <= 1.2 * pitch + 1e-4:
                    runs[-1].append(q)
                else:
                    runs.append([q])

            for run in runs:
                if len(run) < 2:
                    reps.extend(run)
                    continue
                center_pts = [(m["x"], m["y"]) for m in run]
                if all(
                    self.seg_ok(net, pad_layer, a[0], a[1], b[0], b[1], hw_stub, stub_mode=True)
                    for a, b in zip(center_pts, center_pts[1:])
                ):
                    self.commit_polyline(net, pad_layer, center_pts, w_stub, role=role)
                    self.adjacent_shared_bridges += 1
                    reps.append(run[len(run) // 2])
                    continue

                # Wide bridge: shift bridge line onto the inward/outward tip line clearing outer neighbors
                entries = [self._pad_wide_entry_point(m, net, hw_stub, inward=has_belly) for m in run]
                if side in ("left", "right"):
                    if (side == "left") == has_belly:
                        align_x = max(pt[0] for pt in entries)
                    else:
                        align_x = min(pt[0] for pt in entries)
                    shift_pts = [(_rf(align_x), pt[1]) for pt in entries]
                else:
                    if (side == "top") == has_belly:
                        align_y = max(pt[1] for pt in entries)
                    else:
                        align_y = min(pt[1] for pt in entries)
                    shift_pts = [(pt[0], _rf(align_y)) for pt in entries]
                if all(
                    self.seg_ok(net, pad_layer, a[0], a[1], b[0], b[1], hw_stub, stub_mode=True)
                    for a, b in zip(shift_pts, shift_pts[1:])
                ):
                    self.commit_polyline(net, pad_layer, shift_pts, w_stub, role=role)
                    self.adjacent_shared_bridges += 1
                    reps.append(run[len(run) // 2])
                else:
                    reps.extend(run)
        return reps

    def pad_escape(
        self,
        pad: dict[str, Any],
        dist_out: float = 0.50,
        *,
        inward: bool = False,
    ) -> tuple[float, float]:
        """Compute outward (or inward when EP-safe) escape point for an SMD pad."""
        if id(pad) in self.pad_escape_map and not inward:
            return self.pad_escape_map[id(pad)]
        px, py = pad["x"], pad["y"]
        side, ux, uy, ext = self._pad_exit_dir(pad, inward=inward)
        if not side:
            return (px, py)
        return (_rf(px + ux * (ext + dist_out)), _rf(py + uy * (ext + dist_out)))

    def run_close_pad_deduplication(self, threshold_mm: float = 0.15) -> list[dict[str, Any]]:
        """Merge overlapping / closely spaced (< threshold_mm) same-net pads and emit collinear bridges."""
        primary_pads, clusters = deduplicate_close_pads(self.pads, threshold_mm=threshold_mm)
        self.close_pad_clusters = clusters
        self.net_pads.clear()
        for p in primary_pads:
            if p.get("net"):
                self.net_pads[p["net"]].append(p)

        for cl in clusters:
            net = cl["net"]
            layer = cl["bridge_layer"]
            if layer not in self.layers:
                layer = self.layers[0]
            w_net = self.net_track_width(net)
            min_dim = min(min(float(m.get("size_w_mm", 0.4)), float(m.get("size_h_mm", 0.4))) for m in cl["members"])
            bridge_w = max(0.15, min(w_net, min_dim * 0.9))
            for poly in cl["bridge_polylines"]:
                self.commit_polyline(
                    net,
                    layer,
                    poly,
                    bridge_w,
                    role="fanout",
                    skip_checks_for_bridge=True,
                )
        return clusters

    def _side_wide_parity_inward(self, p: dict[str, Any], w_stub: float) -> bool:
        """On tight fine-pitch edges with wide stubs (`w + clr > pitch`), alternate parity inward/outward."""
        ref = str(p.get("ref") or "")
        ep_info = self.fp_ep_info.get(ref) or {}
        if not ep_info.get("has_belly_room") or ep_info.get("has_ep") or not p["layers"]:
            return True
        pitch = ep_info.get("min_pitch_mm")
        if not pitch or pitch <= 0.0:
            return True
        clr = self.pad_fanout_clr or self.base_clearance
        if w_stub + clr <= float(pitch) - 0.05:
            return True
        side, _, _, _ = self._pad_exit_dir(p, inward=False)
        if not side:
            return True
        pad_layer = p["layers"][0]
        net = str(p.get("net") or "")
        side_pads = [
            q for q in (ep_info.get("periph_pads") or ())
            if q["layers"] and q["layers"][0] == pad_layer and self._pad_exit_dir(q, inward=False)[0] == side
        ]
        side_pads.sort(key=lambda q: q["y"] if side in ("left", "right") else q["x"])
        idx = next((i for i, q in enumerate(side_pads) if q is p), -1)
        if idx < 0:
            return True
        adj_wide = False
        for j in (idx - 1, idx + 1):
            if not (0 <= j < len(side_pads)):
                continue
            q = side_pads[j]
            qnet = str(q.get("net") or "")
            if qnet in ("", net):
                continue
            if math.hypot(q["x"] - p["x"], q["y"] - p["y"]) > 1.2 * float(pitch) + 1e-4:
                continue
            if qnet in self.hs_nets or qnet in self.diff_net_to_pair:
                return True
            q_w = max(self.rules._dru_constraint_max("track_width", qnet) or 0.0, min(self.net_track_width(qnet), 0.30))
            if q_w + clr > float(pitch) - 0.05:
                adj_wide = True
        if not adj_wide:
            return True
        return (idx % 2) == 0

    def _try_belly_inward_via(
        self,
        net: str,
        p: dict[str, Any],
        target_layer: str,
        w_stub: float,
        hw_stub: float,
        *,
        role: str,
        existing_belly_vias: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Attempt inward belly via placement inside a no-EP package's interior clearance box."""
        ep_info = self.fp_ep_info.get(str(p.get("ref") or "")) or {}
        if not ep_info.get("has_belly_room") or ep_info.get("has_ep") or not p["layers"]:
            return None
        if not self._side_wide_parity_inward(p, w_stub):
            return None
        bbox = ep_info.get("belly_bbox")
        if not bbox:
            return None
        bx0, by0, bx1, by1 = bbox
        inset = self.via_radius + max(self.pad_fanout_clr or self.base_clearance, 0.15) + 0.02
        ix0, iy0, ix1, iy1 = bx0 + inset, by0 + inset, bx1 - inset, by1 - inset
        if ix0 > ix1 or iy0 > iy1:
            return None

        pad_layer = p["layers"][0]
        entry_in = self._pad_wide_entry_point(p, net, hw_stub, inward=True)

        # Share an existing nearby belly via inside belly_bbox on the same net if clean
        if existing_belly_vias:
            for vn in sorted(existing_belly_vias, key=lambda q: math.hypot(q["x"] - entry_in[0], q["y"] - entry_in[1])):
                if not (ix0 <= vn["x"] <= ix1 and iy0 <= vn["y"] <= iy1):
                    continue
                if math.hypot(vn["x"] - entry_in[0], vn["y"] - entry_in[1]) <= 1.85:
                    if self.seg_ok(net, pad_layer, entry_in[0], entry_in[1], vn["x"], vn["y"], hw_stub, stub_mode=True):
                        self.commit_polyline(net, pad_layer, [entry_in, (vn["x"], vn["y"])], w_stub, role=role)
                        return vn

        esc1 = self.pad_escape(p, dist_out=0.65, inward=True)
        esc2 = self.pad_escape(p, dist_out=1.35, inward=True)
        _, ux, uy, _ = self._pad_exit_dir(p, inward=True)
        if math.hypot(entry_in[0] - p["x"], entry_in[1] - p["y"]) > 1e-4:
            esc1 = (_rf(entry_in[0] + ux * 0.55), _rf(entry_in[1] + uy * 0.55))
            esc2 = (_rf(entry_in[0] + ux * 1.15), _rf(entry_in[1] + uy * 1.15))
        esc3 = (_rf(entry_in[0] + ux * 1.75), _rf(entry_in[1] + uy * 1.75))

        adj_in_rays: list[tuple[tuple[float, float], tuple[float, float], float, float, bool]] = []
        ref = str(p.get("ref") or "")
        for q in self._near_pads(p["x"] - 1.5, p["y"] - 1.5, p["x"] + 1.5, p["y"] + 1.5):
            qnet = str(q.get("net") or "")
            if not qnet or qnet == net or q.get("ref") != ref or id(q) in self.ep_pad_ids:
                continue
            if math.hypot(q["x"] - p["x"], q["y"] - p["y"]) <= 1.6:
                q_esc_in = self.pad_escape(q, dist_out=1.8, inward=True)
                req_c = max(self._pad_clearance(net, q, stub_mode=True), self.pad_fanout_clr or 0.15)
                q_dru_min = self.rules._dru_constraint_max("track_width", qnet) or 0.0
                q_hw = 0.5 * max(q_dru_min, min(self.net_track_width(qnet), 0.30))
                q_prio = (qnet in self.hs_nets) or ("POWER" in {c.upper() for c in self.rules.net_classes(qnet)})
                adj_in_rays.append(((q["x"], q["y"]), q_esc_in, req_c, q_hw, q_prio))

        best_v: tuple[float, float] | None = None
        best_score = float("inf")
        for ax, ay in (esc1, esc2, esc3, entry_in):
            for r in (0.0, 0.3, 0.6, 0.95, 1.35, 1.85):
                steps = 1 if r == 0.0 else 16
                for k in range(steps):
                    ang = 2.0 * math.pi * k / steps
                    for gstep in (0.2, 0.1):
                        vx = _rf(round((ax + r * math.cos(ang)) / gstep) * gstep)
                        vy = _rf(round((ay + r * math.sin(ang)) / gstep) * gstep)
                        if not (ix0 <= vx <= ix1 and iy0 <= vy <= iy1):
                            continue
                        if not self.point_ok(net, target_layer, vx, vy, hw_stub, is_via=True, stub_mode=True):
                            continue
                        if math.hypot(vx - entry_in[0], vy - entry_in[1]) > 1e-4:
                            if not self.seg_ok(net, pad_layer, entry_in[0], entry_in[1], vx, vy, hw_stub, stub_mode=True):
                                continue
                            if not self.angle_ok(net, pad_layer, vx, vy, entry_in[0] - vx, entry_in[1] - vy, 94.0):
                                continue
                        score = math.hypot(vx - entry_in[0], vy - entry_in[1])
                        for qa, qb, req_c, q_hw, is_prio in adj_in_rays:
                            dv = point_to_segment_dist((vx, vy), qa, qb)
                            ds = segment_to_segment_dist(entry_in, (vx, vy), qa, qb)
                            need_v = self.via_radius + req_c + q_hw + 0.06
                            need_s = hw_stub + req_c + q_hw + 0.04
                            wt = 55.0 if is_prio else 25.0
                            if dv < need_v:
                                score += wt + 20.0 * (need_v - dv)
                            if ds < need_s:
                                score += 0.65 * wt + 15.0 * (need_s - ds)
                        if score < best_score:
                            best_score = score
                            best_v = (vx, vy)
                if best_v is not None and not adj_in_rays:
                    break
            if best_v is not None and not adj_in_rays:
                break

        if best_v is None:
            return None
        vx, vy = best_v
        if math.hypot(vx - entry_in[0], vy - entry_in[1]) <= 1e-4:
            self.commit_polyline(net, pad_layer, [(vx, vy)], w_stub, vias=[(vx, vy)], role=role)
        else:
            self.commit_polyline(net, pad_layer, [entry_in, (vx, vy)], w_stub, vias=[(vx, vy)], role=role)
        vnode = {
            "ref": f"{p['ref']}_{p['pnum']}_BV",
            "pnum": "1",
            "ptype": "thru_hole",
            "layers": list(self.layers),
            "net": net,
            "x_mm": vx,
            "y_mm": vy,
            "x": vx,
            "y": vy,
            "hw": self.via_radius,
            "hh": self.via_radius,
        }
        self.belly_vias.append({"ref": str(p.get("ref") or ""), "pnum": str(p.get("pnum") or ""), "net": net, "at": [vx, vy]})
        return vnode

    def drop_plane_vias(self) -> dict[str, list[dict[str, Any]]]:
        """Drop vias from SMD pads directly to inner copper pour planes before signal routing."""
        if not self.allow_vias or not self.pours_by_net:
            return {}
        plane_nodes_by_net: dict[str, list[dict[str, Any]]] = {}
        for net, pours in sorted(self.pours_by_net.items()):
            inner_pours = [pr for pr in pours if pr.get("layer") in self.plane_layers]
            if not inner_pours:
                continue
            target_layer = str(inner_pours[0]["layer"])
            pads = list(self.net_pads.get(net) or [])
            if not pads:
                continue
            dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
            w_stub = max(dru_min_w, min(self.net_track_width(net), 0.25))
            hw_stub = 0.5 * w_stub

            plane_nodes: list[dict[str, Any]] = []
            smd_remaining: list[dict[str, Any]] = []
            for p in pads:
                if target_layer in p["layers"]:
                    plane_nodes.append(p)
                else:
                    smd_remaining.append(p)
            smd_remaining = self._bridge_adjacent_same_side_pads(net, smd_remaining, w_stub, hw_stub, role="plane_via")
            smd_remaining.sort(key=lambda p: (0 if id(p) in self.ep_pad_ids else 1, p["ref"], str(p["pnum"])))

            updated_net_pads: list[dict[str, Any]] = list(plane_nodes)
            for p in smd_remaining:
                is_ep = id(p) in self.ep_pad_ids
                pad_layer = p["layers"][0] if p["layers"] else "F.Cu"
                # 0. On EP packages with a same-net EP pad, bridge peripheral pads inward first to keep outer exits open
                linked = False
                if not is_ep and p["layers"]:
                    ep_info = self.fp_ep_info.get(p["ref"])
                    if ep_info and ep_info.get("has_ep"):
                        entry_in = self._pad_wide_entry_point(p, net, hw_stub, inward=True)
                        for ep in ep_info.get("ep_pads") or ():
                            if (
                                ep.get("net") == net
                                and pad_layer in (ep.get("layers") or ())
                                and self.seg_ok(net, pad_layer, entry_in[0], entry_in[1], ep["x"], ep["y"], hw_stub, stub_mode=True)
                            ):
                                self.commit_polyline(net, pad_layer, [entry_in, (ep["x"], ep["y"])], w_stub, role="plane_via")
                                linked = True
                                break
                if linked:
                    continue

                # 0b. On non-EP packages with interior belly room, drop plane vias inward into belly first
                if not is_ep:
                    belly_vnode = self._try_belly_inward_via(
                        net, p, target_layer, w_stub, hw_stub, role="plane_via", existing_belly_vias=plane_nodes
                    )
                    if belly_vnode is not None:
                        if belly_vnode not in plane_nodes:
                            plane_nodes.append(belly_vnode)
                            updated_net_pads.append(belly_vnode)
                        continue

                # 1. Try sharing a nearby PTH pad or already-dropped plane via on same layer
                entry_out = (p["x"], p["y"]) if is_ep else self._pad_wide_entry_point(p, net, hw_stub, inward=False)
                if not is_ep:
                    for pn in sorted(plane_nodes, key=lambda q: math.hypot(q["x"] - entry_out[0], q["y"] - entry_out[1])):
                        d = math.hypot(pn["x"] - entry_out[0], pn["y"] - entry_out[1])
                        if d <= 1.25 and p["layers"]:
                            link_layer = p["layers"][0]
                            if (
                                self.seg_ok(net, link_layer, entry_out[0], entry_out[1], pn["x"], pn["y"], hw_stub, stub_mode=True)
                                and self.angle_ok(net, link_layer, pn["x"], pn["y"], entry_out[0] - pn["x"], entry_out[1] - pn["y"], 94.0)
                            ):
                                self.commit_polyline(net, link_layer, [entry_out, (pn["x"], pn["y"])], w_stub, role="plane_via")
                                linked = True
                                break
                if linked:
                    continue

                # 2. Drop a via cleanly (EP allows center thermal via; normal SMD escapes outward & avoids adjacent pin corridors)
                esc_out = (p["x"], p["y"]) if is_ep else self.pad_escape(p, dist_out=0.65, inward=False)
                adj_rays: list[tuple[tuple[float, float], tuple[float, float], float, bool]] = []
                if not is_ep:
                    for q in self._near_pads(p["x"] - 1.5, p["y"] - 1.5, p["x"] + 1.5, p["y"] + 1.5):
                        qnet = str(q.get("net") or "")
                        if not qnet or qnet == net or q["ref"] != p["ref"] or id(q) in self.ep_pad_ids:
                            continue
                        if math.hypot(q["x"] - p["x"], q["y"] - p["y"]) <= 1.6:
                            q_esc = self.pad_escape(q, dist_out=1.4, inward=False)
                            req_c = self.req_clearance(net, qnet)
                            adj_rays.append(((q["x"], q["y"]), q_esc, req_c, qnet in self.hs_nets))

                cands = [(p["x"], p["y"])] if is_ep else [(esc_out[0], esc_out[1]), entry_out]
                best_v: tuple[float, float] | None = None
                best_score = float("inf")
                radii = (0.0, 0.3, 0.6) if is_ep else (0.0, 0.4, 0.75, 1.15, 1.55, 1.95)
                for bx, by in cands:
                    for r in radii:
                        steps = 1 if r == 0.0 else 16
                        for k in range(steps):
                            ang = 2.0 * math.pi * k / steps
                            for gstep in (0.2, 0.1):
                                vx = _rf(round((bx + r * math.cos(ang)) / gstep) * gstep)
                                vy = _rf(round((by + r * math.sin(ang)) / gstep) * gstep)
                                if not self.point_ok(
                                    net, target_layer, vx, vy, hw_stub, is_via=True, allow_ep_pad=p if is_ep else None
                                ):
                                    continue
                                if math.hypot(vx - entry_out[0], vy - entry_out[1]) > 1e-4:
                                    if not self.seg_ok(net, pad_layer, entry_out[0], entry_out[1], vx, vy, hw_stub, stub_mode=True):
                                        continue
                                    if not self.angle_ok(net, pad_layer, vx, vy, entry_out[0] - vx, entry_out[1] - vy, 94.0):
                                        continue
                                score = math.hypot(vx - entry_out[0], vy - entry_out[1])
                                for qa, qb, req_c, is_hs in adj_rays:
                                    dv = point_to_segment_dist((vx, vy), qa, qb)
                                    ds = segment_to_segment_dist(entry_out, (vx, vy), qa, qb)
                                    need_v = self.via_radius + req_c + (0.14 if is_hs else 0.10)
                                    need_s = hw_stub + req_c + (0.10 if is_hs else 0.08)
                                    w_v = (50.0, 20.0) if is_hs else (18.0, 10.0)
                                    w_s = (30.0, 15.0) if is_hs else (12.0, 8.0)
                                    if dv < need_v:
                                        score += w_v[0] + w_v[1] * (need_v - dv)
                                    if ds < need_s:
                                        score += w_s[0] + w_s[1] * (need_s - ds)
                                if score < best_score:
                                    best_score = score
                                    best_v = (vx, vy)
                            if best_v is not None and not adj_rays:
                                break
                        if best_v is not None and not adj_rays:
                            break
                    if best_v is not None and not adj_rays:
                        break

                if best_v is not None:
                    vx, vy = best_v
                    if math.hypot(vx - entry_out[0], vy - entry_out[1]) <= 1e-4:
                        self.commit_polyline(net, pad_layer, [(vx, vy)], w_stub, vias=[(vx, vy)], role="plane_via")
                    else:
                        self.commit_polyline(net, pad_layer, [entry_out, (vx, vy)], w_stub, vias=[(vx, vy)], role="plane_via")
                    vnode = {
                        "ref": f"{p['ref']}_{p['pnum']}_PV",
                        "pnum": "1",
                        "ptype": "thru_hole",
                        "layers": list(self.layers),
                        "net": net,
                        "x_mm": vx,
                        "y_mm": vy,
                        "x": vx,
                        "y": vy,
                        "hw": self.via_radius,
                        "hh": self.via_radius,
                    }
                    plane_nodes.append(vnode)
                    updated_net_pads.append(vnode)
                else:
                    plane_nodes.append(p)
                    updated_net_pads.append(p)

            self.net_pads[net] = updated_net_pads
            plane_nodes_by_net[net] = plane_nodes

            # Check if all nodes fall inside pour outline(s) -> eligible for zone-only fill
            if self.skip_plane_trunks and plane_nodes:
                polys_for_net = [
                    [(float(pt[0]), float(pt[1])) for pt in pr.get("points_mm") or []]
                    for pr in inner_pours
                    if len(pr.get("points_mm") or []) >= 3
                ]
                if polys_for_net and all(point_in_outlines((n["x"], n["y"]), polys_for_net) for n in plane_nodes):
                    self.plane_nets_via_only.add(net)

        return plane_nodes_by_net

    def fanout_belly_power_pads(self) -> int:
        """Drop inward belly vias for non-plane POWER/GND pads on no-EP fine-pitch packages."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return 0
        placed = 0
        for net in sorted(self.net_pads.keys()):
            if net in self.plane_nets_via_only:
                continue
            ncs = {c.upper() for c in self.rules.net_classes(net)}
            if (not is_gnd_name(net)) and ("POWER" not in ncs):
                continue
            pads = list(self.net_pads.get(net) or [])
            if len(pads) < 2:
                continue

            belly_smd: list[dict[str, Any]] = []
            other_pads: list[dict[str, Any]] = []
            for p in pads:
                ref = str(p.get("ref") or "")
                ep_info = self.fp_ep_info.get(ref) or {}
                if (
                    p["ptype"] == "smd"
                    and ep_info.get("has_belly_room")
                    and not ep_info.get("has_ep")
                    and len(ep_info.get("periph_pads") or ()) >= 8
                ):
                    belly_smd.append(p)
                else:
                    other_pads.append(p)
            if not belly_smd:
                continue

            dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
            w_stub = max(dru_min_w, min(self.net_track_width(net), 0.35))
            hw_stub = 0.5 * w_stub
            reps = self._bridge_adjacent_same_side_pads(net, belly_smd, w_stub, hw_stub, role="power")

            new_net_pads: list[dict[str, Any]] = list(other_pads)
            belly_nodes: list[dict[str, Any]] = []
            for p in reps:
                pad_layer = p["layers"][0] if p["layers"] else self.signal_layers[0]
                tgt_layer = "B.Cu" if pad_layer == "F.Cu" and "B.Cu" in self.signal_layers else (
                    self.signal_layers[0] if self.signal_layers[0] != pad_layer else self.signal_layers[-1]
                )
                vnode = self._try_belly_inward_via(
                    net, p, tgt_layer, w_stub, hw_stub, role="power", existing_belly_vias=belly_nodes
                )
                if vnode is not None:
                    if vnode not in belly_nodes:
                        belly_nodes.append(vnode)
                        new_net_pads.append(vnode)
                        placed += 1
                else:
                    new_net_pads.append(p)
            self.net_pads[net] = new_net_pads
        return placed

    def fanout_fine_pitch_pads(self) -> list[dict[str, Any]]:
        """Compute EP-safe staggered outward escape anchors and fanout vias for pitch <= 0.65 mm packages."""
        fanout_records: list[dict[str, Any]] = []
        min_via_sep = max(1.25, self.via_size + max(self.base_clearance, 0.20) + 0.15)

        for ref in sorted(self.fine_pitch_refs):
            ep_info = self.fp_ep_info[ref]
            pitch = float(ep_info["min_pitch_mm"] or 0.5)
            has_ep = bool(ep_info["has_ep"])
            cx, cy = ep_info["center_xy"]
            periph = list(ep_info["periph_pads"])
            if not periph:
                continue

            # Classify pads into 4 sides (left, right, top, bottom)
            sides: dict[str, list[dict[str, Any]]] = {"left": [], "right": [], "top": [], "bottom": []}
            for p in periph:
                dx, dy = p["x"] - cx, p["y"] - cy
                if abs(dx) >= abs(dy):
                    sides["left" if dx < 0 else "right"].append(p)
                else:
                    sides["top" if dy < 0 else "bottom"].append(p)

            d_short = 0.50
            min_gap_needed = self.via_size + 2.0 * max(self.base_clearance, 0.15) + 0.22
            d_delta = math.sqrt(max(0.0, min_via_sep * min_via_sep - pitch * pitch))
            d_mid = round(d_short + max(0.85, 0.5 * d_delta), 3)
            d_long = max(1.10, round(d_short + max(1.70, d_delta * 1.45), 3))
            tiers = (d_short, d_mid, d_long) if (pitch < 0.48 or 2.0 * pitch < min_gap_needed) else (d_short, d_long)

            for side_name, side_pads in sides.items():
                if not side_pads:
                    continue
                if side_name in ("left", "right"):
                    side_pads.sort(key=lambda p: p["y"])
                    ux, uy = (-1.0, 0.0) if side_name == "left" else (1.0, 0.0)
                else:
                    side_pads.sort(key=lambda p: p["x"])
                    ux, uy = (0.0, -1.0) if side_name == "top" else (0.0, 1.0)

                for idx, p in enumerate(side_pads):
                    net = str(p.get("net") or "")
                    if not net:
                        continue
                    ext_base = p["hw"] if side_name in ("left", "right") else p["hh"]
                    d_tier = tiers[idx % len(tiers)]
                    esc_x = _rf(p["x"] + ux * (ext_base + d_short))
                    esc_y = _rf(p["y"] + uy * (ext_base + d_short))
                    self.pad_escape_map[id(p)] = (esc_x, esc_y)

                    # Drop outward fanout via only for non-RF, multi-pad nets that are not already plane-dropped
                    if not self.allow_vias or net not in self.net_pads:
                        continue
                    if p not in self.net_pads[net]:
                        continue
                    ncs = {c.upper() for c in self.rules.net_classes(net)}
                    if "RF_50" in ncs:
                        continue
                    if (net in self.diff_net_to_pair) and self.forbid_diff_vias:
                        continue
                    same_net_others = [q for q in self.net_pads[net] if q is not p]
                    if not same_net_others:
                        continue
                    nearest_other = min(math.hypot(q["x"] - p["x"], q["y"] - p["y"]) for q in same_net_others)
                    # Short nearby F.Cu links (< 2.5 mm) stay on F.Cu without extra via
                    if nearest_other <= 2.5:
                        continue
                    # Only drop staggered vias when package is high pin count or pads are crowded
                    if len(periph) < 12:
                        continue

                    pad_layer = p["layers"][0] if p["layers"] else "F.Cu"
                    tgt_layer = "B.Cu" if pad_layer == "F.Cu" and "B.Cu" in self.signal_layers else (
                        self.signal_layers[0] if self.signal_layers[0] != pad_layer else self.signal_layers[-1]
                    )
                    if tgt_layer == pad_layer:
                        continue

                    w_net = self.net_track_width(net)
                    dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
                    stub_w = min(w_net, max(0.15, dru_min_w, min(float(p.get("size_w_mm", 0.3)), float(p.get("size_h_mm", 0.3))) * 0.9))
                    stub_hw = 0.5 * stub_w

                    # Try assigned stagger tier first, then fall back to remaining tiers while checking neighbor corridor safety
                    adj_neighbors = [
                        side_pads[j]
                        for j in (idx - 1, idx + 1)
                        if 0 <= j < len(side_pads) and str(side_pads[j].get("net") or "") not in ("", net)
                    ]
                    tier_order = [d_tier] + [t for t in tiers if abs(t - d_tier) > 1e-6]
                    chosen_via: tuple[float, float] | None = None
                    for dt_cand in tier_order:
                        vx_raw = p["x"] + ux * (ext_base + dt_cand)
                        vy_raw = p["y"] + uy * (ext_base + dt_cand)
                        vx_c = _rf(self.origin_x + round((vx_raw - self.origin_x) / self.grid_mm) * self.grid_mm)
                        vy_c = _rf(self.origin_y + round((vy_raw - self.origin_y) / self.grid_mm) * self.grid_mm)
                        if has_ep and self._via_hits_ep_interior(vx_c, vy_c, self.via_radius, allow_ep_ref=None):
                            continue
                        # Avoid pinching immediately adjacent non-same-net pad corridors between two nearby vias
                        pinches = False
                        for q in adj_neighbors:
                            q_ext = q["hw"] if side_name in ("left", "right") else q["hh"]
                            q_far = (q["x"] + ux * (q_ext + 2.5), q["y"] + uy * (q_ext + 2.5))
                            if point_to_segment_dist((vx_c, vy_c), (q["x"], q["y"]), q_far) < self.via_radius + max(self.base_clearance, 0.15) + 0.12:
                                for vn, ovx, ovy, _ in self._near_vias(q["x"], q["y"], q_far[0], q_far[1]):
                                    if vn == str(q.get("net") or ""):
                                        continue
                                    if math.hypot(vx_c - ovx, vy_c - ovy) < min_gap_needed + 0.35:
                                        pinches = True
                                        break
                            if pinches:
                                break
                        if pinches:
                            continue
                        if not self.point_ok(net, tgt_layer, vx_c, vy_c, stub_hw, is_via=True):
                            continue
                        if not self.seg_ok(net, pad_layer, p["x"], p["y"], vx_c, vy_c, stub_hw, stub_mode=True):
                            continue
                        if not (
                            self.angle_ok(net, pad_layer, p["x"], p["y"], vx_c - p["x"], vy_c - p["y"], 94.0)
                            and self.angle_ok(net, pad_layer, vx_c, vy_c, p["x"] - vx_c, p["y"] - vy_c, 94.0)
                        ):
                            continue
                        chosen_via = (vx_c, vy_c)
                        break
                    if chosen_via is None:
                        continue
                    vx, vy = chosen_via

                    self.commit_polyline(net, pad_layer, [(p["x"], p["y"]), (vx, vy)], stub_w, vias=[(vx, vy)], role="fanout")
                    vnode = {
                        "ref": f"{p['ref']}_{p['pnum']}_FV",
                        "pnum": "1",
                        "ptype": "thru_hole",
                        "layers": list(self.layers),
                        "net": net,
                        "x_mm": vx,
                        "y_mm": vy,
                        "x": vx,
                        "y": vy,
                        "hw": self.via_radius,
                        "hh": self.via_radius,
                    }
                    self.net_pads[net] = [vnode if q is p else q for q in self.net_pads[net]]
                    rec = {"ref": ref, "pnum": p["pnum"], "net": net, "at": [vx, vy], "outward_only": has_ep}
                    self.fanout_vias.append(rec)
                    fanout_records.append(rec)
                    if net in self.hs_nets:
                        self.pending_stitch.append((vx, vy))

        return fanout_records

    def astar_route(
        self,
        net: str,
        start_xy: tuple[float, float],
        goal_xy: tuple[float, float],
        width: float,
        allowed_layers: list[str],
        *,
        allow_vias: bool = True,
        prefer_layer: str | None = None,
        gnd_stitch_on_via: bool = False,
        start_esc: tuple[float, float] | None = None,
        goal_esc: tuple[float, float] | None = None,
        start_layers: list[str] | None = None,
        goal_layers: list[str] | None = None,
        max_expansions: int | None = None,
        strict_angles: bool = True,
        role: str = "signal",
        start_pad_dim: float | None = None,
        goal_pad_dim: float | None = None,
        start_pad: dict[str, Any] | None = None,
        goal_pad: dict[str, Any] | None = None,
    ) -> bool:
        eff_allow_vias = bool(allow_vias and self.allow_vias and len(allowed_layers) > 1)
        if max_expansions is None:
            if self.max_expansions_override is not None:
                max_expansions = self.max_expansions_override
            else:
                dist_est = math.hypot(float(goal_xy[0]) - float(start_xy[0]), float(goal_xy[1]) - float(start_xy[1]))
                max_expansions = 8000 if is_gnd_name(net) else min(16000, max(4500, int(dist_est * 500)))

        hw = 0.5 * width
        sx, sy = float(start_xy[0]), float(start_xy[1])
        gx, gy = float(goal_xy[0]), float(goal_xy[1])
        s_pad_layers = set(start_layers or [allowed_layers[0]])
        g_pad_layers = set(goal_layers or [allowed_layers[0]])

        # Safe narrow stub widths near fine-pitch pads when pad width < trunk width (respect DRU min track width)
        dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
        stub_floor = max(0.15, dru_min_w)
        s_stub_w = width if start_pad_dim is None else min(width, max(stub_floor, start_pad_dim * 0.95))
        g_stub_w = width if goal_pad_dim is None else min(width, max(stub_floor, goal_pad_dim * 0.95))
        s_stub_hw = 0.5 * s_stub_w
        g_stub_hw = 0.5 * g_stub_w

        if start_pad is not None and start_pad.get("ptype") == "smd":
            wsx, wsy = self._pad_wide_entry_point(start_pad, net, s_stub_hw, inward=False)
            if (wsx, wsy) != (start_pad["x"], start_pad["y"]):
                sx, sy = wsx, wsy
                if start_esc and (
                    (start_esc[0] - sx) * (start_esc[0] - start_pad["x"])
                    + (start_esc[1] - sy) * (start_esc[1] - start_pad["y"])
                ) <= 0.0:
                    start_esc = None
        if goal_pad is not None and goal_pad.get("ptype") == "smd":
            wgx, wgy = self._pad_wide_entry_point(goal_pad, net, g_stub_hw, inward=False)
            if (wgx, wgy) != (goal_pad["x"], goal_pad["y"]):
                gx, gy = wgx, wgy
                if goal_esc and (
                    (goal_esc[0] - gx) * (goal_esc[0] - goal_pad["x"])
                    + (goal_esc[1] - gy) * (goal_esc[1] - goal_pad["y"])
                ) <= 0.0:
                    goal_esc = None

        def _seg_angle_soft(layer_chk: str, ax: float, ay: float, bx: float, by: float) -> tuple[bool, float]:
            vx, vy = bx - ax, by - ay
            nv = math.hypot(vx, vy)
            if nv < 1e-6:
                return True, 0.0
            pen = 0.0
            for px, py, dx, dy in ((ax, ay, vx, vy), (bx, by, -vx, -vy)):
                k = (net, layer_chk, round(px * 100), round(py * 100))
                vecs = self.node_vecs.get(k, ())
                if not vecs:
                    continue
                hard_min = 93.0 if len(vecs) == 1 else 86.0
                for ex, ey in vecs:
                    ne = math.hypot(ex, ey)
                    if ne < 1e-6:
                        continue
                    deg = math.degrees(math.acos(max(-1.0, min(1.0, (dx * ex + dy * ey) / (nv * ne)))))
                    if deg < hard_min:
                        return False, 0.0
                    if deg < 94.0:
                        pen = max(pen, 0.35)
            return True, pen

        def _bend_ok(ax: float, ay: float, bx: float, by: float, cx: float, cy: float, min_dot: float = -0.05) -> bool:
            v1x, v1y = bx - ax, by - ay
            v2x, v2y = cx - bx, cy - by
            n1, n2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if n1 < 0.015 or n2 < 0.015:
                return True
            return (v1x * v2x + v1y * v2y) / (n1 * n2) >= min_dot

        def _bend_soft(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
            v1x, v1y = bx - ax, by - ay
            v2x, v2y = cx - bx, cy - by
            n1, n2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if n1 < 0.015 or n2 < 0.015:
                return 0.0
            return 0.35 if (v1x * v2x + v1y * v2y) / (n1 * n2) < 0.069756 else 0.0

        # Direct short-hop fast path (must verify using full trunk hw if committed at trunk width)
        if math.hypot(gx - sx, gy - sy) <= 2.5:
            order_l = ([prefer_layer] + [ly for ly in allowed_layers if ly != prefer_layer]) if prefer_layer else list(allowed_layers)
            for ly in order_l:
                if ly in s_pad_layers and ly in g_pad_layers:
                    direct_w = min(s_stub_w, g_stub_w) if self.pad_fanout_clr is not None else width
                    direct_hw = 0.5 * direct_w
                    if (
                        self.seg_ok(net, ly, sx, sy, gx, gy, direct_hw, stub_mode=True)
                        and _seg_angle_soft(ly, sx, sy, gx, gy)[0]
                    ):
                        self.commit_polyline(net, ly, [(sx, sy), (gx, gy)], direct_w, role=role)
                        return True

        start_cands = []
        goal_cands = []
        for ly in allowed_layers:
            can_direct_s = ly in s_pad_layers
            can_direct_g = ly in g_pad_layers
            if can_direct_s:
                stub_ls, s_via = ly, False
            elif eff_allow_vias and s_pad_layers:
                stub_ls = next((pl for pl in ("F.Cu", "B.Cu") if pl in s_pad_layers), next(iter(s_pad_layers)))
                s_via = True
            else:
                stub_ls, s_via = None, False

            if stub_ls is not None:
                s_anchors: list[tuple[tuple[float, float], float, bool]] = []
                if start_esc and math.hypot(start_esc[0] - sx, start_esc[1] - sy) > 0.01:
                    a_ok, a_pen = _seg_angle_soft(stub_ls, sx, sy, start_esc[0], start_esc[1])
                    if a_ok and self.seg_ok(net, stub_ls, sx, sy, start_esc[0], start_esc[1], s_stub_hw, stub_mode=True):
                        sa_merge_ok = (abs(width - s_stub_w) <= 1e-6) or self.seg_ok(
                            net, stub_ls, sx, sy, start_esc[0], start_esc[1], hw, stub_mode=True
                        )
                        s_anchors.append((start_esc, a_pen, sa_merge_ok))
                        s_anchors.append((start_xy, 0.45, True))
                if not s_anchors:
                    s_anchors.append((start_xy, 0.0, True))
                for sa, sa_pen, sa_merge_ok in s_anchors:
                    for dx in range(-6, 7):
                        for dy in range(-6, 7):
                            ix, iy = self.snap_x(sa[0]) + dx, self.snap_y(sa[1]) + dy
                            if not (0 <= ix < self.nx and 0 <= iy < self.ny):
                                continue
                            px, py = self.pt_mm(ix, iy)
                            dst = math.hypot(px - sa[0], py - sa[1])
                            if dst > 1.45:
                                continue
                            if s_via and not self.point_ok(net, ly, px, py, hw, is_via=True):
                                continue
                            ang_pen = sa_pen
                            can_merge_s = (not s_via) and (stub_ls == ly) and sa_merge_ok
                            if dst >= 0.015:
                                if not _bend_ok(sx, sy, sa[0], sa[1], px, py):
                                    continue
                                if not self.seg_ok(net, stub_ls, sa[0], sa[1], px, py, s_stub_hw, stub_mode=True):
                                    continue
                                b_ok, b_pen = _seg_angle_soft(stub_ls, sa[0], sa[1], px, py)
                                if not b_ok:
                                    continue
                                if can_merge_s and abs(width - s_stub_w) > 1e-6:
                                    can_merge_s = self.seg_ok(net, stub_ls, sa[0], sa[1], px, py, hw, stub_mode=True)
                                ang_pen += b_pen + _bend_soft(sx, sy, sa[0], sa[1], px, py)
                                s_vec = ((px - sa[0]) / dst, (py - sa[1]) / dst) if not s_via else (0.0, 0.0)
                            else:
                                d_esc = math.hypot(sa[0] - sx, sa[1] - sy)
                                s_vec = ((sa[0] - sx) / d_esc, (sa[1] - sy) / d_esc) if (not s_via and d_esc >= 0.015) else (0.0, 0.0)
                            pen = dst + ang_pen + (2.5 if s_via else 0.0)
                            start_cands.append((ly, ix, iy, pen, s_via, sa, stub_ls, s_vec, can_merge_s))

            if can_direct_g:
                stub_lg, g_via = ly, False
            elif eff_allow_vias and g_pad_layers:
                stub_lg = next((pl for pl in ("F.Cu", "B.Cu") if pl in g_pad_layers), next(iter(g_pad_layers)))
                g_via = True
            else:
                stub_lg, g_via = None, False

            if stub_lg is not None:
                g_anchors: list[tuple[tuple[float, float], float, bool]] = []
                if goal_esc and math.hypot(goal_esc[0] - gx, goal_esc[1] - gy) > 0.01:
                    a2_ok, a2_pen = _seg_angle_soft(stub_lg, goal_esc[0], goal_esc[1], gx, gy)
                    if a2_ok and self.seg_ok(net, stub_lg, goal_esc[0], goal_esc[1], gx, gy, g_stub_hw, stub_mode=True):
                        ga_merge_ok = (abs(width - g_stub_w) <= 1e-6) or self.seg_ok(
                            net, stub_lg, goal_esc[0], goal_esc[1], gx, gy, hw, stub_mode=True
                        )
                        g_anchors.append((goal_esc, a2_pen, ga_merge_ok))
                        g_anchors.append((goal_xy, 0.45, True))
                if not g_anchors:
                    g_anchors.append((goal_xy, 0.0, True))
                for ga, ga_pen, ga_merge_ok in g_anchors:
                    for dx in range(-6, 7):
                        for dy in range(-6, 7):
                            ix2, iy2 = self.snap_x(ga[0]) + dx, self.snap_y(ga[1]) + dy
                            if not (0 <= ix2 < self.nx and 0 <= iy2 < self.ny):
                                continue
                            px2, py2 = self.pt_mm(ix2, iy2)
                            dst2 = math.hypot(px2 - ga[0], py2 - ga[1])
                            if dst2 > 1.45:
                                continue
                            if g_via and not self.point_ok(net, ly, px2, py2, hw, is_via=True):
                                continue
                            ang_pen2 = ga_pen
                            can_merge_g = (not g_via) and (stub_lg == ly) and ga_merge_ok
                            if dst2 >= 0.015:
                                if not _bend_ok(px2, py2, ga[0], ga[1], gx, gy):
                                    continue
                                if not self.seg_ok(net, stub_lg, px2, py2, ga[0], ga[1], g_stub_hw, stub_mode=True):
                                    continue
                                b2_ok, b2_pen = _seg_angle_soft(stub_lg, px2, py2, ga[0], ga[1])
                                if not b2_ok:
                                    continue
                                if can_merge_g and abs(width - g_stub_w) > 1e-6:
                                    can_merge_g = self.seg_ok(net, stub_lg, px2, py2, ga[0], ga[1], hw, stub_mode=True)
                                ang_pen2 += b2_pen + _bend_soft(px2, py2, ga[0], ga[1], gx, gy)
                                g_vec = ((ga[0] - px2) / dst2, (ga[1] - py2) / dst2) if not g_via else (0.0, 0.0)
                            else:
                                d_esc2 = math.hypot(gx - ga[0], gy - ga[1])
                                g_vec = ((gx - ga[0]) / d_esc2, (gy - ga[1]) / d_esc2) if (not g_via and d_esc2 >= 0.015) else (0.0, 0.0)
                            pen2 = dst2 + ang_pen2 + (2.5 if g_via else 0.0)
                            goal_cands.append((ly, ix2, iy2, pen2, g_via, ga, stub_lg, g_vec, can_merge_g))

        if not start_cands or not goal_cands:
            return False

        start_cands.sort(key=lambda t: t[3])
        goal_cands.sort(key=lambda t: t[3])
        goal_set: dict[tuple[str, int, int], tuple] = {}
        for ly, ix, iy, d, via_flag, ga, stub_lg, g_vec, can_merge_g in goal_cands:
            if (ly, ix, iy) not in goal_set:
                goal_set[(ly, ix, iy)] = (d, via_flag, ga, stub_lg, g_vec, can_merge_g)

        pq: list[tuple[float, float, tuple[str, int, int], tuple[float, float]]] = []
        best_g: dict[tuple[str, int, int], float] = {}
        parent: dict[tuple[str, int, int], tuple[str, int, int] | None] = {}
        start_meta: dict[tuple[str, int, int], tuple] = {}
        seen_s: set[tuple[str, int, int]] = set()

        for ly, ix, iy, d, via_flag, sa, stub_ls, s_vec, can_merge_s in start_cands[:40]:
            st = (ly, ix, iy)
            if st in seen_s:
                continue
            seen_s.add(st)
            start_meta[st] = (via_flag, sa, stub_ls, can_merge_s)
            px, py = self.pt_mm(ix, iy)
            h = math.hypot(px - gx, py - gy)
            l_pen = 0.0 if (prefer_layer is None or ly == prefer_layer) else 1.5
            g0 = d + l_pen
            best_g[st] = g0
            parent[st] = None
            heapq.heappush(pq, (g0 + h * 1.65, g0, st, s_vec))

        expansions = 0
        found_goal = None
        while pq and expansions < max_expansions:
            _, g, st, prev_dir = heapq.heappop(pq)
            if g > best_g.get(st, 1e18) + 1e-6:
                continue
            if st in goal_set:
                _, _, _, _, g_vec_st, _ = goal_set[st]
                if prev_dir == (0.0, 0.0) or g_vec_st == (0.0, 0.0) or (prev_dir[0] * g_vec_st[0] + prev_dir[1] * g_vec_st[1]) >= -0.05:
                    found_goal = st
                    break
            expansions += 1
            ly, ix, iy = st
            px, py = self.pt_mm(ix, iy)

            for dx, dy, step_mul, ux, uy in _DIRS_NORM:
                nx_i, ny_i = ix + dx, iy + dy
                if not (1 <= nx_i < self.nx - 1 and 1 <= ny_i < self.ny - 1):
                    continue
                turn_pen = 0.0
                if prev_dir != (0.0, 0.0):
                    dot = prev_dir[0] * ux + prev_dir[1] * uy
                    if dot < -0.05:
                        continue
                    if dot <= 0.5:
                        turn_pen = 0.35
                    elif dot < 0.999:
                        turn_pen = 0.03
                npx, npy = self.pt_mm(nx_i, ny_i)
                k_cur = (net, ly, round(px * 100), round(py * 100))
                if k_cur in self.node_vecs:
                    if strict_angles or parent[st] is None:
                        min_a = 93.0 if len(self.node_vecs[k_cur]) == 1 else 86.0
                    else:
                        min_a = 50.0
                    if not self.angle_ok(net, ly, px, py, ux, uy, min_a):
                        continue
                k_nxt = (net, ly, round(npx * 100), round(npy * 100))
                if k_nxt in self.node_vecs:
                    if strict_angles or (ly, nx_i, ny_i) in goal_set:
                        min_a = 93.0 if len(self.node_vecs[k_nxt]) == 1 else 86.0
                    else:
                        min_a = 50.0
                    if not self.angle_ok(net, ly, npx, npy, -ux, -uy, min_a):
                        continue
                l_pen = 0.0 if (prefer_layer is None or ly == prefer_layer) else 0.15
                ng = g + step_mul * self.grid_mm * (1.0 + l_pen) + turn_pen
                nst = (ly, nx_i, ny_i)
                if nst in goal_set:
                    _, _, _, _, g_vec, _ = goal_set[nst]
                    if g_vec != (0.0, 0.0) and (ux * g_vec[0] + uy * g_vec[1]) < 0.0523:
                        continue
                if ng >= best_g.get(nst, 1e18) - 1e-6:
                    continue
                if not self.seg_ok(net, ly, px, py, npx, npy, hw):
                    continue
                best_g[nst] = ng
                parent[nst] = st
                h = math.hypot(npx - gx, npy - gy)
                heapq.heappush(pq, (ng + h * 1.65, ng, nst, (ux, uy)))

            if eff_allow_vias:
                if self.point_ok(net, ly, px, py, hw, is_via=True):
                    for nl in allowed_layers:
                        if nl == ly:
                            continue
                        ng = g + 4.0
                        nst = (nl, ix, iy)
                        if ng < best_g.get(nst, 1e18) - 1e-6:
                            best_g[nst] = ng
                            parent[nst] = st
                            h = math.hypot(px - gx, py - gy)
                            heapq.heappush(pq, (ng + h * 1.65, ng, nst, (0.0, 0.0)))

        if found_goal is None:
            return False

        chain: list[tuple[str, int, int]] = []
        cur: tuple[str, int, int] | None = found_goal
        while cur is not None:
            chain.append(cur)
            cur = parent[cur]
        chain.reverse()

        sl, six, siy = chain[0]
        spx, spy = self.pt_mm(six, siy)
        s_need_via, sa_used, stub_ls, merge_s = start_meta[chain[0]]
        gl, gix, giy = chain[-1]
        gpx, gpy = self.pt_mm(gix, giy)
        _, g_need_via, ga_used, stub_lg, _, merge_g = goal_set[chain[-1]]

        # True-width merge check: only merge stub into trunk if every stub segment already passed at full trunk hw
        vias_used: list[tuple[float, float]] = []
        if not merge_s:
            pts_s: list[tuple[float, float]] = [(sx, sy)]
            if math.hypot(sa_used[0] - sx, sa_used[1] - sy) > 0.01:
                pts_s.append(sa_used)
            if math.hypot(spx - pts_s[-1][0], spy - pts_s[-1][1]) > 0.01:
                pts_s.append((spx, spy))
            if s_need_via:
                self.commit_polyline(net, stub_ls, pts_s, s_stub_w, vias=[(spx, spy)], role=role)
                vias_used.append((spx, spy))
            elif len(pts_s) >= 2:
                self.commit_polyline(net, sl, pts_s, s_stub_w, role=role)

        run_layer = chain[0][0]
        run_pts: list[tuple[float, float]] = []
        if merge_s:
            run_pts.append((sx, sy))
            if math.hypot(sa_used[0] - sx, sa_used[1] - sy) > 0.01:
                run_pts.append(sa_used)
        run_pts.append(self.pt_mm(chain[0][1], chain[0][2]))

        for idx in range(1, len(chain)):
            cl, cix, ciy = chain[idx]
            cpx, cpy = self.pt_mm(cix, ciy)
            if cl == run_layer:
                run_pts.append((cpx, cpy))
            else:
                self.commit_polyline(net, run_layer, run_pts, width, vias=[(cpx, cpy)], role=role)
                vias_used.append((cpx, cpy))
                run_layer = cl
                run_pts = [(cpx, cpy)]

        if merge_g:
            if math.hypot(ga_used[0] - gpx, ga_used[1] - gpy) > 0.01:
                run_pts.append(ga_used)
            if math.hypot(gx - ga_used[0], gy - ga_used[1]) > 0.01:
                run_pts.append((gx, gy))
        if len(run_pts) >= 2:
            self.commit_polyline(net, run_layer, run_pts, width, role=role)

        if not merge_g:
            pts_g: list[tuple[float, float]] = [(gpx, gpy)]
            if math.hypot(ga_used[0] - gpx, ga_used[1] - gpy) > 0.01:
                pts_g.append(ga_used)
            if math.hypot(gx - pts_g[-1][0], gy - pts_g[-1][1]) > 0.01:
                pts_g.append((gx, gy))
            if g_need_via:
                self.commit_polyline(net, stub_lg, pts_g, g_stub_w, vias=[(gpx, gpy)], role=role)
                vias_used.append((gpx, gpy))
            elif len(pts_g) >= 2:
                self.commit_polyline(net, gl, pts_g, g_stub_w, role=role)

        if gnd_stitch_on_via and vias_used:
            self.pending_stitch.extend(vias_used)
        return True

    def place_gnd_stitch_near(self, vx: float, vy: float) -> tuple[float, float] | None:
        """Place a GND return stitching via within 2.0 mm unless a GND via or PTH GND pad already exists."""
        if not self.allow_vias:
            return None
        gnd_net = self.primary_gnd_net
        # Check existing GND vias and thru_hole GND pads within 1.98 mm (SI-003 compliance)
        for vn, gx0, gy0, _ in self.vias:
            if vn in self.gnd_net_names and math.hypot(vx - gx0, vy - gy0) <= 1.98:
                return None
        for p in self.pads:
            if p["ptype"] == "thru_hole" and p.get("net") in self.gnd_net_names:
                if math.hypot(vx - p["x"], vy - p["y"]) <= 1.98:
                    return None

        best: tuple[float, float] | None = None
        for gstep, deg_step in ((0.2, 15), (0.1, 10)):
            for r in (0.85, 0.95, 1.05, 1.15, 1.25, 1.35, 1.45, 1.55, 1.65, 1.75, 1.85, 1.95):
                for deg in range(0, 360, deg_step):
                    ang = math.radians(deg)
                    gx = _rf(round((vx + r * math.cos(ang)) / gstep) * gstep)
                    gy = _rf(round((vy + r * math.sin(ang)) / gstep) * gstep)
                    if math.hypot(vx - gx, vy - gy) <= 1.98 and self.point_ok(
                        gnd_net, self.layers[0], gx, gy, self.via_radius, is_via=True, stub_mode=True
                    ):
                        best = (gx, gy)
                        break
                if best is not None:
                    break
            if best is not None:
                break

        if best is None:
            return None

        gx, gy = best
        via_layers = [self.layers[0], self.layers[-1]]
        locked = self._should_lock(gnd_net, "stitch")
        self._index_via(gnd_net, gx, gy, self.via_radius)
        self.stitch_vias.append((gx, gy))
        self.new_vias.append(
            {
                "net": gnd_net,
                "at": (gx, gy),
                "size_mm": self.via_size,
                "drill_mm": self.via_drill,
                "layers": via_layers,
                "locked": locked,
                "role": "stitch",
            }
        )
        vnode = {
            "ref": "VIA_STITCH",
            "pnum": "1",
            "ptype": "thru_hole",
            "layers": list(self.layers),
            "net": gnd_net,
            "x_mm": gx,
            "y_mm": gy,
            "x": gx,
            "y": gy,
            "hw": self.via_radius,
            "hh": self.via_radius,
        }
        self.net_pads[gnd_net].append(vnode)
        return (gx, gy)

    def flush_pending_stitch_vias(self) -> int:
        count = 0
        while self.pending_stitch:
            vx, vy = self.pending_stitch.pop(0)
            if self.place_gnd_stitch_near(vx, vy) is not None:
                count += 1
        return count

    def _via_z_len(self) -> float:
        return self.board_thickness_mm

    def net_elec_length(self, net: str) -> tuple[float, int, float]:
        """Compute main-path electrical length (matching audit_si_emc SI-002), falling back to total copper."""
        net_segs = [
            (ly, sx1, sy1, sx2, sy2)
            for ly in self.layers
            for sn, sx1, sy1, sx2, sy2, _ in self.segs[ly]
            if sn == net
        ]
        net_vias = [(vx, vy) for vn, vx, vy, _ in self.vias if vn == net]
        raw_seg = sum(math.hypot(x2 - x1, y2 - y1) for _, x1, y1, x2, y2 in net_segs)
        z_via = self._via_z_len()
        raw_total = raw_seg + len(net_vias) * z_via
        net_pads_orig = [p for p in self.pads if p.get("net") == net]
        if len(net_pads_orig) < 2 or not net_segs:
            return raw_seg, len(net_vias), raw_total

        node_ids: dict[tuple[str, int, int], int] = {}
        node_coords: list[tuple[str, float, float]] = []
        adj: dict[int, list[tuple[int, float]]] = defaultdict(list)

        def _get_node(ly: str, pt: tuple[float, float]) -> int:
            k = (ly, round(pt[0] * 100.0), round(pt[1] * 100.0))
            idx = node_ids.get(k)
            if idx is None:
                idx = len(node_coords)
                node_ids[k] = idx
                node_coords.append((ly, pt[0], pt[1]))
            return idx

        anchors_by_layer: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for ly, x1, y1, x2, y2 in net_segs:
            anchors_by_layer[ly].append((x1, y1))
            anchors_by_layer[ly].append((x2, y2))
        for vx, vy in net_vias:
            for ly in self.layers:
                anchors_by_layer[ly].append((vx, vy))

        for ly, x1, y1, x2, y2 in net_segs:
            dx, dy = x2 - x1, y2 - y1
            L = math.hypot(dx, dy)
            if L < 1e-6:
                continue
            splits: list[tuple[float, tuple[float, float]]] = [(0.0, (x1, y1)), (1.0, (x2, y2))]
            for pt in anchors_by_layer[ly]:
                t = ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / (L * L)
                if 1e-4 < t < 1.0 - 1e-4:
                    if math.hypot(pt[0] - (x1 + t * dx), pt[1] - (y1 + t * dy)) <= 0.05:
                        splits.append((t, pt))
            splits.sort(key=lambda item: item[0])
            pn = _get_node(ly, splits[0][1])
            pp = splits[0][1]
            for _, cp in splits[1:]:
                cn = _get_node(ly, cp)
                if cn != pn:
                    w = math.hypot(cp[0] - pp[0], cp[1] - pp[1])
                    adj[pn].append((cn, w))
                    adj[cn].append((pn, w))
                    pn, pp = cn, cp

        for vx, vy in net_vias:
            same_xy = [idx for idx, (_, nx, ny) in enumerate(node_coords) if math.hypot(nx - vx, ny - vy) <= 0.05]
            for i in range(len(same_xy)):
                for j in range(i + 1, len(same_xy)):
                    adj[same_xy[i]].append((same_xy[j], z_via))
                    adj[same_xy[j]].append((same_xy[i], z_via))

        pad_entries: list[tuple[str, int]] = []
        for p in net_pads_orig:
            best_idx = None
            best_d = 0.25
            for idx, (ly, nx, ny) in enumerate(node_coords):
                if ly not in p["layers"]:
                    continue
                d = math.hypot(nx - p["x"], ny - p["y"])
                if d <= best_d:
                    best_d = d
                    best_idx = idx
            if best_idx is not None:
                pad_entries.append((str(p["ref"]), best_idx))

        if len(pad_entries) < 2:
            return raw_seg, len(net_vias), raw_total
        primary = [pe for pe in pad_entries if not re.match(r"^R\d+", pe[0], re.IGNORECASE)]
        targets = primary if len(primary) >= 2 else pad_entries
        best_path = -1.0
        for i, (_, st_node) in enumerate(targets):
            dists = {st_node: 0.0}
            pq_d = [(0.0, st_node)]
            while pq_d:
                d, u = heapq.heappop(pq_d)
                if d > dists.get(u, 1e18) + 1e-12:
                    continue
                for v, w in adj.get(u, ()):
                    nd = d + w
                    if nd + 1e-12 < dists.get(v, 1e18):
                        dists[v] = nd
                        heapq.heappush(pq_d, (nd, v))
            for j in range(i + 1, len(targets)):
                en = targets[j][1]
                if en in dists and dists[en] > best_path:
                    best_path = dists[en]

        if best_path >= 0.0:
            return raw_seg, len(net_vias), best_path
        return raw_seg, len(net_vias), raw_total

    def _replace_new_segment(
        self,
        net: str,
        layer: str,
        p1: tuple[float, float],
        p2: tuple[float, float],
        new_pts: list[tuple[float, float]],
        width: float,
    ) -> None:
        hw = 0.5 * width
        # Remove matching segment from segs & seg_grid
        removed_seg = None
        kept = []
        for s in self.segs[layer]:
            if removed_seg is None and s[0] == net and (
                (math.hypot(s[1] - p1[0], s[2] - p1[1]) < 1e-3 and math.hypot(s[3] - p2[0], s[4] - p2[1]) < 1e-3)
                or (math.hypot(s[3] - p1[0], s[4] - p1[1]) < 1e-3 and math.hypot(s[1] - p2[0], s[2] - p2[1]) < 1e-3)
            ):
                removed_seg = s
                continue
            kept.append(s)
        self.segs[layer] = kept
        if removed_seg is not None:
            self._remove_seg_from_grid(layer, removed_seg)

        # Remove from new_segments and replace with meandered segments
        replaced_idx = None
        for idx, ns in enumerate(self.new_segments):
            if ns["net"] == net and ns["layer"] == layer and (
                (math.hypot(ns["start"][0] - p1[0], ns["start"][1] - p1[1]) < 1e-3 and math.hypot(ns["end"][0] - p2[0], ns["end"][1] - p2[1]) < 1e-3)
                or (math.hypot(ns["end"][0] - p1[0], ns["end"][1] - p1[1]) < 1e-3 and math.hypot(ns["start"][0] - p2[0], ns["start"][1] - p2[1]) < 1e-3)
            ):
                replaced_idx = idx
                break
        locked = self._should_lock(net, "diff")
        if replaced_idx is not None:
            locked = bool(self.new_segments[replaced_idx].get("locked", locked))
            self.new_segments.pop(replaced_idx)

        for a, b in zip(new_pts, new_pts[1:]):
            if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-4:
                continue
            seg = (net, a[0], a[1], b[0], b[1], hw)
            self.segs[layer].append(seg)
            self._index_seg(layer, seg)
            L = math.hypot(b[0] - a[0], b[1] - a[1])
            if L > 1e-6:
                ux, uy = (b[0] - a[0]) / L, (b[1] - a[1]) / L
                self.node_vecs[(net, layer, round(a[0] * 100), round(a[1] * 100))].append((ux, uy))
                self.node_vecs[(net, layer, round(b[0] * 100), round(b[1] * 100))].append((-ux, -uy))
            self.new_segments.append(
                {
                    "net": net,
                    "layer": layer,
                    "start": a,
                    "end": b,
                    "width_mm": _rf(width),
                    "locked": locked,
                }
            )

    def equalize_diff_pair(self, p_net: str, n_net: str, max_skew_mm: float = 0.5) -> dict[str, Any]:
        """Insert collision-checked 45-degree meander bumps on the shorter side of a differential pair."""
        target_diff = min(0.35, max_skew_mm * 0.70)
        for _ in range(40):
            _, _, lp = self.net_elec_length(p_net)
            _, _, ln = self.net_elec_length(n_net)
            diff = abs(lp - ln)
            if diff <= target_diff:
                break
            short_net = p_net if lp < ln else n_net
            added = False

            cand_routes = [r for r in self.routes_out if r["net"] == short_net and r["layer"] in ("F.Cu", "B.Cu")]
            for r in cand_routes:
                layer = r["layer"]
                pts = r["points_mm"]
                if len(pts) < 2:
                    continue
                width = float(r["width_mm"])
                hw = 0.5 * width
                cand_idxs = sorted(
                    range(len(pts) - 1),
                    key=lambda k: -math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]),
                )
                for i in cand_idxs:
                    x1, y1 = float(pts[i][0]), float(pts[i][1])
                    x2, y2 = float(pts[i + 1][0]), float(pts[i + 1][1])
                    L = math.hypot(x2 - x1, y2 - y1)
                    if L < 0.75:
                        continue
                    ux, uy = (x2 - x1) / L, (y2 - y1) / L
                    is_axis = abs(ux) > 0.999 or abs(uy) > 0.999
                    is_diag = abs(abs(ux) - 0.70710678) < 0.02 and abs(abs(uy) - 0.70710678) < 0.02
                    if not (is_axis or is_diag):
                        continue
                    nx_u, ny_u = -uy, ux
                    flat = 0.15 if L >= 1.20 else 0.08
                    for frac in (0.5, 0.32, 0.68, 0.22, 0.78):
                        edge_room = min(frac, 1.0 - frac) * L
                        max_h_fit = (edge_room - flat - 0.04) * 0.90
                        h_need = min(3.2, diff / 0.8284, max_h_fit)
                        if h_need < 0.14:
                            continue
                        mid_x, mid_y = x1 + (x2 - x1) * frac, y1 + (y2 - y1) * frac
                        for h_try in (h_need, min(h_need * 0.60, 0.85), min(h_need * 0.35, 0.45), 0.25, 0.16):
                            if h_try < 0.14 or h_try > max_h_fit + 1e-6:
                                continue
                            for sign in (1.0, -1.0):
                                pA = (_rf(mid_x - ux * (h_try + flat)), _rf(mid_y - uy * (h_try + flat)))
                                pB = (_rf(mid_x - ux * flat + sign * nx_u * h_try), _rf(mid_y - uy * flat + sign * ny_u * h_try))
                                pC = (_rf(mid_x + ux * flat + sign * nx_u * h_try), _rf(mid_y + uy * flat + sign * ny_u * h_try))
                                pD = (_rf(mid_x + ux * (h_try + flat)), _rf(mid_y + uy * (h_try + flat)))
                                if not (
                                    self.seg_ok(short_net, layer, pA[0], pA[1], pB[0], pB[1], hw)
                                    and self.seg_ok(short_net, layer, pB[0], pB[1], pC[0], pC[1], hw)
                                    and self.seg_ok(short_net, layer, pC[0], pC[1], pD[0], pD[1], hw)
                                ):
                                    continue

                                # Same-net self-clearance check against non-adjacent segments
                                self_ok = True
                                min_bx = min(pA[0], pB[0], pC[0], pD[0])
                                min_by = min(pA[1], pB[1], pC[1], pD[1])
                                max_bx = max(pA[0], pB[0], pC[0], pD[0])
                                max_by = max(pA[1], pB[1], pC[1], pD[1])
                                for sn, sx1, sy1, sx2, sy2, shw in self._near_segs(layer, min_bx, min_by, max_bx, max_by):
                                    if sn != short_net:
                                        continue
                                    if (
                                        (math.hypot(x1 - sx1, y1 - sy1) < 0.05 and math.hypot(x2 - sx2, y2 - sy2) < 0.05)
                                        or (math.hypot(x2 - sx1, y2 - sy1) < 0.05 and math.hypot(x1 - sx2, y1 - sy2) < 0.05)
                                        or math.hypot(x1 - sx1, y1 - sy1) < 0.05
                                        or math.hypot(x1 - sx2, y1 - sy2) < 0.05
                                        or math.hypot(x2 - sx1, y2 - sy1) < 0.05
                                        or math.hypot(x2 - sx2, y2 - sy2) < 0.05
                                    ):
                                        continue
                                    for ba, bb in ((pA, pB), (pB, pC), (pC, pD)):
                                        if segment_to_segment_dist(ba, bb, (sx1, sy1), (sx2, sy2)) < hw + shw + max(0.16, self.base_clearance):
                                            self_ok = False
                                            break
                                    if not self_ok:
                                        break
                                if not self_ok:
                                    continue

                                new_chain = [(x1, y1), pA, pB, pC, pD, (x2, y2)]
                                self._replace_new_segment(short_net, layer, (x1, y1), (x2, y2), new_chain, width)
                                r["points_mm"] = (
                                    pts[: i + 1]
                                    + [list(pA), list(pB), list(pC), list(pD)]
                                    + pts[i + 1 :]
                                )
                                added = True
                                break
                            if added:
                                break
                        if added:
                            break
                    if added:
                        break
                if added:
                    break
            if not added:
                break

        _, _, lp_f = self.net_elec_length(p_net)
        _, _, ln_f = self.net_elec_length(n_net)
        return {
            "p_net": p_net,
            "n_net": n_net,
            "len_p_mm": round(lp_f, 3),
            "len_n_mm": round(ln_f, 3),
            "skew_mm": round(abs(lp_f - ln_f), 3),
            "limit_mm": max_skew_mm,
        }

    def _net_connected_islands(self, net: str, nodes: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Partition `nodes` into already-connected copper islands using existing segments & vias."""
        n_nodes = len(nodes)
        if n_nodes <= 1:
            return [nodes] if nodes else []
        net_segs = [
            (ly, sx1, sy1, sx2, sy2)
            for ly in self.layers
            for sn, sx1, sy1, sx2, sy2, _ in self.segs[ly]
            if sn == net
        ]
        net_vias = [(vx, vy) for vn, vx, vy, _ in self.vias if vn == net]
        if not net_segs and not net_vias:
            return [[node] for node in nodes]

        n_s = len(net_segs)
        n_v = len(net_vias)
        uf = _UnionFind(n_nodes + n_s + n_v)
        off_s = n_nodes
        off_v = n_nodes + n_s
        tol = 0.05

        for pi, pad in enumerate(nodes):
            for si, (ly, x1, y1, x2, y2) in enumerate(net_segs):
                if ly in pad["layers"] and _segment_to_pad_edge_dist((x1, y1), (x2, y2), pad) <= tol:
                    uf.union(pi, off_s + si)
            for vi, (vx, vy) in enumerate(net_vias):
                if _segment_to_pad_edge_dist((vx, vy), (vx, vy), pad) <= tol + self.via_radius:
                    uf.union(pi, off_v + vi)

        for i in range(n_s):
            ly, a1x, a1y, a2x, a2y = net_segs[i]
            for j in range(i + 1, n_s):
                if net_segs[j][0] != ly:
                    continue
                _, b1x, b1y, b2x, b2y = net_segs[j]
                if segment_to_segment_dist((a1x, a1y), (a2x, a2y), (b1x, b1y), (b2x, b2y)) <= tol:
                    uf.union(off_s + i, off_s + j)

        for vi, (vx, vy) in enumerate(net_vias):
            for si, (_, x1, y1, x2, y2) in enumerate(net_segs):
                if point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) <= tol + self.via_radius:
                    uf.union(off_v + vi, off_s + si)
            for vj in range(vi + 1, n_v):
                if math.hypot(vx - net_vias[vj][0], vy - net_vias[vj][1]) <= tol + self.via_size:
                    uf.union(off_v + vi, off_v + vj)

        groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for pi, node in enumerate(nodes):
            groups[uf.find(pi)].append(node)
        return list(groups.values())

    def precluster_intra_component_net(
        self,
        net: str,
        width: float,
        layers: list[str],
        *,
        max_dist_mm: float = 2.5,
        allow_vias: bool = True,
        prefer_layer: str | None = None,
        gnd_stitch: bool = False,
        role: str = "signal",
    ) -> int:
        """Locally bridge same-component, same-net pads (`<= max_dist_mm`) before cross-component MST."""
        nodes = list(self.net_pads.get(net) or [])
        if len(nodes) < 2:
            return 0
        uniq: list[dict[str, Any]] = []
        for p in nodes:
            if not any(math.hypot(p["x"] - q["x"], p["y"] - q["y"]) < 0.05 for q in uniq):
                uniq.append(p)
        if len(uniq) < 2:
            return 0

        bridged = 0
        failed_pairs: set[tuple[int, int]] = set()
        while True:
            islands = self._net_connected_islands(net, uniq)
            if len(islands) <= 1:
                break
            island_of: dict[int, int] = {}
            for idx_isl, isl in enumerate(islands):
                for n_obj in isl:
                    island_of[id(n_obj)] = idx_isl

            best_pair: tuple[dict[str, Any], dict[str, Any], float] | None = None
            for i in range(len(uniq)):
                a = uniq[i]
                ra = str(a.get("ref") or "")
                if (not ra) or id(a) in self.ep_pad_ids or ra.endswith(("_PV", "_FV", "_BV")) or ra.startswith("VIA_"):
                    continue
                for j in range(i + 1, len(uniq)):
                    b = uniq[j]
                    if str(b.get("ref") or "") != ra or id(b) in self.ep_pad_ids:
                        continue
                    if island_of[id(a)] == island_of[id(b)]:
                        continue
                    pair_key = (min(id(a), id(b)), max(id(a), id(b)))
                    if pair_key in failed_pairs:
                        continue
                    d = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
                    if 0.05 < d <= max_dist_mm and (best_pair is None or d < best_pair[2]):
                        best_pair = (a, b, d)

            if best_pair is None:
                break
            a, b, _ = best_pair
            failed_pairs.add((min(id(a), id(b)), max(id(a), id(b))))

            ra = str(a.get("ref") or "")
            no_ep = not (self.fp_ep_info.get(ra) or {}).get("has_ep")
            a_dim = min(float(a.get("size_w_mm", width)), float(a.get("size_h_mm", width))) if a["ptype"] == "smd" else None
            b_dim = min(float(b.get("size_w_mm", width)), float(b.get("size_h_mm", width))) if b["ptype"] == "smd" else None
            same_layers = [ly for ly in layers if ly in a["layers"] and ly in b["layers"]]
            pref = same_layers[0] if same_layers else prefer_layer

            esc_modes = (True, False) if no_ep else (False,)
            ok = False
            for use_inward in esc_modes:
                a_esc = self.pad_escape(a, dist_out=0.45, inward=use_inward) if a["ptype"] == "smd" else (a["x"], a["y"])
                b_esc = self.pad_escape(b, dist_out=0.45, inward=use_inward) if b["ptype"] == "smd" else (b["x"], b["y"])
                ok = self.astar_route(
                    net,
                    (a["x"], a["y"]),
                    (b["x"], b["y"]),
                    width,
                    same_layers or layers,
                    allow_vias=False,
                    prefer_layer=pref,
                    gnd_stitch_on_via=False,
                    start_esc=a_esc,
                    goal_esc=b_esc,
                    start_layers=a["layers"],
                    goal_layers=b["layers"],
                    max_expansions=3000,
                    strict_angles=False,
                    role=role,
                    start_pad_dim=a_dim,
                    goal_pad_dim=b_dim,
                    start_pad=a,
                    goal_pad=b,
                )
                if ok:
                    break
            if (not ok) and allow_vias and self.allow_vias and len(self.signal_layers) > 1:
                a_esc = self.pad_escape(a, dist_out=0.45) if a["ptype"] == "smd" else (a["x"], a["y"])
                b_esc = self.pad_escape(b, dist_out=0.45) if b["ptype"] == "smd" else (b["x"], b["y"])
                ok = self.astar_route(
                    net,
                    (a["x"], a["y"]),
                    (b["x"], b["y"]),
                    width,
                    self.signal_layers,
                    allow_vias=True,
                    prefer_layer=pref or self.signal_layers[0],
                    gnd_stitch_on_via=gnd_stitch,
                    start_esc=a_esc,
                    goal_esc=b_esc,
                    start_layers=a["layers"],
                    goal_layers=b["layers"],
                    max_expansions=4000,
                    strict_angles=False,
                    role=role,
                    start_pad_dim=a_dim,
                    goal_pad_dim=b_dim,
                    start_pad=a,
                    goal_pad=b,
                )
            if ok:
                bridged += 1
        return bridged

    def route_net_mst(
        self,
        net: str,
        width: float,
        layers: list[str],
        *,
        allow_vias: bool = True,
        prefer_layer: str | None = None,
        gnd_stitch: bool = False,
        fallback_vias: bool = False,
        role: str = "signal",
    ) -> bool:
        self.precluster_intra_component_net(
            net,
            width,
            layers,
            allow_vias=allow_vias or fallback_vias,
            prefer_layer=prefer_layer,
            gnd_stitch=gnd_stitch,
            role=role,
        )
        nodes = list(self.net_pads.get(net) or [])
        if len(nodes) < 2:
            return True
        uniq: list[dict[str, Any]] = []
        for p in nodes:
            if not any(math.hypot(p["x"] - q["x"], p["y"] - q["y"]) < 0.05 for q in uniq):
                uniq.append(p)
        if len(uniq) < 2:
            return True

        islands = self._net_connected_islands(net, uniq)
        if len(islands) <= 1:
            return True

        connected = list(islands[0])
        rem_islands = list(islands[1:])
        ok_all = True
        use_strict = (
            is_gnd_name(net)
            or ("POWER" in {c.upper() for c in self.rules.net_classes(net)})
            or (net in self.hs_nets)
            or (net in self.diff_net_to_pair)
        )

        def _try_pair(c_node: dict[str, Any], r_node: dict[str, Any], exp_cap: int | None = None) -> bool:
            c_esc = self.pad_escape(c_node, dist_out=0.50) if c_node["ptype"] == "smd" else (c_node["x"], c_node["y"])
            r_esc = self.pad_escape(r_node, dist_out=0.50) if r_node["ptype"] == "smd" else (r_node["x"], r_node["y"])
            c_dim = min(float(c_node.get("size_w_mm", width)), float(c_node.get("size_h_mm", width))) if c_node["ptype"] == "smd" else None
            r_dim = min(float(r_node.get("size_w_mm", width)), float(r_node.get("size_h_mm", width))) if r_node["ptype"] == "smd" else None
            ok_p = self.astar_route(
                net,
                (c_node["x"], c_node["y"]),
                (r_node["x"], r_node["y"]),
                width,
                layers,
                allow_vias=allow_vias,
                prefer_layer=prefer_layer,
                gnd_stitch_on_via=gnd_stitch,
                start_esc=c_esc,
                goal_esc=r_esc,
                start_layers=c_node["layers"],
                goal_layers=r_node["layers"],
                max_expansions=exp_cap,
                strict_angles=use_strict,
                role=role,
                start_pad_dim=c_dim,
                goal_pad_dim=r_dim,
                start_pad=c_node,
                goal_pad=r_node,
            )
            if use_strict and not ok_p:
                ok_p = self.astar_route(
                    net,
                    (c_node["x"], c_node["y"]),
                    (r_node["x"], r_node["y"]),
                    width,
                    layers,
                    allow_vias=allow_vias,
                    prefer_layer=prefer_layer,
                    gnd_stitch_on_via=gnd_stitch,
                    start_esc=c_esc,
                    goal_esc=r_esc,
                    start_layers=c_node["layers"],
                    goal_layers=r_node["layers"],
                    max_expansions=exp_cap,
                    strict_angles=False,
                    role=role,
                    start_pad_dim=c_dim,
                    goal_pad_dim=r_dim,
                    start_pad=c_node,
                    goal_pad=r_node,
                )
            if (
                not ok_p
                and fallback_vias
                and self.allow_vias
                and len(self.signal_layers) > 1
                and ((not allow_vias) or (set(layers) != set(self.signal_layers)))
            ):
                ok_p = self.astar_route(
                    net,
                    (c_node["x"], c_node["y"]),
                    (r_node["x"], r_node["y"]),
                    width,
                    self.signal_layers,
                    allow_vias=True,
                    prefer_layer=self.signal_layers[0],
                    gnd_stitch_on_via=True,
                    start_esc=c_esc,
                    goal_esc=r_esc,
                    start_layers=c_node["layers"],
                    goal_layers=r_node["layers"],
                    max_expansions=exp_cap,
                    strict_angles=False,
                    role=role,
                    start_pad_dim=c_dim,
                    goal_pad_dim=r_dim,
                    start_pad=c_node,
                    goal_pad=r_node,
                )
            return ok_p

        while rem_islands:
            best_pair: tuple[dict[str, Any], dict[str, Any], int] | None = None
            best_d = 1e18
            for isl_idx, isl in enumerate(rem_islands):
                for c in connected:
                    for r in isl:
                        d = math.hypot(c["x"] - r["x"], c["y"] - r["y"])
                        if d < best_d:
                            best_d = d
                            best_pair = (c, r, isl_idx)
            assert best_pair is not None
            c, r, isl_idx = best_pair
            cand_pairs = sorted(
                ((math.hypot(ca["x"] - ra["x"], ca["y"] - ra["y"]), ca, ra) for ca in connected for ra in rem_islands[isl_idx]),
                key=lambda item: item[0],
            )
            ok = False
            for idx_p, (_, ca, ra) in enumerate(cand_pairs[:3]):
                if _try_pair(ca, ra, exp_cap=(None if idx_p == 0 else 4500)):
                    ok = True
                    break
            if not ok:
                ok_all = False
                self.failed_connections.append(
                    {
                        "net": net,
                        "from": f"{c.get('ref', '')}.{c.get('pnum', '')}",
                        "to": f"{r.get('ref', '')}.{r.get('pnum', '')}",
                    }
                )
            connected.extend(rem_islands.pop(isl_idx))
        return ok_all

    def chamfer_hs_90deg_junctions(self) -> int:
        """Collision-checked 45-degree local chamfer on post-A* 90-deg HS/diff junctions (SI-001)."""
        if not self.new_segments:
            return 0
        hs_and_diff = self.hs_nets | set(self.diff_net_to_pair.keys())
        protected_pts: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for p in self.pads:
            if p.get("net"):
                protected_pts[p["net"]].append((p["x"], p["y"]))
        for vn, vx, vy, _ in self.vias:
            if vn:
                protected_pts[vn].append((vx, vy))

        # Index initial seg tuples in self.segs so spatial grid stays synchronized if we shorten segments
        seg_tuple_by_idx: dict[int, tuple] = {}
        for idx, s in enumerate(self.new_segments):
            ly = s["layer"]
            hw = 0.5 * s["width_mm"]
            tup = (s["net"], s["start"][0], s["start"][1], s["end"][0], s["end"][1], hw)
            for candidate in self.segs.get(ly, ()):
                if candidate == tup:
                    seg_tuple_by_idx[idx] = candidate
                    break

        chamfered = 0
        adj: dict[tuple[str, str, int, int], list[tuple[int, bool]]] = defaultdict(list)
        for idx, s in enumerate(self.new_segments):
            net, ly = s["net"], s["layer"]
            a, b = s["start"], s["end"]
            adj[(net, ly, round(a[0] * 100), round(a[1] * 100))].append((idx, True))
            adj[(net, ly, round(b[0] * 100), round(b[1] * 100))].append((idx, False))

        done_vertices: set[tuple[str, str, int, int]] = set()
        for vkey, inc in list(adj.items()):
            if vkey in done_vertices or len(inc) != 2:
                continue
            done_vertices.add(vkey)
            (i1, start1), (i2, start2) = inc
            s1 = self.new_segments[i1]
            s2 = self.new_segments[i2]
            net, layer = s1["net"], s1["layer"]
            bx, by = s1["start"] if start1 else s1["end"]
            if any(math.hypot(bx - px, by - py) <= 0.05 for px, py in protected_pts.get(net, ())):
                continue

            ax, ay = s1["end"] if start1 else s1["start"]
            cx, cy = s2["end"] if start2 else s2["start"]
            v1x, v1y = ax - bx, ay - by
            v2x, v2y = cx - bx, cy - by
            l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if l1 < 0.12 or l2 < 0.12:
                continue
            ang_deg = math.degrees(math.acos(max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))))
            limit_deg = 95.0 if net in hs_and_diff else 86.0
            if ang_deg > limit_deg:
                continue

            w_chamfer = min(s1["width_mm"], s2["width_mm"])
            hw_c = 0.5 * w_chamfer
            hw_max = 0.5 * max(s1["width_mm"], s2["width_mm"])
            max_d = 0.44 * min(l1, l2)
            for d in (0.28, 0.20, 0.14, 0.09, 0.06, 0.04):
                if d > max_d:
                    continue
                p1 = (_rf(bx + v1x * d / l1), _rf(by + v1y * d / l1))
                p2 = (_rf(bx + v2x * d / l2), _rf(by + v2y * d / l2))
                if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) < 0.05:
                    continue
                if not self.seg_ok(net, layer, p1[0], p1[1], p2[0], p2[1], hw_c, stub_mode=(l1 < 1.2 or l2 < 1.2)):
                    continue

                # Verify no same-net non-adjacent segment collision
                self_ok = True
                old1 = seg_tuple_by_idx.get(i1)
                old2 = seg_tuple_by_idx.get(i2)
                for seg_item in self._near_segs(layer, min(p1[0], p2[0]), min(p1[1], p2[1]), max(p1[0], p2[0]), max(p1[1], p2[1])):
                    if seg_item is old1 or seg_item is old2:
                        continue
                    sn, sx1, sy1, sx2, sy2, shw = seg_item
                    if sn != net:
                        continue
                    if any(
                        math.hypot(qx - px, qy - py) < 0.05
                        for qx, qy in ((ax, ay), (bx, by), (cx, cy))
                        for px, py in ((sx1, sy1), (sx2, sy2))
                    ):
                        continue
                    if segment_to_segment_dist(p1, p2, (sx1, sy1), (sx2, sy2)) < hw_max + shw + max(0.15, self.base_clearance):
                        self_ok = False
                        break
                if not self_ok:
                    continue

                # Apply chamfer: shorten s1 & s2 to p1 / p2 and append chamfer segment p1 -> p2
                if old1 is not None:
                    self._remove_seg_from_grid(layer, old1)
                    try:
                        self.segs[layer].remove(old1)
                    except ValueError:
                        pass
                if old2 is not None:
                    self._remove_seg_from_grid(layer, old2)
                    try:
                        self.segs[layer].remove(old2)
                    except ValueError:
                        pass

                s1["start" if start1 else "end"] = p1
                s2["start" if start2 else "end"] = p2
                new1 = (net, s1["start"][0], s1["start"][1], s1["end"][0], s1["end"][1], 0.5 * s1["width_mm"])
                new2 = (net, s2["start"][0], s2["start"][1], s2["end"][0], s2["end"][1], 0.5 * s2["width_mm"])
                self.segs[layer].extend((new1, new2))
                self._index_seg(layer, new1)
                self._index_seg(layer, new2)
                seg_tuple_by_idx[i1] = new1
                seg_tuple_by_idx[i2] = new2

                chamfer_seg = (net, p1[0], p1[1], p2[0], p2[1], hw_c)
                self.segs[layer].append(chamfer_seg)
                self._index_seg(layer, chamfer_seg)
                self.new_segments.append(
                    {
                        "net": net,
                        "layer": layer,
                        "start": p1,
                        "end": p2,
                        "width_mm": _rf(w_chamfer),
                        "locked": bool(s1.get("locked") or s2.get("locked")),
                    }
                )
                chamfered += 1
                break
        return chamfered

    def emit_to_pcb_ast(self) -> tuple[int, int]:
        """Append all newly created segments and vias to `self.pcb_root`."""
        seg_count = 0
        via_count = 0
        for s in self.new_segments:
            nid = self.name_to_id.get(s["net"], 0)
            self.pcb_root.append(
                make_segment_node(
                    s["start"],
                    s["end"],
                    s["width_mm"],
                    s["layer"],
                    nid,
                    locked=bool(s.get("locked", False)),
                )
            )
            seg_count += 1
        for v in self.new_vias:
            nid = self.name_to_id.get(v["net"], 0)
            self.pcb_root.append(
                make_via_node(
                    v["at"],
                    v["size_mm"],
                    v["drill_mm"],
                    v["layers"],
                    nid,
                    locked=bool(v.get("locked", False)),
                )
            )
            via_count += 1
        return seg_count, via_count


def _net_hpwl(pads: list[dict[str, Any]]) -> float:
    if len(pads) < 2:
        return 0.0
    xs = [float(p["x"]) for p in pads]
    ys = [float(p["y"]) for p in pads]
    return (max(xs) - min(xs)) + (max(ys) - min(ys))


def route_pcb_astar(
    pcb_root: list,
    rules: RoutingRules,
    *,
    contract: dict[str, Any] | None = None,
    grid_mm: float | None = None,
    lock_mode: str = "none",
    forbid_diff_vias: bool = False,
    skip_plane_trunks: bool = True,
    max_expansions: int | None = None,
    allowed_layers: list[str] | None = None,
    allow_vias: bool | None = None,
    target_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Run the full data-driven 3-tuple A* routing pipeline on a KiCad PCB AST."""
    router = BoardRouter(
        pcb_root,
        rules,
        contract=contract,
        grid_mm=grid_mm,
        lock_mode=lock_mode,
        forbid_diff_vias=forbid_diff_vias,
        skip_plane_trunks=skip_plane_trunks,
        max_expansions=max_expansions,
        allowed_layers=allowed_layers,
        allow_vias=allow_vias,
    )

    is_recovery_mode = target_nets is not None
    if not is_recovery_mode:
        router.run_close_pad_deduplication(threshold_mm=0.15)
        router.drop_plane_vias()
        router.fanout_belly_power_pads()
        router.fanout_fine_pitch_pads()

    default_layer = rules.default_signal_layer()
    if default_layer not in router.signal_layers:
        default_layer = router.signal_layers[0]

    sig_layers = [default_layer] + [ly for ly in router.signal_layers if ly != default_layer]

    # Classify nets into ordered routing tiers
    rf_clk_nets: list[str] = []
    spi_nets: list[str] = []
    low_speed_nets: list[str] = []
    power_nets: list[str] = []
    gnd_nets: list[str] = []

    candidate_nets = sorted(target_nets) if target_nets is not None else sorted(router.net_pads.keys())
    diff_nets_set = set(router.diff_net_to_pair.keys())

    for net in candidate_nets:
        if len(router.net_pads.get(net) or ()) < 2:
            continue
        if net in diff_nets_set:
            continue
        ncs = {c.upper() for c in rules.net_classes(net)}
        if is_gnd_name(net):
            gnd_nets.append(net)
        elif "POWER" in ncs:
            power_nets.append(net)
        elif "RF_50" in ncs or "HS_CLK" in ncs:
            rf_clk_nets.append(net)
        elif "SPI" in ncs:
            spi_nets.append(net)
        else:
            low_speed_nets.append(net)

    low_speed_nets.sort(key=lambda n: (_net_hpwl(router.net_pads[n]), n))

    # Tier 1: RF_50 & HS_CLK
    for net in rf_clk_nets:
        w = router.net_track_width(net)
        ncs = {c.upper() for c in rules.net_classes(net)}
        is_rf = "RF_50" in ncs
        router.route_net_mst(
            net,
            w,
            [default_layer] if (is_rf or not router.allow_vias) else sig_layers,
            allow_vias=(not is_rf) and router.allow_vias,
            prefer_layer=default_layer,
            gnd_stitch=True,
            fallback_vias=(not is_rf) and router.allow_vias,
            role="hs",
        )
    if not is_recovery_mode:
        router.flush_pending_stitch_vias()

    # Tier 2: Differential pairs + intra-component pre-clustering BEFORE cross-component trunks + meander equalization
    diff_reports: list[dict[str, Any]] = []
    for base, sides in sorted(router.diff_pairs.items()):
        p_net, n_net = sides["P"], sides["N"]
        if target_nets is not None and p_net not in target_nets and n_net not in target_nets:
            continue
        w_diff = max(router.net_track_width(p_net), router.net_track_width(n_net))
        diff_allow_vias = router.allow_vias and (not router.forbid_diff_vias)
        for dnet in (p_net, n_net):
            if len(router.net_pads.get(dnet) or ()) >= 2:
                router.precluster_intra_component_net(
                    dnet,
                    w_diff,
                    [default_layer] if router.allow_vias else sig_layers,
                    allow_vias=diff_allow_vias,
                    prefer_layer=default_layer,
                    gnd_stitch=diff_allow_vias,
                    role="diff",
                )
        for dnet in (p_net, n_net):
            if len(router.net_pads.get(dnet) or ()) >= 2:
                router.route_net_mst(
                    dnet,
                    w_diff,
                    [default_layer] if router.allow_vias else sig_layers,
                    allow_vias=False,
                    prefer_layer=default_layer,
                    gnd_stitch=diff_allow_vias,
                    fallback_vias=diff_allow_vias,
                    role="diff",
                )
        if len(router.net_pads.get(p_net) or ()) >= 2 or len(router.net_pads.get(n_net) or ()) >= 2:
            eq_res = router.equalize_diff_pair(p_net, n_net, max_skew_mm=router.diff_skew_limits.get(base, 0.5))
            eq_res["pair"] = base
            diff_reports.append(eq_res)
    if not is_recovery_mode:
        router.flush_pending_stitch_vias()

    # Tier 3: SPI / remaining high-speed nets
    for net in spi_nets:
        w = router.net_track_width(net)
        pref = "B.Cu" if ("B.Cu" in sig_layers and router.allow_vias and len(sig_layers) > 1) else default_layer
        router.route_net_mst(
            net,
            w,
            sig_layers,
            allow_vias=router.allow_vias,
            prefer_layer=pref,
            gnd_stitch=True,
            fallback_vias=router.allow_vias,
            role="hs",
        )

    # Flush SI-003 GND return stitching vias BEFORE low-speed & power routing (User Adjustment #1)
    if not is_recovery_mode:
        router.flush_pending_stitch_vias()

    # Tier 4: General low-speed signals
    for net in low_speed_nets:
        w = router.net_track_width(net)
        is_hs = net in router.hs_nets
        router.route_net_mst(
            net,
            w,
            sig_layers,
            allow_vias=router.allow_vias,
            prefer_layer=default_layer,
            gnd_stitch=is_hs,
            fallback_vias=router.allow_vias,
            role="hs" if is_hs else "signal",
        )

    # Defensive flush if any low-speed HS-keyword net created vias
    if not is_recovery_mode:
        router.flush_pending_stitch_vias()

    # Tier 5: Non-plane power & GND (skipping nets fully covered by filled inner planes unless recovery/forced)
    for net in power_nets + gnd_nets:
        if (target_nets is None) and (net in router.plane_nets_via_only):
            continue
        w = router.net_track_width(net)
        pours = router.pours_by_net.get(net) or []
        inner_pour_layers = [str(pr["layer"]) for pr in pours if pr.get("layer") in router.plane_layers]
        if inner_pour_layers and router.allow_vias:
            route_layers = inner_pour_layers + [ly for ly in sig_layers if ly not in inner_pour_layers]
            pref_l = inner_pour_layers[0]
        else:
            route_layers = sig_layers
            pref_l = default_layer
        router.route_net_mst(
            net,
            w,
            route_layers,
            allow_vias=router.allow_vias,
            prefer_layer=pref_l,
            gnd_stitch=False,
            fallback_vias=router.allow_vias,
            role="power",
        )

    chamfered_cnt = router.chamfer_hs_90deg_junctions()
    seg_added, via_added = router.emit_to_pcb_ast()

    return {
        "status": "passed" if not router.failed_connections else "partial",
        "grid_mm": router.grid_mm,
        "layers_used": list(router.layers),
        "signal_layers": list(router.signal_layers),
        "allow_vias": router.allow_vias,
        "lock_mode": router.lock_mode,
        "segments_added": seg_added,
        "vias_added": via_added,
        "close_pad_clusters_merged": len(router.close_pad_clusters),
        "adjacent_shared_bridges": router.adjacent_shared_bridges,
        "belly_vias_placed": len(router.belly_vias),
        "hs_junctions_chamfered": chamfered_cnt,
        "fine_pitch_packages": sorted(router.fine_pitch_refs),
        "ep_packages": sorted(ref for ref, info in router.fp_ep_info.items() if info.get("has_ep")),
        "fanout_vias_placed": len(router.fanout_vias),
        "gnd_stitch_vias_placed": len(router.stitch_vias),
        "plane_nets_via_only": sorted(router.plane_nets_via_only),
        "diff_pairs": diff_reports,
        "failed_connections": router.failed_connections,
    }


__all__ = [
    "BoardRouter",
    "deduplicate_close_pads",
    "detect_exposed_pad",
    "route_pcb_astar",
]
