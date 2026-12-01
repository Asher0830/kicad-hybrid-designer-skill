#!/usr/bin/env python3
"""Microstrip / CBCPWG / differential impedance (with solder mask) & IPC-2221 calculator (stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

_ETA0 = 376.730313668
_C0 = 299_792_458.0
_EPS0 = 1.0 / (_ETA0 * _C0)
_INV_SQRT2 = 1.0 / math.sqrt(2.0)

STACKUPS = {
    "jlc-4l-3313": {
        "description": "JLCPCB 4-Layer JLC04161H-3313 (L1-L2 0.0994 mm, Er=4.1, 1oz outer)",
        "er": 4.10,
        "h_mm": 0.0994,
        "t_mm": 0.035,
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
    """Edge-coupled differential impedance (ohms) and baseline eeff for microstrip or CBCPWG.

    In ``cpwg`` mode, uses ``cpwg_z0(..., coplanar_gap_mm, ...)`` as the single-ended
    baseline inside the edge-coupled factor (quasi-static approximation modeling outer
    coplanar ground pour at ``coplanar_gap_mm`` with intra-pair spacing ``gap_mm``).
    """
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
    """Edge-coupled differential impedance (ohms) in microstrip or CBCPWG mode.

    In ``cpwg`` mode, uses ``cpwg_z0(w_mm, coplanar_gap_mm, ...)`` as the single-ended
    baseline inside the edge-coupled coupling factor (quasi-static approximation of
    outer coplanar ground pour at ``coplanar_gap_mm`` with intra-pair gap ``gap_mm``).
    """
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Calculate microstrip/CBCPWG/differential widths (with solder mask) and IPC-2221 power trace widths."
    )
    parser.add_argument("--stackup", choices=sorted(STACKUPS.keys()), default="jlc-4l-3313", help="Predefined fab stackup")
    parser.add_argument("--er", type=float, help="Override substrate Er")
    parser.add_argument("--h-mm", type=float, help="Override dielectric height to reference plane (mm)")
    parser.add_argument("--t-mm", type=float, help="Override copper thickness (mm)")
    parser.add_argument(
        "--mode",
        choices=["microstrip", "cpwg"],
        default="microstrip",
        help="Transmission line geometry (microstrip or conductor-backed coplanar waveguide)",
    )
    parser.add_argument(
        "--coplanar-gap-mm",
        type=float,
        default=0.2,
        help="Coplanar ground-to-trace gap G (mm) used in cpwg mode",
    )
    parser.add_argument(
        "--solder-mask-thickness-mm",
        type=float,
        default=0.025,
        help="Conformal solder mask thickness over trace/gap (mm); 0.0 = uncoated",
    )
    parser.add_argument("--solder-mask-er", type=float, default=3.5, help="Solder mask relative permittivity Er")
    parser.add_argument("--z0", type=float, default=50.0, help="Target single-ended impedance (ohms)")
    parser.add_argument("--zdiff", type=float, default=90.0, help="Target differential impedance (ohms)")
    parser.add_argument("--gap-mm", type=float, default=0.15, help="Differential pair edge-to-edge gap (mm)")
    parser.add_argument("--current-a", type=float, default=3.0, help="Power rail current for IPC-2221 width (A)")
    parser.add_argument("--temp-rise-c", type=float, default=20.0, help="Allowed temperature rise (deg C)")
    parser.add_argument("--copper-oz", type=float, default=1.0, help="Copper weight (oz)")
    parser.add_argument("--emit-dru", help="Optional path to emit a KiCad custom DRC (.kicad_dru) snippet")
    parser.add_argument("--json", action="store_true", help="Output JSON")
    args = parser.parse_args()

    preset = STACKUPS[args.stackup]
    er = args.er if args.er is not None else preset["er"]
    h_mm = args.h_mm if args.h_mm is not None else preset["h_mm"]
    t_mm = args.t_mm if args.t_mm is not None else preset["t_mm"]

    try:
        _validate_stackup_params(
            1.0,
            h_mm,
            t_mm,
            er,
            t_sm_mm=args.solder_mask_thickness_mm,
            er_sm=args.solder_mask_er,
        )
        g_cpw = _require_finite("coplanar_gap_mm", args.coplanar_gap_mm)
        if g_cpw <= 0.0:
            raise ValueError(f"--coplanar-gap-mm must be > 0, got {args.coplanar_gap_mm}")
        g_diff = _require_finite("gap_mm", args.gap_mm)
        if g_diff <= 0.0:
            raise ValueError(f"--gap-mm must be > 0, got {args.gap_mm}")
        z0_tgt = _require_finite("z0", args.z0)
        if z0_tgt <= 0.0:
            raise ValueError(f"--z0 must be > 0, got {args.z0}")
        zdiff_tgt = _require_finite("zdiff", args.zdiff)
        if zdiff_tgt <= 0.0:
            raise ValueError(f"--zdiff must be > 0, got {args.zdiff}")
        w_pwr_ext = ipc2221_width_mm(args.current_a, args.temp_rise_c, args.copper_oz, internal=False)
        w_pwr_int = ipc2221_width_mm(args.current_a, args.temp_rise_c, args.copper_oz, internal=True)
    except ValueError as exc:
        parser.error(str(exc))

    t_sm = args.solder_mask_thickness_mm
    er_sm = args.solder_mask_er

    if args.mode == "cpwg":
        se_eval = lambda w: cpwg_z0(w, g_cpw, h_mm, t_mm, er, t_sm_mm=t_sm, er_sm=er_sm)
    else:
        se_eval = lambda w: microstrip_z0(w, h_mm, t_mm, er, t_sm_mm=t_sm, er_sm=er_sm)

    diff_eval = lambda w: edge_coupled_zdiff(
        w,
        g_diff,
        h_mm,
        t_mm,
        er,
        mode=args.mode,
        coplanar_gap_mm=g_cpw,
        t_sm_mm=t_sm,
        er_sm=er_sm,
    )

    w_se = solve_width_for_impedance(z0_tgt, se_eval, w_min=0.01, w_max=25.0)
    w_diff = solve_width_for_impedance(zdiff_tgt, diff_eval, w_min=0.01, w_max=25.0)

    if args.mode == "cpwg":
        z0_actual, eeff_se = _cpwg_state(w_se, g_cpw, h_mm, t_mm, er, t_sm_mm=t_sm, er_sm=er_sm)
    else:
        z0_actual, eeff_se, _, _ = _microstrip_state(w_se, h_mm, t_mm, er, t_sm_mm=t_sm, er_sm=er_sm)

    zdiff_actual, eeff_diff = _edge_coupled_state(
        w_diff,
        g_diff,
        h_mm,
        t_mm,
        er,
        mode=args.mode,
        coplanar_gap_mm=g_cpw,
        t_sm_mm=t_sm,
        er_sm=er_sm,
    )

    result = {
        "stackup": args.stackup,
        "mode": args.mode,
        "description": preset["description"],
        "params": {
            "er": er,
            "h_mm": h_mm,
            "t_mm": t_mm,
            "coplanar_gap_mm": g_cpw,
            "solder_mask_thickness_mm": t_sm,
            "solder_mask_er": er_sm,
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
            "current_a": args.current_a,
            "temp_rise_c": args.temp_rise_c,
            "copper_oz": args.copper_oz,
            "external_width_mm": round(w_pwr_ext, 4),
            "internal_width_mm": round(w_pwr_int, 4),
        },
    }

    if args.emit_dru:
        cpwg_note = f", cpw_gap={g_cpw:g}mm" if args.mode == "cpwg" else ""
        dru_text = (
            "(version 1)\n\n"
            f"# Auto-generated by calc_impedance.py ({args.stackup}, mode={args.mode}{cpwg_note}, t_sm={t_sm:g}mm, er_sm={er_sm:g})\n"
            f'(rule "Computed {z0_tgt:g}-Ohm Single-Ended"\n'
            "  (condition \"A.NetClass == 'RF_50'\")\n"
            f"  (constraint track_width (min {w_se:.3f}mm) (opt {w_se:.3f}mm) (max {w_se * 1.08:.3f}mm))\n"
            f"  (constraint clearance (min {max(3.0 * w_se, 0.2):.3f}mm))\n"
            ")\n\n"
            f'(rule "Computed {zdiff_tgt:g}-Ohm Differential Pair"\n'
            "  (condition \"A.NetClass == 'DIFF_PAIR'\")\n"
            f"  (constraint track_width (min {w_diff:.3f}mm) (opt {w_diff:.3f}mm))\n"
            f"  (constraint diff_pair_gap (min {g_diff:.3f}mm) (opt {g_diff:.3f}mm) (max {g_diff * 1.1:.3f}mm))\n"
            "  (constraint skew (max 0.5mm))\n"
            ")\n\n"
            f'(rule "Computed IPC-2221 Power ({args.current_a:g}A)"\n'
            "  (condition \"A.NetClass == 'POWER'\")\n"
            f"  (constraint track_width (min {w_pwr_ext:.3f}mm))\n"
            ")\n"
        )
        dru_path = Path(args.emit_dru)
        try:
            dru_path.parent.mkdir(parents=True, exist_ok=True)
            dru_path.write_text(dru_text, encoding="utf-8")
        except OSError as exc:
            print(f"[FAIL] Failed to write DRU file '{dru_path}': {exc}")
            return 1

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        cpw_hdr = f", cpw_gap={g_cpw} mm" if args.mode == "cpwg" else ""
        sm_hdr = f"t_sm={t_sm} mm (Er_sm={er_sm})" if t_sm > 0.0 else "uncoated (t_sm=0)"
        print(f"Stackup: {args.stackup} | mode={args.mode}{cpw_hdr} | Er={er}, h={h_mm} mm, t={t_mm} mm | {sm_hdr}")
        print(
            f"  Single-Ended {z0_tgt:g} ohm : W = {w_se:.3f} mm (actual={z0_actual:.2f} ohm, Eeff={eeff_se:.3f}, "
            f"3W crosstalk clearance >= {result['single_ended']['clearance_3w_mm']:.3f} mm)"
        )
        diff_note = f", outer cpw_gap={g_cpw:.3f} mm" if args.mode == "cpwg" else ""
        print(
            f"  Diff Pair    {zdiff_tgt:g} ohm : W = {w_diff:.3f} mm, S = {g_diff:.3f} mm{diff_note} "
            f"(actual={zdiff_actual:.2f} ohm, 3W clearance >= {result['differential_pair']['clearance_3w_mm']:.3f} mm)"
        )
        print(
            f"  IPC-2221     {args.current_a:g} A (+{args.temp_rise_c:g}C, {args.copper_oz:g}oz): "
            f"Ext W >= {w_pwr_ext:.3f} mm | Int W >= {w_pwr_int:.3f} mm"
        )
        if args.emit_dru:
            print(f"  Emitted KiCad custom DRC rules -> {args.emit_dru}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
