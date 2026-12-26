"""Deterministic corridor bus fan-out, declarative route emission, and DIY bridge/jumper support."""

from __future__ import annotations

import math
import uuid
from typing import Any

if __package__ == "scripts._routing":
    from .._scaffold.contract import _rf
    from .._sexp import QuotedStr, find_sub, parse_xy
else:
    from _scaffold.contract import _rf
    from _sexp import QuotedStr, find_sub, parse_xy

from .common import (
    RoutingRules,
    extract_routing_context,
    is_item_locked,
    make_segment_node,
    make_via_node,
    point_hits_keepout,
    point_to_segment_dist,
    segment_hits_foreign_pad,
    segment_hits_keepout,
)

_CORRIDOR_SHIFT_PROBES_MM: tuple[float, ...] = (0.0, 0.5, -0.5, 1.0, -1.0, 2.0, -2.0, 3.0, -3.0)
_MIN_SEG_LEN_MM = 1e-4
_MAX_MITER_MULT = 2.5


def _pt_dist(a: tuple[float, float], b: tuple[float, float]) -> float:
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _dedup_points(pts: list[tuple[float, float]], tol: float = _MIN_SEG_LEN_MM) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for x, y in pts:
        rp = (_rf(x), _rf(y))
        if not out or _pt_dist(out[-1], rp) > tol:
            out.append(rp)
    return out


def _pad_accessible_on_layer(pad: dict[str, Any], layer: str) -> bool:
    if pad.get("is_npth"):
        return False
    pad_layers = pad.get("layers") or []
    if not pad_layers:
        return pad.get("type") == "thru_hole"
    if layer == "*.Cu":
        return "*.Cu" in pad_layers or any(str(ly).endswith(".Cu") for ly in pad_layers)
    if "*.Cu" in pad_layers and layer.endswith(".Cu"):
        return True
    return layer in pad_layers


def _point_on_seg(pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float], eps: float = 1e-7) -> bool:
    px, py = pt
    ax, ay = a
    bx, by = b
    if px < min(ax, bx) - eps or px > max(ax, bx) + eps or py < min(ay, by) - eps or py > max(ay, by) + eps:
        return False
    dx, dy = bx - ax, by - ay
    seg_len = math.hypot(dx, dy)
    if seg_len <= eps:
        return math.hypot(px - ax, py - ay) <= eps
    return abs((px - ax) * dy - (py - ay) * dx) / seg_len <= eps


def _segments_intersect_inclusive(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
    eps: float = 1e-7,
) -> bool:
    if (
        max(p1[0], p2[0]) < min(q1[0], q2[0]) - eps
        or max(q1[0], q2[0]) < min(p1[0], p2[0]) - eps
        or max(p1[1], p2[1]) < min(q1[1], q2[1]) - eps
        or max(q1[1], q2[1]) < min(p1[1], p2[1]) - eps
    ):
        return False

    def _orient(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    o1 = _orient(p1, p2, q1)
    o2 = _orient(p1, p2, q2)
    o3 = _orient(q1, q2, p1)
    o4 = _orient(q1, q2, p2)

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _point_on_seg(q1, p1, p2, eps=eps):
        return True
    if abs(o2) <= eps and _point_on_seg(q2, p1, p2, eps=eps):
        return True
    if abs(o3) <= eps and _point_on_seg(p1, q1, q2, eps=eps):
        return True
    if abs(o4) <= eps and _point_on_seg(p2, q1, q2, eps=eps):
        return True
    return False


def _ensure_nets_in_pcb(
    pcb_root: list,
    net_names: list[str],
    id_to_name: dict[int, str],
    name_to_id: dict[str, int],
) -> None:
    missing: list[str] = []
    seen: set[str] = set()
    for raw in net_names:
        name = str(raw).strip()
        if name and name not in name_to_id and name not in seen:
            seen.add(name)
            missing.append(name)
    if not missing:
        return

    next_id = max(id_to_name.keys(), default=0) + 1
    insert_idx = 0
    for idx, item in enumerate(pcb_root):
        if isinstance(item, list) and item:
            if item[0] == "net":
                insert_idx = idx + 1
            elif insert_idx == 0 and item[0] in ("layers", "setup", "general"):
                insert_idx = idx + 1
    if insert_idx == 0:
        insert_idx = len(pcb_root)

    for name in missing:
        id_to_name[next_id] = name
        name_to_id[name] = next_id
        pcb_root.insert(insert_idx, ["net", next_id, QuotedStr(name)])
        insert_idx += 1
        next_id += 1


def _clear_unlocked_for_net(
    pcb_root: list,
    net_id: int,
    *,
    remove_vias: bool,
    added_node_ids: set[int],
    ctx: dict[str, Any],
) -> None:
    if net_id <= 0:
        return
    tags = {"segment", "via"} if remove_vias else {"segment"}
    removed_ids: set[int] = set()
    new_root: list[Any] = []
    for item in pcb_root:
        if (
            isinstance(item, list)
            and item
            and item[0] in tags
            and id(item) not in added_node_ids
            and not is_item_locked(item)
        ):
            net_sub = find_sub(item, "net")
            item_nid = None
            if net_sub and len(net_sub) >= 2 and not isinstance(net_sub[1], bool):
                try:
                    item_nid = int(net_sub[1])
                except (TypeError, ValueError):
                    item_nid = None
            if item_nid == net_id:
                removed_ids.add(id(item))
                continue
        new_root.append(item)

    if removed_ids:
        pcb_root[:] = new_root
        ctx["segments"] = [s for s in ctx["segments"] if id(s["node"]) not in removed_ids]
        if remove_vias:
            ctx["vias"] = [v for v in ctx["vias"] if id(v["node"]) not in removed_ids]


def _snap_point_to_pads(
    pt: tuple[float, float],
    net_pads: list[dict[str, Any]],
    snap_tol_mm: float,
) -> tuple[float, float]:
    best_pt = pt
    best_dist = float(snap_tol_mm)
    for pad in net_pads:
        px = float(pad["x_mm"])
        py = float(pad["y_mm"])
        d = math.hypot(px - pt[0], py - pt[1])
        if d <= best_dist + 1e-9:
            best_dist = d
            best_pt = (_rf(px), _rf(py))
    return best_pt


def _check_layer_allowed(
    layer: str,
    rules: RoutingRules,
    context_label: str,
    errors: list[str],
) -> bool:
    if rules.is_single_sided_bcu() and layer != "B.Cu":
        errors.append(
            f"{context_label} requests layer '{layer}', which is forbidden on single-sided B.Cu / DIY boards"
        )
        return False
    if layer in rules.disallowed_track_layers:
        errors.append(f"{context_label} requests layer '{layer}', which is disallowed by DRU rules")
        return False
    return True


def _emit_segment_checked(
    pcb_root: list,
    added_node_ids: set[int],
    p1: tuple[float, float],
    p2: tuple[float, float],
    width_mm: float,
    layer: str,
    net_id: int,
    net_name: str,
    *,
    locked: bool,
    source_kind: str,
    rules: RoutingRules,
    ctx: dict[str, Any],
    keepout_violations: list[dict[str, Any]],
    pad_clearance_warnings: list[dict[str, Any]],
) -> bool:
    sp = (_rf(p1[0]), _rf(p1[1]))
    ep = (_rf(p2[0]), _rf(p2[1]))
    if _pt_dist(sp, ep) <= _MIN_SEG_LEN_MM:
        return False

    ko_name = segment_hits_keepout(sp, ep, layer, ctx["keepout_zones"], check_tracks=True, check_vias=False)
    if ko_name is not None:
        keepout_violations.append(
            {
                "kind": source_kind,
                "net": net_name,
                "layer": layer,
                "keepout": ko_name,
                "start": [sp[0], sp[1]],
                "end": [ep[0], ep[1]],
            }
        )

    clr = rules.clearance_mm(net_name)
    fpad = segment_hits_foreign_pad(sp, ep, width_mm, layer, net_name, ctx["pads"], clr)
    if fpad is not None:
        pad_clearance_warnings.append(
            {
                "kind": source_kind,
                "net": net_name,
                "layer": layer,
                "pad_ref": fpad.get("ref", ""),
                "pad_num": fpad.get("num", ""),
                "pad_net": fpad.get("net", ""),
                "required_clearance_mm": _rf(clr),
                "start": [sp[0], sp[1]],
                "end": [ep[0], ep[1]],
            }
        )

    seg_node = make_segment_node(sp, ep, width_mm, layer, net_id, locked=locked)
    pcb_root.append(seg_node)
    added_node_ids.add(id(seg_node))
    return True


def _apply_single_route(
    route: dict[str, Any],
    pcb_root: list,
    rules: RoutingRules,
    ctx: dict[str, Any],
    name_to_id: dict[str, int],
    *,
    replace_existing: bool,
    snap_tol_mm: float,
    cleared_segment_nets: set[int],
    cleared_via_nets: set[int],
    added_node_ids: set[int],
    report: dict[str, Any],
) -> None:
    net = str(route["net"]).strip()
    net_id = name_to_id.get(net, 0)
    layer = route.get("layer") or rules.default_signal_layer()
    errors: list[str] = report["errors"]

    if not _check_layer_allowed(layer, rules, f"Route for net '{net}'", errors):
        return

    vias = list(route.get("vias") or [])
    if rules.is_single_sided_bcu() and vias:
        errors.append(
            f"Route for net '{net}' specifies {len(vias)} via(s), which are forbidden on single-sided B.Cu / DIY boards"
        )
        return

    raw_pts = route.get("points_mm") or []
    pts = [(float(p[0]), float(p[1])) for p in raw_pts]
    if len(pts) < 2:
        errors.append(f"Route for net '{net}' has fewer than 2 points")
        return

    if replace_existing and net_id > 0:
        if net_id not in cleared_segment_nets:
            _clear_unlocked_for_net(
                pcb_root,
                net_id,
                remove_vias=(net_id not in cleared_via_nets),
                added_node_ids=added_node_ids,
                ctx=ctx,
            )
            cleared_segment_nets.add(net_id)
            cleared_via_nets.add(net_id)

    width_mm = float(route["width_mm"]) if route.get("width_mm") is not None else rules.track_width_mm(net)
    locked = bool(route.get("locked", False))

    if route.get("snap_endpoints", True):
        net_pads = [
            p
            for p in ctx["pads"]
            if not p["is_npth"] and p["net"] == net and _pad_accessible_on_layer(p, layer)
        ]
        if net_pads:
            pts[0] = _snap_point_to_pads(pts[0], net_pads, snap_tol_mm)
            pts[-1] = _snap_point_to_pads(pts[-1], net_pads, snap_tol_mm)

    clean_pts = _dedup_points(pts)
    for idx in range(len(clean_pts) - 1):
        if _emit_segment_checked(
            pcb_root,
            added_node_ids,
            clean_pts[idx],
            clean_pts[idx + 1],
            width_mm,
            layer,
            net_id,
            net,
            locked=locked,
            source_kind="route",
            rules=rules,
            ctx=ctx,
            keepout_violations=report["keepout_violations"],
            pad_clearance_warnings=report["pad_clearance_warnings"],
        ):
            report["segments_added"] += 1

    default_sz, default_dr = rules.via_spec(net)
    for v in vias:
        vx = _rf(float(v["x_mm"]))
        vy = _rf(float(v["y_mm"]))
        v_sz = float(v["size_mm"]) if v.get("size_mm") is not None else default_sz
        v_dr = float(v["drill_mm"]) if v.get("drill_mm") is not None else default_dr
        v_layers = list(v.get("layers") or ["F.Cu", "B.Cu"])

        for vly in v_layers:
            ko_name = point_hits_keepout((vx, vy), vly, ctx["keepout_zones"], check_tracks=False, check_vias=True)
            if ko_name is not None:
                report["keepout_violations"].append(
                    {
                        "kind": "via",
                        "net": net,
                        "layer": vly,
                        "keepout": ko_name,
                        "at": [vx, vy],
                    }
                )
                break

        via_node = make_via_node((vx, vy), v_sz, v_dr, v_layers, net_id, locked=locked)
        pcb_root.append(via_node)
        added_node_ids.add(id(via_node))
        report["vias_added"] += 1

    report["routes_applied"] += 1


def _closest_pad_to_point(pads: list[dict[str, Any]], pt: tuple[float, float]) -> dict[str, Any]:
    return min(pads, key=lambda p: math.hypot(p["x_mm"] - pt[0], p["y_mm"] - pt[1]))


def _collect_bus_pad_candidates(
    bus, ctx, warnings, bus_name, layer, all_bus_pads, source_ref, target_ref, raw_items,
):
    for orig_idx, net_name in enumerate(bus["nets"]):
        net_pads = [
            p
            for p in ctx["pads"]
            if not p["is_npth"] and p["net"] == net_name and _pad_accessible_on_layer(p, layer)
        ]
        if len(net_pads) < 2:
            warnings.append(
                f"Bus '{bus_name}' net '{net_name}' has {len(net_pads)} accessible pad(s) on '{layer}' (need >= 2); skipping"
            )
            continue

        all_bus_pads.extend(net_pads)
        src_pad: dict[str, Any] | None = None
        dst_pad: dict[str, Any] | None = None

        src_cands = [p for p in net_pads if p["ref"] == source_ref] if source_ref else []
        dst_cands = [p for p in net_pads if p["ref"] == target_ref] if target_ref else []

        if source_ref and not src_cands:
            warnings.append(f"Bus '{bus_name}' net '{net_name}' has no accessible pad on source_ref '{source_ref}'")
        if target_ref and not dst_cands:
            warnings.append(f"Bus '{bus_name}' net '{net_name}' has no accessible pad on target_ref '{target_ref}'")

        if src_cands and dst_cands:
            best_pair = max(
                ((a, b) for a in src_cands for b in dst_cands if a is not b),
                key=lambda pair: math.hypot(pair[1]["x_mm"] - pair[0]["x_mm"], pair[1]["y_mm"] - pair[0]["y_mm"]),
                default=(None, None),
            )
            src_pad, dst_pad = best_pair
        elif src_cands:
            src_pad = src_cands[0]
            others = [p for p in net_pads if p is not src_pad]
            dst_pad = max(
                others,
                key=lambda p: math.hypot(p["x_mm"] - src_pad["x_mm"], p["y_mm"] - src_pad["y_mm"]),
            )
        elif dst_cands:
            dst_pad = dst_cands[0]
            others = [p for p in net_pads if p is not dst_pad]
            src_pad = max(
                others,
                key=lambda p: math.hypot(p["x_mm"] - dst_pad["x_mm"], p["y_mm"] - dst_pad["y_mm"]),
            )
        else:
            best_dist = -1.0
            for i in range(len(net_pads)):
                for j in range(i + 1, len(net_pads)):
                    d = math.hypot(
                        net_pads[j]["x_mm"] - net_pads[i]["x_mm"],
                        net_pads[j]["y_mm"] - net_pads[i]["y_mm"],
                    )
                    if d > best_dist:
                        best_dist = d
                        src_pad, dst_pad = net_pads[i], net_pads[j]

        if src_pad is None or dst_pad is None:
            continue

        extra_pads = [p for p in net_pads if p is not src_pad and p is not dst_pad]
        raw_items.append(
            {
                "orig_idx": orig_idx,
                "net": net_name,
                "src": src_pad,
                "dst": dst_pad,
                "extra": extra_pads,
                "oriented_explicit": bool(src_cands and dst_cands),
            }
        )


def _pick_bus_endpoints(
    bus: dict[str, Any],
    ctx: dict[str, Any],
    layer: str,
    warnings: list[str],
) -> list[dict[str, Any]]:
    bus_name = bus["name"]
    source_ref = bus.get("source_ref")
    target_ref = bus.get("target_ref")
    waypoints = bus.get("waypoints_mm")
    axis_pref = bus.get("axis", "auto")

    raw_items: list[dict[str, Any]] = []
    all_bus_pads: list[dict[str, Any]] = []

    _collect_bus_pad_candidates(
        bus, ctx, warnings, bus_name, layer, all_bus_pads, source_ref, target_ref, raw_items,
    )

    if not raw_items:
        return []

    if waypoints:
        w_start = (float(waypoints[0][0]), float(waypoints[0][1]))
        w_end = (float(waypoints[-1][0]), float(waypoints[-1][1]))
        for item in raw_items:
            if item["oriented_explicit"]:
                continue
            s_pt = (item["src"]["x_mm"], item["src"]["y_mm"])
            d_pt = (item["dst"]["x_mm"], item["dst"]["y_mm"])
            cost_keep = _pt_dist(s_pt, w_start) + _pt_dist(d_pt, w_end)
            cost_swap = _pt_dist(d_pt, w_start) + _pt_dist(s_pt, w_end)
            if cost_swap < cost_keep:
                item["src"], item["dst"] = item["dst"], item["src"]
        return raw_items

    xs = [p["x_mm"] for p in all_bus_pads]
    ys = [p["y_mm"] for p in all_bus_pads]
    span_x = max(xs) - min(xs)
    span_y = max(ys) - min(ys)
    if axis_pref in ("horizontal", "vertical"):
        dom_axis = axis_pref
    else:
        dom_axis = "horizontal" if span_x >= span_y else "vertical"

    for item in raw_items:
        if item["oriented_explicit"]:
            continue
        sp = item["src"]
        dp = item["dst"]
        if dom_axis == "horizontal":
            if (dp["x_mm"], dp["y_mm"]) < (sp["x_mm"], sp["y_mm"]):
                item["src"], item["dst"] = dp, sp
        else:
            if (dp["y_mm"], dp["x_mm"]) < (sp["y_mm"], sp["x_mm"]):
                item["src"], item["dst"] = dp, sp

    return raw_items


def _compute_lane_pitches_and_offsets(
    items: list[dict[str, Any]],
    bus: dict[str, Any],
    rules: RoutingRules,
) -> tuple[list[float], list[float], list[float]]:
    spacing_mode = bus.get("spacing_mode", "dru")
    width_override = bus.get("width_mm")
    extra_clr = float(bus.get("extra_clearance_mm", 0.0) or 0.0)
    pitch_override = bus.get("pitch_mm")

    widths = [
        float(width_override) if width_override is not None else rules.track_width_mm(item["net"])
        for item in items
    ]
    pitches: list[float] = []
    for idx in range(1, len(items)):
        p_val = rules.center_pitch_mm(
            items[idx - 1]["net"],
            items[idx]["net"],
            spacing_mode=spacing_mode,
            width_override=width_override,
            extra_clearance_mm=extra_clr,
            pitch_override=pitch_override,
        )
        pitches.append(_rf(p_val))

    rel: list[float] = [0.0]
    for p_val in pitches:
        rel.append(rel[-1] + p_val)
    mid = 0.5 * (rel[0] + rel[-1]) if rel else 0.0
    offsets = [_rf(o - mid) for o in rel]
    return widths, pitches, offsets


def _build_auto_corridor_paths(
    items: list[dict[str, Any]],
    lane_perps: list[float],
    axis: str,
    widths: list[float],
    rules: RoutingRules,
) -> list[dict[str, Any]]:
    def _to_par_perp(x: float, y: float) -> tuple[float, float]:
        return (x, y) if axis == "horizontal" else (y, x)

    def _to_xy(par_v: float, perp_v: float) -> tuple[float, float]:
        return (_rf(par_v), _rf(perp_v)) if axis == "horizontal" else (_rf(perp_v), _rf(par_v))

    src_perps = [_to_par_perp(it["src"]["x_mm"], it["src"]["y_mm"])[1] for it in items]
    inline_src = len(items) > 1 and (max(src_perps) - min(src_perps) < 0.35)

    dst_perps = [_to_par_perp(it["dst"]["x_mm"], it["dst"]["y_mm"])[1] for it in items]
    inline_dst = len(items) > 1 and (max(dst_perps) - min(dst_perps) < 0.35)

    paths: list[dict[str, Any]] = []
    for idx, item in enumerate(items):
        s_par, s_perp = _to_par_perp(item["src"]["x_mm"], item["src"]["y_mm"])
        d_par, d_perp = _to_par_perp(item["dst"]["x_mm"], item["dst"]["y_mm"])
        l_perp = lane_perps[idx]
        w = widths[idx]
        clr = rules.clearance_mm(item["net"])

        span_par = abs(d_par - s_par)
        dir_sign = 1.0 if d_par >= s_par else -1.0
        dy_s = abs(l_perp - s_perp)
        dy_d = abs(l_perp - d_perp)

        stub_s = 0.0 if (inline_src or dy_s <= _MIN_SEG_LEN_MM) else max(
            1.2, float(item["src"].get("radius_mm", 0.5)) + 0.5 * w + clr
        )
        stub_d = 0.0 if (inline_dst or dy_d <= _MIN_SEG_LEN_MM) else max(
            1.2, float(item["dst"].get("radius_mm", 0.5)) + 0.5 * w + clr
        )

        pts_par_perp: list[tuple[float, float]] = [(s_par, s_perp)]

        if inline_src and inline_dst:
            entry_par = s_par
            exit_par = d_par
        elif inline_src:
            entry_par = s_par
            avail = max(0.0, span_par - dy_d)
            eff_stub_d = min(stub_d, avail)
            d_esc = d_par - dir_sign * eff_stub_d
            exit_par = d_esc - dir_sign * min(dy_d, span_par - eff_stub_d)
            pts_par_perp.extend([(entry_par, l_perp), (exit_par, l_perp)])
            if eff_stub_d > _MIN_SEG_LEN_MM:
                pts_par_perp.append((d_esc, d_perp))
        elif inline_dst:
            avail = max(0.0, span_par - dy_s)
            eff_stub_s = min(stub_s, avail)
            s_esc = s_par + dir_sign * eff_stub_s
            entry_par = s_esc + dir_sign * min(dy_s, span_par - eff_stub_s)
            exit_par = d_par
            if eff_stub_s > _MIN_SEG_LEN_MM:
                pts_par_perp.append((s_esc, s_perp))
            pts_par_perp.extend([(entry_par, l_perp), (exit_par, l_perp)])
        else:
            if dy_s + dy_d + stub_s + stub_d <= span_par:
                eff_stub_s, eff_stub_d = stub_s, stub_d
            elif dy_s + dy_d < span_par and (stub_s + stub_d) > 1e-9:
                scale = (span_par - (dy_s + dy_d)) / (stub_s + stub_d)
                eff_stub_s = stub_s * scale
                eff_stub_d = stub_d * scale
            else:
                eff_stub_s, eff_stub_d = 0.0, 0.0

            s_esc = s_par + dir_sign * eff_stub_s
            d_esc = d_par - dir_sign * eff_stub_d
            rem_span = max(0.0, abs(d_esc - s_esc))
            if dy_s + dy_d <= rem_span or (dy_s + dy_d) <= 1e-9:
                entry_par = s_esc + dir_sign * dy_s
                exit_par = d_esc - dir_sign * dy_d
            else:
                ratio = rem_span / (dy_s + dy_d)
                entry_par = s_esc + dir_sign * dy_s * ratio
                exit_par = entry_par

            if eff_stub_s > _MIN_SEG_LEN_MM:
                pts_par_perp.append((s_esc, s_perp))
            pts_par_perp.extend([(entry_par, l_perp), (exit_par, l_perp)])
            if eff_stub_d > _MIN_SEG_LEN_MM:
                pts_par_perp.append((d_esc, d_perp))

        pts_par_perp.append((d_par, d_perp))

        trunk_min_par = min(entry_par, exit_par)
        trunk_max_par = max(entry_par, exit_par)

        main_pts = _dedup_points([_to_xy(pv, qv) for pv, qv in pts_par_perp])

        segs: list[tuple[tuple[float, float], tuple[float, float]]] = [
            (main_pts[k], main_pts[k + 1]) for k in range(len(main_pts) - 1)
        ]

        for ep in item["extra"]:
            ep_par, ep_perp = _to_par_perp(ep["x_mm"], ep["y_mm"])
            ep_xy = _to_xy(ep_par, ep_perp)
            tap_xy = _to_xy(ep_par, l_perp)
            if _pt_dist(ep_xy, tap_xy) > _MIN_SEG_LEN_MM:
                segs.append((ep_xy, tap_xy))
            if ep_par < trunk_min_par - _MIN_SEG_LEN_MM:
                segs.append((tap_xy, _to_xy(trunk_min_par, l_perp)))
                trunk_min_par = ep_par
            elif ep_par > trunk_max_par + _MIN_SEG_LEN_MM:
                segs.append((tap_xy, _to_xy(trunk_max_par, l_perp)))
                trunk_max_par = ep_par

        paths.append({"item": item, "segs": segs})
    return paths


def _score_bus_candidate(
    paths: list[dict[str, Any]],
    widths: list[float],
    layer: str,
    rules: RoutingRules,
    ctx: dict[str, Any],
) -> int:
    hits = 0
    for idx, entry in enumerate(paths):
        net_name = entry["item"]["net"]
        w = widths[idx]
        clr = rules.clearance_mm(net_name)
        for p1, p2 in entry["segs"]:
            if segment_hits_keepout(p1, p2, layer, ctx["keepout_zones"], check_tracks=True, check_vias=False):
                hits += 1
            if segment_hits_foreign_pad(p1, p2, w, layer, net_name, ctx["pads"], clr):
                hits += 1

    for i in range(len(paths)):
        for j in range(i + 1, len(paths)):
            for a1, a2 in paths[i]["segs"]:
                for b1, b2 in paths[j]["segs"]:
                    if _segments_intersect_inclusive(a1, a2, b1, b2):
                        hits += 10
    return hits


def _offset_polyline_mitered(
    spine: list[tuple[float, float]],
    offset: float,
) -> list[tuple[float, float]]:
    if len(spine) < 2:
        return list(spine)

    dirs: list[tuple[float, float]] = []
    norms: list[tuple[float, float]] = []
    for idx in range(len(spine) - 1):
        dx = spine[idx + 1][0] - spine[idx][0]
        dy = spine[idx + 1][1] - spine[idx][1]
        seg_len = math.hypot(dx, dy)
        if seg_len <= _MIN_SEG_LEN_MM:
            continue
        ux, uy = dx / seg_len, dy / seg_len
        dirs.append((ux, uy))
        norms.append((-uy, ux))

    if not dirs:
        return list(spine)

    if abs(offset) <= 1e-9:
        return [(_rf(p[0]), _rf(p[1])) for p in spine]

    clean_spine: list[tuple[float, float]] = [spine[0]]
    for pt in spine[1:]:
        if _pt_dist(clean_spine[-1], pt) > _MIN_SEG_LEN_MM:
            clean_spine.append(pt)
    if len(clean_spine) < 2:
        return clean_spine

    result: list[tuple[float, float]] = [
        (_rf(clean_spine[0][0] + offset * norms[0][0]), _rf(clean_spine[0][1] + offset * norms[0][1]))
    ]

    for j in range(1, len(clean_spine) - 1):
        vx, vy = clean_spine[j]
        u1x, u1y = dirs[j - 1]
        u2x, u2y = dirs[j]
        n1x, n1y = norms[j - 1]
        n2x, n2y = norms[j]

        p_in = (vx + offset * n1x, vy + offset * n1y)
        p_out = (vx + offset * n2x, vy + offset * n2y)

        denom = u1x * u2y - u1y * u2x
        dot = u1x * u2x + u1y * u2y
        if abs(denom) <= 1e-6:
            if dot > 0.0:
                result.append((_rf(p_out[0]), _rf(p_out[1])))
            else:
                result.append((_rf(p_in[0]), _rf(p_in[1])))
                result.append((_rf(p_out[0]), _rf(p_out[1])))
            continue

        diff_x = p_out[0] - p_in[0]
        diff_y = p_out[1] - p_in[1]
        t = (diff_x * u2y - diff_y * u2x) / denom
        mx = p_in[0] + t * u1x
        my = p_in[1] + t * u1y

        if math.hypot(mx - vx, my - vy) > _MAX_MITER_MULT * abs(offset):
            result.append((_rf(p_in[0]), _rf(p_in[1])))
            result.append((_rf(p_out[0]), _rf(p_out[1])))
        else:
            result.append((_rf(mx), _rf(my)))

    last_x, last_y = clean_spine[-1]
    lnx, lny = norms[-1]
    result.append((_rf(last_x + offset * lnx), _rf(last_y + offset * lny)))
    return _dedup_points(result)


def _closest_point_on_polyline(
    pt: tuple[float, float],
    poly: list[tuple[float, float]],
) -> tuple[float, float]:
    best_pt = poly[0]
    best_d = float("inf")
    for idx in range(len(poly) - 1):
        a = poly[idx]
        b = poly[idx + 1]
        dx = b[0] - a[0]
        dy = b[1] - a[1]
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
            proj = a
        else:
            t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / l2))
            proj = (a[0] + t * dx, a[1] + t * dy)
        d = _pt_dist(pt, proj)
        if d < best_d:
            best_d = d
            best_pt = proj
    return (_rf(best_pt[0]), _rf(best_pt[1]))


def _evaluate_free_bridges(
    bus: dict[str, Any],
    bus_paths: list[dict[str, Any]],
    widths: list[float],
    pitches: list[float],
    rules: RoutingRules,
    ctx: dict[str, Any],
    report: dict[str, Any],
) -> None:
    bridge_refs = bus.get("free_bridge_refs") or []
    if not bridge_refs:
        return

    fp_by_ref = {fp["ref"]: fp for fp in ctx["footprints"] if fp.get("ref")}
    bus_nets = list(bus["nets"])
    single_trace_req = max(
        (float(bus["width_mm"]) if bus.get("width_mm") is not None else rules.track_width_mm(n))
        + 2.0 * rules.clearance_mm(n)
        for n in bus_nets
    )
    bundle_req = single_trace_req
    if widths and len(widths) >= 2:
        clr_edge = max(rules.clearance_mm(it["item"]["net"]) for it in bus_paths) if bus_paths else rules.clearance_mm(bus_nets[0])
        bundle_req = _rf(sum(pitches) + 0.5 * widths[0] + 0.5 * widths[-1] + 2.0 * clr_edge)

    for bref in bridge_refs:
        fp = fp_by_ref.get(bref)
        if fp is None or len(fp.get("pads") or []) != 2:
            report["warnings"].append(
                f"Bus '{bus['name']}' free_bridge_ref '{bref}' not found or does not have 2 pads"
            )
            report["free_bridges"].append(
                {
                    "bus": bus["name"],
                    "ref": bref,
                    "ok": False,
                    "gap_body_mm": None,
                    "required_mm": _rf(single_trace_req),
                    "center_mm": None,
                }
            )
            continue

        p1, p2 = fp["pads"][0], fp["pads"][1]
        a = (float(p1["x_mm"]), float(p1["y_mm"]))
        b = (float(p2["x_mm"]), float(p2["y_mm"]))
        dist = _pt_dist(a, b)
        gap_body = _rf(dist - float(p1["radius_mm"]) - float(p2["radius_mm"]))
        center = [_rf(0.5 * (a[0] + b[0])), _rf(0.5 * (a[1] + b[1]))]

        crossed_lanes = 0
        for entry in bus_paths:
            if any(_segments_intersect_inclusive(a, b, s1, s2) for s1, s2 in entry["segs"]):
                crossed_lanes += 1

        req_mm = _rf(bundle_req if crossed_lanes >= 2 else single_trace_req)
        ok = gap_body >= req_mm - 1e-6
        if not ok:
            report["warnings"].append(
                f"Free-bridge '{bref}' on bus '{bus['name']}' has under-body gap {gap_body} mm < required {req_mm} mm"
            )
        report["free_bridges"].append(
            {
                "bus": bus["name"],
                "ref": bref,
                "ok": ok,
                "gap_body_mm": gap_body,
                "required_mm": req_mm,
                "center_mm": center,
            }
        )


def _plan_bus_lane_paths(waypoints, errors, bus_name, items, bus, rules, corridor_offset, layer, ctx):
    if waypoints:
        spine = _dedup_points([(float(p[0]), float(p[1])) for p in waypoints])
        if len(spine) < 2:
            errors.append(f"Bus '{bus_name}' waypoints_mm collapsed to fewer than 2 distinct points")
            return

        u0x = spine[1][0] - spine[0][0]
        u0y = spine[1][1] - spine[0][1]
        l0 = math.hypot(u0x, u0y) or 1.0
        n0 = (-u0y / l0, u0x / l0)

        u1x = spine[-1][0] - spine[-2][0]
        u1y = spine[-1][1] - spine[-2][1]
        l1 = math.hypot(u1x, u1y) or 1.0
        n1 = (-u1y / l1, u1x / l1)

        def _proj_sort_key(it: dict[str, Any]) -> tuple[float, float, float, int]:
            p_src = (it["src"]["x_mm"] - spine[0][0]) * n0[0] + (it["src"]["y_mm"] - spine[0][1]) * n0[1]
            p_dst = (it["dst"]["x_mm"] - spine[-1][0]) * n1[0] + (it["dst"]["y_mm"] - spine[-1][1]) * n1[1]
            return ((p_src + p_dst) * 0.5, p_src, p_dst, it["orig_idx"])

        items.sort(key=_proj_sort_key)
        widths, pitches, offsets = _compute_lane_pitches_and_offsets(items, bus, rules)

        chosen_paths: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            lane_poly = _offset_polyline_mitered(spine, offsets[idx] + corridor_offset)
            s_xy = (_rf(item["src"]["x_mm"]), _rf(item["src"]["y_mm"]))
            d_xy = (_rf(item["dst"]["x_mm"]), _rf(item["dst"]["y_mm"]))
            full_pts = _dedup_points([s_xy, *lane_poly, d_xy])
            segs = [(full_pts[k], full_pts[k + 1]) for k in range(len(full_pts) - 1)]
            for ep in item["extra"]:
                ep_xy = (_rf(ep["x_mm"]), _rf(ep["y_mm"]))
                tap_xy = _closest_point_on_polyline(ep_xy, lane_poly)
                if _pt_dist(ep_xy, tap_xy) > _MIN_SEG_LEN_MM:
                    segs.append((ep_xy, tap_xy))
            chosen_paths.append({"item": item, "segs": segs})
    else:
        mean_dx = sum(it["dst"]["x_mm"] - it["src"]["x_mm"] for it in items) / len(items)
        mean_dy = sum(it["dst"]["y_mm"] - it["src"]["y_mm"] for it in items) / len(items)
        axis_pref = bus.get("axis", "auto")
        if axis_pref in ("horizontal", "vertical"):
            axis = axis_pref
        else:
            axis = "horizontal" if abs(mean_dx) >= abs(mean_dy) else "vertical"

        def _perp_of(pad: dict[str, Any]) -> float:
            return float(pad["y_mm"]) if axis == "horizontal" else float(pad["x_mm"])

        def _par_of(pad: dict[str, Any]) -> float:
            return float(pad["x_mm"]) if axis == "horizontal" else float(pad["y_mm"])

        raw_perps = [_perp_of(it["src"]) for it in items] + [_perp_of(it["dst"]) for it in items]
        base_center_perp = 0.5 * (min(raw_perps) + max(raw_perps)) + corridor_offset

        src_perps_raw = [_perp_of(it["src"]) for it in items]
        dst_perps_raw = [_perp_of(it["dst"]) for it in items]
        if len(items) > 1 and (max(src_perps_raw) - min(src_perps_raw) < 0.35) and (max(dst_perps_raw) - min(dst_perps_raw) < 0.35):
            sign_side = 1.0 if base_center_perp >= src_perps_raw[0] else -1.0
            items.sort(key=lambda it: (-sign_side * _par_of(it["src"]), it["orig_idx"]))
        else:
            items.sort(
                key=lambda it: (
                    0.5 * (_perp_of(it["src"]) + _perp_of(it["dst"])),
                    _perp_of(it["src"]),
                    _perp_of(it["dst"]),
                    it["orig_idx"],
                )
            )

        widths, pitches, offsets = _compute_lane_pitches_and_offsets(items, bus, rules)

        best_score: int | None = None
        best_paths: list[dict[str, Any]] = []
        for shift in _CORRIDOR_SHIFT_PROBES_MM:
            cand_perps = [_rf(base_center_perp + off + shift) for off in offsets]
            cand_paths = _build_auto_corridor_paths(items, cand_perps, axis, widths, rules)
            score = _score_bus_candidate(cand_paths, widths, layer, rules, ctx)
            if best_score is None or score < best_score:
                best_score = score
                best_paths = cand_paths
            if score == 0:
                break
        chosen_paths = best_paths
    return chosen_paths, widths, pitches


def _apply_single_bus(
    bus: dict[str, Any],
    pcb_root: list,
    rules: RoutingRules,
    ctx: dict[str, Any],
    name_to_id: dict[str, int],
    *,
    replace_existing: bool,
    cleared_segment_nets: set[int],
    added_node_ids: set[int],
    report: dict[str, Any],
) -> None:
    bus_name = bus["name"]
    layer = bus.get("layer") or rules.default_signal_layer()
    errors: list[str] = report["errors"]

    if not _check_layer_allowed(layer, rules, f"Bus '{bus_name}'", errors):
        return

    items = _pick_bus_endpoints(bus, ctx, layer, report["warnings"])
    if not items:
        return

    locked = bool(bus.get("locked", False))
    if replace_existing:
        for item in items:
            nid = name_to_id.get(item["net"], 0)
            if nid > 0 and nid not in cleared_segment_nets:
                _clear_unlocked_for_net(
                    pcb_root,
                    nid,
                    remove_vias=False,
                    added_node_ids=added_node_ids,
                    ctx=ctx,
                )
                cleared_segment_nets.add(nid)

    corridor_offset = float(bus["corridor_offset_mm"]) if bus.get("corridor_offset_mm") is not None else 0.0
    waypoints = bus.get("waypoints_mm")

    plan = _plan_bus_lane_paths(
        waypoints, errors, bus_name, items, bus, rules, corridor_offset, layer, ctx,
    )

    if plan is None:
        return
    chosen_paths, widths, pitches = plan
    report["lane_pitches_mm"][bus_name] = pitches

    emitted_by_lane: list[tuple[str, list[tuple[tuple[float, float], tuple[float, float]]]]] = []
    for idx, entry in enumerate(chosen_paths):
        net_name = entry["item"]["net"]
        net_id = name_to_id.get(net_name, 0)
        w = widths[idx]
        emitted_segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
        for p1, p2 in entry["segs"]:
            if _emit_segment_checked(
                pcb_root,
                added_node_ids,
                p1,
                p2,
                w,
                layer,
                net_id,
                net_name,
                locked=locked,
                source_kind=f"bus:{bus_name}",
                rules=rules,
                ctx=ctx,
                keepout_violations=report["keepout_violations"],
                pad_clearance_warnings=report["pad_clearance_warnings"],
            ):
                report["segments_added"] += 1
                emitted_segs.append(((_rf(p1[0]), _rf(p1[1])), (_rf(p2[0]), _rf(p2[1]))))
        emitted_by_lane.append((net_name, emitted_segs))

    for i in range(len(emitted_by_lane)):
        net_a, segs_a = emitted_by_lane[i]
        for j in range(i + 1, len(emitted_by_lane)):
            net_b, segs_b = emitted_by_lane[j]
            found = False
            for a1, a2 in segs_a:
                for b1, b2 in segs_b:
                    if _segments_intersect_inclusive(a1, a2, b1, b2):
                        report["crossings_detected"].append(
                            {
                                "bus": bus_name,
                                "net_a": net_a,
                                "net_b": net_b,
                                "layer": layer,
                            }
                        )
                        found = True
                        break
                if found:
                    break

    _evaluate_free_bridges(bus, chosen_paths, widths, pitches, rules, ctx, report)
    report["buses_applied"] += 1


def _has_existing_jumper_line(
    pcb_root: list,
    p1: tuple[float, float],
    p2: tuple[float, float],
    tol: float = 0.05,
) -> bool:
    for item in pcb_root:
        if not isinstance(item, list) or not item or item[0] != "gr_line":
            continue
        layer_sub = find_sub(item, "layer")
        if not layer_sub or len(layer_sub) < 2 or str(layer_sub[1]) not in ("F.SilkS", "F.Silkscreen"):
            continue
        s = parse_xy(find_sub(item, "start"))
        e = parse_xy(find_sub(item, "end"))
        if s is None or e is None:
            continue
        if (_pt_dist(s, p1) <= tol and _pt_dist(e, p2) <= tol) or (
            _pt_dist(s, p2) <= tol and _pt_dist(e, p1) <= tol
        ):
            return True
    return False


def _scan_and_annotate_jumpers(
    pcb_root: list,
    rules: RoutingRules,
    ctx: dict[str, Any],
    *,
    annotate_jumpers: bool,
    report: dict[str, Any],
) -> None:
    is_diy = rules.is_single_sided_bcu()
    for fp in ctx["footprints"]:
        ref = str(fp.get("ref") or "")
        fp_spec = str(fp.get("footprint") or "")
        pads = fp.get("pads") or []
        if "mountinghole" in fp_spec.lower() or len(pads) < 2:
            continue

        is_jmp_ref = ref.upper().startswith("JMP")
        same_net_2pin = (
            len(pads) == 2
            and not pads[0].get("is_npth")
            and not pads[1].get("is_npth")
            and bool(pads[0].get("net"))
            and pads[0].get("net") == pads[1].get("net")
        )
        if not (is_jmp_ref or same_net_2pin):
            continue

        p1, p2 = pads[0], pads[-1]
        from_xy = (_rf(p1["x_mm"]), _rf(p1["y_mm"]))
        to_xy = (_rf(p2["x_mm"]), _rf(p2["y_mm"]))
        span_mm = _rf(_pt_dist(from_xy, to_xy))
        net_name = str(p1.get("net") or p2.get("net") or "")

        report["jumpers"].append(
            {
                "ref": ref,
                "net": net_name,
                "from_mm": [from_xy[0], from_xy[1]],
                "to_mm": [to_xy[0], to_xy[1]],
                "span_mm": span_mm,
            }
        )

        if annotate_jumpers and is_diy and span_mm > _MIN_SEG_LEN_MM:
            if not _has_existing_jumper_line(pcb_root, from_xy, to_xy):
                pcb_root.append(
                    [
                        "gr_line",
                        ["start", from_xy[0], from_xy[1]],
                        ["end", to_xy[0], to_xy[1]],
                        ["stroke", ["width", 0.15], ["type", "dash"]],
                        ["layer", QuotedStr("F.SilkS")],
                        ["uuid", QuotedStr(str(uuid.uuid4()))],
                    ]
                )


def route_corridors_on_ast(
    pcb_root: list,
    contract: dict[str, Any],
    rules: RoutingRules,
    *,
    replace_existing: bool = False,
    snap_tol_mm: float = 0.25,
    annotate_jumpers: bool = True,
) -> dict[str, Any]:
    """Emit declarative routes, parallel non-crossing bus corridors, and DIY bridge/jumper metadata on a PCB AST."""
    report: dict[str, Any] = {
        "routes_applied": 0,
        "buses_applied": 0,
        "segments_added": 0,
        "vias_added": 0,
        "lane_pitches_mm": {},
        "crossings_detected": [],
        "keepout_violations": [],
        "pad_clearance_warnings": [],
        "free_bridges": [],
        "jumpers": [],
        "errors": [],
        "warnings": [],
    }

    ctx = extract_routing_context(pcb_root)
    id_to_name: dict[int, str] = dict(ctx["nets"]["id_to_name"])
    name_to_id: dict[str, int] = dict(ctx["nets"]["name_to_id"])

    routes = list(contract.get("routes") or [])
    buses = list(contract.get("buses") or [])

    needed_nets: list[str] = []
    for route in routes:
        if isinstance(route, dict) and route.get("net"):
            needed_nets.append(str(route["net"]))
    for bus in buses:
        if isinstance(bus, dict):
            for n in bus.get("nets") or []:
                needed_nets.append(str(n))
    _ensure_nets_in_pcb(pcb_root, needed_nets, id_to_name, name_to_id)

    cleared_segment_nets: set[int] = set()
    cleared_via_nets: set[int] = set()
    added_node_ids: set[int] = set()

    for route in routes:
        _apply_single_route(
            route,
            pcb_root,
            rules,
            ctx,
            name_to_id,
            replace_existing=replace_existing,
            snap_tol_mm=snap_tol_mm,
            cleared_segment_nets=cleared_segment_nets,
            cleared_via_nets=cleared_via_nets,
            added_node_ids=added_node_ids,
            report=report,
        )

    for bus in buses:
        _apply_single_bus(
            bus,
            pcb_root,
            rules,
            ctx,
            name_to_id,
            replace_existing=replace_existing,
            cleared_segment_nets=cleared_segment_nets,
            added_node_ids=added_node_ids,
            report=report,
        )

    _scan_and_annotate_jumpers(
        pcb_root,
        rules,
        ctx,
        annotate_jumpers=annotate_jumpers,
        report=report,
    )

    return report


__all__ = ["route_corridors_on_ast"]
