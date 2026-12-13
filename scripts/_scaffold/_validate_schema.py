"""Schema, identifier, symbol resolution, and pin-to-pad consistency checks (stdlib only)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from _sexp import find_all_sub, find_sub, parse_sexp, parse_xy

from .footprints import resolve_footprint_file
from .symbols import load_library_symbol, resolve_component_pins_with_symbol

_VALID_REF_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_EP_NAMES = frozenset({"EP", "PAD", "EXP", "EPAD", "GND_PAD", "THERMAL", "0"})


def _extract_footprint_pads(mod_path: Path) -> list[dict[str, Any]]:
    """Extract copper pads (ignoring np_thru_hole and empty-numbered mechanical pads) from a .kicad_mod."""
    ast = parse_sexp(mod_path.read_text(encoding="utf-8", errors="ignore"))
    if not isinstance(ast, list) or not ast or ast[0] != "footprint":
        return []
    pads: list[dict[str, Any]] = []
    for pad in find_all_sub(ast, "pad"):
        pad_num = str(pad[1]).strip() if len(pad) >= 2 else ""
        pad_type = str(pad[2]).strip().lower() if len(pad) >= 3 else ""
        if not pad_num or pad_type == "np_thru_hole":
            continue
        at_xy = parse_xy(find_sub(pad, "at")) or (0.0, 0.0)
        size_sub = find_sub(pad, "size")
        pw, ph = 1.0, 1.0
        if size_sub and len(size_sub) >= 3:
            try:
                pw = float(size_sub[1])
                ph = float(size_sub[2])
            except (TypeError, ValueError):
                pass
        pads.append(
            {
                "num": pad_num,
                "type": pad_type,
                "at": at_xy,
                "area": abs(pw * ph),
            }
        )
    return pads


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


def validate_pins_and_footprints(
    contract: dict[str, Any],
    *,
    fp_dirs: list[Path],
    sym_dirs: list[Path],
    no_kicad_lib: bool,
    errors: list[dict[str, Any]],
    raw_warnings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve component symbols/footprints and run VAL-P2P-001..004 checks."""
    sym_file_cache: dict[Path, dict[str, list]] = {}
    symbol_resolution: dict[str, str] = {}
    footprint_resolution: dict[str, str] = {}
    resolved_comp_pins: dict[str, dict[str, str]] = {}
    resolved_comp_nc: dict[str, set[str]] = {}
    sym_pin_names_by_ref: dict[str, list[str]] = {}
    min_smd_pitch_by_ref: dict[str, float] = {}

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
            continue

        mod_path = resolve_footprint_file(fp_spec, fp_dirs)
        if mod_path is None:
            footprint_resolution[ref] = f"not_found: {fp_spec}"
            continue

        pads = _extract_footprint_pads(mod_path)
        if not pads:
            footprint_resolution[ref] = f"no_copper_pads: {mod_path.name}"
            continue

        footprint_resolution[ref] = str(mod_path.name)
        min_pitch = _check_component_pads(ref, fp_spec, pads, mapped_pins, mapped_nc, errors, raw_warnings)
        if min_pitch is not None:
            min_smd_pitch_by_ref[ref] = min_pitch

    return {
        "symbol_resolution": symbol_resolution,
        "footprint_resolution": footprint_resolution,
        "resolved_comp_pins": resolved_comp_pins,
        "resolved_comp_nc": resolved_comp_nc,
        "sym_pin_names_by_ref": sym_pin_names_by_ref,
        "min_smd_pitch_by_ref": min_smd_pitch_by_ref,
    }
