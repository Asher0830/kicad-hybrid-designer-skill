#!/usr/bin/env python3
"""Microstrip / CBCPWG / differential impedance (with solder mask) & IPC-2221 calculator (stdlib only)."""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
RESOURCES_DIR = SCRIPT_DIR.parent / "resources"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._sexp import dump_sexp_all, parse_sexp_all
else:
    from _sexp import dump_sexp_all, parse_sexp_all

_ETA0 = 376.730313668
_C0 = 299_792_458.0
_EPS0 = 1.0 / (_ETA0 * _C0)
_INV_SQRT2 = 1.0 / math.sqrt(2.0)

STACKUPS = {
    "jlc-6l-3313": {
        "description": "JLCPCB 6-Layer JLC06161H-3313 (L1-L2 0.0994 mm, Er=4.1, 1oz outer / 0.5oz inner)",
        "er": 4.10,
        "h_mm": 0.0994,
        "t_mm": 0.035,
        "layers": 6,
        "inner_copper_oz": 0.5,
        "core_l2_l3_mm": 0.55,
        "prepreg_l3_l4_mm": 0.1164,
    },
    "jlc-6l-2116": {
        "description": "JLCPCB 6-Layer JLC06161H-2116 (L1-L2 0.1088 mm, Er=4.16, 1oz outer / 0.5oz inner)",
        "er": 4.16,
        "h_mm": 0.1088,
        "t_mm": 0.035,
        "layers": 6,
        "inner_copper_oz": 0.5,
        "core_l2_l3_mm": 0.55,
        "prepreg_l3_l4_mm": 0.1164,
    },
    "jlc-6l-7628": {
        "description": "JLCPCB 6-Layer JLC06161H-7628 (L1-L2 0.2104 mm, Er=4.4, 1oz outer / 0.5oz inner)",
        "er": 4.40,
        "h_mm": 0.2104,
        "t_mm": 0.035,
        "layers": 6,
        "inner_copper_oz": 0.5,
        "core_l2_l3_mm": 0.45,
        "prepreg_l3_l4_mm": 0.2104,
    },
    "jlc-4l-3313": {
        "description": "JLCPCB 4-Layer JLC04161H-3313 (L1-L2 0.0994 mm, Er=4.1, 1oz outer)",
        "er": 4.10,
        "h_mm": 0.0994,
        "t_mm": 0.035,
    },
    "jlc-4l-2116": {
        "description": "JLCPCB 4-Layer JLC04161H-2116 (L1-L2 0.1088 mm, Er=4.16, 1oz outer / 0.5oz inner)",
        "er": 4.16,
        "h_mm": 0.1088,
        "t_mm": 0.035,
        "layers": 4,
        "inner_copper_oz": 0.5,
    },
    "jlc-4l-7628": {
        "description": "JLCPCB 4-Layer JLC04161H-7628 (L1-L2 0.2104 mm, Er=4.4, 1oz outer)",
        "er": 4.40,
        "h_mm": 0.2104,
        "t_mm": 0.035,
    },
    "jlc-2l-1.6": {
        "description": "JLCPCB Standard 2-Layer 1.6 mm FR4 (L1-L2 1.53 mm, Er=4.5, 1oz outer)",
        "er": 4.50,
        "h_mm": 1.53,
        "t_mm": 0.035,
    },
    "jlc-2l-0.8": {
        "description": "JLCPCB Thin 2-Layer 0.8 mm FR4 (L1-L2 0.73 mm, Er=4.5, 1oz outer)",
        "er": 4.50,
        "h_mm": 0.73,
        "t_mm": 0.035,
    },
}


def load_custom_stackups(stackups_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load optional custom stackup definitions from `resources/stackups/*.json`."""
    target_dir = stackups_dir if stackups_dir is not None else (RESOURCES_DIR / "stackups")
    loaded: dict[str, dict[str, Any]] = {}
    if not target_dir.is_dir():
        return loaded
    for jpath in sorted(target_dir.glob("*.json")):
        try:
            data = json.loads(jpath.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if all(isinstance(data.get(k), (int, float)) and not isinstance(data.get(k), bool) for k in ("er", "h_mm", "t_mm")):
            name = str(data.get("name") or jpath.stem).strip()
            if name:
                entry = dict(data)
                entry.setdefault("description", f"Custom stackup ({name})")
                loaded[name] = entry
    return loaded


def get_available_stackups(stackups_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Return built-in STACKUPS merged with optional custom JSON stackups."""
    merged = {k: dict(v) for k, v in STACKUPS.items()}
    merged.update(load_custom_stackups(stackups_dir))
    return merged


_MODE_TO_DRU_TEMPLATE: dict[str, str | None] = {
    "diy-water-wash": "diy_water_wash.kicad_dru",
    "jlcpcb": None,
    "jlcpcb-2l": None,
    "jlcpcb-4l-highspeed": "high_speed_4layer.kicad_dru",
    "jlcpcb-6l-highspeed": "high_speed_4layer.kicad_dru",
    "power-motor-emc": "power_motor_emc.kicad_dru",
    "rf-50ohm": "rf_50ohm.kicad_dru",
    "high-voltage": "high_voltage_creepage.kicad_dru",
}

FAB_DESIGN_RULES: dict[str, dict[str, float]] = {
    "jlcpcb-4l-highspeed": {
        "min_through_hole_diameter": 0.2,
        "min_track_width": 0.12,
        "min_via_diameter": 0.45,
        "min_via_annular_width": 0.1,
    },
    "jlcpcb-6l-highspeed": {
        "min_through_hole_diameter": 0.15,
        "min_track_width": 0.12,
        "min_via_diameter": 0.35,
        "min_via_annular_width": 0.1,
    },
    "rf-50ohm": {
        "min_through_hole_diameter": 0.2,
        "min_track_width": 0.12,
        "min_via_diameter": 0.45,
        "min_via_annular_width": 0.1,
    },
    "high-voltage": {
        "min_through_hole_diameter": 0.2,
        "min_track_width": 0.127,
        "min_via_diameter": 0.45,
        "min_via_annular_width": 0.1,
    },
    "jlcpcb": {
        "min_through_hole_diameter": 0.2,
        "min_track_width": 0.127,
        "min_via_diameter": 0.45,
        "min_via_annular_width": 0.1,
    },
    "jlcpcb-2l": {
        "min_through_hole_diameter": 0.2,
        "min_track_width": 0.127,
        "min_via_diameter": 0.45,
        "min_via_annular_width": 0.1,
    },
    "power-motor-emc": {
        "min_through_hole_diameter": 0.2,
        "min_track_width": 0.127,
        "min_via_diameter": 0.45,
        "min_via_annular_width": 0.1,
    },
    "diy-water-wash": {
        "min_through_hole_diameter": 0.6,
        "min_track_width": 0.8,
        "min_via_diameter": 1.6,
        "min_via_annular_width": 0.3,
    },
}


def get_board_design_rules(fab_mode: str | None) -> dict[str, float]:
    """Return KiCad .kicad_pro board.design_settings.rules floor values for `fab_mode`."""
    key = str(fab_mode or "jlcpcb-2l").strip().lower()
    return dict(FAB_DESIGN_RULES.get(key, FAB_DESIGN_RULES["jlcpcb-2l"]))


def _require_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


def _validate_stackup_params(
    w_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> tuple[float, float, float, float, float, float]:
    w = _require_finite("w_mm", w_mm)
    h = _require_finite("h_mm", h_mm)
    t = _require_finite("t_mm", t_mm)
    e_r = _require_finite("er", er)
    t_sm = _require_finite("t_sm_mm", t_sm_mm)
    e_sm = _require_finite("er_sm", er_sm)
    if w <= 0.0:
        raise ValueError(f"w_mm must be > 0, got {w_mm}")
    if h <= 0.0:
        raise ValueError(f"h_mm must be > 0, got {h_mm}")
    if t < 0.0:
        raise ValueError(f"t_mm must be >= 0, got {t_mm}")
    if e_r < 1.0:
        raise ValueError(f"er must be >= 1.0, got {er}")
    if t_sm < 0.0:
        raise ValueError(f"t_sm_mm must be >= 0, got {t_sm_mm}")
    if e_sm < 1.0:
        raise ValueError(f"er_sm must be >= 1.0, got {er_sm}")
    return w, h, t, e_r, t_sm, e_sm


def _hammerstad_jensen(w_mm: float, h_mm: float, t_mm: float, er: float) -> tuple[float, float]:
    """Uncoated Hammerstad-Jensen (1980) microstrip impedance and effective permittivity."""
    u = max(w_mm / h_mm, 1e-4)
    if t_mm > 0.0:
        th = t_mm / h_mm
        coth_arg = math.sqrt(6.517 * u)
        coth_val = math.cosh(coth_arg) / max(math.sinh(coth_arg), 1e-12)
        u1 = u + (th / math.pi) * math.log(1.0 + (4.0 * math.e) / (th * coth_val * coth_val))
        ur = u + ((u1 - u) / 2.0) * (1.0 + 1.0 / math.cosh(math.sqrt(max(er - 1.0, 0.0))))
    else:
        ur = u

    a = (
        1.0
        + (1.0 / 49.0) * math.log((ur**4 + (ur / 52.0) ** 2) / (ur**4 + 0.432))
        + (1.0 / 18.7) * math.log(1.0 + (ur / 18.1) ** 3)
    )
    b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    eeff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (1.0 + 10.0 / ur) ** (-a * b)

    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / ur) ** 0.7528))
    z0 = (_ETA0 / (2.0 * math.pi * math.sqrt(eeff))) * math.log(f_u / ur + math.sqrt(1.0 + (2.0 / ur) ** 2))
    return z0, eeff


def _microstrip_state(
    w_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> tuple[float, float, float, float]:
    """Return (z0, eeff, c0_pul, c_pul) for microstrip with optional conformal solder mask."""
    w, h, t, e_r, t_sm, e_sm = _validate_stackup_params(w_mm, h_mm, t_mm, er, t_sm_mm, er_sm)
    z0_bare, _ = _hammerstad_jensen(w, h, t, e_r)
    z0_air, _ = _hammerstad_jensen(w, h, t, 1.0)
    eeff_bare = (z0_air / z0_bare) ** 2
    c0_ms = 1.0 / (_C0 * z0_air)

    if t_sm <= 0.0 or e_sm <= 1.0:
        return z0_bare, eeff_bare, c0_ms, eeff_bare * c0_ms

    q_air = min(max((e_r - eeff_bare) / (e_r - 1.0), 0.0), 1.0) if e_r > 1.0 else 0.5
    f_sm_ms = 1.0 - math.exp(-t_sm / (0.56 * h))
    eeff_ms = eeff_bare + q_air * f_sm_ms * (e_sm - 1.0)
    z0_ms = z0_air / math.sqrt(eeff_ms)
    return z0_ms, eeff_ms, c0_ms, eeff_ms * c0_ms


def microstrip_z0(
    w_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> float:
    """Hammerstad-Jensen single-ended microstrip impedance (ohms) with optional solder mask."""
    z0, _, _, _ = _microstrip_state(w_mm, h_mm, t_mm, er, t_sm_mm, er_sm)
    return z0


def _elliptic_k_ratio(k: float) -> float:
    """Hilberg (1969) approximation for complete elliptic integral ratio K(k) / K'(k)."""
    k_clamped = min(max(k, 1e-15), 1.0 - 1e-15)
    kp = math.sqrt(max(1.0 - k_clamped * k_clamped, 1e-30))
    if k_clamped <= _INV_SQRT2:
        s = math.sqrt(kp)
        return math.pi / math.log(2.0 * (1.0 + s) / max(1.0 - s, 1e-15))
    s = math.sqrt(k_clamped)
    return math.log(2.0 * (1.0 + s) / max(1.0 - s, 1e-15)) / math.pi


def _safe_tanh(x: float) -> float:
    return 1.0 if x >= 20.0 else math.tanh(x)


def _cpwg_state(
    w_mm: float,
    gap_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> tuple[float, float]:
    """Bottom-ground-screened Wadell/Hilberg CBCPWG (z0, eeff) with solder-mask overlay."""
    w, h, t, e_r, t_sm, e_sm = _validate_stackup_params(w_mm, h_mm, t_mm, er, t_sm_mm, er_sm)
    g = _require_finite("gap_mm", gap_mm)
    if g <= 0.0:
        raise ValueError(f"gap_mm must be > 0, got {gap_mm}")

    z0_ms, eeff_ms, c0_ms, c_ms = _microstrip_state(w, h, t, e_r, t_sm, e_sm)

    # Lower-half-plane (substrate) coplanar excess modulus
    k_ms = _safe_tanh(math.pi * w / (4.0 * h))
    denom_1 = _safe_tanh(math.pi * (w + 2.0 * g) / (4.0 * h))
    k1 = min(k_ms / max(denom_1, 1e-15), 1.0 - 1e-15)
    delta_r1 = max(_elliptic_k_ratio(k1) - _elliptic_k_ratio(k_ms), 0.0)

    # Upper-half-plane (air/mask) coplanar modulus screened by bottom ground image plane (2h)
    k0_ms = _safe_tanh(math.pi * w / (8.0 * h))
    denom_0 = _safe_tanh(math.pi * (w + 2.0 * g) / (8.0 * h))
    k0_scr = min(k0_ms / max(denom_0, 1e-15), 1.0 - 1e-15)
    delta_r0 = max(_elliptic_k_ratio(k0_scr) - _elliptic_k_ratio(k0_ms), 0.0)

    # Direct copper sidewall capacitance in the coplanar gap
    c_wall_air = 2.0 * _EPS0 * (t / g) * math.exp(-g / (4.0 * h)) if t > 0.0 else 0.0

    c0_cpwg = c0_ms + 2.0 * _EPS0 * (delta_r0 + delta_r1) + c_wall_air

    if t_sm > 0.0 and e_sm > 1.0:
        f_sm_slot = 1.0 - math.exp(-t_sm / max(0.56 * min(g, h), 1e-6))
        f_sm_wall = 1.0 - math.exp(-t_sm / max(t, 0.015))
        er_slot = 1.0 + f_sm_slot * (e_sm - 1.0)
        er_wall = 1.0 + f_sm_wall * (e_sm - 1.0)
    else:
        er_slot = 1.0
        er_wall = 1.0

    c_cpwg = c_ms + 2.0 * _EPS0 * (er_slot * delta_r0 + e_r * delta_r1) + er_wall * c_wall_air
    if c0_cpwg == c0_ms and c_cpwg == c_ms:
        return z0_ms, eeff_ms
    eeff_cpwg = c_cpwg / c0_cpwg
    z0_cpwg = min(1.0 / (_C0 * math.sqrt(c0_cpwg * c_cpwg)), z0_ms)
    return z0_cpwg, eeff_cpwg


def cpwg_z0(
    w_mm: float,
    gap_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> float:
    """Conductor-backed coplanar waveguide (CBCPWG) impedance (ohms) with optional solder mask."""
    z0, _ = _cpwg_state(w_mm, gap_mm, h_mm, t_mm, er, t_sm_mm, er_sm)
    return z0


def _edge_coupled_state(
    w_mm: float,
    gap_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    mode: str = "microstrip",
    coplanar_gap_mm: float = 0.2,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> tuple[float, float]:
    """Edge-coupled differential impedance (ohms) and baseline eeff for microstrip or CBCPWG."""
    g_pair = _require_finite("gap_mm", gap_mm)
    if g_pair <= 0.0:
        raise ValueError(f"gap_mm must be > 0, got {gap_mm}")
    g_cpw = _require_finite("coplanar_gap_mm", coplanar_gap_mm)
    if g_cpw <= 0.0:
        raise ValueError(f"coplanar_gap_mm must be > 0, got {coplanar_gap_mm}")

    if mode == "microstrip":
        z0, eeff, _, _ = _microstrip_state(w_mm, h_mm, t_mm, er, t_sm_mm, er_sm)
    elif mode == "cpwg":
        z0, eeff = _cpwg_state(w_mm, g_cpw, h_mm, t_mm, er, t_sm_mm, er_sm)
    else:
        raise ValueError(f"mode must be 'microstrip' or 'cpwg', got {mode!r}")

    zdiff = 2.0 * z0 * (1.0 - 0.48 * math.exp(-0.96 * (g_pair / h_mm)))
    return zdiff, eeff


def edge_coupled_zdiff(
    w_mm: float,
    gap_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    mode: str = "microstrip",
    coplanar_gap_mm: float = 0.2,
    t_sm_mm: float = 0.0,
    er_sm: float = 3.5,
) -> float:
    """Edge-coupled differential impedance (ohms) in microstrip or CBCPWG mode."""
    zdiff, _ = _edge_coupled_state(
        w_mm,
        gap_mm,
        h_mm,
        t_mm,
        er,
        mode=mode,
        coplanar_gap_mm=coplanar_gap_mm,
        t_sm_mm=t_sm_mm,
        er_sm=er_sm,
    )
    return zdiff


def solve_width_for_impedance(target_ohm: float, eval_fn, w_min: float = 0.05, w_max: float = 10.0) -> float:
    """Monotonic bisection solver for trace width (wider trace -> lower Z)."""
    tgt = _require_finite("target_ohm", target_ohm)
    lo = _require_finite("w_min", w_min)
    hi = _require_finite("w_max", w_max)
    if tgt <= 0.0:
        raise ValueError(f"target_ohm must be > 0, got {target_ohm}")
    if lo <= 0.0:
        raise ValueError(f"w_min must be > 0, got {w_min}")
    if hi <= lo:
        raise ValueError(f"w_max ({w_max}) must be > w_min ({w_min})")

    if eval_fn(lo) < tgt:
        return lo
    if eval_fn(hi) > tgt:
        return hi
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if eval_fn(mid) > tgt:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def ipc2221_width_mm(current_a: float, temp_rise_c: float, copper_oz: float, internal: bool = False) -> float:
    """IPC-2221 trace width (mm) for given DC current and allowable temperature rise."""
    cur = _require_finite("current_a", current_a)
    dT = _require_finite("temp_rise_c", temp_rise_c)
    oz = _require_finite("copper_oz", copper_oz)
    if cur <= 0.0:
        raise ValueError(f"current_a must be > 0, got {current_a}")
    if dT <= 0.0:
        raise ValueError(f"temp_rise_c must be > 0, got {temp_rise_c}")
    if oz <= 0.0:
        raise ValueError(f"copper_oz must be > 0, got {copper_oz}")

    k = 0.024 if internal else 0.048
    area_mil2 = (cur / (k * (dT**0.44))) ** (1.0 / 0.725)
    thickness_mil = oz * 1.378
    width_mil = area_mil2 / thickness_mil
    return width_mil * 0.0254


def _compute_power_metrics(current_a, temp_rise_c, copper_oz, preset):
    w_pwr_ext = ipc2221_width_mm(current_a, temp_rise_c, copper_oz, internal=False)
    w_pwr_int = ipc2221_width_mm(current_a, temp_rise_c, copper_oz, internal=True)
    inner_oz = float(preset.get("inner_copper_oz") or copper_oz)
    w_pwr_int_inner = ipc2221_width_mm(current_a, temp_rise_c, inner_oz, internal=True)
    return w_pwr_ext, w_pwr_int, inner_oz, w_pwr_int_inner

def _solve_trace_widths(mode, g_cpw, g_diff, eff_h, eff_t, eff_er, solder_mask_thickness_mm, solder_mask_er, z0_tgt, zdiff_tgt):
    if mode == "cpwg":
        se_eval = lambda w: cpwg_z0(w, g_cpw, eff_h, eff_t, eff_er, t_sm_mm=solder_mask_thickness_mm, er_sm=solder_mask_er)
    elif mode == "microstrip":
        se_eval = lambda w: microstrip_z0(w, eff_h, eff_t, eff_er, t_sm_mm=solder_mask_thickness_mm, er_sm=solder_mask_er)
    else:
        raise ValueError(f"mode must be 'microstrip' or 'cpwg', got {mode!r}")

    diff_eval = lambda w: edge_coupled_zdiff(
        w,
        g_diff,
        eff_h,
        eff_t,
        eff_er,
        mode=mode,
        coplanar_gap_mm=g_cpw,
        t_sm_mm=solder_mask_thickness_mm,
        er_sm=solder_mask_er,
    )

    w_se = solve_width_for_impedance(z0_tgt, se_eval, w_min=0.01, w_max=25.0)
    w_diff = solve_width_for_impedance(zdiff_tgt, diff_eval, w_min=0.01, w_max=25.0)

    if mode == "cpwg":
        z0_actual, eeff_se = _cpwg_state(w_se, g_cpw, eff_h, eff_t, eff_er, t_sm_mm=solder_mask_thickness_mm, er_sm=solder_mask_er)
    else:
        z0_actual, eeff_se, _, _ = _microstrip_state(w_se, eff_h, eff_t, eff_er, t_sm_mm=solder_mask_thickness_mm, er_sm=solder_mask_er)

    zdiff_actual, eeff_diff = _edge_coupled_state(
        w_diff,
        g_diff,
        eff_h,
        eff_t,
        eff_er,
        mode=mode,
        coplanar_gap_mm=g_cpw,
        t_sm_mm=solder_mask_thickness_mm,
        er_sm=solder_mask_er,
    )
    return w_se, w_diff, z0_actual, zdiff_actual, eeff_se, eeff_diff

def compute_impedance_summary(
    *,
    stackup: str = "jlc-4l-3313",
    er: float | None = None,
    h_mm: float | None = None,
    t_mm: float | None = None,
    mode: str = "microstrip",
    coplanar_gap_mm: float = 0.2,
    solder_mask_thickness_mm: float = 0.025,
    solder_mask_er: float = 3.5,
    z0_ohm: float = 50.0,
    zdiff_ohm: float = 90.0,
    gap_mm: float = 0.15,
    current_a: float = 3.0,
    temp_rise_c: float = 20.0,
    copper_oz: float = 1.0,
) -> dict[str, Any]:
    """Compute single-ended, differential, and IPC-2221 trace widths for a stackup."""
    avail = get_available_stackups()
    if stackup not in avail:
        raise ValueError(f"Unknown stackup {stackup!r}; valid: {', '.join(sorted(avail))}")
    preset = avail[stackup]
    eff_er = er if er is not None else preset["er"]
    eff_h = h_mm if h_mm is not None else preset["h_mm"]
    eff_t = t_mm if t_mm is not None else preset["t_mm"]

    _validate_stackup_params(
        1.0,
        eff_h,
        eff_t,
        eff_er,
        t_sm_mm=solder_mask_thickness_mm,
        er_sm=solder_mask_er,
    )
    g_cpw = _require_finite("coplanar_gap_mm", coplanar_gap_mm)
    if g_cpw <= 0.0:
        raise ValueError(f"coplanar_gap_mm must be > 0, got {coplanar_gap_mm}")
    g_diff = _require_finite("gap_mm", gap_mm)
    if g_diff <= 0.0:
        raise ValueError(f"gap_mm must be > 0, got {gap_mm}")
    z0_tgt = _require_finite("z0", z0_ohm)
    if z0_tgt <= 0.0:
        raise ValueError(f"z0 must be > 0, got {z0_ohm}")
    zdiff_tgt = _require_finite("zdiff", zdiff_ohm)
    if zdiff_tgt <= 0.0:
        raise ValueError(f"zdiff must be > 0, got {zdiff_ohm}")

    w_pwr_ext, w_pwr_int, inner_oz, w_pwr_int_inner = _compute_power_metrics(current_a, temp_rise_c, copper_oz, preset)

    w_se, w_diff, z0_actual, zdiff_actual, eeff_se, eeff_diff = _solve_trace_widths(
        mode, g_cpw, g_diff, eff_h, eff_t, eff_er, solder_mask_thickness_mm, solder_mask_er, z0_tgt, zdiff_tgt,
    )

    return {
        "stackup": stackup,
        "mode": mode,
        "description": preset["description"],
        "params": {
            "er": eff_er,
            "h_mm": eff_h,
            "t_mm": eff_t,
            "coplanar_gap_mm": g_cpw,
            "solder_mask_thickness_mm": solder_mask_thickness_mm,
            "solder_mask_er": solder_mask_er,
        },
        "single_ended": {
            "target_ohm": z0_tgt,
            "actual_ohm": round(z0_actual, 4),
            "eeff": round(eeff_se, 4),
            "width_mm": round(w_se, 4),
            "clearance_3w_mm": round(max(3.0 * w_se, 0.2), 4),
        },
        "differential_pair": {
            "target_ohm": zdiff_tgt,
            "actual_ohm": round(zdiff_actual, 4),
            "eeff": round(eeff_diff, 4),
            "width_mm": round(w_diff, 4),
            "gap_mm": round(g_diff, 4),
            "clearance_3w_mm": round(max(3.0 * w_diff, 0.2), 4),
        },
        "ipc2221_power": {
            "current_a": current_a,
            "temp_rise_c": temp_rise_c,
            "copper_oz": copper_oz,
            "inner_copper_oz": inner_oz,
            "external_width_mm": round(w_pwr_ext, 4),
            "internal_width_mm": round(w_pwr_int, 4),
            "external_current_density_a_mm2": round(current_a / (w_pwr_ext * copper_oz * 0.035), 2),
            "internal_current_density_a_mm2": round(current_a / (w_pwr_int * copper_oz * 0.035), 2),
            "internal_width_inner_oz_mm": round(w_pwr_int_inner, 4),
            "internal_current_density_inner_oz_a_mm2": round(current_a / (w_pwr_int_inner * inner_oz * 0.035), 2),
        },
    }


def _extract_eth_diff_pairs(
    eth_nets: list[str] | tuple[str, ...] | set[str],
    *,
    allow_hl: bool = False,
) -> dict[str, dict[str, str]]:
    """Pair differential net names into {base: {'P': p_net, 'N': n_net}} for per-pair skew rules."""
    candidates: dict[str, dict[str, str]] = {}
    for name in sorted(str(n) for n in eth_nets if str(n).strip()):
        m = re.match(r"^(.*?)(?:(_)(P|N)|([+-])|(P|N))$", name, re.IGNORECASE)
        if m and m.group(1):
            base = m.group(1)
            pol = (m.group(3) or m.group(4) or m.group(5)).upper()
            pol_norm = "P" if pol in ("P", "+") else "N"
            candidates.setdefault(base, {})[pol_norm] = name
            continue
        if allow_hl:
            mc = re.match(r"^(.*?)(?:(_)(H|L)|(H|L))$", name, re.IGNORECASE)
            if mc and mc.group(1) and (mc.group(2) or "CAN" in mc.group(1).upper()):
                pol = (mc.group(3) or mc.group(4)).upper()
                candidates.setdefault(mc.group(1), {})["P" if pol == "H" else "N"] = name
    return {b: sides for b, sides in sorted(candidates.items()) if "P" in sides and "N" in sides}


def _append_extra_diff_dru_rules(
    lines: list[str],
    *,
    tmds_diff: dict[str, Any] | None = None,
    lvds_diff: dict[str, Any] | None = None,
    can_diff: dict[str, Any] | None = None,
    include_class_skew: bool = True,
) -> None:
    specs = (
        (tmds_diff, "TMDS_DIFF", "Computed TMDS 100-Ohm Differential Pair", 0.15),
        (lvds_diff, "LVDS", "Computed LVDS 100-Ohm Differential Pair", 0.25),
        (can_diff, "CAN_DIFF", "Computed CAN 120-Ohm Differential Pair", 1.0),
    )
    for info, nc_name, title, skew_max in specs:
        if info is None:
            continue
        w_d = info["width_mm"]
        g_d = info["gap_mm"]
        lines.extend(
            [
                f'(rule "{title}"',
                f"  (condition \"A.NetClass == '{nc_name}'\")",
                f"  (constraint track_width (min {w_d:.3f}mm) (opt {w_d:.3f}mm))",
                f"  (constraint diff_pair_gap (min {g_d:.3f}mm) (opt {g_d:.3f}mm))",
            ]
        )
        if include_class_skew:
            lines.append(f"  (constraint skew (max {skew_max:g}mm))")
        lines.extend([")", ""])


def _append_usb_ethernet_rules(lines, dp, w_diff, g_diff, include_class_skew, eth_diff, eth_pairs):
    lines.extend(
        [
            f'(rule "Computed USB {dp["target_ohm"]:g}-Ohm Differential Pair"',
            "  (condition \"A.NetClass == 'USB_DIFF'\")",
            f"  (constraint track_width (min {w_diff:.3f}mm) (opt {w_diff:.3f}mm))",
            f"  (constraint diff_pair_gap (min {g_diff:.3f}mm) (opt {g_diff:.3f}mm))",
        ]
    )
    if include_class_skew:
        lines.append("  (constraint skew (max 1.0mm))")
    lines.extend([")", ""])
    if eth_diff is not None:
        w_eth = eth_diff["width_mm"]
        g_eth = eth_diff["gap_mm"]
        lines.extend(
            [
                '(rule "Computed Ethernet 100-Ohm Differential Pair"',
                "  (condition \"A.NetClass == 'ETH_DIFF'\")",
                f"  (constraint track_width (min {w_eth:.3f}mm) (opt {w_eth:.3f}mm))",
                f"  (constraint diff_pair_gap (min {g_eth:.3f}mm) (opt {g_eth:.3f}mm))",
                ")",
                "",
            ]
        )
        for base, sides in sorted((eth_pairs or {}).items()):
            p_net = sides["P"].replace("'", "\\'")
            n_net = sides["N"].replace("'", "\\'")
            lines.extend(
                [
                    f'(rule "Computed Ethernet Pair {base} Skew"',
                    f'  (condition "A.NetName == \'{p_net}\' || A.NetName == \'{n_net}\'")',
                    "  (constraint skew (max 1.5mm))",
                    ")",
                    "",
                ]
            )


_BGA_FP_HINTS_DRU = ("BGA", "FTG", "FBGA", "TFBGA", "LFBGA", "CSG", "PBGA")


_BGA_COARSE_FP_HINTS = ("FTG", "P1.0", "P1.27")


def _detect_vip_bga_refs(
    contract: dict[str, Any],
    *,
    is_diy: bool,
    board_design_rules: dict[str, float] | None = None,
) -> list[str]:
    if is_diy or int(((contract.get("board") or {}).get("layers")) or 2) < 6:
        return []
    routing = contract.get("routing") or {}
    enable_vip = bool((routing.get("bga") or {}).get("enable_vip") or (routing.get("astar") or {}).get("enable_vip"))
    if not enable_vip:
        return []
    via_cfg = routing.get("via") if isinstance(routing.get("via"), dict) else {}
    eff_via = float(via_cfg.get("size_mm") or (board_design_rules or {}).get("min_via_diameter") or 0.45)
    if eff_via > 0.40:
        return []
    refs: list[str] = []
    seen: set[str] = set()
    for comp in contract.get("components") or ():
        if not isinstance(comp, dict):
            continue
        ref = str(comp.get("ref") or "").strip()
        fp_up = str(comp.get("footprint") or "").upper()
        if any(tok in fp_up for tok in _BGA_COARSE_FP_HINTS):
            continue
        if ref and ref not in seen and len(comp.get("pins") or {}) >= 16 and any(t in fp_up for t in _BGA_FP_HINTS_DRU):
            seen.add(ref)
            refs.append(ref)
    return sorted(refs)


def _build_npth_locating_hole_dru_lines() -> list[str]:
    """Allow standard same-footprint NPTH locating holes (e.g. USB-C 16P) to clear their own pads."""
    return [
        "",
        '(rule "Same-Footprint NPTH Locating Hole Clearance"',
        "  (condition \"A.Type == 'Pad' && B.Type == 'Pad' && (A.Pad_Type == 'NPTH, mechanical' || B.Pad_Type == 'NPTH, mechanical') && A.Parent == B.Parent\")",
        "  (constraint hole_clearance (min 0.15mm))",
        ")",
    ]


def _build_bga_vip_dru_lines(vip_bga_refs: list[str] | None) -> list[str]:
    if not vip_bga_refs:
        return []
    if len(vip_bga_refs) == 1:
        r = vip_bga_refs[0].replace("'", "\\'")
        cy_expr = f"A.intersectsCourtyard('{r}') && B.intersectsCourtyard('{r}')"
    else:
        parts = [f"(A.intersectsCourtyard('{r.replace(chr(39), chr(92) + chr(39))}') && B.intersectsCourtyard('{r.replace(chr(39), chr(92) + chr(39))}'))" for r in vip_bga_refs]
        cy_expr = "(" + " || ".join(parts) + ")"
    return [
        "",
        '(rule "BGA VIPPO Via Escape Clearance"',
        f'  (condition "{cy_expr} && (A.Type == \'Via\' || B.Type == \'Via\')")',
        "  (constraint clearance (min 0.15mm))",
        ")",
    ]


def _build_dru_snippet(
    result: dict[str, Any],
    *,
    include_usb_eth: bool = False,
    eth_diff: dict[str, Any] | None = None,
    eth_pairs: dict[str, dict[str, str]] | None = None,
    all_diff_pairs: list[tuple[str, str, str, float]] | None = None,
    pair_skew_limits: list[tuple[str, str, str, float]] | None = None,
    tmds_diff: dict[str, Any] | None = None,
    lvds_diff: dict[str, Any] | None = None,
    can_diff: dict[str, Any] | None = None,
    vip_bga_refs: list[str] | None = None,
) -> str:
    params = result["params"]
    se = result["single_ended"]
    dp = result["differential_pair"]
    pwr = result["ipc2221_power"]
    cpwg_note = f", cpw_gap={params['coplanar_gap_mm']:g}mm" if result["mode"] == "cpwg" else ""
    w_se = se["width_mm"]
    w_diff = dp["width_mm"]
    g_diff = dp["gap_mm"]
    w_pwr_ext = pwr["external_width_mm"]
    include_class_skew = all_diff_pairs is None

    lines = [
        "(version 1)",
        "",
        (
            f"# Auto-generated by calc_impedance.py ({result['stackup']}, mode={result['mode']}{cpwg_note}, "
            f"t_sm={params['solder_mask_thickness_mm']:g}mm, er_sm={params['solder_mask_er']:g})"
        ),
        f'(rule "Computed {se["target_ohm"]:g}-Ohm Single-Ended"',
        "  (condition \"A.NetClass == 'RF_50'\")",
        f"  (constraint track_width (min {w_se:.3f}mm) (opt {w_se:.3f}mm) (max {w_se * 1.08:.3f}mm))",
        f"  (constraint clearance (min {max(3.0 * w_se, 0.2):.3f}mm))",
        ")",
        "",
        f'(rule "Computed {dp["target_ohm"]:g}-Ohm Differential Pair"',
        "  (condition \"A.NetClass == 'DIFF_PAIR'\")",
        f"  (constraint track_width (min {w_diff:.3f}mm) (opt {w_diff:.3f}mm))",
        f"  (constraint diff_pair_gap (min {g_diff:.3f}mm) (opt {g_diff:.3f}mm))",
    ]
    if include_class_skew:
        lines.append("  (constraint skew (max 0.5mm))")
    lines.extend([")", ""])

    if include_usb_eth:
        _append_usb_ethernet_rules(lines, dp, w_diff, g_diff, include_class_skew, eth_diff, eth_pairs)

    _append_extra_diff_dru_rules(
        lines,
        tmds_diff=tmds_diff,
        lvds_diff=lvds_diff,
        can_diff=can_diff,
        include_class_skew=include_class_skew,
    )

    for base, p_net, n_net, skew_max in (pair_skew_limits or ()):
        p_esc = p_net.replace("'", "\\'")
        n_esc = n_net.replace("'", "\\'")
        lines.extend(
            [
                f'(rule "Computed Diff Pair {base} Skew"',
                f'  (condition "A.NetName == \'{p_esc}\' || A.NetName == \'{n_esc}\'")',
                f"  (constraint skew (max {skew_max:g}mm))",
                ")",
                "",
            ]
        )

    for base, p_net, n_net, intra_gap in (all_diff_pairs or ()):
        p_esc = p_net.replace("'", "\\'")
        n_esc = n_net.replace("'", "\\'")
        lines.extend(
            [
                f'(rule "Computed Diff Pair {base} Intra-Pair Clearance"',
                f'  (condition "(A.NetName == \'{p_esc}\' && B.NetName == \'{n_esc}\') || (A.NetName == \'{n_esc}\' && B.NetName == \'{p_esc}\')")',
                f"  (constraint clearance (min {intra_gap:.3f}mm))",
                ")",
                "",
            ]
        )

    lines.extend(
        [
            f'(rule "Computed IPC-2221 Power ({pwr["current_a"]:g}A)"',
            "  (condition \"A.NetClass == 'POWER'\")",
            f"  (constraint track_width (min {w_pwr_ext:.3f}mm))",
            ")",
        ]
    )
    lines.extend(_build_bga_vip_dru_lines(vip_bga_refs))
    lines.extend(_build_npth_locating_hole_dru_lines())
    if w_pwr_ext > 0.20:
        lines.extend(
            [
                "",
                '(rule "Fine-Pitch Power Pad Neckdown"',
                "  (condition \"A.NetClass == 'POWER' && (A.Layer == 'F.Cu' || A.Layer == 'B.Cu') && A.intersectsCourtyard('*')\")",
                "  (constraint track_width (min 0.20mm))",
                ")",
            ]
        )
    return "\n".join(lines) + "\n"


def merge_dru_texts(base_dru: str | None, generated_dru: str) -> str:
    """Merge a base .kicad_dru template and computed rules into a single (version 1) DRU text."""
    merged_rules: list[list] = []
    rule_index_by_name: dict[str, int] = {}

    for text in (base_dru, generated_dru):
        if not text or not text.strip():
            continue
        forms = parse_sexp_all(text)
        for form in forms:
            if not isinstance(form, list) or not form:
                continue
            if form[0] == "version":
                continue
            if form[0] == "rule" and len(form) >= 2:
                rname = str(form[1])
                if rname in rule_index_by_name:
                    merged_rules[rule_index_by_name[rname]] = form
                else:
                    rule_index_by_name[rname] = len(merged_rules)
                    merged_rules.append(form)
            else:
                merged_rules.append(form)

    # KiCad DRU evaluates rules in file order (later overrides earlier); keep pad fanout & power neckdown exceptions last.
    tail_order = (
        "Fine-Pitch Pad Fanout Clearance",
        "BGA VIPPO Via Escape Clearance",
        "Same-Footprint NPTH Locating Hole Clearance",
        "Fine-Pitch Power Pad Neckdown",
    )
    tail_set = set(tail_order)
    other_rules = [r for r in merged_rules if not (len(r) >= 2 and str(r[1]) in tail_set)]
    tail_rules: list[list] = []
    for tname in tail_order:
        tail_rules.extend(r for r in merged_rules if len(r) >= 2 and str(r[1]) == tname)
    all_forms: list[list] = [["version", 1], *other_rules, *tail_rules]
    return dump_sexp_all(all_forms) + "\n"


def update_kicad_pro_netclasses(
    pro_data: dict[str, Any],
    netclass_settings: dict[str, dict[str, float]],
) -> dict[str, Any]:
    """Non-destructively update .kicad_pro net_settings.classes with computed widths & clearances."""
    out = copy.deepcopy(pro_data)
    net_settings = out.setdefault("net_settings", {})
    net_settings.setdefault("meta", {"version": 3})
    raw_classes = net_settings.get("classes")
    if not isinstance(raw_classes, list):
        raw_classes = [{"name": "Default"}]
        net_settings["classes"] = raw_classes

    by_name: dict[str, dict[str, Any]] = {}
    for entry in raw_classes:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            by_name[entry["name"]] = entry

    if "Default" not in by_name:
        default_entry: dict[str, Any] = {"name": "Default"}
        raw_classes.insert(0, default_entry)
        by_name["Default"] = default_entry
    if "DEFAULT" in netclass_settings:
        def_cfg = netclass_settings["DEFAULT"]
        for field in ("track_width", "clearance"):
            if field in def_cfg:
                by_name["Default"][field] = round(float(def_cfg[field]), 4)

    for nc_name, cfg in netclass_settings.items():
        target = by_name.get(nc_name)
        if target is None:
            target = {"name": nc_name}
            raw_classes.append(target)
            by_name[nc_name] = target
        for field in ("track_width", "clearance", "diff_pair_width", "diff_pair_gap"):
            if field in cfg:
                target[field] = round(float(cfg[field]), 4)
    return out


def update_kicad_pro_design_rules(
    pro_data: dict[str, Any],
    board_rules: dict[str, float],
) -> dict[str, Any]:
    """Non-destructively update .kicad_pro board.design_settings.rules with fab capability floors."""
    out = copy.deepcopy(pro_data)
    board = out.setdefault("board", {})
    design_settings = board.setdefault("design_settings", {})
    design_settings.setdefault("defaults", {"board_outline_line_width": 0.1})
    rules = design_settings.setdefault("rules", {})
    for key, val in board_rules.items():
        rules[key] = round(float(val), 4)
    return out


def update_kicad_pro_power_rail_widths(
    pro_data: dict[str, Any],
    power_rail_widths: dict[str, dict[str, float]],
) -> dict[str, Any]:
    """Non-destructively persist per-rail outer/inner power widths under kicad_hybrid_designer."""
    out = copy.deepcopy(pro_data)
    if power_rail_widths:
        ns = out.setdefault("kicad_hybrid_designer", {})
        if not isinstance(ns, dict):
            ns = {}
            out["kicad_hybrid_designer"] = ns
        ns["power_rail_widths"] = copy.deepcopy(power_rail_widths)
    return out


def compute_rail_power_widths(
    contract: dict[str, Any],
    *,
    stackup_preset: dict[str, Any] | None = None,
) -> dict[str, dict[str, float]]:
    """Compute per-rail outer/inner IPC-2221 trace widths from fab.rail_currents_a and copper weights."""
    fab = contract.get("fab") if isinstance(contract.get("fab"), dict) else {}
    if not fab:
        return {}
    raw_rails = fab.get("rail_currents_a") if isinstance(fab.get("rail_currents_a"), dict) else {}
    has_global = fab.get("power_current_a") is not None
    if not raw_rails and not has_global:
        return {}
    cfg = _resolve_fab_defaults(contract)
    preset = stackup_preset if isinstance(stackup_preset, dict) else get_available_stackups().get(cfg["stackup"])
    outer_oz = float(cfg["copper_oz"])
    inner_raw = fab.get("inner_copper_oz")
    inner_oz = float(inner_raw) if inner_raw is not None else float((preset or {}).get("inner_copper_oz") or outer_oz)
    temp_rise_c = float(cfg["temp_rise_c"])
    default_current_a = float(cfg["current_a"])

    rail_names: set[str] = {str(k).strip() for k in raw_rails.keys() if str(k).strip()}
    nc_map = contract.get("netclasses") if isinstance(contract.get("netclasses"), dict) else {}
    for n in nc_map.get("POWER") or ():
        ns = str(n or "").strip()
        if ns:
            rail_names.add(ns)
    n2c = contract.get("net_to_class") if isinstance(contract.get("net_to_class"), dict) else {}
    for n, c in n2c.items():
        if str(c or "").strip().upper() == "POWER" and str(n or "").strip():
            rail_names.add(str(n).strip())

    out: dict[str, dict[str, float]] = {}
    for rname in sorted(rail_names):
        raw_cur = raw_rails.get(rname, default_current_a if has_global else None)
        if raw_cur is None or isinstance(raw_cur, bool):
            continue
        cur_a = float(raw_cur)
        if not math.isfinite(cur_a) or cur_a <= 0.0:
            continue
        w_out = ipc2221_width_mm(cur_a, temp_rise_c, outer_oz, internal=False)
        w_in = ipc2221_width_mm(cur_a, temp_rise_c, inner_oz, internal=True)
        out[rname] = {
            "current_a": round(cur_a, 4),
            "outer_oz": round(outer_oz, 4),
            "inner_oz": round(inner_oz, 4),
            "temp_rise_c": round(temp_rise_c, 4),
            "outer_width_mm": round(w_out, 4),
            "inner_width_mm": round(w_in, 4),
        }
    return out


def _resolve_fab_defaults(contract: dict[str, Any]) -> dict[str, Any]:
    fab = contract.get("fab") or {}
    board = contract.get("board") or {}
    layers = int(board.get("layers") or 2)
    thickness = float(board.get("thickness_mm") or 1.6)

    raw_mode = fab.get("mode")
    if isinstance(raw_mode, str) and raw_mode.strip():
        fab_mode = raw_mode.strip().lower()
    elif layers == 1:
        fab_mode = "diy-water-wash"
    elif layers == 6:
        fab_mode = "jlcpcb-6l-highspeed"
    elif layers == 4:
        fab_mode = "jlcpcb-4l-highspeed"
    else:
        fab_mode = "jlcpcb-2l"

    raw_stackup = fab.get("stackup")
    if isinstance(raw_stackup, str) and raw_stackup.strip():
        stackup = raw_stackup.strip()
    elif layers == 6 or fab_mode == "jlcpcb-6l-highspeed":
        stackup = "jlc-6l-3313"
    elif layers == 4 or fab_mode == "jlcpcb-4l-highspeed":
        stackup = "jlc-4l-3313"
    else:
        stackup = "jlc-2l-0.8" if thickness <= 1.0 else "jlc-2l-1.6"

    imp = fab.get("impedance") if isinstance(fab.get("impedance"), dict) else {}
    return {
        "fab_mode": fab_mode,
        "stackup": stackup,
        "mode": str(imp.get("mode") or "microstrip").strip().lower(),
        "z0_ohm": float(imp.get("z0_ohm") if imp.get("z0_ohm") is not None else 50.0),
        "zdiff_ohm": float(imp.get("zdiff_ohm") if imp.get("zdiff_ohm") is not None else 90.0),
        "gap_mm": float(imp.get("gap_mm") if imp.get("gap_mm") is not None else 0.15),
        "coplanar_gap_mm": float(imp.get("coplanar_gap_mm") if imp.get("coplanar_gap_mm") is not None else 0.2),
        "solder_mask_thickness_mm": float(
            imp.get("solder_mask_thickness_mm") if imp.get("solder_mask_thickness_mm") is not None else 0.025
        ),
        "solder_mask_er": float(imp.get("solder_mask_er") if imp.get("solder_mask_er") is not None else 3.5),
        "current_a": float(fab.get("power_current_a") if fab.get("power_current_a") is not None else 3.0),
        "temp_rise_c": float(fab.get("temp_rise_c") if fab.get("temp_rise_c") is not None else 20.0),
        "copper_oz": float(fab.get("copper_oz") if fab.get("copper_oz") is not None else 1.0),
    }


def _fab_netclass_settings(is_diy, base_clearance, se, dp, eth_dp, can_dp, pwr, *, is_6l_hs: bool = False):
    # Lock .kicad_pro NetClass baseline clearance to the fab floor so KiCad 10
    # max(DRU, PRO) never overrides fine-pitch (priority 10) fanout exceptions in .kicad_dru.
    netclass_settings: dict[str, dict[str, float]] = {
        "DEFAULT": {"track_width": 0.8 if is_diy else 0.2, "clearance": base_clearance},
        "LOGIC": {"track_width": 0.8 if is_diy else (0.15 if is_6l_hs else 0.2), "clearance": base_clearance},
        "POWER": {
            "track_width": round(max(pwr["external_width_mm"], 1.8 if is_diy else 0.35), 4),
            "clearance": base_clearance,
        },
        "RF_50": {"track_width": se["width_mm"], "clearance": base_clearance},
        "DIFF_PAIR": {
            "track_width": dp["width_mm"],
            "clearance": base_clearance,
            "diff_pair_width": dp["width_mm"],
            "diff_pair_gap": dp["gap_mm"],
        },
        "USB_DIFF": {
            "track_width": dp["width_mm"],
            "clearance": base_clearance,
            "diff_pair_width": dp["width_mm"],
            "diff_pair_gap": dp["gap_mm"],
        },
        "ETH_DIFF": {
            "track_width": eth_dp["width_mm"],
            "clearance": base_clearance,
            "diff_pair_width": eth_dp["width_mm"],
            "diff_pair_gap": eth_dp["gap_mm"],
        },
        "TMDS_DIFF": {
            "track_width": eth_dp["width_mm"],
            "clearance": base_clearance,
            "diff_pair_width": eth_dp["width_mm"],
            "diff_pair_gap": eth_dp["gap_mm"],
        },
        "LVDS": {
            "track_width": eth_dp["width_mm"],
            "clearance": base_clearance,
            "diff_pair_width": eth_dp["width_mm"],
            "diff_pair_gap": eth_dp["gap_mm"],
        },
        "CAN_DIFF": {
            "track_width": can_dp["width_mm"],
            "clearance": base_clearance,
            "diff_pair_width": can_dp["width_mm"],
            "diff_pair_gap": can_dp["gap_mm"],
        },
        "HS_CLK": {"track_width": se["width_mm"], "clearance": base_clearance},
        "SPI": {"track_width": se["width_mm"], "clearance": base_clearance},
    }
    return netclass_settings

def compute_fab_rules(contract: dict[str, Any]) -> dict[str, Any]:
    """Compute stackup impedance, NetClass settings, and merged .kicad_dru rules from a design.json contract."""
    cfg = _resolve_fab_defaults(contract)
    summary = compute_impedance_summary(
        stackup=cfg["stackup"],
        mode=cfg["mode"],
        coplanar_gap_mm=cfg["coplanar_gap_mm"],
        solder_mask_thickness_mm=cfg["solder_mask_thickness_mm"],
        solder_mask_er=cfg["solder_mask_er"],
        z0_ohm=cfg["z0_ohm"],
        zdiff_ohm=cfg["zdiff_ohm"],
        gap_mm=cfg["gap_mm"],
        current_a=cfg["current_a"],
        temp_rise_c=cfg["temp_rise_c"],
        copper_oz=cfg["copper_oz"],
    )
    eth_summary = compute_impedance_summary(
        stackup=cfg["stackup"],
        mode=cfg["mode"],
        coplanar_gap_mm=cfg["coplanar_gap_mm"],
        solder_mask_thickness_mm=cfg["solder_mask_thickness_mm"],
        solder_mask_er=cfg["solder_mask_er"],
        z0_ohm=cfg["z0_ohm"],
        zdiff_ohm=100.0,
        gap_mm=cfg["gap_mm"],
        current_a=cfg["current_a"],
        temp_rise_c=cfg["temp_rise_c"],
        copper_oz=cfg["copper_oz"],
    )

    can_summary = compute_impedance_summary(
        stackup=cfg["stackup"],
        mode=cfg["mode"],
        coplanar_gap_mm=cfg["coplanar_gap_mm"],
        solder_mask_thickness_mm=cfg["solder_mask_thickness_mm"],
        solder_mask_er=cfg["solder_mask_er"],
        z0_ohm=cfg["z0_ohm"],
        zdiff_ohm=120.0,
        gap_mm=cfg["gap_mm"],
        current_a=cfg["current_a"],
        temp_rise_c=cfg["temp_rise_c"],
        copper_oz=cfg["copper_oz"],
    )

    fab_mode = cfg["fab_mode"]
    is_diy = fab_mode == "diy-water-wash"
    base_clearance = 0.6 if is_diy else 0.15
    board_design_rules = get_board_design_rules(fab_mode)
    se = summary["single_ended"]
    dp = summary["differential_pair"]
    eth_dp = eth_summary["differential_pair"]
    can_dp_raw = can_summary["differential_pair"]
    min_tw = float(board_design_rules.get("min_track_width") or 0.12)
    can_w = round(max(float(can_dp_raw["width_mm"]), min_tw), 4)
    can_dp = {**can_dp_raw, "width_mm": can_w}
    pwr = summary["ipc2221_power"]

    netclass_settings = _fab_netclass_settings(
        is_diy, base_clearance, se, dp, eth_dp, can_dp, pwr,
        is_6l_hs=(fab_mode == "jlcpcb-6l-highspeed"),
    )

    netclasses_map = contract.get("netclasses") or {}
    include_usb_eth = bool("USB_DIFF" in netclasses_map or "ETH_DIFF" in netclasses_map)
    eth_pairs = _extract_eth_diff_pairs(netclasses_map.get("ETH_DIFF") or [])
    all_diff_pairs: list[tuple[str, str, str, float]] = []
    pair_skew_limits: list[tuple[str, str, str, float]] = []
    for nc_name, pair_gap, skew_max, allow_hl in (
        ("DIFF_PAIR", dp["gap_mm"], 0.5, False),
        ("USB_DIFF", dp["gap_mm"], 1.0, False),
        ("ETH_DIFF", eth_dp["gap_mm"], None, False),
        ("TMDS_DIFF", eth_dp["gap_mm"], 0.15, False),
        ("LVDS", eth_dp["gap_mm"], 0.25, False),
        ("CAN_DIFF", can_dp["gap_mm"], 1.0, True),
    ):
        for base, sides in _extract_eth_diff_pairs(netclasses_map.get(nc_name) or [], allow_hl=allow_hl).items():
            all_diff_pairs.append((base, sides["P"], sides["N"], float(pair_gap)))
            if skew_max is not None:
                pair_skew_limits.append((base, sides["P"], sides["N"], float(skew_max)))
    dru_snippet = _build_dru_snippet(
        summary,
        include_usb_eth=include_usb_eth,
        eth_diff=eth_dp if "ETH_DIFF" in netclasses_map else None,
        eth_pairs=eth_pairs,
        all_diff_pairs=all_diff_pairs,
        pair_skew_limits=pair_skew_limits,
        tmds_diff=eth_dp if "TMDS_DIFF" in netclasses_map else None,
        lvds_diff=eth_dp if "LVDS" in netclasses_map else None,
        can_diff=can_dp if "CAN_DIFF" in netclasses_map else None,
        vip_bga_refs=_detect_vip_bga_refs(contract, is_diy=is_diy, board_design_rules=board_design_rules),
    )

    tpl_name = _MODE_TO_DRU_TEMPLATE.get(fab_mode)
    base_dru_text: str | None = None
    if tpl_name:
        tpl_path = RESOURCES_DIR / tpl_name
        if tpl_path.is_file():
            base_dru_text = tpl_path.read_text(encoding="utf-8")
    elif not is_diy:
        base_dru_text = (
            f'(version 1)\n\n'
            f'(rule "2-Layer Standard Clearance"\n'
            f'  (constraint clearance (min {base_clearance:g}mm))\n'
            f')\n'
        )

    merged_dru = merge_dru_texts(base_dru_text, dru_snippet) if base_dru_text else dru_snippet
    power_rail_widths = compute_rail_power_widths(contract)

    return {
        "fab_mode": fab_mode,
        "stackup": cfg["stackup"],
        "summary": summary,
        "board_design_rules": board_design_rules,
        "netclass_settings": netclass_settings,
        "power_rail_widths": power_rail_widths,
        "dru_snippet": dru_snippet,
        "base_dru_template": tpl_name,
        "merged_dru": merged_dru,
    }


def _emit_rule_files(args, result, fab_rules):
    if args.emit_dru:
        dru_text = _build_dru_snippet(result)
        base_dru_text: str | None = None
        if args.merge_dru:
            merge_path = Path(args.merge_dru)
            if not merge_path.is_file():
                print(f"[FAIL] Base DRU template not found: {merge_path}")
                return 1
            base_dru_text = merge_path.read_text(encoding="utf-8-sig")
            dru_text = merge_dru_texts(base_dru_text, dru_text)
        elif fab_rules is not None and fab_rules["base_dru_template"]:
            tpl_path = RESOURCES_DIR / fab_rules["base_dru_template"]
            if tpl_path.is_file():
                dru_text = merge_dru_texts(tpl_path.read_text(encoding="utf-8"), dru_text)

        dru_path = Path(args.emit_dru)
        try:
            dru_path.parent.mkdir(parents=True, exist_ok=True)
            dru_path.write_text(dru_text, encoding="utf-8")
        except OSError as exc:
            print(f"[FAIL] Failed to write DRU file '{dru_path}': {exc}")
            return 1

    if args.emit_pro:
        pro_path = Path(args.emit_pro)
        try:
            if pro_path.is_file():
                pro_data = json.loads(pro_path.read_text(encoding="utf-8-sig"))
                if not isinstance(pro_data, dict):
                    raise ValueError(f"Existing .kicad_pro root must be a JSON object: {pro_path}")
            else:
                pro_data = {
                    "meta": {"filename": pro_path.name, "version": 1},
                    "net_settings": {"classes": [{"name": "Default"}]},
                    "sheets": [],
                }
            nc_settings = (
                fab_rules["netclass_settings"]
                if fab_rules is not None
                else {
                    "RF_50": {
                        "track_width": result["single_ended"]["width_mm"],
                        "clearance": result["single_ended"]["clearance_3w_mm"],
                    },
                    "DIFF_PAIR": {
                        "track_width": result["differential_pair"]["width_mm"],
                        "clearance": result["differential_pair"]["clearance_3w_mm"],
                        "diff_pair_width": result["differential_pair"]["width_mm"],
                        "diff_pair_gap": result["differential_pair"]["gap_mm"],
                    },
                    "POWER": {"track_width": result["ipc2221_power"]["external_width_mm"]},
                }
            )
            updated_pro = update_kicad_pro_netclasses(pro_data, nc_settings)
            if fab_rules is not None and "board_design_rules" in fab_rules:
                updated_pro = update_kicad_pro_design_rules(updated_pro, fab_rules["board_design_rules"])
            if fab_rules is not None and fab_rules.get("power_rail_widths"):
                updated_pro = update_kicad_pro_power_rail_widths(updated_pro, fab_rules["power_rail_widths"])
            pro_path.parent.mkdir(parents=True, exist_ok=True)
            with pro_path.open("w", encoding="utf-8", newline="\n") as fh:
                json.dump(updated_pro, fh, indent=2)
                fh.write("\n")
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"[FAIL] Failed to write .kicad_pro '{pro_path}': {exc}")
            return 1
    return 0

def _impedance_parser():
    parser = argparse.ArgumentParser(
        description="Calculate microstrip/CBCPWG/differential widths (with solder mask) and IPC-2221 power trace widths."
    )
    parser.add_argument("--contract", help="Optional design.json hardware contract (reads 'fab' and 'board' sections)")
    parser.add_argument("--stackup", choices=sorted(get_available_stackups().keys()), default=None, help="Predefined or custom JSON stackup")
    parser.add_argument("--er", type=float, help="Override substrate Er")
    parser.add_argument("--h-mm", type=float, help="Override dielectric height to reference plane (mm)")
    parser.add_argument("--t-mm", type=float, help="Override copper thickness (mm)")
    parser.add_argument(
        "--mode",
        choices=["microstrip", "cpwg"],
        default=None,
        help="Transmission line geometry (microstrip or conductor-backed coplanar waveguide)",
    )
    parser.add_argument("--coplanar-gap-mm", type=float, default=None, help="Coplanar ground-to-trace gap G (mm) in cpwg mode")
    parser.add_argument(
        "--solder-mask-thickness-mm",
        type=float,
        default=None,
        help="Conformal solder mask thickness over trace/gap (mm); 0.0 = uncoated",
    )
    parser.add_argument("--solder-mask-er", type=float, default=None, help="Solder mask relative permittivity Er")
    parser.add_argument("--z0", type=float, default=None, help="Target single-ended impedance (ohms)")
    parser.add_argument("--zdiff", type=float, default=None, help="Target differential impedance (ohms)")
    parser.add_argument("--gap-mm", type=float, default=None, help="Differential pair edge-to-edge gap (mm)")
    parser.add_argument("--current-a", type=float, default=None, help="Power rail current for IPC-2221 width (A)")
    parser.add_argument("--temp-rise-c", type=float, default=None, help="Allowed temperature rise (deg C)")
    parser.add_argument("--copper-oz", type=float, default=None, help="Copper weight (oz)")
    parser.add_argument("--emit-dru", help="Optional path to emit a KiCad custom DRC (.kicad_dru) file")
    parser.add_argument("--merge-dru", help="Optional base .kicad_dru template to merge with computed rules")
    parser.add_argument("--emit-pro", help="Optional .kicad_pro file to update/create with computed NetClass widths")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    return parser

def main() -> int:
    parser = _impedance_parser()
    args = parser.parse_args()

    contract_data: dict[str, Any] = {}
    fab_defaults: dict[str, Any] | None = None
    if args.contract:
        cpath = Path(args.contract)
        if not cpath.is_file():
            print(f"[FAIL] Contract file not found: {cpath}")
            return 1
        try:
            contract_data = json.loads(cpath.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[FAIL] Invalid contract JSON '{cpath}': {exc}")
            return 1
        if not isinstance(contract_data, dict):
            print(f"[FAIL] Contract JSON root must be an object: {cpath}")
            return 1
        fab_defaults = _resolve_fab_defaults(contract_data)

    stackup = args.stackup or (fab_defaults["stackup"] if fab_defaults else "jlc-4l-3313")
    mode = args.mode or (fab_defaults["mode"] if fab_defaults else "microstrip")
    coplanar_gap = args.coplanar_gap_mm if args.coplanar_gap_mm is not None else (fab_defaults["coplanar_gap_mm"] if fab_defaults else 0.2)
    t_sm = (
        args.solder_mask_thickness_mm
        if args.solder_mask_thickness_mm is not None
        else (fab_defaults["solder_mask_thickness_mm"] if fab_defaults else 0.025)
    )
    er_sm = args.solder_mask_er if args.solder_mask_er is not None else (fab_defaults["solder_mask_er"] if fab_defaults else 3.5)
    z0_tgt = args.z0 if args.z0 is not None else (fab_defaults["z0_ohm"] if fab_defaults else 50.0)
    zdiff_tgt = args.zdiff if args.zdiff is not None else (fab_defaults["zdiff_ohm"] if fab_defaults else 90.0)
    gap_mm = args.gap_mm if args.gap_mm is not None else (fab_defaults["gap_mm"] if fab_defaults else 0.15)
    current_a = args.current_a if args.current_a is not None else (fab_defaults["current_a"] if fab_defaults else 3.0)
    temp_rise_c = args.temp_rise_c if args.temp_rise_c is not None else (fab_defaults["temp_rise_c"] if fab_defaults else 20.0)
    copper_oz = args.copper_oz if args.copper_oz is not None else (fab_defaults["copper_oz"] if fab_defaults else 1.0)

    try:
        result = compute_impedance_summary(
            stackup=stackup,
            er=args.er,
            h_mm=args.h_mm,
            t_mm=args.t_mm,
            mode=mode,
            coplanar_gap_mm=coplanar_gap,
            solder_mask_thickness_mm=t_sm,
            solder_mask_er=er_sm,
            z0_ohm=z0_tgt,
            zdiff_ohm=zdiff_tgt,
            gap_mm=gap_mm,
            current_a=current_a,
            temp_rise_c=temp_rise_c,
            copper_oz=copper_oz,
        )
    except ValueError as exc:
        parser.error(str(exc))

    fab_rules = compute_fab_rules(contract_data) if contract_data else None

    if _emit_rule_files(args, result, fab_rules):
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        params = result["params"]
        se = result["single_ended"]
        dp = result["differential_pair"]
        pwr = result["ipc2221_power"]
        cpw_hdr = f", cpw_gap={params['coplanar_gap_mm']} mm" if mode == "cpwg" else ""
        sm_hdr = (
            f"t_sm={params['solder_mask_thickness_mm']} mm (Er_sm={params['solder_mask_er']})"
            if params["solder_mask_thickness_mm"] > 0.0
            else "uncoated (t_sm=0)"
        )
        print(
            f"Stackup: {stackup} | mode={mode}{cpw_hdr} | Er={params['er']}, "
            f"h={params['h_mm']} mm, t={params['t_mm']} mm | {sm_hdr}"
        )
        print(
            f"  Single-Ended {se['target_ohm']:g} ohm : W = {se['width_mm']:.3f} mm "
            f"(actual={se['actual_ohm']:.2f} ohm, Eeff={se['eeff']:.3f}, "
            f"3W crosstalk clearance >= {se['clearance_3w_mm']:.3f} mm)"
        )
        diff_note = f", outer cpw_gap={params['coplanar_gap_mm']:.3f} mm" if mode == "cpwg" else ""
        print(
            f"  Diff Pair    {dp['target_ohm']:g} ohm : W = {dp['width_mm']:.3f} mm, S = {dp['gap_mm']:.3f} mm{diff_note} "
            f"(actual={dp['actual_ohm']:.2f} ohm, 3W clearance >= {dp['clearance_3w_mm']:.3f} mm)"
        )
        print(
            f"  IPC-2221     {pwr['current_a']:g} A (+{pwr['temp_rise_c']:g}C, {pwr['copper_oz']:g}oz): "
            f"Ext W >= {pwr['external_width_mm']:.3f} mm (J={pwr['external_current_density_a_mm2']:.1f} A/mm^2) | "
            f"Int W >= {pwr['internal_width_mm']:.3f} mm (J={pwr['internal_current_density_a_mm2']:.1f} A/mm^2)"
        )
        if args.emit_dru:
            print(f"  Emitted KiCad custom DRC rules -> {args.emit_dru}")
        if args.emit_pro:
            print(f"  Updated KiCad project NetClasses -> {args.emit_pro}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
