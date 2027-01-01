"""Generic data-driven 3-tuple A* PCB router with EP-aware fanout, SI-003 stitching, and SI-002 meandering (stdlib only)."""

from __future__ import annotations

import fnmatch
import heapq
import math
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from typing import Any

if __package__ == "scripts._routing":
    from .._scaffold.netclasses import (
        DEFAULT_HYBRID_LOCK_CLASSES as _DEFAULT_HYBRID_LOCK_CLASSES,
        DIFF_PAIR_NETCLASSES as _DIFF_CLASSES,
        DIFF_SKEW_DEFAULT_BY_NETCLASS as _DIFF_SKEW_DEFAULT,
        HS_RETURN_VIA_NETCLASSES as _HS_RETURN_CLASSES,
    )
    from .._sexp import find_all_sub, find_sub, is_gnd_name, parse_xy, resolve_net_name
    from .._placement.geometry import _segment_intersects_box_liang_barsky
    from .common import (
        RoutingRules,
        _pad_matches_layer,
        _segment_to_pad_edge_dist,
        detect_bga_vip_via_clearance,
        detect_pad_fanout_clearance,
        extract_pcb_pours,
        extract_routing_context,
        make_segment_node,
        make_via_node,
        point_hits_keepout,
        point_to_segment_dist,
        segment_hits_keepout,
        segment_to_segment_dist,
    )
else:
    from _scaffold.netclasses import (
        DEFAULT_HYBRID_LOCK_CLASSES as _DEFAULT_HYBRID_LOCK_CLASSES,
        DIFF_PAIR_NETCLASSES as _DIFF_CLASSES,
        DIFF_SKEW_DEFAULT_BY_NETCLASS as _DIFF_SKEW_DEFAULT,
        HS_RETURN_VIA_NETCLASSES as _HS_RETURN_CLASSES,
    )
    from _sexp import find_all_sub, find_sub, is_gnd_name, parse_xy, resolve_net_name
    from _placement.geometry import _segment_intersects_box_liang_barsky
    from _routing.common import (
        RoutingRules,
        _pad_matches_layer,
        _segment_to_pad_edge_dist,
        detect_bga_vip_via_clearance,
        detect_pad_fanout_clearance,
        extract_pcb_pours,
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


_NON_ROUTABLE_NET_NAMES = frozenset({"", "<no net>", "no net", "(no net)", "unconnected"})


def _is_routable_net(net_name: Any) -> bool:
    s = str(net_name or "").strip()
    return bool(s) and s.lower() not in _NON_ROUTABLE_NET_NAMES


def _is_routable_pad(pad: dict[str, Any]) -> bool:
    if pad.get("is_npth"):
        return False
    if str(pad.get("type") or pad.get("ptype") or "").lower() == "np_thru_hole":
        return False
    return _is_routable_net(pad.get("net"))


_MIN_MEANDER_AMP_MM = 0.40


def _is_octilinear_seg(
    a: tuple[float, float],
    b: tuple[float, float],
    tol_deg: float = 0.75,
) -> bool:
    """Return True if segment `a->b` is degenerate or aligned within `tol_deg` of 0/45/90 deg."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if math.hypot(dx, dy) <= 1e-4:
        return True
    ang = math.degrees(math.atan2(dy, dx)) % 45.0
    return min(ang, 45.0 - ang) <= tol_deg


def _octilinear_shortcuts(
    a: tuple[float, float],
    b: tuple[float, float],
    *,
    prefer_ortho_first: bool = True,
    exit_dir: tuple[float, float] | None = None,
) -> list[list[tuple[float, float]]]:
    """Return candidate 0- or 1-elbow octilinear (0/45/90 deg) point chains from `a` to `b`."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    if math.hypot(dx, dy) <= 1e-4 or _is_octilinear_seg(a, b, tol_deg=0.25):
        return [[]]
    adx, ady = abs(dx), abs(dy)
    d_diag = min(adx, ady)
    sx = 1.0 if dx > 0 else -1.0
    sy = 1.0 if dy > 0 else -1.0
    mid_diag = (_rf(a[0] + sx * d_diag), _rf(a[1] + sy * d_diag))
    mid_ortho = (_rf(b[0] - sx * d_diag), _rf(b[1] - sy * d_diag))
    if exit_dir is not None and math.hypot(exit_dir[0], exit_dir[1]) > 1e-6:
        ex, ey = exit_dir
        ne = math.hypot(ex, ey)
        ex, ey = ex / ne, ey / ne
        v_o = (mid_ortho[0] - a[0], mid_ortho[1] - a[1])
        lo = math.hypot(v_o[0], v_o[1])
        v_d = (mid_diag[0] - a[0], mid_diag[1] - a[1])
        ld = math.hypot(v_d[0], v_d[1])
        dot_o = (v_o[0] * ex + v_o[1] * ey) / lo if lo > 1e-6 else -2.0
        dot_d = (v_d[0] * ex + v_d[1] * ey) / ld if ld > 1e-6 else -2.0
        if dot_o >= dot_d - 1e-6:
            return [[mid_ortho], [mid_diag]]
        return [[mid_diag], [mid_ortho]]
    return [[mid_ortho], [mid_diag]] if prefer_ortho_first else [[mid_diag], [mid_ortho]]


@dataclass(frozen=True)
class RoutingHyperParams:
    """Tunable hyperparameters for the built-in 3-tuple A* PCB router (stdlib only)."""

    turn_pen_45: float = 0.22
    via_cost: float = 4.0
    heuristic_weight: float = 1.38
    corridor_penalty: float = 2.5
    history_cost_step: float = 0.40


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


_HS_KEYWORDS = (
    "CLK", "SCK", "SCLK", "SPI", "QSPI", "USB", "D+", "D-", "DP", "DM",
    "MOSI", "MISO", "ETH", "TMDS", "LVDS", "CAN", "MIPI", "TX", "RX", "RF", "ANT",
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
    can_candidates: dict[str, dict[str, str]] = defaultdict(dict)
    for name in sorted(str(n) for n in net_names if str(n).strip()):
        m = re.match(r"^(.*?)(?:(_)(P|N)|([+-])|(P|N))$", name, re.IGNORECASE)
        if m:
            base = m.group(1)
            if base:
                explicit_sep = bool(m.group(2) or m.group(4))
                pol = (m.group(3) or m.group(4) or m.group(5)).upper()
                pol_norm = "P" if pol in ("P", "+") else "N"
                candidates[base][pol_norm] = name
                has_sep[base] = has_sep.get(base, False) or explicit_sep
                continue
        mc = re.match(r"^(.*?)(?:(_)(H|L)|(H|L))$", name, re.IGNORECASE)
        if mc and mc.group(1):
            c_base = mc.group(1)
            if mc.group(2) or "CAN" in c_base.upper():
                pol = (mc.group(3) or mc.group(4)).upper()
                can_candidates[c_base]["P" if pol == "H" else "N"] = name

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
    if has_explicit_nc:
        for base, sides in can_candidates.items():
            if "P" not in sides or "N" not in sides or base in pairs:
                continue
            cls_p = {c.upper() for c in rules.net_classes(sides["P"])}
            cls_n = {c.upper() for c in rules.net_classes(sides["N"])}
            if "CAN_DIFF" in cls_p or "CAN_DIFF" in cls_n:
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


_detect_pad_fanout_clearance = detect_pad_fanout_clearance


def _point_in_poly(px: float, py: float, poly: list[tuple[float, float]]) -> bool:
    n = len(poly)
    if n < 3:
        return False
    inside = False
    x0, y0 = poly[-1]
    for i in range(n):
        x1, y1 = poly[i]
        if ((y1 > py) != (y0 > py)) and (px < (x0 - x1) * (py - y1) / (y0 - y1) + x1):
            inside = not inside
        x0, y0 = x1, y1
    return inside


def _min_poly_edge_dist(px: float, py: float, poly: list[tuple[float, float]]) -> float:
    n = len(poly)
    best = 1e18
    for i in range(n):
        d = point_to_segment_dist((px, py), poly[i], poly[(i + 1) % n])
        if d < best:
            best = d
    return best


def _seg_intersects_poly_inset(
    x1: float, y1: float, x2: float, y2: float, poly: list[tuple[float, float]], inset: float = 0.03
) -> bool:
    dx, dy = x2 - x1, y2 - y1
    if math.hypot(dx, dy) <= 1e-6:
        return _point_in_poly(x1, y1, poly) and _min_poly_edge_dist(x1, y1, poly) >= inset
    ts: list[float] = [0.0, 1.0]
    n = len(poly)
    for i in range(n):
        ax, ay = poly[i]
        bx, by = poly[(i + 1) % n]
        ex, ey = bx - ax, by - ay
        denom = dx * ey - dy * ex
        if abs(denom) <= 1e-12:
            continue
        qpx, qpy = ax - x1, ay - y1
        t = (qpx * ey - qpy * ex) / denom
        u = (qpx * dy - qpy * dx) / denom
        if 0.0 < t < 1.0 and -1e-9 <= u <= 1.0 + 1e-9:
            ts.append(t)
    ts.sort()
    uniq_ts: list[float] = [ts[0]]
    for t in ts[1:]:
        if t - uniq_ts[-1] > 1e-9:
            uniq_ts.append(t)
    for ta, tb in zip(uniq_ts, uniq_ts[1:]):
        tm = 0.5 * (ta + tb)
        if not (
            _point_in_poly(x1 + tm * dx, y1 + tm * dy, poly)
            or (len(uniq_ts) == 2 and (_point_in_poly(x1, y1, poly) or _point_in_poly(x2, y2, poly)))
        ):
            continue
        for tsamp in (ta, 0.75 * ta + 0.25 * tb, tm, 0.25 * ta + 0.75 * tb, tb):
            sx, sy = x1 + tsamp * dx, y1 + tsamp * dy
            if _point_in_poly(sx, sy, poly) and _min_poly_edge_dist(sx, sy, poly) >= inset:
                return True
    return False


def _detect_power_neckdown_width(rules: RoutingRules) -> float | None:
    """Detect outer-layer courtyard POWER neckdown min width (mm) from DRU rules if present."""
    vals: list[float] = []
    for rule in (rules.dru_data or {}).get("rules") or ():
        cond = str(rule.get("condition") or "")
        if "intersectsCourtyard" not in cond:
            continue
        tw = (rule.get("constraints") or {}).get("track_width") or {}
        v = tw.get("min") if tw.get("min") is not None else tw.get("opt")
        if v is not None and float(v) > 0.0:
            vals.append(float(v))
    return min(vals) if vals else None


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
    for nc in ("TMDS_DIFF", "LVDS", "ETH_DIFF", "USB_DIFF", "CAN_DIFF", "DIFF_PAIR"):
        if nc in classes:
            return _DIFF_SKEW_DEFAULT[nc]
    up = base.upper()
    if up.startswith("TMDS"):
        return _DIFF_SKEW_DEFAULT["TMDS_DIFF"]
    if up.startswith("LVDS"):
        return _DIFF_SKEW_DEFAULT["LVDS"]
    if up.startswith("ETH") or "RGMII" in up or "MDI" in up:
        return _DIFF_SKEW_DEFAULT["ETH_DIFF"]
    if up.startswith("USB"):
        return _DIFF_SKEW_DEFAULT["USB_DIFF"]
    if up.startswith("CAN"):
        return _DIFF_SKEW_DEFAULT["CAN_DIFF"]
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


def _free_belly_bounds(has_ep, interior_cands, periph_cands, pads, cx, cy):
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
    return has_belly_room, belly_bbox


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

    has_belly_room, belly_bbox = _free_belly_bounds(has_ep, interior_cands, periph_cands, pads, cx, cy)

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
        if not _is_routable_pad(p):
            passthrough.append(p)
            continue
        by_key[(str(p.get("ref") or ""), str(p["net"]).strip())].append(p)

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
                        pa = (_rf(float(a["x_mm"])), _rf(float(a["y_mm"])))
                        pb = (_rf(float(b["x_mm"])), _rf(float(b["y_mm"])))
                        mids = _octilinear_shortcuts(pa, pb)[0]
                        bridge_polylines.append([pa, *mids, pb])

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


_STATIC_FREE = 0
_STATIC_HARD_BLOCKED = 1
_STATIC_PAD_OWNER = 2
_STATIC_NEEDS_EXACT = 3


@dataclass(slots=True)
class _SearchGrid:
    """Per-route cost, obstacle and predecessor tables shared during A* expansion."""

    allowed_layers_t: tuple[str, ...]
    parent_arr: list[list[int]]
    best_g_arr: list[list[float]]
    goal_by_li: list[dict[int, tuple]]
    pq: list[tuple]
    tgrids: list[tuple[bytearray, list[int]]]
    other_li_all: list[tuple[int, ...]]
    has_nvec_by_li: list[bool]
    step_factor_by_li: list[float]
    corr_on_by_li: list[bool]
    comp_rate_by_li: list[dict[int, float]]
    corr_rate_by_li: list[dict[int, float]]
    vgrid: bytearray | None
    via_ok_cache: dict[int, bool]
    nidx: int
    pidx: int
    gx: float
    gy: float
    h_weight: float
    hw: float
    total_cells: int
    net: str
    companion_field: dict | None
    same_layer_lg: bool = False


class BoardRouter:
    """Data-driven 3-tuple `(layer, ix, iy)` A* router with flat 2x2mm spatial hashing & static obstacle raster."""

    def _init_board_geometry(self):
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

    def _init_keepouts_and_planes(self, pcb_root, contract):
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

        # Copper pours (for inner-layer plane detection, including auto_island placeholders)
        self.pours_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.plane_layers: set[str] = set()
        self._foreign_plane_polys: dict[str, list[tuple[str, list[tuple[float, float]], tuple[float, float, float, float]]]] = defaultdict(list)
        self.measured_plane_islands: dict[str, list[list[str]]] = {}
        for _, pour_meta in extract_pcb_pours(pcb_root, self.id_to_name):
            p_net = str(pour_meta.get("net") or "").strip()
            p_layer = str(pour_meta.get("layer") or "").strip()
            if _is_routable_net(p_net) and p_layer in self.layers:
                self.pours_by_net[p_net].append(pour_meta)
                if p_layer not in ("F.Cu", "B.Cu"):
                    self.plane_layers.add(p_layer)
        for c_pour in ((contract or {}).get("pours") or ()):
            if not isinstance(c_pour, dict) or not c_pour.get("auto_island"):
                continue
            p_net = str(c_pour.get("net") or "").strip()
            p_layer = str(c_pour.get("layer") or "").strip()
            if _is_routable_net(p_net) and p_layer in self.layers:
                existing_ly = {str(pr.get("layer") or "") for pr in self.pours_by_net.get(p_net, ())}
                if p_layer not in existing_ly:
                    self.pours_by_net[p_net].append({
                        "net": p_net,
                        "layer": p_layer,
                        "auto_island": True,
                        "priority": int(c_pour.get("priority", 1)),
                        "points_mm": [
                            [self.origin_x, self.origin_y],
                            [self.max_x, self.origin_y],
                            [self.max_x, self.max_y],
                            [self.origin_x, self.max_y],
                        ],
                    })
                if p_layer not in ("F.Cu", "B.Cu"):
                    self.plane_layers.add(p_layer)

        self.signal_layers = [ly for ly in self.layers if ly not in self.plane_layers]
        if not self.signal_layers:
            self.signal_layers = list(self.layers)
        self._index_filled_plane_polygons(pcb_root)

    def _index_filled_plane_polygons(self, pcb_root) -> None:
        """Record non-background inner-plane zone outlines so recovery avoids slicing foreign islands."""
        board_area = max(1.0, (self.max_x - self.origin_x) * (self.max_y - self.origin_y))
        for item in pcb_root:
            if not isinstance(item, list) or not item or item[0] != "zone":
                continue
            if find_sub(item, "keepout") is not None:
                continue
            net_name_sub = find_sub(item, "net_name")
            net_sub = find_sub(item, "net")
            znet = str(net_name_sub[1]).strip() if net_name_sub and len(net_name_sub) >= 2 else ""
            if not znet and net_sub and len(net_sub) >= 2:
                znet = resolve_net_name(str(net_sub[1]), self.id_to_name)
            if not znet:
                continue
            layer_sub = find_sub(item, "layer")
            ly = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else ""
            if ly not in self.plane_layers:
                continue
            poly_node = find_sub(item, "polygon")
            pts_node = find_sub(poly_node, "pts") if poly_node else None
            if not pts_node:
                continue
            pts = [(float(xy[1]), float(xy[2])) for xy in find_all_sub(pts_node, "xy") if len(xy) >= 3]
            if len(pts) < 3:
                continue
            area = 0.5 * abs(sum(pts[i][0] * pts[i - 1][1] - pts[i - 1][0] * pts[i][1] for i in range(len(pts))))
            if area > 0.85 * board_area:
                continue
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            self._foreign_plane_polys[ly].append((znet, pts, (min(xs), min(ys), max(xs), max(ys))))

    def _hits_foreign_plane_zone(self, net: str, layer: str, x: float, y: float) -> bool:
        if not self.measured_plane_islands or layer not in self.plane_layers:
            return False
        polys = self._foreign_plane_polys.get(layer)
        if not polys:
            return False
        for znet, pts, (x0, y0, x1, y1) in polys:
            if znet == net or x < x0 or x > x1 or y < y0 or y > y1:
                continue
            if _point_in_poly(x, y, pts):
                return True
        return False

    def _init_electrical_pads(self):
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
            if not p_copy["layers"] and float(p_copy.get("drill_mm") or 0.0) <= 0.0:
                continue
            hw, hh = _pad_eff_half_extents(p_copy)
            p_copy["hw"] = hw
            p_copy["hh"] = hh
            p_copy["x"] = float(p_copy["x_mm"])
            p_copy["y"] = float(p_copy["y_mm"])
            p_copy["pnum"] = str(p_copy.get("num") or "")
            p_copy["ptype"] = str(p_copy.get("type") or "smd").lower()
            self.pads.append(p_copy)

    def _init_footprint_constraints(self):
        # Detect EP, fine-pitch, and courtyard AABBs per footprint
        self.fp_ep_info: dict[str, dict[str, Any]] = {}
        self.fine_pitch_refs: set[str] = set()
        self.ep_pad_ids: set[int] = set()
        self.fp_courtyards: list[tuple[str, float, float, float, float]] = []
        self.fp_fine_pitch_courtyards: list[tuple[str, float, float, float, float]] = []
        self.fp_courtyard_shapes: list[tuple[str, float, float, float, float, list[list[tuple[float, float]]] | None]] = []
        self.fp_fine_pitch_courtyard_shapes: list[tuple[str, float, float, float, float, list[list[tuple[float, float]]] | None]] = []
        self.fp_corridor_bins: dict[tuple[int, int], list[tuple[str, str, float, float, float, float, bool]]] = defaultdict(list)
        pads_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in self.pads:
            pads_by_ref[str(p.get("ref") or "")].append(p)

        for fp in self.ctx["footprints"]:
            ref = str(fp.get("ref") or "")
            fp_pads = pads_by_ref.get(ref, [])
            fp_copy = dict(fp)
            fp_copy["pads"] = fp_pads
            ep_res = detect_exposed_pad(fp_copy)
            self.fp_ep_info[ref] = ep_res
            is_fp_ref = ep_res["min_pitch_mm"] is not None and ep_res["min_pitch_mm"] <= 0.65
            smd_cnt = sum(1 for p in fp_pads if str(p.get("type", "")).lower() == "smd")
            is_smd_breakout_ref = (
                is_fp_ref
                or (smd_cnt >= 4 and ep_res["min_pitch_mm"] is not None and ep_res["min_pitch_mm"] <= 1.05)
            )
            cb = fp.get("courtyard_bbox")
            if isinstance(cb, (list, tuple)) and len(cb) == 4:
                fp_ly = str(fp.get("layer") or "F.Cu")
                # Conservative 0.03 mm inward inset so A* never assumes courtyard intersection on grazing segments
                cx0, cy0, cx1, cy1 = float(cb[0]) + 0.03, float(cb[1]) + 0.03, float(cb[2]) - 0.03, float(cb[3]) - 0.03
                if cx1 > cx0 and cy1 > cy0:
                    self.fp_courtyards.append((fp_ly, cx0, cy0, cx1, cy1))
                    if is_fp_ref:
                        self.fp_fine_pitch_courtyards.append((fp_ly, cx0, cy0, cx1, cy1))
                    if fp.get("has_real_courtyard", True):
                        raw_polys = fp.get("courtyard_polys") or ()
                        polys_opt: list[list[tuple[float, float]]] | None = None
                        if len(raw_polys) == 1 and len(raw_polys[0]) == 4:
                            rxs = [float(pt[0]) for pt in raw_polys[0]]
                            rys = [float(pt[1]) for pt in raw_polys[0]]
                            is_aa = (
                                abs(min(rxs) - float(cb[0])) <= 0.02
                                and abs(max(rxs) - float(cb[2])) <= 0.02
                                and abs(min(rys) - float(cb[1])) <= 0.02
                                and abs(max(rys) - float(cb[3])) <= 0.02
                                and all(
                                    (abs(pt[0] - min(rxs)) <= 0.02 or abs(pt[0] - max(rxs)) <= 0.02)
                                    and (abs(pt[1] - min(rys)) <= 0.02 or abs(pt[1] - max(rys)) <= 0.02)
                                    for pt in raw_polys[0]
                                )
                            )
                            polys_opt = None if is_aa else [[(float(pt[0]), float(pt[1])) for pt in raw_polys[0]]]
                        elif raw_polys:
                            polys_opt = [[(float(pt[0]), float(pt[1])) for pt in poly] for poly in raw_polys if len(poly) >= 3]
                        self.fp_courtyard_shapes.append((fp_ly, cx0, cy0, cx1, cy1, polys_opt))
                        if is_fp_ref:
                            self.fp_fine_pitch_courtyard_shapes.append((fp_ly, cx0, cy0, cx1, cy1, polys_opt))
            self.fp_info[ref] = {
                "x_mm": float(fp["x_mm"]),
                "y_mm": float(fp["y_mm"]),
                "rot_deg": float(fp.get("rot_deg", 0.0)),
                "has_ep": ep_res["has_ep"],
                "has_belly_room": ep_res.get("has_belly_room", False),
                "belly_bbox": ep_res.get("belly_bbox"),
                "min_pitch_mm": ep_res["min_pitch_mm"],
                "interior_bbox": ep_res["interior_bbox"],
                "pad_count": len(fp_pads),
            }
            for ep in ep_res["ep_pads"]:
                self.ep_pad_ids.add(id(ep))
            if is_fp_ref:
                self.fine_pitch_refs.add(ref)

        pitches = [
            float(info["min_pitch_mm"])
            for info in self.fp_info.values()
            if info.get("min_pitch_mm") is not None
        ]
        self.min_pitch_mm: float | None = min(pitches) if pitches else None
        self.has_ultra_fine_pitch: bool = bool(
            self.min_pitch_mm is not None and self.min_pitch_mm <= 0.50
        )

    def _init_bga_via_clearance(self, rules: RoutingRules) -> None:
        clr, refs = detect_bga_vip_via_clearance(rules)
        self.bga_vip_via_clr: float | None = clr
        self._bga_via_clr_boxes: list[tuple[float, float, float, float]] = []
        if clr is None or not refs:
            return
        for fp in self.ctx["footprints"]:
            ref = str(fp.get("ref") or "")
            if "*" not in refs and ref not in refs:
                continue
            cb = fp.get("courtyard_bbox")
            if isinstance(cb, (list, tuple)) and len(cb) == 4:
                cx0, cy0, cx1, cy1 = float(cb[0]) + 0.03, float(cb[1]) + 0.03, float(cb[2]) - 0.03, float(cb[3]) - 0.03
                if cx1 > cx0 and cy1 > cy0:
                    self._bga_via_clr_boxes.append((cx0, cy0, cx1, cy1))

    def _pt_bga_via_box(self, x: float, y: float) -> tuple[float, float, float, float] | None:
        for box in self._bga_via_clr_boxes:
            if box[0] <= x <= box[2] and box[1] <= y <= box[3]:
                return box
        return None

    def _via_clr_for_seg(
        self,
        clr_v: float,
        vx: float,
        vy: float,
        seg_in_cy: bool,
        layer: str,
        pfc: float | None,
        is_plane_stub: bool,
        seg_bga_boxes: tuple[tuple[float, float, float, float], ...],
        bga_clr: float | None,
    ) -> float:
        if is_plane_stub and clr_v > 0.20:
            clr_v = 0.20
        if seg_in_cy and pfc is not None and clr_v > pfc and self._seg_in_any_courtyard(layer, vx, vy, vx, vy, fine_pitch_only=False):
            clr_v = pfc
        if seg_bga_boxes and bga_clr is not None and clr_v > bga_clr:
            if any(b[0] <= vx <= b[2] and b[1] <= vy <= b[3] for b in seg_bga_boxes):
                clr_v = bga_clr
        return clr_v

    def _bga_track_clr(
        self,
        clr_s: float,
        sx1: float,
        sy1: float,
        sx2: float,
        sy2: float,
        bga_box: tuple[float, float, float, float] | None,
        bga_clr: float | None,
    ) -> float:
        if bga_box is not None and bga_clr is not None and clr_s > bga_clr:
            if _segment_intersects_box_liang_barsky((sx1, sy1), (sx2, sy2), bga_box[0], bga_box[1], bga_box[2], bga_box[3]):
                return bga_clr
        return clr_s
        if self.has_ultra_fine_pitch and self._explicit_grid_mm is None and not self.is_single_sided:
            self.grid_mm = min(self.grid_mm, 0.20)

    def _init_net_classes(self, rules):
        # Net classifications, diff pairs & high-speed sets
        all_net_names = {n for n in self.name_to_id.keys() if _is_routable_net(n)} | {
            str(p["net"]).strip() for p in self.pads if _is_routable_pad(p)
        }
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
            if _is_routable_pad(p):
                self.net_pads[str(p["net"]).strip()].append(p)

    def _init_route_indexes(self):
        # Spatial hashes (2mm x 2mm dict buckets retained for compatibility + zero-alloc flat grids)
        self.pad_grid: dict[tuple[int, int], list[dict[str, Any]]] = defaultdict(list)
        for p in self.pads:
            self._index_pad(p)

        seg_layers = list(dict.fromkeys([*self.board_copper_layers, *self.layers]))
        self.segs: dict[str, list[tuple]] = {ly: [] for ly in seg_layers}
        self.seg_grid: dict[str, dict[tuple[int, int], list[tuple]]] = {ly: defaultdict(list) for ly in seg_layers}
        self.vias: list[tuple[str, float, float, float]] = []  # (net, x, y, radius)
        self.via_layers_by_id: dict[int, list[str]] = {}
        self.via_grid: dict[tuple[int, int], list[tuple[str, float, float, float]]] = defaultdict(list)
        self.node_vecs: dict[tuple[str, str, int, int], list[tuple[float, float]]] = defaultdict(list)
        self._node_vec_nl: set[tuple[str, str]] = set()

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
        self.locked_pad_nets: set[tuple[str, str]] = set()
        self.adjacent_shared_bridges: int = 0
        self.failed_connections: list[dict[str, Any]] = []
        self._preloaded_seg_ids: set[int] = set()
        self._preloaded_via_ids: set[int] = set()
        self._unlocked_preloaded_seg_nodes: dict[int, list] = {}
        self._unlocked_preloaded_via_nodes: dict[int, list] = {}
        self._removed_pcb_nodes: list[list] = []
        self.history_cost: dict[tuple[str, int, int], float] = {}
        self.fine_pitch_pad_escape_meta: dict[int, tuple[float, float, float, float, int]] = {}
        self.belly_pad_ids: set[int] = set()
        self._defer_trunk_locking: bool = False

        self._init_fast_spatial_structures()
        self._preload_existing_copper()
        self._mark_preloaded_completed_nets()
        self._init_fine_pitch_escapes()

    def _mark_preloaded_completed_nets(self) -> None:
        """Mark already-routed 100%-connected preloaded nets completed so phantom escape rays don't block repair."""
        if not self.ctx.get("segments") and not self.ctx.get("vias"):
            return
        for net, pads in self.net_pads.items():
            if len(pads) < 2:
                continue
            if len(self._net_connected_islands(net, pads)) <= 1:
                self.completed_nets.add(net)

    def fanout_hs_adjacent_power_pads(self, only_nets: set[str] | None = None) -> int:
        """Escape non-GND POWER SMD pads sandwiched beside HS/diff pads before diff pairs box them in."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return 0
        hs_set = self.hs_nets | set(self.diff_net_to_pair.keys())
        if not hs_set:
            return 0
        alt_ly = "B.Cu" if "B.Cu" in self.signal_layers else self.signal_layers[-1]
        pads_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for p in self.pads:
            if p.get("ptype") == "smd" and p.get("net"):
                pads_by_ref[str(p.get("ref") or "")].append(p)
        placed = 0
        for ref in sorted(pads_by_ref):
            fp_pads = pads_by_ref[ref]
            if len(fp_pads) > 16:
                continue
            if any(
                id(q) in self.bga_fanned_pad_ids
                or id(q) in self.vip_pad_ids
                or any(bx0 <= q["x"] <= bx1 and by0 <= q["y"] <= by1 for bx0, by0, bx1, by1 in self.bga_bboxes)
                for q in fp_pads
            ):
                continue
            hs_pads = [q for q in fp_pads if str(q.get("net") or "") in hs_set]
            if not hs_pads:
                continue
            for p in fp_pads:
                if id(p) in self.ep_pad_ids:
                    continue
                net = str(p.get("net") or "")
                if not net or is_gnd_name(net) or net in self.plane_nets_via_only:
                    continue
                if only_nets is not None and net not in only_nets:
                    continue
                if "POWER" not in {c.upper() for c in self.rules.net_classes(net)}:
                    continue
                if any(math.hypot(p["x"] - q["x"], p["y"] - q["y"]) <= 1.35 for q in hs_pads):
                    w_pwr = min(self.net_track_width(net), max(0.20, float(self.power_neckdown_width or 0.20)))
                    target_ly = alt_ly if alt_ly not in (p.get("layers") or ()) else next(
                        (ly for ly in self.signal_layers if ly not in (p.get("layers") or ())), alt_ly
                    )
                    placed += self._escape_smd_pads_to_layer(
                        net, w_pwr, target_ly, pads=[p], gnd_stitch=False, role="fanout"
                    )
        return placed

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
        hparams: RoutingHyperParams | None = None,
        power_widening: bool = True,
        allow_in2_short_routing: bool | None = None,
    ) -> None:
        self.pcb_root = pcb_root
        self.rules = rules
        self.contract = contract or {}
        self.hparams = hparams if hparams is not None else RoutingHyperParams()
        self.power_widening = bool(power_widening)
        _astar_cfg = (self.contract.get("routing") or {}).get("astar") if isinstance(self.contract.get("routing"), dict) else {}
        self.allow_in2_short_routing = (
            bool(allow_in2_short_routing)
            if allow_in2_short_routing is not None
            else bool((_astar_cfg or {}).get("allow_in2_short_routing", False))
        )
        self.in2_short_routed_nets: list[str] = []
        self.bga_bboxes: list[tuple[float, float, float, float]] = []
        self.lock_mode = lock_mode if lock_mode in ("none", "critical", "all") else "none"
        self.forbid_diff_vias = bool(forbid_diff_vias)
        self.skip_plane_trunks = bool(skip_plane_trunks)
        self.max_expansions_override = max_expansions
        self._explicit_grid_mm = float(grid_mm) if (grid_mm is not None and grid_mm > 0.0) else None

        self.ctx = extract_routing_context(pcb_root)
        self.id_to_name: dict[int, str] = dict(self.ctx["nets"]["id_to_name"])
        self.name_to_id: dict[str, int] = dict(self.ctx["nets"]["name_to_id"])

        # Layer configuration with DIY / single-sided hard enforcement
        board_layers = list(self.ctx["copper_layers"] or ["F.Cu", "B.Cu"])
        self.board_copper_layers = list(board_layers)
        self.board_layer_index = {ly: idx for idx, ly in enumerate(board_layers)}
        self._through_via_layers = (
            ["F.Cu", "B.Cu"]
            if ("F.Cu" in board_layers and "B.Cu" in board_layers)
            else ([board_layers[0], board_layers[-1]] if len(board_layers) >= 2 else list(board_layers))
        )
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

        self._init_board_geometry()

        self._clr_cache: dict[tuple[str, str], float] = {}

        dru_edge = (rules.dru_data or {}).get("edge_clearance_mm")
        self.edge_clearance_mm = max(float(dru_edge) if dru_edge is not None else 0.35, 0.30)

        self._init_keepouts_and_planes(pcb_root, contract)

        self.vip_pad_ids: set[int] = set()
        self.bga_fanned_pad_ids: set[int] = set()
        self.bga_escape_anchors: dict[str, list[tuple[str, float, float]]] = defaultdict(list)
        self.completed_nets: set[str] = set()
        self._lg_all_nets, self._lg_prio_nets = _router_length_group_nets(self)

        # Via spec & pad-fanout rule detection
        self.via_size, self.via_drill = rules.via_spec("")
        self.via_radius = 0.5 * self.via_size
        self.pad_fanout_clr = _detect_pad_fanout_clearance(rules)
        self.power_neckdown_width = _detect_power_neckdown_width(rules)
        self.base_clearance = float(rules.clearance_mm("DEFAULT"))

        self._init_electrical_pads()

        self._init_footprint_constraints()
        self._init_bga_via_clearance(rules)

        self._init_net_classes(rules)

        self._init_route_indexes()
        self._init_hs_antipad_voids_and_budget()

    def _init_hs_antipad_voids_and_budget(self) -> None:
        """Initialize high-pin-count budget guardrails, diagnostics, and large PTH/NPTH HS antipad voids."""
        self.total_electrical_pads: int = len(self.pads)
        self.is_high_pin_count_board: bool = (
            self.total_electrical_pads > 200
            or bool(self.bga_bboxes)
            or any(
                info.get("pad_count", 0) >= 64 and (info.get("min_pitch_mm") or 9.9) <= 0.55
                for info in self.fp_info.values()
            )
        )
        self.budget_warnings: list[str] = []
        self.net_elapsed_s: dict[str, float] = defaultdict(float)
        self.net_ripup_counts: dict[str, int] = defaultdict(int)
        self._strict_hs_antipad: bool = True

        astar_cfg = (self.contract.get("routing") or {}).get("astar") if isinstance(self.contract.get("routing"), dict) else {}
        allow_low = bool((astar_cfg or {}).get("allow_low_budget", False))
        if (
            self.is_high_pin_count_board
            and not allow_low
            and self.max_expansions_override is not None
            and int(self.max_expansions_override) < 20000
        ):
            orig_val = int(self.max_expansions_override)
            self.max_expansions_override = 20000
            msg = (
                f"Low A* max_expansions={orig_val} clamped to 20000 for high-pin-count board "
                f"({self.total_electrical_pads} pads)."
            )
            self.budget_warnings.append(msg)
            print(f"[WARN] {msg}", file=sys.stderr)
        if self.max_expansions_override is not None:
            ovr_val = int(self.max_expansions_override)
            if (float(self.grid_mm) <= 0.16 and ovr_val >= 200000) or ovr_val >= 300000:
                msg = (
                    f"High A* search budget (grid_mm={float(self.grid_mm):.3f}, max_expansions={ovr_val}) "
                    "can multiply per-net runtime by 4x-16x; prefer widening routing corridors, aligning "
                    "pinouts, enlarging the board outline, or using grid_mm >= 0.25 first."
                )
                self.budget_warnings.append(msg)
                print(f"[WARN] {msg}", file=sys.stderr)

        self._hs_antipad_voids: list[tuple[str, str, str, float, float, float, float]] = []
        self._hs_antipad_refs: set[str] = set()
        if not self.plane_layers:
            return
        margin = 0.45
        for p in self.pads:
            ptype = str(p.get("ptype") or p.get("type") or "").lower()
            if ptype not in ("thru_hole", "np_thru_hole"):
                continue
            major = max(float(p.get("drill_mm") or 0.0), float(p.get("size_w_mm") or 0.0), float(p.get("size_h_mm") or 0.0))
            if major < 0.80:
                continue
            px, py = float(p["x"]), float(p["y"])
            hw = max(float(p.get("hw") or 0.0), 0.5 * float(p.get("drill_mm") or 0.0)) + margin
            hh = max(float(p.get("hh") or 0.0), 0.5 * float(p.get("drill_mm") or 0.0)) + margin
            pref = str(p.get("ref") or "")
            pnum = str(p.get("num") or p.get("pnum") or "")
            pnet = str(p.get("net") or "")
            self._hs_antipad_voids.append((pref, pnum, pnet, px - hw, py - hh, px + hw, py + hh))
            if pref:
                self._hs_antipad_refs.add(pref)
        for hx, hy, hr in self.npth:
            if 2.0 * hr < 0.80:
                continue
            rm = hr + margin
            self._hs_antipad_voids.append(("", "", "", hx - rm, hy - rm, hx + rm, hy + rm))

    def _hits_hs_antipad_void(self, net: str, layer: str, x: float, y: float) -> bool:
        """Return True if an outer-layer HS/diff trace point enters a foreign large PTH/NPTH antipad."""
        if not self._strict_hs_antipad or not self._hs_antipad_voids:
            return False
        if layer not in ("F.Cu", "B.Cu"):
            return False
        if net not in self.hs_nets and net not in self.diff_net_to_pair:
            return False
        for _, _, pnet, x0, y0, x1, y1 in self._hs_antipad_voids:
            if pnet == net:
                continue
            if x0 <= x <= x1 and y0 <= y <= y1:
                return True
        return False

    def _point_zone_or_antipad_blocked(self, net: str, layer: str, x: float, y: float, is_via: bool) -> bool:
        if is_via:
            return False
        return self._hits_foreign_plane_zone(net, layer, x, y) or self._hits_hs_antipad_void(net, layer, x, y)

    def _seg_hits_hs_antipad_void(self, net: str, layer: str, x1: float, y1: float, x2: float, y2: float) -> bool:
        if not self._strict_hs_antipad or not self._hs_antipad_voids:
            return False
        if layer not in ("F.Cu", "B.Cu"):
            return False
        if net not in self.hs_nets and net not in self.diff_net_to_pair:
            return False
        for _, _, pnet, x0, y0, x1b, y1b in self._hs_antipad_voids:
            if pnet == net:
                continue
            if _segment_intersects_box_liang_barsky((x1, y1), (x2, y2), x0, y0, x1b, y1b):
                return True
        return False

    def _pre_bridge_parallel_diff_connector_pads(self, p_net: str, n_net: str, width: float, layer: str) -> None:
        """Bridge duplicated connector diff pads (e.g. USB-C A6/B6, A7/B7) on the interior side away from SH lugs."""
        if not self._hs_antipad_refs:
            return
        for ref in sorted(self._hs_antipad_refs):
            p_pads = [p for p in (self.net_pads.get(p_net) or ()) if str(p.get("ref") or "") == ref and p.get("ptype") == "smd"]
            n_pads = [p for p in (self.net_pads.get(n_net) or ()) if str(p.get("ref") or "") == ref and p.get("ptype") == "smd"]
            if len(p_pads) != 2 or len(n_pads) != 2:
                continue
            all_d = p_pads + n_pads
            if layer not in (all_d[0].get("layers") or ()):
                continue
            xs = [float(p["x"]) for p in all_d]
            ys = [float(p["y"]) for p in all_d]
            cx_d, cy_d = sum(xs) / 4.0, sum(ys) / 4.0
            if max(xs) - min(xs) > 3.5 and max(ys) - min(ys) > 3.5:
                continue
            sh_pts = [
                (0.5 * (x0 + x1), 0.5 * (y0 + y1))
                for r_v, _, _, x0, y0, x1, y1 in self._hs_antipad_voids
                if r_v == ref
            ]
            if not sh_pts:
                continue
            sh_cx = sum(pt[0] for pt in sh_pts) / len(sh_pts)
            sh_cy = sum(pt[1] for pt in sh_pts) / len(sh_pts)
            vx, vy = cx_d - sh_cx, cy_d - sh_cy
            if abs(vx) >= abs(vy):
                ux, uy = (1.0 if vx >= 0.0 else -1.0), 0.0
            else:
                ux, uy = 0.0, (1.0 if vy >= 0.0 else -1.0)
            # Emit short forward launch bridge for each duplicated pair away from SH slots.
            for net_d, pair_pads in ((p_net, p_pads), (n_net, n_pads)):
                if len(self._net_connected_islands(net_d, pair_pads)) <= 1:
                    continue
                p0, p1 = pair_pads
                hw_b = 0.5 * min(width, 0.16)
                for off in (0.95, 1.15, 1.35):
                    ax0, ay0 = _rf(float(p0["x"]) + ux * off), _rf(float(p0["y"]) + uy * off)
                    ax1, ay1 = _rf(float(p1["x"]) + ux * off), _rf(float(p1["y"]) + uy * off)
                    if (
                        self._seg_hits_hs_antipad_void(net_d, layer, float(p0["x"]), float(p0["y"]), ax0, ay0)
                        or self._seg_hits_hs_antipad_void(net_d, layer, float(p1["x"]), float(p1["y"]), ax1, ay1)
                        or self._seg_hits_hs_antipad_void(net_d, layer, ax0, ay0, ax1, ay1)
                    ):
                        continue
                    pts_b = [(float(p0["x"]), float(p0["y"])), (ax0, ay0), (ax1, ay1), (float(p1["x"]), float(p1["y"]))]
                    if all(
                        self.seg_ok(
                            net_d, layer, u[0], u[1], v[0], v[1], hw_b, stub_mode=True, ignore_pad_ids={id(p0), id(p1)}
                        )
                        for u, v in zip(pts_b, pts_b[1:])
                    ):
                        self.commit_polyline(net_d, layer, pts_b, 2.0 * hw_b, role="fanout")
                        break

    def _init_clearance_tables(self):
        self._snet_to_idx: dict[str, int] = {"": 0}
        self._idx_to_snet: list[str] = [""]
        all_known_nets = sorted(
            set(self.all_nets)
            | {str(p.get("net") or "") for p in self.pads}
            | {str(s.get("net") or "") for s in self.ctx["segments"]}
            | {str(v.get("net") or "") for v in self.ctx["vias"]}
        )
        for n in all_known_nets:
            if n and n not in self._snet_to_idx:
                self._snet_to_idx[n] = len(self._idx_to_snet)
                self._idx_to_snet.append(n)
        self._partner_idx: dict[int, int] = {}
        for na, nb in self.pair_partner.items():
            ia = self._snet_to_idx.get(na)
            ib = self._snet_to_idx.get(nb)
            if ia is not None and ib is not None:
                self._partner_idx[ia] = ib

        rep_nets: list[str] = [""]
        rep_seen: set[str] = {""}
        seen_cls_sets: set[frozenset[str]] = set()
        dru_cond_blob = "\n".join(
            str(r.get("condition") or "") for r in ((self.rules.dru_data or {}).get("rules") or ())
        )
        for n in all_known_nets:
            if not n or n in rep_seen:
                continue
            cs = self.rules._explicit_classes(n)
            if (cs not in seen_cls_sets) or (n in self.pair_partner) or (n in dru_cond_blob):
                seen_cls_sets.add(cs)
                rep_nets.append(n)
                rep_seen.add(n)
        for n in self.pair_partner:
            if n not in rep_seen:
                rep_nets.append(n)
                rep_seen.add(n)

        clr_vals: list[float] = [self.base_clearance]
        for na in rep_nets:
            for nb in rep_nets:
                clr_vals.append(self.req_clearance(na, nb))
        if self.pad_fanout_clr is not None and self.pad_fanout_clr > 0.0:
            clr_vals.append(float(self.pad_fanout_clr))
        for gap in self.diff_pair_gaps.values():
            clr_vals.append(max(float(gap), 0.12) + 0.002)
        self._max_net_clr: float = max(clr_vals) if clr_vals else self.base_clearance
        self._min_net_clr: float = min(clr_vals) if clr_vals else self.base_clearance
        self._max_pclr_nostub: float = (
            min(self._max_net_clr, max(self.pad_fanout_clr, 0.16) + 0.01)
            if self.pad_fanout_clr is not None
            else self._max_net_clr
        )
        self._min_pclr_nostub: float = (
            min(self._min_net_clr, max(self.pad_fanout_clr, 0.16) + 0.01)
            if self.pad_fanout_clr is not None
            else self._min_net_clr
        )
        self._max_pad_drill: float = max((float(p.get("drill_mm") or 0.0) for p in self.pads), default=0.0)
        self._npth_req: float = max(0.30, self.base_clearance)
        self._via_pad_floor: float = self.pad_fanout_clr or self.base_clearance
        self._via_drill_min: float = 0.5 * self.via_drill + 0.26
        self._seg_pad_reach_extra: float = max(0.75, self.base_clearance + 0.15)
        self._layer_set_by_pad: list[frozenset[str]] = []

    def _init_fast_spatial_structures(self) -> None:
        """Build coordinate LUTs, net IDs, clearance bounds, and zero-allocation flat 2mm spatial grids."""
        self._gx_mm: list[float] = [round(self.origin_x + i * self.grid_mm, 4) for i in range(self.nx)]
        self._gy_mm: list[float] = [round(self.origin_y + j * self.grid_mm, 4) for j in range(self.ny)]
        self._init_clearance_tables()

        # Flat 2mm spatial grid bounds (expanded over every pad so _pad_overflow_* stays empty)
        min_gx_f = self.origin_x - 8.0
        max_gx_f = self.max_x + 8.0
        min_gy_f = self.origin_y - 8.0
        max_gy_f = self.max_y + 8.0
        for p in self.pads:
            px, py, phw, phh = p["x"], p["y"], p["hw"], p["hh"]
            if px - phw - 2.0 < min_gx_f:
                min_gx_f = px - phw - 2.0
            if px + phw + 2.0 > max_gx_f:
                max_gx_f = px + phw + 2.0
            if py - phh - 2.0 < min_gy_f:
                min_gy_f = py - phh - 2.0
            if py + phh + 2.0 > max_gy_f:
                max_gy_f = py + phh + 2.0
        sg_gx0 = int(min_gx_f // 2)
        sg_gx1 = int(max_gx_f // 2)
        sg_gy0 = int(min_gy_f // 2)
        sg_gy1 = int(max_gy_f // 2)
        self._sg_gx0 = sg_gx0
        self._sg_gx1 = sg_gx1
        self._sg_gy0 = sg_gy0
        self._sg_gy1 = sg_gy1
        self._sg_nh = sg_gy1 - sg_gy0 + 1
        sg_total = (sg_gx1 - sg_gx0 + 1) * self._sg_nh
        self._sg_total = sg_total

        self._pad_flat_all: list[list[tuple]] = [[] for _ in range(sg_total)]
        self._pad_overflow_all: list[tuple] = []
        self._pad_flat_by_layer: dict[str, list[list[tuple]]] = {ly: [[] for _ in range(sg_total)] for ly in self.layers}
        self._pad_overflow_by_layer: dict[str, list[tuple]] = {ly: [] for ly in self.layers}
        for uid, p in enumerate(self.pads):
            p["_uid"] = uid
            p_net = str(p.get("net") or "")
            px, py, phw, phh = p["x"], p["y"], p["hw"], p["hh"]
            tup = (uid, p_net, px, py, phw, phh, p)
            p_layers = frozenset(p["layers"])
            self._layer_set_by_pad.append(p_layers)
            gx0 = int((px - phw - 1.5) // 2)
            gx1 = int((px + phw + 1.5) // 2)
            gy0 = int((py - phh - 1.5) // 2)
            gy1 = int((py + phh + 1.5) // 2)
            if gx0 < sg_gx0 or gx1 > sg_gx1 or gy0 < sg_gy0 or gy1 > sg_gy1:
                self._pad_overflow_all.append(tup)
                for ly in p_layers:
                    if ly in self._pad_overflow_by_layer:
                        self._pad_overflow_by_layer[ly].append(tup)
            cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
            cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
            cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
            cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
            nh = self._sg_nh
            for gx in range(cgx0, cgx1 + 1):
                base = (gx - sg_gx0) * nh - sg_gy0
                for gy in range(cgy0, cgy1 + 1):
                    cidx = base + gy
                    self._pad_flat_all[cidx].append(tup)
                    for ly in p_layers:
                        lf = self._pad_flat_by_layer.get(ly)
                        if lf is not None:
                            lf[cidx].append(tup)

        self._pad_seen_epoch: list[int] = [0] * len(self.pads)
        self._pad_query_epoch: int = 0

        seg_layers = list(self.segs.keys())
        self._seg_flat: dict[str, list[list[tuple]]] = {ly: [[] for _ in range(sg_total)] for ly in seg_layers}
        self._seg_overflow: dict[str, list[tuple]] = {ly: [] for ly in seg_layers}
        self._seg_uid_by_id: dict[int, int] = {}
        self._next_seg_uid: int = 0
        self._seg_seen_epoch: list[int] = [0] * 256
        self._seg_query_epoch: int = 0

        self._via_flat: list[list[tuple]] = [[] for _ in range(sg_total)]
        self._via_overflow: list[tuple] = []
        self._via_uid_by_id: dict[int, int] = {}
        self._next_via_uid: int = 0
        self._via_seen_epoch: list[int] = [0] * 128
        self._via_query_epoch: int = 0

        self._static_track_cache: dict[tuple[str, float], tuple[bytearray, list[int]]] = {}
        self._static_via_grid: bytearray | None = None
        self._other_layers_by_ly: dict[str, tuple[str, ...]] = {
            ly: tuple(nl for nl in self.layers if nl != ly) for ly in self.layers
        }
        self._non_rect_outline_edges: bool = bool(self.outline_polys and not self.is_rect_outline)

    def _snet_idx(self, net: str) -> int:
        idx = self._snet_to_idx.get(net)
        if idx is None:
            idx = len(self._idx_to_snet)
            self._snet_to_idx[net] = idx
            self._idx_to_snet.append(net)
            partner = self.pair_partner.get(net)
            if partner:
                pidx = self._snet_to_idx.get(partner)
                if pidx is not None:
                    self._partner_idx[idx] = pidx
                    self._partner_idx[pidx] = idx
        return idx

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
        net, x1, y1, x2, y2, hw = seg
        min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
        min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
        pad_box = hw + 1.0
        gx0 = int((min_x - pad_box) // 2)
        gx1 = int((max_x + pad_box) // 2)
        gy0 = int((min_y - pad_box) // 2)
        gy1 = int((max_y + pad_box) // 2)
        g = self.seg_grid[layer]
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                g[(gx, gy)].append(seg)
        uid = self._next_seg_uid
        self._next_seg_uid = uid + 1
        self._seg_uid_by_id[id(seg)] = uid
        if uid >= len(self._seg_seen_epoch):
            self._seg_seen_epoch.extend([0] * max(256, len(self._seg_seen_epoch)))
        tup = (uid, net, x1, y1, x2, y2, hw, min_x, max_x, min_y, max_y, seg)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 < sg_gx0 or gx1 > sg_gx1 or gy0 < sg_gy0 or gy1 > sg_gy1:
            self._seg_overflow[layer].append(tup)
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        lf = self._seg_flat[layer]
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                lf[base + gy].append(tup)

    def _remove_seg_from_grid(self, layer: str, seg: tuple) -> None:
        _, x1, y1, x2, y2, hw = seg
        min_x, max_x = (x1, x2) if x1 <= x2 else (x2, x1)
        min_y, max_y = (y1, y2) if y1 <= y2 else (y2, y1)
        pad_box = hw + 1.0
        gx0 = int((min_x - pad_box) // 2)
        gx1 = int((max_x + pad_box) // 2)
        gy0 = int((min_y - pad_box) // 2)
        gy1 = int((max_y + pad_box) // 2)
        g = self.seg_grid[layer]
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                bucket = g.get((gx, gy))
                if bucket:
                    g[(gx, gy)] = [s for s in bucket if s is not seg]
        self._seg_uid_by_id.pop(id(seg), None)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 < sg_gx0 or gx1 > sg_gx1 or gy0 < sg_gy0 or gy1 > sg_gy1:
            ov = self._seg_overflow[layer]
            self._seg_overflow[layer] = [t for t in ov if t[11] is not seg]
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        lf = self._seg_flat[layer]
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                cidx = base + gy
                if lf[cidx]:
                    lf[cidx] = [t for t in lf[cidx] if t[11] is not seg]

    def _index_via(
        self,
        net: str,
        vx: float,
        vy: float,
        vrad: float,
        *,
        layers: list[str] | tuple[str, ...] | None = None,
    ) -> tuple[str, float, float, float]:
        entry = (net, vx, vy, vrad)
        self.vias.append(entry)
        self.via_layers_by_id[id(entry)] = [str(ly) for ly in layers] if layers else list(self._through_via_layers)
        gx0 = int((vx - vrad - 1.0) // 2)
        gx1 = int((vx + vrad + 1.0) // 2)
        gy0 = int((vy - vrad - 1.0) // 2)
        gy1 = int((vy + vrad + 1.0) // 2)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                self.via_grid[(gx, gy)].append(entry)
        uid = self._next_via_uid
        self._next_via_uid = uid + 1
        self._via_uid_by_id[id(entry)] = uid
        if uid >= len(self._via_seen_epoch):
            self._via_seen_epoch.extend([0] * max(128, len(self._via_seen_epoch)))
        tup = (uid, net, vx, vy, vrad, entry)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 < sg_gx0 or gx1 > sg_gx1 or gy0 < sg_gy0 or gy1 > sg_gy1:
            self._via_overflow.append(tup)
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        lf = self._via_flat
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                lf[base + gy].append(tup)
        return entry

    def _remove_via_from_grid(self, entry: tuple[str, float, float, float]) -> None:
        _, vx, vy, vrad = entry
        gx0 = int((vx - vrad - 1.0) // 2)
        gx1 = int((vx + vrad + 1.0) // 2)
        gy0 = int((vy - vrad - 1.0) // 2)
        gy1 = int((vy + vrad + 1.0) // 2)
        for gx in range(gx0, gx1 + 1):
            for gy in range(gy0, gy1 + 1):
                bucket = self.via_grid.get((gx, gy))
                if bucket:
                    self.via_grid[(gx, gy)] = [v for v in bucket if v is not entry]
        self._via_uid_by_id.pop(id(entry), None)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 < sg_gx0 or gx1 > sg_gx1 or gy0 < sg_gy0 or gy1 > sg_gy1:
            self._via_overflow = [t for t in self._via_overflow if t[5] is not entry]
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        lf = self._via_flat
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                cidx = base + gy
                if lf[cidx]:
                    lf[cidx] = [t for t in lf[cidx] if t[5] is not entry]

    def _rebuild_node_vecs_for_net(self, net: str) -> None:
        drop_keys = [k for k in self.node_vecs if k[0] == net]
        for k in drop_keys:
            del self.node_vecs[k]
        for ly in self.layers:
            self._node_vec_nl.discard((net, ly))
            for sn, x1, y1, x2, y2, _ in self.segs[ly]:
                if sn != net:
                    continue
                L = math.hypot(x2 - x1, y2 - y1)
                if L > 1e-6:
                    ux, uy = (x2 - x1) / L, (y2 - y1) / L
                    self.node_vecs[(net, ly, round(x1 * 100), round(y1 * 100))].append((ux, uy))
                    self.node_vecs[(net, ly, round(x2 * 100), round(y2 * 100))].append((-ux, -uy))
                    self._node_vec_nl.add((net, ly))

    def _is_net_rippable(
        self,
        net: str,
        *,
        allow_preloaded_unlocked: bool = False,
        allow_diff: bool = False,
    ) -> bool:
        """Return True only if `net` has unlocked trunk copper safe to rip up."""
        if not net or net in self.plane_nets_via_only or net in self.gnd_net_names:
            return False
        if (not allow_diff) and net in self.diff_net_to_pair:
            return False
        protected_roles = {"fanout", "plane_via", "stitch", "belly"}
        has_removable = False
        for s in self.new_segments:
            if s["net"] != net:
                continue
            if s.get("locked"):
                return False
            if s.get("role", "signal") not in protected_roles:
                has_removable = True
        for v in self.new_vias:
            if v["net"] == net and v.get("locked"):
                return False
        if allow_preloaded_unlocked:
            for ly in self.layers:
                for seg in self.segs[ly]:
                    if seg[0] != net:
                        continue
                    sid = id(seg)
                    if sid in self._preloaded_seg_ids:
                        return False
                    if sid in self._unlocked_preloaded_seg_nodes:
                        has_removable = True
            for ventry in self.vias:
                if ventry[0] != net:
                    continue
                vid = id(ventry)
                if vid in self._preloaded_via_ids:
                    return False
                if vid in self._unlocked_preloaded_via_nodes:
                    has_removable = True
        return has_removable

    def _rip_up_net(self, net: str, *, allow_preloaded_unlocked: bool = False) -> int:
        """Remove unlocked trunk segments & vias of `net` and rebuild its spatial indices."""
        protected_roles = {"fanout", "plane_via", "stitch", "belly"}
        kept_new_segs: list[dict[str, Any]] = []
        removed_seg_specs: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
        for s in self.new_segments:
            if s["net"] == net and (not s.get("locked")) and s.get("role", "signal") not in protected_roles:
                removed_seg_specs[s["layer"]].append((s["start"][0], s["start"][1], s["end"][0], s["end"][1]))
            else:
                kept_new_segs.append(s)

        has_unlocked_preloaded = allow_preloaded_unlocked and (
            any(seg[0] == net and id(seg) in self._unlocked_preloaded_seg_nodes for ly in self.layers for seg in self.segs[ly])
            or any(v[0] == net and id(v) in self._unlocked_preloaded_via_nodes for v in self.vias)
        )
        if not removed_seg_specs and not has_unlocked_preloaded:
            return 0
        self.net_ripup_counts[net] += 1
        self.new_segments = kept_new_segs
        self.completed_nets.discard(net)

        removed_cnt = 0
        for ly in self.layers:
            rem_specs = list(removed_seg_specs.get(ly, ()))
            kept_segs: list[tuple] = []
            for seg in self.segs[ly]:
                if seg[0] == net and id(seg) not in self._preloaded_seg_ids:
                    if allow_preloaded_unlocked and id(seg) in self._unlocked_preloaded_seg_nodes:
                        self._remove_seg_from_grid(ly, seg)
                        self._removed_pcb_nodes.append(self._unlocked_preloaded_seg_nodes[id(seg)])
                        removed_cnt += 1
                        continue
                    if rem_specs:
                        match_idx = None
                        for idx, (ax, ay, bx, by) in enumerate(rem_specs):
                            if (
                                math.hypot(seg[1] - ax, seg[2] - ay) < 1e-3 and math.hypot(seg[3] - bx, seg[4] - by) < 1e-3
                            ) or (
                                math.hypot(seg[1] - bx, seg[2] - by) < 1e-3 and math.hypot(seg[3] - ax, seg[4] - ay) < 1e-3
                            ):
                                match_idx = idx
                                break
                        if match_idx is not None:
                            rem_specs.pop(match_idx)
                            self._remove_seg_from_grid(ly, seg)
                            removed_cnt += 1
                            continue
                kept_segs.append(seg)
            self.segs[ly] = kept_segs

        kept_new_vias: list[dict[str, Any]] = []
        removed_via_pts: list[tuple[float, float]] = []
        for v in self.new_vias:
            if v["net"] == net and (not v.get("locked")) and v.get("role", "signal") not in protected_roles:
                removed_via_pts.append((v["at"][0], v["at"][1]))
            else:
                kept_new_vias.append(v)
        self.new_vias = kept_new_vias

        if removed_via_pts or has_unlocked_preloaded:
            rem_vpts = list(removed_via_pts)
            kept_vias: list[tuple[str, float, float, float]] = []
            for ventry in self.vias:
                if ventry[0] == net and id(ventry) not in self._preloaded_via_ids:
                    if allow_preloaded_unlocked and id(ventry) in self._unlocked_preloaded_via_nodes:
                        self._remove_via_from_grid(ventry)
                        self.via_layers_by_id.pop(id(ventry), None)
                        self._removed_pcb_nodes.append(self._unlocked_preloaded_via_nodes[id(ventry)])
                        removed_cnt += 1
                        continue
                    if rem_vpts:
                        v_idx = None
                        for idx, (vx, vy) in enumerate(rem_vpts):
                            if math.hypot(ventry[1] - vx, ventry[2] - vy) < 1e-3:
                                v_idx = idx
                                break
                        if v_idx is not None:
                            rem_vpts.pop(v_idx)
                            self._remove_via_from_grid(ventry)
                            self.via_layers_by_id.pop(id(ventry), None)
                            continue
                kept_vias.append(ventry)
            self.vias = kept_vias

        self.routes_out = [
            r for r in self.routes_out
            if not (r.get("net") == net and (not r.get("locked")) and r.get("role", "signal") not in protected_roles)
        ]
        self._rebuild_node_vecs_for_net(net)
        return removed_cnt

    def _snapshot_router_state(self) -> dict[str, Any]:
        return {
            "segs": {ly: list(lst) for ly, lst in self.segs.items()},
            "vias": list(self.vias),
            "via_layers_by_id": {id(v): list(self.via_layers_by_id.get(id(v), self._through_via_layers)) for v in self.vias},
            "new_segments": [dict(s) for s in self.new_segments],
            "new_vias": [dict(v) for v in self.new_vias],
            "routes_out": [
                {**r, "points_mm": [list(pt) for pt in r["points_mm"]]} if "points_mm" in r else dict(r)
                for r in self.routes_out
            ],
            "failed_connections": list(self.failed_connections),
            "pending_stitch": list(self.pending_stitch),
            "stitch_vias": list(self.stitch_vias),
            "net_pads": {k: list(v) for k, v in self.net_pads.items()},
            "belly_pad_ids": set(self.belly_pad_ids),
            "belly_vias": [dict(b) for b in self.belly_vias],
            "fanout_vias": [dict(f) for f in self.fanout_vias],
            "adjacent_shared_bridges": self.adjacent_shared_bridges,
            "removed_pcb_nodes": list(self._removed_pcb_nodes),
            "completed_nets": set(self.completed_nets),
        }

    def _restore_router_state(self, snap: dict[str, Any]) -> None:
        self.segs = {ly: list(lst) for ly, lst in snap["segs"].items()}
        self.vias = list(snap["vias"])
        snap_via_layers = snap.get("via_layers_by_id") or {}
        self.via_layers_by_id = {
            id(v): list(snap_via_layers.get(id(v), self._through_via_layers))
            for v in self.vias
        }
        self.new_segments = [dict(s) for s in snap["new_segments"]]
        self.new_vias = [dict(v) for v in snap["new_vias"]]
        self.routes_out = [
            {**r, "points_mm": [list(pt) for pt in r["points_mm"]]} if "points_mm" in r else dict(r)
            for r in snap["routes_out"]
        ]
        self.failed_connections = list(snap["failed_connections"])
        self.pending_stitch = list(snap["pending_stitch"])
        self.stitch_vias = list(snap["stitch_vias"])
        self._removed_pcb_nodes = list(snap.get("removed_pcb_nodes") or ())
        self.completed_nets = set(snap.get("completed_nets") or ())
        if "net_pads" in snap:
            self.net_pads = defaultdict(list, {k: list(v) for k, v in snap["net_pads"].items()})
        if "belly_pad_ids" in snap:
            self.belly_pad_ids = set(snap["belly_pad_ids"])
        if "belly_vias" in snap:
            self.belly_vias = [dict(b) for b in snap["belly_vias"]]
        if "fanout_vias" in snap:
            self.fanout_vias = [dict(f) for f in snap["fanout_vias"]]
        if "adjacent_shared_bridges" in snap:
            self.adjacent_shared_bridges = int(snap["adjacent_shared_bridges"])

        seg_layers = list(self.segs.keys())
        self.seg_grid = {ly: defaultdict(list) for ly in seg_layers}
        self._seg_flat = {ly: [[] for _ in range(self._sg_total)] for ly in seg_layers}
        self._seg_overflow = {ly: [] for ly in seg_layers}
        self._seg_uid_by_id = {}
        self._next_seg_uid = 0
        self.node_vecs = defaultdict(list)
        self._node_vec_nl = set()
        for ly in seg_layers:
            for seg in self.segs[ly]:
                self._index_seg(ly, seg)
                net, x1, y1, x2, y2, _ = seg
                L = math.hypot(x2 - x1, y2 - y1)
                if L > 1e-6 and net:
                    ux, uy = (x2 - x1) / L, (y2 - y1) / L
                    self.node_vecs[(net, ly, round(x1 * 100), round(y1 * 100))].append((ux, uy))
                    self.node_vecs[(net, ly, round(x2 * 100), round(y2 * 100))].append((-ux, -uy))
                    self._node_vec_nl.add((net, ly))

        self.via_grid = defaultdict(list)
        self._via_flat = [[] for _ in range(self._sg_total)]
        self._via_overflow = []
        self._via_uid_by_id = {}
        self._next_via_uid = 0
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        for entry in self.vias:
            vn, vx, vy, vrad = entry
            gx0 = int((vx - vrad - 1.0) // 2)
            gx1 = int((vx + vrad + 1.0) // 2)
            gy0 = int((vy - vrad - 1.0) // 2)
            gy1 = int((vy + vrad + 1.0) // 2)
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    self.via_grid[(gx, gy)].append(entry)
            uid = self._next_via_uid
            self._next_via_uid = uid + 1
            self._via_uid_by_id[id(entry)] = uid
            if uid >= len(self._via_seen_epoch):
                self._via_seen_epoch.extend([0] * max(128, len(self._via_seen_epoch)))
            tup = (uid, vn, vx, vy, vrad, entry)
            if gx0 < sg_gx0 or gx1 > sg_gx1 or gy0 < sg_gy0 or gy1 > sg_gy1:
                self._via_overflow.append(tup)
            cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
            cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
            cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
            cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
            for gx in range(cgx0, cgx1 + 1):
                base = (gx - sg_gx0) * nh - sg_gy0
                for gy in range(cgy0, cgy1 + 1):
                    self._via_flat[base + gy].append(tup)

    def _init_fine_pitch_escapes(self) -> None:
        """Precompute deterministic odd/even staggered straight outward escapes for pitch <= 0.65 mm packages."""
        for ref in sorted(self.fine_pitch_refs):
            ep_info = self.fp_ep_info.get(ref) or {}
            periph = list(ep_info.get("periph_pads") or ())
            if not periph:
                continue
            sides: dict[str, list[dict[str, Any]]] = {"left": [], "right": [], "top": [], "bottom": []}
            for p in periph:
                side_name, _, _, _ = self._pad_exit_dir(p)
                if side_name in sides:
                    sides[side_name].append(p)
                else:
                    cx, cy = ep_info.get("center_xy") or (0.0, 0.0)
                    dx, dy = p["x"] - cx, p["y"] - cy
                    if abs(dx) >= abs(dy):
                        sides["left" if dx < 0 else "right"].append(p)
                    else:
                        sides["top" if dy < 0 else "bottom"].append(p)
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
                    ext_base = p["hw"] if side_name in ("left", "right") else p["hh"]
                    stagger_d = 0.60 if (idx % 2 == 0) else 1.20
                    esc_x = _rf(p["x"] + ux * (ext_base + stagger_d))
                    esc_y = _rf(p["y"] + uy * (ext_base + stagger_d))
                    self.pad_escape_map[id(p)] = (esc_x, esc_y)
                    self.fine_pitch_pad_escape_meta[id(p)] = (ux, uy, ext_base, stagger_d, idx % 2)
                    if (self.fp_info.get(ref) or {}).get("pad_count", 0) >= 8:
                        pnet = str(p.get("net") or "")
                        if (
                            pnet
                            and len(self.net_pads.get(pnet) or ()) >= 2
                            and (not is_gnd_name(pnet))
                            and (pnet not in self.pours_by_net)
                        ):
                            ply = p["layers"][0] if p.get("layers") else "F.Cu"
                            ax, ay = p["x"] + ux * ext_base, p["y"] + uy * ext_base
                            bx, by = p["x"] + ux * (ext_base + 1.45), p["y"] + uy * (ext_base + 1.45)
                            ray_out = (ply, pnet, ax, ay, bx, by, False)
                            for gx in range(int((min(ax, bx) - 1.0) // 2), int((max(ax, bx) + 1.0) // 2) + 1):
                                for gy in range(int((min(ay, by) - 1.0) // 2), int((max(ay, by) + 1.0) // 2) + 1):
                                    self.fp_corridor_bins[(gx, gy)].append(ray_out)
                            if ep_info.get("has_belly_room") and not ep_info.get("has_ep"):
                                iax, iay = p["x"] - ux * ext_base, p["y"] - uy * ext_base
                                ibx, iby = p["x"] - ux * (ext_base + 0.85), p["y"] - uy * (ext_base + 0.85)
                                ray_in = (ply, pnet, iax, iay, ibx, iby, True)
                                for gx in range(int((min(iax, ibx) - 0.8) // 2), int((max(iax, ibx) + 0.8) // 2) + 1):
                                    for gy in range(int((min(iay, iby) - 0.8) // 2), int((max(iay, iby) + 0.8) // 2) + 1):
                                        self.fp_corridor_bins[(gx, gy)].append(ray_in)

    def _lg_channel_spacing_penalty(self, net: str, layer: str, npx: float, npy: float) -> float:
        """Soft spacing cost encouraging length-group byte-lane traces to spread >= 1.15 mm in open channels for 3W tuning."""
        if net not in self._lg_all_nets:
            return 0.0
        for bx0, by0, bx1, by1 in self.bga_bboxes:
            if bx0 - 5.5 <= npx <= bx1 + 5.5 and by0 - 5.5 <= npy <= by1 + 5.5:
                return 0.0
        for p in self.net_pads.get(net) or ():
            if math.hypot(npx - p["x"], npy - p["y"]) < 2.5:
                return 0.0
        target_c2c = 1.15
        pen = 0.0
        for sn, x1, y1, x2, y2, _ in self._near_segs(
            layer, npx - target_c2c, npy - target_c2c, npx + target_c2c, npy + target_c2c
        ):
            if sn == net or sn not in self._lg_all_nets:
                continue
            d = point_to_segment_dist((npx, npy), (x1, y1), (x2, y2))
            if d < target_c2c:
                pen = max(pen, min(0.45, 0.75 * (target_c2c - d)))
        return pen

    def _fp_corridor_step_penalty(
        self, net: str, layer: str, npx: float, npy: float, step_len: float
    ) -> float:
        """Penalty discouraging unrelated trunks from cutting across fine-pitch pin escape corridors (outward & belly inward)."""
        lg_pen = self._lg_channel_spacing_penalty(net, layer, npx, npy) * step_len
        if not self.fp_corridor_bins:
            return lg_pen
        rays = self.fp_corridor_bins.get((int(npx // 2), int(npy // 2)))
        if not rays:
            return lg_pen
        partner = self.pair_partner.get(net)
        pen = 0.0
        for ply, pnet, ax, ay, bx, by, _ in rays:
            if ply != layer or pnet == net or (partner and pnet == partner) or pnet in self.completed_nets:
                continue
            d = point_to_segment_dist((npx, npy), (ax, ay), (bx, by))
            clr = self.req_clearance(net, pnet)
            base_corr = float(self.hparams.corridor_penalty)
            if pnet in self.bga_escape_anchors:
                if base_corr > 0.0 and d < 0.36:
                    pen = max(pen, max(base_corr * 20.0, 60.0) * step_len)
            elif clr > self.base_clearance + 0.05:
                if d < 0.72:
                    pen = max(pen, base_corr * step_len)
            elif d < 0.50:
                pen = max(pen, (base_corr * 1.2) * step_len)
        return pen + lg_pen

    def _fp_any_via_corridor_penalty(self, net: str, vx: float, vy: float) -> float:
        """Penalty preventing any net from dropping a via inside another net's outward fine-pitch escape corridor."""
        if not self.fp_corridor_bins:
            return 0.0
        rays = self.fp_corridor_bins.get((int(vx // 2), int(vy // 2)))
        if not rays:
            return 0.0
        partner = self.pair_partner.get(net)
        pen = 0.0
        for _, pnet, ax, ay, bx, by, is_inward in rays:
            if is_inward or pnet == net or (partner and pnet == partner) or pnet in self.completed_nets:
                continue
            d = point_to_segment_dist((vx, vy), (ax, ay), (bx, by))
            need = self.via_radius + self.req_clearance(net, pnet) + 0.10
            if d < need:
                pen += 25.0 + 10.0 * (need - d)
        return pen

    def _via_hits_fp_corridor(self, net: str, vx: float, vy: float) -> bool:
        """Hard guard rejecting vias dropped directly inside another net's outward fine-pitch escape corridor."""
        if not self.fp_corridor_bins:
            return False
        rays = self.fp_corridor_bins.get((int(vx // 2), int(vy // 2)))
        if not rays:
            return False
        partner = self.pair_partner.get(net)
        for _, pnet, ax, ay, bx, by, is_inward in rays:
            if is_inward or pnet == net or (partner and pnet == partner) or pnet in self.completed_nets:
                continue
            d = point_to_segment_dist((vx, vy), (ax, ay), (bx, by))
            p_hw = 0.5 * min(self.net_track_width(pnet), 0.25)
            need = self.via_radius + self.req_clearance(net, pnet) + p_hw
            if d < need + 0.015:
                return True
        return False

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
            if seg.get("locked") or ly not in self.layers:
                self._preloaded_seg_ids.add(id(rec))
            elif seg.get("node") is not None:
                if not self.skip_plane_trunks and math.hypot(x2 - x1, y2 - y1) <= 1.25:
                    touches_pv = any(
                        math.hypot(x1 - float(p["x"]), y1 - float(p["y"])) <= 0.15
                        or math.hypot(x2 - float(p["x"]), y2 - float(p["y"])) <= 0.15
                        for p in (self.net_pads.get(net) or ())
                    ) or any(
                        math.hypot(x1 - float(v["at"][0]), y1 - float(v["at"][1])) <= 0.15
                        or math.hypot(x2 - float(v["at"][0]), y2 - float(v["at"][1])) <= 0.15
                        for v in self.ctx["vias"]
                        if str(v.get("net") or "") == net
                    )
                    if touches_pv:
                        self._preloaded_seg_ids.add(id(rec))
                    else:
                        self._unlocked_preloaded_seg_nodes[id(rec)] = seg["node"]
                else:
                    self._unlocked_preloaded_seg_nodes[id(rec)] = seg["node"]
            self._index_seg(ly, rec)
            L = math.hypot(x2 - x1, y2 - y1)
            if L > 1e-6 and net:
                ux, uy = (x2 - x1) / L, (y2 - y1) / L
                self.node_vecs[(net, ly, round(x1 * 100), round(y1 * 100))].append((ux, uy))
                self.node_vecs[(net, ly, round(x2 * 100), round(y2 * 100))].append((-ux, -uy))
                self._node_vec_nl.add((net, ly))

        for v in self.ctx["vias"]:
            net = str(v.get("net") or "")
            vx, vy = float(v["at"][0]), float(v["at"][1])
            vsz = float(v.get("size_mm") or self.via_size)
            entry = self._index_via(net, vx, vy, 0.5 * vsz, layers=v.get("layers") or self._through_via_layers)
            if net:
                for p in self.net_pads.get(net) or ():
                    if p.get("ptype") == "smd" and math.hypot(vx - float(p["x"]), vy - float(p["y"])) <= 0.08:
                        self.vip_pad_ids.add(id(p))
            if v.get("locked") or not self.skip_plane_trunks:
                self._preloaded_via_ids.add(id(entry))
            elif v.get("node") is not None:
                self._unlocked_preloaded_via_nodes[id(entry)] = v["node"]

    def snap_x(self, x: float) -> int:
        return int(round((x - self.origin_x) / self.grid_mm))

    def snap_y(self, y: float) -> int:
        return int(round((y - self.origin_y) / self.grid_mm))

    def pt_mm(self, ix: int, iy: int) -> tuple[float, float]:
        if 0 <= ix < self.nx and 0 <= iy < self.ny:
            return self._gx_mm[ix], self._gy_mm[iy]
        return round(self.origin_x + ix * self.grid_mm, 4), round(self.origin_y + iy * self.grid_mm, 4)

    def net_track_width(self, net: str) -> float:
        cache = getattr(self, "_width_cache", None)
        if cache is None:
            cache = {}
            self._width_cache = cache
        cached = cache.get(net)
        if cached is not None:
            return cached
        base_w = float(self.rules.track_width_mm(net, default=0.8 if self.is_single_sided else 0.2))
        if net in self.diff_net_to_pair:
            dw = self.rules._pro_class_field(net, "diff_pair_width")
            if dw is not None and dw > 0.0:
                base_w = max(base_w, float(dw))
        cache[net] = base_w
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
            val = max(gap, 0.12) + 0.002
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
        chk_layers = self.board_copper_layers if is_via else [layer]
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
        out: list[dict[str, Any]] = []
        gx0 = int(((x1 if x1 <= x2 else x2) - 1.5) // 2)
        gx1 = int(((x2 if x1 <= x2 else x1) + 1.5) // 2)
        gy0 = int(((y1 if y1 <= y2 else y2) - 1.5) // 2)
        gy1 = int(((y2 if y1 <= y2 else y1) + 1.5) // 2)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not self._pad_overflow_all:
            for tup in self._pad_flat_all[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                out.append(tup[6])
            return out
        ep = self._pad_query_epoch + 1
        self._pad_query_epoch = ep
        seen = self._pad_seen_epoch
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        pf = self._pad_flat_all
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                for tup in pf[base + gy]:
                    uid = tup[0]
                    if seen[uid] != ep:
                        seen[uid] = ep
                        out.append(tup[6])
        if self._pad_overflow_all:
            for tup in self._pad_overflow_all:
                uid = tup[0]
                if seen[uid] != ep:
                    seen[uid] = ep
                    out.append(tup[6])
        return out

    def _near_segs(self, layer: str, x1: float, y1: float, x2: float, y2: float) -> list[tuple]:
        lf = self._seg_flat.get(layer)
        if lf is None:
            return []
        ov = self._seg_overflow[layer]
        out: list[tuple] = []
        gx0 = int(((x1 if x1 <= x2 else x2) - 1.5) // 2)
        gx1 = int(((x2 if x1 <= x2 else x1) + 1.5) // 2)
        gy0 = int(((y1 if y1 <= y2 else y2) - 1.5) // 2)
        gy1 = int(((y2 if y1 <= y2 else y1) + 1.5) // 2)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not ov:
            for tup in lf[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                out.append(tup[11])
            return out
        ep = self._seg_query_epoch + 1
        self._seg_query_epoch = ep
        seen = self._seg_seen_epoch
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                for tup in lf[base + gy]:
                    uid = tup[0]
                    if seen[uid] != ep:
                        seen[uid] = ep
                        out.append(tup[11])
        if ov:
            for tup in ov:
                uid = tup[0]
                if seen[uid] != ep:
                    seen[uid] = ep
                    out.append(tup[11])
        return out

    def _near_vias(self, x1: float, y1: float, x2: float, y2: float) -> list[tuple[str, float, float, float]]:
        out: list[tuple[str, float, float, float]] = []
        ov = self._via_overflow
        gx0 = int(((x1 if x1 <= x2 else x2) - 1.5) // 2)
        gx1 = int(((x2 if x1 <= x2 else x1) + 1.5) // 2)
        gy0 = int(((y1 if y1 <= y2 else y2) - 1.5) // 2)
        gy1 = int(((y2 if y1 <= y2 else y1) + 1.5) // 2)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not ov:
            for tup in self._via_flat[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                out.append(tup[5])
            return out
        ep = self._via_query_epoch + 1
        self._via_query_epoch = ep
        seen = self._via_seen_epoch
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        vf = self._via_flat
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                for tup in vf[base + gy]:
                    uid = tup[0]
                    if seen[uid] != ep:
                        seen[uid] = ep
                        out.append(tup[5])
        if ov:
            for tup in ov:
                uid = tup[0]
                if seen[uid] != ep:
                    seen[uid] = ep
                    out.append(tup[5])
        return out

    def _mark_track_grid_outline(self, ny, gy_mm, oy, edge_m, edge_m_halo, my, nx, gx_mm, ox, mx, grid):
        non_rect = self._non_rect_outline_edges
        if not non_rect:
            full_row = bytearray([_STATIC_HARD_BLOCKED]) * ny
            iy_lo_b = 0
            while iy_lo_b < ny and gy_mm[iy_lo_b] < oy + edge_m:
                iy_lo_b += 1
            iy_lo_h = iy_lo_b
            while iy_lo_h < ny and gy_mm[iy_lo_h] < oy + edge_m_halo:
                iy_lo_h += 1
            iy_hi_b = ny
            while iy_hi_b > 0 and gy_mm[iy_hi_b - 1] > my - edge_m:
                iy_hi_b -= 1
            iy_hi_h = iy_hi_b
            while iy_hi_h > 0 and gy_mm[iy_hi_h - 1] > my - edge_m_halo:
                iy_hi_h -= 1
            top_hard = bytearray([_STATIC_HARD_BLOCKED]) * iy_lo_b
            top_exact = bytearray([_STATIC_NEEDS_EXACT]) * max(0, iy_lo_h - iy_lo_b)
            bot_exact = bytearray([_STATIC_NEEDS_EXACT]) * max(0, iy_hi_b - iy_hi_h)
            bot_hard = bytearray([_STATIC_HARD_BLOCKED]) * (ny - iy_hi_b)
            mid_len = max(0, iy_hi_h - iy_lo_h)
            mid_exact = bytearray([_STATIC_NEEDS_EXACT]) * mid_len
            for ix in range(nx):
                px = gx_mm[ix]
                row = ix * ny
                if px < ox + edge_m or px > mx - edge_m:
                    grid[row : row + ny] = full_row
                    continue
                if iy_lo_b:
                    grid[row : row + iy_lo_b] = top_hard
                if iy_hi_b < ny:
                    grid[row + iy_hi_b : row + ny] = bot_hard
                if px < ox + edge_m_halo or px > mx - edge_m_halo:
                    if iy_hi_b > iy_lo_b:
                        grid[row + iy_lo_b : row + iy_hi_b] = bytearray([_STATIC_NEEDS_EXACT]) * (iy_hi_b - iy_lo_b)
                else:
                    if iy_lo_h > iy_lo_b:
                        grid[row + iy_lo_b : row + iy_lo_h] = top_exact
                    if iy_hi_b > iy_hi_h:
                        grid[row + iy_hi_h : row + iy_hi_b] = bot_exact
        else:
            for ix in range(nx):
                px = gx_mm[ix]
                row = ix * ny
                if px < ox + edge_m or px > mx - edge_m:
                    grid[row : row + ny] = bytearray([_STATIC_HARD_BLOCKED]) * ny
                    continue
                for iy in range(ny):
                    py = gy_mm[iy]
                    cidx = row + iy
                    if py < oy + edge_m or py > my - edge_m:
                        grid[cidx] = _STATIC_HARD_BLOCKED
                    elif not point_in_outlines((px, py), self.outline_polys):
                        grid[cidx] = _STATIC_HARD_BLOCKED
                    else:
                        d_poly = min(_min_dist_to_poly_edges((px, py), pl) for pl in self.outline_polys)
                        if d_poly < edge_m - 1e-6:
                            grid[cidx] = _STATIC_HARD_BLOCKED
                        elif d_poly < edge_m_halo:
                            grid[cidx] = _STATIC_NEEDS_EXACT

    def _mark_track_grid_obstacles(
        self, layer, ko_mh, ox, inv_g, nx, oy, ny, gx_mm, grid, gy_mm, ko_m, hw, step_halo,
    ):
        for poly, (bx0, by0, bx1, by1), zlayers, dis_t, _ in self._compiled_keepouts:
            if not dis_t or (zlayers and "*.Cu" not in zlayers and layer not in zlayers):
                continue
            ix0 = max(0, int(math.floor((bx0 - ko_mh - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((bx1 + ko_mh - ox) * inv_g)))
            iy0 = max(0, int(math.floor((by0 - ko_mh - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((by1 + ko_mh - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                px = gx_mm[ix]
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    if grid[cidx] == _STATIC_HARD_BLOCKED:
                        continue
                    py = gy_mm[iy]
                    if point_in_outlines((px, py), [poly]):
                        grid[cidx] = _STATIC_HARD_BLOCKED
                    else:
                        d_ko = _min_dist_to_poly_edges((px, py), poly)
                        if d_ko < ko_m:
                            grid[cidx] = _STATIC_HARD_BLOCKED
                        elif d_ko < ko_mh:
                            grid[cidx] = _STATIC_NEEDS_EXACT

        # 3. NPTH holes
        npth_req = self._npth_req + hw
        hypot = math.hypot
        for hx, hy, hr in self.npth:
            r_hard = hr + npth_req
            r_halo = r_hard + step_halo
            ix0 = max(0, int(math.floor((hx - r_halo - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((hx + r_halo - ox) * inv_g)))
            iy0 = max(0, int(math.floor((hy - r_halo - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((hy + r_halo - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                px = gx_mm[ix]
                dxh = px - hx
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    if grid[cidx] == _STATIC_HARD_BLOCKED:
                        continue
                    d_h = hypot(dxh, gy_mm[iy] - hy)
                    if d_h < r_hard:
                        grid[cidx] = _STATIC_HARD_BLOCKED
                    elif d_h < r_halo:
                        grid[cidx] = _STATIC_NEEDS_EXACT

    def _mark_track_pad_cells(
        self, ix0, ix1, gx_mm, ny, is_aa_rect, px_p, phw, iy0, iy1, grid, gy_mm, py_p, phh, hypot, halo_thr,
        hard_thr, is_ep, p_idx, owner, is_circ, r_circ, is_aa_oval, oval_horiz, half_span, r_o, p,
    ):
        for ix in range(ix0, ix1 + 1):
            px = gx_mm[ix]
            row = ix * ny
            if is_aa_rect:
                adx = (px - px_p) if px >= px_p else (px_p - px)
                dx_p = adx - phw
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    st = grid[cidx]
                    if st == _STATIC_HARD_BLOCKED:
                        continue
                    py = gy_mm[iy]
                    ady = (py - py_p) if py >= py_p else (py_p - py)
                    dy_p = ady - phh
                    if dx_p <= 0.0 and dy_p <= 0.0:
                        d_p = 0.0
                    elif dy_p <= 0.0:
                        d_p = dx_p
                    elif dx_p <= 0.0:
                        d_p = dy_p
                    else:
                        d_p = hypot(dx_p, dy_p)
                    if d_p >= halo_thr:
                        continue
                    if d_p < hard_thr and not is_ep and st != _STATIC_NEEDS_EXACT:
                        if st == _STATIC_FREE:
                            grid[cidx] = _STATIC_PAD_OWNER
                            owner[cidx] = p_idx
                        elif owner[cidx] != p_idx:
                            grid[cidx] = _STATIC_NEEDS_EXACT
                    else:
                        grid[cidx] = _STATIC_NEEDS_EXACT
            elif is_circ:
                dx_c = px - px_p
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    st = grid[cidx]
                    if st == _STATIC_HARD_BLOCKED:
                        continue
                    d_p = hypot(dx_c, gy_mm[iy] - py_p) - r_circ
                    if d_p >= halo_thr:
                        continue
                    if d_p < hard_thr and not is_ep and st != _STATIC_NEEDS_EXACT:
                        if st == _STATIC_FREE:
                            grid[cidx] = _STATIC_PAD_OWNER
                            owner[cidx] = p_idx
                        elif owner[cidx] != p_idx:
                            grid[cidx] = _STATIC_NEEDS_EXACT
                    else:
                        grid[cidx] = _STATIC_NEEDS_EXACT
            elif is_aa_oval:
                dx_c = px - px_p
                if oval_horiz:
                    adx_o = (dx_c if dx_c >= 0.0 else -dx_c) - half_span
                    cx_o = adx_o if adx_o > 0.0 else 0.0
                    for iy in range(iy0, iy1 + 1):
                        cidx = row + iy
                        st = grid[cidx]
                        if st == _STATIC_HARD_BLOCKED:
                            continue
                        d_p = hypot(cx_o, gy_mm[iy] - py_p) - r_o
                        if d_p >= halo_thr:
                            continue
                        if d_p < hard_thr and not is_ep and st != _STATIC_NEEDS_EXACT:
                            if st == _STATIC_FREE:
                                grid[cidx] = _STATIC_PAD_OWNER
                                owner[cidx] = p_idx
                            elif owner[cidx] != p_idx:
                                grid[cidx] = _STATIC_NEEDS_EXACT
                        else:
                            grid[cidx] = _STATIC_NEEDS_EXACT
                else:
                    for iy in range(iy0, iy1 + 1):
                        cidx = row + iy
                        st = grid[cidx]
                        if st == _STATIC_HARD_BLOCKED:
                            continue
                        dy_c = gy_mm[iy] - py_p
                        ady_o = (dy_c if dy_c >= 0.0 else -dy_c) - half_span
                        cy_o = ady_o if ady_o > 0.0 else 0.0
                        d_p = hypot(dx_c, cy_o) - r_o
                        if d_p >= halo_thr:
                            continue
                        if d_p < hard_thr and not is_ep and st != _STATIC_NEEDS_EXACT:
                            if st == _STATIC_FREE:
                                grid[cidx] = _STATIC_PAD_OWNER
                                owner[cidx] = p_idx
                            elif owner[cidx] != p_idx:
                                grid[cidx] = _STATIC_NEEDS_EXACT
                        else:
                            grid[cidx] = _STATIC_NEEDS_EXACT
            else:
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    st = grid[cidx]
                    if st == _STATIC_HARD_BLOCKED:
                        continue
                    d_p = _segment_to_pad_edge_dist((px, gy_mm[iy]), (px, gy_mm[iy]), p)
                    if d_p >= halo_thr:
                        continue
                    if d_p < hard_thr and not is_ep and st != _STATIC_NEEDS_EXACT:
                        if st == _STATIC_FREE:
                            grid[cidx] = _STATIC_PAD_OWNER
                            owner[cidx] = p_idx
                        elif owner[cidx] != p_idx:
                            grid[cidx] = _STATIC_NEEDS_EXACT
                    else:
                        grid[cidx] = _STATIC_NEEDS_EXACT

    def _mark_track_grid_pads(self, hw, step_halo, layer, ox, inv_g, nx, oy, ny, gx_mm, grid, gy_mm, owner):
        hypot = math.hypot
        # 4. Pads on layer (inline rect/circle fast-paths match _segment_to_pad_edge_dist bit-for-bit)
        min_clr = self._min_pclr_nostub
        max_clr = self._max_pclr_nostub
        hard_thr = hw + min_clr - 1e-6
        halo_thr = hw + max_clr + step_halo
        layer_sets = self._layer_set_by_pad
        ep_ids = self.ep_pad_ids
        snet_idx = self._snet_idx
        for p in self.pads:
            if layer not in layer_sets[p["_uid"]]:
                continue
            p_idx = snet_idx(str(p.get("net") or ""))
            px_p, py_p, phw, phh = p["x"], p["y"], p["hw"], p["hh"]
            is_ep = id(p) in ep_ids
            ix0 = max(0, int(math.floor((px_p - phw - halo_thr - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((px_p + phw + halo_thr - ox) * inv_g)))
            iy0 = max(0, int(math.floor((py_p - phh - halo_thr - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((py_p + phh + halo_thr - oy) * inv_g)))
            shape = str(p.get("shape", "")).lower()
            sw = float(p.get("size_w_mm", 0.0))
            sh = float(p.get("size_h_mm", 0.0))
            rot_r = float(p.get("rot_deg", 0.0)) % 360.0
            is_circ = (shape == "circle") or (sw <= 0.0 and sh <= 0.0)
            is_rot_aa = (
                rot_r <= 1e-9 or rot_r >= 360.0 - 1e-9
                or abs(rot_r - 90.0) <= 1e-9
                or abs(rot_r - 180.0) <= 1e-9
                or abs(rot_r - 270.0) <= 1e-9
            )
            is_aa_oval = (not is_circ) and (shape == "oval") and (abs(sw - sh) > 1e-6) and is_rot_aa
            is_aa_rect = (not is_circ) and (not is_aa_oval) and is_rot_aa
            r_circ = 0.5 * max(sw, sh, float(p.get("drill_mm", 0.0))) if is_circ else 0.0
            w_w = 2.0 * phw
            h_w = 2.0 * phh
            oval_horiz = w_w > h_w
            half_span = (0.5 * (w_w - h_w) if oval_horiz else 0.5 * (h_w - w_w)) if is_aa_oval else 0.0
            r_o = (0.5 * h_w if oval_horiz else 0.5 * w_w) if is_aa_oval else 0.0
            self._mark_track_pad_cells(
                ix0, ix1, gx_mm, ny, is_aa_rect, px_p, phw, iy0, iy1, grid, gy_mm, py_p, phh, hypot, halo_thr,
                hard_thr, is_ep, p_idx, owner, is_circ, r_circ, is_aa_oval, oval_horiz, half_span, r_o, p,
            )

    def _get_static_track_grid(self, layer: str, hw: float) -> tuple[bytearray, list[int]]:
        """Lazily rasterize static track obstacles (`0=FREE, 1=HARD_BLOCKED, 2=PAD_OWNER, 3=NEEDS_EXACT`)."""
        key = (layer, round(hw, 4))
        cached = self._static_track_cache.get(key)
        if cached is not None:
            return cached
        nx, ny = self.nx, self.ny
        gx_mm, gy_mm = self._gx_mm, self._gy_mm
        grid = bytearray(nx * ny)
        owner = [0] * (nx * ny)
        step_halo = 0.5 * math.sqrt(2.0) * self.grid_mm + 1e-4
        edge_m = self.edge_clearance_mm + hw
        edge_m_halo = edge_m + step_halo

        # 1. Board margin (rect strip slice fast-path + exact non-rect outline check)
        ox, oy, mx, my = self.origin_x, self.origin_y, self.max_x, self.max_y
        self._mark_track_grid_outline(ny, gy_mm, oy, edge_m, edge_m_halo, my, nx, gx_mm, ox, mx, grid)

        # 2. Keepout zones (disallow_tracks)
        ko_m = hw + 0.02
        ko_mh = ko_m + step_halo
        inv_g = 1.0 / self.grid_mm
        self._mark_track_grid_obstacles(
            layer, ko_mh, ox, inv_g, nx, oy, ny, gx_mm, grid, gy_mm, ko_m, hw, step_halo,
        )

        self._mark_track_grid_pads(hw, step_halo, layer, ox, inv_g, nx, oy, ny, gx_mm, grid, gy_mm, owner)

        # 5. Guard fine-pitch courtyards conservatively (upgrade PAD_OWNER -> NEEDS_EXACT)
        for cly, cx0, cy0, cx1, cy1 in self.fp_fine_pitch_courtyards:
            if cly != layer:
                continue
            ix0 = max(0, int(math.floor((cx0 - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((cx1 - ox) * inv_g)))
            iy0 = max(0, int(math.floor((cy0 - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((cy1 - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    if grid[cidx] == _STATIC_PAD_OWNER:
                        grid[cidx] = _STATIC_NEEDS_EXACT

        res = (grid, owner)
        self._static_track_cache[key] = res
        return res

    def _mark_via_grid_pads(self, r_via, ox, inv_g, nx, oy, ny, gx_mm, grid, gy_mm, hypot):
        # Pads: mark hard-blocked where even same-net vias fail; else NEEDS_EXACT within reach
        max_via_clr = max(self._max_pclr_nostub, self._via_pad_floor)
        min_via_clr = max(self._min_pclr_nostub, self._via_pad_floor)
        th_same_clr = max(0.15, self.pad_fanout_clr or 0.15)
        smd_hard_thr = r_via + min(0.05, min_via_clr) - 1e-6
        th_hard_thr = r_via + min(th_same_clr, min_via_clr) - 1e-6
        via_drill_min = self._via_drill_min
        ep_ids = self.ep_pad_ids
        vip_ids = self.vip_pad_ids
        for p in self.pads:
            px_p, py_p, phw, phh = p["x"], p["y"], p["hw"], p["hh"]
            p_drill = float(p.get("drill_mm") or 0.0)
            p_reach = max(r_via + max_via_clr, via_drill_min, (0.5 * self.via_drill + 0.5 * p_drill + 0.26) if p["ptype"] == "thru_hole" else 0.0) + 0.05
            is_ep = (id(p) in ep_ids) or (id(p) in vip_ids)
            is_smd = p["ptype"] == "smd"
            is_th = p["ptype"] == "thru_hole"
            drill_th = 0.5 * self.via_drill + 0.5 * p_drill + 0.26 - 1e-6
            shape = str(p.get("shape", "")).lower()
            sw = float(p.get("size_w_mm", 0.0))
            sh = float(p.get("size_h_mm", 0.0))
            rot_r = float(p.get("rot_deg", 0.0)) % 360.0
            is_circ = (shape == "circle") or (sw <= 0.0 and sh <= 0.0)
            is_rot_aa = (
                rot_r <= 1e-9 or rot_r >= 360.0 - 1e-9
                or abs(rot_r - 90.0) <= 1e-9
                or abs(rot_r - 180.0) <= 1e-9
                or abs(rot_r - 270.0) <= 1e-9
            )
            is_aa_oval = (not is_circ) and (shape == "oval") and (abs(sw - sh) > 1e-6) and is_rot_aa
            is_aa_rect = (not is_circ) and (not is_aa_oval) and is_rot_aa
            r_circ = 0.5 * max(sw, sh, p_drill) if is_circ else 0.0
            w_w = 2.0 * phw
            h_w = 2.0 * phh
            oval_horiz = w_w > h_w
            half_span = (0.5 * (w_w - h_w) if oval_horiz else 0.5 * (h_w - w_w)) if is_aa_oval else 0.0
            r_o = (0.5 * h_w if oval_horiz else 0.5 * w_w) if is_aa_oval else 0.0
            ix0 = max(0, int(math.floor((px_p - phw - p_reach - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((px_p + phw + p_reach - ox) * inv_g)))
            iy0 = max(0, int(math.floor((py_p - phh - p_reach - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((py_p + phh + p_reach - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                px = gx_mm[ix]
                dx_c = px - px_p
                adx = dx_c if dx_c >= 0.0 else -dx_c
                dx_p = adx - phw
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    if grid[cidx] == _STATIC_HARD_BLOCKED:
                        continue
                    py = gy_mm[iy]
                    if is_aa_rect:
                        dy_c = py - py_p
                        ady = dy_c if dy_c >= 0.0 else -dy_c
                        dy_p = ady - phh
                        if dx_p <= 0.0 and dy_p <= 0.0:
                            d_p = 0.0
                        elif dy_p <= 0.0:
                            d_p = dx_p
                        elif dx_p <= 0.0:
                            d_p = dy_p
                        else:
                            d_p = hypot(dx_p, dy_p)
                    elif is_circ:
                        d_p = hypot(dx_c, py - py_p) - r_circ
                    elif is_aa_oval:
                        if oval_horiz:
                            adx_o = adx - half_span
                            d_p = hypot(adx_o if adx_o > 0.0 else 0.0, py - py_p) - r_o
                        else:
                            dy_c = py - py_p
                            ady_o = (dy_c if dy_c >= 0.0 else -dy_c) - half_span
                            d_p = hypot(dx_c, ady_o if ady_o > 0.0 else 0.0) - r_o
                    else:
                        d_p = _segment_to_pad_edge_dist((px, py), (px, py), p)
                    if d_p >= p_reach:
                        continue
                    if is_smd and not is_ep and d_p < smd_hard_thr:
                        grid[cidx] = _STATIC_HARD_BLOCKED
                    elif is_th and (d_p < th_hard_thr or (p_drill > 0.0 and hypot(dx_c, py - py_p) < drill_th)):
                        grid[cidx] = _STATIC_HARD_BLOCKED
                    else:
                        grid[cidx] = _STATIC_NEEDS_EXACT

    def _mark_via_grid_outline(self, ny, gy_mm, oy, edge_m, my, nx, gx_mm, ox, mx, grid, r_via):
        non_rect = self._non_rect_outline_edges
        if not non_rect:
            full_row = bytearray([_STATIC_HARD_BLOCKED]) * ny
            iy_lo_b = 0
            while iy_lo_b < ny and gy_mm[iy_lo_b] < oy + edge_m:
                iy_lo_b += 1
            iy_hi_b = ny
            while iy_hi_b > 0 and gy_mm[iy_hi_b - 1] > my - edge_m:
                iy_hi_b -= 1
            top_hard = bytearray([_STATIC_HARD_BLOCKED]) * iy_lo_b
            bot_hard = bytearray([_STATIC_HARD_BLOCKED]) * (ny - iy_hi_b)
            for ix in range(nx):
                px = gx_mm[ix]
                row = ix * ny
                if px < ox + edge_m or px > mx - edge_m:
                    grid[row : row + ny] = full_row
                else:
                    if iy_lo_b:
                        grid[row : row + iy_lo_b] = top_hard
                    if iy_hi_b < ny:
                        grid[row + iy_hi_b : row + ny] = bot_hard
        else:
            for ix in range(nx):
                px = gx_mm[ix]
                row = ix * ny
                if px < ox + edge_m or px > mx - edge_m:
                    grid[row : row + ny] = bytearray([_STATIC_HARD_BLOCKED]) * ny
                    continue
                for iy in range(ny):
                    py = gy_mm[iy]
                    if py < oy + edge_m or py > my - edge_m or not self._in_board_margin(px, py, r_via):
                        grid[row + iy] = _STATIC_HARD_BLOCKED

    def _get_static_via_grid(self) -> bytearray:
        """Lazily rasterize board-wide static via feasibility (`0=FREE, 1=HARD_BLOCKED, 3=NEEDS_EXACT`)."""
        if self._static_via_grid is not None:
            return self._static_via_grid
        nx, ny = self.nx, self.ny
        gx_mm, gy_mm = self._gx_mm, self._gy_mm
        ox, oy, mx, my = self.origin_x, self.origin_y, self.max_x, self.max_y
        inv_g = 1.0 / self.grid_mm
        r_via = self.via_radius
        edge_m = self.edge_clearance_mm + r_via
        grid = bytearray(nx * ny)
        self._mark_via_grid_outline(ny, gy_mm, oy, edge_m, my, nx, gx_mm, ox, mx, grid, r_via)

        ko_m = r_via + 0.02
        for poly, (bx0, by0, bx1, by1), zlayers, _, dis_v in self._compiled_keepouts:
            if not dis_v:
                continue
            if zlayers and "*.Cu" not in zlayers and not any(cl in zlayers for cl in self.board_copper_layers):
                continue
            ix0 = max(0, int(math.floor((bx0 - ko_m - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((bx1 + ko_m - ox) * inv_g)))
            iy0 = max(0, int(math.floor((by0 - ko_m - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((by1 + ko_m - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                px = gx_mm[ix]
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    cidx = row + iy
                    if grid[cidx] == _STATIC_HARD_BLOCKED:
                        continue
                    py = gy_mm[iy]
                    if point_in_outlines((px, py), [poly]) or _min_dist_to_poly_edges((px, py), poly) < ko_m:
                        grid[cidx] = _STATIC_HARD_BLOCKED

        npth_r = self._npth_req + r_via
        hypot = math.hypot
        for hx, hy, hr in self.npth:
            r_hard = hr + npth_r
            ix0 = max(0, int(math.floor((hx - r_hard - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((hx + r_hard - ox) * inv_g)))
            iy0 = max(0, int(math.floor((hy - r_hard - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((hy + r_hard - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                dxh = gx_mm[ix] - hx
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    if grid[row + iy] != _STATIC_HARD_BLOCKED and hypot(dxh, gy_mm[iy] - hy) < r_hard:
                        grid[row + iy] = _STATIC_HARD_BLOCKED

        # EP interiors & fine-pitch escape corridors depend on net -> mark NEEDS_EXACT
        ep_m = r_via + 0.15
        for info in self.fp_ep_info.values():
            if not info.get("has_ep") or info.get("interior_bbox") is None:
                continue
            bx0, by0, bx1, by1 = info["interior_bbox"]
            ix0 = max(0, int(math.floor((bx0 - ep_m - ox) * inv_g)))
            ix1 = min(nx - 1, int(math.ceil((bx1 + ep_m - ox) * inv_g)))
            iy0 = max(0, int(math.floor((by0 - ep_m - oy) * inv_g)))
            iy1 = min(ny - 1, int(math.ceil((by1 + ep_m - oy) * inv_g)))
            for ix in range(ix0, ix1 + 1):
                row = ix * ny
                for iy in range(iy0, iy1 + 1):
                    if grid[row + iy] == _STATIC_FREE:
                        grid[row + iy] = _STATIC_NEEDS_EXACT

        if self.fp_corridor_bins:
            corr_m = r_via + self._max_net_clr + 0.25
            seen_rays: set[tuple] = set()
            for rays in self.fp_corridor_bins.values():
                for ray in rays:
                    if ray[6] or ray in seen_rays:
                        continue
                    seen_rays.add(ray)
                    _, _, rax, ray_y, rbx, rby, _ = ray
                    ix0 = max(0, int(math.floor((min(rax, rbx) - corr_m - ox) * inv_g)))
                    ix1 = min(nx - 1, int(math.ceil((max(rax, rbx) + corr_m - ox) * inv_g)))
                    iy0 = max(0, int(math.floor((min(ray_y, rby) - corr_m - oy) * inv_g)))
                    iy1 = min(ny - 1, int(math.ceil((max(ray_y, rby) + corr_m - oy) * inv_g)))
                    for ix in range(ix0, ix1 + 1):
                        row = ix * ny
                        for iy in range(iy0, iy1 + 1):
                            if grid[row + iy] == _STATIC_FREE:
                                grid[row + iy] = _STATIC_NEEDS_EXACT

        self._mark_via_grid_pads(r_via, ox, inv_g, nx, oy, ny, gx_mm, grid, gy_mm, hypot)

        self._static_via_grid = grid
        return grid

    def static_cell_state(
        self, layer: str, ix: int, iy: int, hw: float, *, is_via: bool = False
    ) -> tuple[int, str]:
        """Return `(static_state, owner_net)` for a grid cell (`0=FREE, 1=HARD, 2=PAD_OWNER, 3=EXACT`)."""
        if not (0 <= ix < self.nx and 0 <= iy < self.ny):
            return _STATIC_HARD_BLOCKED, ""
        cidx = ix * self.ny + iy
        if is_via:
            vgrid = self._get_static_via_grid()
            return int(vgrid[cidx]), ""
        tgrid, owner = self._get_static_track_grid(layer, hw)
        st = int(tgrid[cidx])
        if st == _STATIC_PAD_OWNER:
            return st, self._idx_to_snet[owner[cidx]]
        return st, ""

    def is_static_blocked(
        self, layer: str, x: float, y: float, hw: float, *, net: str = "", is_via: bool = False
    ) -> bool:
        """Public Pillar-4 query: True if `(x, y)` is statically blocked for `net` on `layer`."""
        ix = int(round((x - self.origin_x) / self.grid_mm))
        iy = int(round((y - self.origin_y) / self.grid_mm))
        if not (0 <= ix < self.nx and 0 <= iy < self.ny):
            return True
        if abs(x - self._gx_mm[ix]) > 1e-4 or abs(y - self._gy_mm[iy]) > 1e-4:
            r_chk = self.via_radius if is_via else hw
            if self.in_keepout_point(x, y, layer, r_chk, is_via=is_via):
                return True
            for hx, hy, hr in self.npth:
                if math.hypot(x - hx, y - hy) < hr + r_chk + self._npth_req:
                    return True
            return False
        st, owner_net = self.static_cell_state(layer, ix, iy, hw, is_via=is_via)
        if st == _STATIC_HARD_BLOCKED:
            return True
        if (not is_via) and st == _STATIC_PAD_OWNER and net:
            return (owner_net != net) and (self.pair_partner.get(net) != owner_net)
        return False

    def _seg_in_any_courtyard(
        self, layer: str, x1: float, y1: float, x2: float, y2: float, *, fine_pitch_only: bool = False
    ) -> bool:
        """Return True if an outer-layer segment intersects any (or fine-pitch) footprint courtyard on the same side."""
        cshapes = self.fp_fine_pitch_courtyard_shapes if fine_pitch_only else self.fp_courtyard_shapes
        if layer not in ("F.Cu", "B.Cu") or not cshapes:
            return False
        smin_x, smax_x = (x1, x2) if x1 <= x2 else (x2, x1)
        smin_y, smax_y = (y1, y2) if y1 <= y2 else (y2, y1)
        dx, dy = x2 - x1, y2 - y1
        for cly, cx0, cy0, cx1, cy1, polys_opt in cshapes:
            if cly != layer:
                continue
            if smax_x < cx0 or smin_x > cx1 or smax_y < cy0 or smin_y > cy1:
                continue
            # Liang-Barsky exact segment-box intersection
            t0, t1 = 0.0, 1.0
            hit = True
            for p_v, q_v in ((-dx, x1 - cx0), (dx, cx1 - x1), (-dy, y1 - cy0), (dy, cy1 - y1)):
                if abs(p_v) <= 1e-12:
                    if q_v < 0.0:
                        hit = False
                        break
                else:
                    r_v = q_v / p_v
                    if p_v < 0.0:
                        if r_v > t1:
                            hit = False
                            break
                        if r_v > t0:
                            t0 = r_v
                    else:
                        if r_v < t0:
                            hit = False
                            break
                        if r_v < t1:
                            t1 = r_v
            if hit and t0 <= t1:
                if polys_opt is None:
                    return True
                if any(_seg_intersects_poly_inset(x1, y1, x2, y2, poly, 0.03) for poly in polys_opt):
                    return True
        return False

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

    def _point_ok_exact(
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
        """Exact uncached reference point feasibility check (retained for parity verification)."""
        r_check = self.via_radius if is_via else hw
        if self._point_zone_or_antipad_blocked(net, layer, x, y, is_via):
            return False
        if self.in_keepout_point(x, y, layer, r_check, is_via=is_via):
            return False
        if is_via and self._via_hits_ep_interior(
            x, y, r_check, allow_ep_ref=str(allow_ep_pad["ref"]) if allow_ep_pad else None, net=net
        ):
            return False
        if is_via and allow_ep_pad is None and (not stub_mode) and self._via_hits_fp_corridor(net, x, y):
            return False
        for hx, hy, hr in self.npth:
            if math.hypot(x - hx, y - hy) < hr + r_check + max(0.30, self.base_clearance):
                return False

        for p in self._near_pads(x, y, x, y):
            if allow_ep_pad is not None and p is allow_ep_pad:
                continue
            if is_via and p["ptype"] == "smd" and p["net"] == net:
                if id(p) in self.ep_pad_ids or id(p) in self.vip_pad_ids:
                    continue
                if _segment_to_pad_edge_dist((x, y), (x, y), p) < r_check + 0.05:
                    return False
                continue
            if p["net"] == net:
                if is_via and p["ptype"] == "thru_hole":
                    d_th = _segment_to_pad_edge_dist((x, y), (x, y), p)
                    if d_th < r_check + max(0.15, self.pad_fanout_clr or 0.15):
                        return False
                    p_drill = float(p.get("drill_mm") or 0.0)
                    if p_drill > 0.0 and math.hypot(x - p["x"], y - p["y"]) < 0.5 * self.via_drill + 0.5 * p_drill + 0.26:
                        return False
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

        pfc = self.pad_fanout_clr
        bga_clr = self.bga_vip_via_clr
        bga_box = self._pt_bga_via_box(x, y) if (is_via and bga_clr is not None) else None
        pt_in_cy = (
            (not is_via)
            and layer in ("F.Cu", "B.Cu")
            and pfc is not None
            and self._seg_in_any_courtyard(layer, x, y, x, y, fine_pitch_only=False)
        )
        for vn, vx, vy, vrad in self._near_vias(x, y, x, y):
            d_via = math.hypot(x - vx, y - vy)
            if vn == net:
                if is_via and 1e-4 < d_via < vrad + r_check + 0.15:
                    return False
                continue
            clr_v = self.req_clearance(net, vn)
            if pt_in_cy and clr_v > pfc and self._seg_in_any_courtyard(layer, vx, vy, vx, vy, fine_pitch_only=False):
                clr_v = pfc
            if bga_box is not None and clr_v > bga_clr and bga_box[0] <= vx <= bga_box[2] and bga_box[1] <= vy <= bga_box[3]:
                clr_v = bga_clr
            if d_via < vrad + r_check + clr_v:
                return False

        chk_layers = self.board_copper_layers if is_via else [layer]
        for cl in chk_layers:
            for sn, sx1, sy1, sx2, sy2, shw in self._near_segs(cl, x, y, x, y):
                if sn == net:
                    continue
                clr_s = self.req_clearance(net, sn)
                if pt_in_cy and clr_s > pfc and self._seg_in_any_courtyard(cl, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                    clr_s = pfc
                if bga_box is not None and clr_s > bga_clr:
                    clr_s = self._bga_track_clr(clr_s, sx1, sy1, sx2, sy2, bga_box, bga_clr)
                if point_to_segment_dist((x, y), (sx1, sy1), (sx2, sy2)) < shw + r_check + clr_s:
                    return False
        return True

    def _point_clear_of_tracks(
        self, is_via, layer, r_check, max_clr, x, y, sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh, net, clr_cache, req_clr,
        pt_in_cy, pfc, bga_box=None, bga_clr=None,
    ):
        chk_layers = self.board_copper_layers if is_via else (layer,)
        q_s = r_check + max_clr - 1.0 + 1e-4
        if q_s < 0.0:
            q_s = 0.0
        sgx0 = int((x - q_s) // 2)
        sgx1 = int((x + q_s) // 2)
        sgy0 = int((y - q_s) // 2)
        sgy1 = int((y + q_s) // 2)
        single_s = (sgx0 == sgx1 and sgy0 == sgy1 and sg_gx0 <= sgx0 <= sg_gx1 and sg_gy0 <= sgy0 <= sg_gy1)
        for cl in chk_layers:
            lf = self._seg_flat.get(cl)
            if lf is None:
                continue
            sov = self._seg_overflow[cl]
            if single_s and not sov:
                for _, sn, sx1, sy1, sx2, sy2, shw, min_x, max_x, min_y, max_y, _ in lf[(sgx0 - sg_gx0) * nh + (sgy0 - sg_gy0)]:
                    if sn == net:
                        continue
                    clr_s = clr_cache.get((net, sn))
                    if clr_s is None:
                        clr_s = req_clr(net, sn)
                    if pt_in_cy and clr_s > pfc and self._seg_in_any_courtyard(cl, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                        clr_s = pfc
                    if bga_box is not None and clr_s > bga_clr:
                        clr_s = self._bga_track_clr(clr_s, sx1, sy1, sx2, sy2, bga_box, bga_clr)
                    reach = shw + r_check + clr_s
                    if x + reach < min_x or x - reach > max_x or y + reach < min_y or y - reach > max_y:
                        continue
                    if point_to_segment_dist((x, y), (sx1, sy1), (sx2, sy2)) < reach:
                        return False
            else:
                ep = self._seg_query_epoch + 1
                self._seg_query_epoch = ep
                seen = self._seg_seen_epoch
                cgx0 = sgx0 if sgx0 >= sg_gx0 else sg_gx0
                cgx1 = sgx1 if sgx1 <= sg_gx1 else sg_gx1
                cgy0 = sgy0 if sgy0 >= sg_gy0 else sg_gy0
                cgy1 = sgy1 if sgy1 <= sg_gy1 else sg_gy1
                for gx in range(cgx0, cgx1 + 1):
                    base = (gx - sg_gx0) * nh - sg_gy0
                    for gy in range(cgy0, cgy1 + 1):
                        for uid, sn, sx1, sy1, sx2, sy2, shw, min_x, max_x, min_y, max_y, _ in lf[base + gy]:
                            if seen[uid] == ep:
                                continue
                            seen[uid] = ep
                            if sn == net:
                                continue
                            clr_s = clr_cache.get((net, sn))
                            if clr_s is None:
                                clr_s = req_clr(net, sn)
                            if pt_in_cy and clr_s > pfc and self._seg_in_any_courtyard(cl, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                                clr_s = pfc
                            if bga_box is not None and clr_s > bga_clr:
                                clr_s = self._bga_track_clr(clr_s, sx1, sy1, sx2, sy2, bga_box, bga_clr)
                            reach = shw + r_check + clr_s
                            if x + reach < min_x or x - reach > max_x or y + reach < min_y or y - reach > max_y:
                                continue
                            if point_to_segment_dist((x, y), (sx1, sy1), (sx2, sy2)) < reach:
                                return False
                if sov:
                    for uid, sn, sx1, sy1, sx2, sy2, shw, min_x, max_x, min_y, max_y, _ in sov:
                        if seen[uid] == ep:
                            continue
                        seen[uid] = ep
                        if sn == net:
                            continue
                        clr_s = clr_cache.get((net, sn))
                        if clr_s is None:
                            clr_s = req_clr(net, sn)
                        if pt_in_cy and clr_s > pfc and self._seg_in_any_courtyard(cl, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                            clr_s = pfc
                        if bga_box is not None and clr_s > bga_clr:
                            clr_s = self._bga_track_clr(clr_s, sx1, sy1, sx2, sy2, bga_box, bga_clr)
                        reach = shw + r_check + clr_s
                        if x + reach < min_x or x - reach > max_x or y + reach < min_y or y - reach > max_y:
                            continue
                        if point_to_segment_dist((x, y), (sx1, sy1), (sx2, sy2)) < reach:
                            return False
        return True

    def _dynamic_point_ok(self, net: str, layer: str, x: float, y: float, r_check: float, is_via: bool, stub_mode: bool) -> bool:
        """Zero-allocation flat-grid check against dynamic vias and segments for a point."""
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        max_clr = self._max_net_clr
        q_v = r_check + (max(0.15, max_clr) if is_via else max_clr) - 1.0 + 1e-4
        if q_v < 0.0:
            q_v = 0.0
        gx0 = int((x - q_v) // 2)
        gx1 = int((x + q_v) // 2)
        gy0 = int((y - q_v) // 2)
        gy1 = int((y + q_v) // 2)
        vf = self._via_flat
        vov = self._via_overflow
        clr_cache = self._clr_cache
        req_clr = self.req_clearance
        pfc = self.pad_fanout_clr
        bga_clr = self.bga_vip_via_clr
        bga_box = self._pt_bga_via_box(x, y) if (is_via and bga_clr is not None) else None
        pt_in_cy = (
            (not is_via)
            and layer in ("F.Cu", "B.Cu")
            and pfc is not None
            and self._seg_in_any_courtyard(layer, x, y, x, y, fine_pitch_only=False)
        )
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not vov:
            for _, vn, vx, vy, vrad, _ in vf[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                if vn == net:
                    if is_via:
                        d_via = math.hypot(x - vx, y - vy)
                        if 1e-4 < d_via < vrad + r_check + 0.15:
                            return False
                    continue
                clr = clr_cache.get((net, vn))
                if clr is None:
                    clr = req_clr(net, vn)
                if pt_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, vx, vy, vx, vy, fine_pitch_only=False):
                    clr = pfc
                if bga_box is not None and clr > bga_clr and bga_box[0] <= vx <= bga_box[2] and bga_box[1] <= vy <= bga_box[3]:
                    clr = bga_clr
                if math.hypot(x - vx, y - vy) < vrad + r_check + clr:
                    return False
        else:
            ep = self._via_query_epoch + 1
            self._via_query_epoch = ep
            seen = self._via_seen_epoch
            cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
            cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
            cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
            cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
            for gx in range(cgx0, cgx1 + 1):
                base = (gx - sg_gx0) * nh - sg_gy0
                for gy in range(cgy0, cgy1 + 1):
                    for uid, vn, vx, vy, vrad, _ in vf[base + gy]:
                        if seen[uid] == ep:
                            continue
                        seen[uid] = ep
                        if vn == net:
                            if is_via:
                                d_via = math.hypot(x - vx, y - vy)
                                if 1e-4 < d_via < vrad + r_check + 0.15:
                                    return False
                            continue
                        clr = clr_cache.get((net, vn))
                        if clr is None:
                            clr = req_clr(net, vn)
                        if pt_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, vx, vy, vx, vy, fine_pitch_only=False):
                            clr = pfc
                        if bga_box is not None and clr > bga_clr and bga_box[0] <= vx <= bga_box[2] and bga_box[1] <= vy <= bga_box[3]:
                            clr = bga_clr
                        if math.hypot(x - vx, y - vy) < vrad + r_check + clr:
                            return False
            if vov:
                for uid, vn, vx, vy, vrad, _ in vov:
                    if seen[uid] == ep:
                        continue
                    seen[uid] = ep
                    if vn == net:
                        if is_via:
                            d_via = math.hypot(x - vx, y - vy)
                            if 1e-4 < d_via < vrad + r_check + 0.15:
                                return False
                        continue
                    clr = clr_cache.get((net, vn))
                    if clr is None:
                        clr = req_clr(net, vn)
                    if pt_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, vx, vy, vx, vy, fine_pitch_only=False):
                        clr = pfc
                    if bga_box is not None and clr > bga_clr and bga_box[0] <= vx <= bga_box[2] and bga_box[1] <= vy <= bga_box[3]:
                        clr = bga_clr
                    if math.hypot(x - vx, y - vy) < vrad + r_check + clr:
                        return False

        return self._point_clear_of_tracks(
            is_via, layer, r_check, max_clr, x, y, sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh, net, clr_cache, req_clr,
            pt_in_cy, pfc, bga_box, bga_clr,
        )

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
        if is_via and allow_ep_pad is None and not stub_mode and self._static_via_grid is not None:
            ix = int(round((x - self.origin_x) / self.grid_mm))
            iy = int(round((y - self.origin_y) / self.grid_mm))
            if 0 <= ix < self.nx and 0 <= iy < self.ny and abs(x - self._gx_mm[ix]) <= 1e-4 and abs(y - self._gy_mm[iy]) <= 1e-4:
                sv = self._static_via_grid[ix * self.ny + iy]
                if sv == _STATIC_HARD_BLOCKED:
                    return False
                if sv == _STATIC_FREE:
                    return self._dynamic_point_ok(net, layer, x, y, r_check, True, False)

        if self._point_zone_or_antipad_blocked(net, layer, x, y, is_via):
            return False
        if self.in_keepout_point(x, y, layer, r_check, is_via=is_via):
            return False
        if is_via and self._via_hits_ep_interior(
            x, y, r_check, allow_ep_ref=str(allow_ep_pad["ref"]) if allow_ep_pad else None, net=net
        ):
            return False
        if is_via and allow_ep_pad is None and (not stub_mode) and self._via_hits_fp_corridor(net, x, y):
            return False
        npth_req = r_check + self._npth_req
        for hx, hy, hr in self.npth:
            if math.hypot(x - hx, y - hy) < hr + npth_req:
                return False

        # Flat pad scan (layer-filtered when not via)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        pad_reach = r_check + (max(self._max_pclr_nostub, self._via_pad_floor) if is_via else self._max_pclr_nostub)
        if is_via:
            pad_reach = max(pad_reach, self._via_drill_min, 0.5 * self.via_drill + 0.5 * self._max_pad_drill + 0.26)
        q_p = pad_reach - 1.5 + 1e-4
        if q_p < 0.0:
            q_p = 0.0
        gx0 = int((x - q_p) // 2)
        gx1 = int((x + q_p) // 2)
        gy0 = int((y - q_p) // 2)
        gy1 = int((y + q_p) // 2)
        pf = self._pad_flat_all if is_via else self._pad_flat_by_layer.get(layer)
        pov = self._pad_overflow_all if is_via else self._pad_overflow_by_layer.get(layer, ())
        if pf is not None:
            via_floor = self._via_pad_floor
            via_drill_min = self._via_drill_min
            via_drill_h = 0.5 * self.via_drill
            th_same_clr = max(0.15, self.pad_fanout_clr or 0.15)
            ep_ids = self.ep_pad_ids
            vip_ids = self.vip_pad_ids
            if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not pov:
                cands = pf[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]
            else:
                ep = self._pad_query_epoch + 1
                self._pad_query_epoch = ep
                seen = self._pad_seen_epoch
                cands_dedup: list[tuple] = []
                cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
                cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
                cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
                cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
                for gx in range(cgx0, cgx1 + 1):
                    base = (gx - sg_gx0) * nh - sg_gy0
                    for gy in range(cgy0, cgy1 + 1):
                        for tup in pf[base + gy]:
                            uid = tup[0]
                            if seen[uid] != ep:
                                seen[uid] = ep
                                cands_dedup.append(tup)
                if pov:
                    for tup in pov:
                        uid = tup[0]
                        if seen[uid] != ep:
                            seen[uid] = ep
                            cands_dedup.append(tup)
                cands = cands_dedup
            for _, pnet, px, py, phw, phh, p in cands:
                if allow_ep_pad is not None and p is allow_ep_pad:
                    continue
                if abs(px - x) > phw + pad_reach or abs(py - y) > phh + pad_reach:
                    continue
                if is_via and p["ptype"] == "smd" and pnet == net:
                    if id(p) in ep_ids or id(p) in vip_ids:
                        continue
                    if _segment_to_pad_edge_dist((x, y), (x, y), p) < r_check + 0.05:
                        return False
                    continue
                if pnet == net:
                    if is_via and p["ptype"] == "thru_hole":
                        if _segment_to_pad_edge_dist((x, y), (x, y), p) < r_check + th_same_clr:
                            return False
                        p_drill = float(p.get("drill_mm") or 0.0)
                        if p_drill > 0.0 and math.hypot(x - px, y - py) < via_drill_h + 0.5 * p_drill + 0.26:
                            return False
                    continue
                d = _segment_to_pad_edge_dist((x, y), (x, y), p)
                clr = self._pad_clearance(net, p, stub_mode=stub_mode)
                if is_via:
                    if clr < via_floor:
                        clr = via_floor
                    if d < via_drill_min:
                        return False
                    if p["ptype"] == "thru_hole":
                        p_drill = float(p.get("drill_mm") or 0.0)
                        if p_drill > 0.0 and math.hypot(x - px, y - py) < via_drill_h + 0.5 * p_drill + 0.26:
                            return False
                if d < r_check + clr:
                    return False

        return self._dynamic_point_ok(net, layer, x, y, r_check, is_via, stub_mode)

    def _seg_ok_exact(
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
        """Exact uncached reference segment feasibility check (retained for parity verification)."""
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

        pfc = self.pad_fanout_clr
        bga_clr = self.bga_vip_via_clr
        seg_bga_boxes = (
            tuple(b for b in self._bga_via_clr_boxes if _segment_intersects_box_liang_barsky((x1, y1), (x2, y2), b[0], b[1], b[2], b[3]))
            if (bga_clr is not None and self._bga_via_clr_boxes) else ()
        )
        seg_in_cy = (
            layer in ("F.Cu", "B.Cu")
            and pfc is not None
            and self._seg_in_any_courtyard(layer, x1, y1, x2, y2, fine_pitch_only=False)
        )
        for vn, vx, vy, vrad in self._near_vias(x1, y1, x2, y2):
            if vn == net:
                continue
            if abs(vx - cx_m) > half_dx + vrad + 1.2 or abs(vy - cy_m) > half_dy + vrad + 1.2:
                continue
            clr_v = self._via_clr_for_seg(
                self.req_clearance(net, vn), vx, vy, seg_in_cy, layer, pfc,
                stub_mode and layer in self.plane_layers, seg_bga_boxes, bga_clr,
            )
            if point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) < vrad + hw + clr_v:
                return False

        seg_min_x, seg_max_x = min(x1, x2), max(x1, x2)
        seg_min_y, seg_max_y = min(y1, y2), max(y1, y2)
        for sn, sx1, sy1, sx2, sy2, shw in self._near_segs(layer, x1, y1, x2, y2):
            if sn == net:
                continue
            clr = self.req_clearance(net, sn)
            if seg_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                clr = pfc
            reach = hw + shw + clr + 0.05
            if seg_max_x + reach < min(sx1, sx2) or seg_min_x - reach > max(sx1, sx2):
                continue
            if seg_max_y + reach < min(sy1, sy2) or seg_min_y - reach > max(sy1, sy2):
                continue
            if segment_to_segment_dist((x1, y1), (x2, y2), (sx1, sy1), (sx2, sy2)) < shw + hw + clr:
                return False
        return True

    def _segment_clear_of_tracks(
        self, layer, gx0, gx1, gy0, gy1, sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh, net, clr_cache, req_clr, seg_in_cy,
        pfc, hw, seg_max_x, seg_min_x, seg_max_y, seg_min_y, x1, y1, x2, y2,
    ):
        lf = self._seg_flat.get(layer)
        if lf is None:
            return True
        sov = self._seg_overflow[layer]
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not sov:
            for _, sn, sx1, sy1, sx2, sy2, shw, smin_x, smax_x, smin_y, smax_y, _ in lf[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                if sn == net:
                    continue
                clr = clr_cache.get((net, sn))
                if clr is None:
                    clr = req_clr(net, sn)
                if seg_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                    clr = pfc
                reach = hw + shw + clr + 0.05
                if seg_max_x + reach < smin_x or seg_min_x - reach > smax_x or seg_max_y + reach < smin_y or seg_min_y - reach > smax_y:
                    continue
                if segment_to_segment_dist((x1, y1), (x2, y2), (sx1, sy1), (sx2, sy2)) < shw + hw + clr:
                    return False
            return True

        ep = self._seg_query_epoch + 1
        self._seg_query_epoch = ep
        seen = self._seg_seen_epoch
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                for uid, sn, sx1, sy1, sx2, sy2, shw, smin_x, smax_x, smin_y, smax_y, _ in lf[base + gy]:
                    if seen[uid] == ep:
                        continue
                    seen[uid] = ep
                    if sn == net:
                        continue
                    clr = clr_cache.get((net, sn))
                    if clr is None:
                        clr = req_clr(net, sn)
                    if seg_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                        clr = pfc
                    reach = hw + shw + clr + 0.05
                    if seg_max_x + reach < smin_x or seg_min_x - reach > smax_x or seg_max_y + reach < smin_y or seg_min_y - reach > smax_y:
                        continue
                    if segment_to_segment_dist((x1, y1), (x2, y2), (sx1, sy1), (sx2, sy2)) < shw + hw + clr:
                        return False
        if sov:
            for uid, sn, sx1, sy1, sx2, sy2, shw, smin_x, smax_x, smin_y, smax_y, _ in sov:
                if seen[uid] == ep:
                    continue
                seen[uid] = ep
                if sn == net:
                    continue
                clr = clr_cache.get((net, sn))
                if clr is None:
                    clr = req_clr(net, sn)
                if seg_in_cy and clr > pfc and self._seg_in_any_courtyard(layer, sx1, sy1, sx2, sy2, fine_pitch_only=False):
                    clr = pfc
                reach = hw + shw + clr + 0.05
                if seg_max_x + reach < smin_x or seg_min_x - reach > smax_x or seg_max_y + reach < smin_y or seg_min_y - reach > smax_y:
                    continue
                if segment_to_segment_dist((x1, y1), (x2, y2), (sx1, sy1), (sx2, sy2)) < shw + hw + clr:
                    return False
        return True

    def _dynamic_seg_ok(
        self,
        net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        hw: float,
        seg_min_x: float,
        seg_max_x: float,
        seg_min_y: float,
        seg_max_y: float,
        cx_m: float,
        cy_m: float,
        half_dx: float,
        half_dy: float,
        stub_mode: bool,
    ) -> bool:
        """Zero-allocation flat-grid check against dynamic vias and segments."""
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        max_clr = self._max_net_clr
        q_v = hw + max_clr - 1.0 + 1e-4
        if q_v < 0.0:
            q_v = 0.0
        gx0 = int((seg_min_x - q_v) // 2)
        gx1 = int((seg_max_x + q_v) // 2)
        gy0 = int((seg_min_y - q_v) // 2)
        gy1 = int((seg_max_y + q_v) // 2)
        vf = self._via_flat
        vov = self._via_overflow
        clr_cache = self._clr_cache
        req_clr = self.req_clearance
        is_plane_stub = stub_mode and layer in self.plane_layers
        v_reach_dx = half_dx + 1.2
        v_reach_dy = half_dy + 1.2
        pfc = self.pad_fanout_clr
        bga_clr = self.bga_vip_via_clr
        seg_bga_boxes = (
            tuple(b for b in self._bga_via_clr_boxes if _segment_intersects_box_liang_barsky((x1, y1), (x2, y2), b[0], b[1], b[2], b[3]))
            if (bga_clr is not None and self._bga_via_clr_boxes) else ()
        )
        seg_in_cy = (
            layer in ("F.Cu", "B.Cu")
            and pfc is not None
            and self._seg_in_any_courtyard(layer, x1, y1, x2, y2, fine_pitch_only=False)
        )
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not vov:
            for _, vn, vx, vy, vrad, _ in vf[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                if vn == net or abs(vx - cx_m) > v_reach_dx + vrad or abs(vy - cy_m) > v_reach_dy + vrad:
                    continue
                clr_v = clr_cache.get((net, vn))
                if clr_v is None:
                    clr_v = req_clr(net, vn)
                clr_v = self._via_clr_for_seg(clr_v, vx, vy, seg_in_cy, layer, pfc, is_plane_stub, seg_bga_boxes, bga_clr)
                if point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) < vrad + hw + clr_v:
                    return False
        else:
            ep = self._via_query_epoch + 1
            self._via_query_epoch = ep
            seen = self._via_seen_epoch
            cgx0, cgx1 = max(gx0, sg_gx0), min(gx1, sg_gx1)
            cgy0, cgy1 = max(gy0, sg_gy0), min(gy1, sg_gy1)
            for gx in range(cgx0, cgx1 + 1):
                base = (gx - sg_gx0) * nh - sg_gy0
                for gy in range(cgy0, cgy1 + 1):
                    for uid, vn, vx, vy, vrad, _ in vf[base + gy]:
                        if seen[uid] == ep:
                            continue
                        seen[uid] = ep
                        if vn == net or abs(vx - cx_m) > v_reach_dx + vrad or abs(vy - cy_m) > v_reach_dy + vrad:
                            continue
                        clr_v = clr_cache.get((net, vn))
                        if clr_v is None:
                            clr_v = req_clr(net, vn)
                        clr_v = self._via_clr_for_seg(clr_v, vx, vy, seg_in_cy, layer, pfc, is_plane_stub, seg_bga_boxes, bga_clr)
                        if point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) < vrad + hw + clr_v:
                            return False
            for uid, vn, vx, vy, vrad, _ in vov:
                if seen[uid] == ep:
                    continue
                seen[uid] = ep
                if vn == net or abs(vx - cx_m) > v_reach_dx + vrad or abs(vy - cy_m) > v_reach_dy + vrad:
                    continue
                clr_v = clr_cache.get((net, vn))
                if clr_v is None:
                    clr_v = req_clr(net, vn)
                clr_v = self._via_clr_for_seg(clr_v, vx, vy, seg_in_cy, layer, pfc, is_plane_stub, seg_bga_boxes, bga_clr)
                if point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) < vrad + hw + clr_v:
                    return False

        return self._segment_clear_of_tracks(
            layer, gx0, gx1, gy0, gy1, sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh, net, clr_cache, req_clr, seg_in_cy, pfc,
            hw, seg_max_x, seg_min_x, seg_max_y, seg_min_y, x1, y1, x2, y2,
        )

    def _seg_ok_static_pads(
        self,
        net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        hw: float,
        seg_min_x: float,
        seg_max_x: float,
        seg_min_y: float,
        seg_max_y: float,
        cx_m: float,
        cy_m: float,
        half_dx: float,
        half_dy: float,
        stub_mode: bool,
        ignore_pad_ids: set[int] | None,
    ) -> bool:
        if self.in_keepout_seg(x1, y1, x2, y2, layer, hw):
            return False
        npth_req = hw + self._npth_req
        for hx, hy, hr in self.npth:
            if point_to_segment_dist((hx, hy), (x1, y1), (x2, y2)) < hr + npth_req:
                return False
        pf = self._pad_flat_by_layer.get(layer)
        if pf is None:
            return True
        pov = self._pad_overflow_by_layer[layer]
        pad_reach = hw + self._seg_pad_reach_extra
        q_p = max(0.0, hw + self._max_pclr_nostub - 1.5 + 1e-4)
        gx0 = int((seg_min_x - q_p) // 2)
        gx1 = int((seg_max_x + q_p) // 2)
        gy0 = int((seg_min_y - q_p) // 2)
        gy1 = int((seg_max_y + q_p) // 2)
        sg_gx0, sg_gx1, sg_gy0, sg_gy1, nh = self._sg_gx0, self._sg_gx1, self._sg_gy0, self._sg_gy1, self._sg_nh
        dx_lim = half_dx + pad_reach
        dy_lim = half_dy + pad_reach
        if gx0 == gx1 and gy0 == gy1 and sg_gx0 <= gx0 <= sg_gx1 and sg_gy0 <= gy0 <= sg_gy1 and not pov:
            for _, pnet, px, py, phw, phh, p in pf[(gx0 - sg_gx0) * nh + (gy0 - sg_gy0)]:
                if pnet == net:
                    continue
                if ignore_pad_ids and id(p) in ignore_pad_ids:
                    continue
                if abs(px - cx_m) > dx_lim + phw or abs(py - cy_m) > dy_lim + phh:
                    continue
                if _segment_to_pad_edge_dist((x1, y1), (x2, y2), p) < hw + self._pad_clearance(net, p, stub_mode=stub_mode):
                    return False
            return True
        ep = self._pad_query_epoch + 1
        self._pad_query_epoch = ep
        seen = self._pad_seen_epoch
        cgx0 = gx0 if gx0 >= sg_gx0 else sg_gx0
        cgx1 = gx1 if gx1 <= sg_gx1 else sg_gx1
        cgy0 = gy0 if gy0 >= sg_gy0 else sg_gy0
        cgy1 = gy1 if gy1 <= sg_gy1 else sg_gy1
        for gx in range(cgx0, cgx1 + 1):
            base = (gx - sg_gx0) * nh - sg_gy0
            for gy in range(cgy0, cgy1 + 1):
                for uid, pnet, px, py, phw, phh, p in pf[base + gy]:
                    if seen[uid] == ep:
                        continue
                    seen[uid] = ep
                    if pnet == net:
                        continue
                    if ignore_pad_ids and id(p) in ignore_pad_ids:
                        continue
                    if abs(px - cx_m) > dx_lim + phw or abs(py - cy_m) > dy_lim + phh:
                        continue
                    if _segment_to_pad_edge_dist((x1, y1), (x2, y2), p) < hw + self._pad_clearance(net, p, stub_mode=stub_mode):
                        return False
        if pov:
            for uid, pnet, px, py, phw, phh, p in pov:
                if seen[uid] == ep:
                    continue
                seen[uid] = ep
                if pnet == net:
                    continue
                if ignore_pad_ids and id(p) in ignore_pad_ids:
                    continue
                if abs(px - cx_m) > dx_lim + phw or abs(py - cy_m) > dy_lim + phh:
                    continue
                if _segment_to_pad_edge_dist((x1, y1), (x2, y2), p) < hw + self._pad_clearance(net, p, stub_mode=stub_mode):
                    return False
        return True

    def _seg_ok_grid(
        self,
        net: str,
        net_idx: int,
        partner_idx: int,
        layer: str,
        ix1: int,
        iy1: int,
        ix2: int,
        iy2: int,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        hw: float,
        tgrid: bytearray,
        towner: list[int],
    ) -> bool:
        ny = self.ny
        ia = ix1 * ny + iy1
        ib = ix2 * ny + iy2
        sa = tgrid[ia]
        sb = tgrid[ib]
        if sa == _STATIC_HARD_BLOCKED or sb == _STATIC_HARD_BLOCKED:
            return False
        if self._seg_hits_hs_antipad_void(net, layer, x1, y1, x2, y2):
            return False
        if sa == _STATIC_PAD_OWNER and towner[ia] != net_idx and towner[ia] != partner_idx:
            return False
        if sb == _STATIC_PAD_OWNER and towner[ib] != net_idx and towner[ib] != partner_idx:
            return False
        seg_min_x, seg_max_x = (x1, x2) if x1 <= x2 else (x2, x1)
        seg_min_y, seg_max_y = (y1, y2) if y1 <= y2 else (y2, y1)
        cx_m = 0.5 * (x1 + x2)
        cy_m = 0.5 * (y1 + y2)
        half_dx = 0.5 * (seg_max_x - seg_min_x)
        half_dy = 0.5 * (seg_max_y - seg_min_y)
        if sa != _STATIC_FREE or sb != _STATIC_FREE:
            if not self._seg_ok_static_pads(
                net, layer, x1, y1, x2, y2, hw, seg_min_x, seg_max_x, seg_min_y, seg_max_y,
                cx_m, cy_m, half_dx, half_dy, False, None,
            ):
                return False
        if (
            hw + self._max_net_clr <= 1.0 - 1e-4
            and not self._via_overflow
            and not self._seg_overflow[layer]
        ):
            gx0 = int(seg_min_x // 2)
            if gx0 == int(seg_max_x // 2):
                gy0 = int(seg_min_y // 2)
                if gy0 == int(seg_max_y // 2) and self._sg_gx0 <= gx0 <= self._sg_gx1 and self._sg_gy0 <= gy0 <= self._sg_gy1:
                    bidx = (gx0 - self._sg_gx0) * self._sg_nh + (gy0 - self._sg_gy0)
                    if not self._via_flat[bidx] and not self._seg_flat[layer][bidx]:
                        return True
        return self._dynamic_seg_ok(
            net, layer, x1, y1, x2, y2, hw, seg_min_x, seg_max_x, seg_min_y, seg_max_y,
            cx_m, cy_m, half_dx, half_dy, False,
        )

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
        if self.measured_plane_islands and layer in self.plane_layers:
            if (
                self._hits_foreign_plane_zone(net, layer, x1, y1)
                or self._hits_foreign_plane_zone(net, layer, x2, y2)
                or self._hits_foreign_plane_zone(net, layer, 0.5 * (x1 + x2), 0.5 * (y1 + y2))
            ):
                return False
        if not stub_mode and ignore_pad_ids is None:
            cached = self._static_track_cache.get((layer, round(hw, 4)))
            if cached is not None:
                ix1 = int(round((x1 - self.origin_x) / self.grid_mm))
                iy1 = int(round((y1 - self.origin_y) / self.grid_mm))
                ix2 = int(round((x2 - self.origin_x) / self.grid_mm))
                iy2 = int(round((y2 - self.origin_y) / self.grid_mm))
                if (
                    0 <= ix1 < self.nx and 0 <= iy1 < self.ny and 0 <= ix2 < self.nx and 0 <= iy2 < self.ny
                    and abs(ix2 - ix1) <= 1 and abs(iy2 - iy1) <= 1
                    and abs(x1 - self._gx_mm[ix1]) <= 1e-4 and abs(y1 - self._gy_mm[iy1]) <= 1e-4
                    and abs(x2 - self._gx_mm[ix2]) <= 1e-4 and abs(y2 - self._gy_mm[iy2]) <= 1e-4
                ):
                    tgrid, towner = cached
                    nidx = self._snet_idx(net)
                    pidx = self._partner_idx.get(nidx, -1)
                    return self._seg_ok_grid(net, nidx, pidx, layer, ix1, iy1, ix2, iy2, x1, y1, x2, y2, hw, tgrid, towner)

        seg_min_x, seg_max_x = (x1, x2) if x1 <= x2 else (x2, x1)
        seg_min_y, seg_max_y = (y1, y2) if y1 <= y2 else (y2, y1)
        cx_m = 0.5 * (x1 + x2)
        cy_m = 0.5 * (y1 + y2)
        half_dx = 0.5 * (seg_max_x - seg_min_x)
        half_dy = 0.5 * (seg_max_y - seg_min_y)
        if not self._seg_ok_static_pads(
            net, layer, x1, y1, x2, y2, hw, seg_min_x, seg_max_x, seg_min_y, seg_max_y,
            cx_m, cy_m, half_dx, half_dy, stub_mode, ignore_pad_ids,
        ):
            return False
        return self._dynamic_seg_ok(
            net, layer, x1, y1, x2, y2, hw, seg_min_x, seg_max_x, seg_min_y, seg_max_y,
            cx_m, cy_m, half_dx, half_dy, stub_mode,
        )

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
        if role == "prefanout_soft":
            return False
        if self._defer_trunk_locking:
            if role in ("fanout", "plane_via", "stitch", "belly"):
                return self.lock_mode in ("all", "critical")
            return False
        if self.lock_mode == "all":
            return True
        if self.lock_mode == "critical":
            if role in ("fanout", "plane_via", "stitch", "diff", "hs"):
                return True
            if net in self.hs_nets or net in self.diff_net_to_pair:
                return True
        return False

    def _final_lock_flag(self, net: str, role: str, cur_locked: bool) -> bool:
        if role == "prefanout_soft":
            return False
        if cur_locked or self.lock_mode == "all":
            return True
        if self.lock_mode == "critical":
            if role in ("fanout", "plane_via", "stitch", "belly", "diff", "hs"):
                return True
            if net in self.hs_nets or net in self.diff_net_to_pair:
                return True
        return False

    def _polyline_soft_penalty(self, net: str, layer: str, pts: list[tuple[float, float]]) -> float:
        """Integrate corridor and length-group spacing penalties along a polyline so path tightening never undoes them."""
        if not self.fp_corridor_bins and net not in self._lg_all_nets:
            return 0.0
        total = 0.0
        for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
            seg_len = math.hypot(x2 - x1, y2 - y1)
            if seg_len <= 1e-5:
                continue
            steps = max(1, int(math.ceil(seg_len / 0.25)))
            ds = seg_len / steps
            for s in range(steps):
                t = (s + 0.5) / steps
                total += self._fp_corridor_step_penalty(
                    net, layer, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t, ds
                )
        return total

    def _tighten_octilinear_path(
        self,
        net: str,
        layer: str,
        pts: list[tuple[float, float]],
        hw: float,
        via_set: set[tuple[float, float]],
    ) -> list[tuple[float, float]]:
        """Greedy farthest-lookahead octilinear path tightening preserving vias, clearance, and >=94 deg bends."""
        if len(pts) < 3:
            return pts
        check_soft = bool(self.fp_corridor_bins or net in self._lg_all_nets)

        def _angle_ge(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float], min_deg: float = 94.0) -> bool:
            v1x, v1y = a[0] - b[0], a[1] - b[1]
            v2x, v2y = c[0] - b[0], c[1] - b[1]
            l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
            if l1 <= 1e-5 or l2 <= 1e-5:
                return True
            cos_a = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
            return math.degrees(math.acos(cos_a)) >= min_deg

        def _tighten_sub(sub: list[tuple[float, float]]) -> list[tuple[float, float]]:
            if len(sub) < 3:
                return list(sub)
            out: list[tuple[float, float]] = [sub[0]]
            i = 0
            n_sub = len(sub)
            while i < n_sub - 1:
                jumped = False
                # Farthest lookahead down to i + 2
                for j in range(n_sub - 1, i + 1, -1):
                    orig_soft: float | None = None
                    orig_len = sum(
                        math.hypot(sub[k + 1][0] - sub[k][0], sub[k + 1][1] - sub[k][1])
                        for k in range(i, j)
                    )
                    for mids in _octilinear_shortcuts(sub[i], sub[j]):
                        cand = [sub[i], *mids, sub[j]]
                        # Must strictly reduce vertex count or length
                        cand_len = sum(
                            math.hypot(cand[k + 1][0] - cand[k][0], cand[k + 1][1] - cand[k][1])
                            for k in range(len(cand) - 1)
                        )
                        if (len(cand) - 1 >= j - i) and (cand_len >= orig_len - 1e-3):
                            continue
                        # Check incoming angle at out[-1] (= sub[i])
                        if len(out) >= 2 and not _angle_ge(out[-2], out[-1], cand[1], 94.0):
                            continue
                        # Check outgoing angle at sub[j]
                        if j + 1 < n_sub and not _angle_ge(cand[-2], cand[-1], sub[j + 1], 94.0):
                            continue
                        # Check internal elbow angle (if any)
                        if len(cand) == 3 and not _angle_ge(cand[0], cand[1], cand[2], 94.0):
                            continue
                        # Check pre-existing node_vecs at endpoints
                        if not self.angle_ok(net, layer, cand[0][0], cand[0][1], cand[1][0] - cand[0][0], cand[1][1] - cand[0][1], 94.0):
                            continue
                        if not self.angle_ok(net, layer, cand[-1][0], cand[-1][1], cand[-2][0] - cand[-1][0], cand[-2][1] - cand[-1][1], 94.0):
                            continue
                        if all(
                            self.seg_ok(net, layer, u[0], u[1], v[0], v[1], hw, stub_mode=False)
                            for u, v in zip(cand, cand[1:])
                        ):
                            if check_soft:
                                if orig_soft is None:
                                    orig_soft = self._polyline_soft_penalty(net, layer, sub[i : j + 1])
                                if self._polyline_soft_penalty(net, layer, cand) > orig_soft + 1e-3:
                                    continue
                            out.extend(cand[1:])
                            i = j
                            jumped = True
                            break
                    if jumped:
                        break
                if not jumped:
                    out.append(sub[i + 1])
                    i += 1
            return out

        # Split polyline at via vertices so via positions stay invariant
        split_idxs = [0]
        for idx in range(1, len(pts) - 1):
            if (round(pts[idx][0], 3), round(pts[idx][1], 3)) in via_set:
                split_idxs.append(idx)
        split_idxs.append(len(pts) - 1)

        merged: list[tuple[float, float]] = []
        for s_i, e_i in zip(split_idxs, split_idxs[1:]):
            tight = _tighten_sub(pts[s_i : e_i + 1])
            if not merged:
                merged.extend(tight)
            else:
                merged.extend(tight[1:])
        return merged

    def _octilinear_path(
        self,
        net: str,
        layer: str,
        a: tuple[float, float],
        b: tuple[float, float],
        hw: float,
        *,
        stub_mode: bool = True,
        ignore_pad_ids: set[int] | None = None,
        prefer_ortho_first: bool = True,
        exit_dir: tuple[float, float] | None = None,
        check_start_angle: bool = False,
        check_end_angle: bool = True,
        min_angle_deg: float = 94.0,
        strict_fanout_wires: bool = False,
        extra_ok: Any = None,
    ) -> list[tuple[float, float]] | None:
        """Build and validate a 1- or 2-segment octilinear (0/45/90 deg) path from `a` to `b`."""
        ra = (_rf(a[0]), _rf(a[1]))
        rb = (_rf(b[0]), _rf(b[1]))
        if math.hypot(rb[0] - ra[0], rb[1] - ra[1]) <= 1e-4:
            return [ra]
        for mids in _octilinear_shortcuts(ra, rb, prefer_ortho_first=prefer_ortho_first, exit_dir=exit_dir):
            cand = [ra]
            for pt in mids:
                if math.hypot(pt[0] - cand[-1][0], pt[1] - cand[-1][1]) > 1e-4:
                    cand.append(pt)
            if math.hypot(rb[0] - cand[-1][0], rb[1] - cand[-1][1]) > 1e-4:
                cand.append(rb)
            if len(cand) < 2:
                continue
            if not all(_is_octilinear_seg(u, v) for u, v in zip(cand, cand[1:])):
                continue
            if check_start_angle and not self.angle_ok(
                net, layer, cand[0][0], cand[0][1], cand[1][0] - cand[0][0], cand[1][1] - cand[0][1], min_angle_deg
            ):
                continue
            if check_end_angle and not self.angle_ok(
                net, layer, cand[-1][0], cand[-1][1], cand[-2][0] - cand[-1][0], cand[-2][1] - cand[-1][1], min_angle_deg
            ):
                continue
            ok = True
            for u, v in zip(cand, cand[1:]):
                if not self.seg_ok(net, layer, u[0], u[1], v[0], v[1], hw, stub_mode=stub_mode, ignore_pad_ids=ignore_pad_ids):
                    ok = False
                    break
                if strict_fanout_wires and not self._fanout_stub_clears_wires(net, layer, u[0], u[1], v[0], v[1], hw):
                    ok = False
                    break
            if ok:
                if extra_ok is not None and not extra_ok(cand):
                    continue
                return cand
        return None

    def _smooth_octilinear_vertices(self, clean, skip_checks_for_bridge, preserve_geometry, vias, net, layer, hw):
        if len(clean) >= 3 and not skip_checks_for_bridge and not preserve_geometry:
            via_set = {(round(vx, 3), round(vy, 3)) for vx, vy in (vias or ())}
            clean = self._tighten_octilinear_path(net, layer, clean, hw, via_set)
            # Re-collapse any collinear vertices produced by tightening
            if len(clean) >= 3:
                clean3 = [clean[0]]
                for idx in range(1, len(clean) - 1):
                    ax, ay = clean3[-1]
                    bx, by = clean[idx]
                    cx, cy = clean[idx + 1]
                    v1x, v1y = bx - ax, by - ay
                    v2x, v2y = cx - bx, cy - by
                    n1, n2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                    if (
                        (round(bx, 3), round(by, 3)) not in via_set
                        and n1 > 1e-6
                        and n2 > 1e-6
                        and abs((v1x * v2x + v1y * v2y) / (n1 * n2) - 1.0) < 1e-5
                    ):
                        continue
                    clean3.append((bx, by))
                clean3.append(clean[-1])
                clean = clean3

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
        return clean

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
        preserve_geometry: bool = False,
    ) -> None:
        if (not _is_routable_net(net)) or (len(pts) < 2 and not vias):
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

        clean = self._smooth_octilinear_vertices(
            clean, skip_checks_for_bridge, preserve_geometry, vias, net, layer, hw,
        )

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
                self._node_vec_nl.add((net, layer))
            self.new_segments.append(
                {
                    "net": net,
                    "layer": layer,
                    "start": a,
                    "end": b,
                    "width_mm": _rf(width),
                    "locked": locked,
                    "role": role,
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
            via_layers = list(self._through_via_layers)
            reuse_r = 0.04
            kept_vias: list[tuple[float, float]] = []
            for vx, vy in vias:
                rx, ry = _rf(vx), _rf(vy)
                exists_same = False
                for vn, evx, evy, _ in self._near_vias(rx - reuse_r, ry - reuse_r, rx + reuse_r, ry + reuse_r):
                    if vn == net and math.hypot(evx - rx, evy - ry) <= reuse_r:
                        exists_same = True
                        break
                if exists_same:
                    continue
                kept_vias.append((rx, ry))
                self._index_via(net, rx, ry, self.via_radius, layers=via_layers)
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
            if kept_vias:
                route_obj["vias"] = [[round(vx, 4), round(vy, 4)] for vx, vy in kept_vias]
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

        # For inward fanout on fine-pitch elongated pads, anchor at inner pad tip (~0.08 mm inside pad edge)
        # so opposite-side outward F.Cu stubs gain horizontal separation (`> 0.62 mm` edge gap at 0.5 mm pitch).
        if inward and ref in self.fine_pitch_refs and ext >= 0.45:
            tip_off = max(0.0, ext - 0.08)
            tx = _rf(px + ux * tip_off)
            ty = _rf(py + uy * tip_off)
            if _clears(tx, ty):
                return (tx, ty)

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
        if not _is_routable_net(net):
            return []
        grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        passthrough: list[dict[str, Any]] = []
        for p in smd_pads:
            if (not _is_routable_pad(p)) or id(p) in self.ep_pad_ids or not p["layers"]:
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
            if _is_routable_pad(p):
                self.net_pads[str(p["net"]).strip()].append(p)

        for cl in clusters:
            net = str(cl.get("net") or "").strip()
            if not _is_routable_net(net):
                continue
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

    def _find_belly_via_candidate(
        self, entry_in, esc1, esc2, esc3, ix0, ix1, iy0, iy1, net, target_layer, hw_stub, pad_layer, ux, uy,
        adj_in_rays,
    ):
        best_v: tuple[float, float, list[tuple[float, float]]] | None = None
        best_score = float("inf")
        seen_vxy: set[tuple[float, float]] = set()
        ex_in, ey_in = entry_in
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
                        vk = (vx, vy)
                        if vk in seen_vxy:
                            continue
                        seen_vxy.add(vk)
                        if math.hypot(vx - ex_in, vy - ey_in) >= best_score:
                            continue
                        if not self.point_ok(net, target_layer, vx, vy, hw_stub, is_via=True, stub_mode=True):
                            continue
                        if math.hypot(vx - entry_in[0], vy - entry_in[1]) > 1e-4:
                            oct_pts = self._octilinear_path(
                                net, pad_layer, entry_in, (vx, vy), hw_stub,
                                stub_mode=True, exit_dir=(ux, uy), check_end_angle=True,
                            )
                            if oct_pts is None:
                                continue
                        else:
                            oct_pts = [(vx, vy)]
                        score = sum(
                            math.hypot(sb[0] - sa[0], sb[1] - sa[1])
                            for sa, sb in zip(oct_pts, oct_pts[1:])
                        )
                        for qa, qb, req_c, q_hw, is_prio in adj_in_rays:
                            dv = point_to_segment_dist((vx, vy), qa, qb)
                            ds = min(
                                (segment_to_segment_dist(sa, sb, qa, qb) for sa, sb in zip(oct_pts, oct_pts[1:])),
                                default=math.hypot(vx - qa[0], vy - qa[1]),
                            )
                            need_v = self.via_radius + req_c + q_hw + 0.14
                            need_s = hw_stub + req_c + q_hw + 0.06
                            wt = 55.0 if is_prio else 25.0
                            if dv < need_v:
                                score += wt + 20.0 * (need_v - dv)
                            if ds < need_s:
                                score += 0.65 * wt + 15.0 * (need_s - ds)
                        if score < best_score:
                            best_score = score
                            best_v = (vx, vy, oct_pts)
                if best_v is not None and not adj_in_rays:
                    break
            if best_v is not None and not adj_in_rays:
                break
        return best_v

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
        force_inward: bool = False,
    ) -> dict[str, Any] | None:
        """Attempt inward belly via placement inside a no-EP package's interior clearance box."""
        ep_info = self.fp_ep_info.get(str(p.get("ref") or "")) or {}
        if not ep_info.get("has_belly_room") or ep_info.get("has_ep") or not p["layers"]:
            return None
        if (not force_inward) and (not self._side_wide_parity_inward(p, w_stub)):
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
        _, ux, uy, _ = self._pad_exit_dir(p, inward=True)

        # Share an existing nearby belly via inside belly_bbox on the same net if clean
        if existing_belly_vias:
            for vn in sorted(existing_belly_vias, key=lambda q: math.hypot(q["x"] - entry_in[0], q["y"] - entry_in[1])):
                if not (ix0 <= vn["x"] <= ix1 and iy0 <= vn["y"] <= iy1):
                    continue
                if math.hypot(vn["x"] - entry_in[0], vn["y"] - entry_in[1]) <= 1.85:
                    oct_pts = self._octilinear_path(
                        net, pad_layer, entry_in, (vn["x"], vn["y"]), hw_stub,
                        stub_mode=True, exit_dir=(ux, uy), check_end_angle=True,
                    )
                    if oct_pts is not None:
                        self.commit_polyline(net, pad_layer, oct_pts, w_stub, role=role)
                        self.belly_pad_ids.add(id(p))
                        return vn

        esc1 = self.pad_escape(p, dist_out=0.65, inward=True)
        esc2 = self.pad_escape(p, dist_out=1.35, inward=True)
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

        best_v = self._find_belly_via_candidate(
            entry_in, esc1, esc2, esc3, ix0, ix1, iy0, iy1, net, target_layer, hw_stub, pad_layer, ux, uy,
            adj_in_rays,
        )

        if best_v is None:
            return None
        vx, vy, best_pts = best_v
        self.commit_polyline(net, pad_layer, best_pts, w_stub, vias=[(vx, vy)], role=role)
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
        self.belly_pad_ids.add(id(p))
        return vnode

    def _via_reaches_layer(
        self,
        via_layers: list[str] | tuple[str, ...] | None,
        target_layer: str | None,
    ) -> bool:
        """Return True if a via spanning `via_layers` connects to `target_layer` (or >=2 layers if None)."""
        vset = {str(ly).strip() for ly in (via_layers or ()) if str(ly).strip()}
        if not vset:
            vset = set(self._through_via_layers)
        if target_layer is None:
            if "*.Cu" in vset or ("F.Cu" in vset and "B.Cu" in vset):
                return len(self.board_copper_layers) >= 2
            return len([ly for ly in vset if ly in self.board_layer_index]) >= 2
        if "*.Cu" in vset or target_layer in vset:
            return True
        if target_layer not in self.board_layer_index:
            return False
        idxs = [self.board_layer_index[ly] for ly in vset if ly in self.board_layer_index]
        if len(idxs) < 2:
            return False
        t_idx = self.board_layer_index[target_layer]
        return min(idxs) <= t_idx <= max(idxs)

    def _locked_pad_plane_vias(
        self,
        net: str,
        pads: list[dict[str, Any]],
        *,
        target_layer: str | None = None,
    ) -> tuple[set[tuple[str, str]], dict[int, dict[str, Any]]]:
        """Detect pads already connected via preloaded locked copper to a locked via reaching `target_layer`."""
        locked_keys: set[tuple[str, str]] = set()
        locked_vnodes: dict[int, dict[str, Any]] = {}
        if (not pads) or (not _is_routable_net(net)):
            return locked_keys, locked_vnodes

        lvias = [
            (ventry, self.via_layers_by_id.get(id(ventry), self._through_via_layers))
            for ventry in self.vias
            if ventry[0] == net and id(ventry) in self._preloaded_via_ids
        ]
        if not any(self._via_reaches_layer(vlayers, target_layer) for _, vlayers in lvias):
            return locked_keys, locked_vnodes

        lsegs = [
            (ly, seg[1], seg[2], seg[3], seg[4])
            for ly in self.layers
            for seg in self.segs[ly]
            if seg[0] == net and id(seg) in self._preloaded_seg_ids
        ]
        n_p, n_s, n_v = len(pads), len(lsegs), len(lvias)
        uf = _UnionFind(n_p + n_s + n_v)
        off_s = n_p
        off_v = n_p + n_s
        tol = 0.05

        for pi, pad in enumerate(pads):
            plys = pad.get("layers") or ()
            for si, (ly, x1, y1, x2, y2) in enumerate(lsegs):
                if ly in plys and _segment_to_pad_edge_dist((x1, y1), (x2, y2), pad) <= tol:
                    uf.union(pi, off_s + si)
            for vi, (ventry, vlayers) in enumerate(lvias):
                _, vx, vy, vrad = ventry
                if any(self._via_reaches_layer(vlayers, ly) for ly in plys) and (
                    _segment_to_pad_edge_dist((vx, vy), (vx, vy), pad) <= tol + vrad
                ):
                    uf.union(pi, off_v + vi)

        for i in range(n_s):
            ly, a1x, a1y, a2x, a2y = lsegs[i]
            for j in range(i + 1, n_s):
                if lsegs[j][0] != ly:
                    continue
                _, b1x, b1y, b2x, b2y = lsegs[j]
                if segment_to_segment_dist((a1x, a1y), (a2x, a2y), (b1x, b1y), (b2x, b2y)) <= tol:
                    uf.union(off_s + i, off_s + j)

        for vi, (ventry, vlayers) in enumerate(lvias):
            _, vx, vy, vrad = ventry
            for si, (ly, x1, y1, x2, y2) in enumerate(lsegs):
                if self._via_reaches_layer(vlayers, ly) and point_to_segment_dist((vx, vy), (x1, y1), (x2, y2)) <= tol + vrad:
                    uf.union(off_v + vi, off_s + si)
            for vj in range(vi + 1, n_v):
                oventry, ovlayers = lvias[vj]
                _, ovx, ovy, ovrad = oventry
                if math.hypot(vx - ovx, vy - ovy) <= tol + vrad + ovrad and any(
                    self._via_reaches_layer(vlayers, ly) and self._via_reaches_layer(ovlayers, ly)
                    for ly in self.layers
                ):
                    uf.union(off_v + vi, off_v + vj)

        qual_by_root: dict[int, list[tuple[tuple[str, float, float, float], list[str]]]] = defaultdict(list)
        for vi, (ventry, vlayers) in enumerate(lvias):
            if self._via_reaches_layer(vlayers, target_layer):
                qual_by_root[uf.find(off_v + vi)].append((ventry, vlayers))
        if not qual_by_root:
            return locked_keys, locked_vnodes

        for pi, pad in enumerate(pads):
            cands = qual_by_root.get(uf.find(pi))
            if not cands:
                continue
            ventry, vlayers = min(cands, key=lambda item: math.hypot(item[0][1] - pad["x"], item[0][2] - pad["y"]))
            _, vx, vy, vrad = ventry
            ref_s = str(pad.get("ref") or "")
            pnum_s = str(pad.get("pnum") or "")
            locked_keys.add((ref_s, pnum_s))
            reach_layers = [ly for ly in self.layers if self._via_reaches_layer(vlayers, ly)] or list(self.layers)
            locked_vnodes[id(pad)] = {
                "ref": f"{ref_s}_{pnum_s}_LV",
                "pnum": "1",
                "ptype": "thru_hole",
                "layers": reach_layers,
                "net": net,
                "x_mm": vx,
                "y_mm": vy,
                "x": vx,
                "y": vy,
                "hw": vrad,
                "hh": vrad,
            }
        return locked_keys, locked_vnodes

    def _find_outward_plane_via(self, is_ep, p, net, entry_out, target_layer, hw_p_stub, pad_layer, exit_out):
        # 2. Drop a via cleanly (EP allows center thermal via; normal SMD escapes outward & avoids adjacent pin corridors)
        esc_out = (p["x"], p["y"]) if is_ep else self.pad_escape(p, dist_out=0.65, inward=False)
        adj_rays: list[tuple[tuple[float, float], tuple[float, float], float, bool]] = []
        opp_pwr_rays: list[tuple[tuple[float, float], tuple[float, float]]] = []
        if not is_ep:
            for q in self._near_pads(p["x"] - 2.6, p["y"] - 2.6, p["x"] + 2.6, p["y"] + 2.6):
                qnet = str(q.get("net") or "")
                if not qnet or qnet == net or q["ref"] != p["ref"] or id(q) in self.ep_pad_ids:
                    continue
                if math.hypot(q["x"] - p["x"], q["y"] - p["y"]) <= 2.6:
                    q_esc = self.pad_escape(q, dist_out=1.8, inward=False)
                    req_c = self.req_clearance(net, qnet)
                    adj_rays.append(((q["x"], q["y"]), q_esc, req_c, qnet in self.hs_nets))
                    if "POWER" in {c.upper() for c in self.rules.net_classes(qnet)}:
                        q_in = self.pad_escape(q, dist_out=0.65, inward=True)
                        if math.hypot(q_in[0] - q["x"], q_in[1] - q["y"]) > 1e-4:
                            opp_pwr_rays.append(((q["x"], q["y"]), q_in))

        cands = [(p["x"], p["y"])] if is_ep else [(esc_out[0], esc_out[1]), entry_out]
        best_v: tuple[float, float, list[tuple[float, float]]] | None = None
        best_score = float("inf")
        seen_vxy: set[tuple[float, float]] = set()
        ex_out, ey_out = entry_out
        radii = (0.0, 0.3, 0.6) if is_ep else (0.0, 0.4, 0.75, 1.15, 1.55, 1.95)
        for bx, by in cands:
            for r in radii:
                steps = 1 if r == 0.0 else 16
                for k in range(steps):
                    ang = 2.0 * math.pi * k / steps
                    for gstep in (0.2, 0.1):
                        vx = _rf(round((bx + r * math.cos(ang)) / gstep) * gstep)
                        vy = _rf(round((by + r * math.sin(ang)) / gstep) * gstep)
                        vk = (vx, vy)
                        if vk in seen_vxy:
                            continue
                        seen_vxy.add(vk)
                        if math.hypot(vx - ex_out, vy - ey_out) >= best_score:
                            continue
                        if not self.point_ok(
                            net, target_layer, vx, vy, hw_p_stub, is_via=True, allow_ep_pad=p if is_ep else None
                        ):
                            continue
                        if math.hypot(vx - entry_out[0], vy - entry_out[1]) > 1e-4:
                            oct_pts = self._octilinear_path(
                                net, pad_layer, entry_out, (vx, vy), hw_p_stub,
                                stub_mode=True, exit_dir=exit_out, check_end_angle=True,
                            )
                            if oct_pts is None:
                                continue
                        else:
                            oct_pts = [(vx, vy)]
                        score = sum(
                            math.hypot(sb[0] - sa[0], sb[1] - sa[1])
                            for sa, sb in zip(oct_pts, oct_pts[1:])
                        )
                        for qa, qb, req_c, is_hs in adj_rays:
                            dv = point_to_segment_dist((vx, vy), qa, qb)
                            ds = min(
                                (segment_to_segment_dist(sa, sb, qa, qb) for sa, sb in zip(oct_pts, oct_pts[1:])),
                                default=math.hypot(vx - qa[0], vy - qa[1]),
                            )
                            need_v = self.via_radius + req_c + (0.14 if is_hs else 0.10)
                            need_s = hw_p_stub + req_c + (0.10 if is_hs else 0.08)
                            w_v = (50.0, 20.0) if is_hs else (18.0, 10.0)
                            w_s = (30.0, 15.0) if is_hs else (12.0, 8.0)
                            if dv < need_v:
                                score += w_v[0] + w_v[1] * (need_v - dv)
                            if ds < need_s:
                                score += w_s[0] + w_s[1] * (need_s - ds)
                        for pqa, pqb in opp_pwr_rays:
                            if point_to_segment_dist((vx, vy), pqa, pqb) < 0.35:
                                score += 0.5
                        if score < best_score:
                            best_score = score
                            best_v = (vx, vy, oct_pts)
                    if best_v is not None and not adj_rays:
                        break
                if best_v is not None and not adj_rays:
                    break
            if best_v is not None and not adj_rays:
                break
        return best_v

    def _connect_smd_plane_pads(
        self, smd_remaining, updated_net_pads, net, hw_stub, w_stub, w_fp_stub, hw_fp_stub, target_layer,
        plane_nodes,
    ):
        for p in smd_remaining:
            if (str(p.get("ref") or ""), str(p.get("pnum") or "")) in self.locked_pad_nets:
                updated_net_pads.append(p)
                continue
            is_ep = id(p) in self.ep_pad_ids
            pad_layer = p["layers"][0] if p["layers"] else "F.Cu"
            # 0. On EP packages with a same-net EP pad, bridge peripheral pads inward first to keep outer exits open
            linked = False
            if not is_ep and p["layers"]:
                ep_info = self.fp_ep_info.get(p["ref"])
                if ep_info and ep_info.get("has_ep"):
                    entry_in = self._pad_wide_entry_point(p, net, hw_stub, inward=True)
                    _, ux_in, uy_in, _ = self._pad_exit_dir(p, inward=True)
                    for ep in ep_info.get("ep_pads") or ():
                        if ep.get("net") == net and pad_layer in (ep.get("layers") or ()):
                            oct_ep = self._octilinear_path(
                                net, pad_layer, entry_in, (ep["x"], ep["y"]), hw_stub,
                                stub_mode=True, exit_dir=(ux_in, uy_in), check_end_angle=False,
                            )
                            if oct_ep is not None:
                                self.commit_polyline(net, pad_layer, oct_ep, w_stub, role="plane_via")
                                linked = True
                                break
            if linked:
                continue

            # 0b. On non-EP packages with interior belly room, drop plane vias inward into belly first
            ref_p = str(p.get("ref") or "")
            ep_p = self.fp_ep_info.get(ref_p) or {}
            is_ic_pad = (ref_p in self.fine_pitch_refs) or (len(ep_p.get("periph_pads") or ()) >= 4)
            w_p_stub = w_fp_stub if is_ic_pad else w_stub
            hw_p_stub = hw_fp_stub if is_ic_pad else hw_stub
            if not is_ep:
                belly_vnode = self._try_belly_inward_via(
                    net, p, target_layer, w_p_stub, hw_p_stub, role="plane_via", existing_belly_vias=plane_nodes
                )
                if belly_vnode is not None:
                    if belly_vnode not in plane_nodes:
                        plane_nodes.append(belly_vnode)
                        updated_net_pads.append(belly_vnode)
                    continue

            # 1. Try sharing a nearby PTH pad or already-dropped plane via on same layer
            entry_out = (p["x"], p["y"]) if is_ep else self._pad_wide_entry_point(p, net, hw_p_stub, inward=False)
            _, ux_out, uy_out, _ = self._pad_exit_dir(p, inward=False)
            exit_out = (ux_out, uy_out) if (abs(ux_out) > 1e-3 or abs(uy_out) > 1e-3) else None
            if not is_ep:
                for pn in sorted(plane_nodes, key=lambda q: math.hypot(q["x"] - entry_out[0], q["y"] - entry_out[1])):
                    d = math.hypot(pn["x"] - entry_out[0], pn["y"] - entry_out[1])
                    if d <= 1.25 and p["layers"]:
                        link_layer = p["layers"][0]
                        oct_link = self._octilinear_path(
                            net, link_layer, entry_out, (pn["x"], pn["y"]), hw_p_stub,
                            stub_mode=True, exit_dir=exit_out, check_end_angle=True,
                        )
                        if oct_link is not None:
                            self.commit_polyline(net, link_layer, oct_link, w_p_stub, role="plane_via")
                            linked = True
                            break
            if linked:
                continue

            best_v = self._find_outward_plane_via(
                is_ep, p, net, entry_out, target_layer, hw_p_stub, pad_layer, exit_out,
            )

            if best_v is not None:
                vx, vy, best_pts = best_v
                self.commit_polyline(net, pad_layer, best_pts, w_p_stub, vias=[(vx, vy)], role="plane_via")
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

    def drop_plane_vias(self) -> dict[str, list[dict[str, Any]]]:
        """Drop vias from SMD pads directly to inner copper pour planes before signal routing."""
        if not self.allow_vias or not self.pours_by_net:
            return {}
        plane_nodes_by_net: dict[str, list[dict[str, Any]]] = {}
        for net, pours in sorted(self.pours_by_net.items()):
            if not _is_routable_net(net):
                continue
            inner_pours = [pr for pr in pours if pr.get("layer") in self.plane_layers]
            if not inner_pours:
                continue
            target_layer = str(inner_pours[0]["layer"])
            pads = [p for p in (self.net_pads.get(net) or []) if _is_routable_pad(p)]
            if not pads:
                continue
            dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
            net_classes_u = {c.upper() for c in self.rules.net_classes(net)}
            w_stub = max(dru_min_w, min(self.net_track_width(net), 0.25))
            hw_stub = 0.5 * w_stub
            # Inside fine-pitch IC courtyards (e.g. LQFP-48 belly vias), respect Fine-Pitch Power Pad Neckdown
            w_fp_stub = w_stub
            if "POWER" in net_classes_u and self.power_neckdown_width is not None and w_stub > self.power_neckdown_width:
                w_fp_stub = self.power_neckdown_width
            hw_fp_stub = 0.5 * w_fp_stub

            locked_pad_keys, locked_vnodes = self._locked_pad_plane_vias(net, pads, target_layer=target_layer)
            if locked_pad_keys:
                self.locked_pad_nets.update(locked_pad_keys)

            plane_nodes: list[dict[str, Any]] = []
            seen_locked_vxy: set[tuple[float, float]] = set()
            smd_remaining: list[dict[str, Any]] = []
            for p in pads:
                if target_layer in p["layers"]:
                    plane_nodes.append(p)
                elif id(p) in locked_vnodes:
                    lvnode = locked_vnodes[id(p)]
                    vxy = (_rf(lvnode["x"]), _rf(lvnode["y"]))
                    if vxy not in seen_locked_vxy:
                        seen_locked_vxy.add(vxy)
                        plane_nodes.append(lvnode)
                elif id(p) in self.bga_fanned_pad_ids:
                    plane_nodes.append(p)
                else:
                    smd_remaining.append(p)
            smd_remaining = self._bridge_adjacent_same_side_pads(net, smd_remaining, w_stub, hw_stub, role="plane_via")
            smd_remaining.sort(key=lambda p: (0 if id(p) in self.ep_pad_ids else 1, p["ref"], str(p["pnum"])))

            updated_net_pads: list[dict[str, Any]] = list(plane_nodes)
            self._connect_smd_plane_pads(
                smd_remaining, updated_net_pads, net, hw_stub, w_stub, w_fp_stub, hw_fp_stub, target_layer,
                plane_nodes,
            )

            self.net_pads[net] = updated_net_pads
            plane_nodes_by_net[net] = plane_nodes

            # Check if all nodes fall inside pour outline(s) -> eligible for zone-only fill
            if self.skip_plane_trunks and plane_nodes:
                has_auto_island = any(bool(pr.get("auto_island")) for pr in inner_pours)
                polys_for_net = [
                    [(float(pt[0]), float(pt[1])) for pt in pr.get("points_mm") or []]
                    for pr in inner_pours
                    if len(pr.get("points_mm") or []) >= 3
                ]
                all_reaches_plane = all(
                    (n.get("ptype") == "thru_hole") or (id(n) in self.bga_fanned_pad_ids)
                    for n in plane_nodes
                )
                if has_auto_island and all_reaches_plane:
                    self.plane_nets_via_only.add(net)
                elif polys_for_net and all(point_in_outlines((n["x"], n["y"]), polys_for_net) for n in plane_nodes):
                    self.plane_nets_via_only.add(net)

        return plane_nodes_by_net

    def fanout_belly_power_pads(self) -> int:
        """Drop inward belly vias for non-plane POWER/GND pads on no-EP fine-pitch packages."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return 0
        placed = 0
        for net in sorted(self.net_pads.keys()):
            if (not _is_routable_net(net)) or net in self.plane_nets_via_only:
                continue
            ncs = {c.upper() for c in self.rules.net_classes(net)}
            if (not is_gnd_name(net)) and ("POWER" not in ncs):
                continue
            pads = [p for p in (self.net_pads.get(net) or []) if _is_routable_pad(p)]
            if len(pads) < 2:
                continue

            locked_pad_keys, locked_vnodes = self._locked_pad_plane_vias(net, pads)
            if locked_pad_keys:
                self.locked_pad_nets.update(locked_pad_keys)

            belly_smd: list[dict[str, Any]] = []
            other_pads: list[dict[str, Any]] = []
            seen_locked_vxy: set[tuple[float, float]] = set()
            for p in pads:
                if id(p) in locked_vnodes:
                    lvnode = locked_vnodes[id(p)]
                    vxy = (_rf(lvnode["x"]), _rf(lvnode["y"]))
                    if vxy not in seen_locked_vxy:
                        seen_locked_vxy.add(vxy)
                        other_pads.append(lvnode)
                    continue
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
                if locked_vnodes:
                    self.net_pads[net] = other_pads
                continue

            dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
            w_stub = max(dru_min_w, min(self.net_track_width(net), 0.35))
            hw_stub = 0.5 * w_stub
            reps = self._bridge_adjacent_same_side_pads(net, belly_smd, w_stub, hw_stub, role="fanout")

            new_net_pads: list[dict[str, Any]] = list(other_pads)
            belly_nodes: list[dict[str, Any]] = []
            for p in reps:
                pad_layer = p["layers"][0] if p["layers"] else self.signal_layers[0]
                tgt_layer = "B.Cu" if pad_layer == "F.Cu" and "B.Cu" in self.signal_layers else (
                    self.signal_layers[0] if self.signal_layers[0] != pad_layer else self.signal_layers[-1]
                )
                vnode = self._try_belly_inward_via(
                    net, p, tgt_layer, w_stub, hw_stub, role="fanout", existing_belly_vias=belly_nodes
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

    def _place_neckdown_breakout_via(
        self,
        net: str,
        p: dict[str, Any],
        pad_layer: str,
        tgt_layer: str,
        w_neck: float,
        hw_neck: float,
    ) -> dict[str, Any] | None:
        """Escape a wide POWER pad via a short neckdown stub to a B.Cu breakout via."""
        side, ux, uy, ext = self._pad_exit_dir(p, inward=False)
        if not side:
            return None
        px, py = p["x"], p["y"]
        tx, ty = -uy, ux
        ref = str(p.get("ref") or "")
        adj_pads = [
            q for q in self._near_pads(px - 2.0, py - 2.0, px + 2.0, py + 2.0)
            if str(q.get("ref") or "") == ref and str(q.get("net") or "") not in ("", net)
            and id(q) not in self.ep_pad_ids and math.hypot(q["x"] - px, q["y"] - py) <= 2.0
        ]
        adj_rays = [
            ((q["x"], q["y"]), self.pad_escape(q, dist_out=1.4, inward=False),
             self.req_clearance(net, str(q.get("net") or "")), str(q.get("net") or "") in self.hs_nets)
            for q in adj_pads
        ]
        dirs = [(ux, uy, ext, (0.0, -0.20, 0.20, -0.45, 0.45)),
                (tx, ty, p["hh"] if abs(tx) < 0.5 else p["hw"], (0.0, -0.25, 0.25)),
                (-tx, -ty, p["hh"] if abs(tx) < 0.5 else p["hw"], (0.0, -0.25, 0.25))]
        best_v: tuple[float, float, list[tuple[float, float]]] | None = None
        best_score = float("inf")
        for dx, dy, d_ext, lats in dirs:
            rx_t, ry_t = -dy, dx
            for dist_edge in (0.38, 0.48, 0.62, 0.85):
                for lat in lats:
                    vx = _rf(round((px + dx * (d_ext + dist_edge) + rx_t * lat) * 20.0) / 20.0)
                    vy = _rf(round((py + dy * (d_ext + dist_edge) + ry_t * lat) * 20.0) / 20.0)
                    if not self.point_ok(net, tgt_layer, vx, vy, hw_neck, is_via=True, stub_mode=True):
                        continue
                    oct_pts = self._octilinear_path(
                        net, pad_layer, (px, py), (vx, vy), hw_neck,
                        stub_mode=True, exit_dir=(dx, dy), check_start_angle=True, check_end_angle=True,
                    )
                    if oct_pts is None:
                        continue
                    score = sum(
                        math.hypot(sb[0] - sa[0], sb[1] - sa[1])
                        for sa, sb in zip(oct_pts, oct_pts[1:])
                    ) + 0.4 * abs(lat) + self._fp_any_via_corridor_penalty(net, vx, vy)
                    if self._seg_in_any_courtyard(pad_layer, vx, vy, vx, vy, fine_pitch_only=False):
                        score -= 0.25
                    for qa, qb, req_c, is_hs in adj_rays:
                        dv = point_to_segment_dist((vx, vy), qa, qb)
                        need = self.via_radius + req_c + (0.14 if is_hs else 0.08)
                        if dv < need:
                            score += (40.0 if is_hs else 15.0) + 12.0 * (need - dv)
                    if score < best_score:
                        best_score = score
                        best_v = (vx, vy, oct_pts)
            if best_v is not None:
                break
        if best_v is None:
            return None
        vx, vy, best_pts = best_v
        self.commit_polyline(net, pad_layer, best_pts, w_neck, vias=[(vx, vy)], role="fanout")
        return {
            "ref": f"{ref}_{p['pnum']}_FV", "pnum": "1", "ptype": "thru_hole",
            "layers": list(self.layers), "net": net,
            "x_mm": vx, "y_mm": vy, "x": vx, "y": vy, "hw": self.via_radius, "hh": self.via_radius,
        }

    def fanout_fine_pitch_power_neckdown(self, *, only_nets: set[str] | None = None) -> int:
        """Bridge same-side pins and drop B.Cu breakout vias for non-plane POWER pads on <= 1.05 mm packages."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return 0
        placed = 0
        cand_nets = sorted(only_nets) if only_nets is not None else sorted(self.net_pads.keys())
        for net in cand_nets:
            if net in self.plane_nets_via_only or is_gnd_name(net) or net in self.diff_net_to_pair:
                continue
            if "POWER" not in {c.upper() for c in self.rules.net_classes(net)}:
                continue
            w_trunk = self.net_track_width(net)
            if w_trunk < 0.30:
                continue
            w_neck = min(w_trunk, max(0.20, float(self.power_neckdown_width or 0.25)))
            hw_neck = 0.5 * w_neck
            pads = list(self.net_pads.get(net) or ())
            if len(pads) < 2:
                continue
            fp_power: list[dict[str, Any]] = []
            other_pads: list[dict[str, Any]] = []
            for p in pads:
                ep_info = self.fp_ep_info.get(str(p.get("ref") or "")) or {}
                pitch = ep_info.get("min_pitch_mm")
                periph = ep_info.get("periph_pads") or ()
                smd_cnt = sum(1 for q in periph if q.get("ptype") == "smd")
                fp_has_diff = any(q.get("net") in self.diff_net_to_pair for q in periph)
                p_min_dim = min(float(p.get("size_w_mm") or 0.0), float(p.get("size_h_mm") or 0.0))
                if fp_has_diff and p_min_dim >= w_trunk - 1e-3:
                    other_pads.append(p)
                    continue
                if (
                    p["ptype"] == "smd" and id(p) not in self.ep_pad_ids
                    and pitch is not None
                    and (
                        (w_trunk >= 0.40 and float(pitch) <= 1.05 and (smd_cnt >= 4 or float(pitch) <= 0.65))
                        or (w_trunk >= 0.30 and float(pitch) <= 0.65 and p_min_dim < w_trunk - 1e-3)
                    )
                ):
                    fp_power.append(p)
                else:
                    other_pads.append(p)
            if not fp_power:
                continue

            islands = self._net_connected_islands(net, pads)
            isl_of = {id(m): isl for isl in islands for m in isl}

            def _has_via(pad_obj: dict[str, Any]) -> bool:
                for m in isl_of.get(id(pad_obj)) or (pad_obj,):
                    if m.get("ptype") == "thru_hole":
                        return True
                    for vn, vx, vy, _ in self._near_vias(m["x"] - 1.2, m["y"] - 1.2, m["x"] + 1.2, m["y"] + 1.2):
                        if vn == net and math.hypot(vx - m["x"], vy - m["y"]) <= 1.2:
                            return True
                return False

            need_pads = [p for p in fp_power if not _has_via(p)]
            keep_fp = [p for p in fp_power if _has_via(p)]
            if not need_pads:
                continue
            reps = self._bridge_adjacent_same_side_pads(net, need_pads, w_neck, hw_neck, role="fanout")
            updated = list(other_pads) + keep_fp
            placed_xy: dict[tuple[int, int], dict[str, Any]] = {}
            for p in reps:
                if not p["layers"]:
                    updated.append(p)
                    continue
                xy_key = (round(p["x"] * 100), round(p["y"] * 100))
                if xy_key in placed_xy:
                    continue
                pad_layer = p["layers"][0]
                tgt_layer = "B.Cu" if (pad_layer == "F.Cu" and "B.Cu" in self.signal_layers) else (
                    self.signal_layers[0] if self.signal_layers[0] != pad_layer else self.signal_layers[-1]
                )
                if tgt_layer == pad_layer:
                    updated.append(p)
                    continue
                vnode = self._try_belly_inward_via(net, p, tgt_layer, w_neck, hw_neck, role="fanout", force_inward=True)
                if vnode is None:
                    vnode = self._place_neckdown_breakout_via(net, p, pad_layer, tgt_layer, w_neck, hw_neck)
                if vnode is not None:
                    placed_xy[xy_key] = vnode
                    updated.append(vnode)
                    self.fanout_vias.append(
                        {"ref": str(p.get("ref") or ""), "pnum": p["pnum"], "net": net, "at": [vnode["x"], vnode["y"]], "outward_only": True}
                    )
                    placed += 1
                else:
                    updated.append(p)
            self.net_pads[net] = updated
        return placed

    def fanout_residual_fine_pitch_belly_pins(self, target_nets: set[str] | None = None) -> int:
        """Drop inward B.Cu belly vias for unrouted fine-pitch (<= 0.65 mm) no-EP IC pins in fallback."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return 0
        placed = 0
        cand_nets = sorted(target_nets) if target_nets is not None else sorted(self.net_pads.keys())
        for net in cand_nets:
            if net in self.plane_nets_via_only or is_gnd_name(net) or net in self.diff_net_to_pair:
                continue
            ncs = {c.upper() for c in self.rules.net_classes(net)}
            if "RF_50" in ncs:
                continue
            pads = list(self.net_pads.get(net) or ())
            if len(pads) < 2:
                continue
            islands = self._net_connected_islands(net, pads)
            if len(islands) <= 1:
                continue
            isl_of = {id(m): isl for isl in islands for m in isl}
            dru_w = self.rules._dru_constraint_max("track_width", net) or 0.0
            w_net = self.net_track_width(net)
            w_stub = (
                float(self.power_neckdown_width)
                if ("POWER" in ncs and self.power_neckdown_width is not None and w_net > self.power_neckdown_width)
                else max(dru_w, min(w_net, 0.25))
            )
            hw_stub = 0.5 * w_stub
            new_pads: list[dict[str, Any]] = []
            for p in pads:
                ep_info = self.fp_ep_info.get(str(p.get("ref") or "")) or {}
                pitch = ep_info.get("min_pitch_mm")
                if (
                    p["ptype"] == "smd" and p["layers"]
                    and id(p) not in self.ep_pad_ids and id(p) not in self.belly_pad_ids
                    and ep_info.get("has_belly_room") and (not ep_info.get("has_ep"))
                    and pitch is not None and float(pitch) <= 0.65
                ):
                    has_via = any(
                        m.get("ptype") == "thru_hole"
                        or any(vn == net and math.hypot(vx - m["x"], vy - m["y"]) <= 1.2 for vn, vx, vy, _ in self._near_vias(m["x"] - 1.2, m["y"] - 1.2, m["x"] + 1.2, m["y"] + 1.2))
                        for m in (isl_of.get(id(p)) or (p,))
                    )
                    pad_layer = p["layers"][0]
                    tgt_layer = "B.Cu" if (pad_layer == "F.Cu" and "B.Cu" in self.signal_layers) else (
                        self.signal_layers[0] if self.signal_layers[0] != pad_layer else self.signal_layers[-1]
                    )
                    if (not has_via) and tgt_layer != pad_layer:
                        vnode = self._try_belly_inward_via(net, p, tgt_layer, w_stub, hw_stub, role="belly", force_inward=True)
                        if vnode is not None:
                            new_pads.append(vnode)
                            placed += 1
                            if net in self.hs_nets:
                                self.pending_stitch.append((vnode["x"], vnode["y"]))
                            continue
                new_pads.append(p)
            self.net_pads[net] = new_pads
        return placed

    def _select_staggered_via(
        self, idx, d_tier, tiers, p, ux, ext_base, uy, has_ep, side_name, net, min_gap_needed, tgt_layer, stub_hw,
        pad_layer, side_pads,
    ):
        # Try assigned stagger tier first, then fall back to remaining tiers while checking neighbor corridor safety
        adj_neighbors = [
            side_pads[j]
            for j in (idx - 1, idx + 1)
            if 0 <= j < len(side_pads) and str(side_pads[j].get("net") or "") not in ("", net)
        ]
        tier_order = [d_tier] + [t for t in tiers if abs(t - d_tier) > 1e-6]
        chosen_via: tuple[float, float, list[tuple[float, float]]] | None = None
        for dt_cand in tier_order:
            vx_raw = p["x"] + ux * (ext_base + dt_cand)
            vy_raw = p["y"] + uy * (ext_base + dt_cand)
            vx_c = _rf(self.origin_x + round((vx_raw - self.origin_x) / self.grid_mm) * self.grid_mm)
            vy_c = _rf(self.origin_y + round((vy_raw - self.origin_y) / self.grid_mm) * self.grid_mm)
            if has_ep and self._via_hits_ep_interior(vx_c, vy_c, self.via_radius, allow_ep_ref=None):
                continue
            # Avoid pinching immediately adjacent non-same-net pad corridors (including high-clearance 3W rules)
            pinches = False
            for q in adj_neighbors:
                q_net = str(q.get("net") or "")
                q_ext = q["hw"] if side_name in ("left", "right") else q["hh"]
                q_far = (q["x"] + ux * (q_ext + 2.5), q["y"] + uy * (q_ext + 2.5))
                q_clr = self.req_clearance(net, q_net)
                d_corr = point_to_segment_dist((vx_c, vy_c), (q["x"], q["y"]), q_far)
                if q_clr > self.base_clearance + 0.05 and d_corr < self.via_radius + q_clr + 0.08:
                    pinches = True
                    break
                if d_corr < self.via_radius + max(self.base_clearance, 0.15) + 0.12:
                    for vn, ovx, ovy, _ in self._near_vias(q["x"], q["y"], q_far[0], q_far[1]):
                        if vn == q_net:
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
            oct_pts = self._octilinear_path(
                net, pad_layer, (p["x"], p["y"]), (vx_c, vy_c), stub_hw,
                stub_mode=True, exit_dir=(ux, uy), check_start_angle=True, check_end_angle=True,
            )
            if oct_pts is None:
                continue
            chosen_via = (vx_c, vy_c, oct_pts)
            break
        return chosen_via

    def _fanout_fine_pitch_side(
        self, side_pads, side_name, tiers, ux, uy, only_nets, periph, has_ep, min_gap_needed, ref, fanout_records,
    ):
        for idx, p in enumerate(side_pads):
            net = str(p.get("net") or "")
            if not net:
                continue
            ext_base = p["hw"] if side_name in ("left", "right") else p["hh"]
            d_tier = tiers[idx % len(tiers)]
            if id(p) not in self.pad_escape_map:
                stagger_d = 0.60 if (idx % 2 == 0) else 1.20
                esc_x = _rf(p["x"] + ux * (ext_base + stagger_d))
                esc_y = _rf(p["y"] + uy * (ext_base + stagger_d))
                self.pad_escape_map[id(p)] = (esc_x, esc_y)
                self.fine_pitch_pad_escape_meta[id(p)] = (ux, uy, ext_base, stagger_d, idx % 2)

            # Drop outward fanout via only for non-RF, multi-pad nets that are not already plane-dropped
            if only_nets is not None and net not in only_nets:
                continue
            if not self.allow_vias or net not in self.net_pads:
                continue
            if p not in self.net_pads[net]:
                continue
            ncs = {c.upper() for c in self.rules.net_classes(net)}
            if "RF_50" in ncs:
                continue
            if net in self.diff_net_to_pair:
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

            chosen_via = self._select_staggered_via(
                idx, d_tier, tiers, p, ux, ext_base, uy, has_ep, side_name, net, min_gap_needed, tgt_layer,
                stub_hw, pad_layer, side_pads,
            )
            if chosen_via is None:
                continue
            vx, vy, chosen_pts = chosen_via

            self.commit_polyline(net, pad_layer, chosen_pts, stub_w, vias=[(vx, vy)], role="fanout")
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

    def fanout_fine_pitch_pads(self, *, only_nets: set[str] | None = None) -> list[dict[str, Any]]:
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
                side_name, _, _, _ = self._pad_exit_dir(p)
                if side_name in sides:
                    sides[side_name].append(p)
                else:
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

                self._fanout_fine_pitch_side(
                    side_pads, side_name, tiers, ux, uy, only_nets, periph, has_ep, min_gap_needed, ref,
                    fanout_records,
                )

        return fanout_records

    def _fanout_stub_clears_wires(
        self,
        net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        hw: float,
    ) -> bool:
        """Check strict wire-to-wire clearance (without courtyard relaxation) for FreeRouting compatibility."""
        for sn, sx1, sy1, sx2, sy2, shw in self._near_segs(layer, x1, y1, x2, y2):
            if sn == net:
                continue
            clr = self.req_clearance(net, sn)
            if segment_to_segment_dist((x1, y1), (x2, y2), (sx1, sy1), (sx2, sy2)) < shw + hw + clr:
                return False
        return True

    def _pad_existing_escape_parity(self, p: dict[str, Any], ux: float, uy: float) -> int | None:
        """Return 0 (outward F.Cu), 1 (inward/cross-layer via), or None if pad `p` has no escape copper yet."""
        if id(p) in self.belly_pad_ids:
            return 1
        net = str(p.get("net") or "")
        if not net or not p["layers"]:
            return None
        ly = p["layers"][0]
        has_in = False
        has_out = False
        for sn, sx1, sy1, sx2, sy2, _ in self._near_segs(ly, p["x"] - 0.1, p["y"] - 0.1, p["x"] + 0.1, p["y"] + 0.1):
            if sn != net or _segment_to_pad_edge_dist((sx1, sy1), (sx2, sy2), p) > 0.05:
                continue
            d1 = math.hypot(sx1 - p["x"], sy1 - p["y"])
            d2 = math.hypot(sx2 - p["x"], sy2 - p["y"])
            ox, oy = (sx2, sy2) if d2 >= d1 else (sx1, sy1)
            dot = (ox - p["x"]) * ux + (oy - p["y"]) * uy
            if dot > 0.15:
                has_out = True
            elif dot < -0.15:
                has_in = True
        for vn, vx, vy, _ in self._near_vias(p["x"] - 1.5, p["y"] - 1.5, p["x"] + 1.5, p["y"] + 1.5):
            if vn == net and math.hypot(vx - p["x"], vy - p["y"]) <= 1.2:
                return 1
        if has_out:
            return 0
        if has_in:
            return 1
        return None

    def _place_staggered_cross_layer_via(
        self,
        net: str,
        p: dict[str, Any],
        pad_layer: str,
        tgt_layer: str,
        w_stub: float,
        hw_stub: float,
        ux: float,
        uy: float,
        ext: float,
        *,
        allow_inward: bool,
        adj_outward_pads: list[dict[str, Any]],
        role: str = "fanout",
    ) -> dict[str, Any] | None:
        """Drop a cross-layer via (`tgt_layer`) without belly room, respecting strict wire/via clearance."""
        px, py = p["x"], p["y"]
        tx, ty = -uy, ux  # tangent along pad row
        directions: list[tuple[bool, float, float]] = []
        if allow_inward:
            directions.append((True, -ux, -uy))
        directions.append((False, ux, uy))
        for is_in, dx, dy in directions:
            entry = self._pad_wide_entry_point(p, net, hw_stub, inward=is_in)
            ex, ey = entry
            entry_pts: list[tuple[float, float]] = [entry]
            if is_in and ext >= 0.45:
                # Try both pad-axis inner tip and lateral inner corners inside pad copper for strict wire-wire clearance
                lat_max = max(0.0, (p["hh"] if abs(ux) > 0.5 else p["hw"]) - 0.04)
                for ls in (0.0, -lat_max, lat_max):
                    cand_e = (_rf(px + dx * max(0.0, ext - 0.08) + tx * ls), _rf(py + dy * max(0.0, ext - 0.08) + ty * ls))
                    if cand_e not in entry_pts:
                        entry_pts.append(cand_e)
            for ep_pt in entry_pts:
                ex, ey = ep_pt
                for dist in (0.65, 0.85, 1.05, 1.35, 1.70):
                    for lat in (0.0, -0.25, 0.25, -0.50, 0.50, -0.75, 0.75):
                        vx = _rf(round((px + dx * (ext + dist) + tx * lat) * 20.0) / 20.0)
                        vy = _rf(round((py + dy * (ext + dist) + ty * lat) * 20.0) / 20.0)
                        if not self.point_ok(net, tgt_layer, vx, vy, hw_stub, is_via=True, stub_mode=False):
                            continue
                        oct_pts = self._octilinear_path(
                            net, pad_layer, (ex, ey), (vx, vy), hw_stub,
                            stub_mode=True, exit_dir=(dx, dy), check_end_angle=True, strict_fanout_wires=True,
                        )
                        if oct_pts is None:
                            continue
                        pinches = False
                        for q in adj_outward_pads:
                            qn = str(q.get("net") or "")
                            if not qn or qn == net:
                                continue
                            qc = self.req_clearance(net, qn)
                            q_far = (q["x"] + ux * (ext + 1.8), q["y"] + uy * (ext + 1.8))
                            if point_to_segment_dist((vx, vy), (q["x"], q["y"]), q_far) < self.via_radius + qc + 0.05:
                                pinches = True
                                break
                        if pinches:
                            continue
                        self.commit_polyline(net, pad_layer, oct_pts, w_stub, vias=[(vx, vy)], role=role)
                        return {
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
        return None

    def fanout_high_clearance_fine_pitch_pads(
        self,
        *,
        only_nets: set[str] | None = None,
        emit_outward_stubs: bool = False,
        soft_lock: bool = False,
    ) -> int:
        """Odd-even alternating cross-layer pre-fanout for fine-pitch (`<= 0.65`) high-clearance SMD runs."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return 0
        stub_role = "prefanout_soft" if soft_lock else "fanout"
        placed = 0
        for ref in sorted(self.fine_pitch_refs):
            ep_info = self.fp_ep_info[ref]
            pitch = float(ep_info.get("min_pitch_mm") or 0.5)
            has_ep = bool(ep_info.get("has_ep"))
            has_belly = bool(ep_info.get("has_belly_room")) and (not has_ep)
            by_side: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for p in ep_info.get("periph_pads") or ():
                if not p.get("layers"):
                    continue
                sname, _, _, _ = self._pad_exit_dir(p, inward=False)
                if sname:
                    by_side[(sname, p["layers"][0])].append(p)
            for (sname, pad_layer), spades in sorted(by_side.items()):
                spades.sort(key=lambda q: q["y"] if sname in ("left", "right") else q["x"])
                runs: list[list[dict[str, Any]]] = [[spades[0]]]
                for q in spades[1:]:
                    prev = runs[-1][-1]
                    if math.hypot(q["x"] - prev["x"], q["y"] - prev["y"]) <= 1.2 * pitch + 1e-4:
                        runs[-1].append(q)
                    else:
                        runs.append([q])
                tgt_layer = "B.Cu" if (pad_layer == "F.Cu" and "B.Cu" in self.signal_layers) else (
                    self.signal_layers[0] if self.signal_layers[0] != pad_layer else self.signal_layers[-1]
                )
                for run in runs:
                    if len(run) < 2:
                        continue
                    hc_idxs: set[int] = set()
                    for idx in range(len(run) - 1):
                        na, nb = str(run[idx].get("net") or ""), str(run[idx + 1].get("net") or "")
                        if not na or not nb or na == nb:
                            continue
                        w_avg = 0.5 * (self.net_track_width(na) + self.net_track_width(nb))
                        if self.req_clearance(na, nb) > pitch - w_avg + 0.02:
                            hc_idxs.update((idx, idx + 1))
                    if not hc_idxs:
                        continue
                    parities: dict[int, int] = {}
                    for idx, q in enumerate(run):
                        _, ux_q, uy_q, _ = self._pad_exit_dir(q, inward=False)
                        par = self._pad_existing_escape_parity(q, ux_q, uy_q)
                        if par is not None:
                            parities[idx] = par
                    for idx in sorted(hc_idxs):
                        p = run[idx]
                        net = str(p.get("net") or "")
                        if idx in parities or not net or (only_nets is not None and net not in only_nets):
                            continue
                        ncs = {c.upper() for c in self.rules.net_classes(net)}
                        if is_gnd_name(net) or ("POWER" in ncs) or ("RF_50" in ncs) or net in self.diff_net_to_pair:
                            continue
                        pads_n = self.net_pads.get(net) or []
                        if p not in pads_n or len(pads_n) < 2:
                            continue
                        if min(math.hypot(o["x"] - p["x"], o["y"] - p["y"]) for o in pads_n if o is not p) <= 2.5:
                            continue
                        anchor = min(parities.keys(), key=lambda k: (abs(k - idx), k)) if parities else None
                        parity = (parities[anchor] + abs(idx - anchor)) % 2 if anchor is not None else (idx % 2)
                        parities[idx] = parity
                        _, ux, uy, ext = self._pad_exit_dir(p, inward=False)
                        dru_w = self.rules._dru_constraint_max("track_width", net) or 0.0
                        w_stub = max(dru_w, min(self.net_track_width(net), 0.25))
                        hw_stub = 0.5 * w_stub
                        if parity == 1:
                            vnode = self._try_belly_inward_via(
                                net, p, tgt_layer, w_stub, hw_stub, role=stub_role, force_inward=True
                            ) if has_belly else None
                            if vnode is None:
                                adj_out = [run[k] for k in (idx - 1, idx + 1) if k in parities and parities[k] == 0]
                                vnode = self._place_staggered_cross_layer_via(
                                    net, p, pad_layer, tgt_layer, w_stub, hw_stub, ux, uy, ext,
                                    allow_inward=(not has_ep), adj_outward_pads=adj_out, role=stub_role,
                                )
                            if vnode is not None:
                                self.net_pads[net] = [vnode if q is p else q for q in self.net_pads[net]]
                                self.fanout_vias.append({"ref": ref, "pnum": p["pnum"], "net": net, "at": [vnode["x"], vnode["y"]], "outward_only": not has_belly})
                                if net in self.hs_nets:
                                    self.pending_stitch.append((vnode["x"], vnode["y"]))
                                placed += 1
                        else:
                            out_pt = (_rf(p["x"] + ux * (ext + 0.55)), _rf(p["y"] + uy * (ext + 0.55)))
                            self.pad_escape_map[id(p)] = out_pt
                            if emit_outward_stubs:
                                for d_out in (0.55, 0.40):
                                    ex = _rf(p["x"] + ux * (ext + d_out))
                                    ey = _rf(p["y"] + uy * (ext + d_out))
                                    if (
                                        self.point_ok(net, pad_layer, ex, ey, hw_stub, stub_mode=False)
                                        and self.seg_ok(net, pad_layer, p["x"], p["y"], ex, ey, hw_stub, stub_mode=True)
                                        and self._fanout_stub_clears_wires(net, pad_layer, p["x"], p["y"], ex, ey, hw_stub)
                                        and self.angle_ok(net, pad_layer, p["x"], p["y"], ux, uy, 94.0)
                                    ):
                                        self.commit_polyline(net, pad_layer, [(p["x"], p["y"]), (ex, ey)], w_stub, role=stub_role)
                                        placed += 1
                                        break
        return placed

    def _build_companion_field(self, ref_net: str, radius_mm: float = 4.0) -> dict[str, Any]:
        """Build a 2mm spatial hash of `ref_net` copper segments for companion differential-pair routing."""
        seg_bins: dict[str, dict[tuple[int, int], list[tuple[float, float, float, float]]]] = {}
        ref_layers: set[str] = set()
        for ly in self.layers:
            bins: dict[tuple[int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
            for sn, x1, y1, x2, y2, _ in self.segs[ly]:
                if sn != ref_net:
                    continue
                ref_layers.add(ly)
                seg4 = (x1, y1, x2, y2)
                gx0 = int((min(x1, x2) - radius_mm) // 2)
                gx1 = int((max(x1, x2) + radius_mm) // 2)
                gy0 = int((min(y1, y2) - radius_mm) // 2)
                gy1 = int((max(y1, y2) + radius_mm) // 2)
                for gx in range(gx0, gx1 + 1):
                    for gy in range(gy0, gy1 + 1):
                        bins[(gx, gy)].append(seg4)
            if bins:
                seg_bins[ly] = bins
        return {"net": ref_net, "radius_mm": radius_mm, "layers": ref_layers, "bins": seg_bins}

    @staticmethod
    def _companion_step_penalty(
        companion_field: dict[str, Any] | None,
        layer: str,
        x: float,
        y: float,
        step_len: float,
    ) -> float:
        """Non-negative corridor deviation penalty keeping companion N-net coupled to P-net."""
        if not companion_field or not companion_field.get("layers"):
            return 0.0
        bins = companion_field["bins"].get(layer)
        if not bins:
            return 0.65 * step_len
        cell = bins.get((int(x // 2), int(y // 2)))
        if not cell:
            return 0.65 * step_len
        best_d = 1e9
        for x1, y1, x2, y2 in cell:
            d = point_to_segment_dist((x, y), (x1, y1), (x2, y2))
            if d < best_d:
                best_d = d
        if 0.25 <= best_d <= 1.50:
            return 0.0
        if best_d < 0.25:
            return 0.04 * step_len
        if best_d <= 3.50:
            return 0.12 * step_len
        return 0.65 * step_len

    def default_max_expansions(
        self,
        dist_est: float = 20.0,
        *,
        is_gnd: bool = False,
        is_critical: bool = False,
        ignore_congestion: bool = False,
        attempt: int = 0,
    ) -> int:
        """Compute default A* expansion budget, scaling up for <=0.50 mm ultra-fine-pitch boards."""
        if self.max_expansions_override is not None:
            return int(self.max_expansions_override)
        if self.is_high_pin_count_board and len(self.layers) >= 2 and not is_gnd:
            floor_cap = max(20000, int(dist_est * 500))
            return min(80000, floor_cap) if ignore_congestion else min(45000, floor_cap)
        if self.has_ultra_fine_pitch and len(self.layers) >= 2:
            if is_gnd:
                return 7000
            if ignore_congestion:
                return min(80000, max(60000, int(dist_est * 1200)))
            if len(self.failed_connections) >= 3:
                return min(18000, max(10000, int(dist_est * 450)))
            if attempt == 0 and (not is_critical) and dist_est < 35.0:
                return min(25000, max(15000, int(dist_est * 750)))
            if attempt <= 1:
                return min(45000, max(35000, int(dist_est * 1000)))
            return min(80000, max(60000, int(dist_est * 1200)))
        return 7000 if is_gnd else min(11000, max(4000, int(dist_est * 350)))

    def _escape_smd_pads_to_layer(
        self,
        net: str,
        width: float,
        target_layer: str,
        *,
        pads: list[dict[str, Any]] | None = None,
        gnd_stitch: bool = True,
        role: str = "signal",
        stagger_index: int = 0,
    ) -> int:
        """Escape un-escaped SMD pads on `net` onto `target_layer` via short stub + transition via."""
        if not self.allow_vias or target_layer not in self.layers:
            return 0
        cand_pads = list(pads) if pads is not None else list(self.net_pads.get(net) or ())
        placed = 0
        dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
        if role == "diff":
            base_dists: tuple[float, ...] = (0.70, 0.95, 1.25, 1.55, 1.90, 2.25)
        else:
            base_dists = (0.70, 0.95, 1.25, 1.55, 1.90, 2.25, 0.45)
        stagger_dists = (1.35, 1.65, 1.05, 1.95, 0.75, 2.30) if (stagger_index % 2 == 1) else base_dists

        for idx_p, p in enumerate(cand_pads):
            if p.get("ptype") != "smd" or target_layer in (p.get("layers") or ()):
                continue
            px, py = float(p["x"]), float(p["y"])
            # Skip if already touching an existing same-net via
            already_via = any(
                vn == net and math.hypot(vx - px, vy - py) <= max(p["hw"], p["hh"]) + vrad + 1.6
                and len(self._net_connected_islands(net, [
                    p,
                    {
                        "x_mm": vx,
                        "y_mm": vy,
                        "x": vx,
                        "y": vy,
                        "hw": vrad,
                        "hh": vrad,
                        "size_w_mm": 2.0 * vrad,
                        "size_h_mm": 2.0 * vrad,
                        "shape": "circle",
                        "layers": list(self.layers),
                    },
                ])) <= 1
                for vn, vx, vy, vrad in self.vias
            )
            if already_via:
                continue

            pad_ly = p["layers"][0] if p.get("layers") else self.layers[0]
            p_dim = min(float(p.get("size_w_mm", width)), float(p.get("size_h_mm", width)))
            is_fp = str(p.get("ref") or "") in self.fine_pitch_refs
            w_stub = min(width, max(0.12 if is_fp else 0.15, dru_min_w, p_dim * 0.90))
            if "POWER" in {c.upper() for c in self.rules.net_classes(net)}:
                w_stub = max(w_stub, min(width, max(0.20, float(self.power_neckdown_width or 0.20))))
            hw_stub = 0.5 * w_stub
            sx, sy = self._pad_wide_entry_point(p, net, hw_stub, inward=False)

            side, ux, uy, ext = self._pad_exit_dir(p, inward=False)
            dirs: list[tuple[float, float]] = []
            if side and (abs(ux) > 1e-3 or abs(uy) > 1e-3):
                dirs.append((ux, uy))
            for cand_d in ((1.0, 0.0), (-1.0, 0.0), (0.0, 1.0), (0.0, -1.0),
                           (0.7071, 0.7071), (-0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, -0.7071)):
                if cand_d not in dirs:
                    dirs.append(cand_d)
            eff_ext = ext if side else max(float(p["hw"]), float(p["hh"]))

            escaped_this_pad = False
            dists = stagger_dists if (stagger_index % 2 == 1) else base_dists
            cand_dirs = dirs[:4] if role == "diff" else dirs
            for dux, duy in cand_dirs:
                nx_u, ny_u = -duy, dux
                for d_out in dists:
                    for lat in (0.0, 0.40, -0.40, 0.75, -0.75):
                        vx = _rf(sx + dux * (eff_ext + d_out) + nx_u * lat)
                        vy = _rf(sy + duy * (eff_ext + d_out) + ny_u * lat)
                        if not self.point_ok(net, pad_ly, vx, vy, hw_stub, is_via=True, stub_mode=True):
                            continue
                        if self._via_hits_fp_corridor(net, vx, vy):
                            continue
                        pts = self._octilinear_path(
                            net, pad_ly, (sx, sy), (vx, vy), hw_stub,
                            stub_mode=True, ignore_pad_ids={id(p)}, exit_dir=(dux, duy), check_end_angle=False,
                        )
                        if pts is not None:
                            self.commit_polyline(net, pad_ly, pts, w_stub, vias=[(vx, vy)], role=role)
                            if gnd_stitch:
                                self.pending_stitch.append((vx, vy))
                            placed += 1
                            escaped_this_pad = True
                            break
                    if escaped_this_pad:
                        break
                if escaped_this_pad:
                    break
        return placed

    def _retry_diff_pair_on_alternate_layers(
        self, prefer_layer, p_net, n_net, snap_before, width, _pair_metrics, best_score, best_snap, best_res,
    ):
        pref_cur = prefer_layer or self.signal_layers[0]
        alt_layer = (
            "B.Cu"
            if ("B.Cu" in self.signal_layers and pref_cur != "B.Cu")
            else next((ly for ly in self.signal_layers if ly != pref_cur), self.signal_layers[-1])
        )
        min_diff_exp = (
            (25000 if len(self.failed_connections) >= 3 else 65000)
            if (self.has_ultra_fine_pitch and len(self.layers) >= 2)
            else 16000
        )
        prev_exp = self.max_expansions_override
        self.max_expansions_override = max(prev_exp or 0, min_diff_exp)
        try:
            # Phase A: Symmetric SMD pad escape onto alternate layer + coupled single-layer routing on alt_layer
            alt_good = False
            for first_n, second_n, s_idx_a, s_idx_b in ((p_net, n_net, 1, 0), (n_net, p_net, 1, 0)):
                self._restore_router_state(snap_before)
                self._escape_smd_pads_to_layer(first_n, width, alt_layer, gnd_stitch=True, role="diff", stagger_index=s_idx_a)
                self._escape_smd_pads_to_layer(second_n, width, alt_layer, gnd_stitch=True, role="diff", stagger_index=s_idx_b)
                ok_a = self.route_net_mst(
                    first_n, width, [alt_layer], allow_vias=False, prefer_layer=alt_layer,
                    gnd_stitch=True, fallback_vias=False, role="diff",
                )
                comp_a = self._build_companion_field(first_n, radius_mm=4.0) if ok_a else None
                ok_b = self.route_net_mst(
                    second_n, width, [alt_layer], allow_vias=False, prefer_layer=alt_layer,
                    gnd_stitch=True, fallback_vias=False, role="diff",
                    companion_field=comp_a,
                )
                ok_pc, ok_nc = (ok_a, ok_b) if first_n == p_net else (ok_b, ok_a)
                sc_c, sk_c, _ = _pair_metrics(ok_pc, ok_nc)
                if sc_c < best_score:
                    best_score = sc_c
                    best_res = (ok_pc, ok_nc)
                    best_snap = self._snapshot_router_state()
                if ok_pc and ok_nc and sk_c <= 2.0:
                    alt_good = True
                    break

            # Phase B: Multi-layer allow_vias=True fallback if pure alt-layer did not resolve cleanly
            if not alt_good:
                for first_n, second_n in ((p_net, n_net), (n_net, p_net)):
                    self._restore_router_state(snap_before)
                    ok_a = self.route_net_mst(
                        first_n, width, self.signal_layers, allow_vias=True, prefer_layer=prefer_layer,
                        gnd_stitch=True, fallback_vias=True, role="diff",
                    )
                    comp_a = self._build_companion_field(first_n, radius_mm=4.0) if ok_a else None
                    ok_b = self.route_net_mst(
                        second_n, width, self.signal_layers, allow_vias=True, prefer_layer=prefer_layer,
                        gnd_stitch=True, fallback_vias=True, role="diff",
                        companion_field=comp_a,
                    )
                    ok_pc, ok_nc = (ok_a, ok_b) if first_n == p_net else (ok_b, ok_a)
                    sc_c, sk_c, _ = _pair_metrics(ok_pc, ok_nc)
                    if sc_c < best_score:
                        best_score = sc_c
                        best_res = (ok_pc, ok_nc)
                        best_snap = self._snapshot_router_state()
                    if ok_pc and ok_nc and sk_c <= 2.0:
                        break
        finally:
            self.max_expansions_override = prev_exp
        return best_snap, best_res

    def route_diff_pair_coupled(
        self,
        p_net: str,
        n_net: str,
        width: float,
        layers: list[str],
        *,
        allow_vias: bool = False,
        prefer_layer: str | None = None,
        gnd_stitch: bool = False,
        fallback_vias: bool = False,
    ) -> tuple[bool, bool]:
        """Route a differential pair with companion corridor guidance; try N->P order if P->N pinches around an obstacle."""
        has_p = len(self.net_pads.get(p_net) or ()) >= 2
        has_n = len(self.net_pads.get(n_net) or ()) >= 2
        if not (has_p and has_n):
            ok_p = self.route_net_mst(
                p_net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role="diff",
            ) if has_p else True
            ok_n = self.route_net_mst(
                n_net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role="diff",
            ) if has_n else True
            return ok_p, ok_n

        def _pair_metrics(ok_a: bool, ok_b: bool) -> tuple[tuple, float, float]:
            rp, vp, lp = self.net_elec_length(p_net)
            rn, vn, ln = self.net_elec_length(n_net)
            sk_m = abs(lp - ln)
            sk_r = abs((rp + self._net_via_z_sum(p_net)) - (rn + self._net_via_z_sum(n_net)))
            sk_eff = max(sk_m, sk_r)
            vdiff = abs(vp - vn)
            sc = (
                0 if (ok_a and ok_b) else 1,
                0 if sk_eff <= 6.0 else 1,
                max(0, vdiff - 1) if sk_eff <= 6.0 else 0,
                sk_eff,
                lp + ln + rp + rn,
            )
            return sc, sk_eff, vdiff

        snap_before = self._snapshot_router_state()
        self._pre_bridge_parallel_diff_connector_pads(p_net, n_net, width, prefer_layer or (layers[0] if layers else "F.Cu"))
        will_multi_fb = bool(fallback_vias and (not allow_vias) and self.allow_vias and len(self.signal_layers) > 1)
        prev_init_exp = self.max_expansions_override
        if will_multi_fb:
            self.max_expansions_override = min(prev_init_exp, 25000) if prev_init_exp is not None else 25000
        try:
            ok_p1 = self.route_net_mst(
                p_net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role="diff",
            )
            comp_p = self._build_companion_field(p_net, radius_mm=4.0) if ok_p1 else None
            ok_n1 = self.route_net_mst(
                n_net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role="diff",
                companion_field=comp_p,
            )
            score1, skew1, vdiff1 = _pair_metrics(ok_p1, ok_n1)
            if ok_p1 and ok_n1 and vdiff1 <= 1 and skew1 <= 1.8:
                self.completed_nets.add(p_net)
                self.completed_nets.add(n_net)
                return True, True
            if not ok_p1 and not ok_n1 and not will_multi_fb:
                return False, False

            best_score = score1
            best_res = (ok_p1, ok_n1)
            best_snap = self._snapshot_router_state()

            # Retry reversed order (N first, then P with companion guidance) so inner trace hugs obstacles without pinching outer trace
            self._restore_router_state(snap_before)
            ok_n2 = self.route_net_mst(
                n_net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role="diff",
            )
            comp_n = self._build_companion_field(n_net, radius_mm=4.0) if ok_n2 else None
            ok_p2 = self.route_net_mst(
                p_net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role="diff",
                companion_field=comp_n,
            )
            score2, skew2, _ = _pair_metrics(ok_p2, ok_n2)
            if score2 < best_score:
                best_score = score2
                best_res = (ok_p2, ok_n2)
                best_snap = self._snapshot_router_state()
        finally:
            self.max_expansions_override = prev_init_exp

        # If single-layer routing failed or forced a large wrap-around detour, try clean via crossover with boosted search
        both_ok_1 = ok_p1 and ok_n1
        both_ok_2 = ok_p2 and ok_n2
        best_complete_skew = min(
            [sk for ok_ab, sk in ((both_ok_1, skew1), (both_ok_2, skew2)) if ok_ab],
            default=float("inf"),
        )
        if (
            fallback_vias
            and (not allow_vias)
            and self.allow_vias
            and len(self.signal_layers) > 1
            and ((not (both_ok_1 or both_ok_2)) or best_complete_skew > 6.0)
        ):
            best_snap, best_res = self._retry_diff_pair_on_alternate_layers(
                prefer_layer, p_net, n_net, snap_before, width, _pair_metrics, best_score, best_snap, best_res,
            )

        self._restore_router_state(best_snap)
        return best_res

    def _commit_stub_polyline(
        self,
        net: str,
        layer: str,
        pts: list[tuple[float, float]],
        stub_w: float,
        trunk_w: float,
        dru_min_w: float,
        *,
        via_at: tuple[float, float] | None = None,
        role: str = "signal",
    ) -> None:
        """Commit an off-grid pad stub polyline, widening segments outside courtyards if necked down."""
        if len(pts) < 2:
            if via_at is not None:
                self.commit_polyline(net, layer, [via_at], stub_w, vias=[via_at], role=role)
            return
        if stub_w >= dru_min_w - 1e-6:
            vlist = [via_at] if via_at is not None else None
            self.commit_polyline(net, layer, pts, stub_w, vias=vlist, role=role)
            return
        runs: list[tuple[float, list[tuple[float, float]]]] = []
        for u, v in zip(pts, pts[1:]):
            if math.hypot(v[0] - u[0], v[1] - u[1]) <= 1e-4:
                continue
            w_leg = stub_w if self._seg_in_any_courtyard(layer, u[0], u[1], v[0], v[1]) else trunk_w
            if runs and abs(runs[-1][0] - w_leg) <= 1e-6:
                runs[-1][1].append(v)
            else:
                runs.append((w_leg, [u, v]))
        if not runs:
            if via_at is not None:
                self.commit_polyline(net, layer, [via_at], stub_w, vias=[via_at], role=role)
            return
        for idx, (w_run, rpts) in enumerate(runs):
            vlist = [via_at] if (via_at is not None and idx == len(runs) - 1) else None
            self.commit_polyline(net, layer, rpts, w_run, vias=vlist, role=role)

    def _stub_angle_checks(self, net, width, hw):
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

        def _oct_anchor_pts(
            layer_chk: str,
            a_pt: tuple[float, float],
            b_pt: tuple[float, float],
            stub_hw_chk: float,
            exit_vec: tuple[float, float] | None,
        ) -> tuple[list[tuple[float, float]] | None, float, bool]:
            """Build octilinear stub between pad entry and escape anchor with merge-width check."""
            pts_o = self._octilinear_path(
                net, layer_chk, a_pt, b_pt, stub_hw_chk,
                stub_mode=True, exit_dir=exit_vec, check_start_angle=False, check_end_angle=False,
                extra_ok=lambda c: len(c) >= 2 and all(_seg_angle_soft(layer_chk, u_p[0], u_p[1], v_p[0], v_p[1])[0] for u_p, v_p in zip(c, c[1:])),
            )
            if pts_o is None or len(pts_o) < 2:
                return None, 0.0, False
            a_pen_tot = 0.0
            for u_p, v_p in zip(pts_o, pts_o[1:]):
                _, pen_s = _seg_angle_soft(layer_chk, u_p[0], u_p[1], v_p[0], v_p[1])
                a_pen_tot = max(a_pen_tot, pen_s)
            merge_ok = (abs(width - 2.0 * stub_hw_chk) <= 1e-6) or all(
                self.seg_ok(net, layer_chk, u_p[0], u_p[1], v_p[0], v_p[1], hw, stub_mode=True)
                for u_p, v_p in zip(pts_o, pts_o[1:])
            )
            return pts_o, a_pen_tot, merge_ok
        return _seg_angle_soft, _bend_ok, _bend_soft, _oct_anchor_pts

    def _via_corridor_scorer(self, net):
        def _fp_via_corridor_penalty(pad_obj: dict[str, Any] | None, vx: float, vy: float) -> float:
            """Heavily penalize dropping a breakout via across neighboring fine-pitch pin escape corridors."""
            if pad_obj is None:
                return 0.0
            pref = str(pad_obj.get("ref") or "")
            if pref not in self.fine_pitch_refs or (self.fp_info.get(pref) or {}).get("pad_count", 0) < 8:
                return 0.0
            p_meta = self.fine_pitch_pad_escape_meta.get(id(pad_obj))
            pux, puy = (p_meta[0], p_meta[1]) if p_meta is not None else (0.0, 0.0)
            pen_c = 0.0
            for q in self._near_pads(vx - 1.4, vy - 1.4, vx + 1.4, vy + 1.4):
                if q.get("ref") != pref:
                    continue
                qnet = str(q.get("net") or "")
                if not qnet or qnet == net or id(q) in self.ep_pad_ids:
                    continue
                q_meta = self.fine_pitch_pad_escape_meta.get(id(q))
                if p_meta is not None and q_meta is not None and (pux * q_meta[0] + puy * q_meta[1]) < 0.5:
                    continue
                q_esc = self.pad_escape(q, dist_out=1.8, inward=False)
                q_clr = self.req_clearance(net, qnet)
                d_ray = point_to_segment_dist((vx, vy), (q["x"], q["y"]), q_esc)
                need_d = self.via_radius + q_clr + 0.08
                if d_ray < need_d:
                    pen_c += 40.0 + 15.0 * (need_d - d_ray)
            return pen_c
        return _fp_via_corridor_penalty

    def _start_escape_anchors(self, start_pad, width, net, sx, sy, _oct_anchor_pts, stub_ls, s_stub_hw, start_esc):
        s_anchors: list[tuple[tuple[float, float], float, bool, list[tuple[float, float]]]] = []
        fp_s_meta = self.fine_pitch_pad_escape_meta.get(id(start_pad)) if start_pad is not None else None
        if fp_s_meta is not None:
            fux, fuy, fext, fstag, fparity = fp_s_meta
            alt_stag = 1.20 if fstag < 0.9 else 0.60
            s_ep_info = self.fp_ep_info.get(str(start_pad.get("ref") or "")) or {}
            s_pitch = float(s_ep_info.get("min_pitch_mm") or 0.5)
            s_has_belly = bool(s_ep_info.get("has_belly_room") and not s_ep_info.get("has_ep"))
            s_prefer_inward = (
                s_has_belly
                and (fparity == 1)
                and (width + self.req_clearance(net, net) > s_pitch - 0.05)
            )
            out_base_pen = 0.55 if s_prefer_inward else 0.0
            in_base_pen = 0.0 if s_prefer_inward else 0.45
            for d_idx, d_cand in enumerate((fstag, alt_stag, 0.40, 0.25)):
                cand_esc = (_rf(start_pad["x"] + fux * (fext + d_cand)), _rf(start_pad["y"] + fuy * (fext + d_cand)))
                if math.hypot(cand_esc[0] - sx, cand_esc[1] - sy) <= 0.01:
                    continue
                pre_pts, a_pen, sa_merge_ok = _oct_anchor_pts(stub_ls, (sx, sy), cand_esc, s_stub_hw, (fux, fuy))
                if pre_pts is not None:
                    s_anchors.append((cand_esc, out_base_pen + a_pen + d_idx * 0.12, sa_merge_ok, pre_pts))
            # Allow inward belly escape for no-EP fine-pitch packages (alternating parity for 3W crowded buses)
            if s_has_belly:
                for in_idx, in_d in enumerate((0.70, 1.40)):
                    in_esc = (_rf(start_pad["x"] - fux * (fext + in_d)), _rf(start_pad["y"] - fuy * (fext + in_d)))
                    pre_in, a_in_pen, in_merge_ok = _oct_anchor_pts(stub_ls, (sx, sy), in_esc, s_stub_hw, (-fux, -fuy))
                    if pre_in is not None:
                        s_anchors.append((in_esc, in_base_pen + a_in_pen + in_idx * 0.12, in_merge_ok, pre_in))
        elif start_esc and math.hypot(start_esc[0] - sx, start_esc[1] - sy) > 0.01:
            pre_esc, a_pen, sa_merge_ok = _oct_anchor_pts(stub_ls, (sx, sy), start_esc, s_stub_hw, None)
            if pre_esc is not None:
                s_anchors.append((start_esc, a_pen, sa_merge_ok, pre_esc))
        if s_anchors:
            s_anchors.append(((sx, sy), 0.55 if fp_s_meta is not None else 0.45, True, [(_rf(sx), _rf(sy))]))
        else:
            s_anchors.append(((sx, sy), 0.0, True, [(_rf(sx), _rf(sy))]))
        return s_anchors

    def _goal_escape_anchors(self, goal_pad, width, net, gx, gy, _oct_anchor_pts, stub_lg, g_stub_hw, goal_esc):
        g_anchors: list[tuple[tuple[float, float], float, bool, list[tuple[float, float]]]] = []
        fp_g_meta = self.fine_pitch_pad_escape_meta.get(id(goal_pad)) if goal_pad is not None else None
        if fp_g_meta is not None:
            fux, fuy, fext, fstag, fparity = fp_g_meta
            alt_stag = 1.20 if fstag < 0.9 else 0.60
            g_ep_info = self.fp_ep_info.get(str(goal_pad.get("ref") or "")) or {}
            g_pitch = float(g_ep_info.get("min_pitch_mm") or 0.5)
            g_has_belly = bool(g_ep_info.get("has_belly_room") and not g_ep_info.get("has_ep"))
            g_prefer_inward = (
                g_has_belly
                and (fparity == 1)
                and (width + self.req_clearance(net, net) > g_pitch - 0.05)
            )
            out_base_pen_g = 0.55 if g_prefer_inward else 0.0
            in_base_pen_g = 0.0 if g_prefer_inward else 0.45
            for d_idx, d_cand in enumerate((fstag, alt_stag, 0.40, 0.25)):
                cand_esc = (_rf(goal_pad["x"] + fux * (fext + d_cand)), _rf(goal_pad["y"] + fuy * (fext + d_cand)))
                if math.hypot(cand_esc[0] - gx, cand_esc[1] - gy) <= 0.01:
                    continue
                post_pts, a2_pen, ga_merge_ok = _oct_anchor_pts(stub_lg, cand_esc, (gx, gy), g_stub_hw, None)
                if post_pts is not None:
                    g_anchors.append((cand_esc, out_base_pen_g + a2_pen + d_idx * 0.12, ga_merge_ok, post_pts))
            if g_has_belly:
                for in_idx, in_d in enumerate((0.70, 1.40)):
                    in_esc_g = (_rf(goal_pad["x"] - fux * (fext + in_d)), _rf(goal_pad["y"] - fuy * (fext + in_d)))
                    post_in, a2_in_pen, in_merge_g = _oct_anchor_pts(stub_lg, in_esc_g, (gx, gy), g_stub_hw, None)
                    if post_in is not None:
                        g_anchors.append((in_esc_g, in_base_pen_g + a2_in_pen + in_idx * 0.12, in_merge_g, post_in))
        elif goal_esc and math.hypot(goal_esc[0] - gx, goal_esc[1] - gy) > 0.01:
            post_esc, a2_pen, ga_merge_ok = _oct_anchor_pts(stub_lg, goal_esc, (gx, gy), g_stub_hw, None)
            if post_esc is not None:
                g_anchors.append((goal_esc, a2_pen, ga_merge_ok, post_esc))
        if g_anchors:
            g_anchors.append(((gx, gy), 0.55 if fp_g_meta is not None else 0.45, True, [(_rf(gx), _rf(gy))]))
        else:
            g_anchors.append(((gx, gy), 0.0, True, [(_rf(gx), _rf(gy))]))
        return g_anchors

    def _add_start_candidates(
        self, s_anchors, s_via, best_s_pen, ly, net, hw, _fp_via_corridor_penalty, start_pad, stub_ls, s_stub_hw,
        s_stub_w, dru_min_w, _seg_angle_soft, width, _bend_soft, start_cands, _bend_ok,
    ):
        is_bga_direct = bool(start_pad is not None and start_pad.get("is_bga_escape") and (not s_via) and s_stub_w >= width - 1e-6)
        win_passes = ((1, 0.25), (5, 1.30)) if is_bga_direct else ((5, 1.30),)
        for sa, sa_pen, sa_merge_ok, s_pre_pts in s_anchors:
            sa_dir = (
                (s_pre_pts[-1][0] - s_pre_pts[-2][0], s_pre_pts[-1][1] - s_pre_pts[-2][1])
                if len(s_pre_pts) >= 2
                else None
            )
            n_before = len(start_cands)
            for dlim, max_dst in win_passes:
                if len(start_cands) > n_before:
                    break
                for dx in range(-dlim, dlim + 1):
                    for dy in range(-dlim, dlim + 1):
                        ix, iy = self.snap_x(sa[0]) + dx, self.snap_y(sa[1]) + dy
                        if not (0 <= ix < self.nx and 0 <= iy < self.ny):
                            continue
                        px, py = self.pt_mm(ix, iy)
                        dst = math.hypot(px - sa[0], py - sa[1])
                        if dst > max_dst:
                            continue
                        pen_lb = dst + sa_pen + (2.5 if s_via else 0.0)
                        if pen_lb >= best_s_pen.get((ly, ix, iy), 1e9):
                            continue
                        if s_via and not self.point_ok(net, ly, px, py, hw, is_via=True):
                            continue
                        via_c_pen = _fp_via_corridor_penalty(start_pad, px, py) if s_via else 0.0
                        if pen_lb + via_c_pen >= best_s_pen.get((ly, ix, iy), 1e9):
                            continue
                        ang_pen = sa_pen + via_c_pen
                        can_merge_s = (not s_via) and (stub_ls == ly) and sa_merge_ok
                        if dst > 1e-4:
                            def _tail_extra_ok(c: list[tuple[float, float]]) -> bool:
                                if len(c) < 2:
                                    return False
                                if len(s_pre_pts) >= 2 and not _bend_ok(
                                    s_pre_pts[-2][0], s_pre_pts[-2][1], sa[0], sa[1], c[1][0], c[1][1]
                                ):
                                    return False
                                for u_t, v_t in zip(c, c[1:]):
                                    leg_hw = (
                                        hw
                                        if (s_stub_w < dru_min_w - 1e-6 and not self._seg_in_any_courtyard(stub_ls, u_t[0], u_t[1], v_t[0], v_t[1]))
                                        else s_stub_hw
                                    )
                                    if leg_hw > s_stub_hw + 1e-6 and not self.seg_ok(net, stub_ls, u_t[0], u_t[1], v_t[0], v_t[1], leg_hw, stub_mode=True):
                                        return False
                                    if not _seg_angle_soft(stub_ls, u_t[0], u_t[1], v_t[0], v_t[1])[0]:
                                        return False
                                return True

                            tail_pts = self._octilinear_path(
                                net, stub_ls, sa, (px, py), s_stub_hw,
                                stub_mode=True, exit_dir=sa_dir, check_start_angle=False, check_end_angle=False,
                                extra_ok=_tail_extra_ok,
                            )
                            if tail_pts is None or len(tail_pts) < 2:
                                continue
                            for u_t, v_t in zip(tail_pts, tail_pts[1:]):
                                leg_hw = (
                                    hw
                                    if (s_stub_w < dru_min_w - 1e-6 and not self._seg_in_any_courtyard(stub_ls, u_t[0], u_t[1], v_t[0], v_t[1]))
                                    else s_stub_hw
                                )
                                _, b_pen = _seg_angle_soft(stub_ls, u_t[0], u_t[1], v_t[0], v_t[1])
                                ang_pen += b_pen
                                if can_merge_s and abs(width - s_stub_w) > 1e-6:
                                    can_merge_s = (leg_hw >= hw - 1e-6) or self.seg_ok(
                                        net, stub_ls, u_t[0], u_t[1], v_t[0], v_t[1], hw, stub_mode=True
                                    )
                            if len(s_pre_pts) >= 2:
                                ang_pen += _bend_soft(s_pre_pts[-2][0], s_pre_pts[-2][1], sa[0], sa[1], tail_pts[1][0], tail_pts[1][1])
                            s_stub_pts = list(s_pre_pts) + [pt for pt in tail_pts[1:]]
                            last_dx = s_stub_pts[-1][0] - s_stub_pts[-2][0]
                            last_dy = s_stub_pts[-1][1] - s_stub_pts[-2][1]
                            last_l = math.hypot(last_dx, last_dy)
                            s_vec = (last_dx / last_l, last_dy / last_l) if (not s_via and last_l > 1e-6) else (0.0, 0.0)
                        else:
                            s_stub_pts = list(s_pre_pts)
                            if len(s_stub_pts) >= 2 and not s_via:
                                last_dx = s_stub_pts[-1][0] - s_stub_pts[-2][0]
                                last_dy = s_stub_pts[-1][1] - s_stub_pts[-2][1]
                                last_l = math.hypot(last_dx, last_dy)
                                s_vec = (last_dx / last_l, last_dy / last_l) if last_l >= 0.015 else (0.0, 0.0)
                            else:
                                s_vec = (0.0, 0.0)
                        pen = dst + ang_pen + (2.5 if s_via else 0.0)
                        if pen < best_s_pen.get((ly, ix, iy), 1e9):
                            best_s_pen[(ly, ix, iy)] = pen
                            start_cands.append((ly, ix, iy, pen, s_via, s_stub_pts, stub_ls, s_vec, can_merge_s))

    def _add_goal_candidates(
        self, g_anchors, g_via, best_g_pen, ly, net, hw, _fp_via_corridor_penalty, goal_pad, stub_lg, g_stub_hw,
        g_stub_w, dru_min_w, _seg_angle_soft, width, _bend_soft, goal_cands, _bend_ok,
    ):
        is_bga_direct = bool(goal_pad is not None and goal_pad.get("is_bga_escape") and (not g_via) and g_stub_w >= width - 1e-6)
        win_passes = ((1, 0.25), (5, 1.30)) if is_bga_direct else ((5, 1.30),)
        for ga, ga_pen, ga_merge_ok, g_post_pts in g_anchors:
            ga_in_dir = (
                (g_post_pts[1][0] - g_post_pts[0][0], g_post_pts[1][1] - g_post_pts[0][1])
                if len(g_post_pts) >= 2
                else None
            )
            n_before = len(goal_cands)
            for dlim, max_dst in win_passes:
                if len(goal_cands) > n_before:
                    break
                for dx in range(-dlim, dlim + 1):
                    for dy in range(-dlim, dlim + 1):
                        ix2, iy2 = self.snap_x(ga[0]) + dx, self.snap_y(ga[1]) + dy
                        if not (0 <= ix2 < self.nx and 0 <= iy2 < self.ny):
                            continue
                        px2, py2 = self.pt_mm(ix2, iy2)
                        dst2 = math.hypot(px2 - ga[0], py2 - ga[1])
                        if dst2 > max_dst:
                            continue
                        pen2_lb = dst2 + ga_pen + (2.5 if g_via else 0.0)
                        if pen2_lb >= best_g_pen.get((ly, ix2, iy2), 1e9):
                            continue
                        if g_via and not self.point_ok(net, ly, px2, py2, hw, is_via=True):
                            continue
                        via_c_pen2 = _fp_via_corridor_penalty(goal_pad, px2, py2) if g_via else 0.0
                        if pen2_lb + via_c_pen2 >= best_g_pen.get((ly, ix2, iy2), 1e9):
                            continue
                        ang_pen2 = ga_pen + via_c_pen2
                        can_merge_g = (not g_via) and (stub_lg == ly) and ga_merge_ok
                        if dst2 > 1e-4:
                            def _head_extra_ok(c: list[tuple[float, float]]) -> bool:
                                if len(c) < 2:
                                    return False
                                if len(g_post_pts) >= 2 and not _bend_ok(
                                    c[-2][0], c[-2][1], ga[0], ga[1], g_post_pts[1][0], g_post_pts[1][1]
                                ):
                                    return False
                                for u_h, v_h in zip(c, c[1:]):
                                    leg_hw2 = (
                                        hw
                                        if (g_stub_w < dru_min_w - 1e-6 and not self._seg_in_any_courtyard(stub_lg, u_h[0], u_h[1], v_h[0], v_h[1]))
                                        else g_stub_hw
                                    )
                                    if leg_hw2 > g_stub_hw + 1e-6 and not self.seg_ok(net, stub_lg, u_h[0], u_h[1], v_h[0], v_h[1], leg_hw2, stub_mode=True):
                                        return False
                                    if not _seg_angle_soft(stub_lg, u_h[0], u_h[1], v_h[0], v_h[1])[0]:
                                        return False
                                return True

                            head_pts = self._octilinear_path(
                                net, stub_lg, (px2, py2), ga, g_stub_hw,
                                stub_mode=True, exit_dir=ga_in_dir, check_start_angle=False, check_end_angle=False,
                                extra_ok=_head_extra_ok,
                            )
                            if head_pts is None or len(head_pts) < 2:
                                continue
                            for u_h, v_h in zip(head_pts, head_pts[1:]):
                                leg_hw2 = (
                                    hw
                                    if (g_stub_w < dru_min_w - 1e-6 and not self._seg_in_any_courtyard(stub_lg, u_h[0], u_h[1], v_h[0], v_h[1]))
                                    else g_stub_hw
                                )
                                _, b2_pen = _seg_angle_soft(stub_lg, u_h[0], u_h[1], v_h[0], v_h[1])
                                ang_pen2 += b2_pen
                                if can_merge_g and abs(width - g_stub_w) > 1e-6:
                                    can_merge_g = (leg_hw2 >= hw - 1e-6) or self.seg_ok(
                                        net, stub_lg, u_h[0], u_h[1], v_h[0], v_h[1], hw, stub_mode=True
                                    )
                            if len(g_post_pts) >= 2:
                                ang_pen2 += _bend_soft(
                                    head_pts[-2][0], head_pts[-2][1], ga[0], ga[1], g_post_pts[1][0], g_post_pts[1][1]
                                )
                            g_stub_pts = list(head_pts[:-1]) + list(g_post_pts)
                            first_dx = g_stub_pts[1][0] - g_stub_pts[0][0]
                            first_dy = g_stub_pts[1][1] - g_stub_pts[0][1]
                            first_l = math.hypot(first_dx, first_dy)
                            g_vec = (first_dx / first_l, first_dy / first_l) if (not g_via and first_l > 1e-6) else (0.0, 0.0)
                        else:
                            g_stub_pts = list(g_post_pts)
                            if len(g_stub_pts) >= 2 and not g_via:
                                first_dx = g_stub_pts[1][0] - g_stub_pts[0][0]
                                first_dy = g_stub_pts[1][1] - g_stub_pts[0][1]
                                first_l = math.hypot(first_dx, first_dy)
                                g_vec = (first_dx / first_l, first_dy / first_l) if first_l >= 0.015 else (0.0, 0.0)
                            else:
                                g_vec = (0.0, 0.0)
                        pen2 = dst2 + ang_pen2 + (2.5 if g_via else 0.0)
                        if pen2 < best_g_pen.get((ly, ix2, iy2), 1e9):
                            best_g_pen[(ly, ix2, iy2)] = pen2
                            goal_cands.append((ly, ix2, iy2, pen2, g_via, g_stub_pts, stub_lg, g_vec, can_merge_g))

    def _escape_candidates(
        self, allowed_layers, s_pad_layers, g_pad_layers, eff_allow_vias, start_pad, width, net, sx, sy,
        _oct_anchor_pts, s_stub_hw, start_esc, hw, _fp_via_corridor_penalty, s_stub_w, dru_min_w, _seg_angle_soft,
        _bend_soft, _bend_ok, goal_pad, gx, gy, g_stub_hw, goal_esc, g_stub_w,
    ):
        start_cands = []
        goal_cands = []
        best_s_pen: dict[tuple[str, int, int], float] = {}
        best_g_pen: dict[tuple[str, int, int], float] = {}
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
                s_anchors = self._start_escape_anchors(
                    start_pad, width, net, sx, sy, _oct_anchor_pts, stub_ls, s_stub_hw, start_esc,
                )
                self._add_start_candidates(
                    s_anchors, s_via, best_s_pen, ly, net, hw, _fp_via_corridor_penalty, start_pad, stub_ls,
                    s_stub_hw, s_stub_w, dru_min_w, _seg_angle_soft, width, _bend_soft, start_cands, _bend_ok,
                )

            if can_direct_g:
                stub_lg, g_via = ly, False
            elif eff_allow_vias and g_pad_layers:
                stub_lg = next((pl for pl in ("F.Cu", "B.Cu") if pl in g_pad_layers), next(iter(g_pad_layers)))
                g_via = True
            else:
                stub_lg, g_via = None, False

            if stub_lg is not None:
                g_anchors = self._goal_escape_anchors(
                    goal_pad, width, net, gx, gy, _oct_anchor_pts, stub_lg, g_stub_hw, goal_esc,
                )
                self._add_goal_candidates(
                    g_anchors, g_via, best_g_pen, ly, net, hw, _fp_via_corridor_penalty, goal_pad, stub_lg,
                    g_stub_hw, g_stub_w, dru_min_w, _seg_angle_soft, width, _bend_soft, goal_cands, _bend_ok,
                )
        return start_cands, goal_cands

    def _commit_search_path(
        self, found_li, found_cidx, ny, allowed_layers_t, parent_arr, total_cells, start_meta, goal_set, net,
        s_stub_w, width, dru_min_w, role, g_stub_w, gnd_stitch_on_via,
    ):
        chain: list[tuple[str, int, int]] = []
        cur_li, cur_cidx = found_li, found_cidx
        while True:
            c_ix, c_iy = divmod(cur_cidx, ny)
            chain.append((allowed_layers_t[cur_li], c_ix, c_iy))
            par_sid = parent_arr[cur_li][cur_cidx]
            if par_sid == -1:
                break
            cur_li, cur_cidx = divmod(par_sid, total_cells)
        chain.reverse()

        sl, six, siy = chain[0]
        spx, spy = self.pt_mm(six, siy)
        s_need_via, s_stub_pts, stub_ls, merge_s = start_meta[chain[0]]
        gl, gix, giy = chain[-1]
        gpx, gpy = self.pt_mm(gix, giy)
        _, g_need_via, g_stub_pts, stub_lg, _, merge_g = goal_set[chain[-1]]

        # True-width merge check: only merge stub into trunk if every stub segment already passed at full trunk hw
        vias_used: list[tuple[float, float]] = []
        if not merge_s:
            ly_s_eff = stub_ls if s_need_via else sl
            self._commit_stub_polyline(
                net, ly_s_eff, s_stub_pts, s_stub_w, width, dru_min_w,
                via_at=(spx, spy) if s_need_via else None, role=role,
            )
            if s_need_via:
                vias_used.append((spx, spy))

        run_layer = chain[0][0]
        run_pts: list[tuple[float, float]] = []
        if merge_s:
            run_pts.extend(s_stub_pts)
        start_chain_pt = self.pt_mm(chain[0][1], chain[0][2])
        if not run_pts or math.hypot(start_chain_pt[0] - run_pts[-1][0], start_chain_pt[1] - run_pts[-1][1]) > 1e-4:
            run_pts.append(start_chain_pt)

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
            for pt_g in g_stub_pts:
                if not run_pts or math.hypot(pt_g[0] - run_pts[-1][0], pt_g[1] - run_pts[-1][1]) > 1e-4:
                    run_pts.append(pt_g)
        if len(run_pts) >= 2:
            self.commit_polyline(net, run_layer, run_pts, width, role=role)

        if not merge_g:
            ly_g_eff = stub_lg if g_need_via else gl
            self._commit_stub_polyline(
                net, ly_g_eff, g_stub_pts, g_stub_w, width, dru_min_w,
                via_at=(gpx, gpy) if g_need_via else None, role=role,
            )
            if g_need_via:
                vias_used.append((gpx, gpy))

        if gnd_stitch_on_via and vias_used:
            self.pending_stitch.extend(vias_used)
        return True

    def _try_short_hop(
        self, gx, sx, gy, sy, prefer_layer, allowed_layers, s_pad_layers, g_pad_layers, s_stub_w, g_stub_w, width,
        start_pad, net, role, _seg_angle_soft,
    ):
        # Direct short-hop fast path (octilinear, verified at full trunk hw if no fanout relaxation)
        if math.hypot(gx - sx, gy - sy) <= 2.5:
            order_l = ([prefer_layer] + [ly for ly in allowed_layers if ly != prefer_layer]) if prefer_layer else list(allowed_layers)
            for ly in order_l:
                if ly in s_pad_layers and ly in g_pad_layers:
                    direct_w = min(s_stub_w, g_stub_w) if self.pad_fanout_clr is not None else width
                    direct_hw = 0.5 * direct_w
                    s_exit = None
                    if start_pad is not None and start_pad.get("ptype") == "smd":
                        _, ux_d, uy_d, _ = self._pad_exit_dir(start_pad, inward=False)
                        if abs(ux_d) > 1e-3 or abs(uy_d) > 1e-3:
                            s_exit = (ux_d, uy_d)
                    hop_pts = self._octilinear_path(
                        net, ly, (sx, sy), (gx, gy), direct_hw,
                        stub_mode=True, exit_dir=s_exit, check_start_angle=False, check_end_angle=False,
                        extra_ok=lambda c, ly_h=ly: all(_seg_angle_soft(ly_h, u_p[0], u_p[1], v_p[0], v_p[1])[0] for u_p, v_p in zip(c, c[1:])),
                    )
                    if hop_pts is not None:
                        self.commit_polyline(net, ly, hop_pts, direct_w, role=role)
                        return True
        return False

    def _expand_search_vias(self, search, li, g, cidx, ly, px, py, cur_sid, ix, iy):
        via_cost = float(self.hparams.via_cost) + (4.5 if search.same_layer_lg else 0.0)
        via_corr_fn = self._fp_any_via_corridor_penalty
        has_fp_corr = bool(self.fp_corridor_bins)
        heappush = heapq.heappush
        hypot = math.hypot
        other_lis = search.other_li_all[li]
        if other_lis:
            base_via_ng = g + via_cost
            if any(base_via_ng < search.best_g_arr[nli][cidx] - 1e-6 for nli in other_lis):
                vok = search.via_ok_cache.get(cidx)
                if vok is None:
                    if search.vgrid is not None and search.vgrid[cidx] == _STATIC_HARD_BLOCKED:
                        vok = False
                    else:
                        vok = self.point_ok(search.net, ly, px, py, search.hw, is_via=True)
                    search.via_ok_cache[cidx] = vok
                if vok:
                    ng_v = base_via_ng + (via_corr_fn(search.net, px, py) if has_fp_corr else 0.0)
                    f_v = ng_v + hypot(px - search.gx, py - search.gy) * search.h_weight
                    for nli in other_lis:
                        bg_n = search.best_g_arr[nli]
                        if ng_v < bg_n[cidx] - 1e-6:
                            bg_n[cidx] = ng_v
                            search.parent_arr[nli][cidx] = cur_sid
                            heappush(search.pq, (f_v, ng_v, nli, ix, iy, 0.0, 0.0))

    def _expand_search_frontier(self, search, strict_angles, max_expansions, ny):
        heappop, heappush, hypot = heapq.heappop, heapq.heappush, math.hypot
        nx_lim, ny_lim = self.nx - 1, self.ny - 1
        grid_mm, origin_x, origin_y = self.grid_mm, self.origin_x, self.origin_y
        turn_pen_45 = (
            min(float(self.hparams.turn_pen_45), 0.05)
            if search.net in self._lg_all_nets
            else float(self.hparams.turn_pen_45)
        )
        comp_step_pen, corr_step_pen = self._companion_step_penalty, self._fp_corridor_step_penalty
        gx_mm, gy_mm, node_vecs = self._gx_mm, self._gy_mm, self.node_vecs
        history_cost, seg_ok_grid = self.history_cost, self._seg_ok_grid
        has_hist = bool(history_cost)
        has_comp = bool(search.companion_field and search.companion_field.get("layers"))
        min_goal_dot_base = 0.0523 if strict_angles else -0.05
        expansions = 0
        found_goal: tuple[str, int, int] | None = None
        found_li = -1
        found_cidx = -1
        while search.pq and expansions < max_expansions:
            _, g, li, ix, iy, pdx, pdy = heappop(search.pq)
            cidx = ix * ny + iy
            bg_ly = search.best_g_arr[li]
            if g > bg_ly[cidx] + 1e-6:
                continue
            goal_li = search.goal_by_li[li]
            no_prev = (pdx == 0.0 and pdy == 0.0)
            if cidx in goal_li:
                g_vec_st = goal_li[cidx][4]
                if no_prev or g_vec_st == (0.0, 0.0) or (pdx * g_vec_st[0] + pdy * g_vec_st[1]) >= min_goal_dot_base:
                    found_li = li
                    found_cidx = cidx
                    found_goal = (search.allowed_layers_t[li], ix, iy)
                    break
            expansions += 1
            ly = search.allowed_layers_t[li]
            px, py = gx_mm[ix], gy_mm[iy]
            tgrid, towner = search.tgrids[li]
            has_nvec = search.has_nvec_by_li[li]
            step_factor = search.step_factor_by_li[li]
            par_ly = search.parent_arr[li]
            is_root = par_ly[cidx] == -1
            k_cur = (search.net, ly, round(px * 100), round(py * 100)) if has_nvec else None
            has_k_cur = has_nvec and (k_cur in node_vecs)
            min_a_cur = (93.0 if len(node_vecs[k_cur]) == 1 else 86.0) if (has_k_cur and (strict_angles or is_root)) else 86.0
            min_dot_cur = 0.0523 if (strict_angles and is_root) else -0.05
            corr_on_cur = search.corr_on_by_li[li]
            comp_rate_ly = search.comp_rate_by_li[li]
            corr_rate_ly = search.corr_rate_by_li[li]
            cur_sid = li * search.total_cells + cidx

            for dx, dy, step_mul, ux, uy in _DIRS_NORM:
                nx_i, ny_i = ix + dx, iy + dy
                if not (1 <= nx_i < nx_lim and 1 <= ny_i < ny_lim):
                    continue
                turn_pen = 0.0
                if not no_prev:
                    dot = pdx * ux + pdy * uy
                    if dot < min_dot_cur:
                        continue
                    if dot <= 0.5:
                        turn_pen = 0.65
                    elif dot < 0.999:
                        turn_pen = turn_pen_45
                step_len = step_mul * grid_mm
                base_ng = g + step_len * step_factor + turn_pen
                ncidx = nx_i * ny + ny_i
                if base_ng >= bg_ly[ncidx] - 1e-6:
                    continue
                npx, npy = gx_mm[nx_i], gy_mm[ny_i]
                ng = base_ng
                if has_hist:
                    ng += history_cost.get((ly, int(npx - origin_x), int(npy - origin_y)), 0.0) * step_len
                    if ng >= bg_ly[ncidx] - 1e-6:
                        continue
                if has_comp:
                    cr = comp_rate_ly.get(ncidx)
                    if cr is None:
                        cr = comp_step_pen(search.companion_field, ly, npx, npy, 1.0)
                        comp_rate_ly[ncidx] = cr
                    ng += cr * step_len
                    if ng >= bg_ly[ncidx] - 1e-6:
                        continue
                if corr_on_cur:
                    kr = corr_rate_ly.get(ncidx)
                    if kr is None:
                        kr = corr_step_pen(search.net, ly, npx, npy, 1.0)
                        corr_rate_ly[ncidx] = kr
                    ng += kr * step_len
                    if ng >= bg_ly[ncidx] - 1e-6:
                        continue
                if ncidx in goal_li:
                    g_vec = goal_li[ncidx][4]
                    if g_vec != (0.0, 0.0) and (ux * g_vec[0] + uy * g_vec[1]) < 0.0523:
                        continue
                if has_k_cur and not self.angle_ok(search.net, ly, px, py, ux, uy, min_a_cur):
                    continue
                if has_nvec:
                    k_nxt = (search.net, ly, round(npx * 100), round(npy * 100))
                    if k_nxt in node_vecs:
                        min_a = (93.0 if len(node_vecs[k_nxt]) == 1 else 86.0) if (strict_angles or ncidx in goal_li) else 86.0
                        if not self.angle_ok(search.net, ly, npx, npy, -ux, -uy, min_a):
                            continue
                if not seg_ok_grid(search.net, search.nidx, search.pidx, ly, ix, iy, nx_i, ny_i, px, py, npx, npy, search.hw, tgrid, towner):
                    continue
                bg_ly[ncidx] = ng
                par_ly[ncidx] = cur_sid
                h = hypot(npx - search.gx, npy - search.gy)
                heappush(search.pq, (ng + h * search.h_weight, ng, li, nx_i, ny_i, ux, uy))

            if search.vgrid is not None:
                self._expand_search_vias(search, li, g, cidx, ly, px, py, cur_sid, ix, iy)
        return found_goal, found_li, found_cidx

    def _initialize_search(
        self, start_cands, goal_cands, allowed_layers, companion_field, net, role, width, eff_allow_vias, gx, gy,
        prefer_layer, h_weight, hw,
    ):
        start_cands.sort(key=lambda t: t[3])
        goal_cands.sort(key=lambda t: t[3])
        goal_set: dict[tuple[str, int, int], tuple] = {}
        for ly, ix, iy, d, via_flag, ga, stub_lg, g_vec, can_merge_g in goal_cands:
            if (ly, ix, iy) not in goal_set:
                goal_set[(ly, ix, iy)] = (d, via_flag, ga, stub_lg, g_vec, can_merge_g)

        allowed_layers_t = tuple(allowed_layers)
        n_ly = len(allowed_layers_t)
        ly_to_i = {ly_a: i for i, ly_a in enumerate(allowed_layers_t)}
        ny = self.ny
        total_cells = self.nx * ny
        best_g_arr = [[1e18] * total_cells for _ in range(n_ly)]
        parent_arr = [[-1] * total_cells for _ in range(n_ly)]
        goal_by_li: list[dict[int, tuple]] = [{} for _ in range(n_ly)]
        for (gly, gix_k, giy_k), gmeta in goal_set.items():
            goal_by_li[ly_to_i[gly]][gix_k * ny + giy_k] = gmeta

        pq: list[tuple[float, float, int, int, int, float, float]] = []
        start_meta: dict[tuple[str, int, int], tuple] = {}
        seen_s: set[tuple[str, int, int]] = set()


        grid_mm = self.grid_mm

        gx_mm = self._gx_mm
        gy_mm = self._gy_mm

        node_vec_nl = self._node_vec_nl

        has_comp = bool(companion_field and companion_field.get("layers"))
        has_fp_corr = bool(self.fp_corridor_bins)
        nidx = self._snet_idx(net)
        pidx = self._partner_idx.get(nidx, -1)
        tgrids = [self._get_static_track_grid(ly_a, hw) for ly_a in allowed_layers_t]
        other_li_all = [tuple(j for j in range(n_ly) if j != i) for i in range(n_ly)]
        has_nvec_by_li = [(net, ly_a) in node_vec_nl for ly_a in allowed_layers_t]
        step_factor_by_li = [1.0 + (0.0 if (prefer_layer is None or ly_a == prefer_layer) else 0.15) for ly_a in allowed_layers_t]
        pwr_inner_pen_by_li = [0.0] * n_ly
        if self.power_widening and role == "power" and not is_gnd_name(net):
            same_net_pour_layers = {str(pr.get("layer") or "") for pr in (self.pours_by_net.get(net) or ())}
            for i_ly, ly_a in enumerate(allowed_layers_t):
                if ly_a.startswith("In") and ly_a.endswith(".Cu") and ly_a not in same_net_pour_layers:
                    tgt_w = self.rules.power_track_width_mm(net, ly_a, default=width)
                    if tgt_w > width * 1.05:
                        step_factor_by_li[i_ly] += 1.2 if tgt_w > width * 1.5 else 0.45
                        pwr_inner_pen_by_li[i_ly] = 2.5
        corr_on_by_li = [
            (has_fp_corr and (ly_a in ("F.Cu", "B.Cu") or bool(self.bga_escape_anchors)))
            or (net in self._lg_all_nets)
            for ly_a in allowed_layers_t
        ]
        comp_rate_by_li: list[dict[int, float]] = [{} for _ in range(n_ly)]
        corr_rate_by_li: list[dict[int, float]] = [{} for _ in range(n_ly)]
        vgrid = self._get_static_via_grid() if eff_allow_vias else None
        via_ok_cache: dict[int, bool] = {}

        heappush = heapq.heappush
        hypot = math.hypot


        for ly, ix, iy, d, via_flag, sa, stub_ls, s_vec, can_merge_s in start_cands[:40]:
            st = (ly, ix, iy)
            if st in seen_s:
                continue
            seen_s.add(st)
            start_meta[st] = (via_flag, sa, stub_ls, can_merge_s)
            px, py = gx_mm[ix], gy_mm[iy]
            h = hypot(px - gx, py - gy)
            if has_comp and companion_field is not None:
                l_pen = 0.0 if ly in companion_field["layers"] else 2.5
            else:
                l_pen = 0.0 if (prefer_layer is None or ly == prefer_layer) else 1.5
            li = ly_to_i[ly]
            l_pen += pwr_inner_pen_by_li[li]
            g0 = d + l_pen
            cidx = ix * ny + iy
            best_g_arr[li][cidx] = g0
            parent_arr[li][cidx] = -1
            heappush(pq, (g0 + h * h_weight, g0, li, ix, iy, s_vec[0], s_vec[1]))
        direct_s_ly = {t[0] for t in start_cands if not t[4]}
        direct_g_ly = {t[0] for t in goal_cands if not t[4]}
        same_layer_lg = bool(net in self._lg_all_nets and (direct_s_ly & direct_g_ly))
        search = _SearchGrid(
            allowed_layers_t=allowed_layers_t, parent_arr=parent_arr, best_g_arr=best_g_arr,
            goal_by_li=goal_by_li, pq=pq, tgrids=tgrids, other_li_all=other_li_all,
            has_nvec_by_li=has_nvec_by_li, step_factor_by_li=step_factor_by_li, corr_on_by_li=corr_on_by_li,
            comp_rate_by_li=comp_rate_by_li, corr_rate_by_li=corr_rate_by_li, vgrid=vgrid,
            via_ok_cache=via_ok_cache, nidx=nidx, pidx=pidx, gx=gx, gy=gy, h_weight=h_weight, hw=hw,
            total_cells=total_cells, net=net, companion_field=companion_field, same_layer_lg=same_layer_lg,
        )
        return search, goal_set, start_meta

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
        companion_field: dict[str, Any] | None = None,
    ) -> bool:
        eff_allow_vias = bool(allow_vias and self.allow_vias and len(allowed_layers) > 1)
        dist_est = math.hypot(float(goal_xy[0]) - float(start_xy[0]), float(goal_xy[1]) - float(start_xy[1]))
        if max_expansions is None:
            is_crit = (role in ("diff", "hs")) or (net in self.diff_net_to_pair) or (net in self._lg_all_nets)
            max_expansions = self.default_max_expansions(dist_est, is_gnd=is_gnd_name(net), is_critical=is_crit)
        hw_base = float(self.hparams.heuristic_weight)
        if strict_angles and net in self._lg_all_nets:
            h_weight = min(hw_base, 1.10)
        else:
            h_weight = max(hw_base, 1.55 * (hw_base / 1.38)) if dist_est > 35.0 else hw_base

        hw = 0.5 * width
        sx, sy = float(start_xy[0]), float(start_xy[1])
        gx, gy = float(goal_xy[0]), float(goal_xy[1])
        s_pad_layers = set(start_layers or [allowed_layers[0]])
        g_pad_layers = set(goal_layers or [allowed_layers[0]])

        # Safe narrow stub widths near fine-pitch pads when pad width < trunk width (respect DRU min track width)
        dru_min_w = self.rules._dru_constraint_max("track_width", net) or 0.0
        net_classes_u = {c.upper() for c in self.rules.net_classes(net)}
        eff_dru_stub = dru_min_w
        if "POWER" in net_classes_u and self.power_neckdown_width is not None and dru_min_w > self.power_neckdown_width:
            eff_dru_stub = self.power_neckdown_width
        s_is_bga = bool(start_pad is not None and start_pad.get("is_bga_escape"))
        g_is_bga = bool(goal_pad is not None and goal_pad.get("is_bga_escape"))
        s_is_fp = s_is_bga or bool(start_pad is not None and str(start_pad.get("ref") or "") in self.fine_pitch_refs)
        g_is_fp = g_is_bga or bool(goal_pad is not None and str(goal_pad.get("ref") or "") in self.fine_pitch_refs)
        s_floor = max(0.12 if s_is_fp else 0.15, eff_dru_stub)
        g_floor = max(0.12 if g_is_fp else 0.15, eff_dru_stub)
        s_stub_w = width if start_pad_dim is None else min(width, max(s_floor, start_pad_dim * (0.85 if s_is_fp else 0.95)))
        g_stub_w = width if goal_pad_dim is None else min(width, max(g_floor, goal_pad_dim * (0.85 if g_is_fp else 0.95)))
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

        _seg_angle_soft, _bend_ok, _bend_soft, _oct_anchor_pts = self._stub_angle_checks(net, width, hw)

        if self._try_short_hop(
            gx, sx, gy, sy, prefer_layer, allowed_layers, s_pad_layers, g_pad_layers, s_stub_w, g_stub_w, width,
            start_pad, net, role, _seg_angle_soft,
        ):
            return True

        _fp_via_corridor_penalty = self._via_corridor_scorer(net)

        can_neck = (
            (("POWER" in net_classes_u and self.power_neckdown_width is not None) or s_is_bga or g_is_bga)
            and (s_stub_w > s_floor + 1e-6 or g_stub_w > g_floor + 1e-6)
        )
        stub_attempts = [(s_stub_w, g_stub_w)]
        if can_neck:
            stub_attempts.append((min(s_stub_w, s_floor), min(g_stub_w, g_floor)))

        for cur_sw, cur_gw in stub_attempts:
            s_stub_w, g_stub_w = cur_sw, cur_gw
            s_stub_hw, g_stub_hw = 0.5 * s_stub_w, 0.5 * g_stub_w
            start_cands, goal_cands = self._escape_candidates(
                allowed_layers, s_pad_layers, g_pad_layers, eff_allow_vias, start_pad, width, net, sx, sy,
                _oct_anchor_pts, s_stub_hw, start_esc, hw, _fp_via_corridor_penalty, s_stub_w, dru_min_w,
                _seg_angle_soft, _bend_soft, _bend_ok, goal_pad, gx, gy, g_stub_hw, goal_esc, g_stub_w,
            )
            if not start_cands or not goal_cands:
                continue
            search, goal_set, start_meta = self._initialize_search(
                start_cands, goal_cands, allowed_layers, companion_field, net, role, width, eff_allow_vias, gx, gy,
                prefer_layer, h_weight, hw,
            )
            ny = self.ny
            found_goal, found_li, found_cidx = self._expand_search_frontier(search, strict_angles, max_expansions, ny)
            if found_goal is not None:
                return self._commit_search_path(
                    found_li, found_cidx, ny, search.allowed_layers_t, search.parent_arr, search.total_cells,
                    start_meta, goal_set, net, s_stub_w, width, dru_min_w, role, g_stub_w, gnd_stitch_on_via,
                )
            if search.pq:
                break
        return False

    def place_gnd_stitch_near(self, vx: float, vy: float) -> tuple[float, float] | None:
        """Place a GND return stitching via within 2.0 mm unless a GND via or PTH GND pad already exists."""
        if not self.allow_vias:
            return None
        gnd_net = self.primary_gnd_net
        # Check existing GND vias and thru_hole GND pads within 1.92 mm (safe margin under 2.0 mm SI-003 limit)
        for vn, gx0, gy0, _ in self.vias:
            if vn in self.gnd_net_names and math.hypot(vx - gx0, vy - gy0) <= 1.92:
                return None
        for p in self.pads:
            if p["ptype"] == "thru_hole" and p.get("net") in self.gnd_net_names:
                if math.hypot(vx - p["x"], vy - p["y"]) <= 1.92:
                    return None

        best: tuple[float, float] | None = None
        for try_stub, avoid_corr in ((False, True), (False, False), (True, False)):
            for gstep, deg_step in ((0.2, 15), (0.1, 10), (0.05, 5)):
                for r in (0.85, 0.95, 1.05, 1.15, 1.25, 1.35, 1.45, 1.55, 1.65, 1.75, 1.85, 1.95, 1.98, 0.75, 0.65, 0.55):
                    for deg in range(0, 360, deg_step):
                        ang = math.radians(deg)
                        gx = _rf(round((vx + r * math.cos(ang)) / gstep) * gstep)
                        gy = _rf(round((vy + r * math.sin(ang)) / gstep) * gstep)
                        if (
                            math.hypot(vx - gx, vy - gy) <= 1.98
                            and not any(math.hypot(gx - vx0, gy - vy0) < self.via_size + 0.15 for _, vx0, vy0, _ in self.vias)
                            and (not avoid_corr or not self._via_hits_fp_corridor(gnd_net, gx, gy))
                            and self.point_ok(
                                gnd_net, self.layers[0], gx, gy, self.via_radius, is_via=True, stub_mode=try_stub
                            )
                        ):
                            best = (gx, gy)
                            break
                    if best is not None:
                        break
                if best is not None:
                    break
            if best is not None:
                break

        if best is None:
            return None

        gx, gy = best
        via_layers = list(self._through_via_layers)
        locked = self._should_lock(gnd_net, "stitch")
        self._index_via(gnd_net, gx, gy, self.via_radius, layers=via_layers)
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

    def _via_z_len(self, layers: list[str] | tuple[str, ...] | None = None) -> float:
        ly_list = list(layers) if layers else self._through_via_layers
        idx_map = self.board_layer_index or self.layer_index
        n_layers = len(idx_map)
        if n_layers >= 2 and len(ly_list) >= 2:
            l1, l2 = str(ly_list[0]), str(ly_list[1])
            if l1 in idx_map and l2 in idx_map:
                return self.board_thickness_mm * abs(idx_map[l1] - idx_map[l2]) / (n_layers - 1)
        return self.board_thickness_mm

    def _net_via_z_sum(self, net: str) -> float:
        return sum(
            self._via_z_len(self.via_layers_by_id.get(id(v)))
            for v in self.vias
            if v[0] == net
        )

    def _longest_terminal_path(self, pad_entries, adj):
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
        return best_path

    def net_elec_length(self, net: str) -> tuple[float, int, float]:
        """Compute main-path electrical length (matching audit_si_emc SI-002), falling back to total copper."""
        net_segs = [
            (ly, sx1, sy1, sx2, sy2)
            for ly in self.layers
            for sn, sx1, sy1, sx2, sy2, _ in self.segs[ly]
            if sn == net
        ]
        net_via_entries = [v for v in self.vias if v[0] == net]
        raw_seg = sum(math.hypot(x2 - x1, y2 - y1) for _, x1, y1, x2, y2 in net_segs)
        via_z_list = [self._via_z_len(self.via_layers_by_id.get(id(v))) for v in net_via_entries]
        raw_total = raw_seg + sum(via_z_list)
        net_pads_orig = [p for p in self.pads if p.get("net") == net]
        if len(net_pads_orig) < 2 or not net_segs:
            return raw_seg, len(net_via_entries), raw_total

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
        all_cu_layers = list(self.board_copper_layers or self.layers)
        for v in net_via_entries:
            _, vx, vy, _ = v
            vlayers = [str(ly) for ly in (self.via_layers_by_id.get(id(v)) or ()) if str(ly).endswith(".Cu")]
            if not vlayers or "*.Cu" in vlayers or ("F.Cu" in vlayers and "B.Cu" in vlayers):
                target_layers = [ly for ly in all_cu_layers if ly.endswith(".Cu")] or list(self.layers)
            else:
                target_layers = vlayers
            for ly in target_layers:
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

        for v, v_z in zip(net_via_entries, via_z_list):
            _, vx, vy, _ = v
            same_xy = [idx for idx, (_, nx, ny) in enumerate(node_coords) if math.hypot(nx - vx, ny - vy) <= 0.05]
            for i in range(len(same_xy)):
                for j in range(i + 1, len(same_xy)):
                    adj[same_xy[i]].append((same_xy[j], v_z))
                    adj[same_xy[j]].append((same_xy[i], v_z))

        pad_entries: list[tuple[str, int]] = []
        for p in net_pads_orig:
            best_idx = None
            best_d = 0.25
            players = p.get("layers") or ()
            is_pth = p.get("ptype") == "thru_hole" or "*.Cu" in players or not players
            pth_nodes: list[int] = []
            for idx, (ly, nx, ny) in enumerate(node_coords):
                if (not is_pth) and (ly not in players):
                    continue
                d = math.hypot(nx - p["x"], ny - p["y"])
                if d <= 0.25 and is_pth:
                    pth_nodes.append(idx)
                if d <= best_d:
                    best_d = d
                    best_idx = idx
            if is_pth and len(pth_nodes) >= 2:
                for i in range(len(pth_nodes)):
                    for j in range(i + 1, len(pth_nodes)):
                        adj[pth_nodes[i]].append((pth_nodes[j], 0.0))
                        adj[pth_nodes[j]].append((pth_nodes[i], 0.0))
            if best_idx is not None:
                pad_entries.append((str(p["ref"]), best_idx))

        if len(pad_entries) < 2:
            return raw_seg, len(net_via_entries), raw_total
        best_path = self._longest_terminal_path(pad_entries, adj)

        if best_path >= 0.0:
            return raw_seg, len(net_via_entries), best_path
        return raw_seg, len(net_via_entries), raw_total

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
                self._node_vec_nl.add((net, layer))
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

    def _check_meander_polyline_ok(
        self,
        short_net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        meander_pts: list[tuple[float, float]],
        hw: float,
    ) -> bool:
        """Validate DRC, fine-pitch corridor avoidance, and same-net self-clearance for a meander train."""
        segs = [
            (a, b) for a, b in zip(meander_pts, meander_pts[1:])
            if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4
        ]
        if not segs:
            return False
        for a, b in segs:
            if not self.seg_ok(short_net, layer, a[0], a[1], b[0], b[1], hw):
                return False

        min_bx = min(pt[0] for pt in meander_pts)
        min_by = min(pt[1] for pt in meander_pts)
        max_bx = max(pt[0] for pt in meander_pts)
        max_by = max(pt[1] for pt in meander_pts)

        if self.fp_corridor_bins and (layer in ("F.Cu", "B.Cu") or bool(self.bga_escape_anchors)):
            partner = self.pair_partner.get(short_net)
            for gx_c in range(int((min_bx - 0.8) // 2), int((max_bx + 0.8) // 2) + 1):
                for gy_c in range(int((min_by - 0.8) // 2), int((max_by + 0.8) // 2) + 1):
                    for ply, pnet, ax, ay, bx, by, is_inward in self.fp_corridor_bins.get((gx_c, gy_c), ()):
                        if is_inward or ply != layer or pnet == short_net or (partner and pnet == partner) or pnet in self.completed_nets:
                            continue
                        need_c = hw + self.req_clearance(short_net, pnet) + 0.15
                        if any(segment_to_segment_dist(a, b, (ax, ay), (bx, by)) < need_c for a, b in segs):
                            return False

        self_clr = max(0.16, self.base_clearance)
        min_self_c2c = 2.0 * hw + self_clr
        for i in range(len(segs)):
            for j in range(i + 2, len(segs)):
                if segment_to_segment_dist(segs[i][0], segs[i][1], segs[j][0], segs[j][1]) < min_self_c2c:
                    return False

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
            for a, b in segs:
                if segment_to_segment_dist(a, b, (sx1, sy1), (sx2, sy2)) < hw + shw + self_clr:
                    return False
        return True

    def _try_uniform_meander_on_segment(
        self,
        short_net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        diff: float,
        width: float,
        min_amp_mm: float = _MIN_MEANDER_AMP_MM,
    ) -> list[tuple[float, float]] | None:
        """Build a uniform-amplitude, uniform-pitch 45-deg trombone meander train (default amp >= 0.40 mm)."""
        x1, y1, x2, y2, flipped = _canonicalize_meander_seg(x1, y1, x2, y2)
        L = math.hypot(x2 - x1, y2 - y1)
        if L < 1.35 or diff <= 0.02:
            return None
        ux, uy = (x2 - x1) / L, (y2 - y1) / L
        is_axis = abs(ux) > 0.999 or abs(uy) > 0.999
        is_diag = abs(abs(ux) - 0.70710678) < 0.02 and abs(abs(uy) - 0.70710678) < 0.02
        if not (is_axis or is_diag):
            return None
        nx_u, ny_u = -uy, ux
        hw = 0.5 * width
        min_self_sep = width + max(0.16, self.base_clearance) + 0.02
        flat_top = max(0.24, min_self_sep)
        pitch_gap = max(0.30, min_self_sep)
        end_margin = max(0.14, 0.85 * width)
        gain_per_mm = 2.0 * (math.sqrt(2.0) - 1.0)

        avail = L - 2.0 * end_margin
        min_lobe_span = 2.0 * min_amp_mm + flat_top
        max_n = min(12, int((avail + pitch_gap + 1e-9) // (min_lobe_span + pitch_gap)))
        if max_n < 1:
            return None

        scored_n: list[tuple[int, float, int]] = []
        for n in range(1, max_n + 1):
            max_h_n = ((avail - (n - 1) * pitch_gap) / n - flat_top) * 0.5
            if max_h_n < min_amp_mm - 1e-6:
                continue
            h_ideal = diff / (gain_per_mm * n)
            if max(0.45, min_amp_mm) <= h_ideal <= 1.25 and h_ideal <= max_h_n + 1e-6:
                tier = 0
                err = abs(h_ideal - 0.75)
            elif min_amp_mm <= h_ideal <= min(2.40, max_h_n + 1e-6):
                tier = 1
                err = abs(h_ideal - 0.85)
            elif h_ideal > min(2.40, max_h_n):
                max_gain = n * gain_per_mm * min(max_h_n, 2.20)
                tier = 2
                err = -max_gain
            else:
                tier = 3
                err = abs(min_amp_mm - h_ideal) + 0.2 * n
            scored_n.append((tier, err, n))
        scored_n.sort()

        best_score: tuple[float, int, float] | None = None
        best_pts: list[tuple[float, float]] | None = None
        for _, _, n in scored_n:
            max_h_fit = ((avail - (n - 1) * pitch_gap) / n - flat_top) * 0.5
            h_ideal = diff / (gain_per_mm * n)
            h_top = min(h_ideal, max_h_fit, 2.20)
            raw_h_cands = [h_top, 0.85 * h_top, 0.70 * h_top, 0.55 * h_top, min_amp_mm]
            h_cands: list[float] = []
            for hc in raw_h_cands:
                hc_r = round(float(hc), 3)
                if hc_r >= min_amp_mm - 1e-6 and hc_r <= max_h_fit + 1e-6:
                    hc_clamped = max(min_amp_mm, min(max_h_fit, hc_r))
                    if all(abs(hc_clamped - prev) > 0.035 for prev in h_cands):
                        h_cands.append(hc_clamped)

            for h_try in h_cands:
                lobe_span = 2.0 * h_try + flat_top
                total_span = n * lobe_span + (n - 1) * pitch_gap
                if total_span > avail + 1e-6:
                    continue
                seen_starts: list[float] = []
                for frac in (0.5, 0.36, 0.64):
                    s_start = max(end_margin, min(L - end_margin - total_span, frac * L - 0.5 * total_span))
                    if any(abs(s_start - ss) < 0.15 for ss in seen_starts):
                        continue
                    seen_starts.append(s_start)
                    for sign in (1.0, -1.0):
                        pts_inner: list[tuple[float, float]] = []
                        for k in range(n):
                            s0 = s_start + k * (lobe_span + pitch_gap)
                            pA = (_rf(x1 + ux * s0), _rf(y1 + uy * s0))
                            pB = (
                                _rf(x1 + ux * (s0 + h_try) + sign * nx_u * h_try),
                                _rf(y1 + uy * (s0 + h_try) + sign * ny_u * h_try),
                            )
                            pC = (
                                _rf(x1 + ux * (s0 + h_try + flat_top) + sign * nx_u * h_try),
                                _rf(y1 + uy * (s0 + h_try + flat_top) + sign * ny_u * h_try),
                            )
                            pD = (
                                _rf(x1 + ux * (s0 + 2.0 * h_try + flat_top)),
                                _rf(y1 + uy * (s0 + 2.0 * h_try + flat_top)),
                            )
                            pts_inner.extend((pA, pB, pC, pD))
                        if self._check_meander_polyline_ok(short_net, layer, x1, y1, x2, y2, pts_inner, hw):
                            gain = n * gain_per_mm * h_try
                            cand_score = (round(abs(diff - gain), 4), 0 if min_amp_mm <= h_try <= 1.30 else 1, abs(h_try - 0.80))
                            if abs(diff - gain) <= 0.08 and min_amp_mm <= h_try <= 1.35:
                                return list(reversed(pts_inner)) if flipped else pts_inner
                            if best_score is None or cand_score < best_score:
                                best_score = cand_score
                                best_pts = pts_inner
                            break
        return list(reversed(best_pts)) if (flipped and best_pts is not None) else best_pts

    def _try_chamfered_trombone_train(
        self,
        short_net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        diff: float,
        width: float,
        best_pts: list[tuple[float, float]] | None,
        best_gain: float,
    ) -> list[tuple[float, float]] | None:
        """Multi-lobe 45-degree chamfered U-trombone train for compact high-density channels."""
        L = math.hypot(x2 - x1, y2 - y1)
        if L < 1.8 or diff < 0.6:
            return best_pts
        ux, uy = (x2 - x1) / L, (y2 - y1) / L
        nx_u, ny_u = -uy, ux
        hw = 0.5 * width
        min_self_c2c = width + max(0.16, self.base_clearance)
        c = round(max(0.225, min_self_c2c / math.sqrt(2.0) + 0.01), 3)
        min_leg = round(min_self_c2c + 0.02, 3)
        flat_top = max(0.28, min_self_c2c + 0.02)
        pitch_gap = max(0.30, min_self_c2c + 0.02)
        end_margin = max(0.14, 0.85 * width)
        lobe_span = 4.0 * c + flat_top
        avail = L - 2.0 * end_margin
        max_n = min(14, int((avail + pitch_gap + 1e-9) // (lobe_span + pitch_gap)))
        base_gain = 4.0 * (math.sqrt(2.0) - 1.0) * c
        for n in range(max_n, 1, -1):
            total_span = n * lobe_span + (n - 1) * pitch_gap
            if total_span > avail + 1e-6:
                continue
            leg_ideal = 0.5 * (diff / n - base_gain)
            if leg_ideal < min_leg - 0.01:
                continue
            leg_cap = min(max(leg_ideal, min_leg), 2.5)
            for raw_lv in (leg_cap, 0.85 * leg_cap, 0.70 * leg_cap, 0.55, 0.42, min_leg):
                leg = round(max(min_leg, round(raw_lv / 0.02) * 0.02), 4)
                if leg > leg_cap + 0.025:
                    continue
                gain = n * (2.0 * leg + base_gain)
                if gain > diff + 0.03 or (gain <= best_gain + 0.05 and gain < diff - 0.15):
                    continue
                s_start = max(end_margin, min(L - end_margin - total_span, 0.5 * (L - total_span)))
                for sign in (1.0, -1.0):
                    pts_inner: list[tuple[float, float]] = []
                    for k in range(n):
                        s0 = s_start + k * (lobe_span + pitch_gap)
                        pA = (_rf(x1 + ux * s0), _rf(y1 + uy * s0))
                        pB = (_rf(x1 + ux * (s0 + c) + sign * nx_u * c), _rf(y1 + uy * (s0 + c) + sign * ny_u * c))
                        pB2 = (_rf(pB[0] + sign * nx_u * leg), _rf(pB[1] + sign * ny_u * leg))
                        pC1 = (_rf(pB2[0] + ux * c + sign * nx_u * c), _rf(pB2[1] + uy * c + sign * ny_u * c))
                        pC2 = (_rf(pC1[0] + ux * flat_top), _rf(pC1[1] + uy * flat_top))
                        pD1 = (_rf(pC2[0] + ux * c - sign * nx_u * c), _rf(pC2[1] + uy * c - sign * ny_u * c))
                        pD2 = (_rf(pD1[0] - sign * nx_u * leg), _rf(pD1[1] - sign * ny_u * leg))
                        pE = (_rf(x1 + ux * (s0 + lobe_span)), _rf(y1 + uy * (s0 + lobe_span)))
                        pts_inner.extend((pA, pB, pB2, pC1, pC2, pD1, pD2, pE))
                    if self._check_meander_polyline_ok(short_net, layer, x1, y1, x2, y2, pts_inner, hw):
                        if abs(diff - gain) <= 0.15:
                            return pts_inner
                        if gain > best_gain:
                            best_gain, best_pts = gain, pts_inner
                        break
        return best_pts

    def _try_chamfered_trombone_on_segment(
        self,
        short_net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        diff: float,
        width: float,
    ) -> list[tuple[float, float]] | None:
        """Build a 45-degree chamfered U-trombone (135-deg interior bends) for large skews (>= 0.6 mm)."""
        x1, y1, x2, y2, flipped = _canonicalize_meander_seg(x1, y1, x2, y2)
        L = math.hypot(x2 - x1, y2 - y1)
        if L < 1.8 or diff < 0.6:
            return None
        ux, uy = (x2 - x1) / L, (y2 - y1) / L
        is_axis = abs(ux) > 0.999 or abs(uy) > 0.999
        is_diag = abs(abs(ux) - 0.70710678) < 0.02 and abs(abs(uy) - 0.70710678) < 0.02
        if not (is_axis or is_diag):
            return None
        nx_u, ny_u = -uy, ux
        hw = 0.5 * width
        c = 0.25
        min_self_sep = width + max(0.16, self.base_clearance) + 0.02
        flat_top = max(0.28, min_self_sep)
        end_margin = max(0.14, 0.85 * width)
        span = 4.0 * c + flat_top
        avail = L - 2.0 * end_margin
        if span > avail + 1e-6:
            return None
        base_gain = 4.0 * (math.sqrt(2.0) - 1.0) * c
        leg_ideal = max(0.25, 0.5 * (diff - base_gain))
        leg_cap = min(leg_ideal, 6.0)
        leg_cands: list[float] = []
        for mult in (1.0, 0.85, 0.70, 0.55, 0.40, 0.25):
            lv = round(round(leg_cap * mult / 0.05) * 0.05, 4)
            if lv >= 0.25 and all(abs(lv - prev) > 0.04 for prev in leg_cands):
                leg_cands.append(lv)
        if not leg_cands:
            leg_cands = [0.25]

        best_err: float | None = None
        best_gain = 0.0
        best_pts: list[tuple[float, float]] | None = None
        for leg in leg_cands:
            seen_starts: list[float] = []
            for frac in (0.5, 0.35, 0.65):
                s0 = max(end_margin, min(L - end_margin - span, frac * L - 0.5 * span))
                if any(abs(s0 - ss) < 0.15 for ss in seen_starts):
                    continue
                seen_starts.append(s0)
                for sign in (1.0, -1.0):
                    pA = (_rf(x1 + ux * s0), _rf(y1 + uy * s0))
                    pB = (_rf(x1 + ux * (s0 + c) + sign * nx_u * c), _rf(y1 + uy * (s0 + c) + sign * ny_u * c))
                    pB2 = (_rf(pB[0] + sign * nx_u * leg), _rf(pB[1] + sign * ny_u * leg))
                    pC1 = (_rf(pB2[0] + ux * c + sign * nx_u * c), _rf(pB2[1] + uy * c + sign * ny_u * c))
                    pC2 = (_rf(pC1[0] + ux * flat_top), _rf(pC1[1] + uy * flat_top))
                    pD1 = (_rf(pC2[0] + ux * c - sign * nx_u * c), _rf(pC2[1] + uy * c - sign * ny_u * c))
                    pD2 = (_rf(pD1[0] - sign * nx_u * leg), _rf(pD1[1] - sign * ny_u * leg))
                    pE = (_rf(x1 + ux * (s0 + span)), _rf(y1 + uy * (s0 + span)))
                    pts_inner = [pA, pB, pB2, pC1, pC2, pD1, pD2, pE]
                    if self._check_meander_polyline_ok(short_net, layer, x1, y1, x2, y2, pts_inner, hw):
                        gain = 2.0 * leg + base_gain
                        err = abs(diff - gain)
                        if err <= 0.15:
                            return list(reversed(pts_inner)) if flipped else pts_inner
                        if best_err is None or err < best_err:
                            best_err = err
                            best_gain = gain
                            best_pts = pts_inner
                        break
        if best_pts is None or abs(diff - best_gain) > 0.15:
            best_pts = self._try_chamfered_trombone_train(
                short_net, layer, x1, y1, x2, y2, diff, width, best_pts, best_gain,
            )
        return list(reversed(best_pts)) if (flipped and best_pts is not None) else best_pts

    def _try_uniform_diff_meander(
        self, cand_routes, short_net, active_rejected, diff, eff_min_amp, p_net, n_net, mode, diff_main, diff_raw,
        max_skew_mm, added,
    ):
        for r in cand_routes:
            layer = r["layer"]
            pts = r["points_mm"]
            if len(pts) < 2:
                continue
            width = float(r["width_mm"])
            cand_idxs = sorted(
                range(len(pts) - 1),
                key=lambda k: -math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]),
            )
            for i in cand_idxs:
                x1, y1 = float(pts[i][0]), float(pts[i][1])
                x2, y2 = float(pts[i + 1][0]), float(pts[i + 1][1])
                seg_key = (short_net, layer, round(x1 * 100), round(y1 * 100), round(x2 * 100), round(y2 * 100))
                if seg_key in active_rejected:
                    continue
                meander_pts = self._try_uniform_meander_on_segment(
                    short_net, layer, x1, y1, x2, y2, diff, width, min_amp_mm=eff_min_amp
                )
                if not meander_pts:
                    continue

                snap_m = self._snapshot_router_state()
                pts_before = list(pts)
                new_chain = [(x1, y1), *meander_pts, (x2, y2)]
                self._replace_new_segment(short_net, layer, (x1, y1), (x2, y2), new_chain, width)
                r["points_mm"] = pts[: i + 1] + [list(pt) for pt in meander_pts] + pts[i + 1 :]

                rp2_s, _, lp2 = self.net_elec_length(p_net)
                rn2_s, _, ln2 = self.net_elec_length(n_net)
                diff_main_new = abs(lp2 - ln2)
                diff_raw_new = abs((rp2_s + self._net_via_z_sum(p_net)) - (rn2_s + self._net_via_z_sum(n_net)))
                if mode == "main":
                    improved = (diff_main_new < diff_main - 0.02) and (
                        diff_raw_new <= max(diff_raw + 0.25, max_skew_mm * 0.90)
                    )
                else:
                    improved = (diff_raw_new < diff_raw - 0.02) and (diff_main_new <= max(max_skew_mm * 0.90, diff_main + 0.05))
                if not improved:
                    self._restore_router_state(snap_m)
                    r["points_mm"] = pts_before
                    active_rejected.add(seg_key)
                    continue
                added = True
                break
            if added:
                break
        return added

    def equalize_diff_pair(self, p_net: str, n_net: str, max_skew_mm: float = 0.5) -> dict[str, Any]:
        """Insert collision-checked uniform 45-deg trombone meander trains (amp >= 0.40 mm for >= 0.35 mm limits)."""
        target_diff = min(0.35, max_skew_mm * 0.70)
        eff_min_amp = min(_MIN_MEANDER_AMP_MM, max(0.08, max_skew_mm * 0.60)) if max_skew_mm < 0.35 else _MIN_MEANDER_AMP_MM
        rejected_main: set[tuple[str, str, int, int, int, int]] = set()
        rejected_raw: set[tuple[str, str, int, int, int, int]] = set()
        for _ in range(20):
            rp_seg, _, lp = self.net_elec_length(p_net)
            rn_seg, _, ln = self.net_elec_length(n_net)
            rp_tot = rp_seg + self._net_via_z_sum(p_net)
            rn_tot = rn_seg + self._net_via_z_sum(n_net)
            diff_main = abs(lp - ln)
            diff_raw = abs(rp_tot - rn_tot)
            # Match main electrical path first; if main path is already matched, also tame KiCad total-copper skew
            if diff_main > target_diff:
                mode = "main"
                short_net = p_net if lp < ln else n_net
                diff = diff_main
                active_rejected = rejected_main
            elif diff_raw > max_skew_mm * 0.85:
                mode = "raw"
                short_net = p_net if rp_tot < rn_tot else n_net
                diff = diff_raw
                active_rejected = rejected_raw
            else:
                break
            added = False
            cand_routes = [r for r in self.routes_out if r["net"] == short_net and r["layer"] in ("F.Cu", "B.Cu")]

            def _try_trombone_pass() -> bool:
                seg_refs: list[tuple[float, dict[str, Any], int]] = []
                for r in cand_routes:
                    pts = r["points_mm"]
                    for i in range(len(pts) - 1):
                        seg_refs.append((math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]), r, i))
                seg_refs.sort(key=lambda item: -item[0])
                for _, r, i in seg_refs:
                    layer = r["layer"]
                    pts = r["points_mm"]
                    width = float(r["width_mm"])
                    x1, y1 = float(pts[i][0]), float(pts[i][1])
                    x2, y2 = float(pts[i + 1][0]), float(pts[i + 1][1])
                    seg_key = (short_net, layer, round(x1 * 100), round(y1 * 100), round(x2 * 100), round(y2 * 100))
                    if seg_key in active_rejected:
                        continue
                    tromb_pts = self._try_chamfered_trombone_on_segment(
                        short_net, layer, x1, y1, x2, y2, diff, width
                    )
                    if not tromb_pts:
                        continue
                    snap_m = self._snapshot_router_state()
                    pts_before = list(pts)
                    new_chain = [(x1, y1), *tromb_pts, (x2, y2)]
                    self._replace_new_segment(short_net, layer, (x1, y1), (x2, y2), new_chain, width)
                    r["points_mm"] = pts[: i + 1] + [list(pt) for pt in tromb_pts] + pts[i + 1 :]
                    rp2_s, _, lp2 = self.net_elec_length(p_net)
                    rn2_s, _, ln2 = self.net_elec_length(n_net)
                    diff_main_new = abs(lp2 - ln2)
                    diff_raw_new = abs((rp2_s + self._net_via_z_sum(p_net)) - (rn2_s + self._net_via_z_sum(n_net)))
                    if mode == "main":
                        improved = (diff_main_new < diff_main - 0.02) and (
                            diff_raw_new <= max(diff_raw + 0.25, max_skew_mm * 0.90)
                        )
                    else:
                        improved = (diff_raw_new < diff_raw - 0.02) and (diff_main_new <= max(max_skew_mm * 0.90, diff_main + 0.05))
                    if not improved:
                        self._restore_router_state(snap_m)
                        r["points_mm"] = pts_before
                        active_rejected.add(seg_key)
                        continue
                    return True
                return False

            if diff > 2.5:
                added = _try_trombone_pass()

            if not added:
                added = self._try_uniform_diff_meander(
                    cand_routes, short_net, active_rejected, diff, eff_min_amp, p_net, n_net, mode, diff_main,
                    diff_raw, max_skew_mm, added,
                )
            if (not added) and diff > max(target_diff, 0.55) and diff <= 2.5:
                added = _try_trombone_pass()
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

    def _seed_measured_island_connections(self, net, nodes, uf):
        """Reuse pad connectivity measured from the filled board during plane recovery."""
        measured = getattr(self, "measured_plane_islands", {}).get(net)
        if not measured:
            return
        by_label = defaultdict(list)
        for idx, node in enumerate(nodes):
            by_label[f"{node.get('ref')}.{node.get('num')}"].append(idx)
        for labels in measured:
            indices = [idx for label in labels for idx in by_label.get(label, ())]
            if indices:
                for idx in indices[1:]:
                    uf.union(indices[0], idx)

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

        self._seed_measured_island_connections(net, nodes, uf)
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

    def _augment_mst_islands(self, net, uniq, islands):
        existing_net_vias = [(vx, vy, vrad) for vn, vx, vy, vrad in self.vias if vn == net]
        esc_anchors = list(self.bga_escape_anchors.get(net) or ())
        if existing_net_vias or esc_anchors:
            upgraded_vip = False
            if existing_net_vias:
                for ui, q in enumerate(uniq):
                    if q.get("ptype") == "smd" and any(
                        math.hypot(vx - q["x"], vy - q["y"]) <= 0.08 for vx, vy, _ in existing_net_vias
                    ):
                        uniq[ui] = {
                            **q,
                            "ptype": "thru_hole",
                            "layers": list(self.layers),
                            "_bga_fanned": bool(q.get("_bga_fanned")) or (id(q) in self.bga_fanned_pad_ids),
                        }
                        upgraded_vip = True
            via_nodes: list[dict[str, Any]] = []
            for idx_v, (vx, vy, vrad) in enumerate(existing_net_vias):
                if any(math.hypot(vx - q["x"], vy - q["y"]) < 0.05 for q in uniq):
                    continue
                if any(math.hypot(vx - q["x"], vy - q["y"]) < 0.05 for q in via_nodes):
                    continue
                via_nodes.append(
                    {
                        "ref": f"VIA_{idx_v}",
                        "pnum": "1",
                        "ptype": "thru_hole",
                        "layers": list(self.layers),
                        "net": net,
                        "x_mm": vx,
                        "y_mm": vy,
                        "x": vx,
                        "y": vy,
                        "hw": vrad,
                        "hh": vrad,
                    }
                )
            for idx_e, (ely, ex, ey) in enumerate(esc_anchors):
                if any(math.hypot(ex - q["x"], ey - q["y"]) < 0.05 for q in uniq):
                    continue
                via_nodes.append(
                    {
                        "ref": f"BGA_ESC_{idx_e}",
                        "pnum": "1",
                        "ptype": "virtual",
                        "is_bga_escape": True,
                        "layers": [ely],
                        "net": net,
                        "x_mm": ex,
                        "y_mm": ey,
                        "x": ex,
                        "y": ey,
                        "hw": 0.08,
                        "hh": 0.08,
                    }
                )
            if via_nodes or upgraded_vip:
                real_ids = {id(n) for n in uniq}
                aug_islands = [
                    isl for isl in self._net_connected_islands(net, uniq + via_nodes)
                    if any(id(n) in real_ids for n in isl)
                ]
                if len(aug_islands) <= 1:
                    return aug_islands
                islands = aug_islands
        return islands

    def _mst_connection_strategy(
        self, width, fallback_vias, allow_vias, layers, use_strict, net, prefer_layer, gnd_stitch, role,
        companion_field,
    ):
        def _try_pair(c_node: dict[str, Any], r_node: dict[str, Any], exp_cap: int | None = None) -> bool:
            c_esc = self.pad_escape(c_node, dist_out=0.50) if c_node["ptype"] == "smd" else (c_node["x"], c_node["y"])
            r_esc = self.pad_escape(r_node, dist_out=0.50) if r_node["ptype"] == "smd" else (r_node["x"], r_node["y"])
            c_dim = min(float(c_node.get("size_w_mm", width)), float(c_node.get("size_h_mm", width))) if c_node["ptype"] == "smd" else None
            r_dim = min(float(r_node.get("size_w_mm", width)), float(r_node.get("size_h_mm", width))) if r_node["ptype"] == "smd" else None
            will_fallback_vias = (
                fallback_vias
                and self.allow_vias
                and len(self.signal_layers) > 1
                and ((not allow_vias) or (set(layers) != set(self.signal_layers)))
            )
            strict_cap = 45000 if net in self._lg_all_nets else 15000
            cap1 = (min(exp_cap, strict_cap) if exp_cap is not None else strict_cap) if (use_strict or will_fallback_vias) else exp_cap
            cap2 = (min(exp_cap, 18000) if exp_cap is not None else 18000) if will_fallback_vias else exp_cap
            shared_lys = [ly for ly in layers if ly in c_node["layers"] and ly in r_node["layers"]]
            eff_pref = (
                shared_lys[0]
                if (len(shared_lys) == 1 and (c_node.get("is_bga_escape") or r_node.get("is_bga_escape")))
                else prefer_layer
            )
            ok_p = self.astar_route(
                net,
                (c_node["x"], c_node["y"]),
                (r_node["x"], r_node["y"]),
                width,
                layers,
                allow_vias=allow_vias,
                prefer_layer=eff_pref,
                gnd_stitch_on_via=gnd_stitch,
                start_esc=c_esc,
                goal_esc=r_esc,
                start_layers=c_node["layers"],
                goal_layers=r_node["layers"],
                max_expansions=cap1,
                strict_angles=use_strict,
                role=role,
                start_pad_dim=c_dim,
                goal_pad_dim=r_dim,
                start_pad=c_node,
                goal_pad=r_node,
                companion_field=companion_field,
            )
            if use_strict and not ok_p:
                ok_p = self.astar_route(
                    net,
                    (c_node["x"], c_node["y"]),
                    (r_node["x"], r_node["y"]),
                    width,
                    layers,
                    allow_vias=allow_vias,
                    prefer_layer=eff_pref,
                    gnd_stitch_on_via=gnd_stitch,
                    start_esc=c_esc,
                    goal_esc=r_esc,
                    start_layers=c_node["layers"],
                    goal_layers=r_node["layers"],
                    max_expansions=cap2,
                    strict_angles=False,
                    role=role,
                    start_pad_dim=c_dim,
                    goal_pad_dim=r_dim,
                    start_pad=c_node,
                    goal_pad=r_node,
                    companion_field=companion_field,
                )
            if not ok_p and will_fallback_vias:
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
                    companion_field=companion_field,
                )
            return ok_p
        return _try_pair

    def _route_mst_chain(self, islands, _try_pair, net, ok_all, _pad_degree, _bga_node_bias):
        # Compute shortest open Hamiltonian path (fly-by chain) across islands to prevent T-stubs
        centroids = [
            (sum(p["x"] for p in isl) / len(isl), sum(p["y"] for p in isl) / len(isl))
            for isl in islands
        ]
        k_isl = len(islands)
        dist_mat = [
            [math.hypot(centroids[i][0] - centroids[j][0], centroids[i][1] - centroids[j][1]) for j in range(k_isl)]
            for i in range(k_isl)
        ]
        best_order: list[int] | None = None
        best_plen = 1e18
        used_mask = [False] * k_isl
        cur_ord: list[int] = []

        def _dfs_ham(prev_i: int, depth: int, acc_len: float) -> None:
            nonlocal best_plen, best_order
            if acc_len >= best_plen:
                return
            if depth == k_isl:
                best_plen = acc_len
                best_order = list(cur_ord)
                return
            for nxt_i in range(k_isl):
                if not used_mask[nxt_i]:
                    used_mask[nxt_i] = True
                    cur_ord.append(nxt_i)
                    _dfs_ham(nxt_i, depth + 1, acc_len + dist_mat[prev_i][nxt_i])
                    cur_ord.pop()
                    used_mask[nxt_i] = False

        for st_i in range(k_isl):
            used_mask[st_i] = True
            cur_ord.append(st_i)
            _dfs_ham(st_i, 1, 0.0)
            cur_ord.pop()
            used_mask[st_i] = False

        if best_order is not None:
            ordered_islands = [islands[i] for i in best_order]
            connected = list(ordered_islands[0])
            for step_idx in range(1, len(ordered_islands)):
                prev_isl = ordered_islands[step_idx - 1]
                curr_isl = ordered_islands[step_idx]
                primary_pairs = sorted(
                    (
                        (
                            math.hypot(ca["x"] - ra["x"], ca["y"] - ra["y"])
                            + (3.0 if _pad_degree(ca) >= 2 else 0.0)
                            + (3.0 if _pad_degree(ra) >= 2 else 0.0)
                            + _bga_node_bias(ca, prev_isl)
                            + _bga_node_bias(ra, curr_isl),
                            ca,
                            ra,
                        )
                        for ca in prev_isl
                        for ra in curr_isl
                    ),
                    key=lambda item: item[0],
                )
                ok = False
                for idx_p, (_, ca, ra) in enumerate(primary_pairs[:3]):
                    if _try_pair(ca, ra, exp_cap=(None if idx_p == 0 else 4500)):
                        ok = True
                        break
                if not ok:
                    prev_ids = {id(n) for n in prev_isl}
                    fb_pairs = sorted(
                        (
                            (math.hypot(ca["x"] - ra["x"], ca["y"] - ra["y"]), ca, ra)
                            for ca in connected
                            if id(ca) not in prev_ids
                            for ra in curr_isl
                        ),
                        key=lambda item: item[0],
                    )
                    for _, ca, ra in fb_pairs[:2]:
                        if _try_pair(ca, ra, exp_cap=5000):
                            ok = True
                            break
                if not ok:
                    ok_all = False
                    c0, r0 = primary_pairs[0][1], primary_pairs[0][2]
                    self.failed_connections.append(
                        {
                            "net": net,
                            "from": f"{c0.get('ref', '')}.{c0.get('pnum', '')}",
                            "to": f"{r0.get('ref', '')}.{r0.get('pnum', '')}",
                            "from_xy": [round(float(c0["x"]), 4), round(float(c0["y"]), 4)],
                            "to_xy": [round(float(r0["x"]), 4), round(float(r0["y"]), 4)],
                        }
                    )
                connected.extend(curr_isl)
            return ok_all

    def _route_mst_branches(
        self, rem_islands, connected, _try_pair, net, ok_all, is_diff_net, _pad_degree, _bga_node_bias,
    ):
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
                (
                    (
                        math.hypot(ca["x"] - ra["x"], ca["y"] - ra["y"])
                        + (3.0 if (is_diff_net and _pad_degree(ca) >= 2) else 0.0)
                        + (3.0 if (is_diff_net and _pad_degree(ra) >= 2) else 0.0)
                        + _bga_node_bias(ca, connected)
                        + _bga_node_bias(ra, rem_islands[isl_idx]),
                        ca,
                        ra,
                    )
                    for ca in connected
                    for ra in rem_islands[isl_idx]
                ),
                key=lambda item: item[0],
            )
            ok = False
            for idx_p, (_, ca, ra) in enumerate(cand_pairs[:3]):
                if _try_pair(ca, ra, exp_cap=(None if idx_p == 0 else (15000 if idx_p == 1 else 6000))):
                    ok = True
                    break
            if not ok:
                ok_all = False
                c0, r0 = cand_pairs[0][1], cand_pairs[0][2]
                self.failed_connections.append(
                    {
                        "net": net,
                        "from": f"{c0.get('ref', '')}.{c0.get('pnum', '')}",
                        "to": f"{r0.get('ref', '')}.{r0.get('pnum', '')}",
                        "from_xy": [round(float(c0["x"]), 4), round(float(c0["y"]), 4)],
                        "to_xy": [round(float(r0["x"]), 4), round(float(r0["y"]), 4)],
                    }
                )
            connected.extend(rem_islands.pop(isl_idx))
        return ok_all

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
        companion_field: dict[str, Any] | None = None,
    ) -> bool:
        t_net0 = time.monotonic()
        try:
            return self._route_net_mst_impl(
                net, width, layers, allow_vias=allow_vias, prefer_layer=prefer_layer,
                gnd_stitch=gnd_stitch, fallback_vias=fallback_vias, role=role, companion_field=companion_field,
            )
        finally:
            self.net_elapsed_s[net] += time.monotonic() - t_net0

    def _route_net_mst_impl(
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
        companion_field: dict[str, Any] | None = None,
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

        islands = self._augment_mst_islands(net, uniq, islands)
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
            or (net in self._lg_all_nets)
        )

        _try_pair = self._mst_connection_strategy(
            width, fallback_vias, allow_vias, layers, use_strict, net, prefer_layer, gnd_stitch, role,
            companion_field,
        )

        def _pad_degree(node: dict[str, Any]) -> int:
            deg = 0
            kx, ky = round(node["x"] * 100), round(node["y"] * 100)
            for ly in node.get("layers") or ():
                deg += len(self.node_vecs.get((net, ly, kx, ky), ()))
            return deg

        def _bga_node_bias(node: dict[str, Any], island: list[dict[str, Any]]) -> float:
            if not any(n.get("is_bga_escape") for n in island):
                return 0.0
            if node.get("is_bga_escape"):
                return -30.0 if _pad_degree(node) <= 1 else 5.0
            if bool(node.get("_bga_fanned")) or (id(node) in self.bga_fanned_pad_ids):
                return 30.0
            if str(node.get("ref") or "").startswith("VIA_") and any(
                (bool(m.get("_bga_fanned")) or (id(m) in self.bga_fanned_pad_ids))
                and math.hypot(node["x"] - m["x"], node["y"] - m["y"]) <= 0.85
                for m in island
            ):
                return 30.0
            return 0.0

        is_diff_net = net in self.diff_net_to_pair
        if is_diff_net and 3 <= len(islands) <= 8:
            chain_result = self._route_mst_chain(islands, _try_pair, net, ok_all, _pad_degree, _bga_node_bias)
            if chain_result is not None:
                if chain_result:
                    self.completed_nets.add(net)
                return chain_result

        done = self._route_mst_branches(
            rem_islands, connected, _try_pair, net, ok_all, is_diff_net, _pad_degree, _bga_node_bias,
        )
        if done:
            self.completed_nets.add(net)
        return done

    def _residual_island_probe(self, net, uniq):
        def _aug_islands() -> list[list[dict[str, Any]]]:
            existing_vias = [(vx, vy, vrad) for vn, vx, vy, vrad in self.vias if vn == net]
            esc_anchors = list(self.bga_escape_anchors.get(net) or ())
            if not existing_vias and not esc_anchors:
                return self._net_connected_islands(net, uniq)
            eff_uniq = [
                {
                    **q,
                    "ptype": "thru_hole",
                    "layers": list(self.layers),
                    "_bga_fanned": bool(q.get("_bga_fanned")) or (id(q) in self.bga_fanned_pad_ids),
                }
                if q.get("ptype") == "smd" and any(
                    math.hypot(vx - q["x"], vy - q["y"]) <= 0.08 for vx, vy, _ in existing_vias
                )
                else q
                for q in uniq
            ]
            via_nodes: list[dict[str, Any]] = [
                {
                    "ref": f"VIA_{idx_v}", "pnum": "1", "ptype": "thru_hole",
                    "layers": list(self.layers), "net": net,
                    "x_mm": vx, "y_mm": vy, "x": vx, "y": vy, "hw": vrad, "hh": vrad,
                }
                for idx_v, (vx, vy, vrad) in enumerate(existing_vias)
                if not any(math.hypot(vx - q["x"], vy - q["y"]) < 0.05 for q in eff_uniq)
            ]
            for idx_e, (ely, ex, ey) in enumerate(esc_anchors):
                if any(math.hypot(ex - q["x"], ey - q["y"]) < 0.05 for q in eff_uniq):
                    continue
                via_nodes.append(
                    {
                        "ref": f"BGA_ESC_{idx_e}", "pnum": "1", "ptype": "virtual",
                        "is_bga_escape": True, "layers": [ely], "net": net,
                        "x_mm": ex, "y_mm": ey, "x": ex, "y": ey, "hw": 0.08, "hh": 0.08,
                    }
                )
            real_ids = {id(n) for n in eff_uniq}
            return [
                isl for isl in self._net_connected_islands(net, eff_uniq + via_nodes)
                if any(id(n) in real_ids for n in isl)
            ]
        return _aug_islands

    def _retry_without_blocking_stitches(
        self, ok, net, width, avail_layers, gnd_stitch, role, _aug_islands, eff_alt, endpoint_pads, uniq,
    ):
        if not ok:
            blocking_stitch = [
                (float(v["at"][0]), float(v["at"][1]))
                for v in self.new_vias
                if (not v.get("locked"))
                and v.get("role") == "stitch"
                and any(math.hypot(float(v["at"][0]) - p["x"], float(v["at"][1]) - p["y"]) <= 2.5 for p in uniq)
            ]
            if blocking_stitch:
                def _is_blk_pt(px: float, py: float) -> bool:
                    return any(math.hypot(px - bx, py - by) <= 1e-3 for bx, by in blocking_stitch)

                self.new_vias = [
                    v for v in self.new_vias
                    if not (
                        (not v.get("locked"))
                        and v.get("role") == "stitch"
                        and _is_blk_pt(float(v["at"][0]), float(v["at"][1]))
                    )
                ]
                self.stitch_vias = [
                    sv for sv in self.stitch_vias if not _is_blk_pt(float(sv[0]), float(sv[1]))
                ]
                kept_vias_sb: list[tuple[str, float, float, float]] = []
                for ventry in self.vias:
                    if (
                        id(ventry) not in self._preloaded_via_ids
                        and is_gnd_name(ventry[0])
                        and _is_blk_pt(ventry[1], ventry[2])
                    ):
                        self._remove_via_from_grid(ventry)
                        self.via_layers_by_id.pop(id(ventry), None)
                        continue
                    kept_vias_sb.append(ventry)
                self.vias = kept_vias_sb
                self.failed_connections = [
                    fc for fc in self.failed_connections if str(fc.get("net") or "") != net
                ]
                ok = self.route_net_mst(
                    net, width, avail_layers, allow_vias=True, prefer_layer=avail_layers[0],
                    gnd_stitch=gnd_stitch, fallback_vias=True, role=role,
                ) and len(_aug_islands()) <= 1
                if not ok:
                    self._escape_smd_pads_to_layer(
                        net, width, eff_alt, pads=endpoint_pads, gnd_stitch=gnd_stitch, role=role,
                    )
                    self.failed_connections = [
                        fc for fc in self.failed_connections if str(fc.get("net") or "") != net
                    ]
                    route_layers_sb = [eff_alt] + [ly for ly in avail_layers if ly != eff_alt]
                    ok = self.route_net_mst(
                        net, width, route_layers_sb, allow_vias=True, prefer_layer=eff_alt,
                        gnd_stitch=gnd_stitch, fallback_vias=True, role=role,
                    ) and len(_aug_islands()) <= 1
        return ok

    def try_in2_short_route(
        self,
        net: str,
        width: float,
        sig_layers: list[str],
        default_layer: str,
        *,
        max_in2_mm: float = 8.0,
    ) -> bool:
        """Attempt <= max_in2_mm non-HS escape routing on 4L non-GND In2.Cu power plane."""
        if not self.allow_in2_short_routing or not self.allow_vias:
            return False
        if len(self.board_copper_layers) != 4 or "In2.Cu" not in self.plane_layers:
            return False
        if any(
            is_gnd_name(str(pr.get("net") or ""))
            for pr_list in self.pours_by_net.values()
            for pr in pr_list
            if pr.get("layer") == "In2.Cu"
        ):
            return False
        classes = {c.upper() for c in self.rules.net_classes(net)}
        if (
            is_gnd_name(net)
            or net in self.hs_nets
            or net in self.diff_net_to_pair
            or bool(classes & {"POWER", "RF_50", "HS_CLK"})
        ):
            return False
        in2_layers = [*sig_layers, "In2.Cu"] if "In2.Cu" not in sig_layers else list(sig_layers)
        snap = self._snapshot_router_state()
        self._rip_up_net(net)
        self.failed_connections = [fc for fc in self.failed_connections if fc.get("net") != net]
        self.route_net_mst(
            net,
            width=width,
            layers=in2_layers,
            allow_vias=True,
            prefer_layer=default_layer,
            gnd_stitch=False,
            fallback_vias=True,
            role="signal",
        )
        still_failed = any(fc.get("net") == net for fc in self.failed_connections)
        in2_len = sum(
            math.hypot(float(s["end"][0]) - float(s["start"][0]), float(s["end"][1]) - float(s["start"][1]))
            for s in self.new_segments
            if s.get("net") == net and s.get("layer") == "In2.Cu"
        )
        if (not still_failed) and 0.0 < in2_len <= max_in2_mm + 1e-6:
            self.in2_short_routed_nets.append(net)
            return True
        self._restore_router_state(snap)
        return False

    def route_residual_2via_escape(
        self,
        net: str,
        width: float,
        alt_layer: str = "B.Cu",
        *,
        gnd_stitch: bool = True,
        role: str = "signal",
    ) -> bool:
        """Attempt 2-via alternate-layer escape + reroute for a stubborn residual single-ended net."""
        if not self.allow_vias or len(self.signal_layers) < 2:
            return False
        eff_alt = alt_layer if alt_layer in self.signal_layers else self.signal_layers[-1]
        nodes = list(self.net_pads.get(net) or ())
        uniq: list[dict[str, Any]] = []
        for p in nodes:
            if not any(math.hypot(p["x"] - q["x"], p["y"] - q["y"]) < 0.05 for q in uniq):
                uniq.append(p)
        if len(uniq) < 2:
            return True

        _aug_islands = self._residual_island_probe(net, uniq)

        islands = _aug_islands()
        if len(islands) <= 1:
            return True

        snap = self._snapshot_router_state()
        endpoint_pads: list[dict[str, Any]] = []
        base_isl = islands[0]
        for isl in islands[1:]:
            best_c, best_r, best_d = None, None, 1e18
            for ca in base_isl:
                for ra in isl:
                    d = math.hypot(ca["x"] - ra["x"], ca["y"] - ra["y"])
                    if d < best_d:
                        best_d = d
                        best_c, best_r = ca, ra
            for ep in (best_c, best_r):
                if ep is not None and ep.get("ptype") == "smd" and ep not in endpoint_pads:
                    endpoint_pads.append(ep)

        avail_layers = list(self.signal_layers)
        if not self.skip_plane_trunks:
            ded_planes: list[str] = []
            for pr in self.pours_by_net.get(net) or ():
                ply = str(pr.get("layer") or "")
                if ply in self.plane_layers and ply not in ded_planes:
                    ded_planes.append(ply)
            if ded_planes:
                avail_layers = ded_planes + [ly for ly in self.signal_layers if ly not in ded_planes]
        prev_exp = self.max_expansions_override
        prev_hparams = self.hparams
        prev_hist = self.history_cost
        self.history_cost = {}
        self.hparams = replace(prev_hparams, heuristic_weight=1.18)
        self.max_expansions_override = max(prev_exp or 0, 80000 if self.has_ultra_fine_pitch else 50000)
        try:
            self.failed_connections = [fc for fc in self.failed_connections if str(fc.get("net") or "") != net]
            ok_clean = self.route_net_mst(
                net, width, avail_layers, allow_vias=True, prefer_layer=avail_layers[0],
                gnd_stitch=gnd_stitch, fallback_vias=True, role=role,
            )
            if ok_clean and len(_aug_islands()) <= 1:
                self.flush_pending_stitch_vias()
                self.failed_connections = [fc for fc in self.failed_connections if str(fc.get("net") or "") != net]
                return True
            self._restore_router_state(snap)
            self.hparams = replace(prev_hparams, heuristic_weight=1.08, corridor_penalty=0.0)
            self.max_expansions_override = max(prev_exp or 0, 120000 if self.has_ultra_fine_pitch else 50000)

            ok = False
            try_layers = [eff_alt] + [ly for ly in avail_layers if ly != eff_alt]
            for alt_try in try_layers:
                self._escape_smd_pads_to_layer(net, width, alt_try, pads=endpoint_pads, gnd_stitch=gnd_stitch, role=role)
                # Purge stale failed entries for this net before retrying via alt layer
                self.failed_connections = [fc for fc in self.failed_connections if str(fc.get("net") or "") != net]
                route_layers = [alt_try] + [ly for ly in avail_layers if ly != alt_try]
                ok = self.route_net_mst(
                    net, width, route_layers, allow_vias=True, prefer_layer=alt_try,
                    gnd_stitch=gnd_stitch, fallback_vias=True, role=role,
                )
                if ok and len(_aug_islands()) <= 1:
                    break
                self._restore_router_state(snap)
                ok = False
            ok = self._retry_without_blocking_stitches(
                ok, net, width, avail_layers, gnd_stitch, role, _aug_islands, eff_alt, endpoint_pads, uniq,
            )
        finally:
            self.max_expansions_override = prev_exp
            self.hparams = prev_hparams
            self.history_cost = prev_hist

        if not ok or len(_aug_islands()) > 1:
            self._restore_router_state(snap)
            return False

        self.flush_pending_stitch_vias()
        self.failed_connections = [fc for fc in self.failed_connections if str(fc.get("net") or "") != net]
        return True

    def _apply_corner_chamfer(
        self, old1, layer, old2, p1, s1, start1, p2, s2, start2, net, seg_tuple_by_idx, i1, i2, hw_c, w_chamfer,
    ):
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

                self._apply_corner_chamfer(
                    old1, layer, old2, p1, s1, start1, p2, s2, start2, net, seg_tuple_by_idx, i1, i2, hw_c,
                    w_chamfer,
                )
                chamfered += 1
                break
        return chamfered

    def _cluster_collinear_segments(self, idxs):
        segs_data: list[tuple[int, float, float, float, float, float, float, float]] = []
        for idx in idxs:
            s = self.new_segments[idx]
            x1, y1 = float(s["start"][0]), float(s["start"][1])
            x2, y2 = float(s["end"][0]), float(s["end"][1])
            L = math.hypot(x2 - x1, y2 - y1)
            if L <= 1e-5:
                continue
            ux, uy = (x2 - x1) / L, (y2 - y1) / L
            if ux < -1e-4 or (abs(ux) <= 1e-4 and uy < 0.0):
                ux, uy = -ux, -uy
            segs_data.append((idx, x1, y1, x2, y2, ux, uy, L))

        clusters: list[list[tuple[int, float, float, float, float, float, float, float]]] = []
        for item in segs_data:
            _, x1, y1, _, _, ux, uy, _ = item
            placed = False
            for cl in clusters:
                _, ax, ay, _, _, aux, auy, _ = cl[0]
                if abs(ux * auy - uy * aux) < 1e-4:
                    perp = abs((x1 - ax) * (-auy) + (y1 - ay) * aux)
                    if perp < 2e-3:
                        cl.append(item)
                        placed = True
                        break
            if not placed:
                clusters.append([item])
        return clusters

    def _dedup_collinear_new_segments(self) -> int:
        """Merge overlapping collinear same-net segments in `self.new_segments`, splitting at T-junctions."""
        groups: dict[tuple[str, str], list[int]] = defaultdict(list)
        for idx, s in enumerate(self.new_segments):
            net = str(s.get("net") or "")
            layer = str(s.get("layer") or "")
            if net and layer:
                groups[(net, layer)].append(idx)

        drop_indices: set[int] = set()
        replacements: list[dict[str, Any]] = []
        merged_count = 0

        for (net, layer), idxs in groups.items():
            if len(idxs) < 2:
                continue
            clusters = self._cluster_collinear_segments(idxs)

            for c_i, cl in enumerate(clusters):
                if len(cl) < 2:
                    continue
                _, ax, ay, _, _, ux, uy, _ = cl[0]
                intervals: list[tuple[float, float]] = []
                for _, x1, y1, x2, y2, _, _, _ in cl:
                    t1 = (x1 - ax) * ux + (y1 - ay) * uy
                    t2 = (x2 - ax) * ux + (y2 - ay) * uy
                    intervals.append((min(t1, t2), max(t1, t2)))
                has_overlap = False
                iv_sorted = sorted(intervals)
                for (a0, a1), (b0, b1) in zip(iv_sorted, iv_sorted[1:]):
                    if b0 < a1 - 1e-3:
                        has_overlap = True
                        break
                if not has_overlap:
                    continue

                # Merge overlapping intervals into minimal union
                merged_ivs: list[list[float]] = []
                for t0, t1 in iv_sorted:
                    if merged_ivs and t0 <= merged_ivs[-1][1] + 1e-3:
                        merged_ivs[-1][1] = max(merged_ivs[-1][1], t1)
                    else:
                        merged_ivs.append([t0, t1])

                # Collect T-junction / via / pad split points lying on this line
                cand_pts: list[tuple[float, float]] = []
                for o_i, ocl in enumerate(clusters):
                    if o_i == c_i:
                        continue
                    for _, ox1, oy1, ox2, oy2, _, _, _ in ocl:
                        cand_pts.append((ox1, oy1))
                        cand_pts.append((ox2, oy2))
                for vn, vx, vy, _ in self.vias:
                    if vn == net:
                        cand_pts.append((vx, vy))
                for p in self.net_pads.get(net) or ():
                    if layer in p.get("layers", ()):
                        cand_pts.append((float(p["x"]), float(p["y"])))

                split_ts: list[float] = []
                for px, py in cand_pts:
                    perp = abs((px - ax) * (-uy) + (py - ay) * ux)
                    if perp < 2e-3:
                        split_ts.append((px - ax) * ux + (py - ay) * uy)
                split_ts.sort()

                cl_objs = [self.new_segments[it[0]] for it in cl]
                eff_w = max(float(o["width_mm"]) for o in cl_objs)
                eff_locked = any(bool(o.get("locked")) for o in cl_objs)
                eff_role = str(cl_objs[0].get("role") or "signal")
                for it in cl:
                    drop_indices.add(it[0])
                merged_count += len(cl)

                for lo, hi in merged_ivs:
                    pts_t = [lo]
                    for st in split_ts:
                        if lo + 1e-3 < st < hi - 1e-3 and st - pts_t[-1] > 1e-3:
                            pts_t.append(st)
                    pts_t.append(hi)
                    for ta, tb in zip(pts_t, pts_t[1:]):
                        if tb - ta <= 1e-4:
                            continue
                        replacements.append(
                            {
                                "net": net,
                                "layer": layer,
                                "start": (_rf(ax + ta * ux), _rf(ay + ta * uy)),
                                "end": (_rf(ax + tb * ux), _rf(ay + tb * uy)),
                                "width_mm": _rf(eff_w),
                                "locked": eff_locked,
                                "role": eff_role,
                            }
                        )

        if drop_indices:
            self.new_segments = [s for i, s in enumerate(self.new_segments) if i not in drop_indices] + replacements
        return merged_count

    def _pin_copper_terminals(self, net, edges, _vkey):
        pinned: set[tuple[str, int, int]] = set()
        vertical_adj: dict[tuple[str, int, int], list[tuple[str, int, int]]] = defaultdict(list)

        def _link_vertical(rx: int, ry: int, layers_list: list[str]) -> None:
            vlist = [(ly, rx, ry) for ly in layers_list]
            for va in vlist:
                for vb in vlist:
                    if va != vb and vb not in vertical_adj[va]:
                        vertical_adj[va].append(vb)

        pin_pads: list[dict[str, Any]] = [p for p in self.pads if p.get("net") == net]
        seen_pad_ids = {id(p) for p in pin_pads}
        for p in self.net_pads.get(net) or ():
            if id(p) in seen_pad_ids or p.get("ptype") == "virtual" or p.get("is_bga_escape"):
                continue
            pin_pads.append(p)
            seen_pad_ids.add(id(p))
        for p in pin_pads:
            px, py = float(p["x"]), float(p["y"])
            rx, ry = round(px * 1000), round(py * 1000)
            plys = [str(ly) for ly in (p.get("layers") or ())]
            for ly in plys:
                pinned.add((ly, rx, ry))
            if p.get("ptype") == "thru_hole" and len(plys) > 1:
                _link_vertical(rx, ry, plys)

        seen_eps: set[tuple[str, int, int]] = set()
        for u, v, ly, p1, p2, _L, _rem, _role, seg_w, _oi in edges:
            pad_tol = 0.5 * seg_w + 0.05
            for vkey, pt in ((u, p1), (v, p2)):
                if vkey in seen_eps or vkey in pinned:
                    continue
                seen_eps.add(vkey)
                for p in pin_pads:
                    if not _pad_matches_layer(ly, p):
                        continue
                    d_pad = _segment_to_pad_edge_dist(pt, pt, p)
                    if d_pad <= pad_tol:
                        pinned.add(vkey)
                        dx_in = abs(pt[0] - float(p["x"]))
                        dy_in = abs(pt[1] - float(p["y"]))
                        if d_pad <= 1e-4 and (
                            dx_in <= 0.65 * float(p["hw"]) + 1e-4 or dy_in <= 0.65 * float(p["hh"]) + 1e-4
                        ):
                            pcenter = (ly, round(float(p["x"]) * 1000), round(float(p["y"]) * 1000))
                            if vkey != pcenter:
                                if pcenter not in vertical_adj[vkey]:
                                    vertical_adj[vkey].append(pcenter)
                                if vkey not in vertical_adj[pcenter]:
                                    vertical_adj[pcenter].append(vkey)
                        break

        for vn, vx, vy, _ in self.vias:
            if vn == net:
                rx, ry = round(float(vx) * 1000), round(float(vy) * 1000)
                for ly in self.layers:
                    pinned.add((ly, rx, ry))
                _link_vertical(rx, ry, list(self.layers))

        for ly in self.layers:
            for seg in self.segs.get(ly, ()):
                if seg[0] != net:
                    continue
                sid = id(seg)
                if sid not in self._preloaded_seg_ids and sid not in self._unlocked_preloaded_seg_nodes:
                    continue
                _sn, sx1, sy1, sx2, sy2, _shw = seg
                u, v = _vkey(ly, sx1, sy1), _vkey(ly, sx2, sy2)
                pinned.add(u)
                pinned.add(v)
                L = math.hypot(sx2 - sx1, sy2 - sy1)
                edges.append((u, v, ly, (sx1, sy1), (sx2, sy2), L, False, "preloaded", _rf(2.0 * float(_shw)), None))
        return pinned, vertical_adj

    def _copper_connectivity_checks(self, active, edges, pinned, deque, vertical_adj):
        def _build_adj(act: set[int]) -> dict[tuple[str, int, int], list[tuple[int, tuple[str, int, int]]]]:
            adj: dict[tuple[str, int, int], list[tuple[int, tuple[str, int, int]]]] = defaultdict(list)
            for ei in act:
                u, v = edges[ei][0], edges[ei][1]
                adj[u].append((ei, v))
                adj[v].append((ei, u))
            return adj

        def _term_comps(act: set[int]) -> list[set[tuple[str, int, int]]]:
            adj = _build_adj(act)
            seen: set[tuple[str, int, int]] = set()
            comps: list[set[tuple[str, int, int]]] = []
            for root in pinned:
                if root in seen:
                    continue
                q = deque([root])
                seen.add(root)
                comp: set[tuple[str, int, int]] = set()
                while q:
                    cur = q.popleft()
                    if cur in pinned:
                        comp.add(cur)
                    for _ei, nb in adj.get(cur, ()):
                        if nb not in seen:
                            seen.add(nb)
                            q.append(nb)
                    for nb in vertical_adj.get(cur, ()):
                        if nb not in seen:
                            seen.add(nb)
                            q.append(nb)
                if len(comp) >= 2:
                    comps.append(comp)
            return comps

        init_comps = _term_comps(active)

        def _preserves_conn(act: set[int]) -> bool:
            if not init_comps:
                return True
            adj = _build_adj(act)
            for comp in init_comps:
                it = iter(comp)
                src = next(it)
                seen = {src}
                q = deque([src])
                rem_need = len(comp) - 1
                while q and rem_need > 0:
                    cur = q.popleft()
                    for _ei, nb in adj.get(cur, ()):
                        if nb not in seen:
                            seen.add(nb)
                            if nb in comp:
                                rem_need -= 1
                            q.append(nb)
                    for nb in vertical_adj.get(cur, ()):
                        if nb not in seen:
                            seen.add(nb)
                            if nb in comp:
                                rem_need -= 1
                            q.append(nb)
                if rem_need > 0:
                    return False
            return True

        def _prune_dead_ends(act: set[int]) -> None:
            changed = True
            while changed:
                changed = False
                adj = _build_adj(act)
                for v, inc in list(adj.items()):
                    if v in pinned:
                        continue
                    if len(inc) + len(vertical_adj.get(v, ())) == 1 and len(inc) == 1:
                        ei = inc[0][0]
                        if edges[ei][6] and ei in act:
                            act.remove(ei)
                            changed = True

        def _edge_dir_from(ei: int, v: tuple[str, int, int]) -> tuple[float, float]:
            u, w, _ly, p1, p2 = edges[ei][:5]
            return (p2[0] - p1[0], p2[1] - p1[1]) if v == u else (p1[0] - p2[0], p1[1] - p2[1])
        return _build_adj, _preserves_conn, _prune_dead_ends, _edge_dir_from

    def _prune_copper_cycles(
        self, net, failed_nets, _prune_dead_ends, active, _build_adj, edges, _edge_dir_from, _vec_angle_deg,
        _preserves_conn, heapq, vertical_adj,
    ):
        def _short_alt_path(act: set[int], skip_ei: int, src: tuple[str, int, int], dst: tuple[str, int, int], max_len: float = 12.0) -> bool:
            adj = _build_adj(act - {skip_ei})
            pq: list[tuple[float, tuple[str, int, int]]] = [(0.0, src)]
            best: dict[tuple[str, int, int], float] = {src: 0.0}
            while pq:
                d, cur = heapq.heappop(pq)
                if d > max_len or d > best.get(cur, 1e18):
                    continue
                if cur == dst:
                    return True
                for ei, nb in adj.get(cur, ()):
                    nd = d + edges[ei][5]
                    if nd <= max_len and nd < best.get(nb, 1e18):
                        best[nb] = nd
                        heapq.heappush(pq, (nd, nb))
                for nb in vertical_adj.get(cur, ()):
                    if d < best.get(nb, 1e18):
                        best[nb] = d
                        heapq.heappush(pq, (d, nb))
            return False

        is_failed_net = net in failed_nets
        if not is_failed_net:
            _prune_dead_ends(active)
        for _cut_iter in range(64):
            adj = _build_adj(active)
            cands: list[tuple[tuple[int, int, float], int]] = []
            for ei in active:
                u, v, ly, _p1, _p2, L, rem, role, _w, _oi = edges[ei]
                if not rem:
                    continue
                is_acute = False
                for ep in (u, v):
                    dv = _edge_dir_from(ei, ep)
                    for o_ei, _nb in adj.get(ep, ()):
                        if o_ei == ei or edges[o_ei][2] != ly:
                            continue
                        if _vec_angle_deg(dv, _edge_dir_from(o_ei, ep)) < 85.0:
                            is_acute = True
                            break
                    if is_acute:
                        break
                in_cycle = _short_alt_path(active, ei, u, v, 12.0)
                if (in_cycle if is_failed_net else (is_acute or in_cycle)) and _preserves_conn(active - {ei}):
                    prio = (0 if is_acute else 1, 0 if role != "fanout" else 1, -L)
                    cands.append((prio, ei))
            if not cands:
                break
            cands.sort(key=lambda it: it[0])
            active.remove(cands[0][1])
            if not is_failed_net:
                _prune_dead_ends(active)

    def _shortcut_acute_corners(
        self, _build_adj, active, pinned, vertical_adj, edges, _edge_dir_from, _vec_angle_deg, replacements, net,
    ):
        # Pass 3: Degree-2 acute (<85deg) corner & 1-hop hairpin chain octilinear shortcut
        adj = _build_adj(active)
        used_cut: set[int] = set()
        for b, inc in list(adj.items()):
            if b in pinned or len(inc) != 2 or vertical_adj.get(b):
                continue
            (i1, a), (i2, c) = inc
            if i1 in used_cut or i2 in used_cut or i1 not in active or i2 not in active:
                continue
            if not (edges[i1][6] and edges[i2][6]) or edges[i1][2] != edges[i2][2] or a == c:
                continue
            ly = edges[i1][2]
            v1 = _edge_dir_from(i1, b)
            v2 = _edge_dir_from(i2, b)
            if _vec_angle_deg(v1, v2) >= 85.0:
                continue

            def _step_deg2(v_node: tuple[str, int, int], ei_in: int) -> tuple[int, tuple[str, int, int]] | None:
                if v_node in pinned or vertical_adj.get(v_node):
                    return None
                inc_v = adj.get(v_node, ())
                if len(inc_v) != 2:
                    return None
                ei_n, v_n = inc_v[1] if inc_v[0][0] == ei_in else inc_v[0]
                if ei_n in used_cut or ei_n not in active or not edges[ei_n][6] or edges[ei_n][2] != ly:
                    return None
                return (ei_n, v_n)

            spans: list[tuple[tuple[str, int, int], tuple[str, int, int], list[int]]] = [(a, c, [i1, i2])]
            prev_a = _step_deg2(a, i1)
            next_c = _step_deg2(c, i2)
            if prev_a is not None:
                spans.append((prev_a[1], c, [prev_a[0], i1, i2]))
            if next_c is not None:
                spans.append((a, next_c[1], [i1, i2, next_c[0]]))
            if prev_a is not None and next_c is not None and prev_a[0] != next_c[0]:
                spans.append((prev_a[1], next_c[1], [prev_a[0], i1, i2, next_c[0]]))

            replaced = False
            for ep_a, ep_c, span_edges in spans:
                span_set = set(span_edges)
                if ep_a == ep_c or len(span_set) != len(span_edges):
                    continue
                if any(ei in used_cut or ei not in active for ei in span_edges):
                    continue
                if sum(edges[ei][5] for ei in span_edges) > 4.5:
                    continue
                e_first, e_last = edges[span_edges[0]], edges[span_edges[-1]]
                pa = e_first[3] if e_first[0] == ep_a else e_first[4]
                pc = e_last[3] if e_last[0] == ep_c else e_last[4]
                dx, dy = pc[0] - pa[0], pc[1] - pa[1]
                w = min(edges[ei][8] for ei in span_edges)
                hw = 0.5 * w
                cand_polys: list[list[tuple[float, float]]] = []
                if abs(dx) < 1e-4 or abs(dy) < 1e-4 or abs(abs(dx) - abs(dy)) < 1e-3:
                    cand_polys.append([pa, pc])
                else:
                    d_diag = min(abs(dx), abs(dy))
                    sx = 1.0 if dx >= 0 else -1.0
                    sy = 1.0 if dy >= 0 else -1.0
                    m1 = (_rf(pa[0] + sx * d_diag), _rf(pa[1] + sy * d_diag))
                    m2 = (_rf(pc[0] - sx * d_diag), _rf(pc[1] - sy * d_diag))
                    cand_polys.extend(([pa, m1, pc], [pa, m2, pc]))
                for pts in cand_polys:
                    if len(pts) == 3:
                        ang_m = _vec_angle_deg(
                            (pts[0][0] - pts[1][0], pts[0][1] - pts[1][1]),
                            (pts[2][0] - pts[1][0], pts[2][1] - pts[1][1]),
                        )
                        if ang_m < 130.0:
                            continue
                    va_out = (pts[1][0] - pts[0][0], pts[1][1] - pts[0][1])
                    vc_out = (pts[-2][0] - pts[-1][0], pts[-2][1] - pts[-1][1])
                    if any(
                        o_ei not in span_set and edges[o_ei][2] == ly and _vec_angle_deg(va_out, _edge_dir_from(o_ei, ep_a)) < 86.0
                        for o_ei, _ in adj.get(ep_a, ())
                    ):
                        continue
                    if any(
                        o_ei not in span_set and edges[o_ei][2] == ly and _vec_angle_deg(vc_out, _edge_dir_from(o_ei, ep_c)) < 86.0
                        for o_ei, _ in adj.get(ep_c, ())
                    ):
                        continue
                    if not all(self.seg_ok(net, ly, p0[0], p0[1], p1[0], p1[1], hw) for p0, p1 in zip(pts, pts[1:])):
                        continue
                    for ei in span_edges:
                        active.remove(ei)
                    used_cut.update(span_set)
                    for p0, p1 in zip(pts, pts[1:]):
                        if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-4:
                            replacements.append({
                                "net": net, "layer": ly, "start": (_rf(p0[0]), _rf(p0[1])),
                                "end": (_rf(p1[0]), _rf(p1[1])), "width_mm": _rf(w), "locked": False, "role": "signal",
                            })
                    replaced = True
                    break
                if replaced:
                    break

    def _try_branch_dogleg(
        self, applied_y, pf, pc, pb, e_br, n_tr, n_br, _pass4_angles_ok, ly, active, repl_ei_to_idx,
        drop_repl_indices, _vkey, edges, w_y, replacements, net, hw_y,
    ):
        # Subcase C: dog-leg pb -> pk -> pf along removable branch e_br (handles locked e_tr)
        if not applied_y:
            bdx, bdy = pf[0] - pc[0], pf[1] - pc[1]
            blen = math.hypot(bdx, bdy)
            if blen >= 0.30:
                ubx, uby = bdx / blen, bdy / blen
                s_proj = (pb[0] - pc[0]) * ubx + (pb[1] - pc[1]) * uby
                pox, poy = pc[0] + s_proj * ubx, pc[1] + s_proj * uby
                d_perp = math.hypot(pb[0] - pox, pb[1] - poy)
                for pk in (
                    (_rf(pox + d_perp * ubx), _rf(poy + d_perp * uby)),
                    (_rf(pox), _rf(poy)),
                ):
                    k_proj = (pk[0] - pc[0]) * ubx + (pk[1] - pc[1]) * uby
                    if not (0.06 < k_proj < blen - 0.06):
                        continue
                    if math.hypot(pk[0] - pb[0], pk[1] - pb[1]) < 0.06:
                        continue
                    segs_c = [(pb, pk), (pk, pf)]
                    rm_c = {e_br}
                    chk_c: list[tuple[tuple[str, int, int] | None, tuple[float, float]]] = [
                        (n_tr, pb), (None, pk), (n_br, pf),
                    ]
                    if (
                        all(self.seg_ok(net, ly, p0[0], p0[1], p1[0], p1[1], hw_y) for p0, p1 in segs_c)
                        and _pass4_angles_ok(ly, rm_c, segs_c, chk_c)
                    ):
                        active.remove(e_br)
                        if e_br in repl_ei_to_idx:
                            drop_repl_indices.add(repl_ei_to_idx[e_br])
                        for p0, p1 in segs_c:
                            sp0, sp1 = (_rf(p0[0]), _rf(p0[1])), (_rf(p1[0]), _rf(p1[1]))
                            uk, vk = _vkey(ly, sp0[0], sp0[1]), _vkey(ly, sp1[0], sp1[1])
                            n_ei = len(edges)
                            edges.append((uk, vk, ly, sp0, sp1, math.hypot(sp1[0] - sp0[0], sp1[1] - sp0[1]), True, "signal", _rf(w_y), None))
                            active.add(n_ei)
                            repl_ei_to_idx[n_ei] = len(replacements)
                            replacements.append({
                                "net": net, "layer": ly, "start": sp0,
                                "end": sp1, "width_mm": _rf(w_y), "locked": False, "role": "signal",
                            })
                        applied_y = True
                        break
        return applied_y

    def _repair_straight_trunk(
        self, ea, na, eb, nb, edges, c, _pass4_angles_ok, ly, active, repl_ei_to_idx, drop_repl_indices, _vkey,
        replacements, net, repaired_c, y_changed,
    ):
        # Straight-trunk Y-fork Subcases A & B
        for e_tr, n_tr, e_br, n_br in ((ea, na, eb, nb), (eb, nb, ea, na)):
            if not edges[e_br][6]:
                continue
            pc = edges[e_tr][3] if edges[e_tr][0] == c else edges[e_tr][4]
            pb = edges[e_tr][3] if edges[e_tr][0] == n_tr else edges[e_tr][4]
            pf = edges[e_br][3] if edges[e_br][0] == n_br else edges[e_br][4]
            tdx, tdy = pb[0] - pc[0], pb[1] - pc[1]
            tlen2 = tdx * tdx + tdy * tdy
            if tlen2 < 1e-8:
                continue
            t = ((pf[0] - pc[0]) * tdx + (pf[1] - pc[1]) * tdy) / tlen2
            w_y = min(edges[e_tr][8], edges[e_br][8])
            hw_y = 0.5 * w_y
            applied_y = False
            # Subcase A: interior T-foot on removable trunk e_tr
            if edges[e_tr][6] and 0.0 < t < 1.0:
                po = (_rf(pc[0] + t * tdx), _rf(pc[1] + t * tdy))
                if (
                    math.hypot(po[0] - pc[0], po[1] - pc[1]) >= 0.06
                    and math.hypot(pb[0] - po[0], pb[1] - po[1]) >= 0.06
                    and math.hypot(pf[0] - po[0], pf[1] - po[1]) >= 0.06
                ):
                    segs_a = [(pc, po), (po, pb), (pf, po)]
                    rm_a = {e_tr, e_br}
                    chk_a: list[tuple[tuple[str, int, int] | None, tuple[float, float]]] = [
                        (c, pc), (None, po), (n_tr, pb), (n_br, pf),
                    ]
                    if (
                        all(self.seg_ok(net, ly, p0[0], p0[1], p1[0], p1[1], hw_y) for p0, p1 in segs_a)
                        and _pass4_angles_ok(ly, rm_a, segs_a, chk_a)
                    ):
                        for rei in rm_a:
                            active.remove(rei)
                            if rei in repl_ei_to_idx:
                                drop_repl_indices.add(repl_ei_to_idx[rei])
                        for p0, p1 in segs_a:
                            sp0, sp1 = (_rf(p0[0]), _rf(p0[1])), (_rf(p1[0]), _rf(p1[1]))
                            uk, vk = _vkey(ly, sp0[0], sp0[1]), _vkey(ly, sp1[0], sp1[1])
                            n_ei = len(edges)
                            edges.append((uk, vk, ly, sp0, sp1, math.hypot(sp1[0] - sp0[0], sp1[1] - sp0[1]), True, "signal", _rf(w_y), None))
                            active.add(n_ei)
                            repl_ei_to_idx[n_ei] = len(replacements)
                            replacements.append({
                                "net": net, "layer": ly, "start": sp0,
                                "end": sp1, "width_mm": _rf(w_y), "locked": False, "role": "signal",
                            })
                        applied_y = True
            # Subcase B: direct shortcut pf -> pb (works even if pb is pinned or e_tr is locked)
            dx_b, dy_b = pf[0] - pb[0], pf[1] - pb[1]
            is_oct_b = abs(dx_b) < 1e-4 or abs(dy_b) < 1e-4 or abs(abs(dx_b) - abs(dy_b)) < 1e-3
            if not applied_y and is_oct_b and 0.06 <= math.hypot(dx_b, dy_b) <= 1.50:
                segs_b = [(pf, pb)]
                rm_b = {e_br}
                chk_b: list[tuple[tuple[str, int, int] | None, tuple[float, float]]] = [
                    (n_tr, pb), (n_br, pf),
                ]
                if (
                    self.seg_ok(net, ly, pf[0], pf[1], pb[0], pb[1], hw_y)
                    and _pass4_angles_ok(ly, rm_b, segs_b, chk_b)
                ):
                    active.remove(e_br)
                    if e_br in repl_ei_to_idx:
                        drop_repl_indices.add(repl_ei_to_idx[e_br])
                    sp0, sp1 = (_rf(pf[0]), _rf(pf[1])), (_rf(pb[0]), _rf(pb[1]))
                    uk, vk = _vkey(ly, sp0[0], sp0[1]), _vkey(ly, sp1[0], sp1[1])
                    n_ei = len(edges)
                    edges.append((uk, vk, ly, sp0, sp1, math.hypot(sp1[0] - sp0[0], sp1[1] - sp0[1]), True, "signal", _rf(w_y), None))
                    active.add(n_ei)
                    repl_ei_to_idx[n_ei] = len(replacements)
                    replacements.append({
                        "net": net, "layer": ly, "start": sp0,
                        "end": sp1, "width_mm": _rf(w_y), "locked": False, "role": "signal",
                    })
                    applied_y = True
            applied_y = self._try_branch_dogleg(
                applied_y, pf, pc, pb, e_br, n_tr, n_br, _pass4_angles_ok, ly, active,
                repl_ei_to_idx, drop_repl_indices, _vkey, edges, w_y, replacements, net,
                hw_y,
            )
            if applied_y:
                repaired_c = True
                y_changed = True
                break
        return repaired_c, y_changed

    def _repair_chamfered_trunk(
        self, ea, na, eb, nb, edges, pinned, vertical_adj, adj, c, linc, _pass4_angles_ok, ly, active,
        repl_ei_to_idx, drop_repl_indices, _vkey, replacements, net, repaired_c, y_changed,
    ):
        # Fallback: chamfered-corner orthogonal T-foot repair
        for e_tr, n_tr, e_br, n_br in ((ea, na, eb, nb), (eb, nb, ea, na)):
            if not (edges[e_tr][6] and edges[e_br][6]):
                continue
            if n_tr in pinned or vertical_adj.get(n_tr):
                continue
            tr_inc = [
                it for it in adj.get(n_tr, ())
                if it[0] in active and it[0] != e_tr and edges[it[0]][2] == ly
            ]
            if len(tr_inc) != 1:
                continue
            e_ext, n_ext = tr_inc[0]
            if not edges[e_ext][6]:
                continue
            pc = edges[e_tr][3] if edges[e_tr][0] == c else edges[e_tr][4]
            pb = edges[e_tr][3] if edges[e_tr][0] == n_tr else edges[e_tr][4]
            pd = edges[e_ext][3] if edges[e_ext][0] == n_ext else edges[e_ext][4]
            pf = edges[e_br][3] if edges[e_br][0] == n_br else edges[e_br][4]
            tdx, tdy = pd[0] - pb[0], pd[1] - pb[1]
            tlen2 = tdx * tdx + tdy * tdy
            if tlen2 < 1e-8:
                continue
            t_c = ((pc[0] - pb[0]) * tdx + (pc[1] - pb[1]) * tdy) / tlen2
            t_f = ((pf[0] - pb[0]) * tdx + (pf[1] - pb[1]) * tdy) / tlen2
            rm_set = {e_tr, e_ext, e_br}
            c_other = [it for it in linc if it[0] not in rm_set and it[0] in active]
            cand_sets: list[tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]] = []
            if 0.0 <= t_f <= 1.0:
                po_f = (_rf(pb[0] + t_f * tdx), _rf(pb[1] + t_f * tdy))
                if not c_other:
                    cand_sets.append(([pb, po_f, pd], [[pf, po_f]]))
            if 0.0 <= t_c <= 1.0:
                po_c = (_rf(pb[0] + t_c * tdx), _rf(pb[1] + t_c * tdy))
                cand_sets.append(([pb, po_c, pd], [[pf, pc, po_c]] if c_other else [[pf, po_c]]))
            w = min(edges[e_tr][8], edges[e_ext][8], edges[e_br][8])
            hw = 0.5 * w
            for trunk_pts, br_polys in cand_sets:
                segs_new = [
                    (p0, p1) for poly in ([trunk_pts] + br_polys)
                    for p0, p1 in zip(poly, poly[1:])
                    if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-4
                ]
                if not segs_new or not all(
                    self.seg_ok(net, ly, p0[0], p0[1], p1[0], p1[1], hw) for p0, p1 in segs_new
                ):
                    continue
                chk_fb: list[tuple[tuple[str, int, int] | None, tuple[float, float]]] = [
                    (c, pc), (n_ext, pd), (n_br, pf),
                ]
                if len(trunk_pts) >= 3:
                    chk_fb.append((None, trunk_pts[1]))
                if not _pass4_angles_ok(ly, rm_set, segs_new, chk_fb):
                    continue
                for rei in rm_set:
                    active.remove(rei)
                    if rei in repl_ei_to_idx:
                        drop_repl_indices.add(repl_ei_to_idx[rei])
                for p0, p1 in segs_new:
                    sp0, sp1 = (_rf(p0[0]), _rf(p0[1])), (_rf(p1[0]), _rf(p1[1]))
                    uk, vk = _vkey(ly, sp0[0], sp0[1]), _vkey(ly, sp1[0], sp1[1])
                    n_ei = len(edges)
                    edges.append((uk, vk, ly, sp0, sp1, math.hypot(sp1[0] - sp0[0], sp1[1] - sp0[1]), True, "signal", _rf(w), None))
                    active.add(n_ei)
                    repl_ei_to_idx[n_ei] = len(replacements)
                    replacements.append({
                        "net": net, "layer": ly, "start": sp0,
                        "end": sp1, "width_mm": _rf(w), "locked": False, "role": "signal",
                    })
                repaired_c = True
                y_changed = True
                break
            if repaired_c:
                break
        return repaired_c, y_changed

    def _repair_copper_forks(
        self, _build_adj, active, edges, _edge_dir_from, _vec_angle_deg, _vkey, replacements, net, pinned,
        vertical_adj,
    ):
        # Pass 4: Degree-3+ T-junction acute (<85deg) Y-fork & chamfer -> orthogonal T-foot repair
        def _pass4_node_vecs(
            node_pt: tuple[float, float],
            segs_list: list[tuple[tuple[float, float], tuple[float, float]]],
        ) -> list[tuple[float, float]]:
            vs: list[tuple[float, float]] = []
            for p0, p1 in segs_list:
                if math.hypot(p0[0] - node_pt[0], p0[1] - node_pt[1]) < 1e-4:
                    vs.append((p1[0] - p0[0], p1[1] - p0[1]))
                elif math.hypot(p1[0] - node_pt[0], p1[1] - node_pt[1]) < 1e-4:
                    vs.append((p0[0] - p1[0], p0[1] - p1[1]))
            return vs

        def _pass4_angles_ok(
            ly: str,
            rm_set: set[int],
            segs_new: list[tuple[tuple[float, float], tuple[float, float]]],
            check_nodes: list[tuple[tuple[str, int, int] | None, tuple[float, float]]],
        ) -> bool:
            for node_key, node_pt in check_nodes:
                new_vs = _pass4_node_vecs(node_pt, segs_new)
                for oi in range(len(new_vs)):
                    for oj in range(oi + 1, len(new_vs)):
                        if _vec_angle_deg(new_vs[oi], new_vs[oj]) < 86.0:
                            return False
                if node_key is not None:
                    for nv in new_vs:
                        for o_ei, _ in adj.get(node_key, ()):
                            if o_ei in rm_set or o_ei not in active or edges[o_ei][2] != ly:
                                continue
                            if _vec_angle_deg(nv, _edge_dir_from(o_ei, node_key)) < 86.0:
                                return False
            return True

        repl_ei_to_idx: dict[int, int] = {}
        drop_repl_indices: set[int] = set()
        for _y_iter in range(8):
            adj = _build_adj(active)
            y_changed = False
            for c, inc in list(adj.items()):
                if len(inc) < 3:
                    continue
                by_ly: dict[str, list[tuple[int, tuple[str, int, int]]]] = defaultdict(list)
                for ei, nb in inc:
                    if ei in active:
                        by_ly[edges[ei][2]].append((ei, nb))
                for ly, linc in by_ly.items():
                    if len(linc) < 3:
                        continue
                    repaired_c = False
                    for idx_a in range(len(linc)):
                        ea, na = linc[idx_a]
                        if ea not in active:
                            continue
                        va = _edge_dir_from(ea, c)
                        if math.hypot(*va) < 1e-6:
                            continue
                        for idx_b in range(idx_a + 1, len(linc)):
                            eb, nb = linc[idx_b]
                            if eb not in active:
                                continue
                            vb = _edge_dir_from(eb, c)
                            if math.hypot(*vb) < 1e-6 or _vec_angle_deg(va, vb) >= 85.0:
                                continue
                            repaired_c, y_changed = self._repair_straight_trunk(
                                ea, na, eb, nb, edges, c, _pass4_angles_ok, ly, active, repl_ei_to_idx,
                                drop_repl_indices, _vkey, replacements, net, repaired_c, y_changed,
                            )
                            if repaired_c:
                                break
                            repaired_c, y_changed = self._repair_chamfered_trunk(
                                ea, na, eb, nb, edges, pinned, vertical_adj, adj, c, linc, _pass4_angles_ok, ly,
                                active, repl_ei_to_idx, drop_repl_indices, _vkey, replacements, net, repaired_c,
                                y_changed,
                            )
                            if repaired_c:
                                break
                        if repaired_c:
                            break
                    if repaired_c:
                        break
                if y_changed:
                    break
            if not y_changed:
                break
        if drop_repl_indices:
            replacements = [r for ri, r in enumerate(replacements) if ri not in drop_repl_indices]
        return replacements

    def _prune_redundant_same_net_copper(self) -> int:
        """Cut short cycle/lollipop detours, prune dead-end antennas, and shortcut acute <85deg corners."""
        import heapq
        from collections import deque

        failed_nets = {str(fc.get("net") or "") for fc in self.failed_connections}
        groups: dict[str, list[int]] = defaultdict(list)
        for idx, s in enumerate(self.new_segments):
            net = str(s.get("net") or "")
            if (
                not net
                or net in self.diff_net_to_pair
                or net in self.plane_nets_via_only
                or net in self.gnd_net_names
            ):
                continue
            groups[net].append(idx)

        def _vkey(ly: str, x: float, y: float) -> tuple[str, int, int]:
            return (ly, round(x * 1000), round(y * 1000))

        def _vec_angle_deg(v1: tuple[float, float], v2: tuple[float, float]) -> float:
            n1, n2 = math.hypot(v1[0], v1[1]), math.hypot(v2[0], v2[1])
            if n1 < 1e-6 or n2 < 1e-6:
                return 180.0
            c = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)))
            return math.degrees(math.acos(c))

        drop_indices: set[int] = set()
        replacements: list[dict[str, Any]] = []
        pruned_total = 0

        for net, idxs in groups.items():
            if not idxs:
                continue
            # Edge record: (u, v, layer, p1, p2, seg_len, removable, role, width_mm, orig_idx)
            edges: list[tuple[tuple[str, int, int], tuple[str, int, int], str, tuple[float, float], tuple[float, float], float, bool, str, float, int | None]] = []
            for idx in idxs:
                s = self.new_segments[idx]
                ly = str(s["layer"])
                p1 = (float(s["start"][0]), float(s["start"][1]))
                p2 = (float(s["end"][0]), float(s["end"][1]))
                L = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                if L <= 1e-5:
                    drop_indices.add(idx)
                    pruned_total += 1
                    continue
                u, v = _vkey(ly, p1[0], p1[1]), _vkey(ly, p2[0], p2[1])
                if u == v:
                    drop_indices.add(idx)
                    pruned_total += 1
                    continue
                role = str(s.get("role") or "signal")
                rem = (not bool(s.get("locked"))) and role not in ("plane_via", "stitch", "belly", "prefanout_soft")
                edges.append((u, v, ly, p1, p2, L, rem, role, float(s["width_mm"]), idx))

            if not edges:
                continue
            pinned, vertical_adj = self._pin_copper_terminals(net, edges, _vkey)

            active: set[int] = set(range(len(edges)))

            _build_adj, _preserves_conn, _prune_dead_ends, _edge_dir_from = self._copper_connectivity_checks(
                active, edges, pinned, deque, vertical_adj,
            )

            self._prune_copper_cycles(
                net, failed_nets, _prune_dead_ends, active, _build_adj, edges, _edge_dir_from, _vec_angle_deg,
                _preserves_conn, heapq, vertical_adj,
            )

            self._shortcut_acute_corners(
                _build_adj, active, pinned, vertical_adj, edges, _edge_dir_from, _vec_angle_deg, replacements, net,
            )

            replacements = self._repair_copper_forks(
                _build_adj, active, edges, _edge_dir_from, _vec_angle_deg, _vkey, replacements, net, pinned,
                vertical_adj,
            )

            for ei, e in enumerate(edges):
                if e[9] is not None and ei not in active:
                    drop_indices.add(e[9])
                    pruned_total += 1

        if drop_indices or replacements:
            self.new_segments = [s for i, s in enumerate(self.new_segments) if i not in drop_indices] + replacements
        return pruned_total

    def _point_in_same_net_pour(self, net: str, layer: str, x: float, y: float) -> bool:
        for pr in self.pours_by_net.get(net) or ():
            if str(pr.get("layer") or "") != layer:
                continue
            pts = pr.get("points_mm") or pr.get("points") or ()
            if len(pts) < 3:
                return True
            inside = False
            n = len(pts)
            for i in range(n):
                x1, y1 = float(pts[i][0]), float(pts[i][1])
                x2, y2 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
                if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / ((y2 - y1) or 1e-12) + x1:
                    inside = not inside
            if inside:
                return True
        return False

    def _seg_in_bga_or_courtyard(self, layer: str, x1: float, y1: float, x2: float, y2: float) -> bool:
        mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        for bx0, by0, bx1, by1 in self.bga_bboxes:
            for px, py in ((x1, y1), (x2, y2), (mx, my)):
                if bx0 - 0.3 <= px <= bx1 + 0.3 and by0 - 0.3 <= py <= by1 + 0.3:
                    return True
        for cly, cx0, cy0, cx1, cy1 in self.fp_courtyards:
            if cly == layer:
                for px, py in ((x1, y1), (x2, y2), (mx, my)):
                    if cx0 <= px <= cx1 and cy0 <= py <= cy1:
                        return True
        return False

    def _inner_power_long_seg_indices(self, net: str, layer: str) -> set[int]:
        """Return indices in self.new_segments belonging to connected (net, layer) components > 2.8 mm."""
        idxs = [
            i for i, ns in enumerate(self.new_segments)
            if ns.get("net") == net and ns.get("layer") == layer
        ]
        if not idxs:
            return set()
        parent = list(range(len(idxs)))

        def _find(a: int) -> int:
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        pts_list = [(self.new_segments[i]["start"], self.new_segments[i]["end"]) for i in idxs]
        for i in range(len(idxs)):
            a1, a2 = pts_list[i]
            for j in range(i + 1, len(idxs)):
                b1, b2 = pts_list[j]
                if min(
                    math.hypot(a1[0] - b1[0], a1[1] - b1[1]),
                    math.hypot(a1[0] - b2[0], a1[1] - b2[1]),
                    math.hypot(a2[0] - b1[0], a2[1] - b1[1]),
                    math.hypot(a2[0] - b2[0], a2[1] - b2[1]),
                ) <= 0.15:
                    ra, rb = _find(i), _find(j)
                    if ra != rb:
                        parent[rb] = ra

        comp_lens: dict[int, float] = defaultdict(float)
        for pos, seg_i in enumerate(idxs):
            s = self.new_segments[seg_i]
            comp_lens[_find(pos)] += math.hypot(s["end"][0] - s["start"][0], s["end"][1] - s["start"][1])
        return {idxs[pos] for pos in range(len(idxs)) if comp_lens[_find(pos)] > 2.8}

    def _widen_inner_power_subspan(
        self,
        net: str,
        layer: str,
        ns: dict[str, Any],
        cur_w: float,
        tgt_w: float,
    ) -> bool:
        """Split a partially congested inner POWER segment and widen unobstructed spans (>= 0.60 mm)."""
        x1, y1 = float(ns["start"][0]), float(ns["start"][1])
        x2, y2 = float(ns["end"][0]), float(ns["end"][1])
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len < 1.2:
            return False
        n = max(6, min(80, int(round(seg_len / 0.20))))
        for try_w in (round(tgt_w + 0.03, 3), round(tgt_w + 0.005, 3)):
            hw_try = 0.5 * try_w
            pts = [
                (_rf(x1 + (x2 - x1) * (k / n)), _rf(y1 + (y2 - y1) * (k / n)))
                for k in range(n + 1)
            ]
            ok = [
                self._in_board_margin(pts[k][0], pts[k][1], hw_try)
                and self._in_board_margin(pts[k + 1][0], pts[k + 1][1], hw_try)
                and self.seg_ok(net, layer, pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1], hw_try)
                for k in range(n)
            ]
            runs: list[tuple[int, int]] = []
            k = 0
            while k < n:
                if not ok[k]:
                    k += 1
                    continue
                k0 = k
                while k < n and ok[k]:
                    k += 1
                if seg_len * ((k - k0) / n) >= 0.60:
                    sx0, sy0 = pts[k0]
                    sx1, sy1 = pts[k]
                    if (
                        self._in_board_margin(sx0, sy0, hw_try)
                        and self._in_board_margin(sx1, sy1, hw_try)
                        and self.seg_ok(net, layer, sx0, sy0, sx1, sy1, hw_try)
                    ):
                        runs.append((k0, k))
            if not runs:
                continue
            pieces: list[tuple[tuple[float, float], tuple[float, float], float]] = []
            cursor = 0
            for k0, k1 in runs:
                if k0 > cursor:
                    pieces.append((pts[cursor], pts[k0], cur_w))
                pieces.append((pts[k0], pts[k1], try_w))
                cursor = k1
            if cursor < n:
                pieces.append((pts[cursor], pts[n], cur_w))
            first_p = True
            for pa, pb, pw in pieces:
                if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) < 1e-3:
                    continue
                seg_t = (net, pa[0], pa[1], pb[0], pb[1], 0.5 * pw)
                self.segs[layer].append(seg_t)
                self._index_seg(layer, seg_t)
                if first_p:
                    ns["start"] = [pa[0], pa[1]]
                    ns["end"] = [pb[0], pb[1]]
                    ns["width_mm"] = _rf(pw)
                    first_p = False
                else:
                    self.new_segments.append({
                        "net": net,
                        "layer": layer,
                        "start": [pa[0], pa[1]],
                        "end": [pb[0], pb[1]],
                        "width_mm": _rf(pw),
                        "role": ns.get("role", "power"),
                    })
            return True
        return False

    def widen_inner_power_trunks(self) -> dict[str, Any]:
        """Widen long inner-layer POWER trunks to their IPC-2221 inner target width when DRC-clean."""
        res: dict[str, Any] = {"widened_segments": 0, "skipped_congested": 0, "skipped_bga_or_cy": 0, "by_rail": {}}
        if not self.power_widening:
            return res
        pairs: set[tuple[str, str]] = set()
        for ns in self.new_segments:
            net = str(ns.get("net") or "")
            layer = str(ns.get("layer") or "")
            if not net or is_gnd_name(net) or not (layer.startswith("In") and layer.endswith(".Cu")):
                continue
            if "POWER" not in {c.upper() for c in self.rules.net_classes(net)}:
                continue
            pairs.add((net, layer))

        for net, layer in sorted(pairs):
            long_idxs = self._inner_power_long_seg_indices(net, layer)
            if not long_idxs:
                continue
            for idx in sorted(long_idxs):
                ns = self.new_segments[idx]
                cur_w = float(ns["width_mm"])
                tgt_w = self.rules.power_track_width_mm(net, layer, default=cur_w)
                if tgt_w <= cur_w + 0.01:
                    continue
                x1, y1 = float(ns["start"][0]), float(ns["start"][1])
                x2, y2 = float(ns["end"][0]), float(ns["end"][1])
                # Unfilled auto-island outlines do not guarantee that a trunk is shunted.
                # Permit the inner-layer clearance check under a BGA, but preserve short pad escapes.
                if (math.hypot(x2 - x1, y2 - y1) < 1.5
                        and self._seg_in_bga_or_courtyard(layer, x1, y1, x2, y2)):
                    res["skipped_bga_or_cy"] += 1
                    continue
                orig_seg = None
                orig_pos = -1
                for pos, s in enumerate(self.segs[layer]):
                    if s[0] == net and (
                        (math.hypot(s[1] - x1, s[2] - y1) < 1e-3 and math.hypot(s[3] - x2, s[4] - y2) < 1e-3)
                        or (math.hypot(s[3] - x1, s[4] - y1) < 1e-3 and math.hypot(s[1] - x2, s[2] - y2) < 1e-3)
                    ):
                        orig_seg, orig_pos = s, pos
                        break
                if orig_seg is None:
                    continue
                self.segs[layer].pop(orig_pos)
                self._remove_seg_from_grid(layer, orig_seg)
                accepted_w: float | None = None
                for try_w in (round(tgt_w + 0.03, 3), round(tgt_w + 0.005, 3)):
                    hw_try = 0.5 * try_w
                    if (
                        self._in_board_margin(x1, y1, hw_try)
                        and self._in_board_margin(x2, y2, hw_try)
                        and self.seg_ok(net, layer, x1, y1, x2, y2, hw_try)
                    ):
                        accepted_w = try_w
                        break
                if accepted_w is not None:
                    new_seg = (net, orig_seg[1], orig_seg[2], orig_seg[3], orig_seg[4], 0.5 * accepted_w)
                    self.segs[layer].append(new_seg)
                    self._index_seg(layer, new_seg)
                    ns["width_mm"] = _rf(accepted_w)
                    res["widened_segments"] += 1
                    res["by_rail"][net] = int(res["by_rail"].get(net, 0)) + 1
                elif self._widen_inner_power_subspan(net, layer, ns, cur_w, tgt_w):
                    res["widened_segments"] += 1
                    res["by_rail"][net] = int(res["by_rail"].get(net, 0)) + 1
                else:
                    self.segs[layer].append(orig_seg)
                    self._index_seg(layer, orig_seg)
                    res["skipped_congested"] += 1
        return res

    def widen_outer_power_outside_courtyard(self) -> int:
        """Widen outer-layer POWER segments outside footprint courtyards to meet DRU min width."""
        if not self.power_widening:
            return 0
        widened = 0
        for ns in self.new_segments:
            net = str(ns.get("net") or "")
            layer = str(ns.get("layer") or "")
            if not net or layer not in ("F.Cu", "B.Cu"):
                continue
            if "POWER" not in {c.upper() for c in self.rules.net_classes(net)}:
                continue
            cur_w = float(ns["width_mm"])
            tgt_w = float(self.net_track_width(net))
            if tgt_w <= cur_w + 1e-4:
                continue
            x1, y1 = float(ns["start"][0]), float(ns["start"][1])
            x2, y2 = float(ns["end"][0]), float(ns["end"][1])
            if self._seg_in_bga_or_courtyard(layer, x1, y1, x2, y2):
                continue
            orig_seg = None
            orig_pos = -1
            for pos, s in enumerate(self.segs[layer]):
                if s[0] == net and (
                    (math.hypot(s[1] - x1, s[2] - y1) < 1e-3 and math.hypot(s[3] - x2, s[4] - y2) < 1e-3)
                    or (math.hypot(s[3] - x1, s[4] - y1) < 1e-3 and math.hypot(s[1] - x2, s[2] - y2) < 1e-3)
                ):
                    orig_seg, orig_pos = s, pos
                    break
            if orig_seg is None:
                continue
            self.segs[layer].pop(orig_pos)
            self._remove_seg_from_grid(layer, orig_seg)
            hw_try = 0.5 * tgt_w
            if (
                self._in_board_margin(x1, y1, hw_try)
                and self._in_board_margin(x2, y2, hw_try)
                and self.seg_ok(net, layer, x1, y1, x2, y2, hw_try)
            ):
                new_seg = (net, orig_seg[1], orig_seg[2], orig_seg[3], orig_seg[4], hw_try)
                self.segs[layer].append(new_seg)
                self._index_seg(layer, new_seg)
                ns["width_mm"] = _rf(tgt_w)
                widened += 1
            else:
                self.segs[layer].append(orig_seg)
                self._index_seg(layer, orig_seg)
        return widened

    def _via_layer_components(
        self, net: str, net_vias: list[tuple[float, float, float]]
    ) -> tuple[list[tuple[list[tuple[float, float, float]], dict[str, list[tuple[float, float, float, float]]]]], dict[str, list[tuple[float, float, float, float]]]]:
        """Group power vias by exact copper-component transition (matching PI-001)."""
        comp_segs: dict[tuple[str, int], list[tuple[float, float, float, float]]] = {}
        via_sig: list[tuple[tuple[str, Any], ...]] = []
        per_layer_comps: dict[str, list[tuple[int, list[tuple[float, float, float, float]]]]] = {}
        for ly in self.layers:
            segs = [(sx1, sy1, sx2, sy2) for sn, sx1, sy1, sx2, sy2, _ in self.segs.get(ly, ()) if sn == net]
            n = len(segs)
            parent = list(range(n))

            def _find(a: int) -> int:
                while parent[a] != a:
                    parent[a] = parent[parent[a]]
                    a = parent[a]
                return a

            for i in range(n):
                x1, y1, x2, y2 = segs[i]
                for j in range(i + 1, n):
                    qx1, qy1, qx2, qy2 = segs[j]
                    if (
                        min(
                            point_to_segment_dist((x1, y1), (qx1, qy1), (qx2, qy2)),
                            point_to_segment_dist((x2, y2), (qx1, qy1), (qx2, qy2)),
                            point_to_segment_dist((qx1, qy1), (x1, y1), (x2, y2)),
                            point_to_segment_dist((qx2, qy2), (x1, y1), (x2, y2)),
                        )
                        <= 0.12
                    ):
                        ri, rj = _find(i), _find(j)
                        if ri != rj:
                            parent[ri] = rj
            groups: dict[int, list[tuple[float, float, float, float]]] = {}
            for i, s in enumerate(segs):
                groups.setdefault(_find(i), []).append(s)
            per_layer_comps[ly] = list(groups.items())
            for cid, gsegs in groups.items():
                comp_segs[(ly, cid)] = gsegs
        tol = self.via_radius + 0.12
        net_pads = self.net_pads.get(net, ())
        for vx, vy, _ in net_vias:
            sig: list[tuple[str, Any]] = []
            for ly in self.layers:
                if self._point_in_same_net_pour(net, ly, vx, vy):
                    sig.append((ly, "POUR"))
                    continue
                hit: Any = None
                for cid, gsegs in per_layer_comps[ly]:
                    if any(point_to_segment_dist((vx, vy), (a, b), (c, d)) <= tol for a, b, c, d in gsegs):
                        hit = cid
                        break
                if hit is None:
                    for pad in net_pads:
                        if _pad_matches_layer(ly, pad) and math.hypot(vx - pad["x"], vy - pad["y"]) <= max(pad["hw"], pad["hh"]) + tol:
                            hit = ("PAD", id(pad))
                            break
                if hit is not None:
                    sig.append((ly, hit))
            via_sig.append(tuple(sig))
        buckets: dict[tuple[tuple[str, Any], ...], list[tuple[float, float, float]]] = {}
        for item, sig in zip(net_vias, via_sig):
            if len(sig) < 2:
                continue
            buckets.setdefault(sig, []).append(item)
        out: list[tuple[list[tuple[float, float, float]], dict[str, list[tuple[float, float, float, float]]]]] = []
        for sig, items in buckets.items():
            sub_clusters: list[list[tuple[float, float, float]]] = []
            for it in items:
                placed = False
                for sc in sub_clusters:
                    if any(math.hypot(it[0] - ov[0], it[1] - ov[1]) <= 6.0 for ov in sc):
                        sc.append(it)
                        placed = True
                        break
                if not placed:
                    sub_clusters.append([it])
            c_by_ly = {
                ly: (list(comp_segs.get((ly, tok), ())) if isinstance(tok, int) else [])
                for ly, tok in sig
                if tok != "POUR"
            }
            for sc in sub_clusters:
                out.append((sc, {ly: list(v) for ly, v in c_by_ly.items()}))
        return out, {}

    def _find_parallel_via_spot(
        self,
        net: str,
        vx: float,
        vy: float,
        bridge_layers: list[str],
        bw: float,
        comp_segs_by_layer: dict[str, list[tuple[float, float, float, float]]] | None = None,
    ) -> tuple[float, float, list[str]] | None:
        min_via_sep = max(self.via_size + self.base_clearance + 0.05, 0.55)
        cands: list[tuple[float, float]] = []
        if comp_segs_by_layer:
            for ly in bridge_layers:
                for sx1, sy1, sx2, sy2 in comp_segs_by_layer.get(ly, ()):
                    if point_to_segment_dist((vx, vy), (sx1, sy1), (sx2, sy2)) > self.via_radius + 0.12:
                        continue
                    slen = math.hypot(sx2 - sx1, sy2 - sy1)
                    if slen < min_via_sep:
                        continue
                    ux, uy = (sx2 - sx1) / slen, (sy2 - sy1) / slen
                    t0 = ((vx - sx1) * ux + (vy - sy1) * uy)
                    for sign in (1.0, -1.0):
                        for d in (0.55, 0.65, 0.75, 0.90, 1.10, 1.35, 1.65, 2.0):
                            if d + 1e-6 < min_via_sep:
                                continue
                            tt = t0 + sign * d
                            if 0.05 <= tt <= slen - 0.05:
                                cands.append((_rf(sx1 + tt * ux), _rf(sy1 + tt * uy)))
        for r in (0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90, 1.0, 1.1, 1.2, 1.35, 1.5, 1.7, 1.9, 2.1):
            if r + 1e-6 < min_via_sep:
                continue
            for deg in range(0, 360, 15):
                ang = math.radians(deg)
                cands.append((_rf(vx + r * math.cos(ang)), _rf(vy + r * math.sin(ang))))
        for cx, cy in cands:
            if any(math.hypot(cx - ox, cy - oy) < min_via_sep for _, ox, oy, _ in self.vias):
                continue
            if not self.point_ok(net, self.layers[0], cx, cy, self.via_radius, is_via=True):
                continue
            dx, dy = cx - vx, cy - vy
            needed_bridges: list[str] = []
            ok_all = True
            for ly in bridge_layers:
                on_existing = bool(
                    comp_segs_by_layer
                    and any(
                        point_to_segment_dist((cx, cy), (a, b), (c, d)) <= 0.04
                        for a, b, c, d in comp_segs_by_layer.get(ly, ())
                    )
                )
                if on_existing:
                    continue
                if not self.seg_ok(net, ly, vx, vy, cx, cy, 0.5 * bw):
                    ok_all = False
                    break
                if not self.angle_ok(net, ly, vx, vy, dx, dy, min_deg=88.0):
                    ok_all = False
                    break
                needed_bridges.append(ly)
            if ok_all:
                return (cx, cy, needed_bridges)
        return None

    def _isolated_power_via_blocker(self, entry, existing):
        """Check that endpoint-preserving displacement leaves every copper junction intact."""
        layer, signal = entry["layer"], entry["net"]
        a, b = entry["start"], entry["end"]
        radius = 0.5 * float(entry["width_mm"])
        for pad in self.net_pads.get(signal, ()):
            if _pad_matches_layer(layer, pad) and _segment_to_pad_edge_dist(a, b, pad) <= radius + 0.15:
                return False
        for net, x, y, vr in self.vias:
            if net == signal and min(math.dist((x, y), a), math.dist((x, y), b)) > 0.05:
                if point_to_segment_dist((x, y), a, b) <= vr + radius:
                    return False
        for other in self._near_segs(layer, min(a[0], b[0]) - 0.5, min(a[1], b[1]) - 0.5,
                                     max(a[0], b[0]) + 0.5, max(a[1], b[1]) + 0.5):
            if other is existing or other[0] != signal:
                continue
            c, d = (other[1], other[2]), (other[3], other[4])
            if min(math.dist(q, end) for q in (c, d) for end in (a, b)) <= 0.001:
                continue
            if segment_to_segment_dist(a, b, c, d) <= radius + other[5] + 0.001:
                return False
        # A same-net zone might be the only connection along the original trace.
        return not any(pour.get("layer") == layer for pour in self.pours_by_net.get(signal, ()))

    def _try_displace_via_blocker(self, entry, existing, net, anchor, bridge_layers, bridge_width, comp_segs_by_layer=None):
        layer, signal = entry["layer"], entry["net"]
        a, b = entry["start"], entry["end"]
        length = math.dist(a, b)
        dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
        radius = existing[5]
        original_index = self.segs[layer].index(existing)
        self.segs[layer].pop(original_index)
        self._remove_seg_from_grid(layer, existing)
        self._rebuild_node_vecs_for_net(signal)
        for shift in (0.25, -0.25, 0.40, -0.40, 0.55, -0.55):
            ramp = abs(shift) + 0.25
            c = (_rf(a[0] + dx * ramp - dy * shift), _rf(a[1] + dy * ramp + dx * shift))
            d = (_rf(b[0] - dx * ramp - dy * shift), _rf(b[1] - dy * ramp + dx * shift))
            if not all(self._in_board_margin(*p, radius) for p in (c, d)):
                continue
            legs = ((a, c), (c, d), (d, b))
            if not self.angle_ok(signal, layer, *a, c[0] - a[0], c[1] - a[1], min_deg=90):
                continue
            if not self.angle_ok(signal, layer, *b, d[0] - b[0], d[1] - b[1], min_deg=90):
                continue
            if not all(self.seg_ok(signal, layer, *p, *q, radius) for p, q in legs):
                continue
            shifted = [(signal, *p, *q, radius) for p, q in legs]
            for segment in shifted:
                self.segs[layer].append(segment)
                self._index_seg(layer, segment)
            spot = self._find_parallel_via_spot(net, *anchor, bridge_layers, bridge_width, comp_segs_by_layer)
            if spot:
                self.new_segments.remove(entry)
                self.new_segments.extend({**entry, "start": p, "end": q} for p, q in legs)
                self._rebuild_node_vecs_for_net(signal)
                return spot
            for segment in shifted:
                self.segs[layer].remove(segment)
                self._remove_seg_from_grid(layer, segment)
        self.segs[layer].insert(original_index, existing)
        self._index_seg(layer, existing)
        self._rebuild_node_vecs_for_net(signal)
        return None

    def _make_room_for_power_via(self, net, anchor, bridge_layers, bridge_width, comp_segs_by_layer=None):
        # Only displace one generated, unlocked slow signal segment, with fixed endpoints.
        # Edits stay provisional until the via and every bridge clear the board rules.
        eligible = []
        for entry in self.new_segments:
            signal, layer = entry["net"], entry["layer"]
            if signal == net or signal in self.diff_net_to_pair or entry.get("locked") or entry.get("role") != "signal":
                continue
            if is_gnd_name(signal) or {c.upper() for c in self.rules.net_classes(signal)} - {"DEFAULT", "LOGIC"}:
                continue
            a, b = entry["start"], entry["end"]
            if not 2.5 <= math.dist(a, b) <= 8.0 or self._seg_in_bga_or_courtyard(layer, *a, *b):
                continue
            distance = point_to_segment_dist(anchor, a, b)
            if distance <= 1.55:
                eligible.append((distance, entry))
        for _, entry in sorted(eligible, key=lambda item: item[0])[:4]:
            layer = entry["layer"]
            coords = (entry["net"], *entry["start"], *entry["end"])
            existing = next((segment for segment in self.segs[layer] if segment[:5] == coords), None)
            if existing and self._isolated_power_via_blocker(entry, existing):
                spot = self._try_displace_via_blocker(entry, existing, net, anchor, bridge_layers, bridge_width, comp_segs_by_layer)
                if spot:
                    return spot
        return None

    def stitch_parallel_power_vias(self) -> dict[str, Any]:
        """Add parallel stitching vias beside under-capacity non-BGA POWER transitions."""
        res: dict[str, Any] = {"added_vias": 0, "skipped_bga": [], "skipped_congested": [], "by_rail": {}}
        if not self.power_widening or not self.allow_vias:
            return res

        def _via_max_current_a(drill_mm: float, temp_rise_c: float, barrel_mm: float = 0.025) -> float:
            # Matches _pipeline/power_integrity.py::via_max_current_a (IPC-2221 internal k=0.024).
            t = min(barrel_mm, 0.5 * drill_mm)
            area_mil2 = (math.pi * (drill_mm - t) * t) / (0.0254 * 0.0254)
            return 0.024 * (temp_rise_c**0.44) * (area_mil2**0.725)

        temp_rise = self.rules.power_temp_rise_c()
        one_new_cap = _via_max_current_a(self.via_drill, temp_rise)
        drill_by_xy = {
            (nv["net"], round(nv["at"][0] * 100), round(nv["at"][1] * 100)): float(nv.get("drill_mm") or self.via_drill)
            for nv in self.new_vias
        }
        pwr_nets = sorted({
            n for n, _, _, _ in self.vias
            if n and not is_gnd_name(n) and "POWER" in {c.upper() for c in self.rules.net_classes(n)}
        })
        for net in pwr_nets:
            req_i = self.rules.rail_current_a(net)
            if req_i is None or req_i <= 0.0:
                continue
            net_vias = [(vx, vy, drill_by_xy.get((net, round(vx * 100), round(vy * 100)), self.via_drill)) for vn, vx, vy, _ in self.vias if vn == net]
            comp_clusters, _ = self._via_layer_components(net, net_vias)
            bw = self.net_track_width(net)
            for cl, comp_segs_by_layer in comp_clusters:
                cap_a = sum(_via_max_current_a(d, temp_rise) for _, _, d in cl)
                if cap_a >= 0.96 * req_i:
                    continue
                if any(
                    any(bx0 - 0.5 <= vx <= bx1 + 0.5 and by0 - 0.5 <= vy <= by1 + 0.5 for bx0, by0, bx1, by1 in self.bga_bboxes)
                    or any(id(p) in self.vip_pad_ids and math.hypot(vx - p["x"], vy - p["y"]) <= 0.15 for p in self.pads)
                    for vx, vy, _ in cl
                ):
                    res["skipped_bga"].append({"net": net, "at_mm": [round(cl[0][0], 2), round(cl[0][1], 2)]})
                    continue
                needed = min(3 - len(cl), max(0, int(math.ceil(req_i / max(1e-6, one_new_cap))) - len(cl)))
                anchor_x, anchor_y, _ = cl[0]
                bridge_layers = sorted(comp_segs_by_layer.keys())
                added_here = 0
                anchors = [(vx, vy) for vx, vy, _ in cl]
                for _ in range(needed):
                    chosen: tuple[float, float, float, float, list[str]] | None = None
                    for ax, ay in anchors:
                        spot = self._find_parallel_via_spot(net, ax, ay, bridge_layers, bw, comp_segs_by_layer)
                        if spot is not None:
                            chosen = (ax, ay, spot[0], spot[1], spot[2])
                            break
                    if chosen is None:
                        for ax, ay in anchors:
                            spot = self._make_room_for_power_via(net, (ax, ay), bridge_layers, bw, comp_segs_by_layer)
                            if spot is not None:
                                chosen = (ax, ay, spot[0], spot[1], spot[2])
                                break
                    if chosen is None:
                        break
                    ax, ay, cx, cy, needed_bridges = chosen
                    via_layers = list(self._through_via_layers)
                    locked = self._should_lock(net, "power_parallel")
                    self._index_via(net, cx, cy, self.via_radius, layers=via_layers)
                    self.new_vias.append({
                        "net": net, "at": (cx, cy), "size_mm": self.via_size,
                        "drill_mm": self.via_drill, "layers": via_layers, "locked": locked, "role": "power_parallel",
                    })
                    for ly in needed_bridges:
                        seg = (net, ax, ay, cx, cy, 0.5 * bw)
                        self.segs[ly].append(seg)
                        self._index_seg(ly, seg)
                        comp_segs_by_layer.setdefault(ly, []).append((ax, ay, cx, cy))
                        self.new_segments.append({
                            "net": net, "layer": ly, "start": (ax, ay), "end": (cx, cy),
                            "width_mm": _rf(bw), "locked": locked, "role": "power_parallel",
                        })
                    self._rebuild_node_vecs_for_net(net)
                    anchors.append((cx, cy))
                    added_here += 1
                    res["added_vias"] += 1
                    res["by_rail"][net] = int(res["by_rail"].get(net, 0)) + 1
                if added_here < needed:
                    res["skipped_congested"].append({"net": net, "at_mm": [round(anchor_x, 2), round(anchor_y, 2)], "added": added_here, "needed": needed})
        return res

    def emit_to_pcb_ast(self) -> tuple[int, int]:
        """Prune ripped-up unlocked preloaded nodes and append newly created segments and vias to `self.pcb_root`."""
        if self._removed_pcb_nodes:
            removed_ids = {id(n) for n in self._removed_pcb_nodes}
            self.pcb_root[:] = [node for node in self.pcb_root if id(node) not in removed_ids]
        seg_count = 0
        via_count = 0
        for s in self.new_segments:
            if not _is_routable_net(s.get("net")):
                continue
            nid = self.name_to_id.get(s["net"], 0)
            self.pcb_root.append(
                make_segment_node(
                    s["start"],
                    s["end"],
                    s["width_mm"],
                    s["layer"],
                    nid,
                    locked=self._final_lock_flag(s["net"], s.get("role", "signal"), bool(s.get("locked", False))),
                )
            )
            seg_count += 1
        for v in self.new_vias:
            if not _is_routable_net(v.get("net")):
                continue
            nid = self.name_to_id.get(v["net"], 0)
            self.pcb_root.append(
                make_via_node(
                    v["at"],
                    v["size_mm"],
                    v["drill_mm"],
                    v["layers"],
                    nid,
                    locked=self._final_lock_flag(v["net"], v.get("role", "signal"), bool(v.get("locked", False))),
                )
            )
            via_count += 1
        return seg_count, via_count


def _route_diff_pair_item(
    router: BoardRouter,
    base: str,
    cfg: dict[str, Any],
    diff_reports_by_base: dict[str, dict[str, Any]],
) -> None:
    p_net, n_net = cfg["p_net"], cfg["n_net"]
    w_diff = cfg["width"]
    diff_layers = cfg["layers"]
    diff_allow_vias = cfg["diff_allow_vias"]
    pref_l = cfg["prefer_layer"]
    for dnet in (p_net, n_net):
        if len(router.net_pads.get(dnet) or ()) >= 2:
            router.precluster_intra_component_net(
                dnet, w_diff, diff_layers, allow_vias=diff_allow_vias, prefer_layer=pref_l, gnd_stitch=diff_allow_vias, role="diff",
            )
    router.route_diff_pair_coupled(
        p_net, n_net, w_diff, diff_layers, allow_vias=False, prefer_layer=pref_l, gnd_stitch=diff_allow_vias, fallback_vias=diff_allow_vias,
    )
    if len(router.net_pads.get(p_net) or ()) >= 2 or len(router.net_pads.get(n_net) or ()) >= 2:
        eq_res = router.equalize_diff_pair(p_net, n_net, max_skew_mm=router.diff_skew_limits.get(base, 0.5))
        eq_res["pair"] = base
        diff_reports_by_base[base] = eq_res


def _charge_pathfinder_history(aabbs, sig_layers, router, hist_step, endpoint_pts):
    for x0, y0, x1, y1 in aabbs:
        for ly in sig_layers:
            for gx in range(max(0, int(math.floor(x0 - router.origin_x))), min(int(math.ceil(router.board_w)), int(math.ceil(x1 - router.origin_x))) + 1):
                for gy in range(max(0, int(math.floor(y0 - router.origin_y))), min(int(math.ceil(router.board_h)), int(math.ceil(y1 - router.origin_y))) + 1):
                    router.history_cost[(ly, gx, gy)] = router.history_cost.get((ly, gx, gy), 0.0) + hist_step
    for ex, ey in endpoint_pts:
        x0, y0, x1, y1 = ex - 2.0, ey - 2.0, ex + 2.0, ey + 2.0
        for ly in sig_layers:
            for gx in range(max(0, int(math.floor(x0 - router.origin_x))), min(int(math.ceil(router.board_w)), int(math.ceil(x1 - router.origin_x))) + 1):
                for gy in range(max(0, int(math.floor(y0 - router.origin_y))), min(int(math.ceil(router.board_h)), int(math.ceil(y1 - router.origin_y))) + 1):
                    router.history_cost[(ly, gx, gy)] = router.history_cost.get((ly, gx, gy), 0.0) + 3.0 * hist_step


def _select_pathfinder_victims(
    router, aabbs, endpoint_pts, is_recovery_mode, seen_fnets, victim_cap, any_diff_failed, diff_route_cfg,
    net_route_cfg, *,
    lg_nets: set[str] | None = None,
    lg_prio_nets: set[str] | None = None,
    any_lg_failed: bool = False,
    any_lg_prio_failed: bool = False,
):
    def _rippable_item_for_net(snet: str) -> tuple[str, str] | None:
        if not snet or snet in seen_fnets:
            return None
        if lg_prio_nets and snet in lg_prio_nets and not any_lg_prio_failed:
            return None
        if lg_nets and snet in lg_nets and not any_lg_failed:
            return None
        item = ("diff", router.diff_net_to_pair[snet]) if snet in router.diff_net_to_pair else ("net", snet)
        if item[0] == "diff" and (not any_diff_failed or item[1] not in diff_route_cfg):
            return None
        if item[0] == "net" and snet not in net_route_cfg:
            return None
        return item

    def _is_item_rippable(it: tuple[str, str]) -> bool:
        if it[0] == "net":
            return router._is_net_rippable(it[1], allow_preloaded_unlocked=is_recovery_mode, allow_diff=True)
        return (
            router._is_net_rippable(diff_route_cfg[it[1]]["p_net"], allow_diff=True)
            or router._is_net_rippable(diff_route_cfg[it[1]]["n_net"], allow_diff=True)
        )

    victim_hits: dict[tuple[str, str], int] = defaultdict(int)
    aabb_hits: dict[tuple[str, str], int] = defaultdict(int)
    ep_min_dist: dict[tuple[int, tuple[str, str]], float] = {}
    for s in router.new_segments:
        if s.get("locked") or s.get("role", "signal") in ("fanout", "plane_via", "stitch", "belly"):
            continue
        item = _rippable_item_for_net(str(s.get("net") or ""))
        if item is None:
            continue
        sx1, sy1, sx2, sy2 = float(s["start"][0]), float(s["start"][1]), float(s["end"][0]), float(s["end"][1])
        if any(max(sx1, sx2) >= x0 and min(sx1, sx2) <= x1 and max(sy1, sy2) >= y0 and min(sy1, sy2) <= y1 for x0, y0, x1, y1 in aabbs):
            aabb_hits[item] += 1
        vx, vy = sx2 - sx1, sy2 - sy1
        len2 = vx * vx + vy * vy
        for ep_idx, (ex, ey) in enumerate(endpoint_pts):
            if ex < min(sx1, sx2) - 2.5 or ex > max(sx1, sx2) + 2.5 or ey < min(sy1, sy2) - 2.5 or ey > max(sy1, sy2) + 2.5:
                continue
            t = max(0.0, min(1.0, ((ex - sx1) * vx + (ey - sy1) * vy) / len2)) if len2 > 1e-9 else 0.0
            d_ep = math.hypot(ex - (sx1 + t * vx), ey - (sy1 + t * vy))
            if d_ep <= 2.5:
                prev_d = ep_min_dist.get((ep_idx, item))
                if prev_d is None or d_ep < prev_d:
                    ep_min_dist[(ep_idx, item)] = d_ep
    for v in router.new_vias:
        if v.get("locked") or v.get("role", "signal") in ("fanout", "plane_via", "stitch", "belly"):
            continue
        item = _rippable_item_for_net(str(v.get("net") or ""))
        if item is None:
            continue
        vat = v.get("at")
        if not vat:
            continue
        vx_pt, vy_pt = float(vat[0]), float(vat[1])
        if any(x0 <= vx_pt <= x1 and y0 <= vy_pt <= y1 for x0, y0, x1, y1 in aabbs):
            aabb_hits[item] += 1
        for ep_idx, (ex, ey) in enumerate(endpoint_pts):
            d_v = math.hypot(ex - vx_pt, ey - vy_pt)
            if d_v <= 2.5:
                prev_d = ep_min_dist.get((ep_idx, item))
                if prev_d is None or d_v < prev_d:
                    ep_min_dist[(ep_idx, item)] = d_v
    for it, cnt in aabb_hits.items():
        victim_hits[it] += min(12, cnt)
    for (_ep_idx, it), d_ep in ep_min_dist.items():
        victim_hits[it] += 80 if d_ep <= 1.2 else 35
    for ep_idx in range(len(endpoint_pts)):
        best_ep_it: tuple[str, str] | None = None
        best_ep_d = 1.500001
        for (k_ep, it), d_ep in ep_min_dist.items():
            if k_ep == ep_idx and d_ep < best_ep_d and _is_item_rippable(it):
                best_ep_d = d_ep
                best_ep_it = it
        if best_ep_it is not None:
            victim_hits[best_ep_it] += 100
    if is_recovery_mode:
        for ly in router.layers:
            for seg in router.segs[ly]:
                if id(seg) not in router._unlocked_preloaded_seg_nodes:
                    continue
                snet = str(seg[0] or "")
                if not snet or snet in seen_fnets or snet in router.diff_net_to_pair:
                    continue
                if any(max(seg[1], seg[3]) >= x0 and min(seg[1], seg[3]) <= x1 and max(seg[2], seg[4]) >= y0 and min(seg[2], seg[4]) <= y1 for x0, y0, x1, y1 in aabbs):
                    victim_hits[("net", snet)] += 1
    victims = [
        it for it, _ in sorted(victim_hits.items(), key=lambda kv: (-kv[1], kv[0]))
        if _is_item_rippable(it)
    ][:victim_cap]
    return victims


def _single_reroute_config_factory(net_route_cfg, rules, router, sig_layers, default_layer):
    def _ensure_single_cfg(net_name: str) -> dict[str, Any]:
        if net_name in net_route_cfg:
            return net_route_cfg[net_name]
        ncs_u = {c.upper() for c in rules.net_classes(net_name)}
        w_n = router.net_track_width(net_name)
        if "POWER" in ncs_u or is_gnd_name(net_name):
            in_ly = [str(pr["layer"]) for pr in (router.pours_by_net.get(net_name) or ()) if pr.get("layer") in router.plane_layers]
            cfg_n = {
                "width": w_n,
                "layers": (in_ly + [ly for ly in sig_layers if ly not in in_ly]) if (in_ly and router.allow_vias) else sig_layers,
                "allow_vias": router.allow_vias,
                "prefer_layer": in_ly[0] if (in_ly and router.allow_vias) else default_layer,
                "gnd_stitch": False,
                "fallback_vias": router.allow_vias,
                "role": "power",
            }
        else:
            is_hs_n = (net_name in router.hs_nets) or bool(ncs_u & {"SPI", "HS_CLK", "RF_50"})
            pref_n = "B.Cu" if ("SPI" in ncs_u and "B.Cu" in sig_layers and router.allow_vias and len(sig_layers) > 1) else default_layer
            cfg_n = {
                "width": w_n,
                "layers": sig_layers,
                "allow_vias": router.allow_vias,
                "prefer_layer": pref_n,
                "gnd_stitch": is_hs_n,
                "fallback_vias": router.allow_vias,
                "role": "hs" if is_hs_n else "signal",
            }
        net_route_cfg[net_name] = cfg_n
        return cfg_n
    return _ensure_single_cfg


def _pathfinder_failure_regions(router, diff_route_cfg, net_route_cfg):
    failed_items: list[tuple[str, str]] = []
    seen_items: set[tuple[str, str]] = set()
    seen_fnets: set[str] = set()
    aabbs: list[tuple[float, float, float, float]] = []
    endpoint_pts: list[tuple[float, float]] = []
    for fc in router.failed_connections:
        fn = str(fc.get("net") or "")
        if fn in router.diff_net_to_pair:
            base = router.diff_net_to_pair[fn]
            key = ("diff", base)
            if base in diff_route_cfg and key not in seen_items:
                seen_items.add(key)
                failed_items.append(key)
                seen_fnets.update((diff_route_cfg[base]["p_net"], diff_route_cfg[base]["n_net"]))
        elif fn in net_route_cfg:
            key = ("net", fn)
            if key not in seen_items:
                seen_items.add(key)
                failed_items.append(key)
                seen_fnets.add(fn)
        fxy, txy = fc.get("from_xy"), fc.get("to_xy")
        if fxy:
            endpoint_pts.append((float(fxy[0]), float(fxy[1])))
        if txy:
            endpoint_pts.append((float(txy[0]), float(txy[1])))
        if fxy and txy:
            aabbs.append((min(float(fxy[0]), float(txy[0])) - 3.0, min(float(fxy[1]), float(txy[1])) - 3.0,
                          max(float(fxy[0]), float(txy[0])) + 3.0, max(float(fxy[1]), float(txy[1])) + 3.0))
    return failed_items, seen_fnets, aabbs, endpoint_pts


def _reroute_pathfinder_selection(
    failed_items, victims, diff_route_cfg, router, _ensure_single_cfg, is_recovery_mode, diff_reports_by_base,
    net_route_cfg, *,
    lg_nets: set[str] | None = None,
    lg_prio_nets: set[str] | None = None,
):
    def _rr_key(it: tuple[str, str]) -> int:
        if it[0] == "diff":
            return 0
        if lg_prio_nets and it[1] in lg_prio_nets:
            return 1
        if lg_nets and it[1] in lg_nets:
            return 2
        return 3

    reroute_order = sorted(failed_items + victims, key=_rr_key)
    for kind, name in reroute_order:
        if kind == "diff":
            dcfg = diff_route_cfg[name]
            router._rip_up_net(dcfg["p_net"])
            router._rip_up_net(dcfg["n_net"])
        else:
            _ensure_single_cfg(name)
            router._rip_up_net(name, allow_preloaded_unlocked=is_recovery_mode)
    router.failed_connections = []
    if is_recovery_mode:
        reroute_nets = {name for kind, name in reroute_order if kind == "net"}
        if reroute_nets:
            router.fanout_residual_fine_pitch_belly_pins(reroute_nets)
            router.flush_pending_stitch_vias()
    for kind, name in reroute_order:
        if kind == "diff":
            _route_diff_pair_item(router, name, diff_route_cfg[name], diff_reports_by_base)
        else:
            router.route_net_mst(name, **net_route_cfg[name])
    router.flush_pending_stitch_vias()


def _run_pathfinder_reroute(
    router: BoardRouter,
    rules: RoutingRules,
    sig_layers: list[str],
    default_layer: str,
    net_route_cfg: dict[str, dict[str, Any]],
    diff_route_cfg: dict[str, dict[str, Any]],
    diff_reports_by_base: dict[str, dict[str, Any]],
    *,
    is_recovery_mode: bool,
    hparams: RoutingHyperParams | None = None,
    lock_cls_set: set[str] | None = None,
) -> tuple[int, int]:
    """Run up to 4 PathFinder rip-up & reroute rounds supporting both single-ended nets and differential pairs."""
    init_failed = len(router.failed_connections)
    init_failed_nets = {str(fc.get("net") or "") for fc in router.failed_connections}
    eff_lock_cls = lock_cls_set or set()
    init_qkey = _routing_quality_key(router, rules, eff_lock_cls, diff_route_cfg)
    best_qkey = init_qkey
    best_failed = init_failed
    best_snap = router._snapshot_router_state()
    best_diff_reports = dict(diff_reports_by_base)
    ripup_rounds = 0
    rr_t0 = time.monotonic()
    prev_max_exp = router.max_expansions_override
    prev_hparams = router.hparams
    if not router.allow_vias and float(prev_hparams.heuristic_weight) > 1.05:
        router.hparams = replace(prev_hparams, heuristic_weight=1.05)
    is_ufp_ml = router.has_ultra_fine_pitch and len(router.layers) >= 2
    hist_step = float((hparams or router.hparams).history_cost_step)
    lg_all, lg_prio = _router_length_group_nets(router)

    _ensure_single_cfg = _single_reroute_config_factory(net_route_cfg, rules, router, sig_layers, default_layer)

    prev_round_failed = init_failed
    allow_deep_rec = is_recovery_mode and (prev_max_exp or 0) >= 30000 and len(init_failed_nets) <= 4
    max_rounds = (3 if allow_deep_rec else 2) if is_recovery_mode else 4
    rr_budget_sec = (45.0 if allow_deep_rec else 20.0) if is_recovery_mode else 75.0
    try:
        for rr_round in range(1, max_rounds + 1):
            if not router.failed_connections or (time.monotonic() - rr_t0) > rr_budget_sec:
                break
            ripup_rounds = rr_round
            failed_items, seen_fnets, aabbs, endpoint_pts = _pathfinder_failure_regions(
                router, diff_route_cfg, net_route_cfg,
            )
            if not failed_items:
                break
            any_diff_failed = any(k == "diff" for k, _ in failed_items)
            any_lg_failed = any(k == "net" and n in lg_all for k, n in failed_items)
            any_lg_prio_failed = any(k == "net" and n in lg_prio for k, n in failed_items)
            congested_rr = len(failed_items) > 8
            if is_recovery_mode:
                router.max_expansions_override = prev_max_exp if prev_max_exp is not None else 15000
            elif is_ufp_ml:
                round_cap = (
                    (15000, 40000, 80000)[min(rr_round - 1, 2)]
                    if congested_rr
                    else (40000, 65000, 80000)[min(rr_round - 1, 2)]
                )
                router.max_expansions_override = max(prev_max_exp or 0, round_cap)
            else:
                router.max_expansions_override = max(prev_max_exp or 0, 12000)
            victim_cap = 4 if congested_rr else 8
            _charge_pathfinder_history(aabbs, sig_layers, router, hist_step, endpoint_pts)
            victims = _select_pathfinder_victims(
                router, aabbs, endpoint_pts, is_recovery_mode, seen_fnets, victim_cap, any_diff_failed,
                diff_route_cfg, net_route_cfg,
                lg_nets=lg_all, lg_prio_nets=lg_prio,
                any_lg_failed=any_lg_failed, any_lg_prio_failed=any_lg_prio_failed,
            )
            if not victims and rr_round > 1:
                break
            _reroute_pathfinder_selection(
                failed_items, victims, diff_route_cfg, router, _ensure_single_cfg, is_recovery_mode,
                diff_reports_by_base, net_route_cfg,
                lg_nets=lg_all, lg_prio_nets=lg_prio,
            )
            cur_failed = len(router.failed_connections)
            cur_failed_nets = {str(fc.get("net") or "") for fc in router.failed_connections}
            if is_recovery_mode:
                if cur_failed < best_failed and cur_failed_nets <= init_failed_nets:
                    best_failed = cur_failed
                    best_snap = router._snapshot_router_state()
                    best_diff_reports = dict(diff_reports_by_base)
            else:
                cur_qkey = _routing_quality_key(router, rules, eff_lock_cls, diff_route_cfg)
                if cur_qkey > best_qkey:
                    best_qkey = cur_qkey
                    best_failed = cur_failed
                    best_snap = router._snapshot_router_state()
                    best_diff_reports = dict(diff_reports_by_base)
            if cur_failed == 0:
                break
            if ((is_recovery_mode and (not allow_deep_rec or rr_round >= 2)) or (congested_rr and rr_round >= 2)) and cur_failed >= prev_round_failed:
                break
            prev_round_failed = cur_failed
        if is_recovery_mode:
            end_failed_nets = {str(fc.get("net") or "") for fc in router.failed_connections}
            if len(router.failed_connections) > best_failed or not (end_failed_nets <= init_failed_nets):
                router._restore_router_state(best_snap)
                diff_reports_by_base.clear()
                diff_reports_by_base.update(best_diff_reports)
        else:
            end_qkey = _routing_quality_key(router, rules, eff_lock_cls, diff_route_cfg)
            if end_qkey < best_qkey:
                router._restore_router_state(best_snap)
                diff_reports_by_base.clear()
                diff_reports_by_base.update(best_diff_reports)
    finally:
        router.max_expansions_override = prev_max_exp
        router.hparams = prev_hparams
    return ripup_rounds, max(0, init_failed - len(router.failed_connections))


def _net_hpwl(pads: list[dict[str, Any]]) -> float:
    if len(pads) < 2:
        return 0.0
    xs = [float(p["x"]) for p in pads]
    ys = [float(p["y"]) for p in pads]
    return (max(xs) - min(xs)) + (max(ys) - min(ys))


def _route_rf_and_clock_nets(
    rf_clk_nets, critical_only, _net_in_lock, router, rules, default_layer, sig_layers, net_route_cfg,
):
    # Tier 1: RF_50 & HS_CLK
    routed_rf_clk: list[str] = []
    deferred_rf_clk: list[str] = []
    for net in rf_clk_nets:
        if critical_only and not _net_in_lock(net):
            deferred_rf_clk.append(net)
            continue
        routed_rf_clk.append(net)
        w = router.net_track_width(net)
        is_rf = "RF_50" in {c.upper() for c in rules.net_classes(net)}
        cfg = {
            "width": w,
            "layers": [default_layer] if (is_rf or not router.allow_vias) else sig_layers,
            "allow_vias": (not is_rf) and router.allow_vias,
            "prefer_layer": default_layer,
            "gnd_stitch": True,
            "fallback_vias": (not is_rf) and router.allow_vias,
            "role": "hs",
        }
        net_route_cfg[net] = cfg
        router.route_net_mst(net, **cfg)
    router.flush_pending_stitch_vias()
    return routed_rf_clk, deferred_rf_clk


def _route_diff_tier(
    router, default_layer, sig_layers, diff_reports_by_base, diff_route_cfg, target_nets, critical_only,
    lock_cls_set, diff_nets_routed, prio_set, _pair_in_lock, deferred_diff,
):
    # Tier 2: Ordered differential-pair bundles + remaining pairs + meander equalization
    if __package__ == "scripts._routing":
        from .fine_pitch import route_diff_pair_bundles
    else:
        from _routing.fine_pitch import route_diff_pair_bundles
    bundle_res = route_diff_pair_bundles(
        router, default_layer, sig_layers, diff_reports_by_base, diff_route_cfg,
        target_nets=target_nets, critical_only=critical_only, lock_cls_set=lock_cls_set,
    )
    bundle_bases = bundle_res["routed_bases"]
    diff_nets_routed.extend(
        dn for dn in bundle_res["routed_nets"] if len(router.net_pads.get(dn) or ()) >= 2
    )
    for base, sides in sorted(router.diff_pairs.items()):
        if base in prio_set or base in bundle_bases:
            continue
        p_net, n_net = sides["P"], sides["N"]
        if target_nets is not None and p_net not in target_nets and n_net not in target_nets:
            continue
        if critical_only and not _pair_in_lock(p_net, n_net):
            for dnet in (p_net, n_net):
                if len(router.net_pads.get(dnet) or ()) >= 2:
                    deferred_diff.append(dnet)
            continue
        w_diff = max(router.net_track_width(p_net), router.net_track_width(n_net))
        diff_allow_vias = router.allow_vias and (not router.forbid_diff_vias)
        for dnet in (p_net, n_net):
            if len(router.net_pads.get(dnet) or ()) >= 2:
                diff_nets_routed.append(dnet)
        d_cfg = {
            "p_net": p_net, "n_net": n_net, "width": w_diff,
            "layers": [default_layer] if router.allow_vias else sig_layers,
            "diff_allow_vias": diff_allow_vias, "prefer_layer": default_layer,
        }
        diff_route_cfg[base] = d_cfg
        _route_diff_pair_item(router, base, d_cfg, diff_reports_by_base)
    router.flush_pending_stitch_vias()
    return bundle_res


def _route_signal_and_supply_tiers(
    spi_nets, critical_only, _net_in_lock, router, sig_layers, default_layer, net_route_cfg, low_speed_nets,
    power_nets, gnd_nets, target_nets, lock_cls_set,
):
    # Tier 3: SPI / remaining high-speed nets
    routed_spi: list[str] = []
    deferred_spi: list[str] = []
    for net in spi_nets:
        if critical_only and not _net_in_lock(net):
            deferred_spi.append(net)
            continue
        routed_spi.append(net)
        w = router.net_track_width(net)
        pref = "B.Cu" if ("B.Cu" in sig_layers and router.allow_vias and len(sig_layers) > 1) else default_layer
        cfg = {
            "width": w, "layers": sig_layers, "allow_vias": router.allow_vias,
            "prefer_layer": pref, "gnd_stitch": True, "fallback_vias": router.allow_vias, "role": "hs",
        }
        net_route_cfg[net] = cfg
        router.route_net_mst(net, **cfg)
    router.flush_pending_stitch_vias()

    # Tier 4: General low-speed signals
    hs_low_routed: list[str] = []
    deferred_low: list[str] = []
    for net in low_speed_nets:
        is_hs = net in router.hs_nets
        if critical_only:
            if not _net_in_lock(net):
                deferred_low.append(net)
                continue
            hs_low_routed.append(net)
        elif is_hs:
            hs_low_routed.append(net)
        w = router.net_track_width(net)
        cfg = {
            "width": w, "layers": sig_layers, "allow_vias": router.allow_vias,
            "prefer_layer": default_layer, "gnd_stitch": is_hs, "fallback_vias": router.allow_vias,
            "role": "hs" if is_hs else "signal",
        }
        net_route_cfg[net] = cfg
        router.route_net_mst(net, **cfg)
    router.flush_pending_stitch_vias()

    # Tier 5: Non-plane power & GND
    deferred_power: list[str] = []
    for net in power_nets + gnd_nets:
        if (target_nets is None) and (net in router.plane_nets_via_only):
            continue
        if critical_only and "POWER" not in lock_cls_set:
            deferred_power.append(net)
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
        cfg = {
            "width": w, "layers": route_layers, "allow_vias": router.allow_vias,
            "prefer_layer": pref_l, "gnd_stitch": False, "fallback_vias": router.allow_vias, "role": "power",
        }
        net_route_cfg[net] = cfg
        router.route_net_mst(net, **cfg)
    return routed_spi, deferred_spi, hs_low_routed, deferred_low, deferred_power


def _execute_routing_tiers(
    router: BoardRouter,
    rules: RoutingRules,
    sig_layers: list[str],
    default_layer: str,
    rf_clk_nets: list[str],
    spi_nets: list[str],
    low_speed_nets: list[str],
    power_nets: list[str],
    gnd_nets: list[str],
    *,
    target_nets: set[str] | None,
    critical_only: bool,
    lock_cls_set: set[str],
    priority_diff_bases: list[str] | None = None,
) -> dict[str, Any]:
    """Execute Tiers 1-5 routing, optionally elevating selected diff pairs ahead of Tier 1."""
    def _net_in_lock(net_name: str) -> bool:
        return bool({c.upper() for c in rules.net_classes(net_name)} & lock_cls_set)

    def _pair_in_lock(p_name: str, n_name: str) -> bool:
        if "DIFF_PAIR" in lock_cls_set:
            return True
        p_ncs = {c.upper() for c in rules.net_classes(p_name)}
        n_ncs = {c.upper() for c in rules.net_classes(n_name)}
        return bool((p_ncs | n_ncs) & lock_cls_set)

    net_route_cfg: dict[str, dict[str, Any]] = {}
    diff_reports_by_base: dict[str, dict[str, Any]] = {}
    diff_route_cfg: dict[str, dict[str, Any]] = {}
    diff_nets_routed: list[str] = []
    deferred_diff: list[str] = []

    prio_set = set(priority_diff_bases or ())
    if prio_set:
        for base in priority_diff_bases or ():
            sides = router.diff_pairs.get(base)
            if not sides:
                continue
            p_net, n_net = sides["P"], sides["N"]
            if target_nets is not None and p_net not in target_nets and n_net not in target_nets:
                continue
            if critical_only and not _pair_in_lock(p_net, n_net):
                continue
            w_diff = max(router.net_track_width(p_net), router.net_track_width(n_net))
            diff_allow_vias = router.allow_vias and (not router.forbid_diff_vias)
            for dnet in (p_net, n_net):
                if len(router.net_pads.get(dnet) or ()) >= 2:
                    diff_nets_routed.append(dnet)
            d_cfg = {
                "p_net": p_net, "n_net": n_net, "width": w_diff,
                "layers": [default_layer] if router.allow_vias else sig_layers,
                "diff_allow_vias": diff_allow_vias, "prefer_layer": default_layer,
            }
            diff_route_cfg[base] = d_cfg
            _route_diff_pair_item(router, base, d_cfg, diff_reports_by_base)
        router.flush_pending_stitch_vias()

    routed_rf_clk, deferred_rf_clk = _route_rf_and_clock_nets(
        rf_clk_nets, critical_only, _net_in_lock, router, rules, default_layer, sig_layers, net_route_cfg,
    )

    bundle_res = _route_diff_tier(
        router, default_layer, sig_layers, diff_reports_by_base, diff_route_cfg, target_nets, critical_only,
        lock_cls_set, diff_nets_routed, prio_set, _pair_in_lock, deferred_diff,
    )

    routed_spi, deferred_spi, hs_low_routed, deferred_low, deferred_power = _route_signal_and_supply_tiers(
        spi_nets, critical_only, _net_in_lock, router, sig_layers, default_layer, net_route_cfg, low_speed_nets,
        power_nets, gnd_nets, target_nets, lock_cls_set,
    )

    return {
        "net_route_cfg": net_route_cfg,
        "diff_reports_by_base": diff_reports_by_base,
        "diff_route_cfg": diff_route_cfg,
        "diff_bundles": bundle_res["bundles"],
        "routed_rf_clk": routed_rf_clk,
        "deferred_rf_clk": deferred_rf_clk,
        "diff_nets_routed": diff_nets_routed,
        "deferred_diff": deferred_diff,
        "routed_spi": routed_spi,
        "deferred_spi": deferred_spi,
        "hs_low_routed": hs_low_routed,
        "deferred_low": deferred_low,
        "deferred_power": deferred_power,
    }


def _routing_quality_key(
    router: BoardRouter,
    rules: RoutingRules,
    lock_cls_set: set[str],
    diff_route_cfg: dict[str, dict[str, Any]],
    candidate_nets: list[str] | set[str] | None = None,
) -> tuple[int, int, int]:
    """Return monotonic quality key `(complete_diff_pairs, complete_critical_nets, -failed_count)`."""
    failed_nets = {str(fc.get("net") or "") for fc in router.failed_connections}
    complete_diff_pairs = 0
    for dcfg in diff_route_cfg.values():
        pn, nn = dcfg["p_net"], dcfg["n_net"]
        pads_p = list(router.net_pads.get(pn) or ())
        pads_n = list(router.net_pads.get(nn) or ())
        if len(pads_p) < 2 or len(pads_n) < 2:
            continue
        if pn in failed_nets or nn in failed_nets:
            continue
        if len(router._net_connected_islands(pn, pads_p)) <= 1 and len(router._net_connected_islands(nn, pads_n)) <= 1:
            complete_diff_pairs += 1

    crit_classes = lock_cls_set | {"RF_50", "HS_CLK", "SPI"}
    diff_nets = set(router.diff_net_to_pair.keys())
    complete_critical_nets = 0
    for net_name in (candidate_nets if candidate_nets is not None else router.net_pads.keys()):
        if net_name in diff_nets or net_name in failed_nets:
            continue
        pads = list(router.net_pads.get(net_name) or ())
        if len(pads) < 2:
            continue
        ncs = {c.upper() for c in rules.net_classes(net_name)}
        if not (ncs & crit_classes or net_name in router.hs_nets):
            continue
        if len(router._net_connected_islands(net_name, pads)) <= 1:
            complete_critical_nets += 1

    return (complete_diff_pairs, complete_critical_nets, -len(router.failed_connections))


def _prepare_package_fanout(is_recovery_mode, router, contract, target_nets):
    bga_report: dict[str, Any] = {
        "detected": [], "unsupported": [], "power_vias": 0, "signal_vias": 0,
        "vip_vias": 0, "escaped_inner_signals": 0, "warnings": [],
    }
    if not is_recovery_mode:
        router.run_close_pad_deduplication(threshold_mm=0.15)
        r_cfg = (contract or {}).get("routing") if isinstance((contract or {}).get("routing"), dict) else {}
        bga_cfg = r_cfg.get("bga") if isinstance(r_cfg.get("bga"), dict) else {}
        astar_sub = r_cfg.get("astar") if isinstance(r_cfg.get("astar"), dict) else {}
        if bga_cfg.get("enable", True):
            if __package__ == "scripts._routing":
                from .bga_fanout import fanout_bga_packages
            else:
                from _routing.bga_fanout import fanout_bga_packages
            enable_vip = bool(bga_cfg.get("enable_vip") or astar_sub.get("enable_vip"))
            bga_report = fanout_bga_packages(router, enable_vip=enable_vip)
        if __package__ == "scripts._routing":
            from .fine_pitch import fanout_interleaved_connector_gnd_inward
        else:
            from _routing.fine_pitch import fanout_interleaved_connector_gnd_inward
        fanout_interleaved_connector_gnd_inward(router)
        router.drop_plane_vias()
        router.fanout_belly_power_pads()
        router.fanout_fine_pitch_power_neckdown()
        router.fanout_hs_adjacent_power_pads()
    else:
        router.fanout_fine_pitch_power_neckdown(only_nets=target_nets)
        router.fanout_hs_adjacent_power_pads(only_nets=target_nets)
        router.fanout_residual_fine_pitch_belly_pins(target_nets)
        router.flush_pending_stitch_vias()
    return bga_report


def _canonicalize_meander_seg(
    x1: float, y1: float, x2: float, y2: float,
) -> tuple[float, float, float, float, bool]:
    """Orient segment consistently so parallel meanders bulge in the same world direction."""
    flip = (x1 < x2 - 1e-4) if abs(x2 - x1) >= abs(y2 - y1) else (y1 > y2 + 1e-4)
    return (x2, y2, x1, y1, True) if flip else (x1, y1, x2, y2, False)


def _router_length_group_nets(router: BoardRouter) -> tuple[set[str], set[str]]:
    """Return `(all_lg_nets, prio_lg_nets)` where `prio_lg_nets` includes reference nets and `_P`/`_N` complements."""
    all_lg: set[str] = set()
    prio_lg: set[str] = set()
    for lg in ((router.contract or {}).get("length_groups") or ()):
        if not isinstance(lg, dict):
            continue
        ref_n = str(lg.get("reference_net") or "").strip()
        members = {str(m or "").strip() for m in (lg.get("members") or ()) if str(m or "").strip()}
        if ref_n:
            all_lg.add(ref_n)
            prio_lg.add(ref_n)
            for sfx, opp in (("_P", "_N"), ("_N", "_P"), ("+", "-"), ("-", "+")):
                if ref_n.endswith(sfx):
                    comp = ref_n[: -len(sfx)] + opp
                    if comp in members:
                        prio_lg.add(comp)
                    break
        all_lg.update(members)
    return all_lg, prio_lg


def _classify_routing_tiers(target_nets, router, rules):
    # Classify nets into ordered routing tiers
    rf_clk_nets: list[str] = []
    spi_nets: list[str] = []
    low_speed_nets: list[str] = []
    power_nets: list[str] = []
    gnd_nets: list[str] = []

    candidate_nets = sorted(target_nets) if target_nets is not None else sorted(router.net_pads.keys())
    diff_nets_set = set(router.diff_net_to_pair.keys())
    length_group_nets, _ = _router_length_group_nets(router)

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
        elif "SPI" in ncs or net in length_group_nets:
            spi_nets.append(net)
        else:
            low_speed_nets.append(net)

    def _avg_y(net_name: str) -> float:
        ancs = router.bga_escape_anchors.get(net_name) or ()
        if ancs:
            return sum(float(ay) for _, _, ay in ancs) / len(ancs)
        pads = router.net_pads.get(net_name) or ()
        return (sum(float(p["y"]) for p in pads) / len(pads)) if pads else 0.0

    def _dense_bga_y(net_name: str) -> float:
        ancs = router.bga_escape_anchors.get(net_name) or ()
        if ancs and router.bga_bboxes:
            mbx0, mby0, mbx1, mby1 = max(
                router.bga_bboxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1])
            )
            mcx, mcy = 0.5 * (mbx0 + mbx1), 0.5 * (mby0 + mby1)
            return float(min(ancs, key=lambda a: math.hypot(a[1] - mcx, a[2] - mcy))[2])
        return _avg_y(net_name)

    def _is_bga2bga(net_name: str) -> bool:
        return len(router.bga_escape_anchors.get(net_name) or ()) >= 2

    def _is_bga_local(net_name: str) -> bool:
        return (
            len(router.bga_escape_anchors.get(net_name) or ()) == 1
            and _net_hpwl(router.net_pads[net_name]) <= 24.0
        )

    def _is_fcu_b2b(net_name: str) -> bool:
        ancs = router.bga_escape_anchors.get(net_name) or ()
        return len(ancs) >= 2 and all(ly == "F.Cu" for ly, _, _ in ancs)

    bga_cy = (
        sum(0.5 * (by0 + by1) for _, by0, _, by1 in router.bga_bboxes) / len(router.bga_bboxes)
        if router.bga_bboxes
        else 0.0
    )
    spi_nets.sort(
        key=lambda n: (
            0 if n not in length_group_nets else 1,
            -round(_dense_bga_y(n), 2) if n in length_group_nets else 0.0,
            -round(_avg_y(n), 2) if n in length_group_nets else 0.0,
            _net_hpwl(router.net_pads[n]),
            n,
        )
    )
    low_speed_nets.sort(
        key=lambda n: (
            0 if _is_fcu_b2b(n) else (1 if _is_bga_local(n) else (2 if _is_bga2bga(n) else 3)),
            round(abs(_dense_bga_y(n) - bga_cy), 2) if _is_bga2bga(n) else 0.0,
            round(_dense_bga_y(n), 2) if _is_bga2bga(n) else 0.0,
            _net_hpwl(router.net_pads[n]),
            n,
        )
    )
    return rf_clk_nets, spi_nets, low_speed_nets, power_nets, gnd_nets, candidate_nets, diff_nets_set


def _route_tiers_with_priority_retry(
    is_recovery_mode, router, rules, sig_layers, default_layer, rf_clk_nets, spi_nets, low_speed_nets, power_nets,
    gnd_nets, target_nets, critical_only, lock_cls_set, candidate_nets,
):
    stage1_init_snap = router._snapshot_router_state() if (not is_recovery_mode) else None
    stage1_init_history = dict(router.history_cost) if stage1_init_snap is not None else {}

    tier_res = _execute_routing_tiers(
        router, rules, sig_layers, default_layer,
        rf_clk_nets, spi_nets, low_speed_nets, power_nets, gnd_nets,
        target_nets=target_nets, critical_only=critical_only, lock_cls_set=lock_cls_set,
    )
    net_route_cfg = tier_res["net_route_cfg"]
    diff_reports_by_base = tier_res["diff_reports_by_base"]
    diff_route_cfg = tier_res["diff_route_cfg"]


    # 3-round Negotiated Rip-up & Reroute (PathFinder-lite) for both full A* and Stage 1 critical_only=True
    ripup_rounds = 0
    ripup_recovered = 0
    if router.failed_connections:
        ripup_rounds, ripup_recovered = _run_pathfinder_reroute(
            router, rules, sig_layers, default_layer, net_route_cfg, diff_route_cfg, diff_reports_by_base,
            is_recovery_mode=is_recovery_mode, hparams=router.hparams, lock_cls_set=lock_cls_set,
        )

    # Monotonic Best-of priority retry: roll back and try failed diff pair(s) first, accepting ONLY strictly better scores
    retried_diff_pairs: list[str] = []
    diff_priority_retry_accepted = False
    if (not is_recovery_mode) and stage1_init_snap is not None and router.failed_connections:
        failed_nets_mid = {str(fc.get("net") or "") for fc in router.failed_connections}
        failed_diff_bases = sorted(
            b for b, dcfg in diff_route_cfg.items()
            if dcfg["p_net"] in failed_nets_mid or dcfg["n_net"] in failed_nets_mid
        )
        failed_diff_nets = {
            diff_route_cfg[b][side]
            for b in failed_diff_bases
            for side in ("p_net", "n_net")
        }
        if failed_diff_bases and len(failed_nets_mid - failed_diff_nets) < 5:
            retried_diff_pairs = list(failed_diff_bases)
            pre_retry_snap = router._snapshot_router_state()
            pre_retry_history = dict(router.history_cost)
            pre_retry_tier_res = tier_res
            pre_retry_diff_reports = dict(diff_reports_by_base)
            pre_key = _routing_quality_key(router, rules, lock_cls_set, diff_route_cfg, candidate_nets)

            router._restore_router_state(stage1_init_snap)
            router.history_cost = dict(stage1_init_history)
            tier_res_retry = _execute_routing_tiers(
                router, rules, sig_layers, default_layer,
                rf_clk_nets, spi_nets, low_speed_nets, power_nets, gnd_nets,
                target_nets=target_nets, critical_only=critical_only, lock_cls_set=lock_cls_set,
                priority_diff_bases=failed_diff_bases,
            )
            r2, rec2 = 0, 0
            if router.failed_connections:
                r2, rec2 = _run_pathfinder_reroute(
                    router, rules, sig_layers, default_layer,
                    tier_res_retry["net_route_cfg"], tier_res_retry["diff_route_cfg"],
                    tier_res_retry["diff_reports_by_base"],
                    is_recovery_mode=is_recovery_mode, hparams=router.hparams, lock_cls_set=lock_cls_set,
                )
            post_key = _routing_quality_key(
                router, rules, lock_cls_set, tier_res_retry["diff_route_cfg"], candidate_nets
            )
            if post_key > pre_key:
                diff_priority_retry_accepted = True
                tier_res = tier_res_retry

                ripup_rounds += r2
                ripup_recovered += rec2
            else:
                router._restore_router_state(pre_retry_snap)
                router.history_cost = pre_retry_history
                tier_res = pre_retry_tier_res
                tier_res["diff_reports_by_base"] = pre_retry_diff_reports
    return tier_res, ripup_rounds, ripup_recovered, retried_diff_pairs, diff_priority_retry_accepted


def _escape_residual_nets(critical_only, router, default_layer, diff_nets_set, net_route_cfg, rules):
    residual_2via_escaped_nets: list[str] = []
    if (not critical_only) and router.allow_vias and len(router.signal_layers) >= 2 and router.failed_connections:
        alt_escape_layer = (
            "B.Cu"
            if ("B.Cu" in router.signal_layers and default_layer != "B.Cu")
            else next((ly for ly in router.signal_layers if ly != default_layer), router.signal_layers[-1])
        )
        res_single_nets = sorted(
            {str(fc.get("net") or "") for fc in router.failed_connections}
            - diff_nets_set
            - router.plane_nets_via_only
            - {""}
        )
        res_single_nets = [
            rn for rn in res_single_nets
            if "RF_50" not in {c.upper() for c in rules.net_classes(rn)}
        ]
        if 1 <= len(res_single_nets) <= 6:
            for rn in res_single_nets:
                rcfg = net_route_cfg.get(rn) or {}
                rw = float(rcfg.get("width") or router.net_track_width(rn))
                rrole = str(rcfg.get("role") or ("hs" if rn in router.hs_nets else "signal"))
                if router.route_residual_2via_escape(rn, rw, alt_layer=alt_escape_layer, gnd_stitch=True, role=rrole):
                    residual_2via_escaped_nets.append(rn)
        if router.allow_in2_short_routing and router.failed_connections:
            rem_nets = sorted(
                {str(fc.get("net") or "") for fc in router.failed_connections}
                - diff_nets_set
                - router.plane_nets_via_only
                - {""}
            )
            for rn in rem_nets:
                rcfg = net_route_cfg.get(rn) or {}
                rw = float(rcfg.get("width") or router.net_track_width(rn))
                router.try_in2_short_route(rn, rw, list(router.signal_layers), default_layer)
    return residual_2via_escaped_nets


def _release_incomplete_pairs(
    critical_only, is_recovery_mode, router, diff_route_cfg, diff_reports_by_base, diff_nets_routed, deferred_diff,
):
    # In Stage 1 (critical_only=True), never half-lock a partially failed differential pair; rip both sides for FreeRouting
    released_diff_pairs: list[str] = []
    if critical_only and not is_recovery_mode and router.failed_connections:
        failed_nets_post = {str(fc.get("net") or "") for fc in router.failed_connections}
        released_nets: set[str] = set()
        for base, dcfg in sorted(diff_route_cfg.items()):
            p_net, n_net = dcfg["p_net"], dcfg["n_net"]
            if p_net in failed_nets_post or n_net in failed_nets_post:
                router._rip_up_net(p_net)
                router._rip_up_net(n_net)
                diff_reports_by_base.pop(base, None)
                released_diff_pairs.append(base)
                released_nets.update((p_net, n_net))
        if released_nets:
            diff_nets_routed = [dn for dn in diff_nets_routed if dn not in released_nets]
            for dn in sorted(released_nets):
                if len(router.net_pads.get(dn) or ()) >= 2 and dn not in deferred_diff:
                    deferred_diff.append(dn)
            router.failed_connections = [
                fc for fc in router.failed_connections if str(fc.get("net") or "") not in released_nets
            ]
    return released_diff_pairs, diff_nets_routed


def _finish_copper_and_emit(
    critical_only, is_recovery_mode, deferred_rf_clk, deferred_spi, deferred_low, diff_nets_set, router,
):
    # Post-Stage-1 parity-1 cross-layer pre-fanout (soft-unlocked for FreeRouting; no locked outward stubs for parity-0)
    hc_prefanout_cnt = 0
    if critical_only and not is_recovery_mode:
        deferred_sig_nets = (set(deferred_rf_clk) | set(deferred_spi) | set(deferred_low)) - diff_nets_set
        if deferred_sig_nets:
            hc_prefanout_cnt = router.fanout_high_clearance_fine_pitch_pads(
                only_nets=deferred_sig_nets, emit_outward_stubs=False, soft_lock=True
            )
            router.flush_pending_stitch_vias()

    if router.allow_vias and not critical_only:
        router.flush_pending_stitch_vias()
        hs_check = router.hs_nets | set(router.diff_net_to_pair.keys())
        via_iter = (
            ((str(v.get("net") or ""), float(v["at"][0]), float(v["at"][1]), 0.0) for v in router.new_vias)
            if is_recovery_mode
            else list(router.vias)
        )
        for vn, vx, vy, _ in via_iter:
            if vn in hs_check:
                router.place_gnd_stitch_near(vx, vy)
    router._dedup_collinear_new_segments()
    router._prune_redundant_same_net_copper()
    power_widening_report: dict[str, Any] = {"widened_segments": 0, "skipped_congested": 0, "skipped_bga_or_cy": 0, "by_rail": {}}
    power_parallel_vias_report: dict[str, Any] = {"added_vias": 0, "skipped_bga": [], "skipped_congested": [], "by_rail": {}}
    if router.power_widening and not critical_only:
        power_widening_report = router.widen_inner_power_trunks()
        outer_widened = router.widen_outer_power_outside_courtyard()
        if outer_widened:
            power_widening_report["outer_widened_segments"] = outer_widened
        if router.allow_vias:
            power_parallel_vias_report = router.stitch_parallel_power_vias()
    seg_added, via_added = router.emit_to_pcb_ast()
    return hc_prefanout_cnt, power_widening_report, power_parallel_vias_report, seg_added, via_added


def _finish_routing_tiers(
    tier_res, critical_only, router, default_layer, diff_nets_set, rules, is_recovery_mode, lock_cls_set,
    ripup_rounds, ripup_recovered, retried_diff_pairs, diff_priority_retry_accepted, bga_report, sig_layers,
):
    net_route_cfg = tier_res["net_route_cfg"]
    diff_route_cfg = tier_res["diff_route_cfg"]
    diff_reports_by_base = tier_res["diff_reports_by_base"]
    routed_rf_clk = tier_res["routed_rf_clk"]
    deferred_rf_clk = tier_res["deferred_rf_clk"]
    diff_nets_routed = tier_res["diff_nets_routed"]
    deferred_diff = tier_res["deferred_diff"]
    routed_spi = tier_res["routed_spi"]
    deferred_spi = tier_res["deferred_spi"]
    hs_low_routed = tier_res["hs_low_routed"]
    deferred_low = tier_res["deferred_low"]
    deferred_power = tier_res["deferred_power"]

    # Residual two-via escape for stubborn single-ended nets
    residual_2via_escaped_nets = _escape_residual_nets(
        critical_only, router, default_layer, diff_nets_set, net_route_cfg, rules,
    )

    released_diff_pairs, diff_nets_routed = _release_incomplete_pairs(
        critical_only, is_recovery_mode, router, diff_route_cfg, diff_reports_by_base, diff_nets_routed,
        deferred_diff,
    )

    router._defer_trunk_locking = False
    chamfered_cnt = router.chamfer_hs_90deg_junctions()

    hc_prefanout_cnt, power_widening_report, power_parallel_vias_report, seg_added, via_added = _finish_copper_and_emit(
        critical_only, is_recovery_mode, deferred_rf_clk, deferred_spi, deferred_low, diff_nets_set, router,
    )
    diff_reports = [diff_reports_by_base[b] for b in sorted(diff_reports_by_base)]

    alt_layer_diff_pairs: dict[str, str] = {}
    released_set = set(released_diff_pairs)
    for base, dcfg in sorted(diff_route_cfg.items()):
        if base in released_set:
            continue
        p_net, n_net = dcfg["p_net"], dcfg["n_net"]
        alt_layers_used = sorted(
            {
                str(s["layer"])
                for s in router.new_segments
                if s.get("net") in (p_net, n_net)
                and str(s.get("layer") or "") != default_layer
                and str(s.get("layer") or "") in sig_layers
            }
        )
        if alt_layers_used:
            alt_layer_diff_pairs[base] = "B.Cu" if "B.Cu" in alt_layers_used else alt_layers_used[0]

    critical_nets_routed = sorted(set(routed_rf_clk) | set(diff_nets_routed) | set(routed_spi) | set(hs_low_routed))
    deferred_nets = sorted(set(deferred_rf_clk) | set(deferred_diff) | set(deferred_spi) | set(deferred_low) | set(deferred_power))

    return {
        "status": "passed" if not router.failed_connections else "partial",
        "grid_mm": router.grid_mm,
        "has_ultra_fine_pitch": router.has_ultra_fine_pitch,
        "effective_max_expansions": router.default_max_expansions(ignore_congestion=True),
        "layers_used": list(router.layers),
        "signal_layers": list(router.signal_layers),
        "allow_vias": router.allow_vias,
        "lock_mode": router.lock_mode,
        "critical_only": bool(critical_only),
        "lock_classes": sorted(lock_cls_set),
        "critical_nets_routed": critical_nets_routed,
        "deferred_nets": deferred_nets,
        "segments_added": seg_added,
        "vias_added": via_added,
        "close_pad_clusters_merged": len(router.close_pad_clusters),
        "adjacent_shared_bridges": router.adjacent_shared_bridges,
        "belly_vias_placed": len(router.belly_vias),
        "high_clearance_prefanout_pins": hc_prefanout_cnt,
        "hs_junctions_chamfered": chamfered_cnt,
        "fine_pitch_packages": sorted(router.fine_pitch_refs),
        "ep_packages": sorted(ref for ref, info in router.fp_ep_info.items() if info.get("has_ep")),
        "fanout_vias_placed": len(router.fanout_vias),
        "gnd_stitch_vias_placed": len(router.stitch_vias),
        "plane_nets_via_only": sorted(router.plane_nets_via_only),
        "diff_pairs": diff_reports,
        "alt_layer_diff_pairs": alt_layer_diff_pairs,
        "ripup_reroute_rounds": ripup_rounds,
        "ripup_reroute_recovered": ripup_recovered,
        "diff_priority_retry_pairs": retried_diff_pairs,
        "diff_priority_retry_accepted": diff_priority_retry_accepted,
        "released_diff_pairs": released_diff_pairs,
        "residual_2via_escaped_nets": residual_2via_escaped_nets,
        "in2_short_routed_nets": sorted(set(router.in2_short_routed_nets)),
        "bga_fanout": bga_report,
        "diff_bundles": tier_res.get("diff_bundles", []),
        "power_widening": power_widening_report,
        "power_parallel_vias": power_parallel_vias_report,
        "budget_warnings": list(router.budget_warnings),
        "top_slow_nets": [
            {"net": n, "elapsed_s": round(t, 3), "ripups": int(router.net_ripup_counts.get(n, 0))}
            for n, t in sorted(router.net_elapsed_s.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        ],
        "failed_connections": router.failed_connections,
    }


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
    measured_plane_islands: dict[str, list[list[str]]] | None = None,
    critical_only: bool = False,
    lock_classes: tuple[str, ...] | list[str] | set[str] | None = None,
    hparams: RoutingHyperParams | None = None,
    power_widening: bool = True,
    allow_in2_short_routing: bool | None = None,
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
        hparams=hparams,
        power_widening=power_widening,
        allow_in2_short_routing=allow_in2_short_routing,
    )

    raw_lock_cls = _DEFAULT_HYBRID_LOCK_CLASSES if lock_classes is None else lock_classes
    lock_cls_set = {str(c).strip().upper() for c in raw_lock_cls if str(c).strip()}

    def _net_in_lock_classes(net_name: str) -> bool:
        return bool({c.upper() for c in rules.net_classes(net_name)} & lock_cls_set)

    is_recovery_mode = target_nets is not None
    router.measured_plane_islands = measured_plane_islands or {}
    bga_report = _prepare_package_fanout(is_recovery_mode, router, contract, target_nets)

    default_layer = rules.default_signal_layer()
    if default_layer not in router.signal_layers:
        default_layer = router.signal_layers[0]

    sig_layers = [default_layer] + [ly for ly in router.signal_layers if ly != default_layer]

    rf_clk_nets, spi_nets, low_speed_nets, power_nets, gnd_nets, candidate_nets, diff_nets_set = _classify_routing_tiers(
        target_nets, router, rules,
    )

    # Defer locking non-structural trunks until emit_to_pcb_ast so Stage 1 PathFinder can rip & reroute critical trunks
    router._defer_trunk_locking = True
    if not is_recovery_mode:
        pre_s1_nets = {
            n for n in rf_clk_nets
            if (not critical_only) or _net_in_lock_classes(n)
        }
        router.fanout_high_clearance_fine_pitch_pads(only_nets=pre_s1_nets, emit_outward_stubs=False)
        router.flush_pending_stitch_vias()

    tier_res, ripup_rounds, ripup_recovered, retried_diff_pairs, diff_priority_retry_accepted = _route_tiers_with_priority_retry(
        is_recovery_mode, router, rules, sig_layers, default_layer, rf_clk_nets, spi_nets, low_speed_nets,
        power_nets, gnd_nets, target_nets, critical_only, lock_cls_set, candidate_nets,
    )

    return _finish_routing_tiers(
        tier_res, critical_only, router, default_layer, diff_nets_set, rules, is_recovery_mode, lock_cls_set,
        ripup_rounds, ripup_recovered, retried_diff_pairs, diff_priority_retry_accepted, bga_report, sig_layers,
    )


__all__ = [
    "BoardRouter",
    "RoutingHyperParams",
    "deduplicate_close_pads",
    "detect_exposed_pad",
    "route_pcb_astar",
]
