"""Experimental DDR3 byte-lane length-group tuning engine (stdlib only).

Scope guardrail (v0.7.1 experimental):
- Intended for single DDR3 (FBGA-96, 0.8 mm pitch) paired with a <= 256-ball host.
- Does NOT claim DDR4, fly-by multi-DIMM routing, or VTT termination synthesis.
"""

from __future__ import annotations

import math
from typing import Any

if __package__ == "scripts._routing":
    from .._scaffold.contract import _rf
    from .astar import BoardRouter
    from .common import RoutingRules, segment_to_segment_dist
else:
    from _scaffold.contract import _rf
    from _routing.astar import BoardRouter
    from _routing.common import RoutingRules, segment_to_segment_dist

SCOPE_NOTE = (
    "Experimental DDR3 byte-lane tuning: single FBGA-96 (0.8 mm pitch) + <=256-ball host only; "
    "no DDR4, fly-by topology, or VTT termination."
)
DEFAULT_TOLERANCE_MM = 0.25
DEFAULT_MIN_AMPLITUDE_MM = 0.40
DEFAULT_CLEARANCE_3W_FACTOR = 3.0


def _ordered_group_nets(group: dict[str, Any]) -> list[str]:
    nets: list[str] = []
    ref_net = str(group.get("reference_net") or "").strip()
    if ref_net:
        nets.append(ref_net)
    for m in group.get("members") or ():
        ms = str(m or "").strip()
        if ms and ms not in nets:
            nets.append(ms)
    return nets


def _measure_group_lengths_from_router(router: BoardRouter, group: dict[str, Any]) -> dict[str, float]:
    """Measure per-net main-path electrical length (incl. via Z + package_delay_mm) from `router`."""
    pkg_delay = group.get("package_delay_mm") if isinstance(group.get("package_delay_mm"), dict) else {}
    return {
        net: round(router.net_elec_length(net)[2] + float(pkg_delay.get(net, 0.0) or 0.0), 4)
        for net in _ordered_group_nets(group)
    }


def measure_group_lengths(pcb_ast: list, group: dict[str, Any]) -> dict[str, float]:
    """Measure per-net main-path electrical length (incl. via Z + package_delay_mm) from a PCB AST."""
    return _measure_group_lengths_from_router(BoardRouter(pcb_ast, RoutingRules()), group)


def compute_tuning_targets(
    lengths: dict[str, float],
    reference_net: str,
    tolerance_mm: float = DEFAULT_TOLERANCE_MM,
) -> dict[str, float]:
    """Return `{net: delta_mm}` for lagging nets exceeding `tolerance_mm` below `max(ref, max(lengths))`."""
    if not lengths:
        return {}
    ref_val = float(lengths.get(reference_net, 0.0))
    baseline = max(ref_val, max(float(v) for v in lengths.values()))
    targets: dict[str, float] = {}
    for net, val in lengths.items():
        delta = baseline - float(val)
        if delta > tolerance_mm:
            targets[net] = round(delta, 4)
    return targets


def _segs_match(ax1: float, ay1: float, ax2: float, ay2: float, p1: tuple[float, float], p2: tuple[float, float]) -> bool:
    return (
        math.hypot(ax1 - p1[0], ay1 - p1[1]) < 1e-3 and math.hypot(ax2 - p2[0], ay2 - p2[1]) < 1e-3
    ) or (
        math.hypot(ax2 - p1[0], ay2 - p1[1]) < 1e-3 and math.hypot(ax1 - p2[0], ay1 - p2[1]) < 1e-3
    )


def _passes_3w_foreign_clearance(
    router: BoardRouter,
    net: str,
    layer: str,
    meander_pts: list[tuple[float, float]],
    hw: float,
    clearance_3w_factor: float,
    orig_seg: tuple[tuple[float, float], tuple[float, float]] | None = None,
) -> bool:
    """Enforce `>= clearance_3w_factor * width` edge-to-edge clearance against foreign traces on `layer`."""
    if clearance_3w_factor <= 0.0:
        return True
    segs = [
        (a, b) for a, b in zip(meander_pts, meander_pts[1:])
        if math.hypot(b[0] - a[0], b[1] - a[1]) > 1e-4
    ]
    if not segs:
        return False
    width = 2.0 * hw
    pad = clearance_3w_factor * width + hw + 0.5
    min_bx = min(pt[0] for pt in meander_pts) - pad
    min_by = min(pt[1] for pt in meander_pts) - pad
    max_bx = max(pt[0] for pt in meander_pts) + pad
    max_by = max(pt[1] for pt in meander_pts) + pad
    for sn, sx1, sy1, sx2, sy2, shw in router._near_segs(layer, min_bx, min_by, max_bx, max_by):
        if sn == net:
            continue
        need_c2c = hw + shw + clearance_3w_factor * width
        f0, f1 = (sx1, sy1), (sx2, sy2)
        orig_d = (
            segment_to_segment_dist(orig_seg[0], orig_seg[1], f0, f1)
            if orig_seg is not None
            else need_c2c
        )
        if orig_d >= need_c2c - 1e-6:
            for a, b in segs:
                if segment_to_segment_dist(a, b, f0, f1) < need_c2c - 1e-6:
                    return False
        else:
            for a, b in segs:
                d = segment_to_segment_dist(a, b, f0, f1)
                if d < orig_d - 1e-4:
                    return False
                if (
                    orig_seg is not None
                    and segment_to_segment_dist(a, a, orig_seg[0], orig_seg[1]) > 0.05
                    and segment_to_segment_dist(b, b, orig_seg[0], orig_seg[1]) > 0.05
                    and d < need_c2c - 1e-6
                ):
                    return False
    return True


def _replace_router_segment(
    router: BoardRouter,
    net: str,
    layer: str,
    p1: tuple[float, float],
    p2: tuple[float, float],
    new_pts: list[tuple[float, float]],
    width: float,
) -> None:
    """Replace a new or unlocked preloaded segment with meander sub-segments, recording AST deletions."""
    hw = 0.5 * width
    removed_seg = None
    kept: list[tuple] = []
    for s in router.segs[layer]:
        if removed_seg is None and s[0] == net and _segs_match(s[1], s[2], s[3], s[4], p1, p2):
            removed_seg = s
            continue
        kept.append(s)
    router.segs[layer] = kept
    if removed_seg is not None:
        router._remove_seg_from_grid(layer, removed_seg)
        ast_node = router._unlocked_preloaded_seg_nodes.pop(id(removed_seg), None)
        if ast_node is not None:
            router._removed_pcb_nodes.append(ast_node)

    locked = router._should_lock(net, "signal")
    for idx, ns in enumerate(router.new_segments):
        if ns["net"] == net and ns["layer"] == layer and _segs_match(
            ns["start"][0], ns["start"][1], ns["end"][0], ns["end"][1], p1, p2
        ):
            locked = bool(ns.get("locked", locked))
            router.new_segments.pop(idx)
            break

    for a, b in zip(new_pts, new_pts[1:]):
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L <= 1e-4:
            continue
        seg = (net, a[0], a[1], b[0], b[1], hw)
        router.segs[layer].append(seg)
        router._index_seg(layer, seg)
        router.new_segments.append({
            "net": net,
            "layer": layer,
            "start": a,
            "end": b,
            "width_mm": _rf(width),
            "locked": locked,
            "role": "ddr",
        })
    router._rebuild_node_vecs_for_net(net)


def _segment_candidates_for_net(
    router: BoardRouter,
    net: str,
    rejected: set[tuple[str, str, int, int, int, int]],
) -> list[tuple[float, str, float, float, float, float, float]]:
    """Collect unlocked axis-aligned/45-deg segments >= 1.35 mm on `net`, sorted longest first."""
    locked_keys: set[tuple[str, int, int, int, int]] = set()
    for ns in router.new_segments:
        if ns.get("net") == net and ns.get("locked"):
            p1, p2 = ns["start"], ns["end"]
            locked_keys.add((ns["layer"], round(p1[0] * 100), round(p1[1] * 100), round(p2[0] * 100), round(p2[1] * 100)))
            locked_keys.add((ns["layer"], round(p2[0] * 100), round(p2[1] * 100), round(p1[0] * 100), round(p1[1] * 100)))

    cands: list[tuple[float, str, float, float, float, float, float]] = []
    for ly in router.layers:
        for seg in router.segs[ly]:
            sn, x1, y1, x2, y2, hw = seg
            if sn != net or id(seg) in router._preloaded_seg_ids:
                continue
            sk_dir = (ly, round(x1 * 100), round(y1 * 100), round(x2 * 100), round(y2 * 100))
            if sk_dir in locked_keys:
                continue
            key = (net, ly, round(x1 * 100), round(y1 * 100), round(x2 * 100), round(y2 * 100))
            if key in rejected:
                continue
            L = math.hypot(x2 - x1, y2 - y1)
            if L < 1.35:
                continue
            ux, uy = (x2 - x1) / L, (y2 - y1) / L
            is_axis = abs(ux) > 0.999 or abs(uy) > 0.999
            is_diag = abs(abs(ux) - 0.70710678) < 0.02 and abs(abs(uy) - 0.70710678) < 0.02
            if is_axis or is_diag:
                cands.append((L, ly, x1, y1, x2, y2, 2.0 * hw))
    cands.sort(key=lambda item: -item[0])
    return cands


def _find_partial_meander(router, net, layer, start, end, remaining, width, min_amplitude_mm):
    """Let several short open spans contribute to a large length correction."""
    for portion in (1.0, 0.5, 0.25, 0.125, 0.0625):
        delta = remaining * portion
        # Preserve the full-target fine correction, and bound coarse fallback work.
        if portion < 1.0 and delta < 0.25:
            break
        pts = None
        if delta >= 0.25:
            pts = router._try_chamfered_trombone_on_segment(net, layer, *start, *end, delta, width)
        if pts is None:
            pts = router._try_uniform_meander_on_segment(
                net, layer, *start, *end, delta, width, min_amp_mm=min_amplitude_mm
            )
        if pts is not None:
            return pts
    return None


def _tune_single_net(
    router: BoardRouter,
    net: str,
    delta_mm: float,
    *,
    min_amplitude_mm: float,
    tolerance_mm: float,
    clearance_3w_factor: float,
    max_passes: int,
) -> dict[str, Any]:
    """Iteratively add collision-free, 3W-cleared trombones/meanders to one lagging net."""
    start_len = router.net_elec_length(net)[2]
    cur_len = start_len
    goal_len = start_len + float(delta_mm)
    rejected: set[tuple[str, str, int, int, int, int]] = set()
    mods = 0

    for _ in range(max_passes):
        rem = goal_len - cur_len
        if rem <= tolerance_mm:
            break
        cands = _segment_candidates_for_net(router, net, rejected)
        placed = False
        for _, ly, x1, y1, x2, y2, width in cands:
            pts = _find_partial_meander(router, net, ly, (x1, y1), (x2, y2), rem, width, min_amplitude_mm)
            key = (net, ly, round(x1 * 100), round(y1 * 100), round(x2 * 100), round(y2 * 100))
            if pts is None:
                rejected.add(key)
                continue
            snap = router._snapshot_router_state()
            snap_unlocked = dict(router._unlocked_preloaded_seg_nodes)
            new_chain = [(x1, y1), *pts, (x2, y2)]
            _replace_router_segment(router, net, ly, (x1, y1), (x2, y2), new_chain, width)
            new_len = router.net_elec_length(net)[2]
            max_overshoot = min(0.03, tolerance_mm * 0.15)
            if new_len <= cur_len + 1e-4 or new_len > goal_len + max_overshoot:
                router._restore_router_state(snap)
                router._unlocked_preloaded_seg_nodes = snap_unlocked
                rejected.add(key)
                continue
            cur_len = new_len
            mods += 1
            placed = True
            break
        if not placed:
            break

    added = cur_len - start_len
    remaining = max(0.0, goal_len - cur_len)
    if remaining <= tolerance_mm:
        status = "matched"
    elif added <= 1e-4:
        status = "blocked"
    else:
        status = "partial"
    return {
        "net": net,
        "target_delta_mm": round(float(delta_mm), 4),
        "added_mm": round(added, 4),
        "remaining_mm": round(remaining, 4),
        "segments_modified": mods,
        "status": status,
    }


def apply_byte_lane_trombones(
    router: BoardRouter,
    targets: dict[str, float],
    *,
    min_amplitude_mm: float = DEFAULT_MIN_AMPLITUDE_MM,
    tolerance_mm: float = DEFAULT_TOLERANCE_MM,
    clearance_3w_factor: float = DEFAULT_CLEARANCE_3W_FACTOR,
    max_passes: int = 20,
) -> dict[str, Any]:
    """Apply 3W-cleared trombones/meanders to `targets` on `router` by wrapping meander checks."""
    orig_check = router._check_meander_polyline_ok

    eff_factor = clearance_3w_factor

    def _check_with_3w(
        short_net: str,
        layer: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        meander_pts: list[tuple[float, float]],
        hw: float,
    ) -> bool:
        if not orig_check(short_net, layer, x1, y1, x2, y2, meander_pts, hw):
            return False
        return _passes_3w_foreign_clearance(
            router, short_net, layer, meander_pts, hw, eff_factor, orig_seg=((x1, y1), (x2, y2)),
        )

    results: dict[str, dict[str, Any]] = {}
    total_mods = 0
    router._check_meander_polyline_ok = _check_with_3w  # type: ignore[method-assign]
    try:
        for net in sorted(targets, key=lambda name: (-targets[name], name)):
            delta_mm = float(targets[net])
            if delta_mm <= tolerance_mm:
                continue
            res = _tune_single_net(
                router,
                net,
                delta_mm,
                min_amplitude_mm=min_amplitude_mm,
                tolerance_mm=tolerance_mm,
                clearance_3w_factor=eff_factor,
                max_passes=max_passes,
            )
            results[net] = res
            total_mods += int(res["segments_modified"])

        if clearance_3w_factor > 2.0:
            eff_factor = 2.0
            for net in sorted(n for n, r in results.items() if r["status"] != "matched"):
                prev = results[net]
                rem = float(prev["remaining_mm"])
                if rem <= tolerance_mm:
                    continue
                res2 = _tune_single_net(
                    router,
                    net,
                    rem,
                    min_amplitude_mm=min_amplitude_mm,
                    tolerance_mm=tolerance_mm,
                    clearance_3w_factor=eff_factor,
                    max_passes=max_passes,
                )
                if int(res2["segments_modified"]) > 0:
                    total_mods += int(res2["segments_modified"])
                    results[net] = {
                        "net": net,
                        "target_delta_mm": prev["target_delta_mm"],
                        "added_mm": round(float(prev["added_mm"]) + float(res2["added_mm"]), 4),
                        "remaining_mm": res2["remaining_mm"],
                        "segments_modified": int(prev["segments_modified"]) + int(res2["segments_modified"]),
                        "status": res2["status"],
                    }
    finally:
        router._check_meander_polyline_ok = orig_check  # type: ignore[method-assign]

    tuned = sorted(n for n, r in results.items() if r["status"] == "matched")
    blocked = sorted(n for n, r in results.items() if r["status"] != "matched")
    return {
        "nets": results,
        "tuned_nets": tuned,
        "blocked_nets": blocked,
        "segments_modified": total_mods,
    }


def _connected_group_lengths(router: BoardRouter, group: dict[str, Any]) -> dict[str, float]:
    """Return measured lengths for nets in `group` whose pads form a single connected copper island."""
    raw = _measure_group_lengths_from_router(router, group)
    connected: dict[str, float] = {}
    for net, length_mm in raw.items():
        pads = router.net_pads.get(net) or ()
        if len(pads) >= 2 and len(router._net_connected_islands(net, pads)) > 1:
            continue
        connected[net] = length_mm
    return connected


def tune_length_groups_on_pcb(pcb_root: list, rules: RoutingRules, contract: dict[str, Any]) -> dict[str, Any]:
    """Run experimental byte-lane length tuning for all `contract['length_groups']` in place on `pcb_root`."""
    groups = list(contract.get("length_groups") or ())
    if not groups:
        return {"experimental": True, "scope_note": SCOPE_NOTE, "groups": [], "tuned_nets": [], "blocked_nets": [], "segments_modified": 0}

    router = BoardRouter(pcb_root, rules, contract=contract)
    group_reports: list[dict[str, Any]] = []
    all_tuned: list[str] = []
    all_blocked: list[str] = []
    total_mods = 0

    for group in groups:
        name = str(group.get("name") or "")
        ref_net = str(group.get("reference_net") or "")
        tol = float(group.get("tolerance_mm", DEFAULT_TOLERANCE_MM))
        min_amp = float(group.get("min_amplitude_mm", DEFAULT_MIN_AMPLITUDE_MM))
        before_lengths = _measure_group_lengths_from_router(router, group)
        connected_before = _connected_group_lengths(router, group)
        tune_tol = round(tol * 0.50, 4)
        targets = compute_tuning_targets(connected_before, ref_net, tolerance_mm=tune_tol)
        apply_res = apply_byte_lane_trombones(
            router,
            targets,
            min_amplitude_mm=min_amp,
            tolerance_mm=tune_tol,
            clearance_3w_factor=DEFAULT_CLEARANCE_3W_FACTOR,
        )
        merged_nets = dict(apply_res["nets"])
        group_mods = int(apply_res["segments_modified"])

        mid_lengths = _connected_group_lengths(router, group)
        if mid_lengths and (max(mid_lengths.values()) - min(mid_lengths.values())) > tol + 1e-6:
            follow_tol = round(tol * 0.60, 4)
            follow_targets = compute_tuning_targets(mid_lengths, ref_net, tolerance_mm=follow_tol)
            if follow_targets:
                follow_res = apply_byte_lane_trombones(
                    router,
                    follow_targets,
                    min_amplitude_mm=min_amp,
                    tolerance_mm=follow_tol,
                    clearance_3w_factor=DEFAULT_CLEARANCE_3W_FACTOR,
                )
                group_mods += int(follow_res["segments_modified"])
                for fnet, fdetail in follow_res["nets"].items():
                    merged_nets[fnet] = fdetail

        total_mods += group_mods
        all_tuned.extend(sorted(n for n, r in merged_nets.items() if r["status"] == "matched"))
        all_blocked.extend(sorted(n for n, r in merged_nets.items() if r["status"] != "matched"))
        group_reports.append({
            "name": name,
            "reference_net": ref_net,
            "tolerance_mm": round(tol, 4),
            "before_lengths_mm": before_lengths,
            "targets_mm": targets,
            "tuning": merged_nets,
        })

    if total_mods > 0:
        router.emit_to_pcb_ast()

    for idx, group in enumerate(groups):
        after_lengths = _measure_group_lengths_from_router(router, group)
        vals = list(after_lengths.values())
        skew = round((max(vals) - min(vals)) if vals else 0.0, 4)
        group_reports[idx]["after_lengths_mm"] = after_lengths
        group_reports[idx]["skew_after_mm"] = skew
        group_reports[idx]["within_limit"] = skew <= float(group_reports[idx]["tolerance_mm"]) + 1e-6

    return {
        "experimental": True,
        "scope_note": SCOPE_NOTE,
        "groups": group_reports,
        "tuned_nets": sorted(set(all_tuned)),
        "blocked_nets": sorted(set(all_blocked)),
        "segments_modified": total_mods,
    }
