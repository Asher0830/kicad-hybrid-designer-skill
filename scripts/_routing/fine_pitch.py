"""Fine-pitch connector trumpet/rear-GND fanout and ordered diff-pair bundle routing (stdlib only)."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any


def _rf(val: float) -> float:
    return round(float(val), 4)


def _octilinear_connector_pts(
    x1: float, y1: float, x2: float, y2: float, *, horiz_first: bool = True
) -> list[tuple[float, float]]:
    dx = x2 - x1
    dy = y2 - y1
    adx, ady = abs(dx), abs(dy)
    if adx < 1e-4 or ady < 1e-4 or abs(adx - ady) < 1e-4:
        return [(_rf(x1), _rf(y1)), (_rf(x2), _rf(y2))]
    diag = min(adx, ady)
    sx = 1.0 if dx > 0 else -1.0
    sy = 1.0 if dy > 0 else -1.0
    if horiz_first:
        mid = (_rf(x2 - sx * diag), _rf(y1)) if adx > ady else (_rf(x1), _rf(y2 - sy * diag))
    else:
        mid = (_rf(x1 + sx * diag), _rf(y2)) if adx > ady else (_rf(x1 + sx * diag), _rf(y1))
    pts = [(_rf(x1), _rf(y1))]
    if math.hypot(mid[0] - pts[-1][0], mid[1] - pts[-1][1]) > 1e-4:
        pts.append(mid)
    end = (_rf(x2), _rf(y2))
    if math.hypot(end[0] - pts[-1][0], end[1] - pts[-1][1]) > 1e-4:
        pts.append(end)
    return pts


def _dedup_poly(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for p in pts:
        rp = (_rf(p[0]), _rf(p[1]))
        if not out or math.hypot(rp[0] - out[-1][0], rp[1] - out[-1][1]) > 1e-4:
            out.append(rp)
    return out


def fanout_fine_pitch_connectors(router: Any) -> dict[str, Any]:
    """Emit collision-free symmetric 45-degree trumpet flares on linear fine-pitch (<= 0.55 mm) connectors."""
    pads_by_ref: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in router.pads:
        if p.get("ptype") == "smd" and p.get("net"):
            pads_by_ref[str(p.get("ref") or "")].append(p)

    flared = 0
    connectors: list[str] = []
    for ref in sorted(pads_by_ref):
        fp_info = router.fp_info.get(ref) or {}
        min_p = fp_info.get("min_pitch_mm")
        if min_p is None or float(min_p) > 0.55:
            continue
        pads = pads_by_ref[ref]
        if len(pads) < 4:
            continue
        xs = [float(p["x"]) for p in pads]
        ys = [float(p["y"]) for p in pads]
        span_x, span_y = max(xs) - min(xs), max(ys) - min(ys)
        if span_x > 3.0 and span_y > 3.0 and len(pads) >= 16:
            fp_name = str(fp_info.get("footprint") or "").upper()
            if any(k in fp_name for k in ("BGA", "FTG", "FBGA", "QFN", "LQFP")):
                continue
        connectors.append(ref)
        cx = float(fp_info.get("x_mm", 0.5 * (min(xs) + max(xs))))
        cy = float(fp_info.get("y_mm", 0.5 * (min(ys) + max(ys))))
        vertical_row = span_y >= span_x
        ordered = sorted(pads, key=lambda p: float(p["y"]) if vertical_row else float(p["x"]))
        mid_idx = 0.5 * (len(ordered) - 1)
        for idx, p in enumerate(ordered):
            net = str(p["net"])
            if net in router.gnd_net_names:
                continue
            ly = p["layers"][0] if p.get("layers") else "F.Cu"
            w = min(0.16, float(router.net_track_width(net)))
            hw = 0.5 * w
            px, py = float(p["x"]), float(p["y"])
            out_sign = 1.0 if ((px >= cx) if vertical_row else (py >= cy)) else -1.0
            flare = (idx - mid_idx) * 0.12
            if vertical_row:
                tx, ty = _rf(px + out_sign * 1.1), _rf(py + flare)
            else:
                tx, ty = _rf(px + flare), _rf(py + out_sign * 1.1)
            pts = _octilinear_connector_pts(px, py, tx, ty, horiz_first=vertical_row)
            ok = all(
                router.seg_ok(net, ly, a[0], a[1], b[0], b[1], hw, stub_mode=True, ignore_pad_ids={id(p)})
                for a, b in zip(pts, pts[1:])
            )
            if ok:
                router.commit_polyline(net, ly, pts, w, role="fanout")
                flared += 1
    return {"connectors": connectors, "flared_pads": flared}


def _pair_endpoint_refs(
    router: Any, p_net: str, n_net: str
) -> tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    pp = list(router.net_pads.get(p_net) or ())
    pn = list(router.net_pads.get(n_net) or ())
    if len(pp) != 2 or len(pn) != 2:
        return None
    refs_p = {str(p.get("ref") or ""): p for p in pp}
    refs_n = {str(p.get("ref") or ""): p for p in pn}
    common = sorted(set(refs_p) & set(refs_n))
    if len(common) != 2:
        return None
    ra, rb = common[0], common[1]
    return ra, rb, refs_p[ra], refs_n[ra], refs_p[rb], refs_n[rb]


def detect_diff_pair_bundles(router: Any) -> list[dict[str, Any]]:
    """Group >= 2 two-pin differential pairs sharing endpoint components `(ref_a, ref_b)`."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for base, sides in sorted(router.diff_pairs.items()):
        p_net, n_net = sides["P"], sides["N"]
        info = _pair_endpoint_refs(router, p_net, n_net)
        if info is None:
            continue
        ra, rb, pa, na, pb, nb = info
        pitch_a = float((router.fp_info.get(ra) or {}).get("min_pitch_mm") or 9.9)
        pitch_b = float((router.fp_info.get(rb) or {}).get("min_pitch_mm") or 9.9)
        if pitch_b < pitch_a:
            ra, rb, pa, na, pb, nb = rb, ra, pb, nb, pa, na
        groups[(ra, rb)].append(
            {
                "base": base,
                "p_net": p_net,
                "n_net": n_net,
                "src_p": pa,
                "src_n": na,
                "dst_p": pb,
                "dst_n": nb,
                "src_mid": (0.5 * (pa["x"] + na["x"]), 0.5 * (pa["y"] + na["y"])),
                "dst_mid": (0.5 * (pb["x"] + nb["x"]), 0.5 * (pb["y"] + nb["y"])),
            }
        )

    bundles: list[dict[str, Any]] = []
    for (src_ref, dst_ref), items in sorted(groups.items()):
        if len(items) < 2:
            continue
        dx_m = abs(items[0]["dst_mid"][0] - items[0]["src_mid"][0])
        dy_m = abs(items[0]["dst_mid"][1] - items[0]["src_mid"][1])
        horiz_flow = dx_m >= dy_m
        items.sort(key=lambda it: it["src_mid"][1] if horiz_flow else it["src_mid"][0])
        bundles.append(
            {
                "src_ref": src_ref,
                "dst_ref": dst_ref,
                "horiz_flow": horiz_flow,
                "pairs": items,
            }
        )
    return bundles


def fanout_interleaved_connector_gnd_inward(router: Any) -> dict[str, Any]:
    """Fan out GND SMD pads interleaved inside bundle connectors toward the rear side away from diff pairs."""
    if not router.allow_vias or not router.plane_layers:
        return {"vias_placed": 0, "connectors": []}
    plane_ly = "In1.Cu" if "In1.Cu" in router.plane_layers else sorted(router.plane_layers)[0]
    vias_placed = 0
    touched_refs: list[str] = []
    for b in detect_diff_pair_bundles(router):
        src_ref = b["src_ref"]
        horiz = bool(b["horiz_flow"])
        pairs = b["pairs"]
        trans_vals = [float(p["src_p"]["y"] if horiz else p["src_p"]["x"]) for p in pairs] + [
            float(p["src_n"]["y"] if horiz else p["src_n"]["x"]) for p in pairs
        ]
        t_min, t_max = min(trans_vals) - 0.8, max(trans_vals) + 0.8
        flow_src = sum(p["src_mid"][0 if horiz else 1] for p in pairs) / len(pairs)
        flow_dst = sum(p["dst_mid"][0 if horiz else 1] for p in pairs) / len(pairs)
        rear_sign = -1.0 if flow_dst >= flow_src else 1.0
        gnd_pads = [
            p for p in router.pads
            if str(p.get("ref") or "") == src_ref
            and p.get("ptype") == "smd"
            and str(p.get("net") or "") in router.gnd_net_names
            and t_min <= float(p["y"] if horiz else p["x"]) <= t_max
        ]
        for pad in gnd_pads:
            if id(pad) in router.bga_fanned_pad_ids or (src_ref, str(pad.get("pnum") or "")) in router.locked_pad_nets:
                continue
            net = str(pad["net"])
            pad_ly = pad["layers"][0] if pad.get("layers") else "F.Cu"
            px, py = float(pad["x"]), float(pad["y"])
            ext = float(pad["hw"] if horiz else pad["hh"])
            w_stub = min(0.25, max(0.15, float(router.net_track_width(net))))
            hw_stub = 0.5 * w_stub
            placed = False
            for dist in (ext + 0.55, ext + 0.90, ext + 1.30, ext + 1.75):
                for stag in (0.0, 0.25, -0.25, 0.5, -0.5):
                    if horiz:
                        vx, vy = _rf(px + rear_sign * dist), _rf(py + stag)
                        tip = (_rf(px + rear_sign * (ext + 0.15)), _rf(py))
                    else:
                        vx, vy = _rf(px + stag), _rf(py + rear_sign * dist)
                        tip = (_rf(px), _rf(py + rear_sign * (ext + 0.15)))
                    if not router.point_ok(net, plane_ly, vx, vy, hw_stub, is_via=True, stub_mode=True):
                        continue
                    pts = _dedup_poly([(px, py), tip] + _octilinear_connector_pts(tip[0], tip[1], vx, vy, horiz_first=horiz)[1:])
                    if _poly_ok(router, net, pad_ly, pts, hw_stub, {id(pad)}, stub_mode=True):
                        router.commit_polyline(net, pad_ly, pts, w_stub, vias=[(vx, vy)], role="fanout")
                        router.bga_fanned_pad_ids.add(id(pad))
                        vias_placed += 1
                        placed = True
                        break
                if placed:
                    break
        if gnd_pads:
            touched_refs.append(src_ref)
    return {"vias_placed": vias_placed, "connectors": touched_refs}


def _poly_ok(
    router: Any,
    net: str,
    layer: str,
    pts: list[tuple[float, float]],
    hw: float,
    ignore_ids: set[int],
    *,
    stub_mode: bool = False,
) -> bool:
    for a, b in zip(pts, pts[1:]):
        if math.hypot(b[0] - a[0], b[1] - a[1]) <= 1e-5:
            continue
        if not router.seg_ok(net, layer, a[0], a[1], b[0], b[1], hw, stub_mode=stub_mode, ignore_pad_ids=ignore_ids):
            return False
    return True


def _bga_outer_coord(router: Any, ref: str, horiz: bool, sx_sign: float) -> float | None:
    pads = [p for p in router.pads if str(p.get("ref") or "") == ref and p.get("ptype") == "smd"]
    if len(pads) < 16:
        return None
    coords = [float(p["x"] if horiz else p["y"]) for p in pads]
    return _rf((min(coords) - 0.9) if sx_sign > 0 else (max(coords) + 0.9))


def _escape_dst_pad_horiz(
    pad: dict[str, Any], outer_x: float, sx_sign: float, jog_dir: float
) -> list[tuple[float, float]]:
    bx, by = float(pad["x"]), float(pad["y"])
    dist = abs(bx - outer_x)
    if dist <= 1.05:
        return _dedup_poly([(_rf(bx), _rf(by)), (_rf(outer_x), _rf(by))])
    if dist <= 2.15:
        jog_y = _rf(by + jog_dir * 0.5)
        return _dedup_poly([(_rf(bx), _rf(by)), (_rf(bx - sx_sign * 0.5), jog_y), (_rf(outer_x), jog_y)])
    jog_y = _rf(by + jog_dir * 0.5)
    return _dedup_poly([(_rf(bx), _rf(by)), (_rf(bx - sx_sign * 0.5), jog_y), (_rf(outer_x), jog_y)])


def _compute_bundle_lanes(pairs: list[dict[str, Any]], horiz: bool, w_diff: float, gap_mm: float) -> list[float]:
    min_sep = max(0.48, 3.0 * w_diff + 0.06) + w_diff + gap_mm + 0.12
    idx_t = 1 if horiz else 0
    anchors = [float(p["dst_mid"][idx_t]) for p in pairs]
    lanes = list(anchors)
    for i in range(1, len(lanes)):
        if lanes[i] < lanes[i - 1] + min_sep:
            lanes[i] = lanes[i - 1] + min_sep
    avg_shift = (sum(anchors) - sum(lanes)) / len(lanes)
    return [_rf(v + avg_shift) for v in lanes]


def _make_coupled_horiz_transition(
    x_start: float,
    y_p: float,
    y_n: float,
    p_lane: float,
    n_lane: float,
    sx_sign: float,
    cc_mm: float,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], float]:
    """Build horizontal + 45-degree transitions from `(x_start, y_p/y_n)` to `(x_end, p_lane/n_lane)` with zero vertical segments."""
    if y_p <= y_n:
        y_top, y_bot = y_p, y_n
        y_top_d, y_bot_d = p_lane, n_lane
        p_is_top = True
    else:
        y_top, y_bot = y_n, y_p
        y_top_d, y_bot_d = n_lane, p_lane
        p_is_top = False

    dy_top = y_top_d - y_top
    dy_bot = y_bot_d - y_bot
    target_diag_dy = (cc_mm + 0.06) * math.sqrt(2.0)
    sep_src = y_bot - y_top
    extra_sep = max(0.0, sep_src - target_diag_dy)

    if dy_top < -1e-4 and dy_bot < -1e-4:
        xb_top = _rf(x_start + sx_sign * extra_sep)
        xb_bot = _rf(x_start)
    elif dy_top > 1e-4 and dy_bot > 1e-4:
        xb_top = _rf(x_start)
        xb_bot = _rf(x_start + sx_sign * extra_sep)
    else:
        xb_top = _rf(x_start)
        xb_bot = _rf(x_start)

    xf_top = _rf(xb_top + sx_sign * abs(dy_top))
    xf_bot = _rf(xb_bot + sx_sign * abs(dy_bot))
    x_end = _rf((max(xf_top, xf_bot) if sx_sign > 0 else min(xf_top, xf_bot)) + sx_sign * 0.4)

    top_pts = _dedup_poly([(x_start, y_top), (xb_top, y_top), (xf_top, y_top_d), (x_end, y_top_d)])
    bot_pts = _dedup_poly([(x_start, y_bot), (xb_bot, y_bot), (xf_bot, y_bot_d), (x_end, y_bot_d)])
    return (top_pts, bot_pts, x_end) if p_is_top else (bot_pts, top_pts, x_end)


def _try_horiz_river_candidate(
    router: Any,
    pair: dict[str, Any],
    layer: str,
    w_diff: float,
    eff_gap: float,
    lane_coord: float,
    dst_ref: str,
    pair_x_off: float,
) -> bool:
    p_net, n_net = pair["p_net"], pair["n_net"]
    sp, sn, dp, dn = pair["src_p"], pair["src_n"], pair["dst_p"], pair["dst_n"]
    hw = 0.5 * w_diff
    cc_mm = w_diff + eff_gap
    half_cc = 0.5 * cc_mm
    src_x = 0.5 * (sp["x"] + sn["x"])
    dst_x = 0.5 * (dp["x"] + dn["x"])
    sx_sign = 1.0 if dst_x >= src_x else -1.0
    p_sign = -1.0 if (sp["y"] <= sn["y"]) else 1.0
    n_sign = -p_sign
    src_ext = max(float(sp["hw"]), float(sn["hw"]))
    src_tip_x = _rf(src_x + sx_sign * (src_ext + 0.15 + pair_x_off))
    dst_outer_x = _bga_outer_coord(router, dst_ref, True, sx_sign)
    if dst_outer_x is None:
        dst_outer_x = _rf(dst_x - sx_sign * 1.4)
    p_lane = _rf(lane_coord + p_sign * half_cc)
    n_lane = _rf(lane_coord + n_sign * half_cc)
    ign_p, ign_n = {id(sp), id(dp)}, {id(sn), id(dn)}

    p_src_tr, n_src_tr, lead_x = _make_coupled_horiz_transition(src_tip_x, float(sp["y"]), float(sn["y"]), p_lane, n_lane, sx_sign, cc_mm)
    p_src_esc = _dedup_poly([(float(sp["x"]), float(sp["y"]))] + p_src_tr)
    n_src_esc = _dedup_poly([(float(sn["x"]), float(sn["y"]))] + n_src_tr)

    jog_cands = [(1.0, -1.0), (-1.0, 1.0), (1.0, 1.0), (-1.0, -1.0)]
    jog_scored: list[tuple[int, list[tuple[float, float]], list[tuple[float, float]]]] = []
    for jp, jn in jog_cands:
        pd_esc = _escape_dst_pad_horiz(dp, dst_outer_x, sx_sign, jp)
        nd_esc = _escape_dst_pad_horiz(dn, dst_outer_x, sx_sign, jn)
        same_ord = 0 if (pd_esc[-1][1] - nd_esc[-1][1]) * (p_lane - n_lane) >= -1e-6 else 1
        jog_scored.append((same_ord, pd_esc, nd_esc))
    jog_scored.sort(key=lambda item: item[0])

    for same_ord, p_dst, n_dst in jog_scored:
        if same_ord != 0 and abs(p_dst[-1][1] - n_dst[-1][1]) < 0.01:
            continue
        p_dst_r, n_dst_r, tail_x = _make_coupled_horiz_transition(dst_outer_x, p_dst[-1][1], n_dst[-1][1], p_lane, n_lane, -sx_sign, cc_mm)
        if (tail_x - lead_x) * sx_sign <= 0.5:
            continue
        p_dst_esc = _dedup_poly(list(reversed(p_dst_r)) + list(reversed(p_dst[:-1])))
        n_dst_esc = _dedup_poly(list(reversed(n_dst_r)) + list(reversed(n_dst[:-1])))
        p_trunk = [(lead_x, p_lane), (tail_x, p_lane)]
        n_trunk = [(lead_x, n_lane), (tail_x, n_lane)]
        if not (
            _poly_ok(router, p_net, layer, p_src_esc, hw, ign_p, stub_mode=True)
            and _poly_ok(router, p_net, layer, p_trunk, hw, ign_p, stub_mode=False)
            and _poly_ok(router, p_net, layer, p_dst_esc, hw, ign_p, stub_mode=True)
        ):
            continue
        p_all = _dedup_poly(p_src_esc + p_trunk[1:] + p_dst_esc[1:])
        snap = router._snapshot_router_state()
        router.commit_polyline(p_net, layer, p_all, w_diff, role="diff", preserve_geometry=True)
        if (
            _poly_ok(router, n_net, layer, n_src_esc, hw, ign_n, stub_mode=True)
            and _poly_ok(router, n_net, layer, n_trunk, hw, ign_n, stub_mode=False)
            and _poly_ok(router, n_net, layer, n_dst_esc, hw, ign_n, stub_mode=True)
        ):
            n_all = _dedup_poly(n_src_esc + n_trunk[1:] + n_dst_esc[1:])
            router.commit_polyline(n_net, layer, n_all, w_diff, role="diff", preserve_geometry=True)
            return True
        router._restore_router_state(snap)
    return False


def _try_river_route_pair(
    router: Any,
    pair: dict[str, Any],
    layer: str,
    w_diff: float,
    gap_mm: float,
    horiz_flow: bool,
    lane_coord: float,
    dst_ref: str,
    base_x_off: float = 0.0,
) -> bool:
    """Route one diff pair with straight pad-tip exit, coupled 45-deg transitions, and 3W-safe open-board trunk."""
    p_net, n_net = pair["p_net"], pair["n_net"]
    eff_gap = max(gap_mm, float(router.req_clearance(p_net, n_net))) + 0.004
    if horiz_flow:
        x_offs = [base_x_off]
        for cand_x in (base_x_off + 0.6, 0.0, 0.75, 1.5):
            if all(abs(cand_x - prev) > 0.05 for prev in x_offs):
                x_offs.append(cand_x)
        for lane_shift in (0.0, -0.25, 0.25, -0.5, 0.5):
            for x_off in x_offs:
                if _try_horiz_river_candidate(router, pair, layer, w_diff, eff_gap, lane_coord + lane_shift, dst_ref, x_off):
                    return True
        return False

    sp, sn, dp, dn = pair["src_p"], pair["src_n"], pair["dst_p"], pair["dst_n"]
    hw = 0.5 * w_diff
    half_cc = 0.5 * (w_diff + eff_gap)
    src_y = 0.5 * (sp["y"] + sn["y"])
    dst_y = 0.5 * (dp["y"] + dn["y"])
    ign_p, ign_n = {id(sp), id(dp)}, {id(sn), id(dn)}
    sy_sign = 1.0 if dst_y >= src_y else -1.0
    p_sign = -1.0 if (sp["x"] <= sn["x"]) else 1.0
    n_sign = -p_sign
    entry_y = _rf(src_y + sy_sign * (max(float(sp["hh"]), float(sn["hh"])) + 0.15))
    exit_y = _rf(dst_y - sy_sign * 1.4)
    if (dst_y - src_y) * (exit_y - entry_y) <= 0.0:
        return False
    p_lane = _rf(lane_coord + p_sign * half_cc)
    n_lane = _rf(lane_coord + n_sign * half_cc)
    p_pts = _dedup_poly([(sp["x"], sp["y"]), (sp["x"], entry_y)] + _octilinear_connector_pts(sp["x"], entry_y, p_lane, entry_y + sy_sign * 1.0, horiz_first=False)[1:] + [(p_lane, exit_y)] + _octilinear_connector_pts(p_lane, exit_y, dp["x"], dp["y"], horiz_first=False)[1:])
    n_pts = _dedup_poly([(sn["x"], sn["y"]), (sn["x"], entry_y)] + _octilinear_connector_pts(sn["x"], entry_y, n_lane, entry_y + sy_sign * 1.0, horiz_first=False)[1:] + [(n_lane, exit_y)] + _octilinear_connector_pts(n_lane, exit_y, dn["x"], dn["y"], horiz_first=False)[1:])
    if not _poly_ok(router, p_net, layer, p_pts, hw, ign_p, stub_mode=True):
        return False
    snap = router._snapshot_router_state()
    router.commit_polyline(p_net, layer, p_pts, w_diff, role="diff", preserve_geometry=True)
    if not _poly_ok(router, n_net, layer, n_pts, hw, ign_n, stub_mode=True):
        router._restore_router_state(snap)
        return False
    router.commit_polyline(n_net, layer, n_pts, w_diff, role="diff", preserve_geometry=True)
    return True


def _outer_first_indices(count: int) -> list[int]:
    out: list[int] = []
    lo, hi = 0, count - 1
    while lo <= hi:
        out.append(lo)
        if hi != lo:
            out.append(hi)
        lo += 1
        hi -= 1
    return out


def route_diff_pair_bundles(
    router: Any,
    default_layer: str,
    sig_layers: list[str],
    diff_reports_by_base: dict[str, dict[str, Any]],
    diff_route_cfg: dict[str, dict[str, Any]],
    *,
    target_nets: set[str] | None = None,
    critical_only: bool = False,
    lock_cls_set: set[str] | None = None,
) -> dict[str, Any]:
    """Route multi-pair differential bundles in 2 passes (river all, then A* fallback, then equalize)."""
    bundles = detect_diff_pair_bundles(router)
    routed_bases: set[str] = set()
    routed_nets: list[str] = []
    bundle_summaries: list[dict[str, Any]] = []
    lock_set = lock_cls_set or set()

    for b in bundles:
        pairs = b["pairs"]
        horiz = bool(b["horiz_flow"])
        w0 = max(router.net_track_width(pairs[0]["p_net"]), router.net_track_width(pairs[0]["n_net"]))
        g0 = float(router.diff_pair_gaps.get(pairs[0]["base"], 0.15))
        lanes = _compute_bundle_lanes(pairs, horiz, w0, g0)
        b_info: dict[str, Any] = {
            "src_ref": b["src_ref"],
            "dst_ref": b["dst_ref"],
            "order": [p["base"] for p in pairs],
            "river_routed": [],
            "astar_fallback": [],
        }
        order_idxs = _outer_first_indices(len(pairs))
        up_rank = 0
        dn_rank = 0
        x_offs_by_idx: dict[int, float] = {}
        for idx in order_idxs:
            src_t = float(pairs[idx]["src_mid"][1 if horiz else 0])
            if lanes[idx] < src_t - 0.1:
                x_offs_by_idx[idx] = _rf(up_rank * 0.75)
                up_rank += 1
            elif lanes[idx] > src_t + 0.1:
                x_offs_by_idx[idx] = _rf(dn_rank * 0.75)
                dn_rank += 1
            else:
                x_offs_by_idx[idx] = 0.0

        active_items: list[tuple[int, dict[str, Any], float, dict[str, Any]]] = []
        fallback_items: list[tuple[int, dict[str, Any], float, dict[str, Any]]] = []
        for idx in order_idxs:
            pair = pairs[idx]
            base = pair["base"]
            p_net, n_net = pair["p_net"], pair["n_net"]
            if target_nets is not None and p_net not in target_nets and n_net not in target_nets:
                continue
            if critical_only:
                p_ncs = {c.upper() for c in router.rules.net_classes(p_net)}
                n_ncs = {c.upper() for c in router.rules.net_classes(n_net)}
                if "DIFF_PAIR" not in lock_set and not ((p_ncs | n_ncs) & lock_set):
                    continue
            w_diff = max(router.net_track_width(p_net), router.net_track_width(n_net))
            gap_mm = float(router.diff_pair_gaps.get(base, 0.15))
            diff_allow_vias = router.allow_vias and (not router.forbid_diff_vias)
            d_cfg = {
                "p_net": p_net,
                "n_net": n_net,
                "width": w_diff,
                "layers": [default_layer] if router.allow_vias else sig_layers,
                "diff_allow_vias": diff_allow_vias,
                "prefer_layer": default_layer,
            }
            diff_route_cfg[base] = d_cfg
            active_items.append((idx, pair, w_diff, d_cfg))
            if _try_river_route_pair(
                router, pair, default_layer, w_diff, gap_mm, horiz, lanes[idx], b["dst_ref"], base_x_off=x_offs_by_idx[idx]
            ):
                b_info["river_routed"].append(base)
            else:
                fallback_items.append((idx, pair, w_diff, d_cfg))

        for _, pair, w_diff, d_cfg in fallback_items:
            router.route_diff_pair_coupled(
                pair["p_net"], pair["n_net"], w_diff, d_cfg["layers"],
                allow_vias=False, prefer_layer=default_layer,
                gnd_stitch=d_cfg["diff_allow_vias"], fallback_vias=d_cfg["diff_allow_vias"],
            )
            b_info["astar_fallback"].append(pair["base"])

        for _, pair, _, _ in active_items:
            base = pair["base"]
            p_net, n_net = pair["p_net"], pair["n_net"]
            skew_lim = float(router.diff_skew_limits.get(base, 0.15))
            eq_res = router.equalize_diff_pair(p_net, n_net, max_skew_mm=skew_lim)
            eq_res["pair"] = base
            diff_reports_by_base[base] = eq_res
            routed_bases.add(base)
            routed_nets.extend((p_net, n_net))
        bundle_summaries.append(b_info)

    router.flush_pending_stitch_vias()
    return {"bundles": bundle_summaries, "routed_bases": routed_bases, "routed_nets": routed_nets}


__all__ = [
    "detect_diff_pair_bundles",
    "fanout_fine_pitch_connectors",
    "fanout_interleaved_connector_gnd_inward",
    "route_diff_pair_bundles",
]
