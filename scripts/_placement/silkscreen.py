"""Silkscreen Reference designator collision avoidance for KiCad PCB ASTs."""

from __future__ import annotations

import math
from typing import Any

from _sexp import find_all_sub, find_sub

from .geometry import local_to_board_xy

BBox = tuple[float, float, float, float]


def _board_to_local_xy(
    wx: float, wy: float, fx: float, fy: float, rot: float
) -> tuple[float, float]:
    """Inverse of local_to_board_xy (KiCad Y-down CCW rotation)."""
    rad = math.radians(rot)
    ca, sa = math.cos(rad), math.sin(rad)
    dx, dy = wx - fx, wy - fy
    return dx * ca - dy * sa, dx * sa + dy * ca


def _fmt_num(val: float) -> str:
    txt = f"{val:.3f}".rstrip("0").rstrip(".")
    return "0" if txt in ("", "-0") else txt


def _box_overlap_area(a: BBox, b: BBox) -> float:
    ox = min(a[2], b[2]) - max(a[0], b[0])
    if ox <= 0.0:
        return 0.0
    oy = min(a[3], b[3]) - max(a[1], b[1])
    return ox * oy if oy > 0.0 else 0.0


def _merge_boxes(boxes: list[BBox]) -> BBox | None:
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _extract_board_bbox(pcb_root: list[Any]) -> BBox | None:
    xs: list[float] = []
    ys: list[float] = []
    for node in pcb_root[1:]:
        if not (isinstance(node, list) and node):
            continue
        tag = node[0]
        if tag not in ("gr_line", "gr_rect", "gr_arc", "gr_poly"):
            continue
        ly = find_sub(node, "layer")
        if not (ly and len(ly) >= 2 and str(ly[1]) == "Edge.Cuts"):
            continue
        for key in ("start", "mid", "end"):
            pt = find_sub(node, key)
            if pt and len(pt) >= 3:
                xs.append(float(pt[1]))
                ys.append(float(pt[2]))
        pts = find_sub(node, "pts")
        if pts:
            for xy in find_all_sub(pts, "xy"):
                if len(xy) >= 3:
                    xs.append(float(xy[1]))
                    ys.append(float(xy[2]))
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def _pad_world_bbox(
    pad: list[Any], fx: float, fy: float, frot: float, margin: float
) -> tuple[BBox, bool, bool]:
    at = find_sub(pad, "at")
    sz = find_sub(pad, "size")
    px = float(at[1]) if at and len(at) >= 3 else 0.0
    py = float(at[2]) if at and len(at) >= 3 else 0.0
    prot = float(at[3]) if at and len(at) >= 4 else frot
    sx = float(sz[1]) if sz and len(sz) >= 3 else 0.5
    sy = float(sz[2]) if sz and len(sz) >= 3 else 0.5
    wx, wy = local_to_board_xy(px, py, fx, fy, frot)
    rad = math.radians(prot)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    hx = 0.5 * (sx * ca + sy * sa) + margin
    hy = 0.5 * (sx * sa + sy * ca) + margin
    layers_node = find_sub(pad, "layers")
    layers = [str(x) for x in layers_node[1:]] if layers_node else []
    ptype = str(pad[2]) if len(pad) >= 3 else ""
    is_thru = ptype in ("thru_hole", "np_thru_hole") or any(
        ly.startswith("*.") for ly in layers
    )
    on_f = is_thru or any(ly in ("F.Cu", "F.Mask") for ly in layers)
    on_b = is_thru or any(ly in ("B.Cu", "B.Mask") for ly in layers)
    return (wx - hx, wy - hy, wx + hx, wy + hy), on_f, on_b


def _graphic_world_bbox(
    node: list[Any], fx: float, fy: float, frot: float, margin: float
) -> BBox | None:
    tag = node[0]
    w_node = find_sub(node, "width")
    stroke = find_sub(node, "stroke")
    sw = float(w_node[1]) if w_node and len(w_node) >= 2 else 0.12
    if stroke:
        st_w = find_sub(stroke, "width")
        if st_w and len(st_w) >= 2:
            sw = float(st_w[1])
    pad_m = 0.5 * sw + margin
    pts: list[tuple[float, float]] = []
    if tag in ("fp_line", "fp_rect", "fp_arc", "gr_line", "gr_rect", "gr_arc"):
        for key in ("start", "mid", "end"):
            pt = find_sub(node, key)
            if pt and len(pt) >= 3:
                lx, ly = float(pt[1]), float(pt[2])
                pts.append(
                    local_to_board_xy(lx, ly, fx, fy, frot) if tag.startswith("fp_") else (lx, ly)
                )
    elif tag in ("fp_circle", "gr_circle"):
        c_pt = find_sub(node, "center")
        e_pt = find_sub(node, "end")
        if c_pt and e_pt and len(c_pt) >= 3 and len(e_pt) >= 3:
            cx, cy = float(c_pt[1]), float(c_pt[2])
            ex, ey = float(e_pt[1]), float(e_pt[2])
            r = math.hypot(ex - cx, ey - cy)
            wx, wy = local_to_board_xy(cx, cy, fx, fy, frot) if tag.startswith("fp_") else (cx, cy)
            return (wx - r - pad_m, wy - r - pad_m, wx + r + pad_m, wy + r + pad_m)
    elif tag in ("fp_poly", "gr_poly"):
        pts_node = find_sub(node, "pts")
        if pts_node:
            for xy in find_all_sub(pts_node, "xy"):
                if len(xy) >= 3:
                    lx, ly = float(xy[1]), float(xy[2])
                    pts.append(
                        local_to_board_xy(lx, ly, fx, fy, frot) if tag.startswith("fp_") else (lx, ly)
                    )
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs) - pad_m, min(ys) - pad_m, max(xs) + pad_m, max(ys) + pad_m)


def _find_ref_node(fp: list[Any]) -> tuple[list[Any] | None, str]:
    for child in fp[1:]:
        if not (isinstance(child, list) and len(child) >= 3):
            continue
        if child[0] == "property" and str(child[1]) == "Reference":
            return child, str(child[2])
        if child[0] == "fp_text" and str(child[1]) == "reference":
            return child, str(child[2])
    return None, ""


def _is_ref_hidden(ref_node: list[Any]) -> bool:
    for item in ref_node[1:]:
        if item == "hide":
            return True
        if isinstance(item, list) and item and item[0] == "hide":
            if len(item) == 1 or str(item[1]).lower() in ("yes", "true", "1"):
                return True
    return False


def _ref_text_dims(ref_node: list[Any], text: str) -> tuple[float, float]:
    fw, fh, stroke = 0.8, 0.8, 0.15
    eff = find_sub(ref_node, "effects")
    if eff:
        font = find_sub(eff, "font")
        if font:
            sz = find_sub(font, "size")
            if sz and len(sz) >= 3:
                fw, fh = float(sz[1]), float(sz[2])
            th = find_sub(font, "thickness")
            if th and len(th) >= 2:
                stroke = float(th[1])
    n = max(1, len(text))
    # Conservative KiCad stroke-font envelope with clearance cushion.
    tw = (n * 0.96 + 0.30) * fw + stroke + 0.16
    th_mm = 1.30 * fh + stroke + 0.16
    return tw, th_mm


def _text_bbox(cx: float, cy: float, tw: float, th: float, rot_deg: float) -> BBox:
    r = rot_deg % 180.0
    if 45.0 <= r <= 135.0:
        hw, hh = 0.5 * th, 0.5 * tw
    else:
        hw, hh = 0.5 * tw, 0.5 * th
    return (cx - hw, cy - hh, cx + hw, cy + hh)


def _collect_scene(pcb_root: list[Any]) -> dict[str, Any]:
    pad_boxes: dict[str, list[BBox]] = {"F.SilkS": [], "B.SilkS": []}
    silk_boxes: dict[str, list[BBox]] = {"F.SilkS": [], "B.SilkS": []}
    body_boxes: dict[str, list[BBox]] = {"F.SilkS": [], "B.SilkS": []}
    items: list[dict[str, Any]] = []

    for node in pcb_root[1:]:
        if not (isinstance(node, list) and node):
            continue
        tag = node[0]
        if tag in ("gr_line", "gr_rect", "gr_arc", "gr_circle", "gr_poly"):
            ly = find_sub(node, "layer")
            lyr = str(ly[1]) if ly and len(ly) >= 2 else ""
            if lyr in silk_boxes:
                bb = _graphic_world_bbox(node, 0.0, 0.0, 0.0, 0.14)
                if bb:
                    silk_boxes[lyr].append(bb)
            continue
        if tag != "footprint":
            continue
        at = find_sub(node, "at")
        fx = float(at[1]) if at and len(at) >= 3 else 0.0
        fy = float(at[2]) if at and len(at) >= 3 else 0.0
        frot = float(at[3]) if at and len(at) >= 4 else 0.0
        fp_ly = find_sub(node, "layer")
        default_side = "B.SilkS" if (fp_ly and len(fp_ly) >= 2 and str(fp_ly[1]) == "B.Cu") else "F.SilkS"

        fp_own: list[BBox] = []
        for ch in node[1:]:
            if not (isinstance(ch, list) and ch):
                continue
            ctag = ch[0]
            if ctag == "pad":
                pbb, on_f, on_b = _pad_world_bbox(ch, fx, fy, frot, 0.22)
                if on_f:
                    pad_boxes["F.SilkS"].append(pbb)
                if on_b:
                    pad_boxes["B.SilkS"].append(pbb)
                fp_own.append(pbb)
            elif ctag in ("fp_line", "fp_rect", "fp_arc", "fp_circle", "fp_poly"):
                cly = find_sub(ch, "layer")
                clyr = str(cly[1]) if cly and len(cly) >= 2 else ""
                if clyr in silk_boxes:
                    sbb = _graphic_world_bbox(ch, fx, fy, frot, 0.14)
                    if sbb:
                        silk_boxes[clyr].append(sbb)
                        fp_own.append(sbb)
                elif clyr in ("F.CrtYd", "B.CrtYd"):
                    cbb = _graphic_world_bbox(ch, fx, fy, frot, 0.0)
                    if cbb:
                        fp_own.append(cbb)

        fp_bbox = _merge_boxes(fp_own) or (fx - 1.0, fy - 1.0, fx + 1.0, fy + 1.0)
        body_boxes[default_side].append(fp_bbox)

        ref_node, ref_text = _find_ref_node(node)
        if ref_node is None or not ref_text or _is_ref_hidden(ref_node):
            continue
        rly = find_sub(ref_node, "layer")
        side = str(rly[1]) if rly and len(rly) >= 2 else default_side
        if side not in ("F.SilkS", "B.SilkS"):
            continue
        rat = find_sub(ref_node, "at")
        if not (rat and len(rat) >= 3):
            continue
        lx, ly = float(rat[1]), float(rat[2])
        rrot = float(rat[3]) if len(rat) >= 4 else 0.0
        wx, wy = local_to_board_xy(lx, ly, fx, fy, frot)
        tw, th = _ref_text_dims(ref_node, ref_text)
        items.append({
            "ref": ref_text,
            "ref_node": ref_node,
            "rat": rat,
            "side": side,
            "fx": fx,
            "fy": fy,
            "frot": frot,
            "wx": wx,
            "wy": wy,
            "rrot": rrot,
            "tw": tw,
            "th": th,
            "fp_bbox": fp_bbox,
            "body_idx": len(body_boxes[default_side]) - 1,
        })

    return {
        "board_bbox": _extract_board_bbox(pcb_root),
        "pad_boxes": pad_boxes,
        "silk_boxes": silk_boxes,
        "body_boxes": body_boxes,
        "items": items,
    }


def _score_candidate(
    tb: BBox,
    fp_bbox: BBox,
    board_bbox: BBox | None,
    pads: list[BBox],
    silks: list[BBox],
    placed: list[BBox],
    bodies: list[BBox],
    own_body_idx: int,
    rot_deg: float,
) -> tuple[bool, float]:
    hard = 0.0
    if board_bbox is not None:
        m = 0.40
        ev = (
            max(0.0, (board_bbox[0] + m) - tb[0])
            + max(0.0, tb[2] - (board_bbox[2] - m))
            + max(0.0, (board_bbox[1] + m) - tb[1])
            + max(0.0, tb[3] - (board_bbox[3] - m))
        )
        if ev > 0.0:
            hard += 100.0 + 20000.0 * ev

    for pb in pads:
        ov = _box_overlap_area(tb, pb)
        if ov > 0.0:
            hard += 50.0 + 10000.0 * ov
    for sb in silks:
        ov = _box_overlap_area(tb, sb)
        if ov > 0.0:
            hard += 30.0 + 5000.0 * ov
    for rb in placed:
        ov = _box_overlap_area(tb, rb)
        if ov > 0.0:
            hard += 30.0 + 5000.0 * ov

    cx, cy = 0.5 * (tb[0] + tb[2]), 0.5 * (tb[1] + tb[3])
    clx = min(max(cx, fp_bbox[0]), fp_bbox[2])
    cly = min(max(cy, fp_bbox[1]), fp_bbox[3])
    dist = math.hypot(cx - clx, cy - cly)
    body_ov = 0.0
    for idx, bb in enumerate(bodies):
        if idx != own_body_idx:
            body_ov += _box_overlap_area(tb, bb)
    rot_pen = 0.25 if (45.0 <= (rot_deg % 180.0) <= 135.0) else 0.0
    return (hard == 0.0), hard + dist * 1.2 + body_ov * 0.6 + rot_pen


def _candidate_positions(
    fp_bbox: BBox, tw: float, th: float
) -> list[tuple[float, float, float]]:
    x0, y0, x1, y1 = fp_bbox
    fcx, fcy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
    fw, fh = x1 - x0, y1 - y0
    cands: list[tuple[float, float, float]] = []
    # For larger ICs, center of package is often completely clear of pads/silk.
    if min(fw, fh) >= 3.2:
        cands.append((fcx, fcy, 0.0))
        cands.append((fcx, fcy, 90.0))

    gaps = (0.18, 0.45, 0.80, 1.25, 1.75, 2.35, 3.05, 3.85, 4.75, 5.75)
    for gap in gaps:
        for rot in (0.0, 90.0):
            hw, hh = (0.5 * th, 0.5 * tw) if rot == 90.0 else (0.5 * tw, 0.5 * th)
            # N, S, E, W centers
            cands.append((fcx, y0 - gap - hh, rot))
            cands.append((fcx, y1 + gap + hh, rot))
            cands.append((x1 + gap + hw, fcy, rot))
            cands.append((x0 - gap - hw, fcy, rot))
            # Shifted along edges + diagonals
            sx = max(0.7, 0.45 * fw)
            sy = max(0.7, 0.45 * fh)
            cands.append((fcx - sx, y0 - gap - hh, rot))
            cands.append((fcx + sx, y0 - gap - hh, rot))
            cands.append((fcx - sx, y1 + gap + hh, rot))
            cands.append((fcx + sx, y1 + gap + hh, rot))
            cands.append((x1 + gap + hw, fcy - sy, rot))
            cands.append((x1 + gap + hw, fcy + sy, rot))
            cands.append((x0 - gap - hw, fcy - sy, rot))
            cands.append((x0 - gap - hw, fcy + sy, rot))
    return cands


def _apply_ref_pose(item: dict[str, Any], wx: float, wy: float, rot: float) -> None:
    lx, ly = _board_to_local_xy(wx, wy, item["fx"], item["fy"], item["frot"])
    rat = item["rat"]
    rat[1] = _fmt_num(lx)
    rat[2] = _fmt_num(ly)
    r_int = int(round(rot)) % 360
    if len(rat) >= 4:
        rat[3] = str(r_int)
    elif r_int != 0:
        rat.append(str(r_int))


def optimize_silkscreen_labels(pcb_root: list[Any]) -> dict[str, Any]:
    """Relocate colliding footprint Reference labels away from pads, silk, and board edges."""
    scene = _collect_scene(pcb_root)
    board_bbox = scene["board_bbox"]
    items = scene["items"]
    placed: dict[str, list[BBox]] = {"F.SilkS": [], "B.SilkS": []}
    moved = 0
    clean = 0
    unresolved = 0

    # Place smaller/tighter footprints first so dense passive banks claim adjacent gaps cleanly.
    items.sort(
        key=lambda it: (
            (it["fp_bbox"][2] - it["fp_bbox"][0]) * (it["fp_bbox"][3] - it["fp_bbox"][1]),
            it["wx"],
            it["wy"],
        )
    )

    for it in items:
        side = it["side"]
        x0, y0, x1, y1 = it["fp_bbox"]
        win = (x0 - 8.5, y0 - 8.5, x1 + 8.5, y1 + 8.5)
        pads = [b for b in scene["pad_boxes"][side] if _box_overlap_area(win, b) > 0.0]
        silks = [b for b in scene["silk_boxes"][side] if _box_overlap_area(win, b) > 0.0]
        bodies = scene["body_boxes"][side]
        near_placed = [b for b in placed[side] if _box_overlap_area(win, b) > 0.0]
        cur_tb = _text_bbox(it["wx"], it["wy"], it["tw"], it["th"], it["rrot"])
        cur_clean, cur_score = _score_candidate(
            cur_tb, it["fp_bbox"], board_bbox, pads, silks, near_placed, bodies, it["body_idx"], it["rrot"]
        )
        if cur_clean:
            placed[side].append(cur_tb)
            clean += 1
            continue

        best_pose = (it["wx"], it["wy"], it["rrot"])
        best_tb = cur_tb
        best_score = cur_score
        best_clean = False
        for cx, cy, rot in _candidate_positions(it["fp_bbox"], it["tw"], it["th"]):
            tb = _text_bbox(cx, cy, it["tw"], it["th"], rot)
            is_clean, score = _score_candidate(
                tb, it["fp_bbox"], board_bbox, pads, silks, near_placed, bodies, it["body_idx"], rot
            )
            if score < best_score:
                best_score = score
                best_pose = (cx, cy, rot)
                best_tb = tb
                best_clean = is_clean
                if is_clean and score < 2.2:
                    break

        if best_pose != (it["wx"], it["wy"], it["rrot"]):
            _apply_ref_pose(it, best_pose[0], best_pose[1], best_pose[2])
            moved += 1
        placed[side].append(best_tb)
        if best_clean:
            clean += 1
        else:
            unresolved += 1

    return {
        "total_labels": len(items),
        "moved": moved,
        "clean": clean,
        "unresolved": unresolved,
    }
