#!/usr/bin/env python3
"""Static SI / EMC / PI auditor for KiCad 8/9/10 .kicad_pcb files (stdlib only)."""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import re
import sys
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._sexp import (
        find_all_sub,
        find_sub,
        is_gnd_name,
        parse_sexp,
        parse_xy,
        resolve_net_name,
    )
else:
    from _sexp import (
        find_all_sub,
        find_sub,
        is_gnd_name,
        parse_sexp,
        parse_xy,
        resolve_net_name,
    )

DEFAULT_BOARD_THICKNESS_MM = 1.6
DEFAULT_BULK_CAP_UF = 4.7

RULE_CATALOG: dict[str, dict[str, str]] = {
    "SI-001": {
        "category": "acute_or_90deg_bends",
        "severity": "warning",
        "basis": "IPC-2221 acid-trap etching & high-speed impedance discontinuity (45-deg chamfer heuristic)",
        "description": "Simple bends <= 92 deg or multi-way junctions < 85 deg",
    },
    "SI-002": {
        "category": "diff_pair_skew_warnings",
        "severity": "error",
        "basis": "USB 2.0 / IEEE 802.3 intra-pair skew budget (default <= 0.5 mm)",
        "description": "Differential pair length mismatch exceeding --max-diff-skew-mm",
    },
    "SI-003": {
        "category": "missing_return_vias",
        "severity": "warning",
        "basis": "EMC return-path loop inductance & lambda/10 stitching rule (<= 2.0 mm near HS vias)",
        "description": "High-speed signal via without nearby GND return stitching via",
    },
    "SI-004": {
        "category": "far_decoupling_caps",
        "severity": "warning",
        "basis": "Power Integrity (PI) local decoupling loop inductance rule",
        "description": "Non-bulk decoupling capacitor pad-to-IC distance exceeds --max-cap-dist-mm",
    },
    "SI-005": {
        "category": "keepout_intrusions",
        "severity": "error",
        "basis": "RF antenna / mechanical exclusion zone clearance",
        "description": "Copper trace or arc enters a specified or board-native keepout zone",
    },
    "SI-006": {
        "category": "diff_pair_vias",
        "severity": "error",
        "basis": "High-speed differential pair impedance continuity & stub/mode-conversion avoidance",
        "description": "High-speed differential pair transitions layers via signal via (opt-in via --forbid-diff-vias)",
    },
}

DIFF_PAIR_NETCLASSES = frozenset({"DIFF_PAIR", "USB_DIFF", "ETH_DIFF"})

HS_KEYWORDS = (
    "CLK",
    "SCK",
    "SCLK",
    "SPI",
    "QSPI",
    "USB",
    "D+",
    "D-",
    "DP",
    "DM",
    "MOSI",
    "MISO",
    "ETH",
    "LVDS",
    "CAN",
    "MIPI",
    "TX",
    "RX",
    "RF",
    "ANT",
)
PWR_KEYWORDS = ("12V", "24V", "5V", "3V3", "3.3V", "VCC", "VDD", "VM", "VIN", "VBUS")

_RKM_CAP_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+)([pnuµμm])(\d+)(?:f)?(?![A-Za-z0-9.])", re.IGNORECASE)
_SI_CAP_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d*)?|\.\d+)\s*([pnuµμm]f?|f)(?![A-Za-z0-9.])", re.IGNORECASE)
_CAP_UNIT_SCALE_UF = {
    "p": 1e-6,
    "n": 1e-3,
    "u": 1.0,
    "µ": 1.0,
    "μ": 1.0,
    "m": 1e3,
    "f": 1e6,
}


def is_pwr_name(name: str) -> bool:
    u = name.upper()
    return any(k in u for k in PWR_KEYWORDS)


def is_high_speed_name(name: str) -> bool:
    u = name.upper()
    return any(k in u for k in HS_KEYWORDS)


def _extract_net_from_sub(node: list, nets: dict[int, str]) -> str:
    net_sub = find_sub(node, "net")
    if not net_sub or len(net_sub) < 2:
        return ""
    if len(net_sub) >= 3:
        return str(net_sub[2])
    return resolve_net_name(str(net_sub[1]), nets)


def _extract_trace_width(node: list) -> float:
    width_sub = find_sub(node, "width")
    if width_sub is None:
        stroke_sub = find_sub(node, "stroke")
        if stroke_sub is not None:
            width_sub = find_sub(stroke_sub, "width")
    if width_sub and len(width_sub) >= 2 and not isinstance(width_sub[1], bool):
        try:
            return float(width_sub[1])
        except (TypeError, ValueError):
            return 0.0
    return 0.0


def local_to_board_xy(lx: float, ly: float, fx: float, fy: float, rot: float) -> tuple[float, float]:
    """Transform pad local coordinates to board coordinates using KiCad's Y-down CCW rotation."""
    rad = -math.radians(rot)
    ca, sa = math.cos(rad), math.sin(rad)
    return fx + lx * ca - ly * sa, fy + lx * sa + ly * ca


def parse_capacitance_uf(value: str | None) -> float | None:
    """Parse SI or RKM capacitance strings into microfarads (uF); return None if no explicit unit."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None

    m_rkm = _RKM_CAP_RE.search(text)
    m_si = _SI_CAP_RE.search(text)

    use_si = False
    if m_si and m_rkm:
        use_si = m_si.start() <= m_rkm.start()
    elif m_si:
        use_si = True

    if use_si and m_si:
        num_str, unit_raw = m_si.groups()
        unit_char = unit_raw[0].lower()
        scale = _CAP_UNIT_SCALE_UF.get(unit_char)
        if scale is not None:
            return float(num_str) * scale

    if m_rkm:
        whole, unit, frac = m_rkm.groups()
        scale = _CAP_UNIT_SCALE_UF.get(unit.lower())
        if scale is not None:
            return float(f"{whole}.{frac}") * scale

    return None


def _arc_geometry(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
) -> tuple[float, float | None, float | None, float, float, float]:
    """Compute exact 3-point circumcircle arc geometry (length, cx, cy, r, a0, signed_sweep)."""
    x1, y1 = start
    xm, ym = mid
    x2, y2 = end
    mx, my = xm - x1, ym - y1
    bx, by = x2 - x1, y2 - y1

    d_sm = math.hypot(mx, my)
    d_me = math.hypot(x2 - xm, y2 - ym)
    chord = math.hypot(bx, by)

    if d_sm < 1e-9 or d_me < 1e-9:
        return chord, None, None, 0.0, 0.0, 0.0

    m2 = mx * mx + my * my
    b2 = bx * bx + by * by
    d = 2.0 * (mx * by - my * bx)

    if abs(d) <= 1e-9 * max(1.0, m2 + b2):
        if chord < 1e-9:
            cx, cy = 0.5 * (x1 + xm), 0.5 * (y1 + ym)
            r = 0.5 * d_sm
            a0 = math.atan2(y1 - cy, x1 - cx)
            return math.pi * d_sm, cx, cy, r, a0, 2.0 * math.pi
        return chord, None, None, 0.0, 0.0, 0.0

    ux = (by * m2 - my * b2) / d
    uy = (mx * b2 - bx * m2) / d
    r = math.hypot(ux, uy)
    cx, cy = x1 + ux, y1 + uy

    tau = 2.0 * math.pi
    a0 = math.atan2(-uy, -ux)
    am = math.atan2(my - uy, mx - ux)
    a1 = math.atan2(by - uy, bx - ux)
    d_mid = (am - a0) % tau
    d_end = (a1 - a0) % tau
    signed_sweep = d_end if d_mid < d_end else -(tau - d_end)
    return r * abs(signed_sweep), cx, cy, r, a0, signed_sweep


def arc_length(start: tuple[float, float], mid: tuple[float, float], end: tuple[float, float]) -> float:
    """Return exact 3-point circumcircle arc length (minor or major), with chord fallback."""
    length, _, _, _, _, _ = _arc_geometry(start, mid, end)
    return length


def extract_board_data(root: list) -> dict:
    nets: dict[int, str] = {}
    segments: list[dict] = []
    arcs: list[dict] = []
    vias: list[dict] = []
    footprints: list[dict] = []
    keepout_zones: list[dict] = []
    board_thickness_mm = DEFAULT_BOARD_THICKNESS_MM
    copper_layer_entries: list[tuple[int, str]] = []

    for item in root:
        if not isinstance(item, list) or not item:
            continue
        tag = item[0]
        if tag == "general":
            thick_sub = find_sub(item, "thickness")
            if thick_sub and len(thick_sub) >= 2 and not isinstance(thick_sub[1], bool):
                try:
                    val = float(thick_sub[1])
                    if math.isfinite(val) and val > 0.0:
                        board_thickness_mm = val
                except (TypeError, ValueError):
                    pass
        elif tag == "layers":
            for entry in item[1:]:
                if not isinstance(entry, list) or len(entry) < 2:
                    continue
                if isinstance(entry[0], bool):
                    continue
                try:
                    ordinal = int(entry[0])
                except (TypeError, ValueError):
                    continue
                lname = str(entry[1])
                ltype = str(entry[2]).lower() if len(entry) >= 3 else ""
                if ltype in ("signal", "power", "mixed") or (lname.endswith(".Cu") and lname != "*.Cu"):
                    copper_layer_entries.append((ordinal, lname))
        elif tag == "net" and len(item) >= 3:
            try:
                nets[int(item[1])] = str(item[2])
            except ValueError:
                pass
        elif tag == "segment":
            start = parse_xy(find_sub(item, "start"))
            end = parse_xy(find_sub(item, "end"))
            layer_sub = find_sub(item, "layer")
            net_sub = find_sub(item, "net")
            if start and end and layer_sub and len(layer_sub) >= 2 and net_sub and len(net_sub) >= 2:
                segments.append(
                    {
                        "start": start,
                        "end": end,
                        "layer": str(layer_sub[1]),
                        "net": _extract_net_from_sub(item, nets),
                        "width": _extract_trace_width(item),
                    }
                )
        elif tag == "arc":
            start = parse_xy(find_sub(item, "start"))
            mid = parse_xy(find_sub(item, "mid"))
            end = parse_xy(find_sub(item, "end"))
            layer_sub = find_sub(item, "layer")
            net_sub = find_sub(item, "net")
            if start and mid and end and layer_sub and len(layer_sub) >= 2 and net_sub and len(net_sub) >= 2:
                arcs.append(
                    {
                        "start": start,
                        "mid": mid,
                        "end": end,
                        "layer": str(layer_sub[1]),
                        "net": _extract_net_from_sub(item, nets),
                        "width": _extract_trace_width(item),
                    }
                )
        elif tag == "via":
            at = parse_xy(find_sub(item, "at"))
            net_sub = find_sub(item, "net")
            if at and net_sub and len(net_sub) >= 2:
                layers_sub = find_sub(item, "layers")
                via_layers = [str(x) for x in layers_sub[1:]] if layers_sub and len(layers_sub) >= 2 else []
                vias.append(
                    {
                        "at": at,
                        "net": _extract_net_from_sub(item, nets),
                        "layers": via_layers,
                    }
                )
        elif tag == "footprint":
            at_sub = find_sub(item, "at")
            at = parse_xy(at_sub)
            rot = 0.0
            if at_sub and len(at_sub) >= 4 and not isinstance(at_sub[3], bool):
                try:
                    rot = float(at_sub[3])
                except (TypeError, ValueError):
                    rot = 0.0

            layer_sub = find_sub(item, "layer")
            layer = str(layer_sub[1]) if layer_sub and len(layer_sub) >= 2 else ""

            ref = ""
            value = ""
            for prop in find_all_sub(item, "property"):
                if len(prop) >= 3:
                    pname = str(prop[1])
                    if pname == "Reference" and not ref:
                        ref = str(prop[2])
                    elif pname == "Value" and not value:
                        value = str(prop[2])
            if not ref or not value:
                for fpt in find_all_sub(item, "fp_text"):
                    if len(fpt) >= 3:
                        ftype = str(fpt[1])
                        if ftype == "reference" and not ref:
                            ref = str(fpt[2])
                        elif ftype == "value" and not value:
                            value = str(fpt[2])

            attr_sub = find_sub(item, "attr")
            is_dnp = bool(attr_sub and any(str(tok).lower() == "dnp" for tok in attr_sub[1:]))
            if not is_dnp:
                dnp_sub = find_sub(item, "dnp")
                if dnp_sub and (len(dnp_sub) == 1 or str(dnp_sub[1]).lower() in ("yes", "true", "1")):
                    is_dnp = True
            if not is_dnp and re.search(r"(?<![A-Za-z0-9])(?:DNP|DNI|NM)(?![A-Za-z0-9])", value, re.IGNORECASE):
                is_dnp = True

            pads: list[dict] = []
            pad_nets: set[str] = set()
            for pad in find_all_sub(item, "pad"):
                pnet = find_sub(pad, "net")
                net_name = ""
                if pnet and len(pnet) >= 3:
                    net_name = str(pnet[2])
                elif pnet and len(pnet) == 2:
                    net_name = resolve_net_name(str(pnet[1]), nets)
                if net_name:
                    pad_nets.add(net_name)
                pat = parse_xy(find_sub(pad, "at"))
                if at and pat is not None:
                    pads.append(
                        {
                            "at": local_to_board_xy(pat[0], pat[1], at[0], at[1], rot),
                            "net": net_name,
                        }
                    )

            if at and ref:
                footprints.append(
                    {
                        "ref": ref,
                        "at": at,
                        "rot": rot,
                        "layer": layer,
                        "value": value,
                        "dnp": is_dnp,
                        "nets": sorted(pad_nets),
                        "pads": pads,
                    }
                )
        elif tag == "zone":
            ko_sub = find_sub(item, "keepout")
            if ko_sub is None:
                continue
            tracks_rule = find_sub(ko_sub, "tracks")
            if tracks_rule and len(tracks_rule) >= 2 and str(tracks_rule[1]).lower() == "allowed":
                continue

            zlayers: list[str] = []
            layer_sub = find_sub(item, "layer")
            if layer_sub and len(layer_sub) >= 2:
                zlayers.append(str(layer_sub[1]))
            layers_sub = find_sub(item, "layers")
            if layers_sub:
                for tok in layers_sub[1:]:
                    ltok = str(tok)
                    if ltok not in zlayers:
                        zlayers.append(ltok)

            poly_sub = find_sub(item, "polygon")
            pts_sub = find_sub(poly_sub, "pts") if poly_sub is not None else None
            pts: list[tuple[float, float]] = []
            if pts_sub is not None:
                for pt_node in pts_sub[1:]:
                    if not isinstance(pt_node, list) or not pt_node:
                        continue
                    if pt_node[0] == "xy":
                        xy = parse_xy(pt_node)
                        if xy is not None:
                            pts.append(xy)
                    elif pt_node[0] == "arc":
                        s_pt = parse_xy(find_sub(pt_node, "start"))
                        m_pt = parse_xy(find_sub(pt_node, "mid"))
                        e_pt = parse_xy(find_sub(pt_node, "end"))
                        if s_pt and m_pt and e_pt:
                            arc_pts = _sample_arc_points(s_pt, m_pt, e_pt, steps=16)
                            if pts and math.hypot(pts[-1][0] - arc_pts[0][0], pts[-1][1] - arc_pts[0][1]) <= 1e-6:
                                pts.extend(arc_pts[1:])
                            else:
                                pts.extend(arc_pts)
            if len(pts) < 3:
                continue

            name_sub = find_sub(item, "name")
            zname = str(name_sub[1]).strip() if name_sub and len(name_sub) >= 2 and str(name_sub[1]).strip() else f"KEEPOUT_{len(keepout_zones) + 1}"
            keepout_zones.append(
                {
                    "name": zname,
                    "layers": zlayers,
                    "points": pts,
                }
            )

    copper_layer_entries.sort(key=lambda pair: pair[0])
    copper_layers = [name for _, name in copper_layer_entries]

    return {
        "nets": nets,
        "segments": segments,
        "arcs": arcs,
        "vias": vias,
        "footprints": footprints,
        "keepout_zones": keepout_zones,
        "board_thickness_mm": board_thickness_mm,
        "copper_layers": copper_layers,
    }


def check_acute_bends(segments: list[dict], arcs: list[dict] | None = None) -> list[dict]:
    """Detect <= 92 deg turns on simple bends (2 segments/arcs) and < 85 deg acute angles at junctions (>= 3)."""
    by_group_segs: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for seg in segments:
        if not seg["net"]:
            continue
        by_group_segs[(seg["net"], seg["layer"])].append(seg)

    by_group_arcs: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for arc in arcs or ():
        if not arc.get("net"):
            continue
        by_group_arcs[(arc["net"], arc["layer"])].append(arc)

    all_groups = sorted(set(by_group_segs.keys()) | set(by_group_arcs.keys()))
    findings: list[dict] = []
    for net_name, layer in all_groups:
        segs = by_group_segs.get((net_name, layer), [])
        group_arcs = by_group_arcs.get((net_name, layer), [])
        adj: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
        for s in segs:
            x1, y1 = s["start"]
            x2, y2 = s["end"]
            length = math.hypot(x2 - x1, y2 - y1)
            if length < 0.05 - 1e-9:
                continue
            k1 = (round(x1 * 100), round(y1 * 100))
            k2 = (round(x2 * 100), round(y2 * 100))
            if k1 == k2:
                continue
            adj[k1].append((x2 - x1, y2 - y1))
            adj[k2].append((x1 - x2, y1 - y2))

        for a in group_arcs:
            x1, y1 = a["start"]
            x2, y2 = a["end"]
            length, cx, cy, r, a0, signed_sweep = _arc_geometry(a["start"], a["mid"], a["end"])
            if length < 0.05 - 1e-9:
                continue
            k1 = (round(x1 * 100), round(y1 * 100))
            k2 = (round(x2 * 100), round(y2 * 100))
            if k1 == k2:
                continue
            if cx is not None and r > 1e-9:
                sgn = 1.0 if signed_sweep >= 0.0 else -1.0
                v_start = (-math.sin(a0) * sgn, math.cos(a0) * sgn)
                a1 = a0 + signed_sweep
                v_end = (math.sin(a1) * sgn, -math.cos(a1) * sgn)
            else:
                v_start = (x2 - x1, y2 - y1)
                v_end = (x1 - x2, y1 - y2)
            adj[k1].append(v_start)
            adj[k2].append(v_end)

        for pt, vecs in adj.items():
            n_vecs = len(vecs)
            if n_vecs < 2:
                continue
            for idx_a in range(n_vecs):
                for idx_b in range(idx_a + 1, n_vecs):
                    ax, ay = vecs[idx_a]
                    bx, by = vecs[idx_b]
                    na, nb = math.hypot(ax, ay), math.hypot(bx, by)
                    if na < 1e-6 or nb < 1e-6:
                        continue
                    cos_ang = max(-1.0, min(1.0, (ax * bx + ay * by) / (na * nb)))
                    angle_deg = math.degrees(math.acos(cos_ang))
                    is_bad = (angle_deg <= 92.0) if n_vecs == 2 else (angle_deg < 85.0)
                    if is_bad:
                        findings.append(
                            {
                                "net": net_name,
                                "layer": layer,
                                "at_mm": [pt[0] / 100.0, pt[1] / 100.0],
                                "angle_deg": round(angle_deg, 1),
                            }
                        )
    return findings


def _via_z_length(
    via: dict,
    board_thickness_mm: float,
    layer_index: dict[str, int],
) -> float:
    layers = via.get("layers") or []
    n_layers = len(layer_index)
    if n_layers >= 2 and len(layers) >= 2:
        l1, l2 = str(layers[0]), str(layers[1])
        if l1 in layer_index and l2 in layer_index:
            return board_thickness_mm * abs(layer_index[l1] - layer_index[l2]) / (n_layers - 1)
    return board_thickness_mm


def load_netclass_map(
    pro_path: Path | None,
) -> tuple[dict[str, set[str]], list[tuple[str, str]]]:
    """Load NetClass assignments and wildcard patterns from a companion .kicad_pro file."""
    if pro_path is None or not pro_path.is_file():
        return {}, []
    try:
        raw = json.loads(pro_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}, []
    if not isinstance(raw, dict):
        return {}, []
    net_settings = raw.get("net_settings")
    if not isinstance(net_settings, dict):
        return {}, []

    assignments: dict[str, set[str]] = defaultdict(set)
    raw_assign = net_settings.get("netclass_assignments")
    if isinstance(raw_assign, dict):
        for net_name, classes in raw_assign.items():
            if not isinstance(net_name, str) or not net_name.strip():
                continue
            if isinstance(classes, str) and classes.strip():
                assignments[net_name].add(classes.strip())
            elif isinstance(classes, list):
                for cls in classes:
                    if isinstance(cls, str) and cls.strip():
                        assignments[net_name].add(cls.strip())

    patterns: list[tuple[str, str]] = []
    raw_patterns = net_settings.get("netclass_patterns")
    if isinstance(raw_patterns, list):
        for entry in raw_patterns:
            if not isinstance(entry, dict):
                continue
            pat = entry.get("pattern")
            nc = entry.get("netclass")
            if isinstance(pat, str) and pat.strip() and isinstance(nc, str) and nc.strip():
                patterns.append((pat.strip(), nc.strip()))

    return dict(assignments), patterns


def _resolve_net_classes(
    net_name: str,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> set[str]:
    classes: set[str] = set()
    if pro_netclasses and net_name in pro_netclasses:
        classes.update(pro_netclasses[net_name])
    if pro_patterns:
        for pat, nc in pro_patterns:
            if fnmatch.fnmatchcase(net_name, pat):
                classes.add(nc)
    return classes


_NON_DIFF_BASE_NO_SEP = frozenset({"E", "I", "VI", "CS", "BT", "PI", "O", "R", "S", "T"})


def extract_diff_pairs(
    net_names: Iterable[str],
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """Identify differential pairs by P/N or +/- suffix, optionally filtered by .kicad_pro NetClasses."""
    candidates: dict[str, dict[str, str]] = defaultdict(dict)
    has_sep: dict[str, bool] = {}
    for name in net_names:
        if not name:
            continue
        m = re.match(r"^(.*?)(?:(_)(P|N)|([+-])|(P|N))$", name, re.IGNORECASE)
        if m:
            base = m.group(1)
            if not base:
                continue
            explicit_sep = bool(m.group(2) or m.group(4))
            pol = (m.group(3) or m.group(4) or m.group(5)).upper()
            pol_norm = "P" if pol in ("P", "+") else "N"
            candidates[base][pol_norm] = name
            has_sep[base] = has_sep.get(base, False) or explicit_sep

    has_pro = bool(pro_netclasses or pro_patterns)
    pairs: dict[str, dict[str, str]] = {}
    for base, sides in candidates.items():
        if "P" not in sides or "N" not in sides:
            continue
        if has_pro:
            cls_p = _resolve_net_classes(sides["P"], pro_netclasses, pro_patterns)
            cls_n = _resolve_net_classes(sides["N"], pro_netclasses, pro_patterns)
            is_diff_p = any(c.upper() in DIFF_PAIR_NETCLASSES for c in cls_p)
            is_diff_n = any(c.upper() in DIFF_PAIR_NETCLASSES for c in cls_n)
            # In KiCad .kicad_pro, DEFAULT nets are omitted from netclass_assignments.
            # Skip pairs where neither side belongs to a differential NetClass.
            if not (is_diff_p or is_diff_n):
                continue
        else:
            if not has_sep.get(base, False) and (
                len(base) < 2 or base.upper() in _NON_DIFF_BASE_NO_SEP
            ):
                continue
        pairs[base] = sides
    return pairs


def check_diff_skew(
    segments: list[dict],
    max_skew_mm: float,
    arcs: list[dict] | None = None,
    vias: list[dict] | None = None,
    board_thickness_mm: float = DEFAULT_BOARD_THICKNESS_MM,
    copper_layers: list[str] | None = None,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> list[dict]:
    net_len: dict[str, float] = defaultdict(float)
    for s in segments:
        name = s["net"]
        if name:
            net_len[name] += math.hypot(s["end"][0] - s["start"][0], s["end"][1] - s["start"][1])

    for a in arcs or ():
        name = a.get("net", "")
        if name:
            net_len[name] += arc_length(a["start"], a["mid"], a["end"])

    layer_index = {name: idx for idx, name in enumerate(copper_layers or ())}
    for v in vias or ():
        name = v.get("net", "")
        if name:
            net_len[name] += _via_z_length(v, board_thickness_mm, layer_index)

    pairs = extract_diff_pairs(
        net_len.keys(),
        pro_netclasses=pro_netclasses,
        pro_patterns=pro_patterns,
    )

    warnings: list[dict] = []
    for base, sides in pairs.items():
        len_p = net_len[sides["P"]]
        len_n = net_len[sides["N"]]
        skew = abs(len_p - len_n)
        if skew > max_skew_mm:
            warnings.append(
                {
                    "pair": base,
                    "len_p_mm": round(len_p, 2),
                    "len_n_mm": round(len_n, 2),
                    "skew_mm": round(skew, 2),
                    "limit_mm": max_skew_mm,
                }
            )
    return warnings


def check_diff_pair_vias(
    vias: list[dict],
    segments: list[dict],
    arcs: list[dict] | None = None,
    *,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """Flag vias placed on differential pair nets (SI-006, opt-in via --forbid-diff-vias)."""
    all_nets = (
        {s["net"] for s in segments if s.get("net")}
        | {a["net"] for a in (arcs or ()) if a.get("net")}
        | {v["net"] for v in vias if v.get("net")}
    )
    pairs = extract_diff_pairs(
        all_nets,
        pro_netclasses=pro_netclasses,
        pro_patterns=pro_patterns,
    )
    net_to_pair: dict[str, str] = {}
    for base, sides in pairs.items():
        net_to_pair[sides["P"]] = base
        net_to_pair[sides["N"]] = base

    findings: list[dict] = []
    for v in vias:
        net_name = v.get("net", "")
        if net_name in net_to_pair:
            vx, vy = v["at"]
            findings.append(
                {
                    "pair": net_to_pair[net_name],
                    "net": net_name,
                    "via_at_mm": [round(vx, 2), round(vy, 2)],
                    "layers": list(v.get("layers") or []),
                }
            )
    return findings


def check_return_vias(vias: list[dict], radius_mm: float) -> list[dict]:
    gnd_vias = [v["at"] for v in vias if is_gnd_name(v["net"])]
    warnings: list[dict] = []
    for v in vias:
        name = v["net"]
        if not name or is_gnd_name(name) or not is_high_speed_name(name):
            continue
        vx, vy = v["at"]
        min_d = min((math.hypot(vx - gx, vy - gy) for gx, gy in gnd_vias), default=float("inf"))
        if min_d > radius_mm:
            warnings.append(
                {
                    "net": name,
                    "via_at_mm": [round(vx, 2), round(vy, 2)],
                    "nearest_gnd_via_mm": None if math.isinf(min_d) else round(min_d, 2),
                    "limit_mm": radius_mm,
                }
            )
    return warnings


def check_decoupling_caps(
    footprints: list[dict],
    max_dist_mm: float,
    bulk_cap_uf: float = DEFAULT_BULK_CAP_UF,
) -> list[dict]:
    ics = [
        fp
        for fp in footprints
        if re.match(r"^U\d+", fp["ref"], re.IGNORECASE) and not fp.get("dnp", False)
    ]
    if not ics:
        return []

    warnings: list[dict] = []
    for fp in footprints:
        if not re.match(r"^C\d+", fp["ref"], re.IGNORECASE):
            continue
        if fp.get("dnp", False):
            continue
        cap_uf = parse_capacitance_uf(fp.get("value", ""))
        if cap_uf is not None and cap_uf >= bulk_cap_uf:
            continue

        has_gnd = any(is_gnd_name(n) for n in fp["nets"])
        cap_pwr_nets = {n for n in fp["nets"] if is_pwr_name(n)}
        if not (has_gnd and cap_pwr_nets):
            continue

        matching_ics = [ic for ic in ics if any(n in cap_pwr_nets for n in ic.get("nets", []))]
        candidate_ics = matching_ics if matching_ics else ics

        cap_pads = fp.get("pads") or []
        cap_pwr_pts = [p["at"] for p in cap_pads if p.get("net") in cap_pwr_nets]
        cap_all_pts = [p["at"] for p in cap_pads] if cap_pads else [fp["at"]]

        best_ic = None
        best_pad_dist = float("inf")
        best_center_dist = float("inf")
        for ic in candidate_ics:
            ic_pads = ic.get("pads") or []
            ic_pwr_pts = [p["at"] for p in ic_pads if p.get("net") in cap_pwr_nets]
            if cap_pwr_pts and ic_pwr_pts:
                pts_c, pts_i = cap_pwr_pts, ic_pwr_pts
            else:
                pts_c = cap_all_pts
                pts_i = [p["at"] for p in ic_pads] if ic_pads else [ic["at"]]

            pad_dist = min(math.hypot(cx - ix, cy - iy) for cx, cy in pts_c for ix, iy in pts_i)
            center_dist = math.hypot(fp["at"][0] - ic["at"][0], fp["at"][1] - ic["at"][1])
            if (pad_dist, center_dist) < (best_pad_dist, best_center_dist):
                best_pad_dist = pad_dist
                best_center_dist = center_dist
                best_ic = ic

        if best_ic is not None and best_pad_dist > max_dist_mm:
            warnings.append(
                {
                    "cap": fp["ref"],
                    "nearest_ic": best_ic["ref"],
                    "pad_dist_mm": round(best_pad_dist, 2),
                    "center_dist_mm": round(best_center_dist, 2),
                    "limit_mm": max_dist_mm,
                }
            )
    return warnings


def _segment_intersects_box_liang_barsky(
    p1: tuple[float, float],
    p2: tuple[float, float],
    x_lo: float,
    y_lo: float,
    x_hi: float,
    y_hi: float,
) -> bool:
    x_lo, x_hi = min(x_lo, x_hi), max(x_lo, x_hi)
    y_lo, y_hi = min(y_lo, y_hi), max(y_lo, y_hi)

    dx = p2[0] - p1[0]
    dy = p2[1] - p1[1]
    t0 = 0.0
    t1 = 1.0
    eps_par = 1e-12
    eps_t = 1e-9

    for p, q in (
        (-dx, p1[0] - x_lo),
        (dx, x_hi - p1[0]),
        (-dy, p1[1] - y_lo),
        (dy, y_hi - p1[1]),
    ):
        if abs(p) <= eps_par:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1 + eps_t:
                    return False
                t0 = max(t0, r)
            else:
                if r < t0 - eps_t:
                    return False
                t1 = min(t1, r)

    return t0 <= t1 + eps_t


def _sample_arc_points(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
    steps: int | None = None,
) -> list[tuple[float, float]]:
    _, cx, cy, r, a0, signed_sweep = _arc_geometry(start, mid, end)
    if cx is None or cy is None or r <= 0.0:
        return [start, mid, end]
    if steps is None:
        max_sagitta_mm = 0.002
        if r > max_sagitta_mm:
            cos_half = max(-1.0, 1.0 - max_sagitta_mm / r)
            dtheta_max = 2.0 * math.acos(cos_half)
            if dtheta_max <= 0.0:
                steps = 2048
            else:
                steps = min(2048, max(16, int(math.ceil(abs(signed_sweep) / dtheta_max))))
        else:
            steps = 16
    return [
        (cx + r * math.cos(a0 + signed_sweep * (i / steps)), cy + r * math.sin(a0 + signed_sweep * (i / steps)))
        for i in range(steps + 1)
    ]


def _point_on_segment(
    pt: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
    eps: float = 1e-6,
) -> bool:
    px, py = pt
    ax, ay = a
    bx, by = b
    if px < min(ax, bx) - eps or px > max(ax, bx) + eps or py < min(ay, by) - eps or py > max(ay, by) + eps:
        return False
    dx, dy = bx - ax, by - ay
    seg_len = math.hypot(dx, dy)
    if seg_len <= eps:
        return math.hypot(px - ax, py - ay) <= eps
    cross = abs((px - ax) * dy - (py - ay) * dx) / seg_len
    return cross <= eps


def _point_in_polygon(
    pt: tuple[float, float],
    poly: list[tuple[float, float]],
    eps: float = 1e-6,
) -> bool:
    m = len(poly)
    if m < 3:
        return False
    for k in range(m):
        if _point_on_segment(pt, poly[k], poly[(k + 1) % m], eps=eps):
            return True
    px, py = pt
    inside = False
    for k in range(m):
        x1, y1 = poly[k]
        x2, y2 = poly[(k + 1) % m]
        if (y1 > py) != (y2 > py):
            x_int = x1 + (py - y1) * (x2 - x1) / (y2 - y1)
            if px < x_int:
                inside = not inside
    return inside


def _segments_intersect_inclusive(
    p1: tuple[float, float],
    p2: tuple[float, float],
    q1: tuple[float, float],
    q2: tuple[float, float],
    eps: float = 1e-9,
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
    if abs(o1) <= eps and _point_on_segment(q1, p1, p2):
        return True
    if abs(o2) <= eps and _point_on_segment(q2, p1, p2):
        return True
    if abs(o3) <= eps and _point_on_segment(p1, q1, q2):
        return True
    if abs(o4) <= eps and _point_on_segment(p2, q1, q2):
        return True
    return False


def _segment_intersects_polygon(
    p1: tuple[float, float],
    p2: tuple[float, float],
    poly: list[tuple[float, float]],
    bbox: tuple[float, float, float, float] | None = None,
) -> bool:
    if len(poly) < 3:
        return False
    if bbox is None:
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        x_lo, y_lo, x_hi, y_hi = min(xs), min(ys), max(xs), max(ys)
    else:
        x_lo, y_lo, x_hi, y_hi = bbox
    if not _segment_intersects_box_liang_barsky(p1, p2, x_lo, y_lo, x_hi, y_hi):
        return False
    if _point_in_polygon(p1, poly) or _point_in_polygon(p2, poly):
        return True
    m = len(poly)
    for k in range(m):
        if _segments_intersect_inclusive(p1, p2, poly[k], poly[(k + 1) % m]):
            return True
    return False


def _layer_matches_zone(layer: str, zlayers: list[str]) -> bool:
    if not zlayers:
        return True
    if "*.Cu" in zlayers and layer.endswith(".Cu"):
        return True
    return layer in zlayers


def check_keepout(
    segments: list[dict],
    boxes: list[tuple[float, float, float, float]],
    arcs: list[dict] | None = None,
    keepout_zones: list[dict] | None = None,
) -> list[dict]:
    violations: list[dict] = []
    for bx1, by1, bx2, by2 in boxes:
        x_lo, x_hi = min(bx1, bx2), max(bx1, bx2)
        y_lo, y_hi = min(by1, by2), max(by1, by2)
        for s in segments:
            if _segment_intersects_box_liang_barsky(s["start"], s["end"], x_lo, y_lo, x_hi, y_hi):
                violations.append(
                    {
                        "net": s["net"],
                        "layer": s["layer"],
                        "box": [x_lo, y_lo, x_hi, y_hi],
                    }
                )
        for a in arcs or ():
            pts = _sample_arc_points(a["start"], a["mid"], a["end"])
            for i in range(len(pts) - 1):
                if _segment_intersects_box_liang_barsky(pts[i], pts[i + 1], x_lo, y_lo, x_hi, y_hi):
                    violations.append(
                        {
                            "net": a["net"],
                            "layer": a["layer"],
                            "box": [x_lo, y_lo, x_hi, y_hi],
                        }
                    )
                    break

    for zone in keepout_zones or ():
        poly = zone.get("points") or []
        if len(poly) < 3:
            continue
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        zbbox = (min(xs), min(ys), max(xs), max(ys))
        zlayers = zone.get("layers") or []
        zname = zone.get("name", "KEEPOUT")

        for s in segments:
            if not _layer_matches_zone(s["layer"], zlayers):
                continue
            if _segment_intersects_polygon(s["start"], s["end"], poly, bbox=zbbox):
                violations.append(
                    {
                        "net": s["net"],
                        "layer": s["layer"],
                        "zone_name": zname,
                        "source": "pcb_keepout_zone",
                    }
                )
        for a in arcs or ():
            if not _layer_matches_zone(a["layer"], zlayers):
                continue
            pts = _sample_arc_points(a["start"], a["mid"], a["end"])
            for i in range(len(pts) - 1):
                if _segment_intersects_polygon(pts[i], pts[i + 1], poly, bbox=zbbox):
                    violations.append(
                        {
                            "net": a["net"],
                            "layer": a["layer"],
                            "zone_name": zname,
                            "source": "pcb_keepout_zone",
                        }
                    )
                    break
    return violations


def _annotate_findings(findings: list[dict], rule_id: str) -> list[dict]:
    meta = RULE_CATALOG[rule_id]
    annotated: list[dict] = []
    for item in findings:
        entry = dict(item)
        entry["rule_id"] = rule_id
        entry["severity"] = meta["severity"]
        entry["basis"] = meta["basis"]
        annotated.append(entry)
    return annotated


def _load_waivers(waive_file: str | None, waive_rules: list[str]) -> list[dict[str, str]]:
    """Load and validate rule waivers; every waiver requires a non-empty reason."""
    waivers: list[dict[str, str]] = []

    if waive_file:
        wp = Path(waive_file).resolve()
        if not wp.is_file():
            raise ValueError(f"Waiver file not found: {wp}")
        raw = json.loads(wp.read_text(encoding="utf-8-sig"))
        items = raw.get("waivers") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            raise ValueError("Waiver file must contain a JSON array or {'waivers': [...]}")
        for idx, entry in enumerate(items):
            if not isinstance(entry, dict):
                raise ValueError(f"Waiver entry[{idx}] must be a JSON object")
            rid = str(entry.get("rule_id", "")).strip().upper()
            if rid not in RULE_CATALOG:
                raise ValueError(f"Waiver entry[{idx}] has unknown rule_id {rid!r}; valid: {', '.join(sorted(RULE_CATALOG))}")
            reason = str(entry.get("reason", "")).strip()
            if not reason:
                raise ValueError(f"Waiver entry[{idx}] for {rid} requires a non-empty 'reason'")
            target = str(entry.get("target", "")).strip()
            waivers.append({"rule_id": rid, "reason": reason, "target": target})

    for raw_spec in waive_rules:
        rule_part, sep, reason_part = raw_spec.partition(":")
        if not sep or not reason_part.strip():
            raise ValueError(f"Invalid --waive-rule '{raw_spec}'; expected 'RULE_ID:REASON' or 'RULE_ID@TARGET:REASON' with non-empty reason")
        if "@" in rule_part:
            rid_raw, _, target_raw = rule_part.partition("@")
            target = target_raw.strip()
        else:
            rid_raw = rule_part
            target = ""
        rid = rid_raw.strip().upper()
        if rid not in RULE_CATALOG:
            raise ValueError(f"Unknown rule_id {rid!r} in --waive-rule; valid: {', '.join(sorted(RULE_CATALOG))}")
        waivers.append({"rule_id": rid, "reason": reason_part.strip(), "target": target})

    return waivers


def _matches_waiver(finding: dict, waiver: dict[str, str]) -> bool:
    if finding.get("rule_id") != waiver["rule_id"]:
        return False
    target = waiver.get("target", "").strip().lower()
    if not target:
        return True
    candidates = [
        str(finding.get(k, "")).lower()
        for k in ("net", "pair", "cap", "nearest_ic", "layer", "zone_name")
        if finding.get(k)
    ]
    return any(target == c or target in c for c in candidates)


def _apply_waivers(
    findings: list[dict],
    waivers: list[dict[str, str]],
) -> tuple[list[dict], list[dict]]:
    if not waivers:
        return findings, []
    active: list[dict] = []
    waived: list[dict] = []
    for item in findings:
        matched = next((w for w in waivers if _matches_waiver(item, w)), None)
        if matched is not None:
            w_item = dict(item)
            w_item["waived_by"] = dict(matched)
            waived.append(w_item)
        else:
            active.append(item)
    return active, waived


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Static SI / EMC / PI audit for KiCad .kicad_pcb files.")
    parser.add_argument("--pcb", required=True, help="Path to .kicad_pcb")
    parser.add_argument("--pro", help="Optional path to .kicad_pro for NetClass filtering (auto-detected if adjacent)")
    parser.add_argument("--max-diff-skew-mm", type=float, default=0.5)
    parser.add_argument("--return-via-radius-mm", type=float, default=2.0)
    parser.add_argument("--max-cap-dist-mm", type=float, default=15.0)
    parser.add_argument(
        "--bulk-cap-uf",
        type=float,
        default=DEFAULT_BULK_CAP_UF,
        help=f"Exclude bulk capacitors >= this capacitance in uF (default {DEFAULT_BULK_CAP_UF})",
    )
    parser.add_argument("--keepout", action="append", default=[], help="Keepout box 'x1,y1,x2,y2' in mm")
    parser.add_argument(
        "--forbid-diff-vias",
        action="store_true",
        help="Enable SI-006: flag vias on high-speed differential pair nets",
    )
    parser.add_argument("--waive", help="Optional JSON file of rule waivers (each requiring rule_id and reason)")
    parser.add_argument(
        "--waive-rule",
        action="append",
        default=[],
        help="Inline waiver 'RULE_ID:REASON' or 'RULE_ID@TARGET:REASON' (non-empty reason required)",
    )
    parser.add_argument("--out-json", help="Optional path to save full JSON audit report")
    parser.add_argument("--strict", action="store_true", help="Exit with code 1 if any unwaived SI/EMC finding remains")
    args = parser.parse_args(argv)

    pcb_path = Path(args.pcb).resolve()
    if not pcb_path.exists():
        print(f"[FAIL] PCB file not found: {pcb_path}")
        return 1

    try:
        waivers = _load_waivers(args.waive, args.waive_rule)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Invalid waiver specification: {exc}", file=sys.stderr)
        return 1

    boxes: list[tuple[float, float, float, float]] = []
    for raw in args.keepout:
        try:
            parts = [float(x.strip()) for x in raw.split(",")]
        except ValueError:
            print(f"[FAIL] Invalid --keepout '{raw}'; expected 4 finite numbers 'x1,y1,x2,y2'")
            return 1
        if len(parts) != 4 or not all(math.isfinite(v) for v in parts):
            print(f"[FAIL] Invalid --keepout '{raw}'; expected 4 finite numbers 'x1,y1,x2,y2'")
            return 1
        boxes.append((parts[0], parts[1], parts[2], parts[3]))

    try:
        root = parse_sexp(pcb_path.read_text(encoding="utf-8", errors="ignore"))
    except ValueError as exc:
        print(f"[FAIL] Failed to parse PCB S-expression: {exc}")
        return 1
    if not root:
        print(f"[FAIL] Empty or invalid PCB S-expression: {pcb_path}")
        return 1

    data = extract_board_data(root)
    pro_path = Path(args.pro).resolve() if args.pro else pcb_path.with_suffix(".kicad_pro")
    pro_netclasses, pro_patterns = load_netclass_map(pro_path if pro_path.is_file() else None)

    acute_raw = _annotate_findings(check_acute_bends(data["segments"], arcs=data["arcs"]), "SI-001")
    skew_raw = _annotate_findings(
        check_diff_skew(
            data["segments"],
            args.max_diff_skew_mm,
            arcs=data["arcs"],
            vias=data["vias"],
            board_thickness_mm=data["board_thickness_mm"],
            copper_layers=data["copper_layers"],
            pro_netclasses=pro_netclasses,
            pro_patterns=pro_patterns,
        ),
        "SI-002",
    )
    ret_vias_raw = _annotate_findings(check_return_vias(data["vias"], args.return_via_radius_mm), "SI-003")
    caps_raw = _annotate_findings(
        check_decoupling_caps(
            data["footprints"],
            args.max_cap_dist_mm,
            bulk_cap_uf=args.bulk_cap_uf,
        ),
        "SI-004",
    )
    keepout_raw = _annotate_findings(
        check_keepout(
            data["segments"],
            boxes,
            arcs=data["arcs"],
            keepout_zones=data["keepout_zones"],
        ),
        "SI-005",
    )
    diff_vias_raw = (
        _annotate_findings(
            check_diff_pair_vias(
                data["vias"],
                data["segments"],
                arcs=data["arcs"],
                pro_netclasses=pro_netclasses,
                pro_patterns=pro_patterns,
            ),
            "SI-006",
        )
        if args.forbid_diff_vias
        else []
    )

    acute, w_acute = _apply_waivers(acute_raw, waivers)
    skew, w_skew = _apply_waivers(skew_raw, waivers)
    ret_vias, w_ret = _apply_waivers(ret_vias_raw, waivers)
    caps, w_caps = _apply_waivers(caps_raw, waivers)
    keepout_hits, w_keepout = _apply_waivers(keepout_raw, waivers)
    diff_vias, w_diff_vias = _apply_waivers(diff_vias_raw, waivers)
    all_waived = w_acute + w_skew + w_ret + w_caps + w_keepout + w_diff_vias

    active_nets = (
        {s["net"] for s in data["segments"] if s["net"]}
        | {a["net"] for a in data["arcs"] if a["net"]}
        | {v["net"] for v in data["vias"] if v["net"]}
    )

    report = {
        "pcb": str(pcb_path),
        "rule_catalog": RULE_CATALOG,
        "summary": {
            "nets_count": max(len(data["nets"]), len(active_nets)),
            "segments_count": len(data["segments"]),
            "arcs_count": len(data["arcs"]),
            "vias_count": len(data["vias"]),
            "footprints_count": len(data["footprints"]),
            "acute_or_90deg_bends": len(acute),
            "diff_pair_skew_warnings": len(skew),
            "missing_return_vias": len(ret_vias),
            "far_decoupling_caps": len(caps),
            "keepout_intrusions": len(keepout_hits),
            "diff_pair_vias": len(diff_vias),
            "waived_count": len(all_waived),
        },
        "findings": {
            "acute_or_90deg_bends": acute[:30],
            "diff_pair_skew_warnings": skew,
            "missing_return_vias": ret_vias,
            "far_decoupling_caps": caps,
            "keepout_intrusions": keepout_hits,
            "diff_pair_vias": diff_vias,
        },
        "waived_findings": all_waived,
    }

    if args.out_json:
        out_p = Path(args.out_json).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")

    s = report["summary"]
    total_warnings = (
        s["acute_or_90deg_bends"]
        + s["diff_pair_skew_warnings"]
        + s["missing_return_vias"]
        + s["far_decoupling_caps"]
        + s["keepout_intrusions"]
        + s["diff_pair_vias"]
    )
    print(
        f"[SI/EMC AUDIT] nets={s['nets_count']} segs={s['segments_count']} arcs={s['arcs_count']} "
        f"vias={s['vias_count']} fps={s['footprints_count']} | "
        f"90/acute={s['acute_or_90deg_bends']}, skew={s['diff_pair_skew_warnings']}, "
        f"ret_via={s['missing_return_vias']}, far_cap={s['far_decoupling_caps']}, "
        f"keepout={s['keepout_intrusions']}, diff_via={s['diff_pair_vias']}, waived={s['waived_count']}"
    )

    if args.strict and total_warnings > 0:
        print("[FAIL] SI/EMC audit failed in --strict mode.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
