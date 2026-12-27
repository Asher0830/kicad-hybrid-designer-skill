#!/usr/bin/env python3
"""Comprehensive 4-Tier Opaque-Box E2E Test Suite for kicad-hybrid-designer (105 specifications)."""

from __future__ import annotations

import csv
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"
REFERENCES_DIR = REPO_ROOT / "references"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp  # noqa: E402
from scripts import calc_impedance  # noqa: E402
from scripts import kicad_gate  # noqa: E402
from scripts import optimize_placement  # noqa: E402
from scripts import scaffold_kicad  # noqa: E402

from scripts._scaffold.netclasses import CANONICAL_NETCLASSES  # noqa: E402

UUID4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)

LEGACY_FORBIDDEN_NETCLASSES = (
    "FAST_SIG",
    "HIGH_SPEED",
    "RF_TRACE",
    "MOTOR_PWR",
    "SENSITIVE_3V3",
)


def _find_kicad_cli() -> str | None:
    return kicad_gate.find_kicad_cli()


def _find_local_kicad_fp_dir() -> Path | None:
    for cand in (
        r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
        r"C:\Program Files\KiCad\9.0\share\kicad\footprints",
        r"C:\Program Files\KiCad\8.0\share\kicad\footprints",
        "/usr/share/kicad/footprints",
        "/usr/local/share/kicad/footprints",
    ):
        p = Path(cand)
        if p.is_dir():
            return p
    return None


def _run_script(
    script_name: str,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=merged_env,
        check=False,
    )


def _write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _collect_uuids(node: object) -> list[str]:
    found: list[str] = []
    if isinstance(node, list):
        if len(node) >= 2 and node[0] == "uuid" and isinstance(node[1], str):
            found.append(str(node[1]))
        else:
            for item in node:
                found.extend(_collect_uuids(item))
    return found


def _fp_by_ref(pcb_ast: list) -> dict[str, list]:
    result: dict[str, list] = {}
    for fp in _sexp.find_all_sub(pcb_ast, "footprint"):
        ref = ""
        for prop in _sexp.find_all_sub(fp, "property"):
            if len(prop) >= 3 and str(prop[1]) == "Reference":
                ref = str(prop[2])
                break
        if not ref:
            for fpt in _sexp.find_all_sub(fp, "fp_text"):
                if len(fpt) >= 3 and str(fpt[1]) == "reference":
                    ref = str(fpt[2])
                    break
        if ref:
            result[ref] = fp
    return result


def _fp_at(fp_node: list) -> tuple[float, float, float]:
    at = _sexp.find_sub(fp_node, "at")
    assert at is not None and len(at) >= 3
    rot = 0.0
    if len(at) >= 4 and not isinstance(at[3], bool):
        try:
            rot = float(at[3])
        except (TypeError, ValueError):
            rot = 0.0
    return float(at[1]), float(at[2]), rot


def _net_id_map(pcb_ast: list) -> dict[str, int]:
    out: dict[str, int] = {}
    for n in _sexp.find_all_sub(pcb_ast, "net"):
        if len(n) >= 3:
            out[str(n[2])] = int(n[1])
    return out


def _inject_pcb_sexp(pcb_path: Path, extra_forms: list[str]) -> None:
    ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
    insert_pos = len(ast)
    if ast and isinstance(ast[-1], list) and ast[-1] and ast[-1][0] == "embedded_fonts":
        insert_pos = len(ast) - 1
    for offset, raw in enumerate(extra_forms):
        ast.insert(insert_pos + offset, _sexp.parse_sexp(raw))
    pcb_path.write_text(_sexp.dump_sexp(ast) + "\n", encoding="utf-8")


def _route_board_nets(
    pcb_path: Path,
    *,
    layers: list[str],
    step: float = 0.25,
    clearance: float = 0.35,
    pad_clearance: float | None = None,
    default_w: float = 0.25,
    power_w: float = 0.50,
    hs_w: float | None = None,
    diff_groups: list[list[str]] | None = None,
    keepout_rect: tuple[float, float, float, float] | None = None,
    priority_nets: tuple[str, ...] = (),
    allow_clr_retry: bool = True,
) -> dict[str, int]:
    """Grid A* copper router with 45-deg bend chamfering, via spacing, GND return vias, and length matching."""
    import heapq
    from scripts import audit_si_emc

    ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
    pro_power_names: set[str] = set()
    pro_path = pcb_path.with_suffix(".kicad_pro")
    if pro_path.is_file():
        try:
            pro_obj = json.loads(pro_path.read_text(encoding="utf-8"))
            assigns = pro_obj.get("net_settings", {}).get("netclass_assignments", {})
            for net_nm, cls_list in assigns.items():
                if isinstance(cls_list, list) and "POWER" in cls_list:
                    pro_power_names.add(str(net_nm))
                elif isinstance(cls_list, str) and cls_list == "POWER":
                    pro_power_names.add(str(net_nm))
        except Exception:
            pass
    nids: dict[str, int] = {}
    power_nids: set[int] = set()
    for n in _sexp.find_all_sub(ast, "net"):
        if len(n) >= 3:
            nid, name = int(n[1]), str(n[2])
            nids[name] = nid
            nu = name.upper()
            if name in pro_power_names or any(
                k in nu
                for k in (
                    "GND",
                    "+3V3",
                    "+5V",
                    "VBUS",
                    "VCC",
                    "VDD",
                    "VBAT",
                    "VMOT",
                    "VM_24V",
                    "V5_REG",
                    "VOUT",
                    "PHASE",
                    "SW_",
                )
            ):
                power_nids.add(nid)
    net_by_id = {v: k for k, v in nids.items()}

    def net_w(nid: int) -> float:
        nm = net_by_id.get(nid, "")
        if hs_w and audit_si_emc.is_high_speed_name(nm) and not _sexp.is_gnd_name(nm):
            return hs_w
        return power_w if nid in power_nids else default_w

    max_rw = max([default_w, power_w] + ([hs_w] if hs_w else []))

    xs, ys = [], []
    for item in ast:
        if isinstance(item, list) and item and item[0] in ("gr_rect", "gr_line", "gr_arc", "gr_poly"):
            ln = _sexp.find_sub(item, "layer")
            if ln and len(ln) >= 2 and str(ln[1]) == "Edge.Cuts":
                for tag in ("start", "end", "mid"):
                    nd = _sexp.find_sub(item, tag)
                    if nd and len(nd) >= 3:
                        xs.append(float(nd[1]))
                        ys.append(float(nd[2]))
                pts_nd = _sexp.find_sub(item, "pts")
                if pts_nd is not None:
                    for xy in _sexp.find_all_sub(pts_nd, "xy"):
                        if len(xy) >= 3:
                            xs.append(float(xy[1]))
                            ys.append(float(xy[2]))
    min_x, max_x = (min(xs), max(xs)) if xs else (0.0, 80.0)
    min_y, max_y = (min(ys), max(ys)) if ys else (0.0, 60.0)
    nx = int(round((max_x - min_x) / step)) + 1
    ny = int(round((max_y - min_y) / step)) + 1

    def to_grid(x: float, y: float) -> tuple[int, int]:
        return (
            max(1, min(nx - 2, int(round((x - min_x) / step)))),
            max(1, min(ny - 2, int(round((y - min_y) / step)))),
        )

    def to_xy(gx: int, gy: int) -> tuple[float, float]:
        return (round(min_x + gx * step, 4), round(min_y + gy * step, 4))

    pads_by_net: dict[int, list[tuple[float, float, list[str], float, float]]] = {}
    pad_boxes: list[tuple[int, set[str], float, float, float, float, float]] = []
    pad_centers: set[tuple[int, int]] = set()
    pad_outward: dict[tuple[int, int], tuple[float, float]] = {}
    for fp in _sexp.find_all_sub(ast, "footprint"):
        at = _sexp.find_sub(fp, "at")
        fx, fy = float(at[1]), float(at[2])
        frot = float(at[3]) if len(at) >= 4 and not isinstance(at[3], bool) else 0.0
        rad = math.radians(-frot)
        cos_r, sin_r = math.cos(rad), math.sin(rad)
        for pad in _sexp.find_all_sub(fp, "pad"):
            if len(pad) < 4:
                continue
            pat = _sexp.find_sub(pad, "at")
            sz = _sexp.find_sub(pad, "size")
            pnet = _sexp.find_sub(pad, "net")
            play = _sexp.find_sub(pad, "layers")
            wx = fx + float(pat[1]) * cos_r - float(pat[2]) * sin_r
            wy = fy + float(pat[1]) * sin_r + float(pat[2]) * cos_r
            pw, ph = float(sz[1]), float(sz[2])
            if abs((frot % 180.0) - 90.0) < 1e-3:
                pw, ph = ph, pw
            pad_lays = set(str(v) for v in play[1:]) if play else {"F.Cu", "B.Cu"}
            if "*.Cu" in pad_lays:
                pad_lays = set(layers)
            dr = _sexp.find_sub(pad, "drill")
            drill_r = float(dr[1]) * 0.5 if dr and len(dr) >= 2 and isinstance(dr[1], (int, float)) else 0.0
            nid = int(pnet[1]) if pnet and len(pnet) >= 2 else 0
            pad_boxes.append((nid, pad_lays, wx - pw * 0.5, wy - ph * 0.5, wx + pw * 0.5, wy + ph * 0.5, drill_r))
            if nid > 0:
                eff_lays = [l for l in layers if l in pad_lays] or [layers[0]]
                pads_by_net.setdefault(nid, []).append((round(wx, 4), round(wy, 4), eff_lays, pw, ph))
                pkey = (round(wx * 100), round(wy * 100))
                pad_centers.add(pkey)
                pad_outward[pkey] = (wx - fx, wy - fy)

    via_size, via_drill = (0.55, 0.30) if clearance <= 0.30 else (0.60, 0.30)
    via_r = via_size * 0.5
    via_drill_r = via_drill * 0.5
    lay_idx = {l: i for i, l in enumerate(layers)}
    trace_cells: list[dict[tuple[int, int], tuple[int, float]]] = [{} for _ in layers]
    via_cells: dict[tuple[int, int], int] = {}
    via_coords: list[tuple[float, float, int]] = []
    margin_edge = int(math.ceil((clearance + max_rw * 0.5 + 0.35) / step))

    pad_bins: dict[tuple[int, int], list[int]] = {}
    for bidx, (pid, _plays, x0, y0, x1, y1, drill_r) in enumerate(pad_boxes):
        pad_m = clearance + max_rw * 0.5 + 0.5 + drill_r
        for bx in range(int(math.floor((x0 - pad_m) / 2.0)), int(math.floor((x1 + pad_m) / 2.0)) + 1):
            for by in range(int(math.floor((y0 - pad_m) / 2.0)), int(math.floor((y1 + pad_m) / 2.0)) + 1):
                pad_bins.setdefault((bx, by), []).append(bidx)

    seg_bins: list[dict[tuple[int, int], list[tuple[float, float, float, float, int, float]]]] = [{} for _ in layers]

    def _pt_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
        vx, vy = x2 - x1, y2 - y1
        l2 = vx * vx + vy * vy
        if l2 <= 1e-12:
            return math.hypot(px - x1, py - y1)
        t = max(0.0, min(1.0, ((px - x1) * vx + (py - y1) * vy) / l2))
        return math.hypot(px - (x1 + t * vx), py - (y1 + t * vy))

    def pt_clear_of_segs(x: float, y: float, li: int, nid: int, rw: float, clr_override: float | None = None) -> bool:
        eff_clr = clearance if clr_override is None else clr_override
        sb = seg_bins[li]
        for sx1, sy1, sx2, sy2, snid, srw in sb.get((int(math.floor(x / 2.0)), int(math.floor(y / 2.0))), ()):
            if snid == nid:
                continue
            if _pt_seg_dist(x, y, sx1, sy1, sx2, sy2) < eff_clr + (rw + srw) * 0.5 + 0.04:
                return False
        return True

    def pt_clear_of_pads(x: float, y: float, lay: str, nid: int, rw: float, clr_override: float | None = None) -> bool:
        for bidx in pad_bins.get((int(math.floor(x / 2.0)), int(math.floor(y / 2.0))), ()):
            pid, plays, x0, y0, x1, y1, drill_r = pad_boxes[bidx]
            if pid == nid:
                continue
            if lay not in plays and drill_r <= 0:
                continue
            dx = max(x0 - x, 0.0, x - x1)
            dy = max(y0 - y, 0.0, y - y1)
            if clr_override is not None:
                eff_clr = clr_override
            elif pad_clearance is not None:
                eff_clr = pad_clearance
            else:
                eff_clr = clearance if pid > 0 else min(clearance, 0.25)
            need = eff_clr + rw * 0.5 + 0.04
            if drill_r > 0:
                need = max(need, drill_r + 0.26 + rw * 0.5)
            if math.hypot(dx, dy) < need:
                return False
            if pid > 0 and lay in plays:
                pid_w = net_w(pid)
                if math.hypot(x - 0.5 * (x0 + x1), y - 0.5 * (y0 + y1)) < eff_clr + (rw + pid_w) * 0.5 + 0.04:
                    return False
        return True

    def cell_ok(gx: int, gy: int, li: int, nid: int, rw: float, clr_override: float | None = None) -> bool:
        eff_trace_clr = clearance if clr_override is None else clr_override
        if gx < margin_edge or gx >= nx - margin_edge or gy < margin_edge or gy >= ny - margin_edge:
            return False
        x, y = to_xy(gx, gy)
        if keepout_rect and not _sexp.is_gnd_name(net_by_id.get(nid, "")):
            kx0, ky0, kx1, ky1 = keepout_rect
            km = eff_trace_clr + rw * 0.5 + 0.20
            if kx0 - km <= x <= kx1 + km and ky0 - km <= y <= ky1 + km:
                return False
        if not pt_clear_of_pads(x, y, layers[li], nid, rw, clr_override):
            return False
        if not pt_clear_of_segs(x, y, li, nid, rw, clr_override):
            return False
        clr_r = max(1, int(math.ceil((eff_trace_clr + (rw + max_rw) * 0.5 + 0.08) / step)))
        tc = trace_cells[li]
        for dx in range(-clr_r, clr_r + 1):
            for dy in range(-clr_r, clr_r + 1):
                o = tc.get((gx + dx, gy + dy))
                if o is not None and o[0] != nid:
                    ox, oy = to_xy(gx + dx, gy + dy)
                    if math.hypot(x - ox, y - oy) < eff_trace_clr + (rw + o[1]) * 0.5 + 0.04:
                        return False
        v_clr = max(1, int(math.ceil((eff_trace_clr + via_r + rw * 0.5 + 0.08) / step)))
        for dx in range(-v_clr, v_clr + 1):
            for dy in range(-v_clr, v_clr + 1):
                vo = via_cells.get((gx + dx, gy + dy))
                if vo is not None and vo != nid:
                    vx, vy = to_xy(gx + dx, gy + dy)
                    if math.hypot(x - vx, y - vy) < eff_trace_clr + via_r + rw * 0.5 + 0.04:
                        return False
        return True

    def via_ok(gx: int, gy: int, nid: int, clr_override: float | None = None) -> bool:
        eff_clr = clearance if clr_override is None else clr_override
        if gx < margin_edge + 1 or gx >= nx - margin_edge - 1 or gy < margin_edge + 1 or gy >= ny - margin_edge - 1:
            return False
        x, y = to_xy(gx, gy)
        if keepout_rect:
            kx0, ky0, kx1, ky1 = keepout_rect
            if kx0 - 0.8 <= x <= kx1 + 0.8 and ky0 - 0.8 <= y <= ky1 + 0.8:
                return False
        pad_v_clr = eff_clr if pad_clearance is None or clr_override is not None else pad_clearance
        for bidx in pad_bins.get((int(math.floor(x / 2.0)), int(math.floor(y / 2.0))), ()):
            pid, _plays, x0, y0, x1, y1, drill_r = pad_boxes[bidx]
            if pid == nid:
                continue
            dx = max(x0 - x, 0.0, x - x1)
            dy = max(y0 - y, 0.0, y - y1)
            need = max(pad_v_clr + via_r + 0.04, (drill_r + via_drill_r + 0.27) if drill_r > 0 else (via_drill_r + 0.27))
            if math.hypot(dx, dy) < need:
                return False
        vr_t = max(1, int(math.ceil((eff_clr + via_r + max_rw * 0.5 + 0.10) / step)))
        for li in range(len(layers)):
            tc = trace_cells[li]
            for dx in range(-vr_t, vr_t + 1):
                for dy in range(-vr_t, vr_t + 1):
                    o = tc.get((gx + dx, gy + dy))
                    if o is not None and o[0] != nid:
                        ox, oy = to_xy(gx + dx, gy + dy)
                        if math.hypot(x - ox, y - oy) < eff_clr + via_r + o[1] * 0.5 + 0.06:
                            return False
        min_vv = max(eff_clr + via_size, via_drill + 0.28) + 0.08
        for vx, vy, _vnid in via_coords:
            if math.hypot(x - vx, y - vy) < min_vv:
                return False
        return True

    def stub_clear(x1: float, y1: float, x2: float, y2: float, lay: str, nid: int, rw: float, clr_override: float | None = None) -> bool:
        d = math.hypot(x2 - x1, y2 - y1)
        steps = max(2, int(math.ceil(d / 0.08)))
        li = lay_idx[lay]
        for k in range(0, steps + 1):
            t = k / steps
            px, py = x1 + t * (x2 - x1), y1 + t * (y2 - y1)
            if not pt_clear_of_pads(px, py, lay, nid, rw, clr_override):
                return False
            if not pt_clear_of_segs(px, py, li, nid, rw, clr_override):
                return False
            if k > 0 and not cell_ok(*to_grid(px, py), li, nid, rw, clr_override):
                return False
        return True

    def mark_seg(x1: float, y1: float, x2: float, y2: float, li: int, nid: int, rw: float) -> None:
        dist_s = math.hypot(x2 - x1, y2 - y1)
        steps = max(2, int(math.ceil(dist_s / (step * 0.45))) + 1)
        tc = trace_cells[li]
        for k in range(steps + 1):
            t = k / steps
            tc[to_grid(x1 + t * (x2 - x1), y1 + t * (y2 - y1))] = (nid, rw)
        seg_m = clearance + (rw + max_rw) * 0.5 + 0.5
        sb = seg_bins[li]
        seg_rec = (x1, y1, x2, y2, nid, rw)
        for bx in range(int(math.floor((min(x1, x2) - seg_m) / 2.0)), int(math.floor((max(x1, x2) + seg_m) / 2.0)) + 1):
            for by in range(int(math.floor((min(y1, y2) - seg_m) / 2.0)), int(math.floor((max(y1, y2) + seg_m) / 2.0)) + 1):
                sb.setdefault((bx, by), []).append(seg_rec)

    pad_exit_cache: dict[tuple[int, float, float, float | None], tuple[int, int, int]] = {}

    def ortho_exit(
        px: float,
        py: float,
        l_cands: list[str],
        nid: int,
        rw: float,
        tx: float,
        ty: float,
        clr_override: float | None = None,
    ) -> tuple[int, int, int]:
        key = (nid, round(px, 4), round(py, 4), clr_override)
        if key in pad_exit_cache:
            cgx, cgy, cli = pad_exit_cache[key]
            if cell_ok(cgx, cgy, cli, nid, rw, clr_override):
                return (cgx, cgy, cli)
        gx0, gy0 = to_grid(px, py)
        dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
        out_v = pad_outward.get((round(px * 100), round(py * 100)), (0.0, 0.0))
        if math.hypot(*out_v) > 0.4:
            # Prefer exiting strictly outward from footprint center before aiming at target
            dirs.sort(
                key=lambda d: (
                    -(d[0] * out_v[0] + d[1] * out_v[1]) / (math.hypot(*d) * math.hypot(*out_v)),
                    -(d[0] * (tx - px) + d[1] * (ty - py)) / (math.hypot(*d) + 1e-9),
                )
            )
        else:
            dirs.sort(key=lambda d: -(d[0] * (tx - px) + d[1] * (ty - py)) / (math.hypot(*d) + 1e-9))
        for r in range(0, 8):
            for dx, dy in dirs:
                gx, gy = gx0 + dx * r, gy0 + dy * r
                if not (margin_edge <= gx < nx - margin_edge and margin_edge <= gy < ny - margin_edge):
                    continue
                cx, cy = to_xy(gx, gy)
                for ln in l_cands:
                    li = lay_idx[ln]
                    if cell_ok(gx, gy, li, nid, rw, clr_override) and stub_clear(px, py, cx, cy, ln, nid, rw, clr_override):
                        pad_exit_cache[key] = (gx, gy, li)
                        return (gx, gy, li)
        return (gx0, gy0, lay_idx[l_cands[0]])

    routed_nids: set[int] = set()
    used_segs: list[list] = []
    used_vias: list[tuple[float, float, int]] = []

    def chamfer_net(slist: list[list], nid: int) -> list[list]:
        changed = True
        while changed:
            changed = False
            for idx in range(len(slist) - 1):
                a, b = slist[idx], slist[idx + 1]
                if a[5] != nid or b[5] != nid or a[4] != b[4]:
                    continue
                k_end = (round(a[2] * 100), round(a[3] * 100))
                k_start = (round(b[0] * 100), round(b[1] * 100))
                if k_end != k_start:
                    continue
                v1x, v1y = a[0] - a[2], a[1] - a[3]
                v2x, v2y = b[2] - b[0], b[3] - b[1]
                l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                if l1 < 1e-4 or l2 < 1e-4:
                    continue
                ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))))
                if ang <= 95.0:
                    sin_h = max(0.25, math.sin(math.radians(ang * 0.5)))
                    min_cut = 0.04 / sin_h
                    cut = min(0.22, l1 * 0.42, l2 * 0.42)
                    if cut >= min_cut and l1 - cut >= 0.06 and l2 - cut >= 0.06:
                        p1x, p1y = round(a[2] + v1x / l1 * cut, 4), round(a[3] + v1y / l1 * cut, 4)
                        p2x, p2y = round(b[0] + v2x / l2 * cut, 4), round(b[1] + v2y / l2 * cut, 4)
                        a[2], a[3] = p1x, p1y
                        b[0], b[1] = p2x, p2y
                        slist.insert(idx + 1, [p1x, p1y, p2x, p2y, a[4], nid, a[6]])
                        changed = True
                        break
                    elif k_end not in pad_centers and not (min(l1, l2) < 0.25 and ((round(a[0] * 100), round(a[1] * 100)) in pad_centers or (round(b[2] * 100), round(b[3] * 100)) in pad_centers)):
                        a[2], a[3] = b[2], b[3]
                        slist.pop(idx + 1)
                        changed = True
                        break
        return slist

    def route_pair(a: tuple, b: tuple, nid: int, rw: float) -> None:
        x1, y1, l1_cands, _, _ = a
        x2, y2, l2_cands, _, _ = b
        found = None
        prev: dict[tuple[int, int, int], tuple[int, int, int]] = {}
        start = (0, 0, 0)
        dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
        clr_attempts: tuple[float | None, ...] = (
            (None, min(clearance, 0.18), min(clearance, 0.15)) if allow_clr_retry else (None,)
        )
        for clr_try in clr_attempts:
            sx, sy, sli = ortho_exit(x1, y1, l1_cands, nid, rw, x2, y2, clr_try)
            ex, ey, eli = ortho_exit(x2, y2, l2_cands, nid, rw, x1, y1, clr_try)
            goal_ls = set(lay_idx[l] for l in l2_cands) | {eli}
            start = (sx, sy, sli)
            pq = [(1.45 * math.hypot(sx - ex, sy - ey), 0.0, start, (0, 0))]
            dist: dict[tuple[int, int, int], float] = {start: 0.0}
            prev = {}
            found = None
            expansions = 0
            max_exp = 60000 if clr_try is None else 120000
            while pq:
                _, g, cur, pdir = heapq.heappop(pq)
                if g > dist.get(cur, 1e18):
                    continue
                expansions += 1
                if expansions > max_exp:
                    break
                cx, cy, cl = cur
                if (cx, cy) == (ex, ey) and cl in goal_ls:
                    found = cur
                    break
                for dx, dy in dirs:
                    if pdir != (0, 0) and (pdir[0] * dx + pdir[1] * dy) < 0:
                        continue
                    nx_, ny_ = cx + dx, cy + dy
                    is_goal = (nx_, ny_) == (ex, ey) and cl in goal_ls
                    if not is_goal and not cell_ok(nx_, ny_, cl, nid, rw, clr_try):
                        continue
                    ng = g + math.hypot(dx, dy) + (0.08 if (pdir != (0, 0) and pdir != (dx, dy)) else 0.0)
                    nxt = (nx_, ny_, cl)
                    if ng < dist.get(nxt, 1e18):
                        dist[nxt] = ng
                        prev[nxt] = cur
                        heapq.heappush(pq, (ng + 1.45 * math.hypot(nx_ - ex, ny_ - ey), ng, nxt, (dx, dy)))
                if len(layers) > 1 and (cx, cy) != (sx, sy) and (cx, cy) != (ex, ey) and ((cx % 2 == 0 and cy % 2 == 0) or expansions < 300) and via_ok(cx, cy, nid, clr_try):
                    for nli in range(len(layers)):
                        if nli == cl:
                            continue
                        ng = g + 8.0
                        nxt = (cx, cy, nli)
                        if ng < dist.get(nxt, 1e18):
                            dist[nxt] = ng
                            prev[nxt] = cur
                            heapq.heappush(pq, (ng + 1.45 * math.hypot(cx - ex, cy - ey), ng, nxt, (0, 0)))
            if found is not None:
                break
        if found is None:
            raise RuntimeError(f"Failed routing net {nid} ({net_by_id.get(nid)})")
        path = []
        c = found
        while c in prev:
            path.append(c)
            c = prev[c]
        path.append(start)
        path.reverse()

        segs_out: list[list] = []
        vias_out: list[tuple[float, float, int]] = []
        i = 0
        while i < len(path):
            cl = path[i][2]
            j = i
            while j + 1 < len(path) and path[j + 1][2] == cl:
                j += 1
            pts = [to_xy(path[k][0], path[k][1]) for k in range(i, j + 1)]
            simp = [pts[0]]
            for k in range(1, len(pts) - 1):
                dx1, dy1 = simp[-1][0] - pts[k][0], simp[-1][1] - pts[k][1]
                dx2, dy2 = pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]
                if abs(dx1 * dy2 - dy1 * dx2) > 1e-6 or dx1 * dx2 + dy1 * dy2 > 0:
                    simp.append(pts[k])
            if pts[-1] != simp[-1]:
                simp.append(pts[-1])
            for k in range(len(simp) - 1):
                segs_out.append([simp[k][0], simp[k][1], simp[k + 1][0], simp[k + 1][1], layers[cl], nid, rw])
            if j + 1 < len(path):
                vias_out.append((*to_xy(path[j][0], path[j][1]), nid))
            i = j + 1
        if segs_out:
            s0, sl = segs_out[0], segs_out[-1]
            if math.hypot(x1 - s0[0], y1 - s0[1]) > 1e-4:
                segs_out.insert(0, [round(x1, 4), round(y1, 4), s0[0], s0[1], s0[4], nid, rw])
            if math.hypot(x2 - sl[2], y2 - sl[3]) > 1e-4:
                segs_out.append([sl[2], sl[3], round(x2, 4), round(y2, 4), sl[4], nid, rw])
        else:
            segs_out.append([round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4), layers[start[2]], nid, rw])
        segs_out = chamfer_net(segs_out, nid)
        dh_changed = True
        while dh_changed and len(segs_out) >= 2:
            dh_changed = False
            for dh_i in range(len(segs_out) - 1):
                sa, sb = segs_out[dh_i], segs_out[dh_i + 1]
                if sa[4] != sb[4] or sa[5] != sb[5]:
                    continue
                if (round(sa[2] * 100), round(sa[3] * 100)) != (round(sb[0] * 100), round(sb[1] * 100)):
                    continue
                v1x, v1y = sa[0] - sa[2], sa[1] - sa[3]
                v2x, v2y = sb[2] - sb[0], sb[3] - sb[1]
                l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
                if l1 < 1e-4 or l2 < 1e-4:
                    continue
                ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))))
                if ang < 88.0:
                    sa[2], sa[3] = sb[2], sb[3]
                    segs_out.pop(dh_i + 1)
                    dh_changed = True
                    break
        for s in segs_out:
            mark_seg(s[0], s[1], s[2], s[3], lay_idx[s[4]], nid, rw)
        used_segs.extend(segs_out)
        for vx, vy, vnid in vias_out:
            used_vias.append((vx, vy, vnid))
            via_coords.append((vx, vy, vnid))
            via_cells[to_grid(vx, vy)] = vnid

        gnd_nid = nids.get("GND")
        if gnd_nid and audit_si_emc.is_high_speed_name(net_by_id.get(nid, "")) and not _sexp.is_gnd_name(net_by_id.get(nid, "")):
            for vx, vy, _ in vias_out:
                placed = False
                for r in (1.25, 1.45, 1.70):
                    if placed:
                        break
                    for ang_deg in range(0, 360, 30):
                        cand_x = vx + r * math.cos(math.radians(ang_deg))
                        cand_y = vy + r * math.sin(math.radians(ang_deg))
                        gx, gy = to_grid(cand_x, cand_y)
                        tx, ty = to_xy(gx, gy)
                        if math.hypot(tx - vx, ty - vy) <= 1.95 and via_ok(gx, gy, gnd_nid):
                            used_vias.append((tx, ty, gnd_nid))
                            via_coords.append((tx, ty, gnd_nid))
                            via_cells[(gx, gy)] = gnd_nid
                            rv_pt = (tx, ty, list(layers), via_size, via_size)
                            if gnd_nid in routed_nids and pads_by_net.get(gnd_nid):
                                nearest_g = min(pads_by_net[gnd_nid], key=lambda gp: math.hypot(gp[0] - tx, gp[1] - ty))
                                pads_by_net[gnd_nid].append(rv_pt)
                                route_pair(rv_pt, nearest_g, gnd_nid, net_w(gnd_nid))
                            else:
                                pads_by_net.setdefault(gnd_nid, []).append(rv_pt)
                            placed = True
                            break

    def match_diff_group(grp: list[str]) -> None:
        def net_len(nid: int) -> float:
            return sum(math.hypot(s[2] - s[0], s[3] - s[1]) for s in used_segs if s[5] == nid) + 1.6 * sum(
                1 for _vx, _vy, vnid in used_vias if vnid == nid
            )

        gnids = [nids[nm] for nm in grp if nm in nids]
        if not gnids:
            return
        target = max(net_len(nid) for nid in gnids)
        for nid in gnids:
            need = target - net_len(nid)
            for _mpass in range(6):
                if need <= 0.12:
                    break
                cands = sorted(
                    [i for i, s in enumerate(used_segs) if s[5] == nid and math.hypot(s[2] - s[0], s[3] - s[1]) >= 0.55],
                    key=lambda i: math.hypot(used_segs[i][2] - used_segs[i][0], used_segs[i][3] - used_segs[i][1]),
                    reverse=True,
                )
                bumped_any = False
                for idx in cands:
                    if need <= 0.12:
                        break
                    s = used_segs[idx]
                    x1, y1, x2, y2, lay, _, rw_s = s
                    li = lay_idx[lay]
                    L = math.hypot(x2 - x1, y2 - y1)
                    if L < 0.55:
                        continue
                    ux, uy = (x2 - x1) / L, (y2 - y1) / L
                    px, py = -uy, ux
                    placed_here = False
                    # dx = 0.4 * h, dy = h gives 111.8 deg corners (>= 92.5 deg) and adds 1.354066 * h per bump with span = 0.8 * h + 0.12
                    k_add = 2.0 * (math.hypot(0.4, 1.0) - 0.4)
                    for side in (1.0, -1.0):
                        for nb in (4, 3, 2, 1):
                            for h in (2.6, 2.2, 1.8, 1.5, 1.25, 1.0, 0.75, 0.5, 0.35, 0.22):
                                bump_add = min(need, nb * k_add * h)
                                h_eff = bump_add / (nb * k_add)
                                max_h_fit = ((L - 0.16) / nb - 0.27) / 0.8
                                if h_eff > max_h_fit and max_h_fit >= 0.12:
                                    h_eff = max_h_fit
                                    bump_add = nb * k_add * h_eff
                                stride = 0.8 * h_eff + 0.27
                                span = nb * stride - 0.15
                                if h_eff < 0.12 or span + 0.16 > L:
                                    continue
                                for frac in (0.5, 0.3, 0.7):
                                    sd = max(0.08, min(L - span - 0.08, L * frac - span * 0.5))
                                    pts = [(x1, y1)]
                                    for b in range(nb):
                                        d0 = sd + b * stride
                                        pts.append((x1 + ux * d0, y1 + uy * d0))
                                        pts.append((x1 + ux * (d0 + 0.4 * h_eff) + side * px * h_eff, y1 + uy * (d0 + 0.4 * h_eff) + side * py * h_eff))
                                        pts.append((x1 + ux * (d0 + 0.4 * h_eff + 0.12) + side * px * h_eff, y1 + uy * (d0 + 0.4 * h_eff + 0.12) + side * py * h_eff))
                                        pts.append((x1 + ux * (d0 + 0.8 * h_eff + 0.12), y1 + uy * (d0 + 0.8 * h_eff + 0.12)))
                                    pts.append((x2, y2))
                                    clr_chk = min(clearance, 0.18) if allow_clr_retry else None
                                    ok = all(cell_ok(*to_grid(p[0], p[1]), li, nid, rw_s, clr_chk) for p in pts[1:-1])
                                    if ok:
                                        for k in range(len(pts) - 1):
                                            ax, ay = pts[k]
                                            bx, by = pts[k + 1]
                                            if not all(cell_ok(*to_grid(ax + t * (bx - ax), ay + t * (by - ay)), li, nid, rw_s, clr_chk) for t in (0.25, 0.5, 0.75)):
                                                ok = False
                                                break
                                    if ok:
                                        ns = [
                                            [round(pts[k][0], 4), round(pts[k][1], 4), round(pts[k + 1][0], 4), round(pts[k + 1][1], 4), lay, nid, rw_s]
                                            for k in range(len(pts) - 1)
                                        ]
                                        used_segs[idx : idx + 1] = ns
                                        for seg in ns:
                                            mark_seg(seg[0], seg[1], seg[2], seg[3], li, nid, rw_s)
                                        need -= bump_add
                                        placed_here = True
                                        bumped_any = True
                                        break
                                if placed_here:
                                    break
                            if placed_here:
                                break
                        if placed_here:
                            break
                    if bumped_any:
                        break
                if not bumped_any:
                    break
            need = target - net_len(nid)
            if need > 0.45 and len(layers) == 2 and any(len(p[2]) > 1 for p in pads_by_net.get(nid, [])):
                # Re-route shorter THT->SMD diff net via B.Cu so via Z-length (+1.6mm) closes large skew cleanly
                n_vias = sum(1 for _vx, _vy, vnid in used_vias if vnid == nid)
                if n_vias == 0:
                    used_segs[:] = [sg for sg in used_segs if sg[5] != nid]
                    used_vias[:] = [vv for vv in used_vias if vv[2] != nid]
                    via_coords[:] = [vv for vv in via_coords if vv[2] != nid]
                    for k_vc in [k for k, v in via_cells.items() if v == nid]:
                        via_cells.pop(k_vc, None)
                    for tc in trace_cells:
                        for k_tc in [k for k, v in tc.items() if v[0] == nid]:
                            tc.pop(k_tc, None)
                    for sb in seg_bins:
                        for k_sb in list(sb.keys()):
                            sb[k_sb] = [rec for rec in sb[k_sb] if rec[4] != nid]
                    pad_exit_cache.clear()
                    plist_alt = [
                        (p[0], p[1], ["B.Cu"] if len(p[2]) > 1 else p[2], p[3], p[4])
                        for p in pads_by_net[nid]
                    ]
                    route_pair(plist_alt[0], plist_alt[1], nid, net_w(nid))
                    target = max(net_len(gn) for gn in gnids) + 0.05
                    # Re-check planar bump if needed
                    need2 = target - net_len(nid)
                    if need2 > 0.12:
                        cands2 = sorted(
                            [i for i, s in enumerate(used_segs) if s[5] == nid and math.hypot(s[2] - s[0], s[3] - s[1]) >= 0.9],
                            key=lambda i: math.hypot(used_segs[i][2] - used_segs[i][0], used_segs[i][3] - used_segs[i][1]),
                            reverse=True,
                        )
                        for idx2 in cands2[:1]:
                            s2 = used_segs[idx2]
                            x1, y1, x2, y2, lay, _, rw_s = s2
                            li2 = lay_idx[lay]
                            L2 = math.hypot(x2 - x1, y2 - y1)
                            ux, uy = (x2 - x1) / L2, (y2 - y1) / L2
                            px, py = -uy, ux
                            k_add = 2.0 * (math.hypot(0.4, 1.0) - 0.4)
                            h_eff = min(need2 / k_add, ((L2 - 0.2) - 0.12) / 0.8)
                            if h_eff >= 0.20:
                                span = 0.8 * h_eff + 0.12
                                sd = max(0.08, (L2 - span) * 0.5)
                                for side in (1.0, -1.0):
                                    pts = [
                                        (x1, y1),
                                        (x1 + ux * sd, y1 + uy * sd),
                                        (x1 + ux * (sd + 0.4 * h_eff) + side * px * h_eff, y1 + uy * (sd + 0.4 * h_eff) + side * py * h_eff),
                                        (x1 + ux * (sd + 0.4 * h_eff + 0.12) + side * px * h_eff, y1 + uy * (sd + 0.4 * h_eff + 0.12) + side * py * h_eff),
                                        (x1 + ux * (sd + 0.8 * h_eff + 0.12), y1 + uy * (sd + 0.8 * h_eff + 0.12)),
                                        (x2, y2),
                                    ]
                                    clr_chk = min(clearance, 0.18) if allow_clr_retry else None
                                    if all(cell_ok(*to_grid(p[0], p[1]), li2, nid, rw_s, clr_chk) for p in pts[1:-1]):
                                        ns = [[round(pts[k][0], 4), round(pts[k][1], 4), round(pts[k + 1][0], 4), round(pts[k + 1][1], 4), lay, nid, rw_s] for k in range(len(pts) - 1)]
                                        used_segs[idx2 : idx2 + 1] = ns
                                        for seg in ns:
                                            mark_seg(seg[0], seg[1], seg[2], seg[3], li2, nid, rw_s)
                                        break

    prio_map = {nm: idx for idx, nm in enumerate(priority_nets)}
    diff_members = set(nm for grp in (diff_groups or []) for nm in grp)
    base_order = sorted(
        [nid for nid, plist in pads_by_net.items() if len(plist) >= 2],
        key=lambda nid: (
            2 if _sexp.is_gnd_name(net_by_id.get(nid, "")) else (0 if net_by_id.get(nid, "") in prio_map else 1),
            prio_map.get(net_by_id.get(nid, ""), 999),
            1 if nid in power_nids else 0,
            -len(pads_by_net[nid]),
            nid,
        ),
    )
    pads_snapshot = {nid: list(plist) for nid, plist in pads_by_net.items()}
    promoted_nids: list[int] = []
    for _attempt in range(len(base_order) + 1):
        for tc in trace_cells:
            tc.clear()
        for sb in seg_bins:
            sb.clear()
        via_cells.clear()
        via_coords.clear()
        used_segs.clear()
        used_vias.clear()
        pad_exit_cache.clear()
        routed_nids.clear()
        pads_by_net.clear()
        for nid, plist in pads_snapshot.items():
            pads_by_net[nid] = list(plist)
        cur_order = [n for n in base_order if n not in promoted_nids]
        # Place promoted nets right after explicit priority_nets
        insert_at = sum(1 for n in cur_order if net_by_id.get(n, "") in prio_map)
        cur_order = cur_order[:insert_at] + promoted_nids + cur_order[insert_at:]
        matched_done = False
        failed_nid: int | None = None
        for nid in cur_order:
            nm = net_by_id.get(nid, "")
            if not matched_done and diff_groups and nm not in diff_members and nm not in prio_map:
                for grp in diff_groups:
                    match_diff_group(grp)
                matched_done = True
            plist = pads_by_net[nid]
            rw = net_w(nid)
            connected, rem = [plist[0]], plist[1:]
            try:
                while rem:
                    _, idx, a, b = min(
                        ((math.hypot(a[0] - b[0], a[1] - b[1]), i, a, b) for a in connected for i, b in enumerate(rem)),
                        key=lambda t: t[0],
                    )
                    route_pair(a, b, nid, rw)
                    connected.append(b)
                    rem.pop(idx)
                routed_nids.add(nid)
            except RuntimeError:
                failed_nid = nid
                break
        if failed_nid is None:
            if not matched_done and diff_groups:
                for grp in diff_groups:
                    match_diff_group(grp)
            break
        if failed_nid in promoted_nids or _attempt >= min(5, len(base_order)):
            raise RuntimeError(f"Failed routing net {failed_nid} ({net_by_id.get(failed_nid)})")
        promoted_nids.insert(0, failed_nid)

    dedup: dict[tuple, list] = {}
    for x1, y1, x2, y2, lay, nid, rw in used_segs:
        if math.hypot(x2 - x1, y2 - y1) < 0.05:
            continue
        k1 = (round(x1 * 100), round(y1 * 100))
        k2 = (round(x2 * 100), round(y2 * 100))
        if k1 == k2:
            continue
        ek = (nid, lay, min(k1, k2), max(k1, k2))
        if ek not in dedup:
            dedup[ek] = [x1, y1, x2, y2, lay, nid, rw]
    used_segs = list(dedup.values())

    via_centers = {(round(vx * 100), round(vy * 100)) for vx, vy, _ in used_vias}
    protected_centers = pad_centers | via_centers

    for _pass in range(64):
        adj: dict[tuple, list[tuple[int, int, float, float]]] = {}
        for idx, s in enumerate(used_segs):
            k1 = (s[5], s[4], round(s[0] * 100), round(s[1] * 100))
            k2 = (s[5], s[4], round(s[2] * 100), round(s[3] * 100))
            adj.setdefault(k1, []).append((idx, 0, s[2] - s[0], s[3] - s[1]))
            adj.setdefault(k2, []).append((idx, 1, s[0] - s[2], s[1] - s[3]))
        fixed_any = False
        for (nid, lay, _px, _py), inc in adj.items():
            if len(inc) < 2:
                continue
            for ia in range(len(inc)):
                for ib in range(ia + 1, len(inc)):
                    i1, e1, vx1, vy1 = inc[ia]
                    i2, e2, vx2, vy2 = inc[ib]
                    l1, l2 = math.hypot(vx1, vy1), math.hypot(vx2, vy2)
                    if l1 < 1e-4 or l2 < 1e-4:
                        continue
                    ang = math.degrees(math.acos(max(-1.0, min(1.0, (vx1 * vx2 + vy1 * vy2) / (l1 * l2)))))
                    if ang < 5.0:
                        s1, s2 = used_segs[i1], used_segs[i2]
                        cx, cy = (s1[0], s1[1]) if e1 == 0 else (s1[2], s1[3])
                        o1x, o1y = (s1[2], s1[3]) if e1 == 0 else (s1[0], s1[1])
                        o2x, o2y = (s2[2], s2[3]) if e2 == 0 else (s2[0], s2[1])
                        if len(inc) == 2 and (_px, _py) not in protected_centers:
                            # Remove overlapping collinear fold at an isolated waypoint (both share endpoint C)
                            if l1 <= l2:
                                if e2 == 0:
                                    s2[0], s2[1] = o1x, o1y
                                else:
                                    s2[2], s2[3] = o1x, o1y
                                used_segs.pop(i1)
                            else:
                                if e1 == 0:
                                    s1[0], s1[1] = o2x, o2y
                                else:
                                    s1[2], s1[3] = o2x, o2y
                                used_segs.pop(i2)
                            fixed_any = True
                            break
                        if l1 > l2 + 1e-4:
                            s1, s2 = s2, s1
                            i1, e1, vx1, vy1, l1, i2, e2, vx2, vy2, l2 = i2, e2, vx2, vy2, l2, i1, e1, vx1, vy1, l1
                            o1x, o1y, o2x, o2y = o2x, o2y, o1x, o1y
                        # Overlap C->o1 inside C->o2: shorten s2 to start at o1
                        if abs(l1 - l2) < 1e-4:
                            used_segs.pop(i2)
                        else:
                            if e2 == 0:
                                s2[0], s2[1] = o1x, o1y
                            else:
                                s2[2], s2[3] = o1x, o1y
                        fixed_any = True
                        break
                    bad = (ang <= 92.5) if len(inc) == 2 else (ang < 85.0)
                    if not bad:
                        continue
                    sin_h = max(0.05, math.sin(math.radians(ang * 0.5)))
                    cut = min(0.22, l1 * 0.45, l2 * 0.45)
                    if len(inc) == 2 and cut * 2 * sin_h >= 0.06 and l1 - cut >= 0.06 and l2 - cut >= 0.06:
                        s1, s2 = used_segs[i1], used_segs[i2]
                        cx, cy = (s1[0], s1[1]) if e1 == 0 else (s1[2], s1[3])
                        p1x, p1y = round(cx + vx1 / l1 * cut, 4), round(cy + vy1 / l1 * cut, 4)
                        p2x, p2y = round(cx + vx2 / l2 * cut, 4), round(cy + vy2 / l2 * cut, 4)
                        if e1 == 0:
                            s1[0], s1[1] = p1x, p1y
                        else:
                            s1[2], s1[3] = p1x, p1y
                        if e2 == 0:
                            s2[0], s2[1] = p2x, p2y
                        else:
                            s2[2], s2[3] = p2x, p2y
                        used_segs.append([p1x, p1y, p2x, p2y, lay, nid, s1[6]])
                        fixed_any = True
                        break
                    elif len(inc) == 2 and (_px, _py) not in protected_centers:
                        # Collapse short corner waypoint directly without forming a <85 deg stub
                        s1, s2 = used_segs[i1], used_segs[i2]
                        o1x, o1y = (s1[2], s1[3]) if e1 == 0 else (s1[0], s1[1])
                        o2x, o2y = (s2[2], s2[3]) if e2 == 0 else (s2[0], s2[1])
                        s1[0], s1[1], s1[2], s1[3] = o1x, o1y, o2x, o2y
                        used_segs.pop(i2)
                        fixed_any = True
                        break
                    elif l1 >= 0.14 or l2 >= 0.14:
                        # Ensure s1 is the longer segment
                        if l1 < l2:
                            i1, e1, vx1, vy1, l1, i2, e2, vx2, vy2, l2 = i2, e2, vx2, vy2, l2, i1, e1, vx1, vy1, l1
                        s1, s2 = used_segs[i1], used_segs[i2]
                        cx, cy = (s1[0], s1[1]) if e1 == 0 else (s1[2], s1[3])
                        if ang < 15.0 and l2 >= 0.05 and l1 >= 0.10:
                            o2x, o2y = (s2[2], s2[3]) if e2 == 0 else (s2[0], s2[1])
                            o1x, o1y = (s1[2], s1[3]) if e1 == 0 else (s1[0], s1[1])
                            if math.hypot(o1x - o2x, o1y - o2y) >= 0.05:
                                if e1 == 0:
                                    s1[0], s1[1] = o2x, o2y
                                else:
                                    s1[2], s1[3] = o2x, o2y
                                fixed_any = True
                                break
                        cos_a = max(0.0, math.cos(math.radians(ang)))
                        sin_a = math.sin(math.radians(ang))
                        if cos_a > 0.05 and sin_a > 0.05:
                            # Orthogonal foot P on s1 from Q on s2 -> exact 90.0 deg T-junction (>= 85 deg)
                            q = min(l2, (l1 - 0.08) / cos_a)
                            if l2 - q < 0.06:
                                q = l2
                            d = q * cos_a
                            bridge = q * sin_a
                            if d >= 0.06 and l1 - d >= 0.06 and bridge >= 0.06:
                                px_, py_ = round(cx + vx1 / l1 * d, 4), round(cy + vy1 / l1 * d, 4)
                                old_ex, old_ey = (s1[2], s1[3]) if e1 == 0 else (s1[0], s1[1])
                                if e1 == 0:
                                    s1[2], s1[3] = px_, py_
                                else:
                                    s1[0], s1[1] = px_, py_
                                used_segs.append([px_, py_, old_ex, old_ey, lay, nid, s1[6]])
                                if q < l2 - 0.06:
                                    qx_, qy_ = round(cx + vx2 / l2 * q, 4), round(cy + vy2 / l2 * q, 4)
                                    old_s2x, old_s2y = (s2[2], s2[3]) if e2 == 0 else (s2[0], s2[1])
                                    if e2 == 0:
                                        s2[2], s2[3] = qx_, qy_
                                    else:
                                        s2[0], s2[1] = qx_, qy_
                                    used_segs.append([qx_, qy_, old_s2x, old_s2y, lay, nid, s2[6]])
                                else:
                                    qx_, qy_ = (s2[2], s2[3]) if e2 == 0 else (s2[0], s2[1])
                                    used_segs.pop(i2)
                                used_segs.append([px_, py_, qx_, qy_, lay, nid, s1[6]])
                                fixed_any = True
                                break
                    if not fixed_any and ang < 85.0:
                        if l1 < l2:
                            i1, e1, vx1, vy1, l1, i2, e2, vx2, vy2, l2 = i2, e2, vx2, vy2, l2, i1, e1, vx1, vy1, l1
                        s1, s2 = used_segs[i1], used_segs[i2]
                        cx, cy = (s1[0], s1[1]) if e1 == 0 else (s1[2], s1[3])
                        # Micro-jog collapse: absorb short (<= 0.40 mm) hop to unprotected deg-2 vertex
                        mj_repaired = False
                        for s_can, e_can, l_can in ((s2, e2, l2), (s1, e1, l1)):
                            if l_can > 0.40:
                                continue
                            qx_m = s_can[2] if e_can == 0 else s_can[0]
                            qy_m = s_can[3] if e_can == 0 else s_can[1]
                            p_q = (round(qx_m * 100), round(qy_m * 100))
                            if p_q in protected_centers:
                                continue
                            kq = (nid, lay, p_q[0], p_q[1])
                            q_inc = adj.get(kq, ())
                            if len(q_inc) != 2:
                                continue
                            i_nxt, e_nxt, _, _ = q_inc[1] if used_segs[q_inc[0][0]] is s_can else q_inc[0]
                            s_nxt = used_segs[i_nxt]
                            if s_nxt is s_can:
                                continue
                            rx_m = s_nxt[2] if e_nxt == 0 else s_nxt[0]
                            ry_m = s_nxt[3] if e_nxt == 0 else s_nxt[1]
                            if math.hypot(rx_m - cx, ry_m - cy) < 0.06:
                                continue
                            # Check angles at (cx, cy)
                            nv_c = (rx_m - cx, ry_m - cy)
                            c_vecs = [nv_c]
                            ok_mj = True
                            for i_o, e_o, _, _ in inc:
                                so = used_segs[i_o]
                                if so is s_can:
                                    continue
                                ox_o = so[2] if e_o == 0 else so[0]
                                oy_o = so[3] if e_o == 0 else so[1]
                                ov = (ox_o - cx, oy_o - cy)
                                if math.hypot(*ov) < 1e-6:
                                    ok_mj = False
                                    break
                                c_vecs.append(ov)
                            if ok_mj:
                                for va_i in range(len(c_vecs)):
                                    for vb_i in range(va_i + 1, len(c_vecs)):
                                        ax_v, ay_v = c_vecs[va_i]
                                        bx_v, by_v = c_vecs[vb_i]
                                        ca = (ax_v * bx_v + ay_v * by_v) / (math.hypot(ax_v, ay_v) * math.hypot(bx_v, by_v))
                                        if math.degrees(math.acos(max(-1.0, min(1.0, ca)))) < 86.0:
                                            ok_mj = False
                                            break
                                    if not ok_mj:
                                        break
                            # Check angles at (rx_m, ry_m)
                            if ok_mj:
                                kr = (nid, lay, round(rx_m * 100), round(ry_m * 100))
                                r_vecs = [(cx - rx_m, cy - ry_m)]
                                for i_r, e_r, _, _ in adj.get(kr, ()):
                                    sr = used_segs[i_r]
                                    if sr is s_nxt:
                                        continue
                                    ox_r = sr[2] if e_r == 0 else sr[0]
                                    oy_r = sr[3] if e_r == 0 else sr[1]
                                    ov = (ox_r - rx_m, oy_r - ry_m)
                                    if math.hypot(*ov) < 1e-6:
                                        ok_mj = False
                                        break
                                    r_vecs.append(ov)
                                if ok_mj:
                                    for va_i in range(len(r_vecs)):
                                        for vb_i in range(va_i + 1, len(r_vecs)):
                                            ax_v, ay_v = r_vecs[va_i]
                                            bx_v, by_v = r_vecs[vb_i]
                                            ca = (ax_v * bx_v + ay_v * by_v) / (math.hypot(ax_v, ay_v) * math.hypot(bx_v, by_v))
                                            if math.degrees(math.acos(max(-1.0, min(1.0, ca)))) < 86.0:
                                                ok_mj = False
                                                break
                                        if not ok_mj:
                                            break
                            if ok_mj:
                                s_nxt[0], s_nxt[1], s_nxt[2], s_nxt[3] = cx, cy, rx_m, ry_m
                                used_segs.remove(s_can)
                                fixed_any = True
                                mj_repaired = True
                                break
                        if mj_repaired:
                            break
                    if not fixed_any and (_px, _py) not in protected_centers and ang < 85.0:
                        if l1 < l2:
                            i1, e1, vx1, vy1, l1, i2, e2, vx2, vy2, l2 = i2, e2, vx2, vy2, l2, i1, e1, vx1, vy1, l1
                        s1, s2 = used_segs[i1], used_segs[i2]
                        cx, cy = (s1[0], s1[1]) if e1 == 0 else (s1[2], s1[3])
                        cos_a = max(0.0, math.cos(math.radians(ang)))
                        sin_a = math.sin(math.radians(ang))
                        # Repair A: Collapse short (<0.16mm) stub into leaf endpoint P if all angles at P stay >= 86 deg
                        if True:
                            repaired = False
                            for s_can, e_can, l_can in ((s2, e2, l2), (s1, e1, l1)):
                                if l_can > 0.16:
                                    continue
                                px_leaf = s_can[2] if e_can == 0 else s_can[0]
                                py_leaf = s_can[3] if e_can == 0 else s_can[1]
                                k_leaf = (nid, lay, round(px_leaf * 100), round(py_leaf * 100))
                                if len(adj.get(k_leaf, ())) != 1:
                                    continue
                                new_vecs = []
                                ok_ang = True
                                for i_o, e_o, _, _ in inc:
                                    so = used_segs[i_o]
                                    if so is s_can:
                                        continue
                                    ox_o = so[2] if e_o == 0 else so[0]
                                    oy_o = so[3] if e_o == 0 else so[1]
                                    vx_n, vy_n = ox_o - px_leaf, oy_o - py_leaf
                                    if math.hypot(vx_n, vy_n) < 0.06:
                                        ok_ang = False
                                        break
                                    new_vecs.append((vx_n, vy_n))
                                if not ok_ang or len(new_vecs) < 2:
                                    continue
                                for va_i in range(len(new_vecs)):
                                    for vb_i in range(va_i + 1, len(new_vecs)):
                                        ax_v, ay_v = new_vecs[va_i]
                                        bx_v, by_v = new_vecs[vb_i]
                                        ca = (ax_v * bx_v + ay_v * by_v) / (math.hypot(ax_v, ay_v) * math.hypot(bx_v, by_v))
                                        if math.degrees(math.acos(max(-1.0, min(1.0, ca)))) < 86.0:
                                            ok_ang = False
                                            break
                                    if not ok_ang:
                                        break
                                if ok_ang:
                                    for i_o, e_o, _, _ in inc:
                                        so = used_segs[i_o]
                                        if so is s_can:
                                            continue
                                        if e_o == 0:
                                            so[0], so[1] = px_leaf, py_leaf
                                        else:
                                            so[2], so[3] = px_leaf, py_leaf
                                    used_segs.remove(s_can)
                                    fixed_any = True
                                    repaired = True
                                    break
                            if repaired:
                                break
                            # Repair B: T-foot onto straight line through C with minimal shift when 0 < d < 0.06
                            if cos_a > 0.05 and sin_a > 0.05 and l2 <= 0.18:
                                d_foot = l2 * cos_a
                                bridge_f = l2 * sin_a
                                if 0.0 < d_foot < 0.06 and bridge_f >= 0.055 and l1 - d_foot >= 0.06:
                                    ux, uy = vx1 / l1, vy1 / l1
                                    opp_match = None
                                    for i_o, e_o, vx_o, vy_o in inc:
                                        if i_o in (i1, i2):
                                            continue
                                        lo = math.hypot(vx_o, vy_o)
                                        if lo >= 0.08 and (vx_o * ux + vy_o * uy) / lo < -0.999:
                                            opp_match = (i_o, e_o, lo)
                                            break
                                    if opp_match is not None:
                                        shift = max(0.0, 0.056 - d_foot)
                                        if opp_match[2] - shift >= 0.06:
                                            cx_n = round(cx - ux * shift, 4)
                                            cy_n = round(cy - uy * shift, 4)
                                            fx_p = round(cx + ux * d_foot, 4)
                                            fy_p = round(cy + uy * d_foot, 4)
                                            other_ok = True
                                            n_vecs = [(fx_p - cx_n, fy_p - cy_n)]
                                            for i_o, e_o, _, _ in inc:
                                                if i_o in (i1, i2):
                                                    continue
                                                so = used_segs[i_o]
                                                ox_o = so[2] if e_o == 0 else so[0]
                                                oy_o = so[3] if e_o == 0 else so[1]
                                                vx_n, vy_n = ox_o - cx_n, oy_o - cy_n
                                                if math.hypot(vx_n, vy_n) < 0.055:
                                                    other_ok = False
                                                    break
                                                n_vecs.append((vx_n, vy_n))
                                            if other_ok:
                                                for va_i in range(len(n_vecs)):
                                                    for vb_i in range(va_i + 1, len(n_vecs)):
                                                        ax_v, ay_v = n_vecs[va_i]
                                                        bx_v, by_v = n_vecs[vb_i]
                                                        ca = (ax_v * bx_v + ay_v * by_v) / (math.hypot(ax_v, ay_v) * math.hypot(bx_v, by_v))
                                                        if math.degrees(math.acos(max(-1.0, min(1.0, ca)))) < 86.0:
                                                            other_ok = False
                                                            break
                                                    if not other_ok:
                                                        break
                                            if other_ok:
                                                o1x_s, o1y_s = (s1[2], s1[3]) if e1 == 0 else (s1[0], s1[1])
                                                o2x_s, o2y_s = (s2[2], s2[3]) if e2 == 0 else (s2[0], s2[1])
                                                for i_o, e_o, _, _ in inc:
                                                    if i_o in (i1, i2):
                                                        continue
                                                    so = used_segs[i_o]
                                                    if e_o == 0:
                                                        so[0], so[1] = cx_n, cy_n
                                                    else:
                                                        so[2], so[3] = cx_n, cy_n
                                                if e1 == 0:
                                                    s1[0], s1[1], s1[2], s1[3] = cx_n, cy_n, fx_p, fy_p
                                                else:
                                                    s1[2], s1[3], s1[0], s1[1] = cx_n, cy_n, fx_p, fy_p
                                                used_segs.append([fx_p, fy_p, o1x_s, o1y_s, lay, nid, s1[6]])
                                                if e2 == 0:
                                                    s2[0], s2[1], s2[2], s2[3] = fx_p, fy_p, o2x_s, o2y_s
                                                else:
                                                    s2[2], s2[3], s2[0], s2[1] = fx_p, fy_p, o2x_s, o2y_s
                                                fixed_any = True
                                                break
                if fixed_any:
                    break
            if fixed_any:
                break
        if not fixed_any:
            break

    extra: list[str] = []
    for x1, y1, x2, y2, lay, nid, rw in used_segs:
        if math.hypot(x2 - x1, y2 - y1) < 1e-4:
            continue
        extra.append(
            f'(segment (start {x1:.4f} {y1:.4f}) (end {x2:.4f} {y2:.4f}) (width {rw:.4f}) (layer "{lay}") (net {nid}))'
        )
    for vx, vy, nid in used_vias:
        extra.append(
            f'(via (at {vx:.4f} {vy:.4f}) (size {via_size}) (drill {via_drill}) (layers "{layers[0]}" "{layers[-1]}") (net {nid}))'
        )
    insert_pos = len(ast) - 1 if ast and isinstance(ast[-1], list) and ast[-1] and ast[-1][0] == "embedded_fonts" else len(ast)
    for off, raw in enumerate(extra):
        ast.insert(insert_pos + off, _sexp.parse_sexp(raw))
    pcb_path.write_text(_sexp.dump_sexp(ast) + "\n", encoding="utf-8")
    return {"segments": len(used_segs), "vias": len(used_vias)}


def _extract_netclasses_from_dru(text: str) -> set[str]:
    return set(re.findall(r"NetClass\s*[!=]=\s*'([^']+)'", text))


def _minimal_clean_contract(
    *,
    project: str = "e2e_board",
    layers: int = 2,
    layer: str = "F.Cu",
    netclasses: dict[str, list[str]] | None = None,
) -> dict:
    return {
        "project": project,
        "board": {"width_mm": 70.0, "height_mm": 50.0, "layers": layers, "outline": "rect"},
        "netclasses": netclasses if netclasses is not None else {"POWER": ["GND", "+3V3"]},
        "components": [
            {
                "ref": "R1",
                "value": "10k",
                "footprint": "Resistor_SMD:R_1206_3216Metric",
                "x_mm": 25.0,
                "y_mm": 25.0,
                "layer": layer,
                "pins": {"1": "+3V3", "2": "GND"},
            },
            {
                "ref": "J1",
                "value": "HDR_2",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
                "x_mm": 50.0,
                "y_mm": 25.0,
                "layer": layer,
                "pins": {"1": "+3V3", "2": "GND"},
                "locked": True,
            },
        ],
    }
