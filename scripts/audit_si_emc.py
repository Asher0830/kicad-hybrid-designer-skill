#!/usr/bin/env python3
"""Static SI / EMC / PI auditor for KiCad 8/9/10 .kicad_pcb files (stdlib only)."""

from __future__ import annotations

import argparse
import fnmatch
import heapq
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
    from ._pipeline.return_path import analyze_return_paths
    from ._pipeline.power_integrity import (
        check_power_copper_necking,
        load_pro_power_width_mm,
        resolve_power_audit_params,
    )
    from ._scaffold.netclasses import (
        DIFF_PAIR_NETCLASSES,
        DIFF_SKEW_DEFAULT_BY_NETCLASS,
        HS_90DEG_NETCLASSES,
        HS_RETURN_VIA_NETCLASSES,
    )
    from ._sexp import (
        find_all_sub,
        find_sub,
        is_gnd_name,
        parse_sexp,
        parse_xy,
        resolve_net_name,
    )
else:
    from _pipeline.return_path import analyze_return_paths
    from _pipeline.power_integrity import (
        check_power_copper_necking,
        load_pro_power_width_mm,
        resolve_power_audit_params,
    )
    from _scaffold.netclasses import (
        DIFF_PAIR_NETCLASSES,
        DIFF_SKEW_DEFAULT_BY_NETCLASS,
        HS_90DEG_NETCLASSES,
        HS_RETURN_VIA_NETCLASSES,
    )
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
_IN_LAYER_RE = re.compile(r"^In(\d+)\.Cu$", re.IGNORECASE)


def _copper_stackup_sort_key(entry: tuple[int, str], file_idx: int) -> tuple[int, int, int, int]:
    """Order KiCad copper layers in physical top-to-bottom stackup order (KiCad 8/9/10 ID safe)."""
    ordinal, name = entry
    if name == "F.Cu":
        return (0, 0, ordinal, file_idx)
    m = _IN_LAYER_RE.match(name)
    if m:
        return (1, int(m.group(1)), ordinal, file_idx)
    if name == "B.Cu":
        return (2, 0, ordinal, file_idx)
    return (1, 10000 + ordinal, ordinal, file_idx)

RULE_CATALOG: dict[str, dict[str, str]] = {
    "SI-001": {
        "category": "acute_or_90deg_bends",
        "severity": "warning",
        "basis": "IPC-2221 acid-trap etching (<85 deg error) & high-speed impedance discontinuity (90 deg HS warning)",
        "description": "Acute bends < 85 deg (error on all nets) or <= 92 deg simple bends on high-speed nets (warning)",
    },
    "SI-002": {
        "category": "diff_pair_skew_warnings",
        "severity": "error",
        "basis": "USB 2.0 (1.0 mm) / IEEE 802.3 (1.5 mm) / generic diff pair (0.5 mm) intra-pair skew budget",
        "description": "Differential pair length exceeds NetClass skew budget or series-coupled via counts differ",
    },
    "SI-003": {
        "category": "missing_return_vias",
        "severity": "warning",
        "basis": "EMC return-path loop inductance & lambda/10 stitching rule (<= 2.0 mm near HS vias)",
        "description": "High-speed signal via without nearby GND return stitching via or PTH GND pad",
    },
    "SI-004": {
        "category": "far_decoupling_caps",
        "severity": "warning",
        "basis": "Power Integrity (PI) local decoupling loop inductance rule",
        "description": "Non-bulk decoupling capacitor pad-to-IC/connector/inductor distance exceeds --max-cap-dist-mm",
    },
    "SI-005": {
        "category": "keepout_intrusions",
        "severity": "error",
        "basis": "RF antenna / mechanical exclusion zone clearance",
        "description": "Copper trace, arc, via, or pad enters a specified or board-native keepout zone",
    },
    "SI-006": {
        "category": "diff_pair_vias",
        "severity": "error",
        "basis": "High-speed differential pair impedance continuity & stub/mode-conversion avoidance",
        "description": "High-speed differential pair transitions layers via signal via (opt-in via --forbid-diff-vias)",
    },
    "SI-007": {
        "category": "split_plane_crossings",
        "severity": "error",
        "basis": "High-speed traces require a continuous nearest reference plane (0.5 mm gap limit)",
        "description": "Differential or clock trace over a void or plane boundary (warning for DDR data)",
    },
    "SI-008": {
        "category": "missing_return_stitches",
        "severity": "warning",
        "basis": "Stitch changing high-speed reference planes within 2.5 mm of the signal via",
        "description": "High-speed via changes reference planes without a nearby return via",
    },
    "PI-001": {
        "category": "power_copper_necking",
        "severity": "warning",
        "basis": "IPC-2221 / IPC-2152 DC ampacity, current density (A/mm^2), copper pour necking & parallel via capacity",
        "description": "Power trace, copper pour/island neck, or inter-layer via transition below DC current or current-density budget",
    },
}

NON_WAIVABLE_RULES = frozenset({"SI-005"})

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
    "TMDS",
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


_PWR_NON_RAIL_RE = re.compile(
    r"(?<![A-Z0-9])(?:PG|PGOOD|EN|ENABLE|CTRL|CONTROL|DET|SENSE|MON|FAULT|FLAG|STAT|GOOD|OK|FB|CEC|HPD|SCL|SDA)(?![A-Z0-9])",
    re.IGNORECASE,
)
_PWR_DIFF_SENSE_RE = re.compile(r"^V(?:IN|OUT|REF|SENSE)[+-]$", re.IGNORECASE)
_PWR_VOLT_RE = re.compile(r"(?<![A-Z0-9])[+-]?\d+(?:\.\d+)?V\d*[A-Z]?(?![A-Z0-9])", re.IGNORECASE)
_PWR_KW_RE = re.compile(
    r"(?<![A-Z0-9])(?:(?:A|D|P|IO)?V(?:CC|DD|SS|EE)[A-Z0-9]*|VAA[A-Z0-9]*|VCORE|VBUS|VBATT?|BATT|VSYS|VIN|VM|VREG|VPP)(?![A-Z0-9+-])",
    re.IGNORECASE,
)
_HS_NON_SIGNAL_RE = re.compile(
    r"(?<![A-Z0-9])(?:PWR|POWER|BIAS|CTRL|CONTROL|PG|SHDN|LED|STAT)(?![A-Z0-9])",
    re.IGNORECASE,
)
_HS_LEAF_RE = re.compile(
    r"(?<![A-Z0-9])(?:"
    r"S?CLK|MCLK|PCLK|BCLK|XCLK|REFCLK|SYSCLK|CLK(?:IN|OUT|[0-9]*)"
    r"|Q?SPI\d*|MOSI\d*|MISO\d*|SCK\d*"
    r"|USB\d*|D[+-]|DP\d*|DM\d*"
    r"|ETH\d*|RGMII\d*|RMII\d*|MDI\d*"
    r"|TMDS\d*|HDMI\d*|LVDS\d*|MIPI\d*|CAN\d*"
    r"|TXD?\d*|RXD?\d*|RF\d*|ANT\d*"
    r")(?![A-Z0-9])",
    re.IGNORECASE,
)


def is_pwr_name(name: str) -> bool:
    leaf = name.rsplit("/", 1)[-1].strip()
    if not leaf or _PWR_DIFF_SENSE_RE.match(leaf) or _PWR_NON_RAIL_RE.search(leaf):
        return False
    return bool(_PWR_VOLT_RE.search(leaf) or _PWR_KW_RE.search(leaf))


def is_high_speed_name(name: str) -> bool:
    leaf = name.rsplit("/", 1)[-1].strip()
    if not leaf or _HS_NON_SIGNAL_RE.search(leaf):
        return False
    return bool(_HS_LEAF_RE.search(leaf))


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


def _extract_drill_mm(node: list, default: float = 0.0) -> float:
    drill_sub = find_sub(node, "drill")
    if not drill_sub or len(drill_sub) < 2:
        return default
    vals: list[float] = []
    for tok in drill_sub[1:]:
        if isinstance(tok, (list, bool)):
            continue
        try:
            fv = float(tok)
            if math.isfinite(fv) and fv > 0.0:
                vals.append(fv)
        except (TypeError, ValueError):
            continue
    return min(vals) if vals else default


def _extract_zone_poly_pts(poly_sub: list | None) -> list[tuple[float, float]]:
    pts_sub = find_sub(poly_sub, "pts") if poly_sub is not None else None
    pts: list[tuple[float, float]] = []
    if pts_sub is None:
        return pts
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
    return pts


def _extract_copper_zone(item: list, nets: dict[int, str]) -> dict | None:
    net_name_sub = find_sub(item, "net_name")
    znet = str(net_name_sub[1]).strip() if net_name_sub and len(net_name_sub) >= 2 else ""
    if not znet:
        znet = _extract_net_from_sub(item, nets)
    if not znet:
        return None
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
    clr = 0.25
    cp_sub = find_sub(item, "connect_pads")
    if cp_sub is not None:
        clr_sub = find_sub(cp_sub, "clearance")
        if clr_sub and len(clr_sub) >= 2 and not isinstance(clr_sub[1], bool):
            try:
                cv = float(clr_sub[1])
                if math.isfinite(cv) and cv >= 0.0:
                    clr = cv
            except (TypeError, ValueError):
                pass
    prio = 0
    prio_sub = find_sub(item, "priority")
    if prio_sub and len(prio_sub) >= 2 and not isinstance(prio_sub[1], bool):
        try:
            prio = int(prio_sub[1])
        except (TypeError, ValueError):
            prio = 0
    outline_pts = _extract_zone_poly_pts(find_sub(item, "polygon"))
    filled_polys: list[dict] = []
    for fp_node in find_all_sub(item, "filled_polygon"):
        fp_ly_sub = find_sub(fp_node, "layer")
        fp_ly = str(fp_ly_sub[1]) if fp_ly_sub and len(fp_ly_sub) >= 2 else (zlayers[0] if zlayers else "")
        fpts = _extract_zone_poly_pts(fp_node)
        if len(fpts) >= 3:
            filled_polys.append({"layer": fp_ly, "points": fpts})
    if len(outline_pts) < 3 and not filled_polys:
        return None
    return {
        "net": znet,
        "layers": zlayers,
        "clearance_mm": clr,
        "priority": prio,
        "polygon": outline_pts,
        "filled_polygons": filled_polys,
    }


def _collect_footprint(item, nets, footprints):
    fp_name = str(item[1]) if len(item) >= 2 and not isinstance(item[1], list) else ""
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
        pad_type = str(pad[2]).lower() if len(pad) >= 3 else "smd"
        pnet = find_sub(pad, "net")
        net_name = ""
        if pnet and len(pnet) >= 3:
            net_name = str(pnet[2])
        elif pnet and len(pnet) == 2:
            net_name = resolve_net_name(str(pnet[1]), nets)
        if net_name:
            pad_nets.add(net_name)
        pat = parse_xy(find_sub(pad, "at"))
        size_sub = find_sub(pad, "size")
        pw, ph = 0.5, 0.5
        if size_sub and len(size_sub) >= 3:
            try:
                pw = float(size_sub[1])
                ph = float(size_sub[2])
            except (TypeError, ValueError):
                pass
        players_sub = find_sub(pad, "layers")
        pad_layers = [str(x) for x in players_sub[1:]] if players_sub and len(players_sub) >= 2 else []
        p_drill = _extract_drill_mm(pad, default=0.8 if pad_type == "thru_hole" else 0.0)
        if at and pat is not None:
            pads.append(
                {
                    "num": str(pad[1]) if len(pad) >= 2 else "",
                    "at": local_to_board_xy(pat[0], pat[1], at[0], at[1], rot),
                    "net": net_name,
                    "type": pad_type,
                    "size": (pw, ph),
                    "layers": pad_layers,
                    "drill": p_drill,
                }
            )

    if at and ref:
        footprints.append(
            {
                "ref": ref,
                "footprint": fp_name,
                "at": at,
                "rot": rot,
                "layer": layer,
                "value": value,
                "dnp": is_dnp,
                "nets": sorted(pad_nets),
                "pads": pads,
            }
        )


def _collect_zone(item, nets, copper_zones, keepout_zones):
    ko_sub = find_sub(item, "keepout")
    if ko_sub is None:
        cz = _extract_copper_zone(item, nets)
        if cz is not None:
            copper_zones.append(cz)
        return

    def _is_disallowed(rule_name: str) -> bool:
        rule_sub = find_sub(ko_sub, rule_name)
        return not (rule_sub and len(rule_sub) >= 2 and str(rule_sub[1]).lower() == "allowed")

    disallow = {
        "tracks": _is_disallowed("tracks"),
        "vias": _is_disallowed("vias"),
        "pads": _is_disallowed("pads"),
        "footprints": _is_disallowed("footprints"),
        "copperpour": _is_disallowed("copperpour"),
    }
    if not (disallow["tracks"] or disallow["vias"] or disallow["pads"] or disallow["footprints"]):
        return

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

    pts = _extract_zone_poly_pts(find_sub(item, "polygon"))
    if len(pts) < 3:
        return

    name_sub = find_sub(item, "name")
    zname = str(name_sub[1]).strip() if name_sub and len(name_sub) >= 2 and str(name_sub[1]).strip() else f"KEEPOUT_{len(keepout_zones) + 1}"
    keepout_zones.append(
        {
            "name": zname,
            "layers": zlayers,
            "points": pts,
            "disallow": disallow,
        }
    )


def _collect_via(item, vias, nets):
    at = parse_xy(find_sub(item, "at"))
    net_sub = find_sub(item, "net")
    if at and net_sub and len(net_sub) >= 2:
        layers_sub = find_sub(item, "layers")
        via_layers = [str(x) for x in layers_sub[1:]] if layers_sub and len(layers_sub) >= 2 else []
        size_sub = find_sub(item, "size")
        via_size = 0.6
        if size_sub and len(size_sub) >= 2 and not isinstance(size_sub[1], bool):
            try:
                via_size = float(size_sub[1])
            except (TypeError, ValueError):
                via_size = 0.6
        vias.append(
            {
                "at": at,
                "net": _extract_net_from_sub(item, nets),
                "layers": via_layers,
                "size": via_size,
                "drill": _extract_drill_mm(item, default=0.3),
            }
        )


def extract_board_data(root: list) -> dict:
    nets: dict[int, str] = {}
    segments: list[dict] = []
    arcs: list[dict] = []
    vias: list[dict] = []
    footprints: list[dict] = []
    keepout_zones: list[dict] = []
    copper_zones: list[dict] = []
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
            _collect_via(item, vias, nets)
        elif tag == "footprint":
            _collect_footprint(item, nets, footprints)
        elif tag == "zone":
            _collect_zone(item, nets, copper_zones, keepout_zones)

    copper_layer_entries = [
        pair
        for _, pair in sorted(
            enumerate(copper_layer_entries),
            key=lambda idx_pair: _copper_stackup_sort_key(idx_pair[1], idx_pair[0]),
        )
    ]
    copper_layers = [name for _, name in copper_layer_entries]
    if copper_layers:
        for cz in copper_zones:
            if "*.Cu" in cz["layers"]:
                expanded: list[str] = []
                for ly in cz["layers"]:
                    if ly == "*.Cu":
                        for cu in copper_layers:
                            if cu not in expanded:
                                expanded.append(cu)
                    elif ly not in expanded:
                        expanded.append(ly)
                cz["layers"] = expanded

    return {
        "nets": nets,
        "segments": segments,
        "arcs": arcs,
        "vias": vias,
        "footprints": footprints,
        "keepout_zones": keepout_zones,
        "copper_zones": copper_zones,
        "board_thickness_mm": board_thickness_mm,
        "copper_layers": copper_layers,
    }


def _is_hs_90deg_net(
    net_name: str,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> bool:
    if is_gnd_name(net_name) or is_pwr_name(net_name):
        return False
    if _has_relevant_pro_classes(pro_netclasses, pro_patterns, HS_90DEG_NETCLASSES):
        classes = _resolve_net_classes(net_name, pro_netclasses, pro_patterns)
        return any(c.upper() in HS_90DEG_NETCLASSES for c in classes)
    return is_high_speed_name(net_name)


def check_acute_bends(
    segments: list[dict],
    arcs: list[dict] | None = None,
    *,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> list[dict]:
    """Detect < 85 deg acid-trap bends (error on all nets) and <= 92 deg 90-deg turns on HS nets (warning)."""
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

        hs_90_enabled = _is_hs_90deg_net(net_name, pro_netclasses, pro_patterns)
        for pt, vecs in adj.items():
            n_vecs = len(vecs)
            if n_vecs != 2:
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
                    if 1.0 <= angle_deg < 85.0:
                        sev = "error"
                    elif 85.0 <= angle_deg <= 92.0 and hs_90_enabled:
                        sev = "warning"
                    else:
                        continue
                    findings.append(
                        {
                            "net": net_name,
                            "layer": layer,
                            "at_mm": [pt[0] / 100.0, pt[1] / 100.0],
                            "angle_deg": round(angle_deg, 1),
                            "severity": sev,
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


def _has_relevant_pro_classes(
    pro_netclasses: dict[str, set[str]] | None,
    pro_patterns: list[tuple[str, str]] | None,
    target_classes: frozenset[str] | set[str],
) -> bool:
    if pro_netclasses:
        for classes in pro_netclasses.values():
            if any(c.upper() in target_classes for c in classes):
                return True
    if pro_patterns:
        for _, nc in pro_patterns:
            if nc.upper() in target_classes:
                return True
    return False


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
_NON_DIFF_BASE_TOKENS = frozenset({"LED", "BTN", "DIS", "KEY", "SW"})
_NON_DIFF_TOKEN_RE = re.compile(r"^(?:LED|BTN|DIS|KEY|SW)\d*$")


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


def _extract_diff_pairs_collect(
    net_names: Iterable[str],
) -> tuple[dict[str, dict[str, str]], dict[str, bool], dict[str, dict[str, str]]]:
    candidates: dict[str, dict[str, str]] = defaultdict(dict)
    has_sep: dict[str, bool] = {}
    can_candidates: dict[str, dict[str, str]] = defaultdict(dict)
    for name in sorted(net_names):
        if not name:
            continue
        m_dp = re.match(r"^(.*?)(?:(_)(DP|DN|DM)|(/|^)(DP|DM))$", name, re.IGNORECASE)
        if m_dp:
            if m_dp.group(2):
                tok = m_dp.group(3).upper()
                prefix = m_dp.group(1)
                base = f"{prefix}_D" if prefix else "D"
            else:
                tok = m_dp.group(5).upper()
                base = f"{m_dp.group(1)}{m_dp.group(4)}D"
            candidates[base]["P" if tok == "DP" else "N"] = name
            has_sep[base] = True
            continue
        m = re.match(r"^(.*?)(?:(_)(P|N)|([+-])|(P|N))$", name, re.IGNORECASE)
        if m and m.group(1):
            base = m.group(1)
            pol = (m.group(3) or m.group(4) or m.group(5)).upper()
            candidates[base]["P" if pol in ("P", "+") else "N"] = name
            has_sep[base] = has_sep.get(base, False) or bool(m.group(2) or m.group(4))
            continue
        mc = re.match(r"^(.*?)(?:(_)(H|L)|(H|L))$", name, re.IGNORECASE)
        if mc and mc.group(1) and (mc.group(2) or "CAN" in mc.group(1).upper()):
            pol = (mc.group(3) or mc.group(4)).upper()
            can_candidates[mc.group(1)]["P" if pol == "H" else "N"] = name
    return candidates, has_sep, can_candidates


def extract_diff_pairs(
    net_names: Iterable[str],
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> dict[str, dict[str, str]]:
    """Identify differential pairs by P/N, DP/DM, +/-, or CAN_DIFF H/L suffix, optionally filtered by .kicad_pro NetClasses."""
    candidates, has_sep, can_candidates = _extract_diff_pairs_collect(net_names)
    has_pro = _has_relevant_pro_classes(pro_netclasses, pro_patterns, DIFF_PAIR_NETCLASSES)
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
            if _is_non_diff_base(base, has_sep.get(base, False)):
                continue
        pairs[base] = sides
    if has_pro:
        for base, sides in can_candidates.items():
            if "P" not in sides or "N" not in sides or base in pairs:
                continue
            cls_p = {c.upper() for c in _resolve_net_classes(sides["P"], pro_netclasses, pro_patterns)}
            cls_n = {c.upper() for c in _resolve_net_classes(sides["N"], pro_netclasses, pro_patterns)}
            if "CAN_DIFF" in cls_p or "CAN_DIFF" in cls_n:
                pairs[base] = sides
    return pairs


def _resolve_diff_skew_limit_mm(
    base: str,
    sides: dict[str, str],
    pro_netclasses: dict[str, set[str]] | None,
    pro_patterns: list[tuple[str, str]] | None,
) -> float:
    classes = _resolve_net_classes(sides["P"], pro_netclasses, pro_patterns) | _resolve_net_classes(
        sides["N"], pro_netclasses, pro_patterns
    )
    upper_classes = {c.upper() for c in classes}
    for nc_name in ("TMDS_DIFF", "LVDS", "ETH_DIFF", "USB_DIFF", "CAN_DIFF", "DIFF_PAIR"):
        if nc_name in upper_classes:
            return DIFF_SKEW_DEFAULT_BY_NETCLASS[nc_name]
    up_base = base.upper()
    leaf_base = base.rsplit("/", 1)[-1].upper()
    for b in (leaf_base, up_base):
        if b.startswith("TMDS"):
            return DIFF_SKEW_DEFAULT_BY_NETCLASS["TMDS_DIFF"]
        if b.startswith("LVDS"):
            return DIFF_SKEW_DEFAULT_BY_NETCLASS["LVDS"]
        if b.startswith("ETH") or "RGMII" in b or "MDI" in b:
            return DIFF_SKEW_DEFAULT_BY_NETCLASS["ETH_DIFF"]
        if b.startswith("USB"):
            return DIFF_SKEW_DEFAULT_BY_NETCLASS["USB_DIFF"]
        if b.startswith("CAN"):
            return DIFF_SKEW_DEFAULT_BY_NETCLASS["CAN_DIFF"]
    return DIFF_SKEW_DEFAULT_BY_NETCLASS["DIFF_PAIR"]


def _dijkstra_distances(adj: dict[int, list[tuple[int, float]]], start: int) -> dict[int, float]:
    dist: dict[int, float] = {start: 0.0}
    pq: list[tuple[float, int]] = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, float("inf")) + 1e-12:
            continue
        for v, w in adj.get(u, ()):
            nd = d + w
            if nd + 1e-12 < dist.get(v, float("inf")):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def _add_split_trace_edges(net_segs, net_arcs, layer_index, net_vias, _get_node, _add_edge):
    # Collect all anchor points on each layer (endpoints + vias + pads) so T-junctions split segments.
    anchors_by_layer: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for s in net_segs:
        anchors_by_layer[s["layer"]].append(s["start"])
        anchors_by_layer[s["layer"]].append(s["end"])
    for a in net_arcs:
        anchors_by_layer[a["layer"]].append(a["start"])
        anchors_by_layer[a["layer"]].append(a["end"])
    all_layers = set(anchors_by_layer.keys()) | set(layer_index.keys())
    for v in net_vias:
        vlayers = [str(ly) for ly in (v.get("layers") or []) if str(ly).endswith(".Cu")]
        if not vlayers or "*.Cu" in vlayers or ("F.Cu" in vlayers and "B.Cu" in vlayers):
            target_layers = [ly for ly in all_layers if ly.endswith(".Cu")] or ["F.Cu", "B.Cu"]
        else:
            target_layers = vlayers
        for ly in target_layers:
            anchors_by_layer[ly].append(v["at"])

    for s in net_segs:
        ly = s["layer"]
        x1, y1 = s["start"]
        x2, y2 = s["end"]
        dx, dy = x2 - x1, y2 - y1
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-6:
            continue
        split_pts: list[tuple[float, tuple[float, float]]] = [(0.0, (x1, y1)), (1.0, (x2, y2))]
        for pt in anchors_by_layer.get(ly, ()):
            t = ((pt[0] - x1) * dx + (pt[1] - y1) * dy) / (seg_len * seg_len)
            if 1e-4 < t < 1.0 - 1e-4:
                proj_x, proj_y = x1 + t * dx, y1 + t * dy
                if math.hypot(pt[0] - proj_x, pt[1] - proj_y) <= 0.05:
                    split_pts.append((t, pt))
        split_pts.sort(key=lambda item: item[0])
        prev_node = _get_node(ly, split_pts[0][1])
        prev_pt = split_pts[0][1]
        for _, cur_pt in split_pts[1:]:
            cur_node = _get_node(ly, cur_pt)
            if cur_node != prev_node:
                _add_edge(prev_node, cur_node, math.hypot(cur_pt[0] - prev_pt[0], cur_pt[1] - prev_pt[1]))
                prev_node = cur_node
                prev_pt = cur_pt


def _compute_diff_net_length_mm(
    net_name: str,
    net_segs: list[dict],
    net_arcs: list[dict],
    net_vias: list[dict],
    footprints: list[dict] | None,
    board_thickness_mm: float,
    layer_index: dict[str, int],
) -> tuple[float, float, bool]:
    """Return `(main_or_raw_len, raw_total_len, used_main_path)` for a differential net."""
    raw_total = (
        sum(math.hypot(s["end"][0] - s["start"][0], s["end"][1] - s["start"][1]) for s in net_segs)
        + sum(arc_length(a["start"], a["mid"], a["end"]) for a in net_arcs)
        + sum(_via_z_length(v, board_thickness_mm, layer_index) for v in net_vias)
    )
    if not footprints or (not net_segs and not net_arcs):
        return raw_total, raw_total, False

    net_pads: list[tuple[str, dict]] = []
    for fp in footprints:
        if fp.get("dnp"):
            continue
        ref = str(fp.get("ref") or "")
        for p in fp.get("pads") or ():
            if p.get("net") == net_name:
                net_pads.append((ref, p))
    if len(net_pads) < 2:
        return raw_total, raw_total, False

    # Build node graph keyed by (layer, qx, qy) at 0.01 mm resolution.
    node_ids: dict[tuple[str, int, int], int] = {}
    node_coords: list[tuple[str, float, float]] = []
    adj: dict[int, list[tuple[int, float]]] = defaultdict(list)

    def _get_node(layer: str, pt: tuple[float, float]) -> int:
        key = (layer, round(pt[0] * 100.0), round(pt[1] * 100.0))
        idx = node_ids.get(key)
        if idx is None:
            idx = len(node_coords)
            node_ids[key] = idx
            node_coords.append((layer, float(pt[0]), float(pt[1])))
        return idx

    def _add_edge(u: int, v: int, w: float) -> None:
        if u == v:
            return
        adj[u].append((v, w))
        adj[v].append((u, w))

    _add_split_trace_edges(net_segs, net_arcs, layer_index, net_vias, _get_node, _add_edge)

    for a in net_arcs:
        u = _get_node(a["layer"], a["start"])
        v = _get_node(a["layer"], a["end"])
        _add_edge(u, v, arc_length(a["start"], a["mid"], a["end"]))

    for v in net_vias:
        vx, vy = v["at"]
        z_len = _via_z_length(v, board_thickness_mm, layer_index)
        same_xy_nodes = [
            idx
            for idx, (ly, nx, ny) in enumerate(node_coords)
            if math.hypot(nx - vx, ny - vy) <= 0.05
        ]
        for i in range(len(same_xy_nodes)):
            for j in range(i + 1, len(same_xy_nodes)):
                _add_edge(same_xy_nodes[i], same_xy_nodes[j], z_len)

    if not node_coords:
        return raw_total, raw_total, False

    pad_entries: list[tuple[str, int]] = []
    for ref, pad in net_pads:
        px, py = pad["at"]
        players = [str(ly) for ly in (pad.get("layers") or [])]
        is_pth = pad.get("type") == "thru_hole" or "*.Cu" in players or not players
        best_idx: int | None = None
        best_dist = 0.25
        pth_nodes: list[int] = []
        for idx, (ly, nx, ny) in enumerate(node_coords):
            if not is_pth and ly not in players:
                continue
            d = math.hypot(nx - px, ny - py)
            if d <= 0.25 and is_pth:
                pth_nodes.append(idx)
            if d <= best_dist:
                best_dist = d
                best_idx = idx
        if is_pth and len(pth_nodes) >= 2:
            for i in range(len(pth_nodes)):
                for j in range(i + 1, len(pth_nodes)):
                    _add_edge(pth_nodes[i], pth_nodes[j], 0.0)
        if best_idx is not None:
            pad_entries.append((ref, best_idx))

    if len(pad_entries) < 2:
        return raw_total, raw_total, False

    # Prefer primary active IC/connector endpoints over passive 2-pin termination resistors (R*).
    primary_entries = [pe for pe in pad_entries if not re.match(r"^R\d+", pe[0], re.IGNORECASE)]
    target_entries = primary_entries if len(primary_entries) >= 2 else pad_entries

    best_path_len = -1.0
    for i, (_, start_node) in enumerate(target_entries):
        dists = _dijkstra_distances(adj, start_node)
        for j in range(i + 1, len(target_entries)):
            end_node = target_entries[j][1]
            if end_node in dists and dists[end_node] > best_path_len:
                best_path_len = dists[end_node]

    if best_path_len >= 0.0:
        return best_path_len, raw_total, True
    return raw_total, raw_total, False


_ZERO_OHM_RE = re.compile(
    r"(?:^0+(?:\.0+)?$)|(?:(?<![A-Z0-9.])0+(?:\.0+)?\s*(?:R0*|OHM|Ω)(?![A-Z0-9.]))",
    re.IGNORECASE,
)
_AC_PWR_EXACT_RE = re.compile(r"^(?:GND|VSS|AGND|DGND|PGND|VDD|VCC|VBUS|VIN|VSYS|VBATT?|\+?BATT|\+?\d+V\d+|\d+\.\d+V)$", re.IGNORECASE)
_PASSIVE_REF_RE = re.compile(r"^([CR])(?:\d+|_|$)", re.IGNORECASE)


def _is_zero_ohm_resistor_value(value: str | None) -> bool:
    """Return True for 0-ohm jumper resistor values (including vendor-prefixed/packaged forms)."""
    text = str(value or "").strip()
    if not text:
        return False
    return bool(_ZERO_OHM_RE.search(text))


def _is_power_or_gnd_net(
    net_name: str,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> bool:
    if not net_name:
        return True
    if is_gnd_name(net_name) or _AC_PWR_EXACT_RE.match(net_name.strip()):
        return True
    if pro_netclasses or pro_patterns:
        classes = {c.upper() for c in _resolve_net_classes(net_name, pro_netclasses, pro_patterns)}
        if "POWER" in classes:
            return True
    upper = net_name.upper()
    return any(tok in upper for tok in ("+3V3", "+1V8", "+1V2", "+1V0", "+5V", "+12V", "+24V"))


_DIFF_SUFFIX_RE = re.compile(
    r"^(.*?)(?:(_)(DP|DN|DM|P|N|H|L)|(/|^)(DP|DN|DM)|([+-])|(P|N))$",
    re.IGNORECASE,
)
_DIFF_MID_PN_RE = re.compile(r"_(?:P|N)_", re.IGNORECASE)


def _build_pair_mate_map(pairs: dict[str, dict[str, str]]) -> dict[str, str]:
    mates: dict[str, str] = {}
    for sides in pairs.values():
        p_net, n_net = sides["P"], sides["N"]
        mates[p_net] = n_net
        mates[n_net] = p_net
    return mates


def _diff_base_and_pol(name: str) -> tuple[str, str] | None:
    m = _DIFF_SUFFIX_RE.match(name)
    if not m:
        return None
    if m.group(2):
        tok = m.group(3).upper()
        base = m.group(1) or ("D" if tok in ("DP", "DN", "DM") else "")
        pol = "P" if tok in ("DP", "P", "H") else "N"
    elif m.group(5):
        base = f"{m.group(1)}{m.group(4)}D"
        pol = "P" if m.group(5).upper() == "DP" else "N"
    else:
        tok = (m.group(6) or m.group(7)).upper()
        base = m.group(1)
        pol = "P" if tok in ("+", "P") else "N"
    if not base:
        return None
    return base.upper(), pol


def _are_diff_pair_mates(n1: str, n2: str, pair_mates: dict[str, str] | None = None) -> bool:
    if not n1 or not n2 or n1 == n2:
        return False
    if pair_mates and pair_mates.get(n1) == n2:
        return True
    p1 = _diff_base_and_pol(n1)
    p2 = _diff_base_and_pol(n2)
    if p1 and p2 and p1[0] == p2[0] and p1[1] != p2[1]:
        return True
    if n1[-1:].upper() in ("P", "N") and n2[-1:].upper() in ("P", "N") and n1[-1:].upper() != n2[-1:].upper():
        if n1[:-1].upper() == n2[:-1].upper() and len(n1) >= 2:
            return True
    u1, u2 = n1.upper(), n2.upper()
    if u1 != u2 and _DIFF_MID_PN_RE.search(u1) and _DIFF_MID_PN_RE.search(u2):
        return _DIFF_MID_PN_RE.sub("_#_", u1) == _DIFF_MID_PN_RE.sub("_#_", u2)
    return False


_CMC_REF_RE = re.compile(r"^(?:L|T|FL|CMC)(?:\d+|_|$)", re.IGNORECASE)
_CMC_TOKEN_RE = re.compile(
    r"(?:DLW|ACM|ACT|CMC|COMMON[_-]?MODE|CHOKE|WCM|SRF|B8279|74423|EMI)",
    re.IGNORECASE,
)


def _extract_cmc_edges(
    fp: dict,
    elec_pads: list[dict],
    pair_mates: dict[str, str] | None,
    pro_netclasses: dict[str, set[str]] | None,
    pro_patterns: list[tuple[str, str]] | None,
) -> list[tuple[str, str, str, str, str]]:
    """Identify 4-pin common-mode chokes and return two winding-bridge edges."""
    ref = str(fp.get("ref") or "").strip()
    if not _CMC_REF_RE.match(ref):
        return []
    val = str(fp.get("value") or "").strip()
    fp_name = str(fp.get("footprint") or "").strip()
    sig_pads = [
        p for p in elec_pads
        if str(p.get("net") or "").strip()
        and not _is_power_or_gnd_net(str(p.get("net") or "").strip(), pro_netclasses, pro_patterns)
    ]
    if len(sig_pads) != 4:
        return []
    nets = [str(p["net"]).strip() for p in sig_pads]
    if len(set(nets)) != 4:
        return []

    mate_pairs: list[tuple[dict, dict]] = []
    used: set[int] = set()
    for i in range(4):
        if i in used:
            continue
        for j in range(i + 1, 4):
            if j not in used and _are_diff_pair_mates(nets[i], nets[j], pair_mates):
                mate_pairs.append((sig_pads[i], sig_pads[j]))
                used.update((i, j))
                break

    is_cmc_hint = bool(_CMC_TOKEN_RE.search(val) or _CMC_TOKEN_RE.search(fp_name))
    if not is_cmc_hint and len(mate_pairs) < 2:
        return []

    # Pair windings using matched P/N polarity when both sides are known diff pairs.
    if len(mate_pairs) == 2:
        (a0, a1), (b0, b1) = mate_pairs
        pa0, pa1 = _diff_base_and_pol(a0["net"]), _diff_base_and_pol(a1["net"])
        pb0, pb1 = _diff_base_and_pol(b0["net"]), _diff_base_and_pol(b1["net"])
        if pa0 and pa1 and pb0 and pb1 and pa0[1] != pa1[1] and pb0[1] != pb1[1]:
            ap, an = (a0, a1) if pa0[1] == "P" else (a1, a0)
            bp, bn = (b0, b1) if pb0[1] == "P" else (b1, b0)
            return [
                (ap["net"], bp["net"], ref, val, "cmc"),
                (an["net"], bn["net"], ref, val, "cmc"),
            ]
        side_a, side_b = (a0, a1), (b0, b1)
    else:
        # Split the 4-pad rectangle along its longer axis into two sides (input vs output).
        xs = [float(p["at"][0]) for p in sig_pads]
        ys = [float(p["at"][1]) for p in sig_pads]
        axis = 0 if (max(xs) - min(xs)) >= (max(ys) - min(ys)) else 1
        ordered = sorted(sig_pads, key=lambda p: (float(p["at"][axis]), float(p["at"][1 - axis])))
        side_a = (ordered[0], ordered[1])
        side_b = (ordered[2], ordered[3])

    other = 1 if abs(float(side_a[0]["at"][0]) - float(side_b[0]["at"][0])) >= abs(float(side_a[0]["at"][1]) - float(side_b[0]["at"][1])) else 0
    sa_ord = sorted(side_a, key=lambda p: float(p["at"][other]))
    sb_ord = sorted(side_b, key=lambda p: float(p["at"][other]))
    return [
        (sa_ord[0]["net"], sb_ord[0]["net"], ref, val, "cmc"),
        (sa_ord[1]["net"], sb_ord[1]["net"], ref, val, "cmc"),
    ]


def _resolve_chain_skew_limit_mm(
    base: str,
    p_chain: list[str],
    n_chain: list[str],
    pro_netclasses: dict[str, set[str]] | None,
    pro_patterns: list[tuple[str, str]] | None,
) -> float:
    """Resolve strictest named interface or NetClass skew limit across bridged chains."""
    chain_nets = list(p_chain) + list(n_chain)
    named_limits: list[float] = []
    generic_hit = False
    for net in chain_nets:
        for cls in _resolve_net_classes(net, pro_netclasses, pro_patterns):
            cu = cls.upper()
            if cu in ("TMDS_DIFF", "LVDS", "USB_DIFF", "CAN_DIFF", "ETH_DIFF"):
                named_limits.append(DIFF_SKEW_DEFAULT_BY_NETCLASS[cu])
            elif cu == "DIFF_PAIR":
                generic_hit = True
    candidates = [base, *chain_nets]
    for raw in candidates:
        up = str(raw).upper()
        leaf = up.rsplit("/", 1)[-1]
        for tok in (leaf, up):
            if "TMDS" in tok:
                named_limits.append(DIFF_SKEW_DEFAULT_BY_NETCLASS["TMDS_DIFF"])
            elif "LVDS" in tok:
                named_limits.append(DIFF_SKEW_DEFAULT_BY_NETCLASS["LVDS"])
            elif "USB" in tok:
                named_limits.append(DIFF_SKEW_DEFAULT_BY_NETCLASS["USB_DIFF"])
            elif "CAN" in tok:
                named_limits.append(DIFF_SKEW_DEFAULT_BY_NETCLASS["CAN_DIFF"])
            elif "ETH" in tok or "RGMII" in tok or "MDI" in tok:
                named_limits.append(DIFF_SKEW_DEFAULT_BY_NETCLASS["ETH_DIFF"])
    if named_limits:
        return min(named_limits)
    if generic_hit:
        return DIFF_SKEW_DEFAULT_BY_NETCLASS["DIFF_PAIR"]
    return _resolve_diff_skew_limit_mm(base, {"P": p_chain[0], "N": n_chain[0]}, pro_netclasses, pro_patterns)


def _build_series_passive_graph(
    footprints: list[dict] | None,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
    *,
    pair_mates: dict[str, str] | None = None,
) -> tuple[dict[str, list[tuple[str, str, str, str]]], dict[str, int]]:
    """Build adjacency map of 2-pin C*, 0-ohm R*, and 4-pin CMC series couplers."""
    passive_adj: dict[str, list[tuple[str, str, str, str]]] = defaultdict(list)
    active_pad_counts: dict[str, int] = defaultdict(int)
    for fp in footprints or ():
        if fp.get("dnp"):
            continue
        ref = str(fp.get("ref") or "").strip()
        val = str(fp.get("value") or "").strip()
        elec_pads = [p for p in (fp.get("pads") or ()) if str(p.get("type") or "").lower() != "np_thru_hole"]
        m_pas = _PASSIVE_REF_RE.match(ref)
        is_series_cand = False
        kind = ""
        if m_pas and len(elec_pads) == 2:
            prefix = m_pas.group(1).upper()
            if prefix == "C":
                is_series_cand = True
                kind = "capacitor"
            elif prefix == "R" and _is_zero_ohm_resistor_value(val):
                is_series_cand = True
                kind = "zero_ohm_resistor"

        if is_series_cand:
            n1 = str(elec_pads[0].get("net") or "").strip()
            n2 = str(elec_pads[1].get("net") or "").strip()
            if n1 and n2 and n1 != n2:
                if _are_diff_pair_mates(n1, n2, pair_mates):
                    continue
                if not _is_power_or_gnd_net(n1, pro_netclasses, pro_patterns) and not _is_power_or_gnd_net(
                    n2, pro_netclasses, pro_patterns
                ):
                    passive_adj[n1].append((n2, ref, val, kind))
                    passive_adj[n2].append((n1, ref, val, kind))
            continue

        cmc_edges = _extract_cmc_edges(fp, elec_pads, pair_mates, pro_netclasses, pro_patterns)
        if cmc_edges:
            for n1, n2, cref, cval, ckind in cmc_edges:
                if not _are_diff_pair_mates(n1, n2, pair_mates):
                    passive_adj[n1].append((n2, cref, cval, ckind))
                    passive_adj[n2].append((n1, cref, cval, ckind))
            continue

        if not m_pas:
            for p in elec_pads:
                pn = str(p.get("net") or "").strip()
                if pn:
                    active_pad_counts[pn] += 1
    return dict(passive_adj), dict(active_pad_counts)


def _trace_series_chain(
    start_net: str,
    partner_net: str,
    passive_adj: dict[str, list[tuple[str, str, str, str]]],
    active_pad_counts: dict[str, int],
    *,
    forbidden_nets: set[str],
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
    pair_mates: dict[str, str] | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Trace valid series-coupled continuation nets from `start_net`, excluding shunts and fanouts."""
    chain: list[str] = [start_net]
    elements: list[dict[str, str]] = []
    visited: set[str] = {start_net}
    cur = start_net
    while True:
        cands: list[tuple[str, str, str, str]] = []
        for nxt, ref, val, kind in passive_adj.get(cur, ()):
            if nxt in visited or nxt == partner_net or nxt in forbidden_nets:
                continue
            if _are_diff_pair_mates(cur, nxt, pair_mates) or any(
                _are_diff_pair_mates(v, nxt, pair_mates) for v in visited
            ):
                continue
            if _is_power_or_gnd_net(nxt, pro_netclasses, pro_patterns):
                continue
            if active_pad_counts.get(nxt, 0) > 1:
                continue
            cands.append((nxt, ref, val, kind))
        if len(cands) != 1:
            break
        nxt, ref, val, kind = cands[0]
        visited.add(nxt)
        chain.append(nxt)
        elements.append({"ref": ref, "value": val, "kind": kind, "from_net": cur, "to_net": nxt})
        cur = nxt
    return chain, elements


def _measure_chain_length_and_vias(
    net_chain: list[str],
    segs_by_net: dict[str, list[dict]],
    arcs_by_net: dict[str, list[dict]],
    vias_by_net: dict[str, list[dict]],
    footprints: list[dict] | None,
    board_thickness_mm: float,
    layer_index: dict[str, int],
) -> tuple[float, float, bool, int, dict[str, float], dict[str, float]]:
    total_main = 0.0
    total_raw = 0.0
    all_ok_main = True
    total_vias = 0
    seg_main: dict[str, float] = {}
    seg_raw: dict[str, float] = {}
    for net in net_chain:
        main_l, raw_l, ok_m = _compute_diff_net_length_mm(
            net,
            segs_by_net.get(net, []),
            arcs_by_net.get(net, []),
            vias_by_net.get(net, []),
            footprints,
            board_thickness_mm,
            layer_index,
        )
        total_main += main_l
        total_raw += raw_l
        if not ok_m:
            all_ok_main = False
        total_vias += len(vias_by_net.get(net, ()))
        seg_main[net] = round(main_l, 3)
        seg_raw[net] = round(raw_l, 3)
    return total_main, total_raw, all_ok_main, total_vias, seg_main, seg_raw


_VALID_SKEW_METRICS = ("main", "kicad_total", "both")


def _build_diff_skew_metric(
    base: str,
    p_chain: list[str],
    n_chain: list[str],
    series_elems: list[dict[str, str]],
    p_meas: tuple[float, float, bool, int, dict[str, float], dict[str, float]],
    n_meas: tuple[float, float, bool, int, dict[str, float], dict[str, float]],
    limit: float,
    skew_metric: str,
) -> tuple[dict, dict | None]:
    """Compute dual SI-002 skew metrics (`main` path vs `kicad_total` raw sum) and return `(metric, warning)`."""
    main_p, raw_p, ok_p, vias_p, segs_p_m, segs_p_r = p_meas
    main_n, raw_n, ok_n, vias_n, segs_n_m, segs_n_r = n_meas
    if ok_p and ok_n:
        eff_main_p, eff_main_n = main_p, main_n
        segs_main = {**segs_p_m, **segs_n_m}
    else:
        eff_main_p, eff_main_n = raw_p, raw_n
        segs_main = {**segs_p_r, **segs_n_r}
    segs_raw = {**segs_p_r, **segs_n_r}
    skew_main = abs(eff_main_p - eff_main_n)
    skew_kicad_total = abs(raw_p - raw_n)

    if skew_metric == "main":
        len_p, len_n, skew, segs_out = eff_main_p, eff_main_n, skew_main, segs_main
        skew_ok = skew_main <= limit
    elif skew_metric == "kicad_total":
        len_p, len_n, skew, segs_out = raw_p, raw_n, skew_kicad_total, segs_raw
        skew_ok = skew_kicad_total <= limit
    else:
        if skew_kicad_total > skew_main:
            len_p, len_n, skew, segs_out = raw_p, raw_n, skew_kicad_total, segs_raw
        else:
            len_p, len_n, skew, segs_out = eff_main_p, eff_main_n, skew_main, segs_main
        skew_ok = (skew_main <= limit) and (skew_kicad_total <= limit)

    via_ok = (not series_elems) or (vias_p == vias_n)
    dual_fields = {
        "skew_metric": skew_metric,
        "skew_main_mm": round(skew_main, 2),
        "skew_total_kicad_mm": round(skew_kicad_total, 2),
        "len_p_main_mm": round(eff_main_p, 2),
        "len_n_main_mm": round(eff_main_n, 2),
        "len_p_total_kicad_mm": round(raw_p, 2),
        "len_n_total_kicad_mm": round(raw_n, 2),
    }
    metric = {
        "pair": base,
        "p_nets": p_chain,
        "n_nets": n_chain,
        "len_p_mm": round(len_p, 2),
        "len_n_mm": round(len_n, 2),
        "skew_mm": round(skew, 2),
        "limit_mm": limit,
        "vias_p": vias_p,
        "vias_n": vias_n,
        "via_diff": abs(vias_p - vias_n),
        "segments_by_net": segs_out,
        "series_elements": series_elems,
        "within_limit": skew_ok and via_ok,
        **dual_fields,
    }
    warning = None
    if not metric["within_limit"]:
        warning = {
            "pair": base,
            "len_p_mm": round(len_p, 2),
            "len_n_mm": round(len_n, 2),
            "skew_mm": round(skew, 2),
            "limit_mm": limit,
            "vias_p": vias_p,
            "vias_n": vias_n,
            "via_diff": abs(vias_p - vias_n),
            "segments_by_net": segs_out,
            "series_elements": series_elems,
            **dual_fields,
        }
    return metric, warning


def analyze_diff_pair_skews(
    segments: list[dict],
    max_skew_mm: float | None = None,
    arcs: list[dict] | None = None,
    vias: list[dict] | None = None,
    board_thickness_mm: float = DEFAULT_BOARD_THICKNESS_MM,
    copper_layers: list[str] | None = None,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
    footprints: list[dict] | None = None,
    skew_metric: str = "both",
) -> tuple[list[dict], list[dict]]:
    """Evaluate all diff pairs (merging series AC-coupled segments) returning `(all_skews, warnings)`."""
    if skew_metric not in _VALID_SKEW_METRICS:
        raise ValueError(f"skew_metric must be one of {_VALID_SKEW_METRICS}, got {skew_metric!r}")
    segs_by_net: dict[str, list[dict]] = defaultdict(list)
    for s in segments:
        if s.get("net"):
            segs_by_net[s["net"]].append(s)
    arcs_by_net: dict[str, list[dict]] = defaultdict(list)
    for a in arcs or ():
        if a.get("net"):
            arcs_by_net[a["net"]].append(a)
    vias_by_net: dict[str, list[dict]] = defaultdict(list)
    for v in vias or ():
        if v.get("net"):
            vias_by_net[v["net"]].append(v)

    all_nets = set(segs_by_net.keys()) | set(arcs_by_net.keys()) | set(vias_by_net.keys())
    pairs = extract_diff_pairs(all_nets, pro_netclasses=pro_netclasses, pro_patterns=pro_patterns)
    pair_mates = _build_pair_mate_map(pairs)
    passive_adj, active_counts = _build_series_passive_graph(
        footprints, pro_netclasses, pro_patterns, pair_mates=pair_mates
    )
    layer_index = {name: idx for idx, name in enumerate(copper_layers or ())}

    # Trace candidate chains first so absorbed continuation pairs are reported once.
    traced: dict[str, tuple[list[str], list[str], list[dict[str, str]]]] = {}
    for base, sides in sorted(pairs.items()):
        p_net, n_net = sides["P"], sides["N"]
        p_chain, p_elems = _trace_series_chain(
            p_net, n_net, passive_adj, active_counts, forbidden_nets=set(),
            pro_netclasses=pro_netclasses, pro_patterns=pro_patterns, pair_mates=pair_mates,
        )
        n_chain, n_elems = _trace_series_chain(
            n_net, p_net, passive_adj, active_counts, forbidden_nets=set(p_chain),
            pro_netclasses=pro_netclasses, pro_patterns=pro_patterns, pair_mates=pair_mates,
        )
        traced[base] = (p_chain, n_chain, p_elems + n_elems)

    absorbed_bases: set[str] = set()
    for base_a, (pa, na, _) in traced.items():
        if base_a in absorbed_bases:
            continue
        set_a = set(pa) | set(na)
        for base_b, sides_b in pairs.items():
            if base_b == base_a or base_b in absorbed_bases:
                continue
            if sides_b["P"] in set_a and sides_b["N"] in set_a:
                pb, nb, _ = traced[base_b]
                if len(pb) + len(nb) < len(pa) + len(na):
                    absorbed_bases.add(base_b)
                elif len(pb) + len(nb) == len(pa) + len(na) and base_b > base_a:
                    absorbed_bases.add(base_b)

    all_metrics: list[dict] = []
    warnings: list[dict] = []
    for base in sorted(pairs):
        if base in absorbed_bases:
            continue
        p_chain, n_chain, series_elems = traced[base]
        p_meas = _measure_chain_length_and_vias(
            p_chain, segs_by_net, arcs_by_net, vias_by_net, footprints, board_thickness_mm, layer_index
        )
        n_meas = _measure_chain_length_and_vias(
            n_chain, segs_by_net, arcs_by_net, vias_by_net, footprints, board_thickness_mm, layer_index
        )
        limit = float(max_skew_mm) if max_skew_mm is not None else _resolve_chain_skew_limit_mm(
            base, p_chain, n_chain, pro_netclasses, pro_patterns
        )
        metric, warn = _build_diff_skew_metric(
            base, p_chain, n_chain, series_elems, p_meas, n_meas, limit, skew_metric
        )
        all_metrics.append(metric)
        if warn is not None:
            warnings.append(warn)
    return all_metrics, warnings


def check_diff_skew(
    segments: list[dict],
    max_skew_mm: float | None = None,
    arcs: list[dict] | None = None,
    vias: list[dict] | None = None,
    board_thickness_mm: float = DEFAULT_BOARD_THICKNESS_MM,
    copper_layers: list[str] | None = None,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
    footprints: list[dict] | None = None,
    skew_metric: str = "both",
) -> list[dict]:
    _, warnings = analyze_diff_pair_skews(
        segments,
        max_skew_mm,
        arcs=arcs,
        vias=vias,
        board_thickness_mm=board_thickness_mm,
        copper_layers=copper_layers,
        pro_netclasses=pro_netclasses,
        pro_patterns=pro_patterns,
        footprints=footprints,
        skew_metric=skew_metric,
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


def check_return_vias(
    vias: list[dict],
    radius_mm: float,
    *,
    footprints: list[dict] | None = None,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> list[dict]:
    gnd_refs: list[tuple[float, float]] = [v["at"] for v in vias if is_gnd_name(v["net"])]
    for fp in footprints or ():
        if fp.get("dnp"):
            continue
        for p in fp.get("pads") or ():
            if p.get("type") == "thru_hole" and is_gnd_name(str(p.get("net") or "")):
                gnd_refs.append(p["at"])

    has_pro = _has_relevant_pro_classes(pro_netclasses, pro_patterns, HS_RETURN_VIA_NETCLASSES)
    warnings: list[dict] = []
    for v in vias:
        name = v["net"]
        if not name or is_gnd_name(name) or is_pwr_name(name):
            continue
        if has_pro:
            classes = _resolve_net_classes(name, pro_netclasses, pro_patterns)
            if not any(c.upper() in HS_RETURN_VIA_NETCLASSES for c in classes):
                continue
        elif not is_high_speed_name(name):
            continue
        vx, vy = v["at"]
        min_d = min((math.hypot(vx - gx, vy - gy) for gx, gy in gnd_refs), default=float("inf"))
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
        if re.match(r"^(?:U|IC|MOD)\d+", fp["ref"], re.IGNORECASE) and not fp.get("dnp", False)
    ]
    conn_inductors = [
        fp
        for fp in footprints
        if re.match(r"^(?:J|L|Q|FB)(?:\d+|_[A-Za-z0-9_]+|$)", fp["ref"], re.IGNORECASE)
        and not fp.get("dnp", False)
    ]
    if not ics and not conn_inductors:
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

        matching_targets = [
            tgt for tgt in (ics + conn_inductors) if any(n in cap_pwr_nets for n in tgt.get("nets", []))
        ]
        candidate_targets = matching_targets if matching_targets else ics
        if not candidate_targets:
            continue

        cap_pads = fp.get("pads") or []
        cap_pwr_pts = [p["at"] for p in cap_pads if p.get("net") in cap_pwr_nets]
        cap_all_pts = [p["at"] for p in cap_pads] if cap_pads else [fp["at"]]

        best_target = None
        best_pad_dist = float("inf")
        best_center_dist = float("inf")
        for tgt in candidate_targets:
            tgt_pads = tgt.get("pads") or []
            tgt_pwr_pts = [p["at"] for p in tgt_pads if p.get("net") in cap_pwr_nets]
            if cap_pwr_pts and tgt_pwr_pts:
                pts_c, pts_i = cap_pwr_pts, tgt_pwr_pts
            else:
                pts_c = cap_all_pts
                pts_i = [p["at"] for p in tgt_pads] if tgt_pads else [tgt["at"]]

            pad_dist = min(math.hypot(cx - ix, cy - iy) for cx, cy in pts_c for ix, iy in pts_i)
            center_dist = math.hypot(fp["at"][0] - tgt["at"][0], fp["at"][1] - tgt["at"][1])
            if (pad_dist, center_dist) < (best_pad_dist, best_center_dist):
                best_pad_dist = pad_dist
                best_center_dist = center_dist
                best_target = tgt

        if best_target is not None and best_pad_dist > max_dist_mm:
            warnings.append(
                {
                    "cap": fp["ref"],
                    "nearest_ic": best_target["ref"],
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


def _layers_match_zone(item_layers: list[str], zlayers: list[str]) -> bool:
    if not zlayers or not item_layers:
        return True
    if "*.Cu" in zlayers and any(ly == "*.Cu" or ly.endswith(".Cu") for ly in item_layers):
        return True
    if "*.Cu" in item_layers and any(ly.endswith(".Cu") for ly in zlayers):
        return True
    return any(ly in zlayers for ly in item_layers)


def _pad_hits_box(pad: dict, x_lo: float, y_lo: float, x_hi: float, y_hi: float) -> bool:
    px, py = pad["at"]
    pw, ph = pad.get("size") or (0.0, 0.0)
    hw, hh = 0.5 * float(pw), 0.5 * float(ph)
    return (px + hw >= x_lo - 1e-6) and (px - hw <= x_hi + 1e-6) and (py + hh >= y_lo - 1e-6) and (py - hh <= y_hi + 1e-6)


def _pad_hits_polygon(pad: dict, poly: list[tuple[float, float]], bbox: tuple[float, float, float, float]) -> bool:
    px, py = pad["at"]
    pw, ph = pad.get("size") or (0.0, 0.0)
    hw, hh = 0.5 * float(pw), 0.5 * float(ph)
    if px + hw < bbox[0] - 1e-6 or px - hw > bbox[2] + 1e-6 or py + hh < bbox[1] - 1e-6 or py - hh > bbox[3] + 1e-6:
        return False
    if _point_in_polygon((px, py), poly):
        return True
    if hw > 0.0 or hh > 0.0:
        corners = [
            (px - hw, py - hh),
            (px + hw, py - hh),
            (px + hw, py + hh),
            (px - hw, py + hh),
        ]
        for i in range(4):
            if _segment_intersects_polygon(corners[i], corners[(i + 1) % 4], poly, bbox=bbox):
                return True
    return False


def _check_rectangular_keepouts(boxes, segments, violations, arcs, vias, footprints):
    for bx1, by1, bx2, by2 in boxes:
        x_lo, x_hi = min(bx1, bx2), max(bx1, bx2)
        y_lo, y_hi = min(by1, by2), max(by1, by2)
        for s in segments:
            if _segment_intersects_box_liang_barsky(s["start"], s["end"], x_lo, y_lo, x_hi, y_hi):
                violations.append(
                    {
                        "kind": "segment",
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
                            "kind": "arc",
                            "net": a["net"],
                            "layer": a["layer"],
                            "box": [x_lo, y_lo, x_hi, y_hi],
                        }
                    )
                    break
        for v in vias or ():
            vx, vy = v["at"]
            vr = 0.5 * float(v.get("size") or 0.6)
            if (x_lo - vr - 1e-6) <= vx <= (x_hi + vr + 1e-6) and (y_lo - vr - 1e-6) <= vy <= (y_hi + vr + 1e-6):
                violations.append(
                    {
                        "kind": "via",
                        "net": v.get("net", ""),
                        "layer": ",".join(v.get("layers") or ("F.Cu", "B.Cu")),
                        "at_mm": [round(vx, 2), round(vy, 2)],
                        "box": [x_lo, y_lo, x_hi, y_hi],
                    }
                )
        for fp in footprints or ():
            if fp.get("dnp"):
                continue
            ref = str(fp.get("ref") or "")
            for p in fp.get("pads") or ():
                if _pad_hits_box(p, x_lo, y_lo, x_hi, y_hi):
                    violations.append(
                        {
                            "kind": "pad",
                            "ref": ref,
                            "net": p.get("net", ""),
                            "layer": ",".join(p.get("layers") or ([fp.get("layer", "")] if fp.get("layer") else [])),
                            "at_mm": [round(p["at"][0], 2), round(p["at"][1], 2)],
                            "box": [x_lo, y_lo, x_hi, y_hi],
                        }
                    )


def check_keepout(
    segments: list[dict],
    boxes: list[tuple[float, float, float, float]],
    arcs: list[dict] | None = None,
    keepout_zones: list[dict] | None = None,
    vias: list[dict] | None = None,
    footprints: list[dict] | None = None,
) -> list[dict]:
    violations: list[dict] = []
    _check_rectangular_keepouts(boxes, segments, violations, arcs, vias, footprints)

    for zone in keepout_zones or ():
        poly = zone.get("points") or []
        if len(poly) < 3:
            continue
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        zbbox = (min(xs), min(ys), max(xs), max(ys))
        zlayers = zone.get("layers") or []
        zname = zone.get("name", "KEEPOUT")
        disallow = zone.get("disallow") or {"tracks": True, "vias": True, "pads": True, "footprints": True}

        if disallow.get("tracks", True):
            for s in segments:
                if not _layer_matches_zone(s["layer"], zlayers):
                    continue
                if _segment_intersects_polygon(s["start"], s["end"], poly, bbox=zbbox):
                    violations.append(
                        {
                            "kind": "segment",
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
                                "kind": "arc",
                                "net": a["net"],
                                "layer": a["layer"],
                                "zone_name": zname,
                                "source": "pcb_keepout_zone",
                            }
                        )
                        break

        if disallow.get("vias", True):
            for v in vias or ():
                vlayers = [str(ly) for ly in (v.get("layers") or ("F.Cu", "B.Cu"))]
                if not _layers_match_zone(vlayers, zlayers):
                    continue
                vx, vy = v["at"]
                if _point_in_polygon((vx, vy), poly):
                    violations.append(
                        {
                            "kind": "via",
                            "net": v.get("net", ""),
                            "layer": ",".join(vlayers),
                            "at_mm": [round(vx, 2), round(vy, 2)],
                            "zone_name": zname,
                            "source": "pcb_keepout_zone",
                        }
                    )

        if disallow.get("pads", True) or disallow.get("footprints", True):
            for fp in footprints or ():
                if fp.get("dnp"):
                    continue
                ref = str(fp.get("ref") or "")
                fp_layer = str(fp.get("layer") or "")
                for p in fp.get("pads") or ():
                    players = [str(ly) for ly in (p.get("layers") or ([fp_layer] if fp_layer else []))]
                    if not _layers_match_zone(players, zlayers):
                        continue
                    if _pad_hits_polygon(p, poly, zbbox):
                        violations.append(
                            {
                                "kind": "pad",
                                "ref": ref,
                                "net": p.get("net", ""),
                                "layer": ",".join(players),
                                "at_mm": [round(p["at"][0], 2), round(p["at"][1], 2)],
                                "zone_name": zname,
                                "source": "pcb_keepout_zone",
                            }
                        )
    return violations


def _annotate_findings(findings: list[dict], rule_id: str) -> list[dict]:
    meta = RULE_CATALOG[rule_id]
    annotated: list[dict] = []
    for item in findings:
        entry = dict(item)
        entry["rule_id"] = rule_id
        entry["severity"] = str(entry.get("severity") or meta["severity"]).lower()
        entry["basis"] = meta["basis"]
        annotated.append(entry)
    return annotated


def _load_waivers(waive_file: str | None, waive_rules: list[str]) -> list[dict[str, str]]:
    """Load and validate rule waivers; reject non-waivable rules and blank-target wildcard waivers."""
    waivers: list[dict[str, str]] = []

    def _validate_and_append(rid: str, target: str, reason: str, source_desc: str) -> None:
        if rid not in RULE_CATALOG:
            raise ValueError(f"{source_desc} has unknown rule_id {rid!r}; valid: {', '.join(sorted(RULE_CATALOG))}")
        if rid in NON_WAIVABLE_RULES:
            raise ValueError(f"{source_desc}: rule {rid} is a non-waivable hard error and cannot be waived")
        if not reason:
            raise ValueError(f"{source_desc} for {rid} requires a non-empty 'reason'")
        if not target:
            raise ValueError(
                f"{source_desc} for {rid} requires a non-empty named 'target' (blank wildcard waivers are forbidden)"
            )
        waivers.append({"rule_id": rid, "reason": reason, "target": target})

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
            reason = str(entry.get("reason", "")).strip()
            target = str(entry.get("target", "")).strip()
            _validate_and_append(rid, target, reason, f"Waiver entry[{idx}]")

    for raw_spec in waive_rules:
        rule_part, sep, reason_part = raw_spec.partition(":")
        if not sep or not reason_part.strip():
            raise ValueError(
                f"Invalid --waive-rule '{raw_spec}'; expected 'RULE_ID@TARGET:REASON' with non-empty target and reason"
            )
        if "@" in rule_part:
            rid_raw, _, target_raw = rule_part.partition("@")
            target = target_raw.strip()
        else:
            rid_raw = rule_part
            target = ""
        rid = rid_raw.strip().upper()
        _validate_and_append(rid, target, reason_part.strip(), f"--waive-rule '{raw_spec}'")

    return waivers


def _matches_waiver(finding: dict, waiver: dict[str, str]) -> bool:
    if finding.get("rule_id") != waiver["rule_id"]:
        return False
    target = waiver.get("target", "").strip().lower()
    if not target:
        return False
    candidates = [
        str(finding.get(k, "")).lower()
        for k in ("net", "pair", "cap", "nearest_ic", "layer", "zone_name", "ref")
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
        rid = item.get("rule_id")
        if rid in NON_WAIVABLE_RULES or (rid == "SI-001" and item.get("severity") == "error"):
            active.append(item)
            continue
        matched = next((w for w in waivers if _matches_waiver(item, w)), None)
        if matched is not None:
            w_item = dict(item)
            w_item["waived_by"] = dict(matched)
            waived.append(w_item)
        else:
            active.append(item)
    return active, waived


def _load_spec_json(spec_path: str | None) -> dict | None:
    """Load and validate an optional JSON contract file passed via --spec."""
    if not spec_path:
        return None
    sp = Path(spec_path).resolve()
    if not sp.is_file():
        raise ValueError(f"Spec file not found: {sp}")
    raw_spec = json.loads(sp.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_spec, dict):
        raise ValueError(f"Spec file must contain a JSON object: {sp}")
    return raw_spec


def evaluate_length_groups(data: dict, length_groups: list[dict]) -> dict:
    """Compute final per-group electrical length and skew summaries (incl. via Z + package_delay_mm)."""
    copper_layers = list(data.get("copper_layers") or ["F.Cu", "B.Cu"])
    layer_index = {ly: i for i, ly in enumerate(copper_layers)}
    board_thickness = float(data.get("board_thickness_mm") or 1.6)
    footprints = data.get("footprints")
    segs_by_net: dict[str, list[dict]] = defaultdict(list)
    arcs_by_net: dict[str, list[dict]] = defaultdict(list)
    vias_by_net: dict[str, list[dict]] = defaultdict(list)
    for s in data.get("segments") or ():
        segs_by_net[str(s.get("net") or "")].append(s)
    for a in data.get("arcs") or ():
        arcs_by_net[str(a.get("net") or "")].append(a)
    for v in data.get("vias") or ():
        vias_by_net[str(v.get("net") or "")].append(v)

    groups_out: list[dict] = []
    all_within = True
    for group in length_groups:
        if not isinstance(group, dict):
            continue
        ref_net = str(group.get("reference_net") or "").strip()
        tol = float(group.get("tolerance_mm", 0.25))
        pkg_delay = group.get("package_delay_mm") if isinstance(group.get("package_delay_mm"), dict) else {}
        ordered_nets: list[str] = []
        if ref_net:
            ordered_nets.append(ref_net)
        for m in group.get("members") or ():
            ms = str(m or "").strip()
            if ms and ms not in ordered_nets:
                ordered_nets.append(ms)
        lengths: dict[str, float] = {}
        for net in ordered_nets:
            elec_len, _, _ = _compute_diff_net_length_mm(
                net, segs_by_net[net], arcs_by_net[net], vias_by_net[net], footprints, board_thickness, layer_index
            )
            lengths[net] = round(elec_len + float(pkg_delay.get(net, 0.0) or 0.0), 4)
        vals = list(lengths.values())
        skew = round((max(vals) - min(vals)) if vals else 0.0, 4)
        within = skew <= tol + 1e-6
        if not within:
            all_within = False
        groups_out.append({
            "name": str(group.get("name") or ""),
            "reference_net": ref_net,
            "tolerance_mm": round(tol, 4),
            "lengths_mm": lengths,
            "min_mm": round(min(vals), 4) if vals else 0.0,
            "max_mm": round(max(vals), 4) if vals else 0.0,
            "skew_mm": skew,
            "within_limit": within,
        })
    return {"experimental": True, "all_within_limit": all_within, "groups": groups_out}


def _parse_power_cli_options(
    args: argparse.Namespace,
    pro_path: Path,
    *,
    spec_data: dict | None = None,
) -> dict:
    """Validate PI-001 CLI options and resolve power audit parameters."""
    if spec_data is None and args.spec:
        spec_data = _load_spec_json(args.spec)

    rail_currents: dict[str, float] = {}
    for entry in args.rail_current or ():
        net_part, sep, amp_part = str(entry).partition("=")
        net_name = net_part.strip()
        if not sep or not net_name or not amp_part.strip():
            raise ValueError(f"Invalid --rail-current '{entry}'; expected 'NET=AMPS'")
        try:
            amps = float(amp_part.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid --rail-current '{entry}'; expected finite positive amps") from exc
        if not math.isfinite(amps) or amps <= 0.0:
            raise ValueError(f"Invalid --rail-current '{entry}'; expected finite positive amps")
        rail_currents[net_name] = amps

    return resolve_power_audit_params(
        contract=spec_data,
        pro_path=pro_path if pro_path.is_file() else None,
        power_current_a=args.power_current_a,
        temp_rise_c=args.temp_rise_c,
        copper_oz=args.copper_oz,
        inner_copper_oz=args.inner_copper_oz,
        rail_currents_a=rail_currents or None,
        max_current_density_a_mm2=args.max_current_density,
        max_neckdown_len_mm=args.max_neckdown_len_mm,
    )


def _parse_audit_arguments(argv):
    parser = argparse.ArgumentParser(description="Static SI / EMC / PI audit for KiCad .kicad_pcb files.")
    parser.add_argument("--pcb", required=True, help="Path to .kicad_pcb")
    parser.add_argument("--pro", help="Optional path to .kicad_pro for NetClass filtering (auto-detected if adjacent)")
    parser.add_argument("--spec", "--contract", dest="spec", default=None, help="Optional design.json contract for PI-001 power budgets")
    parser.add_argument("--power-current-a", type=float, default=None, help="Global DC current budget (A) for PI-001 power rails")
    parser.add_argument("--temp-rise-c", type=float, default=None, help="Allowable DC temperature rise (C) for PI-001")
    parser.add_argument("--copper-oz", type=float, default=None, help="Outer-layer copper weight (oz) for PI-001")
    parser.add_argument("--inner-copper-oz", type=float, default=None, help="Inner-layer copper weight (oz) for PI-001")
    parser.add_argument("--max-current-density", type=float, default=None, help="Optional DC current density ceiling (A/mm^2) for PI-001")
    parser.add_argument("--max-neckdown-len-mm", type=float, default=3.0, help="Exempt pad-adjacent neckdown runs <= this length (mm)")
    parser.add_argument("--rail-current", action="append", default=[], help="Per-rail DC current override 'NET=AMPS'")
    parser.add_argument(
        "--max-diff-skew-mm",
        type=float,
        default=None,
        help="Override diff-pair skew limit (mm); defaults to USB_DIFF=1.0, ETH_DIFF=1.5, DIFF_PAIR=0.5",
    )
    parser.add_argument(
        "--skew-metric",
        choices=list(_VALID_SKEW_METRICS),
        default="both",
        help="Diff-pair skew metric: main (primary path), kicad_total (all copper), or both (stricter, default)",
    )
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
    parser.add_argument("--waive", help="Optional JSON file of rule waivers (each requiring rule_id, target, reason)")
    parser.add_argument(
        "--waive-rule",
        action="append",
        default=[],
        help="Inline waiver 'RULE_ID@TARGET:REASON' (non-empty target and reason required)",
    )
    parser.add_argument("--out-json", help="Optional path to save full JSON audit report")
    parser.add_argument("--strict", action="store_true", help="Exit with code 1 if any unwaived error finding remains")
    parser.add_argument(
        "--strict-warnings",
        action="store_true",
        help="Exit with code 1 if any unwaived error OR warning finding remains",
    )
    args = parser.parse_args(argv)
    return args


def _collect_signal_findings(data, pro_netclasses, pro_patterns, args):
    acute_raw = _annotate_findings(
        check_acute_bends(
            data["segments"],
            arcs=data["arcs"],
            pro_netclasses=pro_netclasses,
            pro_patterns=pro_patterns,
        ),
        "SI-001",
    )
    all_diff_skews, skew_findings_raw = analyze_diff_pair_skews(
        data["segments"],
        args.max_diff_skew_mm,
        arcs=data["arcs"],
        vias=data["vias"],
        board_thickness_mm=data["board_thickness_mm"],
        copper_layers=data["copper_layers"],
        pro_netclasses=pro_netclasses,
        pro_patterns=pro_patterns,
        footprints=data["footprints"],
        skew_metric=args.skew_metric,
    )
    skew_raw = _annotate_findings(skew_findings_raw, "SI-002")
    ret_vias_raw = _annotate_findings(
        check_return_vias(
            data["vias"],
            args.return_via_radius_mm,
            footprints=data["footprints"],
            pro_netclasses=pro_netclasses,
            pro_patterns=pro_patterns,
        ),
        "SI-003",
    )
    caps_raw = _annotate_findings(
        check_decoupling_caps(
            data["footprints"],
            args.max_cap_dist_mm,
            bulk_cap_uf=args.bulk_cap_uf,
        ),
        "SI-004",
    )
    return acute_raw, all_diff_skews, skew_raw, ret_vias_raw, caps_raw


def _stackup_depths(root: list) -> dict[str, float]:
    """Physical centerlines in mm, or empty for boards without a complete stack-up."""
    stack = find_sub(find_sub(root, "setup") or [], "stackup") or []
    depths = {}
    z = 0.0
    for layer in find_all_sub(stack, "layer"):
        if len(layer) < 2:
            continue
        name = str(layer[1])
        if not name.endswith(".Cu") and not name.startswith("dielectric"):
            continue
        thick = find_sub(layer, "thickness")
        try:
            width = float(thick[1]) if thick and len(thick) >= 2 else 0.0
        except (TypeError, ValueError):
            return {}
        if not math.isfinite(width) or width <= 0:
            return {}
        if name.endswith(".Cu"):
            depths[name] = z + width / 2
        z += width
    return depths


def check_return_paths(data, pro_netclasses=None, pro_patterns=None, length_groups=None):
    """Return SI-007 and SI-008 findings and the reference geometry used for projection."""
    names = {item["net"] for key in ("segments", "arcs", "vias", "copper_zones") for item in data.get(key, [])}
    classes = {n: _resolve_net_classes(n, pro_netclasses, pro_patterns) for n in names}
    pairs = extract_diff_pairs(names, pro_netclasses, pro_patterns)
    groups = set()
    for group in length_groups or ():
        if isinstance(group, dict):
            groups.update(group.get("members") or ())
            groups.add(group.get("reference_net"))
    gaps, stitches, coverage = analyze_return_paths(
        data, classes=classes, pairs={name for sides in pairs.values() for name in sides.values()},
        supply={n for n in names if _is_power_or_gnd_net(n, pro_netclasses, pro_patterns)},
        groups=groups, sample_arc=_sample_arc_points, depths=data.get("copper_depths_mm"),
    )
    return _annotate_findings(gaps, "SI-007"), _annotate_findings(stitches, "SI-008"), coverage


def _build_audit_report(data, pro_netclasses, pro_patterns, args, boxes, pi_params, waivers, pcb_path, spec_data):
    acute_raw, all_diff_skews, skew_raw, ret_vias_raw, caps_raw = _collect_signal_findings(
        data, pro_netclasses, pro_patterns, args,
    )
    keepout_raw = _annotate_findings(
        check_keepout(
            data["segments"],
            boxes,
            arcs=data["arcs"],
            keepout_zones=data["keepout_zones"],
            vias=data["vias"],
            footprints=data["footprints"],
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
    pi_res = check_power_copper_necking(
        data,
        pro_netclasses=pro_netclasses,
        pro_patterns=pro_patterns,
        params=pi_params,
    )
    pi_raw = _annotate_findings(pi_res["findings"], "PI-001")
    gaps_raw, stitches_raw, coverage = check_return_paths(
        data, pro_netclasses, pro_patterns, (spec_data or {}).get("length_groups")
    )
    # A confirmed plane transition supersedes the general SI-003 proximity advisory.
    transitions = {(s["net"], tuple(round(x, 2) for x in s["via_at_mm"])) for s in stitches_raw}
    ret_vias_raw = [v for v in ret_vias_raw if (v["net"], tuple(v["via_at_mm"])) not in transitions]
    gaps, w_gaps = _apply_waivers(gaps_raw, waivers)
    stitches, w_stitches = _apply_waivers(stitches_raw, waivers)

    acute, w_acute = _apply_waivers(acute_raw, waivers)
    skew, w_skew = _apply_waivers(skew_raw, waivers)
    ret_vias, w_ret = _apply_waivers(ret_vias_raw, waivers)
    caps, w_caps = _apply_waivers(caps_raw, waivers)
    keepout_hits, w_keepout = _apply_waivers(keepout_raw, waivers)
    diff_vias, w_diff_vias = _apply_waivers(diff_vias_raw, waivers)
    power_neck, w_pi = _apply_waivers(pi_raw, waivers)
    all_waived = w_acute + w_skew + w_ret + w_caps + w_keepout + w_diff_vias + w_pi + w_gaps + w_stitches
    all_active = acute + skew + ret_vias + caps + keepout_hits + diff_vias + power_neck + gaps + stitches
    error_count = sum(1 for item in all_active if item.get("severity") == "error")
    warning_count = sum(1 for item in all_active if item.get("severity") == "warning")
    info_count = sum(1 for item in all_active if item.get("severity") == "info")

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
            "split_plane_crossings": len(gaps),
            "missing_return_stitches": len(stitches),
            "power_copper_necking": len(power_neck),
            "error_count": error_count,
            "warning_count": warning_count,
            "info_count": info_count,
            "waived_count": len(all_waived),
        },
        "findings": {
            "acute_or_90deg_bends": acute[:30],
            "diff_pair_skew_warnings": skew,
            "missing_return_vias": ret_vias,
            "far_decoupling_caps": caps,
            "keepout_intrusions": keepout_hits,
            "diff_pair_vias": diff_vias,
            "split_plane_crossings": gaps,
            "missing_return_stitches": stitches,
            "power_copper_necking": power_neck,
        },
        "diff_pair_skews": all_diff_skews,
        "return_path_coverage": coverage,
        "power_integrity": {
            "params": pi_res["params"],
            "rails": pi_res["rails"],
        },
        "waived_findings": all_waived,
    }
    if isinstance(spec_data, dict) and spec_data.get("length_groups"):
        report["length_groups"] = evaluate_length_groups(data, list(spec_data["length_groups"]))
    return report, error_count, warning_count, info_count


def main(argv: list[str] | None = None) -> int:
    args = _parse_audit_arguments(argv)

    pcb_path = Path(args.pcb).resolve()
    if not pcb_path.exists():
        print(f"[FAIL] PCB file not found: {pcb_path}")
        return 1

    try:
        waivers = _load_waivers(args.waive, args.waive_rule)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Invalid waiver specification: {exc}", file=sys.stderr)
        return 1

    pro_path = Path(args.pro).resolve() if args.pro else pcb_path.with_suffix(".kicad_pro")
    try:
        spec_data = _load_spec_json(args.spec)
        pi_params = _parse_power_cli_options(args, pro_path, spec_data=spec_data)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Invalid PI-001 power option: {exc}", file=sys.stderr)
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
    data["copper_depths_mm"] = _stackup_depths(root)
    pro_netclasses, pro_patterns = load_netclass_map(pro_path if pro_path.is_file() else None)

    report, error_count, warning_count, info_count = _build_audit_report(
        data, pro_netclasses, pro_patterns, args, boxes, pi_params, waivers, pcb_path, spec_data,
    )

    if args.out_json:
        out_p = Path(args.out_json).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")

    s = report["summary"]
    print(
        f"[SI/EMC AUDIT] nets={s['nets_count']} segs={s['segments_count']} arcs={s['arcs_count']} "
        f"vias={s['vias_count']} fps={s['footprints_count']} | "
        f"90/acute={s['acute_or_90deg_bends']}, skew={s['diff_pair_skew_warnings']}, "
        f"ret_via={s['missing_return_vias']}, far_cap={s['far_decoupling_caps']}, "
        f"keepout={s['keepout_intrusions']}, diff_via={s['diff_pair_vias']}, "
        f"split_plane={s['split_plane_crossings']}, return_stitch={s['missing_return_stitches']}, "
        f"pwr_neck={s['power_copper_necking']}, "
        f"errors={error_count}, warnings={warning_count}, infos={info_count}, waived={s['waived_count']}"
    )

    if args.strict_warnings and (error_count + warning_count) > 0:
        print("[FAIL] SI/EMC audit failed in --strict-warnings mode.")
        return 1
    if args.strict and error_count > 0:
        print("[FAIL] SI/EMC audit failed in --strict mode.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
