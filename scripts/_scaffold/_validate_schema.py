"""Schema, identifier, symbol resolution, and pin-to-pad consistency checks (stdlib only)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

if __package__ == "scripts._scaffold":
    from .._sexp import find_all_sub, find_sub, parse_sexp, parse_xy
else:
    from _sexp import find_all_sub, find_sub, parse_sexp, parse_xy

from .contract import _SMD_2PIN_PRESETS
from .footprints import build_parametric_footprint_ast, resolve_footprint_file
from .symbols import load_library_symbol, resolve_component_pins_with_symbol

_VALID_REF_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_EP_NAMES = frozenset({"EP", "PAD", "EXP", "EPAD", "GND_PAD", "THERMAL", "0"})
_DIM_WXH_RE = re.compile(r"(?<![A-Za-z0-9])(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)mm(?![A-Za-z0-9])", re.IGNORECASE)
_IC_OR_CONN_TOKENS = (
    "SOIC", "SOP", "TSSOP", "MSOP", "SSOP", "QFN", "DFN", "QFP", "LQFP", "TQFP",
    "BGA", "SOT", "PINHEADER", "CONN", "HEADER", "SOCKET", "JST", "TERMINAL", "DIP",
    "USB", "HDMI", "RJ45", "SD", "MODULE",
)


def _load_footprint_ast(mod_path: Path, ast_cache: dict[Path, list | None] | None = None) -> list | None:
    """Load and parse a `.kicad_mod` S-expression once with optional caching."""
    key = mod_path
    if ast_cache is not None and key in ast_cache:
        return ast_cache[key]
    try:
        ast = parse_sexp(mod_path.read_text(encoding="utf-8", errors="ignore"))
    except OSError:
        ast = None
    if not isinstance(ast, list) or not ast or ast[0] != "footprint":
        ast = None
    if ast_cache is not None:
        ast_cache[key] = ast
    return ast


def _parse_pad_drill_mm(pad: list) -> float:
    drill_sub = find_sub(pad, "drill")
    if not drill_sub or len(drill_sub) < 2:
        return 0.0
    if str(drill_sub[1]).lower() == "oval":
        vals: list[float] = []
        for tok in drill_sub[2:4]:
            try:
                vals.append(abs(float(tok)))
            except (TypeError, ValueError):
                pass
        return max(vals) if vals else 0.0
    try:
        return abs(float(drill_sub[1]))
    except (TypeError, ValueError):
        return 0.0


def _extract_footprint_pads_from_ast(ast: list, *, include_npth: bool = False) -> list[dict[str, Any]]:
    """Extract pad geometry and layer metadata from a parsed footprint AST."""
    pads: list[dict[str, Any]] = []
    for pad in find_all_sub(ast, "pad"):
        pad_num = str(pad[1]).strip() if len(pad) >= 2 else ""
        pad_type = str(pad[2]).strip().lower() if len(pad) >= 3 else ""
        pad_shape = str(pad[3]).strip().lower() if len(pad) >= 4 else "rect"
        is_npth = pad_type == "np_thru_hole"
        if not include_npth and (not pad_num or is_npth):
            continue
        at_sub = find_sub(pad, "at")
        at_xy = parse_xy(at_sub) or (0.0, 0.0)
        rot_deg = 0.0
        if at_sub and len(at_sub) >= 4 and not isinstance(at_sub[3], bool):
            try:
                rot_deg = float(at_sub[3])
            except (TypeError, ValueError):
                rot_deg = 0.0
        size_sub = find_sub(pad, "size")
        pw, ph = 1.0, 1.0
        if size_sub and len(size_sub) >= 3:
            try:
                pw = abs(float(size_sub[1]))
                ph = abs(float(size_sub[2]))
            except (TypeError, ValueError):
                pass
        layers_sub = find_sub(pad, "layers")
        layers = [str(tok) for tok in layers_sub[1:]] if layers_sub else (
            ["*.Cu"] if pad_type in ("thru_hole", "np_thru_hole") else ["F.Cu"]
        )
        pads.append(
            {
                "num": pad_num,
                "type": pad_type,
                "shape": pad_shape,
                "at": at_xy,
                "rot_deg": rot_deg,
                "size_w_mm": pw,
                "size_h_mm": ph,
                "drill_mm": _parse_pad_drill_mm(pad),
                "layers": layers,
                "area": abs(pw * ph),
                "is_npth": is_npth,
            }
        )
    return pads


def _extract_footprint_pads(mod_path: Path, *, include_npth: bool = False) -> list[dict[str, Any]]:
    """Extract copper pads (or all pads including NPTH/<no net> when include_npth=True) from a .kicad_mod."""
    ast = _load_footprint_ast(mod_path)
    if ast is None:
        return []
    return _extract_footprint_pads_from_ast(ast, include_npth=include_npth)


def _sample_arc_pts_simple(
    s: tuple[float, float], m: tuple[float, float], e: tuple[float, float], steps: int = 16
) -> list[tuple[float, float]]:
    mx, my = m[0] - s[0], m[1] - s[1]
    bx, by = e[0] - s[0], e[1] - s[1]
    d = 2.0 * (mx * by - my * bx)
    if abs(d) <= 1e-9:
        return [s, m, e]
    m2 = mx * mx + my * my
    b2 = bx * bx + by * by
    ux = (by * m2 - my * b2) / d
    uy = (mx * b2 - bx * m2) / d
    cx, cy = s[0] + ux, s[1] + uy
    r = math.hypot(ux, uy)
    tau = 2.0 * math.pi
    a0 = math.atan2(-uy, -ux)
    am = math.atan2(my - uy, mx - ux)
    a1 = math.atan2(by - uy, bx - ux)
    sweep = (a1 - a0) % tau if ((am - a0) % tau) < ((a1 - a0) % tau) else -(tau - ((a1 - a0) % tau))
    return [(cx + r * math.cos(a0 + sweep * (i / steps)), cy + r * math.sin(a0 + sweep * (i / steps))) for i in range(steps + 1)]


def _extend_courtyard_pts(child: list, pts_out: list[tuple[float, float]]) -> None:
    ctag = child[0]
    if ctag == "fp_rect":
        p1, p2 = parse_xy(find_sub(child, "start")), parse_xy(find_sub(child, "end"))
        if p1 and p2:
            pts_out.extend([(p1[0], p1[1]), (p2[0], p1[1]), (p2[0], p2[1]), (p1[0], p2[1])])
    elif ctag == "fp_line":
        p1, p2 = parse_xy(find_sub(child, "start")), parse_xy(find_sub(child, "end"))
        if p1 and p2:
            pts_out.extend([p1, p2])
    elif ctag == "fp_poly":
        pts_node = find_sub(child, "pts")
        if isinstance(pts_node, list):
            for pt_item in pts_node[1:]:
                if isinstance(pt_item, list) and pt_item and pt_item[0] == "xy":
                    xy = parse_xy(pt_item)
                    if xy:
                        pts_out.append(xy)
    elif ctag == "fp_arc":
        s, m, e = parse_xy(find_sub(child, "start")), parse_xy(find_sub(child, "mid")), parse_xy(find_sub(child, "end"))
        if s and m and e:
            pts_out.extend(_sample_arc_pts_simple(s, m, e))
        elif s and e:
            pts_out.extend([s, e])
    elif ctag == "fp_circle":
        c_pt = parse_xy(find_sub(child, "center")) or parse_xy(find_sub(child, "start"))
        e_pt = parse_xy(find_sub(child, "end"))
        if c_pt and e_pt:
            r = math.hypot(e_pt[0] - c_pt[0], e_pt[1] - c_pt[1])
            pts_out.extend([(c_pt[0] - r, c_pt[1] - r), (c_pt[0] + r, c_pt[1] + r)])


def _extract_footprint_courtyard_from_ast(
    ast: list, pads: list[dict[str, Any]] | None = None
) -> dict[str, tuple[float, float, float, float]]:
    """Extract per-side local courtyard AABBs (`F.Cu`/`B.Cu`) from a footprint AST."""
    side_pts: dict[str, list[tuple[float, float]]] = {"F.Cu": [], "B.Cu": []}
    for child in ast[1:]:
        if not isinstance(child, list) or not child:
            continue
        if child[0] not in ("fp_rect", "fp_line", "fp_poly", "fp_arc", "fp_circle"):
            continue
        ly_sub = find_sub(child, "layer")
        if not ly_sub or len(ly_sub) < 2:
            continue
        clayer = str(ly_sub[1])
        if clayer == "F.CrtYd":
            _extend_courtyard_pts(child, side_pts["F.Cu"])
        elif clayer == "B.CrtYd":
            _extend_courtyard_pts(child, side_pts["B.Cu"])

    out: dict[str, tuple[float, float, float, float]] = {}
    for side, pts in side_pts.items():
        if pts:
            out[side] = (
                min(p[0] for p in pts), min(p[1] for p in pts),
                max(p[0] for p in pts), max(p[1] for p in pts),
            )
    if out:
        return out

    eff_pads = pads if pads is not None else _extract_footprint_pads_from_ast(ast, include_npth=True)
    if not eff_pads:
        return {"F.Cu": (-1.5, -1.5, 1.5, 1.5)}
    pxs: list[float] = []
    pys: list[float] = []
    has_tht = False
    for p in eff_pads:
        if p["type"] in ("thru_hole", "np_thru_hole"):
            has_tht = True
        hw, hh = 0.5 * p["size_w_mm"], 0.5 * p["size_h_mm"]
        rad = -math.radians(p["rot_deg"])
        ca, sa = math.cos(rad), math.sin(rad)
        for lx, ly in ((-hw, -hh), (hw, -hh), (hw, hh), (-hw, hh)):
            pxs.append(p["at"][0] + lx * ca - ly * sa)
            pys.append(p["at"][1] + lx * sa + ly * ca)
    bb = (min(pxs) - 0.25, min(pys) - 0.25, max(pxs) + 0.25, max(pys) + 0.25)
    return {"F.Cu": bb, "B.Cu": bb} if has_tht else {"F.Cu": bb}


def _chain_courtyard_segments(
    segs: list[tuple[tuple[float, float], tuple[float, float]]],
) -> list[list[tuple[float, float]]]:
    """Chain `fp_line` courtyard segments into closed polygon rings (length >= 3)."""
    if not segs:
        return []
    adj: dict[tuple[int, int], list[int]] = {}
    for idx, (p0, p1) in enumerate(segs):
        k0 = (round(p0[0] * 1000), round(p0[1] * 1000))
        k1 = (round(p1[0] * 1000), round(p1[1] * 1000))
        if k0 == k1:
            continue
        adj.setdefault(k0, []).append(idx)
        adj.setdefault(k1, []).append(idx)

    used: set[int] = set()
    rings: list[list[tuple[float, float]]] = []
    for start_idx, (sp0, sp1) in enumerate(segs):
        if start_idx in used:
            continue
        k_start = (round(sp0[0] * 1000), round(sp0[1] * 1000))
        k_cur = (round(sp1[0] * 1000), round(sp1[1] * 1000))
        if k_start == k_cur:
            used.add(start_idx)
            continue
        used.add(start_idx)
        ring: list[tuple[float, float]] = [sp0, sp1]
        closed = False
        while True:
            nxt_idx = next((ei for ei in adj.get(k_cur, ()) if ei not in used), None)
            if nxt_idx is None:
                break
            used.add(nxt_idx)
            ep0, ep1 = segs[nxt_idx]
            ke0 = (round(ep0[0] * 1000), round(ep0[1] * 1000))
            nxt_pt = ep1 if ke0 == k_cur else ep0
            k_cur = (round(nxt_pt[0] * 1000), round(nxt_pt[1] * 1000))
            if k_cur == k_start:
                closed = True
                break
            ring.append(nxt_pt)
        if closed and len(ring) >= 3:
            rings.append(ring)
    return rings


def _extract_footprint_courtyard_polys_from_ast(
    ast: list,
) -> dict[str, list[list[tuple[float, float]]]]:
    """Extract closed local courtyard polygon rings per side (`F.Cu`/`B.Cu`) for concave shapes."""
    polys: dict[str, list[list[tuple[float, float]]]] = {"F.Cu": [], "B.Cu": []}
    segs: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {"F.Cu": [], "B.Cu": []}
    for child in ast[1:]:
        if not isinstance(child, list) or not child:
            continue
        ctag = child[0]
        if ctag not in ("fp_rect", "fp_line", "fp_poly"):
            continue
        ly_sub = find_sub(child, "layer")
        if not ly_sub or len(ly_sub) < 2:
            continue
        side = "F.Cu" if str(ly_sub[1]) == "F.CrtYd" else ("B.Cu" if str(ly_sub[1]) == "B.CrtYd" else "")
        if not side:
            continue
        if ctag == "fp_rect":
            s, e = parse_xy(find_sub(child, "start")), parse_xy(find_sub(child, "end"))
            if s and e:
                polys[side].append([(s[0], s[1]), (e[0], s[1]), (e[0], e[1]), (s[0], e[1])])
        elif ctag == "fp_poly":
            pts_sub = find_sub(child, "pts")
            if pts_sub:
                ring = [xy for p in pts_sub[1:] if isinstance(p, list) and p and p[0] == "xy" and (xy := parse_xy(p))]
                if len(ring) >= 3:
                    polys[side].append(ring)
        elif ctag == "fp_line":
            s, e = parse_xy(find_sub(child, "start")), parse_xy(find_sub(child, "end"))
            if s and e:
                segs[side].append((s, e))

    out: dict[str, list[list[tuple[float, float]]]] = {}
    for side in ("F.Cu", "B.Cu"):
        rings = list(polys[side])
        rings.extend(_chain_courtyard_segments(segs[side]))
        if rings:
            out[side] = rings
    return out


def _extract_footprint_courtyard(mod_path: Path) -> dict[str, tuple[float, float, float, float]]:
    """Extract local courtyard AABB per copper side from a `.kicad_mod` file."""
    ast = _load_footprint_ast(mod_path)
    if ast is None:
        return {}
    return _extract_footprint_courtyard_from_ast(ast)


def _parse_named_pkg_courtyard(fp_spec: str, pin_count: int) -> dict[str, tuple[float, float, float, float]] | None:
    """Return reliable courtyard bounds when footprint naming unambiguously encodes package dimensions."""
    fp_up = fp_spec.upper()
    m = _DIM_WXH_RE.search(fp_spec)
    if m:
        w_mm, h_mm = float(m.group(1)), float(m.group(2))
        if 0.3 <= w_mm <= 100.0 and 0.3 <= h_mm <= 100.0:
            hw, hh = 0.5 * w_mm + 0.25, 0.5 * h_mm + 0.25
            return {"F.Cu": (-hw, -hh, hw, hh)}
    if pin_count == 2 and not any(tok in fp_up for tok in _IC_OR_CONN_TOKENS):
        for pkg_key, (hp, pw, ph, bw, bh) in _SMD_2PIN_PRESETS.items():
            if pkg_key in fp_up:
                cx = hp + pw * 0.5 + 0.25
                cy = max(ph * 0.5, bh) + 0.25
                return {"F.Cu": (-cx, -cy, cx, cy)}
    return None


def _local_to_world_xy(
    lx: float, ly: float, cx: float, cy: float, rot_deg: float, is_back: bool
) -> tuple[float, float]:
    if is_back:
        ly = -ly
    rad = -math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    return cx + lx * ca - ly * sa, cy + lx * sa + ly * ca


def _flip_layer_str(layer: str) -> str:
    if layer.startswith("F."):
        return "B." + layer[2:]
    if layer.startswith("B."):
        return "F." + layer[2:]
    return layer


def _transform_pads_to_world(
    comp: dict[str, Any],
    local_pads: list[dict[str, Any]],
    mapped_pins: dict[str, str],
    *,
    source: str,
) -> list[dict[str, Any]]:
    cx, cy = float(comp["x_mm"]), float(comp["y_mm"])
    rot = float(comp.get("rot_deg", 0.0))
    is_back = str(comp.get("layer") or "F.Cu") == "B.Cu"
    ref = str(comp["ref"])
    out: list[dict[str, Any]] = []
    for lp in local_pads:
        wx, wy = _local_to_world_xy(lp["at"][0], lp["at"][1], cx, cy, rot, is_back)
        l_rot = -lp["rot_deg"] if is_back else lp["rot_deg"]
        w_rot = (l_rot + rot) % 360.0
        layers = [_flip_layer_str(ly) if is_back else ly for ly in lp["layers"]]
        net = "" if lp["is_npth"] or not lp["num"] else mapped_pins.get(lp["num"], "")
        out.append(
            {
                "ref": ref,
                "num": lp["num"],
                "type": lp["type"],
                "shape": lp["shape"],
                "x_mm": wx,
                "y_mm": wy,
                "rot_deg": w_rot,
                "size_w_mm": lp["size_w_mm"],
                "size_h_mm": lp["size_h_mm"],
                "drill_mm": lp["drill_mm"],
                "layers": layers,
                "net": net,
                "is_npth": lp["is_npth"],
                "source": source,
            }
        )
    return out


def _transform_courtyard_to_world(
    comp: dict[str, Any],
    local_sides: dict[str, tuple[float, float, float, float]],
    *,
    source: str,
    exact: bool,
    local_polys: dict[str, list[list[tuple[float, float]]]] | None = None,
) -> dict[str, Any]:
    cx, cy = float(comp["x_mm"]), float(comp["y_mm"])
    rot = float(comp.get("rot_deg", 0.0))
    is_back = str(comp.get("layer") or "F.Cu") == "B.Cu"
    sides_world: dict[str, dict[str, Any]] = {}
    for side, (x0, y0, x1, y1) in local_sides.items():
        w_side = _flip_layer_str(side) if is_back else side
        corners = [
            _local_to_world_xy(lx, ly, cx, cy, rot, is_back)
            for lx, ly in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
        ]
        aabb = (
            min(p[0] for p in corners), min(p[1] for p in corners),
            max(p[0] for p in corners), max(p[1] for p in corners),
        )
        raw_rings = (local_polys or {}).get(side)
        if raw_rings:
            world_polys = [
                [_local_to_world_xy(lx, ly, cx, cy, rot, is_back) for lx, ly in ring]
                for ring in raw_rings
            ]
        else:
            world_polys = [corners]
        sides_world[w_side] = {"aabb": aabb, "obb": corners, "polys": world_polys}
    return {
        "ref": str(comp["ref"]),
        "footprint": str(comp.get("footprint") or ""),
        "layer": str(comp.get("layer") or "F.Cu"),
        "x_mm": cx,
        "y_mm": cy,
        "rot_deg": rot,
        "locked": bool(comp.get("locked", False)),
        "dnp": bool(comp.get("dnp", False)),
        "sides": sides_world,
        "source": source,
        "exact": exact,
    }


def _identify_ep_pads(pads: list[dict[str, Any]]) -> set[str]:
    """Identify exposed/thermal center pads by standard name or oversized center pad geometry."""
    ep: set[str] = set()
    areas = sorted(p["area"] for p in pads if p["area"] > 0.0)
    median_area = areas[len(areas) // 2] if areas else 0.0
    numeric_nums = [int(p["num"]) for p in pads if p["num"].isdigit()]
    max_num = max(numeric_nums) if numeric_nums else 0

    for p in pads:
        pnum = p["num"]
        if pnum.upper() in _EP_NAMES:
            ep.add(pnum)
            continue
        if (
            len(pads) >= 5
            and median_area > 0.0
            and p["area"] >= median_area * 2.5
            and math.hypot(p["at"][0], p["at"][1]) <= 0.5
            and pnum.isdigit()
            and int(pnum) == max_num
        ):
            ep.add(pnum)
    return ep


def _compute_min_smd_pitch(pads: list[dict[str, Any]]) -> float | None:
    """Compute minimum center-to-center distance among SMD pads in a footprint."""
    smd_pts = [p["at"] for p in pads if p.get("type") == "smd"]
    if len(smd_pts) < 2:
        return None
    min_pitch = float("inf")
    for idx_a in range(len(smd_pts)):
        ax, ay = smd_pts[idx_a]
        for idx_b in range(idx_a + 1, len(smd_pts)):
            bx, by = smd_pts[idx_b]
            d = math.hypot(bx - ax, by - ay)
            if d > 1e-4 and d < min_pitch:
                min_pitch = d
    return round(min_pitch, 4) if math.isfinite(min_pitch) else None


def check_ref_identifiers(contract: dict[str, Any], errors: list[dict[str, Any]]) -> None:
    """Validate component and mounting-hole reference identifiers (VAL-REF-001)."""
    for comp in contract.get("components", []):
        ref = str(comp.get("ref") or "")
        if not _VALID_REF_RE.match(ref):
            errors.append(
                {
                    "rule_id": "VAL-REF-001",
                    "severity": "error",
                    "ref": ref,
                    "target": ref,
                    "message": f"Component reference '{ref}' must match ^[A-Za-z][A-Za-z0-9_]*$ (no spaces or special characters)",
                }
            )
    for hole in contract.get("mounting_holes", []):
        href = str(hole.get("ref") or "")
        if not _VALID_REF_RE.match(href):
            errors.append(
                {
                    "rule_id": "VAL-REF-001",
                    "severity": "error",
                    "ref": href,
                    "target": href,
                    "message": f"Mounting hole reference '{href}' must match ^[A-Za-z][A-Za-z0-9_]*$",
                }
            )


def _check_component_pads(
    ref: str,
    fp_spec: str,
    pads: list[dict[str, Any]],
    mapped_pins: dict[str, str],
    mapped_nc: list[str],
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
) -> float | None:
    """Validate pad existence, NC pad matches, exposed pad grounding, and unconnected regular pads."""
    pad_nums_ordered: list[str] = []
    pad_num_set: set[str] = set()
    for p in pads:
        if p["num"] not in pad_num_set:
            pad_num_set.add(p["num"])
            pad_nums_ordered.append(p["num"])
    ep_pads = _identify_ep_pads(pads)

    for pin_key in mapped_pins:
        if pin_key not in pad_num_set:
            errors.append(
                {
                    "rule_id": "VAL-P2P-001",
                    "severity": "error",
                    "ref": ref,
                    "pad": pin_key,
                    "target": f"{ref}.{pin_key}",
                    "message": (
                        f"Component '{ref}' pin '{pin_key}' does not exist in footprint '{fp_spec}' "
                        f"(available pads: {', '.join(pad_nums_ordered)})"
                    ),
                }
            )

    for nc_key in mapped_nc:
        if nc_key not in pad_num_set:
            raw_warnings.append(
                {
                    "rule_id": "VAL-P2P-004",
                    "severity": "warning",
                    "ref": ref,
                    "pad": nc_key,
                    "target": f"{ref}.{nc_key}",
                    "message": f"Component '{ref}' nc entry '{nc_key}' does not match any copper pad in '{fp_spec}'",
                }
            )

    nc_set = set(mapped_nc)
    unconnected_regular: list[str] = []
    for pnum in pad_nums_ordered:
        is_connected = bool(mapped_pins.get(pnum, "").strip())
        if is_connected or pnum in nc_set:
            continue
        if pnum in ep_pads:
            raw_warnings.append(
                {
                    "rule_id": "VAL-P2P-003",
                    "severity": "warning",
                    "ref": ref,
                    "pad": pnum,
                    "target": f"{ref}.{pnum}",
                    "message": (
                        f"Exposed/thermal pad '{pnum}' on '{ref}' ({fp_spec}) is unconnected; "
                        "connect to GND or add to 'nc'"
                    ),
                }
            )
        else:
            unconnected_regular.append(pnum)

    if unconnected_regular:
        raw_warnings.append(
            {
                "rule_id": "VAL-P2P-002",
                "severity": "warning",
                "ref": ref,
                "pad": ",".join(unconnected_regular),
                "target": ref,
                "message": (
                    f"Component '{ref}' ({fp_spec}) has unconnected copper pad(s): "
                    f"{', '.join(unconnected_regular)} (connect or list in 'nc')"
                ),
            }
        )
    return _compute_min_smd_pitch(pads)


def _populate_fallback_geometry(
    comp: dict[str, Any],
    mapped_pins: dict[str, str],
    world_pads_by_ref: dict[str, list[dict[str, Any]]],
    world_courtyards_by_ref: dict[str, dict[str, Any]],
) -> None:
    if comp.get("dnp"):
        return
    ref = comp["ref"]
    fp_spec = str(comp.get("footprint") or "")
    pin_count = len(mapped_pins) + len(comp.get("nc") or ())
    named_cy = _parse_named_pkg_courtyard(fp_spec, pin_count)
    param_ast = build_parametric_footprint_ast(fp_spec, mapped_pins)
    param_pads = _extract_footprint_pads_from_ast(param_ast, include_npth=True)
    world_pads_by_ref[ref] = _transform_pads_to_world(comp, param_pads, mapped_pins, source="parametric")
    if named_cy is not None:
        world_courtyards_by_ref[ref] = _transform_courtyard_to_world(
            comp, named_cy, source="named_parametric", exact=False
        )
    else:
        local_cy = _extract_footprint_courtyard_from_ast(param_ast, param_pads)
        world_courtyards_by_ref[ref] = _transform_courtyard_to_world(
            comp, local_cy, source="parametric", exact=False
        )


def validate_pins_and_footprints(
    contract: dict[str, Any],
    *,
    fp_dirs: list[Path],
    sym_dirs: list[Path],
    no_kicad_lib: bool,
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve component symbols/footprints, run VAL-P2P-001..004, and collect world-space geometry."""
    sym_file_cache: dict[Path, dict[str, list]] = {}
    mod_ast_cache: dict[Path, list | None] = {}
    symbol_resolution: dict[str, str] = {}
    footprint_resolution: dict[str, str] = {}
    resolved_comp_pins: dict[str, dict[str, str]] = {}
    resolved_comp_nc: dict[str, set[str]] = {}
    sym_pin_names_by_ref: dict[str, list[str]] = {}
    sym_pin_elec_types_by_ref: dict[str, dict[str, str]] = {}
    min_smd_pitch_by_ref: dict[str, float] = {}
    world_pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    world_courtyards_by_ref: dict[str, dict[str, Any]] = {}

    for comp in contract["components"]:
        ref = comp["ref"]
        lid = comp["lib_id"]
        fp_spec = comp["footprint"]

        sym_info = None
        if not no_kicad_lib and sym_dirs:
            sym_info, fb_reason = load_library_symbol(lid, sym_dirs, file_cache=sym_file_cache)
            if sym_info is not None:
                unit_count = int(sym_info.get("unit_count", 1) or 1)
                symbol_resolution[ref] = "official_multi_unit" if unit_count > 1 else "official_single_unit"
                sym_pin_names_by_ref[ref] = [
                    str(p.get("name") or "").strip()
                    for p in (sym_info.get("pins") or ())
                    if str(p.get("name") or "").strip()
                ]
                sym_pin_elec_types_by_ref[ref] = {
                    str(p["number"]): str(p.get("elec_type") or "passive")
                    for p in (sym_info.get("pins") or ())
                    if p.get("number")
                }
            else:
                symbol_resolution[ref] = f"fallback: {fb_reason}"
        else:
            symbol_resolution[ref] = "skipped_no_kicad_lib" if no_kicad_lib else "no_symbol_dirs"

        mapped_pins, mapped_nc, unknown_sym_keys = resolve_component_pins_with_symbol(
            comp["pins"], comp.get("nc", []), sym_info
        )
        for uk in unknown_sym_keys:
            errors.append(
                {
                    "rule_id": "VAL-P2P-001",
                    "severity": "error",
                    "ref": ref,
                    "target": f"{ref}.{uk}",
                    "message": f"Component '{ref}' pin '{uk}' does not exist in symbol '{lid}'",
                }
            )

        resolved_comp_pins[ref] = mapped_pins
        resolved_comp_nc[ref] = set(mapped_nc)

        if no_kicad_lib or not fp_spec or not fp_dirs:
            footprint_resolution[ref] = "skipped_no_kicad_lib" if no_kicad_lib else "no_footprint_dirs"
            _populate_fallback_geometry(comp, mapped_pins, world_pads_by_ref, world_courtyards_by_ref)
            continue

        mod_path = resolve_footprint_file(fp_spec, fp_dirs)
        if mod_path is None:
            footprint_resolution[ref] = f"not_found: {fp_spec}"
            _populate_fallback_geometry(comp, mapped_pins, world_pads_by_ref, world_courtyards_by_ref)
            continue

        mod_ast = _load_footprint_ast(mod_path, mod_ast_cache)
        all_pads = _extract_footprint_pads_from_ast(mod_ast, include_npth=True) if mod_ast is not None else []
        copper_pads = [p for p in all_pads if p["num"] and not p["is_npth"]]
        if mod_ast is not None and not comp.get("dnp"):
            world_pads_by_ref[ref] = _transform_pads_to_world(comp, all_pads, mapped_pins, source="kicad_mod")
            local_cy = _extract_footprint_courtyard_from_ast(mod_ast, all_pads)
            local_polys = _extract_footprint_courtyard_polys_from_ast(mod_ast)
            world_courtyards_by_ref[ref] = _transform_courtyard_to_world(
                comp, local_cy, source="kicad_mod", exact=True, local_polys=local_polys
            )
        if not copper_pads:
            footprint_resolution[ref] = f"no_copper_pads: {mod_path.name}"
            continue

        footprint_resolution[ref] = str(mod_path.name)
        min_pitch = _check_component_pads(ref, fp_spec, copper_pads, mapped_pins, mapped_nc, errors, raw_warnings)
        if min_pitch is not None:
            min_smd_pitch_by_ref[ref] = min_pitch

    return {
        "symbol_resolution": symbol_resolution,
        "footprint_resolution": footprint_resolution,
        "resolved_comp_pins": resolved_comp_pins,
        "resolved_comp_nc": resolved_comp_nc,
        "sym_pin_names_by_ref": sym_pin_names_by_ref,
        "sym_pin_elec_types_by_ref": sym_pin_elec_types_by_ref,
        "min_smd_pitch_by_ref": min_smd_pitch_by_ref,
        "world_pads_by_ref": world_pads_by_ref,
        "world_courtyards_by_ref": world_courtyards_by_ref,
    }
