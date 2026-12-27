"""Lightweight power copper necking, pour-bridge, via-capacity & DC current density checks (stdlib only)."""

from __future__ import annotations

import fnmatch
import json
import math
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

if __package__ == "scripts._pipeline":
    from .._sexp import is_gnd_name
else:
    from _sexp import is_gnd_name

COPPER_MM_PER_OZ = 0.035
COPPER_MIL_PER_OZ = 1.378
MM_PER_MIL = 0.0254
DEFAULT_TEMP_RISE_C = 20.0
DEFAULT_COPPER_OZ = 1.0
DEFAULT_INNER_COPPER_OZ = 0.5
DEFAULT_BARREL_THICKNESS_MM = 0.025
DEFAULT_MAX_NECKDOWN_LEN_MM = 3.0
COPPER_RHO_20C_OHM_MM = 1.68e-5
COPPER_TEMP_COEFF = 0.00393

_POWER_NETCLASSES = frozenset({"POWER"})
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
_PWR_RAIL_RE = re.compile(r"^\+?\d+V\d+$", re.IGNORECASE)
_IN_LAYER_RE = re.compile(r"^In(\d+)\.Cu$", re.IGNORECASE)
_ACTIVE_OR_PWR_REF_RE = re.compile(r"^(?:U|IC|MOD|J|Q|L|D|F)(?:\d+|_|$)", re.IGNORECASE)
_SQRT2 = math.sqrt(2.0)


def _require_pos_finite(name: str, value: float) -> float:
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and > 0, got {value!r}")
    return fval


def ipc2221_required_width_mm(
    current_a: float,
    temp_rise_c: float,
    copper_oz: float,
    *,
    internal: bool = False,
) -> float:
    """IPC-2221 required trace width (mm) matching scripts/calc_impedance.py."""
    cur = _require_pos_finite("current_a", current_a)
    dt = _require_pos_finite("temp_rise_c", temp_rise_c)
    oz = _require_pos_finite("copper_oz", copper_oz)
    k = 0.024 if internal else 0.048
    area_mil2 = (cur / (k * (dt**0.44))) ** (1.0 / 0.725)
    return (area_mil2 / (oz * COPPER_MIL_PER_OZ)) * MM_PER_MIL


def ipc2221_max_current_a(
    width_mm: float,
    temp_rise_c: float,
    copper_oz: float,
    *,
    internal: bool = False,
) -> float:
    """Exact inverse of IPC-2221 trace width formula: DC ampacity (A)."""
    w = _require_pos_finite("width_mm", width_mm)
    dt = _require_pos_finite("temp_rise_c", temp_rise_c)
    oz = _require_pos_finite("copper_oz", copper_oz)
    k = 0.024 if internal else 0.048
    area_mil2 = (w / MM_PER_MIL) * (oz * COPPER_MIL_PER_OZ)
    return k * (dt**0.44) * (area_mil2**0.725)


def ipc2221_temp_rise_c(
    current_a: float,
    width_mm: float,
    copper_oz: float,
    *,
    internal: bool = False,
) -> float:
    """Estimated steady-state temperature rise (C) from IPC-2221."""
    cur = _require_pos_finite("current_a", current_a)
    w = _require_pos_finite("width_mm", width_mm)
    oz = _require_pos_finite("copper_oz", copper_oz)
    k = 0.024 if internal else 0.048
    area_mil2 = (w / MM_PER_MIL) * (oz * COPPER_MIL_PER_OZ)
    denom = k * (area_mil2**0.725)
    return (cur / denom) ** (1.0 / 0.44)


def dc_current_density_a_mm2(current_a: float, width_mm: float, copper_oz: float) -> float:
    """DC current density (A/mm^2) across a rectangular copper trace cross-section."""
    cur = _require_pos_finite("current_a", current_a)
    w = _require_pos_finite("width_mm", width_mm)
    oz = _require_pos_finite("copper_oz", copper_oz)
    return cur / (w * oz * COPPER_MM_PER_OZ)


def dc_resistance_mohm(
    length_mm: float,
    width_mm: float,
    copper_oz: float,
    *,
    temp_c: float = 45.0,
) -> float:
    """DC resistance (mOhm) of a copper trace/neck at elevated temperature."""
    length = float(length_mm)
    if not math.isfinite(length) or length < 0.0:
        raise ValueError(f"length_mm must be finite and >= 0, got {length_mm!r}")
    w = _require_pos_finite("width_mm", width_mm)
    oz = _require_pos_finite("copper_oz", copper_oz)
    rho = COPPER_RHO_20C_OHM_MM * (1.0 + COPPER_TEMP_COEFF * (float(temp_c) - 20.0))
    return 1000.0 * rho * length / (w * oz * COPPER_MM_PER_OZ)


def via_barrel_area_mm2(
    drill_mm: float,
    barrel_thickness_mm: float = DEFAULT_BARREL_THICKNESS_MM,
) -> float:
    """Plated cylindrical barrel cross-section area (mm^2) for a PTH/via drill."""
    drill = _require_pos_finite("drill_mm", drill_mm)
    t_raw = _require_pos_finite("barrel_thickness_mm", barrel_thickness_mm)
    t = min(t_raw, 0.5 * drill)
    return math.pi * (drill - t) * t


def via_max_current_a(
    drill_mm: float,
    temp_rise_c: float = DEFAULT_TEMP_RISE_C,
    barrel_thickness_mm: float = DEFAULT_BARREL_THICKNESS_MM,
) -> float:
    """Estimated DC ampacity (A) of one plated via/PTH barrel (IPC-2221 internal k=0.024)."""
    dt = _require_pos_finite("temp_rise_c", temp_rise_c)
    area_mil2 = via_barrel_area_mm2(drill_mm, barrel_thickness_mm) / (MM_PER_MIL * MM_PER_MIL)
    return 0.024 * (dt**0.44) * (area_mil2**0.725)


def load_pro_power_width_mm(pro_path: Path | None) -> float | None:
    """Read net_settings.classes POWER track_width from .kicad_pro, or return None."""
    if pro_path is None or not pro_path.is_file():
        return None
    try:
        raw = json.loads(pro_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    classes = (raw.get("net_settings") or {}).get("classes") if isinstance(raw.get("net_settings"), dict) else None
    if not isinstance(classes, list):
        return None
    for entry in classes:
        if not isinstance(entry, dict) or str(entry.get("name") or "").strip().upper() != "POWER":
            continue
        tw = entry.get("track_width")
        if isinstance(tw, (int, float)) and not isinstance(tw, bool):
            fval = float(tw)
            if math.isfinite(fval) and fval > 0.0:
                return fval
    return None


def resolve_layer_copper_oz(
    layer: str,
    copper_layers: list[str],
    *,
    outer_oz: float = DEFAULT_COPPER_OZ,
    inner_oz: float | None = None,
) -> tuple[float, bool]:
    """Return `(copper_oz, is_internal)` for a copper layer name."""
    if _IN_LAYER_RE.match(layer):
        eff_inner = inner_oz if inner_oz is not None else (
            DEFAULT_INNER_COPPER_OZ if len(copper_layers) >= 4 else outer_oz
        )
        return float(eff_inner), True
    return float(outer_oz), False


def _resolve_net_classes(
    net_name: str,
    pro_netclasses: dict[str, set[str]] | None,
    pro_patterns: list[tuple[str, str]] | None,
) -> set[str]:
    classes: set[str] = set()
    if pro_netclasses and net_name in pro_netclasses:
        classes.update(pro_netclasses[net_name])
    if pro_patterns:
        for pat, nc in pro_patterns:
            if fnmatch.fnmatchcase(net_name, pat):
                classes.add(nc)
    return classes


def _has_relevant_pro_classes(
    pro_netclasses: dict[str, set[str]] | None,
    pro_patterns: list[tuple[str, str]] | None,
    target_classes: frozenset[str],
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


def is_power_audit_net(
    net_name: str,
    *,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
) -> bool:
    """Return True if net is a power rail or ground trunk for PI-001 auditing."""
    if not net_name:
        return False
    if _has_relevant_pro_classes(pro_netclasses, pro_patterns, _POWER_NETCLASSES):
        classes = _resolve_net_classes(net_name, pro_netclasses, pro_patterns)
        return any(c.upper() in _POWER_NETCLASSES for c in classes)
    if is_gnd_name(net_name):
        return True
    leaf = net_name.rsplit("/", 1)[-1].strip()
    if not leaf or _PWR_DIFF_SENSE_RE.match(leaf) or _PWR_NON_RAIL_RE.search(leaf):
        return False
    return bool(_PWR_VOLT_RE.search(leaf) or _PWR_KW_RE.search(leaf) or _PWR_RAIL_RE.match(leaf))


def _lookup_stackup_inner_oz(stackup_name: str | None) -> float | None:
    if not stackup_name:
        return None
    try:
        if __package__ == "scripts._pipeline":
            from .. import calc_impedance
        else:
            import calc_impedance
        avail = calc_impedance.get_available_stackups()
    except Exception:
        return None
    preset = avail.get(stackup_name)
    if isinstance(preset, dict):
        val = preset.get("inner_copper_oz")
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0.0:
            return float(val)
    return None


def resolve_power_audit_params(
    *,
    contract: dict[str, Any] | None = None,
    pro_path: Path | None = None,
    power_current_a: float | None = None,
    temp_rise_c: float | None = None,
    copper_oz: float | None = None,
    inner_copper_oz: float | None = None,
    rail_currents_a: dict[str, float] | None = None,
    max_current_density_a_mm2: float | None = None,
    max_neckdown_len_mm: float = DEFAULT_MAX_NECKDOWN_LEN_MM,
) -> dict[str, Any]:
    """Resolve PI-001 budgets with precedence: explicit > contract.fab > .kicad_pro > geometry-only."""
    fab = contract.get("fab") if isinstance(contract, dict) and isinstance(contract.get("fab"), dict) else {}
    merged_rails: dict[str, float] = {}
    if isinstance(fab.get("rail_currents_a"), dict):
        for k, v in fab["rail_currents_a"].items():
            if isinstance(k, str) and k.strip() and isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                if math.isfinite(fv) and fv > 0.0:
                    merged_rails[k.strip()] = fv
    if rail_currents_a:
        for k, v in rail_currents_a.items():
            merged_rails[str(k).strip()] = _require_pos_finite(f"rail_currents_a[{k!r}]", v)

    eff_cur: float | None = None
    if power_current_a is not None:
        eff_cur = _require_pos_finite("power_current_a", power_current_a)
        cur_src = "explicit"
    elif merged_rails and rail_currents_a:
        cur_src = "explicit"
    elif fab.get("power_current_a") is not None:
        eff_cur = _require_pos_finite("fab.power_current_a", fab["power_current_a"])
        cur_src = "contract"
    elif merged_rails:
        cur_src = "contract"
    else:
        pro_w = load_pro_power_width_mm(pro_path)
        cur_src = "pro_inferred" if pro_w is not None else "none"
    pro_pwr_w = load_pro_power_width_mm(pro_path)

    eff_dt = _require_pos_finite(
        "temp_rise_c",
        temp_rise_c if temp_rise_c is not None else (fab.get("temp_rise_c") if fab.get("temp_rise_c") is not None else DEFAULT_TEMP_RISE_C),
    )
    eff_oz = _require_pos_finite(
        "copper_oz",
        copper_oz if copper_oz is not None else (fab.get("copper_oz") if fab.get("copper_oz") is not None else DEFAULT_COPPER_OZ),
    )
    if inner_copper_oz is not None:
        eff_inner_oz: float | None = _require_pos_finite("inner_copper_oz", inner_copper_oz)
    elif fab.get("inner_copper_oz") is not None:
        eff_inner_oz = _require_pos_finite("fab.inner_copper_oz", fab["inner_copper_oz"])
    else:
        eff_inner_oz = _lookup_stackup_inner_oz(str(fab.get("stackup") or "") or None)

    eff_max_j: float | None = None
    if max_current_density_a_mm2 is not None:
        eff_max_j = _require_pos_finite("max_current_density_a_mm2", max_current_density_a_mm2)
    elif fab.get("max_current_density_a_mm2") is not None:
        eff_max_j = _require_pos_finite("fab.max_current_density_a_mm2", fab["max_current_density_a_mm2"])

    eff_neck_len = _require_pos_finite("max_neckdown_len_mm", max_neckdown_len_mm)
    return {
        "power_current_a": eff_cur,
        "temp_rise_c": eff_dt,
        "copper_oz": eff_oz,
        "inner_copper_oz": eff_inner_oz,
        "rail_currents_a": merged_rails,
        "max_current_density_a_mm2": eff_max_j,
        "max_neckdown_len_mm": eff_neck_len,
        "pro_power_width_mm": pro_pwr_w,
        "current_source": cur_src,
    }


def _scanline_fill(
    mask: bytearray,
    poly: list[tuple[float, float]],
    x0: float,
    y0: float,
    nx: int,
    ny: int,
    g: float,
    val: int,
) -> None:
    """Even-odd scanline rasterizer (row-major `iy * nx + ix`), handles keyhole holes."""
    n = len(poly)
    if n < 3:
        return
    edges = [
        (poly[i][0], poly[i][1], poly[(i + 1) % n][0], poly[(i + 1) % n][1])
        for i in range(n)
    ]
    for iy in range(ny):
        cy = y0 + (iy + 0.5) * g
        xs: list[float] = []
        for ax, ay, bx, by in edges:
            if (ay > cy) != (by > cy):
                xs.append(ax + (cy - ay) * (bx - ax) / (by - ay))
        if len(xs) < 2:
            continue
        xs.sort()
        row = iy * nx
        for k in range(0, len(xs) - 1, 2):
            xa, xb = xs[k], xs[k + 1]
            ix_lo = max(0, int(math.ceil((xa - x0) / g - 0.5 - 1e-9)))
            ix_hi = min(nx - 1, int(math.floor((xb - x0) / g - 0.5 + 1e-9)))
            if ix_lo <= ix_hi:
                mask[row + ix_lo : row + ix_hi + 1] = bytes([val]) * (ix_hi - ix_lo + 1)


def _clear_antipads(
    mask: bytearray,
    antipads: list[tuple[float, float, float]],
    x0: float,
    y0: float,
    nx: int,
    ny: int,
    g: float,
) -> None:
    for fx, fy, rad in antipads:
        if rad <= 0.0:
            continue
        ix0 = max(0, int(math.floor((fx - rad - x0) / g)))
        ix1 = min(nx - 1, int(math.ceil((fx + rad - x0) / g)))
        iy0 = max(0, int(math.floor((fy - rad - y0) / g)))
        iy1 = min(ny - 1, int(math.ceil((fy + rad - y0) / g)))
        r2 = rad * rad
        for iy in range(iy0, iy1 + 1):
            dy = y0 + (iy + 0.5) * g - fy
            dy2 = dy * dy
            row = iy * nx
            for ix in range(ix0, ix1 + 1):
                dx = x0 + (ix + 0.5) * g - fx
                if dx * dx + dy2 < r2:
                    mask[row + ix] = 0


def _compute_run_spans(mask: bytearray, nx: int, ny: int, g: float) -> tuple[list[float], list[int]]:
    """Compute corner-immune local channel width and cut direction for every cell in O(nx*ny)."""
    size = nx * ny
    h_span = [0.0] * size
    v_span = [0.0] * size
    d1_span = [0.0] * size
    d2_span = [0.0] * size

    for iy in range(ny):
        row = iy * nx
        ix = 0
        while ix < nx:
            if not mask[row + ix]:
                ix += 1
                continue
            start = ix
            while ix < nx and mask[row + ix]:
                ix += 1
            w = (ix - start) * g
            for k in range(start, ix):
                h_span[row + k] = w

    for ix in range(nx):
        iy = 0
        while iy < ny:
            if not mask[iy * nx + ix]:
                iy += 1
                continue
            start = iy
            while iy < ny and mask[iy * nx + ix]:
                iy += 1
            w = (iy - start) * g
            for k in range(start, iy):
                v_span[k * nx + ix] = w

    step_d = g * _SQRT2
    for offset in range(-(ny - 1), nx):
        x, y = (offset, 0) if offset >= 0 else (0, -offset)
        while x < nx and y < ny:
            if not mask[y * nx + x]:
                x += 1
                y += 1
                continue
            run: list[int] = []
            while x < nx and y < ny and mask[y * nx + x]:
                run.append(y * nx + x)
                x += 1
                y += 1
            w = len(run) * step_d
            for idx in run:
                d1_span[idx] = w

    for s in range(nx + ny - 1):
        x, y = (s, 0) if s < nx else (nx - 1, s - (nx - 1))
        while x >= 0 and y < ny:
            if not mask[y * nx + x]:
                x -= 1
                y += 1
                continue
            run = []
            while x >= 0 and y < ny and mask[y * nx + x]:
                run.append(y * nx + x)
                x -= 1
                y += 1
            w = len(run) * step_d
            for idx in run:
                d2_span[idx] = w

    w_cell = [0.0] * size
    d_code = [0] * size
    for idx in range(size):
        if not mask[idx]:
            continue
        wh = h_span[idx]
        wv = v_span[idx]
        w1 = d1_span[idx]
        w2 = d2_span[idx]
        w_orth = wh if wh <= wv else wv
        w_diag = w1 if w1 <= w2 else w2
        if w_diag < w_orth and w_orth <= 1.6 * w_diag:
            w_cell[idx] = w_diag
            d_code[idx] = 2 if w1 <= w2 else 3
        else:
            w_cell[idx] = w_orth
            d_code[idx] = 0 if wh <= wv else 1
    return w_cell, d_code


def _measure_single_cut_slice(
    mask: bytearray,
    active: bytearray,
    find_root: Any,
    root_a: int,
    root_b: int,
    bx: int,
    by: int,
    cut_dx: int,
    cut_dy: int,
    perp_dx: int,
    perp_dy: int,
    step_w: float,
    perp_step_mm: float,
    nx: int,
    ny: int,
    g: float,
) -> tuple[float, int, float] | None:
    """Measure one cut line passing through (bx, by) summing all webs bridging root_a <-> root_b."""
    sx, sy = bx, by
    while 0 <= sx - cut_dx < nx and 0 <= sy - cut_dy < ny:
        sx -= cut_dx
        sy -= cut_dy

    runs: list[list[tuple[int, int]]] = []
    cur_run: list[tuple[int, int]] = []
    cx, cy = sx, sy
    while 0 <= cx < nx and 0 <= cy < ny:
        if mask[cy * nx + cx]:
            cur_run.append((cx, cy))
        elif cur_run:
            runs.append(cur_run)
            cur_run = []
        cx += cut_dx
        cy += cut_dy
    if cur_run:
        runs.append(cur_run)

    max_march = max(nx, ny)
    total_w = 0.0
    webs = 0
    best_len = g
    for run in runs:
        hit_neg: set[int] = set()
        hit_pos: set[int] = set()
        span_steps: list[int] = []
        for rx, ry in run:
            ra_dist: int | None = None
            rb_dist: int | None = None
            for sign, bucket in ((-1, hit_neg), (1, hit_pos)):
                mx, my = rx + sign * perp_dx, ry + sign * perp_dy
                for dist_step in range(1, max_march + 1):
                    if not (0 <= mx < nx and 0 <= my < ny):
                        break
                    midx = my * nx + mx
                    if not mask[midx]:
                        break
                    if active[midx]:
                        rr = find_root(midx)
                        if rr == root_a or rr == root_b:
                            bucket.add(rr)
                            if rr == root_a:
                                ra_dist = dist_step if ra_dist is None else min(ra_dist, dist_step)
                            else:
                                rb_dist = dist_step if rb_dist is None else min(rb_dist, dist_step)
                            break
                    mx += sign * perp_dx
                    my += sign * perp_dy
            if ra_dist is not None and rb_dist is not None:
                span_steps.append(ra_dist + rb_dist)
        if (root_a in hit_neg and root_b in hit_pos) or (root_b in hit_neg and root_a in hit_pos):
            total_w += len(run) * step_w
            webs += 1
            if span_steps:
                best_len = max(best_len, min(span_steps) * perp_step_mm)
    if webs == 0:
        return None
    return total_w, webs, max(g, best_len)


def _measure_parallel_cut(
    mask: bytearray,
    active: bytearray,
    find_root: Any,
    root_a: int,
    root_b: int,
    bx: int,
    by: int,
    dir_code: int,
    nx: int,
    ny: int,
    g: float,
    fallback_w: float,
) -> tuple[float, int, float]:
    """Sum parallel copper webs bridging root_a <-> root_b, picking the narrowest slice along the neck."""
    if dir_code == 0:
        cut_dx, cut_dy, perp_dx, perp_dy, step_w = 1, 0, 0, 1, g
    elif dir_code == 1:
        cut_dx, cut_dy, perp_dx, perp_dy, step_w = 0, 1, 1, 0, g
    elif dir_code == 2:
        cut_dx, cut_dy, perp_dx, perp_dy, step_w = 1, 1, 1, -1, g * _SQRT2
    else:
        cut_dx, cut_dy, perp_dx, perp_dy, step_w = 1, -1, 1, 1, g * _SQRT2

    perp_step_mm = math.hypot(perp_dx, perp_dy) * g
    best = _measure_single_cut_slice(
        mask, active, find_root, root_a, root_b, bx, by,
        cut_dx, cut_dy, perp_dx, perp_dy, step_w, perp_step_mm, nx, ny, g,
    )
    max_shift = min(16, max(nx, ny))
    for sign in (-1, 1):
        cx, cy = bx + sign * perp_dx, by + sign * perp_dy
        for _ in range(max_shift):
            if not (0 <= cx < nx and 0 <= cy < ny):
                break
            cand = _measure_single_cut_slice(
                mask, active, find_root, root_a, root_b, cx, cy,
                cut_dx, cut_dy, perp_dx, perp_dy, step_w, perp_step_mm, nx, ny, g,
            )
            if cand is None:
                break
            if best is None or cand[0] < best[0] - 1e-6:
                best = cand
            elif best is not None and cand[0] > best[0] * 1.5 + g:
                break
            cx += sign * perp_dx
            cy += sign * perp_dy

    if best is None:
        return fallback_w, 1, g
    return best[0], best[1], best[2]


def _measure_narrow_run_len_mm(
    mask: bytearray,
    w_cell: list[float],
    bx: int,
    by: int,
    dir_code: int,
    nx: int,
    ny: int,
    g: float,
    ref_w: float,
) -> float:
    """Measure contiguous narrow-channel length (mm) perpendicular to the cut direction."""
    perp_dx, perp_dy = ((0, 1), (1, 0), (1, -1), (1, 1))[dir_code]
    step_mm = math.hypot(perp_dx, perp_dy) * g
    w_lim = max(ref_w * 1.5, ref_w + g) + 1e-6
    steps = 1
    for sign in (-1, 1):
        cx, cy = bx + sign * perp_dx, by + sign * perp_dy
        while 0 <= cx < nx and 0 <= cy < ny:
            midx = cy * nx + cx
            if not mask[midx] or w_cell[midx] > w_lim:
                break
            steps += 1
            cx += sign * perp_dx
            cy += sign * perp_dy
    return steps * step_mm


def _find_valid_tie_components(
    mask: bytearray,
    tie_set: set[int],
    nx: int,
    ny: int,
) -> tuple[list[int], set[int], int]:
    """Return `(comp_id, valid_comps, pending_merges)` for full-mask components with >= 2 ties."""
    comp_id = [-1] * (nx * ny)
    comp_tie_counts: dict[int, int] = {}
    cid = 0
    for start in sorted(tie_set):
        if comp_id[start] != -1:
            continue
        q: deque[int] = deque([start])
        comp_id[start] = cid
        tcnt = 0
        while q:
            u = q.popleft()
            if u in tie_set:
                tcnt += 1
            ux, uy = u % nx, u // nx
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                vx, vy = ux + dx, uy + dy
                if 0 <= vx < nx and 0 <= vy < ny:
                    vi = vy * nx + vx
                    if mask[vi] and comp_id[vi] == -1:
                        comp_id[vi] = cid
                        q.append(vi)
        comp_tie_counts[cid] = tcnt
        cid += 1
    pending_merges = sum(c - 1 for c in comp_tie_counts.values() if c >= 2)
    valid_comps = {c for c, cnt in comp_tie_counts.items() if cnt >= 2}
    return comp_id, valid_comps, pending_merges


def _sweep_widest_path_neck(
    mask: bytearray,
    w_cell: list[float],
    d_code: list[int],
    tie_cells: list[tuple[int, int]],
    x0: float,
    y0: float,
    nx: int,
    ny: int,
    g: float,
    max_neckdown_len_mm: float = DEFAULT_MAX_NECKDOWN_LEN_MM,
) -> dict[str, Any] | None:
    """Bucketed Union-Find sweep identifying minimum tie-bridging parallel neck width."""
    tie_set = {ty * nx + tx for tx, ty in tie_cells}
    comp_id, valid_comps, remaining = _find_valid_tie_components(mask, tie_set, nx, ny)
    if remaining <= 0:
        return None

    comp_tot: dict[int, int] = defaultdict(int)
    for t in tie_set:
        if comp_id[t] in valid_comps:
            comp_tot[comp_id[t]] += 1

    buckets: dict[int, list[int]] = defaultdict(list)
    for idx, val in enumerate(w_cell):
        if mask[idx] and comp_id[idx] in valid_comps:
            buckets[int(round(val * 1000.0))].append(idx)

    parent = list(range(nx * ny))
    tie_cnt = [0] * (nx * ny)
    for t in tie_set:
        if comp_id[t] in valid_comps:
            tie_cnt[t] = 1
    active = bytearray(nx * ny)

    def _find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    best_w = float("inf")
    best_single = float("inf")
    best_webs = 1
    best_len = g
    best_xy = (x0, y0)

    for qkey in sorted(buckets.keys(), reverse=True):
        for idx in buckets[qkey]:
            active[idx] = 1
            ix, iy = idx % nx, idx // nx
            nbr_tie_roots: list[int] = []
            nbr_all_roots: list[int] = []
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                vx, vy = ix + dx, iy + dy
                if 0 <= vx < nx and 0 <= vy < ny:
                    vi = vy * nx + vx
                    if active[vi]:
                        rr = _find(vi)
                        if rr not in nbr_all_roots:
                            nbr_all_roots.append(rr)
                        if tie_cnt[rr] and rr not in nbr_tie_roots:
                            nbr_tie_roots.append(rr)
            if tie_cnt[idx] and idx not in nbr_tie_roots:
                nbr_tie_roots.append(idx)

            if len(nbr_tie_roots) >= 2:
                par_w, webs, neck_len = _measure_parallel_cut(
                    mask, active, _find, nbr_tie_roots[0], nbr_tie_roots[1],
                    ix, iy, d_code[idx], nx, ny, g, w_cell[idx],
                )
                min_side = min(tie_cnt[r] for r in nbr_tie_roots)
                tot_c = comp_tot[comp_id[idx]]
                eff_neck_len = neck_len
                if tot_c >= 6 and min_side == 1 and not math.isinf(best_w):
                    eff_neck_len = max(
                        neck_len,
                        _measure_narrow_run_len_mm(mask, w_cell, ix, iy, d_code[idx], nx, ny, g, w_cell[idx]),
                    )
                if not (tot_c >= 6 and min_side == 1 and eff_neck_len <= max_neckdown_len_mm and not math.isinf(best_w)):
                    if par_w < best_w:
                        best_w = par_w
                        best_single = w_cell[idx]
                        best_webs = webs
                        best_len = eff_neck_len
                        best_xy = (x0 + (ix + 0.5) * g, y0 + (iy + 0.5) * g)
                remaining -= len(nbr_tie_roots) - 1

            cur_r = _find(idx)
            tc = tie_cnt[cur_r]
            for rr in nbr_all_roots:
                r2 = _find(rr)
                if r2 != cur_r:
                    parent[r2] = cur_r
                    tc += tie_cnt[r2]
            tie_cnt[cur_r] = tc
            if remaining <= 0:
                break
        if remaining <= 0:
            break

    if math.isinf(best_w):
        return None
    return {
        "min_neck_mm": round(best_w, 3),
        "single_web_mm": round(best_single, 3),
        "parallel_webs": int(best_webs),
        "neck_length_mm": round(best_len, 2),
        "at_mm": [round(best_xy[0], 2), round(best_xy[1], 2)],
        "tie_count": len(tie_cells),
        "grid_mm": round(g, 3),
    }


def analyze_polygon_min_neck_mm(
    poly: list[tuple[float, float]],
    tie_points: list[tuple[float, float]],
    *,
    grid_mm: float | None = None,
    foreign_antipads: list[tuple[float, float, float]] | None = None,
    higher_priority_polys: list[list[tuple[float, float]]] | None = None,
    max_neckdown_len_mm: float = DEFAULT_MAX_NECKDOWN_LEN_MM,
) -> dict[str, Any] | None:
    """Measure the narrowest current-carrying copper neck between ties inside a polygon."""
    if len(poly) < 3 or len(tie_points) < 2:
        return None
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    bw, bh = x1 - x0, y1 - y0
    if bw <= 1e-6 or bh <= 1e-6:
        return None
    g = float(grid_mm) if grid_mm is not None else max(0.20, min(0.50, round(math.sqrt(max(1.0, bw * bh) / 25000.0), 2)))
    nx = max(1, int(math.ceil(bw / g)))
    ny = max(1, int(math.ceil(bh / g)))
    mask = bytearray(nx * ny)
    _scanline_fill(mask, [(float(p[0]), float(p[1])) for p in poly], x0, y0, nx, ny, g, 1)
    for hp in higher_priority_polys or ():
        if len(hp) >= 3:
            _scanline_fill(mask, [(float(p[0]), float(p[1])) for p in hp], x0, y0, nx, ny, g, 0)
    if foreign_antipads:
        _clear_antipads(mask, foreign_antipads, x0, y0, nx, ny, g)

    tie_cells: list[tuple[int, int]] = []
    seen_tc: set[tuple[int, int]] = set()
    for tx, ty in tie_points:
        cix = int(math.floor((float(tx) - x0) / g))
        ciy = int(math.floor((float(ty) - y0) / g))
        found: tuple[int, int] | None = None
        best_d = 1e9
        for rad in range(3):
            for dx in range(-rad, rad + 1):
                for dy in range(-rad, rad + 1):
                    ax, ay = cix + dx, ciy + dy
                    if 0 <= ax < nx and 0 <= ay < ny and mask[ay * nx + ax]:
                        dist = math.hypot(x0 + (ax + 0.5) * g - tx, y0 + (ay + 0.5) * g - ty)
                        if dist < best_d:
                            best_d = dist
                            found = (ax, ay)
            if found is not None:
                break
        if found is not None and found not in seen_tc:
            seen_tc.add(found)
            tie_cells.append(found)
    if len(tie_cells) < 2:
        return None
    w_cell, d_code = _compute_run_spans(mask, nx, ny, g)
    return _sweep_widest_path_neck(
        mask, w_cell, d_code, tie_cells, x0, y0, nx, ny, g,
        max_neckdown_len_mm=max_neckdown_len_mm,
    )


def _arc_len_approx(start: tuple[float, float], mid: tuple[float, float], end: tuple[float, float]) -> float:
    x1, y1 = start
    xm, ym = mid
    x2, y2 = end
    mx, my = xm - x1, ym - y1
    bx, by = x2 - x1, y2 - y1
    d_sm = math.hypot(mx, my)
    d_me = math.hypot(x2 - xm, y2 - ym)
    chord = math.hypot(bx, by)
    if d_sm < 1e-9 or d_me < 1e-9:
        return chord
    m2, b2 = mx * mx + my * my, bx * bx + by * by
    d = 2.0 * (mx * by - my * bx)
    if abs(d) <= 1e-9 * max(1.0, m2 + b2):
        return math.pi * d_sm if chord < 1e-9 else chord
    ux, uy = (by * m2 - my * b2) / d, (mx * b2 - bx * m2) / d
    r = math.hypot(ux, uy)
    tau = 2.0 * math.pi
    a0 = math.atan2(-uy, -ux)
    d_mid = (math.atan2(my - uy, mx - ux) - a0) % tau
    d_end = (math.atan2(by - uy, bx - ux) - a0) % tau
    return r * (d_end if d_mid < d_end else (tau - d_end))


def _pad_on_layer(pad: dict[str, Any], layer: str) -> bool:
    players = [str(ly) for ly in (pad.get("layers") or [])]
    return pad.get("type") == "thru_hole" or "*.Cu" in players or layer in players or not players


def _via_reaches_layer(via: dict[str, Any], layer: str, copper_layers: list[str]) -> bool:
    vlayers = [str(ly) for ly in (via.get("layers") or []) if str(ly).endswith(".Cu")]
    if not vlayers or "*.Cu" in vlayers or ("F.Cu" in vlayers and "B.Cu" in vlayers):
        return True
    if layer in vlayers:
        return True
    if len(vlayers) >= 2 and vlayers[0] in copper_layers and vlayers[1] in copper_layers and layer in copper_layers:
        ia, ib, it = copper_layers.index(vlayers[0]), copper_layers.index(vlayers[1]), copper_layers.index(layer)
        return min(ia, ib) <= it <= max(ia, ib)
    return False


def _poly_bbox(poly: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    return min(xs), min(ys), max(xs), max(ys)


def _is_minor_pour_fragment(poly: list[tuple[float, float]], max_area_on_layer: float) -> bool:
    """Return True for a small secondary fill fragment alongside a primary pour on the same layer."""
    x0, y0, x1, y1 = _poly_bbox(poly)
    bw, bh = x1 - x0, y1 - y0
    return (bw * bh < 0.08 * max_area_on_layer) and (max(bw, bh) < 10.0)


def _layer_pour_polys_with_bbox(
    zones: list[dict[str, Any]],
    layer: str,
) -> list[tuple[list[tuple[float, float]], tuple[float, float, float, float]]]:
    """Collect same-layer filled polygons (or unfilled zone outlines) paired with their bounding boxes."""
    out: list[tuple[list[tuple[float, float]], tuple[float, float, float, float]]] = []
    for z in zones:
        filled = [fp["points"] for fp in (z.get("filled_polygons") or ()) if fp.get("layer") == layer and len(fp.get("points") or ()) >= 3]
        if filled:
            for poly in filled:
                out.append((poly, _poly_bbox(poly)))
        elif layer in (z.get("layers") or ()) and len(z.get("polygon") or ()) >= 3:
            poly = z["polygon"]
            out.append((poly, _poly_bbox(poly)))
    return out


def _prim_inside_pour(
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
    polys_with_bbox: list[tuple[list[tuple[float, float]], tuple[float, float, float, float]]],
) -> bool:
    """Return True if start, mid, and end all lie inside a same-layer, same-net copper pour."""
    for poly, (x0, y0, x1, y1) in polys_with_bbox:
        if x0 <= mid[0] <= x1 and y0 <= mid[1] <= y1:
            if _point_in_poly(start, poly) and _point_in_poly(mid, poly) and _point_in_poly(end, poly):
                return True
    return False


def _escape_vias_for_layer(
    net_vias: list[dict[str, Any]],
    net_pads: list[dict[str, Any]],
    layer: str,
    copper_layers: list[str],
) -> list[dict[str, Any]]:
    """Return same-net vias reaching `layer` located within 2.5 mm of any same-net pad."""
    esc: list[dict[str, Any]] = []
    for v in net_vias:
        if not _via_reaches_layer(v, layer, copper_layers):
            continue
        vx, vy = float(v["at"][0]), float(v["at"][1])
        if any(math.hypot(vx - float(p["at"][0]), vy - float(p["at"][1])) <= 2.5 for p in net_pads):
            esc.append(v)
    return esc


def _parallel_plane_oz_sum(
    zones: list[dict[str, Any]],
    net_vias: list[dict[str, Any]],
    net_pads: list[dict[str, Any]],
    copper_layers: list[str],
    params: dict[str, Any],
) -> tuple[set[str], float | None]:
    """Identify parallel large power/GND planes sharing DC current across multiple bridges."""
    plane_areas: dict[str, float] = {}
    for z in zones:
        filled_list = list(z.get("filled_polygons") or ())
        if filled_list:
            for fp in filled_list:
                pts = fp.get("points") or ()
                if len(pts) < 3:
                    continue
                x0, y0, x1, y1 = _poly_bbox(pts)
                ly = str(fp["layer"])
                plane_areas[ly] = max(plane_areas.get(ly, 0.0), (x1 - x0) * (y1 - y0))
        elif len(z.get("polygon") or ()) >= 3:
            x0, y0, x1, y1 = _poly_bbox(z["polygon"])
            area = (x1 - x0) * (y1 - y0)
            for ly in z.get("layers") or ():
                sly = str(ly)
                plane_areas[sly] = max(plane_areas.get(sly, 0.0), area)
    if not plane_areas:
        return set(), None
    max_area = max(plane_areas.values())
    par_layers = {ly for ly, ar in plane_areas.items() if ar >= 200.0 and ar >= 0.5 * max_area}
    if len(par_layers) < 2:
        return set(), None
    bridges = len(net_vias) + sum(1 for p in net_pads if p.get("type") == "thru_hole")
    if bridges < 2:
        return set(), None
    tot_oz = sum(
        resolve_layer_copper_oz(ly, copper_layers, outer_oz=params["copper_oz"], inner_oz=params["inner_copper_oz"])[0]
        for ly in par_layers
    )
    return par_layers, (tot_oz if tot_oz > 0.0 else None)


def _point_in_poly(pt: tuple[float, float], poly: list[tuple[float, float]]) -> bool:
    n = len(poly)
    if n < 3:
        return False
    px, py = pt
    inside = False
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > py) != (y2 > py):
            if px < x1 + (py - y1) * (x2 - x1) / (y2 - y1):
                inside = not inside
    return inside


def _rail_budget(
    net: str,
    layer_oz: float,
    is_internal: bool,
    params: dict[str, Any],
) -> tuple[float | None, float, str, float]:
    """Return `(current_a, req_width_mm, mode, outer_oz)` for a power rail on a layer."""
    outer_oz = float(params["copper_oz"])
    temp_rise = float(params["temp_rise_c"])
    max_j = params.get("max_current_density_a_mm2")
    rail_map = params.get("rail_currents_a") or {}
    cur_a: float | None = rail_map.get(net, params.get("power_current_a"))
    if cur_a is not None:
        w_ipc = ipc2221_required_width_mm(cur_a, temp_rise, layer_oz, internal=is_internal)
        w_j = cur_a / (float(max_j) * layer_oz * COPPER_MM_PER_OZ) if max_j else 0.0
        return float(cur_a), max(w_ipc, w_j), "current", outer_oz
    pro_w = params.get("pro_power_width_mm")
    if params.get("current_source") == "pro_inferred" and pro_w:
        req = float(pro_w) * (outer_oz / layer_oz)
        return None, req, "pro_inferred", outer_oz
    return None, 0.20, "geometry", outer_oz


def _group_narrow_runs(
    narrow: list[tuple[tuple[float, float], tuple[float, float], float, float]],
) -> list[list[int]]:
    """Group connected narrow segments/arcs (endpoint tolerance 0.05 mm)."""
    adj: dict[int, list[int]] = defaultdict(list)
    for i in range(len(narrow)):
        p1, p2 = narrow[i][0], narrow[i][1]
        for j in range(i + 1, len(narrow)):
            q1, q2 = narrow[j][0], narrow[j][1]
            if (
                math.hypot(p1[0] - q1[0], p1[1] - q1[1]) <= 0.05
                or math.hypot(p1[0] - q2[0], p1[1] - q2[1]) <= 0.05
                or math.hypot(p2[0] - q1[0], p2[1] - q1[1]) <= 0.05
                or math.hypot(p2[0] - q2[0], p2[1] - q2[1]) <= 0.05
            ):
                adj[i].append(j)
                adj[j].append(i)
    visited: set[int] = set()
    comps: list[list[int]] = []
    for start_i in range(len(narrow)):
        if start_i in visited:
            continue
        comp: list[int] = []
        q: deque[int] = deque([start_i])
        visited.add(start_i)
        while q:
            u = q.popleft()
            comp.append(u)
            for v in adj.get(u, ()):
                if v not in visited:
                    visited.add(v)
                    q.append(v)
        comps.append(comp)
    return comps


_RESISTANCE_RKM_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+)([rRkKmM])(\d+)(?![A-Za-z0-9.])")
_RESISTANCE_SI_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d*)?|\.\d+)\s*([rRkKmM]?)(?:ohm|Ω)?(?![A-Za-z0-9.])", re.IGNORECASE)
_PWR_DISALLOW_LEAF_RE = re.compile(r"^(?:J|P|CN|CON|L|F|FB|Q|VR|REG|PS|MOD)(?:\d+|_|$)", re.IGNORECASE)
_LED_TOKEN_RE = re.compile(r"(?<![A-Z0-9])LED(?![A-Z0-9])", re.IGNORECASE)


def _parse_resistance_ohm(value: str | None) -> float | None:
    """Parse common resistor value strings (e.g., 10k, 4k7, 4.7k, 1M, 100R) into ohms."""
    text = str(value or "").strip()
    if not text:
        return None
    scales = {"r": 1.0, "k": 1e3, "m": 1e6, "": 1.0}
    m_rkm = _RESISTANCE_RKM_RE.search(text)
    if m_rkm:
        whole, unit, frac = m_rkm.groups()
        return float(f"{whole}.{frac}") * scales.get(unit.lower(), 1.0)
    m_si = _RESISTANCE_SI_RE.search(text)
    if m_si:
        num, unit = m_si.groups()
        return float(num) * scales.get(unit.lower(), 1.0)
    return None


def _is_microload_footprint(ref: str, net: str, fp: dict[str, Any] | None) -> bool:
    """Return True if a footprint is unambiguously a leaf micro-load (pull-up, LED, tiny monitor)."""
    if not fp or _PWR_DISALLOW_LEAF_RE.match(ref):
        return False
    val = str(fp.get("value") or "")
    fp_name = str(fp.get("footprint") or "")
    if re.search(r"(?:MCU|CPU|FPGA|SOC|BUCK|LDO|REG|DRV|AMP|PHY|PMIC)", f"{ref} {val}", re.IGNORECASE):
        return False
    if re.match(r"^R(?:\d+|_|$)", ref, re.IGNORECASE):
        ohm = _parse_resistance_ohm(val)
        return ohm is not None and ohm >= 1000.0
    if _LED_TOKEN_RE.search(ref) or _LED_TOKEN_RE.search(val) or _LED_TOKEN_RE.search(fp_name):
        return True
    pads = [p for p in (fp.get("pads") or ()) if str(p.get("type") or "").lower() != "np_thru_hole"]
    if re.match(r"^C(?:\d+|_|$)", ref, re.IGNORECASE):
        return False
    pwr_hits = sum(1 for p in pads if str(p.get("net") or "") == net)
    return pwr_hits == 1 and len(pads) <= 8


def _is_leaf_microload_branch(
    net: str,
    comp_items: list[tuple[tuple[float, float], tuple[float, float], float, float]],
    layer: str,
    layer_pads_with_ref: list[tuple[str, dict[str, Any]]],
    footprints_by_ref: dict[str, dict[str, Any]] | None,
    pour_polys: list[tuple[list[tuple[float, float]], tuple[float, float, float, float]]],
    net_vias: list[dict[str, Any]],
    wider_items: list[tuple[tuple[float, float], tuple[float, float], float, float]],
    copper_layers: list[str],
) -> tuple[bool, list[str]]:
    """Return (True, leaf_refs) if a narrow run feeds only a leaf micro-load from a single trunk side."""
    if not footprints_by_ref or not layer_pads_with_ref:
        return False, []
    endpoints: list[tuple[float, float]] = [ep for it in comp_items for ep in (it[0], it[1])]
    # Identify unique graph degree-1 endpoints (tolerance 0.05 mm).
    deg1: list[tuple[float, float]] = []
    for i, ep in enumerate(endpoints):
        hits = sum(1 for j, other in enumerate(endpoints) if i != j and math.hypot(ep[0] - other[0], ep[1] - other[1]) <= 0.05)
        if hits == 0:
            deg1.append(ep)
    if len(deg1) < 2:
        return False, []

    def _is_trunk_pt(pt: tuple[float, float]) -> bool:
        if pour_polys and any(
            x0 <= pt[0] <= x1 and y0 <= pt[1] <= y1 and _point_in_poly(pt, poly)
            for poly, (x0, y0, x1, y1) in pour_polys
        ):
            return True
        if any(
            _via_reaches_layer(v, layer, copper_layers)
            and math.hypot(pt[0] - float(v["at"][0]), pt[1] - float(v["at"][1])) <= 0.5 * float(v.get("size") or 0.6) + 0.15
            for v in net_vias
        ):
            return True
        return any(
            math.hypot(pt[0] - wp[0], pt[1] - wp[1]) <= 0.15
            for wit in wider_items for wp in (wit[0], wit[1])
        )

    trunk_ends = [pt for pt in deg1 if _is_trunk_pt(pt)]
    leaf_ends = [pt for pt in deg1 if pt not in trunk_ends]
    if len(trunk_ends) > 1 or not leaf_ends:
        return False, []

    leaf_refs: list[str] = []
    for pt in leaf_ends:
        touched = [
            ref for ref, p in layer_pads_with_ref
            if math.hypot(pt[0] - p["at"][0], pt[1] - p["at"][1]) <= 0.5 * math.hypot(*p.get("size", (0.5, 0.5))) + 0.20
        ]
        if not touched:
            return False, []
        for ref in touched:
            if not _is_microload_footprint(ref, net, footprints_by_ref.get(ref)):
                return False, []
            if ref not in leaf_refs:
                leaf_refs.append(ref)
    return bool(leaf_refs), sorted(leaf_refs)


def _build_trace_neck_finding(
    net: str, layer: str, at_pt: list[float], min_w: float, req_w: float,
    run_len: float, layer_oz: float, is_internal: bool, cur_a: float | None,
    temp_rise: float, sev: str, is_leaf: bool, leaf_refs: list[str],
) -> dict[str, Any]:
    j_val = dc_current_density_a_mm2(cur_a, min_w, layer_oz) if cur_a is not None else None
    r_mohm = dc_resistance_mohm(run_len, min_w, layer_oz)
    msg = (
        f"Power trace '{net}' on {layer} narrows to {min_w:.3f} mm for {run_len:.2f} mm "
        f"(required >= {req_w:.3f} mm at {layer_oz:g} oz"
        + (f", J={j_val:.1f} A/mm^2)" if j_val is not None else ")")
    )
    if is_leaf:
        msg += f" [branch_load_heuristic: leaf {', '.join(leaf_refs)}]"
    item_dict: dict[str, Any] = {
        "kind": "trace_neck", "net": net, "layer": layer, "at_mm": at_pt,
        "min_width_mm": round(min_w, 3), "required_width_mm": round(req_w, 3),
        "neck_length_mm": round(run_len, 2), "copper_oz": round(layer_oz, 3),
        "assumed_current_a": round(cur_a, 3) if cur_a is not None else None,
        "current_density_a_mm2": round(j_val, 1) if j_val is not None else None,
        "max_current_a": round(ipc2221_max_current_a(min_w, temp_rise, layer_oz, internal=is_internal), 3),
        "est_temp_rise_c": round(ipc2221_temp_rise_c(cur_a, min_w, layer_oz, internal=is_internal), 1) if cur_a is not None else None,
        "est_resistance_mohm": round(r_mohm, 2),
        "est_ir_drop_mv": round(cur_a * r_mohm, 2) if cur_a is not None else None,
        "severity": sev, "message": msg,
    }
    if is_leaf:
        item_dict["branch_load_heuristic"] = True
        item_dict["branch_leaf_refs"] = leaf_refs
    return item_dict


def _check_trace_necks(
    net: str,
    segs_by_layer: dict[str, list[dict[str, Any]]],
    arcs_by_layer: dict[str, list[dict[str, Any]]],
    net_pads: list[dict[str, Any]],
    copper_layers: list[str],
    params: dict[str, Any],
    *,
    zones: list[dict[str, Any]] | None = None,
    net_vias: list[dict[str, Any]] | None = None,
    pads_with_ref: list[tuple[str, dict[str, Any]]] | None = None,
    footprints_by_ref: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], float | None, float | None, float | None]:
    """Detect narrow power trace runs while exempting submerged traces, short escapes, and leaf micro-loads."""
    findings: list[dict[str, Any]] = []
    global_min_w: float | None = None
    peak_j: float | None = None
    max_dt: float | None = None
    max_neck_len = float(params["max_neckdown_len_mm"])
    temp_rise = float(params["temp_rise_c"])
    zone_list = list(zones or ())
    via_list = list(net_vias or ())

    for layer in sorted(set(segs_by_layer) | set(arcs_by_layer)):
        layer_oz, is_internal = resolve_layer_copper_oz(
            layer, copper_layers, outer_oz=params["copper_oz"], inner_oz=params["inner_copper_oz"]
        )
        cur_a, req_w, mode, _ = _rail_budget(net, layer_oz, is_internal, params)
        thresh_w = (0.85 * req_w) if mode == "pro_inferred" else (0.98 * req_w if mode == "current" else req_w)
        pour_polys = _layer_pour_polys_with_bbox(zone_list, layer)

        items: list[tuple[tuple[float, float], tuple[float, float], float, float]] = []
        for s in segs_by_layer.get(layer, ()):
            w = float(s.get("width") or 0.0)
            if w <= 0.0:
                continue
            mid = (0.5 * (s["start"][0] + s["end"][0]), 0.5 * (s["start"][1] + s["end"][1]))
            if pour_polys and _prim_inside_pour(s["start"], mid, s["end"], pour_polys):
                continue
            ln = math.hypot(s["end"][0] - s["start"][0], s["end"][1] - s["start"][1])
            items.append((s["start"], s["end"], w, ln))
            global_min_w = w if global_min_w is None else min(global_min_w, w)
        for a in arcs_by_layer.get(layer, ()):
            w = float(a.get("width") or 0.0)
            if w <= 0.0:
                continue
            if pour_polys and _prim_inside_pour(a["start"], a["mid"], a["end"], pour_polys):
                continue
            ln = _arc_len_approx(a["start"], a["mid"], a["end"])
            items.append((a["start"], a["end"], w, ln))
            global_min_w = w if global_min_w is None else min(global_min_w, w)

        narrow = [it for it in items if it[2] < thresh_w]
        wider_items = [it for it in items if it[2] >= thresh_w]
        leaf_indices: set[int] = set()
        if narrow:
            layer_pads = [p for p in net_pads if _pad_on_layer(p, layer)]
            layer_pads_ref = [(r, p) for r, p in (pads_with_ref or ()) if _pad_on_layer(p, layer)]
            esc_vias = _escape_vias_for_layer(via_list, net_pads, layer, copper_layers) if is_internal else []
            for comp in _group_narrow_runs(narrow):
                comp_items = [narrow[k] for k in comp]
                run_len = sum(it[3] for it in comp_items)
                min_it = min(comp_items, key=lambda x: x[2])
                min_w = min_it[2]
                at_pt = [round(0.5 * (min_it[0][0] + min_it[1][0]), 2), round(0.5 * (min_it[0][1] + min_it[1][1]), 2)]
                touches_pad = any(
                    math.hypot(ep[0] - p["at"][0], ep[1] - p["at"][1]) <= 0.5 * math.hypot(*p.get("size", (0.5, 0.5))) + 0.20
                    for it in comp_items for ep in (it[0], it[1]) for p in layer_pads
                )
                touches_escape = touches_pad or (is_internal and any(
                    math.hypot(ep[0] - v["at"][0], ep[1] - v["at"][1]) <= 0.5 * float(v.get("size") or 0.6) + 0.15
                    for it in comp_items for ep in (it[0], it[1]) for v in esc_vias
                ))
                j_val = dc_current_density_a_mm2(cur_a, min_w, layer_oz) if cur_a is not None else None
                is_leaf, leaf_refs = False, []
                if touches_escape and run_len <= max_neck_len:
                    if cur_a is not None and cur_a >= 2.0 and min_w < 0.5 * req_w and (j_val or 0.0) > 150.0:
                        sev = "info"
                    else:
                        continue
                elif mode == "geometry":
                    sev = "info"
                elif mode == "pro_inferred":
                    sev = "warning" if min_w < 0.60 * req_w else "info"
                else:
                    is_leaf, leaf_refs = _is_leaf_microload_branch(
                        net, comp_items, layer, layer_pads_ref, footprints_by_ref, pour_polys, via_list, wider_items, copper_layers
                    )
                    sev = "info" if is_leaf else "warning"
                    if is_leaf:
                        leaf_indices.update(comp)
                findings.append(_build_trace_neck_finding(
                    net, layer, at_pt, min_w, req_w, run_len, layer_oz, is_internal, cur_a, temp_rise, sev, is_leaf, leaf_refs
                ))

        if cur_a is not None and items:
            leaf_obj_ids = {id(narrow[k]) for k in leaf_indices}
            trunk_items = [it for it in items if id(it) not in leaf_obj_ids]
            if trunk_items:
                w_any = min(it[2] for it in trunk_items)
                peak_j = max(peak_j or 0.0, dc_current_density_a_mm2(cur_a, w_any, layer_oz))
                max_dt = max(max_dt or 0.0, ipc2221_temp_rise_c(cur_a, w_any, layer_oz, internal=is_internal))
    return findings, global_min_w, peak_j, max_dt


def _collect_pour_ties_and_foreign(
    net: str,
    layer: str,
    clearance_mm: float,
    board_data: dict[str, Any],
    copper_layers: list[str],
) -> tuple[list[tuple[float, float]], list[tuple[float, float, float]]]:
    ties: list[tuple[float, float]] = []
    antipads: list[tuple[float, float, float]] = []
    for fp in board_data.get("footprints") or ():
        if fp.get("dnp"):
            continue
        for p in fp.get("pads") or ():
            pnet = str(p.get("net") or "")
            if not _pad_on_layer(p, layer):
                continue
            if pnet == net:
                ties.append((float(p["at"][0]), float(p["at"][1])))
            elif p.get("type") == "thru_hole":
                pw, ph = p.get("size") or (0.8, 0.8)
                antipads.append((float(p["at"][0]), float(p["at"][1]), 0.5 * max(float(pw), float(ph)) + clearance_mm))
    for v in board_data.get("vias") or ():
        if not _via_reaches_layer(v, layer, copper_layers):
            continue
        vnet = str(v.get("net") or "")
        vx, vy = float(v["at"][0]), float(v["at"][1])
        if vnet == net:
            ties.append((vx, vy))
        else:
            antipads.append((vx, vy, 0.5 * float(v.get("size") or 0.6) + clearance_mm))
    for s in board_data.get("segments") or ():
        if s.get("net") == net and s.get("layer") == layer:
            ties.append((float(s["start"][0]), float(s["start"][1])))
            ties.append((float(s["end"][0]), float(s["end"][1])))
    for a in board_data.get("arcs") or ():
        if a.get("net") == net and a.get("layer") == layer:
            ties.append((float(a["start"][0]), float(a["start"][1])))
            ties.append((float(a["end"][0]), float(a["end"][1])))
    return ties, antipads


def _check_pour_necks(
    net: str,
    zones: list[dict[str, Any]],
    all_zones: list[dict[str, Any]],
    board_data: dict[str, Any],
    copper_layers: list[str],
    params: dict[str, Any],
    *,
    net_vias: list[dict[str, Any]] | None = None,
    net_pads: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], float | None, float | None, float | None]:
    findings: list[dict[str, Any]] = []
    min_neck_global: float | None = None
    peak_j: float | None = None
    max_dt: float | None = None
    temp_rise = float(params["temp_rise_c"])
    max_neck_len = float(params["max_neckdown_len_mm"])
    max_j = params.get("max_current_density_a_mm2")
    via_list = list(net_vias) if net_vias is not None else [v for v in (board_data.get("vias") or ()) if v.get("net") == net]
    pad_list = list(net_pads) if net_pads is not None else [
        p for fp in (board_data.get("footprints") or ()) if not fp.get("dnp")
        for p in (fp.get("pads") or ()) if p.get("net") == net
    ]
    par_layers, tot_par_oz = _parallel_plane_oz_sum(zones, via_list, pad_list, copper_layers, params)
    layer_poly_counts: dict[str, int] = defaultdict(int)
    layer_max_area: dict[str, float] = {}
    for z in zones:
        for fp in (z.get("filled_polygons") or ()):
            pts = fp.get("points") or ()
            if len(pts) >= 3:
                ly = str(fp["layer"])
                x0, y0, x1, y1 = _poly_bbox(pts)
                layer_poly_counts[ly] += 1
                layer_max_area[ly] = max(layer_max_area.get(ly, 0.0), (x1 - x0) * (y1 - y0))

    for zone in zones:
        clr = float(zone.get("clearance_mm") or 0.25)
        zprio = int(zone.get("priority") or 0)
        zlayers = [str(ly) for ly in (zone.get("layers") or [])]
        filled_list = list(zone.get("filled_polygons") or ())
        if filled_list:
            targets = [(str(fp["layer"]), fp["points"], True) for fp in filled_list if len(fp.get("points") or ()) >= 3]
        else:
            poly = zone.get("polygon") or []
            targets = [(ly, poly, False) for ly in zlayers if len(poly) >= 3]

        for layer, poly, is_filled in targets:
            if is_filled and layer_poly_counts[layer] > 1 and _is_minor_pour_fragment(poly, layer_max_area[layer]):
                continue
            layer_oz, is_internal = resolve_layer_copper_oz(
                layer, copper_layers, outer_oz=params["copper_oz"], inner_oz=params["inner_copper_oz"]
            )
            cur_a, req_w, mode, _ = _rail_budget(net, layer_oz, is_internal, params)
            eff_cur_a = cur_a
            if mode == "current" and cur_a is not None and tot_par_oz is not None and layer in par_layers:
                eff_cur_a = cur_a * (layer_oz / tot_par_oz)
                w_ipc = ipc2221_required_width_mm(eff_cur_a, temp_rise, layer_oz, internal=is_internal)
                w_j = eff_cur_a / (float(max_j) * layer_oz * COPPER_MM_PER_OZ) if max_j else 0.0
                req_w = max(w_ipc, w_j)
            ties, foreign_ap = _collect_pour_ties_and_foreign(net, layer, clr, board_data, copper_layers)
            hp_polys: list[list[tuple[float, float]]] = []
            if not is_filled:
                for oz in all_zones:
                    if oz.get("net") != net and int(oz.get("priority") or 0) > zprio and layer in (oz.get("layers") or ()):
                        if len(oz.get("polygon") or ()) >= 3:
                            hp_polys.append(oz["polygon"])
            res = analyze_polygon_min_neck_mm(
                poly, ties,
                foreign_antipads=None if is_filled else foreign_ap,
                higher_priority_polys=None if is_filled else hp_polys,
                max_neckdown_len_mm=max_neck_len,
            )
            if res is None:
                continue
            nw = float(res["min_neck_mm"])
            p_webs = max(1, int(res.get("parallel_webs") or 1))
            eff_nw = nw * p_webs
            nlen = float(res.get("neck_length_mm") or 0.0)
            min_neck_global = eff_nw if min_neck_global is None else min(min_neck_global, eff_nw)
            if eff_cur_a is not None:
                peak_j = max(peak_j or 0.0, dc_current_density_a_mm2(eff_cur_a, eff_nw, layer_oz))
                max_dt = max(max_dt or 0.0, ipc2221_temp_rise_c(eff_cur_a, eff_nw, layer_oz, internal=is_internal))

            if mode == "current" and eff_nw < 0.98 * req_w:
                sev = "warning"
            elif mode == "pro_inferred" and eff_nw < 0.85 * req_w:
                sev = "warning" if eff_nw < 0.60 * req_w else "info"
            elif mode == "geometry" and eff_nw < 0.50:
                sev = "info"
            else:
                continue

            j_val = dc_current_density_a_mm2(eff_cur_a, eff_nw, layer_oz) if eff_cur_a is not None else None
            r_mohm = dc_resistance_mohm(nlen, eff_nw, layer_oz)
            findings.append({
                "kind": "pour_neck",
                "net": net,
                "layer": layer,
                "at_mm": res["at_mm"],
                "min_neck_mm": nw,
                "effective_neck_mm": round(eff_nw, 3),
                "parallel_webs": p_webs,
                "required_width_mm": round(req_w, 3) if mode != "geometry" else 0.5,
                "neck_length_mm": nlen,
                "copper_oz": round(layer_oz, 3),
                "assumed_current_a": round(eff_cur_a, 3) if eff_cur_a is not None else None,
                "current_density_a_mm2": round(j_val, 1) if j_val is not None else None,
                "max_current_a": round(ipc2221_max_current_a(eff_nw, temp_rise, layer_oz, internal=is_internal), 3),
                "est_temp_rise_c": round(ipc2221_temp_rise_c(eff_cur_a, eff_nw, layer_oz, internal=is_internal), 1) if eff_cur_a is not None else None,
                "est_resistance_mohm": round(r_mohm, 2),
                "est_ir_drop_mv": round(eff_cur_a * r_mohm, 2) if eff_cur_a is not None else None,
                "severity": sev,
                "message": (
                    f"Power pour '{net}' on {layer} pinches to {nw:.3f} mm ({p_webs} web(s), eff {eff_nw:.3f} mm) "
                    f"at {res['at_mm']}"
                    + (f" (J={j_val:.1f} A/mm^2)" if j_val is not None else "")
                ),
            })
    return findings, min_neck_global, peak_j, max_dt


def _build_layer_components(
    net: str,
    segs_by_layer: dict[str, list[dict[str, Any]]],
    arcs_by_layer: dict[str, list[dict[str, Any]]],
    zones: list[dict[str, Any]],
    net_pads: list[tuple[str, dict[str, Any]]],
    copper_layers: list[str],
    max_neck_len: float,
) -> dict[str, list[dict[str, Any]]]:
    """Group same-layer copper primitives for a power net into connected components."""
    all_layers = set(segs_by_layer) | set(arcs_by_layer)
    for z in zones:
        all_layers.update(str(ly) for ly in (z.get("layers") or ()))
    for _, p in net_pads:
        for ly in copper_layers:
            if _pad_on_layer(p, ly):
                all_layers.add(ly)

    comps_by_layer: dict[str, list[dict[str, Any]]] = {}
    for layer in sorted(all_layers):
        prims: list[dict[str, Any]] = []
        for s in segs_by_layer.get(layer, ()):
            prims.append({"kind": "seg", "pts": [s["start"], s["end"]], "width": float(s.get("width") or 0.0), "len": math.hypot(s["end"][0] - s["start"][0], s["end"][1] - s["start"][1])})
        for a in arcs_by_layer.get(layer, ()):
            prims.append({"kind": "arc", "pts": [a["start"], a["end"]], "width": float(a.get("width") or 0.0), "len": _arc_len_approx(a["start"], a["mid"], a["end"])})
        for z in zones:
            polys = [fp["points"] for fp in (z.get("filled_polygons") or ()) if fp.get("layer") == layer and len(fp.get("points") or ()) >= 3]
            if not polys and layer in (z.get("layers") or ()) and len(z.get("polygon") or ()) >= 3:
                polys = [z["polygon"]]
            for poly in polys:
                prims.append({"kind": "poly", "poly": poly, "pts": [], "len": 0.0})
        poly_prims = [it for it in prims if it["kind"] == "poly"]
        poly_count = len(poly_prims)
        max_poly_area = max(
            ((_poly_bbox(it["poly"])[2] - _poly_bbox(it["poly"])[0]) * (_poly_bbox(it["poly"])[3] - _poly_bbox(it["poly"])[1]) for it in poly_prims),
            default=0.0,
        )
        for it in poly_prims:
            it["major"] = (poly_count <= 1) or (not _is_minor_pour_fragment(it["poly"], max_poly_area))
        for ref, p in net_pads:
            if _pad_on_layer(p, layer):
                prims.append({"kind": "pad", "ref": ref, "pad": p, "pts": [p["at"]], "len": 0.0})
        if not prims:
            continue

        parent = list(range(len(prims)))

        def _find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def _touch(i: int, j: int) -> bool:
            pi, pj = prims[i], prims[j]
            if pi["kind"] == "poly" and pj["kind"] == "poly":
                return any(_point_in_poly(pt, pj["poly"]) for pt in pi["poly"][::max(1, len(pi["poly"]) // 8)])
            if pi["kind"] == "poly":
                return any(_point_in_poly(pt, pi["poly"]) for pt in pj["pts"])
            if pj["kind"] == "poly":
                return any(_point_in_poly(pt, pj["poly"]) for pt in pi["pts"])
            for ax, ay in pi["pts"]:
                tol = 0.10
                if pi["kind"] == "pad":
                    tol += 0.5 * math.hypot(*pi["pad"].get("size", (0.5, 0.5)))
                for bx, by in pj["pts"]:
                    t2 = tol + (0.5 * math.hypot(*pj["pad"].get("size", (0.5, 0.5))) if pj["kind"] == "pad" else 0.0)
                    if math.hypot(ax - bx, ay - by) <= t2:
                        return True
            return False

        for i in range(len(prims)):
            for j in range(i + 1, len(prims)):
                if _find(i) != _find(j) and _touch(i, j):
                    parent[_find(j)] = _find(i)

        grouped: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for idx, pr in enumerate(prims):
            grouped[_find(idx)].append(pr)

        layer_comps: list[dict[str, Any]] = []
        for items in grouped.values():
            pads_here = [it for it in items if it["kind"] == "pad"]
            seg_len = sum(it["len"] for it in items)
            polys_here = [it["poly"] for it in items if it["kind"] == "poly"]
            has_major_poly = any(it.get("major") for it in items if it["kind"] == "poly")
            active_pwr_refs = {it["ref"] for it in pads_here if _ACTIVE_OR_PWR_REF_RE.match(it["ref"])}
            if zones:
                is_trunk = has_major_poly or seg_len >= 8.0 or len(active_pwr_refs) >= 2
            else:
                has_pwr_pad = bool(active_pwr_refs)
                is_trunk = (
                    len(active_pwr_refs) >= 2
                    or seg_len >= 8.0
                    or has_major_poly
                    or (has_pwr_pad and seg_len > max_neck_len)
                )
            layer_comps.append({"layer": layer, "items": items, "polys": polys_here, "is_trunk": is_trunk})
        comps_by_layer[layer] = layer_comps
    return comps_by_layer


def _pt_to_seg_dist(pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 <= 1e-18:
        return math.hypot(pt[0] - a[0], pt[1] - a[1])
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / l2))
    return math.hypot(pt[0] - (a[0] + t * dx), pt[1] - (a[1] + t * dy))


def _pt_hits_comp(pt: tuple[float, float], comp: dict[str, Any]) -> bool:
    px, py = pt
    for poly in comp["polys"]:
        if _point_in_poly(pt, poly):
            return True
    for it in comp["items"]:
        if it["kind"] == "pad":
            pw, ph = it["pad"].get("size") or (0.5, 0.5)
            if math.hypot(px - it["pts"][0][0], py - it["pts"][0][1]) <= 0.5 * math.hypot(pw, ph) + 0.20:
                return True
        elif it["kind"] == "seg":
            if _pt_to_seg_dist(pt, it["pts"][0], it["pts"][1]) <= 0.5 * float(it.get("width") or 0.0) + 0.25:
                return True
        elif it["kind"] == "arc":
            tol = 0.5 * float(it.get("width") or 0.0) + 0.25
            if any(math.hypot(px - qx, py - qy) <= tol for qx, qy in it["pts"]):
                return True
    return False


def _check_via_capacities(
    net: str,
    segs_by_layer: dict[str, list[dict[str, Any]]],
    arcs_by_layer: dict[str, list[dict[str, Any]]],
    zones: list[dict[str, Any]],
    net_vias: list[dict[str, Any]],
    net_pads: list[tuple[str, dict[str, Any]]],
    copper_layers: list[str],
    params: dict[str, Any],
) -> tuple[list[dict[str, Any]], int, float | None, float | None]:
    """Flag under-stitched inter-layer transitions on current-carrying power trunks."""
    cur_a = (params.get("rail_currents_a") or {}).get(net, params.get("power_current_a"))
    if cur_a is None or cur_a <= 0.0:
        return [], len(net_vias), None, None

    temp_rise = float(params["temp_rise_c"])
    max_j = params.get("max_current_density_a_mm2")
    max_neck_len = float(params["max_neckdown_len_mm"])
    comps_by_layer = _build_layer_components(net, segs_by_layer, arcs_by_layer, zones, net_pads, copper_layers, max_neck_len)

    bridges: list[tuple[tuple[float, float], float, list[str]]] = []
    for v in net_vias:
        vly = [ly for ly in copper_layers if _via_reaches_layer(v, ly, copper_layers)]
        bridges.append((v["at"], float(v.get("drill") or 0.3), vly))
    for _, p in net_pads:
        if p.get("type") == "thru_hole":
            drill = float(p.get("drill") or 0.8)
            if drill > 0.0:
                bridges.append((p["at"], drill, list(copper_layers)))

    seen_bridge_sets: set[frozenset[tuple[int, int]]] = set()
    findings: list[dict[str, Any]] = []
    peak_j: float | None = None
    max_dt: float | None = None
    all_layers = sorted(comps_by_layer.keys())

    for l1 in all_layers:
        for comp in comps_by_layer[l1]:
            if not comp["is_trunk"]:
                continue
            by_other_layer: dict[str, list[tuple[tuple[float, float], float]]] = defaultdict(list)
            for bpt, drill, b_layers in bridges:
                if l1 not in b_layers or not _pt_hits_comp(bpt, comp):
                    continue
                for l2 in b_layers:
                    if l2 == l1 or l2 not in comps_by_layer:
                        continue
                    if any(c2["is_trunk"] and _pt_hits_comp(bpt, c2) for c2 in comps_by_layer[l2]):
                        by_other_layer[l2].append((bpt, drill))
            for l2, items in by_other_layer.items():
                key = frozenset((round(pt[0] * 100), round(pt[1] * 100)) for pt, _ in items)
                if not key or key in seen_bridge_sets:
                    continue
                seen_bridge_sets.add(key)
                cap_a = sum(via_max_current_a(d, temp_rise) for _, d in items)
                area = sum(via_barrel_area_mm2(d) for _, d in items)
                if area <= 0.0:
                    continue
                j_via = cur_a / area
                min_d = min(d for _, d in items)
                one_cap = via_max_current_a(min_d, temp_rise)
                rec_n = max(len(items), int(math.ceil(cur_a / max(1e-6, one_cap))))
                area_mil2 = area / (MM_PER_MIL * MM_PER_MIL)
                est_dt = (cur_a / (0.024 * (area_mil2**0.725))) ** (1.0 / 0.44)
                peak_j = max(peak_j or 0.0, j_via)
                max_dt = max(max_dt or 0.0, est_dt)
                if cap_a < 0.95 * cur_a or (max_j is not None and j_via > float(max_j)):
                    avg_x = sum(pt[0] for pt, _ in items) / len(items)
                    avg_y = sum(pt[1] for pt, _ in items) / len(items)
                    findings.append({
                        "kind": "via_capacity",
                        "net": net,
                        "layer": f"{l1}<->{l2}",
                        "at_mm": [round(avg_x, 2), round(avg_y, 2)],
                        "via_count": len(items),
                        "min_drill_mm": round(min_d, 3),
                        "total_barrel_area_mm2": round(area, 4),
                        "assumed_current_a": round(cur_a, 3),
                        "via_capacity_a": round(cap_a, 3),
                        "recommended_via_count": rec_n,
                        "current_density_a_mm2": round(j_via, 1),
                        "est_temp_rise_c": round(est_dt, 1),
                        "severity": "warning",
                        "message": (
                            f"Power net '{net}' transitions {l1}<->{l2} via {len(items)} barrel(s) "
                            f"(capacity {cap_a:.2f} A < {cur_a:.2f} A, J={j_via:.1f} A/mm^2); "
                            f"recommend >= {rec_n} vias."
                        ),
                    })
    return findings, len(net_vias), peak_j, max_dt


def check_power_copper_necking(
    board_data: dict[str, Any],
    *,
    pro_netclasses: dict[str, set[str]] | None = None,
    pro_patterns: list[tuple[str, str]] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run PI-001 trace-neck, pour-neck, and via-capacity checks across power nets."""
    eff_params = params if params is not None else resolve_power_audit_params()
    copper_layers = list(board_data.get("copper_layers") or ["F.Cu", "B.Cu"])
    all_zones = list(board_data.get("copper_zones") or ())

    segs_net_ly: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    arcs_net_ly: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    vias_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    zones_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    pads_by_net: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)

    for s in board_data.get("segments") or ():
        if s.get("net"):
            segs_net_ly[s["net"]][s["layer"]].append(s)
    for a in board_data.get("arcs") or ():
        if a.get("net"):
            arcs_net_ly[a["net"]][a["layer"]].append(a)
    for v in board_data.get("vias") or ():
        if v.get("net"):
            vias_by_net[v["net"]].append(v)
    for z in all_zones:
        if z.get("net"):
            zones_by_net[z["net"]].append(z)
    footprints_by_ref: dict[str, dict[str, Any]] = {}
    for fp in board_data.get("footprints") or ():
        if fp.get("dnp"):
            continue
        ref = str(fp.get("ref") or "")
        if ref:
            footprints_by_ref[ref] = fp
        for p in fp.get("pads") or ():
            if p.get("net"):
                pads_by_net[p["net"]].append((ref, p))

    copper_nets = sorted(set(segs_net_ly) | set(arcs_net_ly) | set(zones_by_net) | set(vias_by_net))
    explicit_rails = set((eff_params.get("rail_currents_a") or {}).keys())
    pwr_nets = [
        n for n in copper_nets
        if n in explicit_rails or is_power_audit_net(n, pro_netclasses=pro_netclasses, pro_patterns=pro_patterns)
    ]

    all_findings: list[dict[str, Any]] = []
    rails: list[dict[str, Any]] = []
    for net in pwr_nets:
        net_pad_dicts = [p for _, p in pads_by_net.get(net, ())]
        f_tr, min_tw, j_tr, dt_tr = _check_trace_necks(
            net, segs_net_ly.get(net, {}), arcs_net_ly.get(net, {}), net_pad_dicts, copper_layers, eff_params,
            zones=zones_by_net.get(net, ()), net_vias=vias_by_net.get(net, ()),
            pads_with_ref=pads_by_net.get(net, ()), footprints_by_ref=footprints_by_ref,
        )
        f_pr, min_pn, j_pr, dt_pr = _check_pour_necks(
            net, zones_by_net.get(net, ()), all_zones, board_data, copper_layers, eff_params,
            net_vias=vias_by_net.get(net, ()), net_pads=net_pad_dicts,
        )
        f_va, v_cnt, j_va, dt_va = _check_via_capacities(
            net, segs_net_ly.get(net, {}), arcs_net_ly.get(net, {}), zones_by_net.get(net, ()),
            vias_by_net.get(net, ()), pads_by_net.get(net, ()), copper_layers, eff_params,
        )
        nf = f_tr + f_pr + f_va
        all_findings.extend(nf)
        js = [x for x in (j_tr, j_pr, j_va) if x is not None]
        dts = [x for x in (dt_tr, dt_pr, dt_va) if x is not None]
        cur_a = (eff_params.get("rail_currents_a") or {}).get(net, eff_params.get("power_current_a"))
        status = "warning" if any(x["severity"] == "warning" for x in nf) else ("info" if nf else "ok")
        rails.append({
            "net": net,
            "assumed_current_a": round(float(cur_a), 3) if cur_a is not None else None,
            "min_trace_width_mm": round(min_tw, 3) if min_tw is not None else None,
            "min_pour_neck_mm": round(min_pn, 3) if min_pn is not None else None,
            "via_count": v_cnt,
            "peak_current_density_a_mm2": round(max(js), 1) if js else None,
            "max_est_temp_rise_c": round(max(dts), 1) if dts else None,
            "findings_count": len(nf),
            "status": status,
        })

    return {"params": eff_params, "findings": all_findings, "rails": rails}


__all__ = [
    "COPPER_MIL_PER_OZ",
    "COPPER_MM_PER_OZ",
    "COPPER_RHO_20C_OHM_MM",
    "COPPER_TEMP_COEFF",
    "DEFAULT_BARREL_THICKNESS_MM",
    "DEFAULT_COPPER_OZ",
    "DEFAULT_INNER_COPPER_OZ",
    "DEFAULT_MAX_NECKDOWN_LEN_MM",
    "DEFAULT_TEMP_RISE_C",
    "MM_PER_MIL",
    "analyze_polygon_min_neck_mm",
    "check_power_copper_necking",
    "dc_current_density_a_mm2",
    "dc_resistance_mohm",
    "ipc2221_max_current_a",
    "ipc2221_required_width_mm",
    "ipc2221_temp_rise_c",
    "is_power_audit_net",
    "load_pro_power_width_mm",
    "resolve_layer_copper_oz",
    "resolve_power_audit_params",
    "via_barrel_area_mm2",
    "via_max_current_a",
]
