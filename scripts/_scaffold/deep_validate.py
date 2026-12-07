"""Deep pre-flight validation: Pin-to-Pad consistency & beginner subcircuit checks (stdlib only)."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from _sexp import find_all_sub, find_sub, is_gnd_name, parse_sexp, parse_xy

from .footprints import find_footprint_dirs, resolve_footprint_file
from .symbols import find_symbol_dirs, load_library_symbol, resolve_component_pins_with_symbol

_PWR_KEYWORDS = (
    "3V3",
    "3.3V",
    "5V",
    "12V",
    "24V",
    "1V8",
    "1.8V",
    "2V5",
    "VCC",
    "VDD",
    "VIN",
    "VBUS",
    "VBAT",
    "VM",
    "AVCC",
    "DVCC",
    "PVCC",
    "VSYS",
)
_DIY_FINE_PITCH_TOKENS = (
    "0201",
    "0402",
    "0603",
    "QFN",
    "DFN",
    "BGA",
    "WLCSP",
    "LGA",
    "TSSOP",
    "MSOP",
    "SSOP",
    "LQFP",
    "TQFP",
    "P0.4MM",
    "P0.5MM",
    "P0.65MM",
)
_EP_NAMES = frozenset({"EP", "PAD", "EXP", "EPAD", "GND_PAD", "THERMAL", "0"})
_I2C_NET_RE = re.compile(r"(?:^|_)(?:SDA|SCL)(?:$|_?\d+$)|^I2C\d*_(?:SDA|SCL)$", re.IGNORECASE)
_ACTIVE_OSC_RE = re.compile(r"(?:OSC|MEMS|TCXO|VCXO|CLOCK|CLK_OSC)", re.IGNORECASE)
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


def _parse_cap_uf(value: str | None) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    m_si = _SI_CAP_RE.search(text)
    if m_si:
        scale = _CAP_UNIT_SCALE_UF.get(m_si.group(2)[0].lower())
        if scale is not None:
            return float(m_si.group(1)) * scale
    m_rkm = _RKM_CAP_RE.search(text)
    if m_rkm:
        scale = _CAP_UNIT_SCALE_UF.get(m_rkm.group(2).lower())
        if scale is not None:
            return float(f"{m_rkm.group(1)}.{m_rkm.group(3)}") * scale
    return None


def _is_power_net(net_name: str, net_to_class: dict[str, str]) -> bool:
    if not net_name or is_gnd_name(net_name):
        return False
    if net_to_class.get(net_name) == "POWER":
        return True
    upper = net_name.upper()
    return any(tok in upper for tok in _PWR_KEYWORDS)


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


def _match_waiver(finding: dict[str, Any], waivers: list[dict[str, str]]) -> dict[str, str] | None:
    rid = str(finding.get("rule_id", "")).upper()
    candidates = [
        str(finding.get(k, "")).lower()
        for k in ("target", "ref", "net", "pad")
        if finding.get(k)
    ]
    for w in waivers:
        if w["rule_id"] != rid:
            continue
        wt = w["target"].lower()
        if not wt or any(wt == c or wt in c for c in candidates):
            return w
    return None


def _load_contract_waivers(contract: dict[str, Any]) -> list[dict[str, str]]:
    ver = contract.get("verification")
    if not isinstance(ver, dict):
        return []
    raw_waivers = ver.get("waivers")
    if not isinstance(raw_waivers, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw_waivers:
        if not isinstance(entry, dict):
            continue
        rid = str(entry.get("rule_id", "")).strip().upper()
        reason = str(entry.get("reason", "")).strip()
        target = str(entry.get("target", "")).strip()
        if rid and reason:
            out.append({"rule_id": rid, "target": target, "reason": reason})
    return out


def run_deep_validation(
    contract: dict[str, Any],
    *,
    footprints_dirs: list[Path] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
) -> dict[str, Any]:
    """Run Pin-to-Pad consistency checks and beginner subcircuit sanity checks on a normalized contract."""
    errors: list[dict[str, Any]] = []
    raw_warnings: list[dict[str, Any]] = []

    fp_dirs = [] if no_kicad_lib else (footprints_dirs if footprints_dirs is not None else find_footprint_dirs())
    sym_dirs = [] if no_kicad_lib else (symbols_dirs if symbols_dirs is not None else find_symbol_dirs())
    sym_file_cache: dict[Path, dict[str, list]] = {}

    symbol_resolution: dict[str, str] = {}
    footprint_resolution: dict[str, str] = {}
    resolved_comp_pins: dict[str, dict[str, str]] = {}
    resolved_comp_nc: dict[str, set[str]] = {}
    min_smd_pitch_by_ref: dict[str, float] = {}

    # 1. Symbol resolution & Pin-to-Pad consistency per component
    for comp in contract["components"]:
        ref = comp["ref"]
        lid = comp["lib_id"]
        fp_spec = comp["footprint"]

        sym_info = None
        if not no_kicad_lib and sym_dirs:
            sym_info, fb_reason = load_library_symbol(lid, sym_dirs, file_cache=sym_file_cache)
            symbol_resolution[ref] = "official_single_unit" if sym_info is not None else f"fallback: {fb_reason}"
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
        smd_pts = [p["at"] for p in pads if p.get("type") == "smd"]
        if len(smd_pts) >= 2:
            min_pitch = float("inf")
            for idx_a in range(len(smd_pts)):
                ax, ay = smd_pts[idx_a]
                for idx_b in range(idx_a + 1, len(smd_pts)):
                    bx, by = smd_pts[idx_b]
                    d = math.hypot(bx - ax, by - ay)
                    if d > 1e-4 and d < min_pitch:
                        min_pitch = d
            if math.isfinite(min_pitch):
                min_smd_pitch_by_ref[ref] = round(min_pitch, 4)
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

        nc_set = resolved_comp_nc[ref]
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

    # 2. Beginner Subcircuit Sanity Checks (VAL-CKT-001..006)
    net_to_class: dict[str, str] = contract.get("net_to_class", {})
    net_endpoints: dict[str, list[str]] = defaultdict(list)

    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        nc_set = resolved_comp_nc[ref]
        for pnum, net_name in resolved_comp_pins[ref].items():
            if net_name and pnum not in nc_set:
                net_endpoints[net_name].append(f"{ref}.{pnum}")
    for hole in contract["mounting_holes"]:
        if hole["net"]:
            net_endpoints[hole["net"]].append(f"{hole['ref']}.1")
    for pour in contract.get("pours", []):
        if pour["net"]:
            net_endpoints[pour["net"]].append(f"POUR:{pour['layer']}")

    # VAL-CKT-001: single-pin dangling nets
    for net_name, eps in sorted(net_endpoints.items()):
        if len(eps) != 1:
            continue
        up = net_name.upper()
        ep = eps[0]
        ep_ref = ep.split(".", 1)[0]
        if up.startswith(("TP", "TEST", "NC", "N/C")) or ep_ref.upper().startswith(("TP", "FID")):
            continue
        raw_warnings.append(
            {
                "rule_id": "VAL-CKT-001",
                "severity": "warning",
                "net": net_name,
                "ref": ep_ref,
                "target": net_name,
                "message": f"Dangling single-pin net '{net_name}' connected only at {ep} (possible typo or missing connection)",
            }
        )

    # Collect non-DNP decoupling caps & resistors & cap-to-GND nets
    decoupling_pwr_nets: set[str] = set()
    resistor_pullups: set[str] = set()
    gnd_shunt_cap_nets: set[str] = set()

    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        nc_set = resolved_comp_nc[ref]
        active_nets = {n for p, n in resolved_comp_pins[ref].items() if n and p not in nc_set}
        has_gnd = any(is_gnd_name(n) for n in active_nets)
        pwr_nets = {n for n in active_nets if _is_power_net(n, net_to_class)}

        if re.match(r"^C\d+", ref, re.IGNORECASE):
            if has_gnd:
                for n in active_nets:
                    if not is_gnd_name(n):
                        gnd_shunt_cap_nets.add(n)
                cap_uf = _parse_cap_uf(comp.get("value", ""))
                if cap_uf is None or cap_uf < 4.7:
                    decoupling_pwr_nets.update(pwr_nets)
        elif re.match(r"^R\d+", ref, re.IGNORECASE):
            if pwr_nets:
                for n in active_nets:
                    if not _is_power_net(n, net_to_class) and not is_gnd_name(n):
                        resistor_pullups.add(n)

    # VAL-CKT-002 & VAL-CKT-003: IC power/GND & decoupling capacitor checks
    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        if not re.match(r"^(?:U|IC)\d+", ref, re.IGNORECASE):
            continue
        pins_map = resolved_comp_pins[ref]
        if len(pins_map) < 4:
            continue
        nc_set = resolved_comp_nc[ref]
        active_nets = {n for p, n in pins_map.items() if n and p not in nc_set}
        has_gnd = any(is_gnd_name(n) for n in active_nets)
        ic_pwr_nets = {n for n in active_nets if _is_power_net(n, net_to_class)}

        if not has_gnd or not ic_pwr_nets:
            missing = []
            if not ic_pwr_nets:
                missing.append("power rail")
            if not has_gnd:
                missing.append("GND")
            raw_warnings.append(
                {
                    "rule_id": "VAL-CKT-002",
                    "severity": "warning",
                    "ref": ref,
                    "target": ref,
                    "message": f"IC '{ref}' appears to be missing {' and '.join(missing)} pin connection(s)",
                }
            )
        elif not any(pn in decoupling_pwr_nets for pn in ic_pwr_nets):
            raw_warnings.append(
                {
                    "rule_id": "VAL-CKT-003",
                    "severity": "warning",
                    "ref": ref,
                    "target": ref,
                    "message": (
                        f"IC '{ref}' power rail(s) ({', '.join(sorted(ic_pwr_nets))}) lack a decoupling capacitor "
                        "(< 4.7 uF) between rail and GND"
                    ),
                }
            )

    # VAL-CKT-004: I2C pull-up resistor check
    for net_name in sorted(net_endpoints):
        if _I2C_NET_RE.match(net_name) and net_name not in resistor_pullups:
            raw_warnings.append(
                {
                    "rule_id": "VAL-CKT-004",
                    "severity": "warning",
                    "net": net_name,
                    "target": net_name,
                    "message": f"I2C bus net '{net_name}' has no pull-up resistor to a power rail",
                }
            )

    # VAL-CKT-005: Passive crystal load capacitor check
    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        if not re.match(r"^(?:Y|X)\d+", ref, re.IGNORECASE):
            continue
        if _ACTIVE_OSC_RE.search(comp.get("value", "")):
            continue
        nc_set = resolved_comp_nc[ref]
        xtal_nets = sorted({n for p, n in resolved_comp_pins[ref].items() if n and p not in nc_set and not is_gnd_name(n)})
        missing_load = [xn for xn in xtal_nets if xn not in gnd_shunt_cap_nets]
        if xtal_nets and missing_load:
            raw_warnings.append(
                {
                    "rule_id": "VAL-CKT-005",
                    "severity": "warning",
                    "ref": ref,
                    "target": ref,
                    "message": (
                        f"Passive crystal '{ref}' net(s) ({', '.join(missing_load)}) lack load capacitor(s) to GND"
                    ),
                }
            )

    # VAL-CKT-006: DIY single-sided water-wash fine-pitch SMD check
    fab = contract.get("fab") or {}
    is_diy = contract["board"]["layers"] == 1 or fab.get("mode") == "diy-water-wash"
    if is_diy:
        for comp in contract["components"]:
            if comp["dnp"]:
                continue
            ref = comp["ref"]
            fp_upper = comp["footprint"].upper()
            matched_tok = next((tok for tok in _DIY_FINE_PITCH_TOKENS if tok in fp_upper), None)
            min_pitch = min_smd_pitch_by_ref.get(ref)
            pitch_too_fine = min_pitch is not None and min_pitch < 1.27 - 1e-6
            if matched_tok or pitch_too_fine:
                reason_parts: list[str] = []
                if matched_tok:
                    reason_parts.append(matched_tok)
                if pitch_too_fine:
                    reason_parts.append(f"pitch={min_pitch:.2f} mm < 1.27 mm")
                raw_warnings.append(
                    {
                        "rule_id": "VAL-CKT-006",
                        "severity": "warning",
                        "ref": ref,
                        "target": ref,
                        "message": (
                            f"DIY single-sided water-wash board uses fine-pitch footprint '{comp['footprint']}' "
                            f"({', '.join(reason_parts)}) on '{ref}'; switch fab mode to jlcpcb-2l or jlcpcb-4l-highspeed, "
                            "or use 0805/1206/DIP packages"
                        ),
                    }
                )

    # Apply contract verification.waivers to warnings (errors cannot be silently waived)
    waivers = _load_contract_waivers(contract)
    active_warnings: list[dict[str, Any]] = []
    waived_warnings: list[dict[str, Any]] = []
    for w_item in raw_warnings:
        matched = _match_waiver(w_item, waivers) if waivers else None
        if matched is not None:
            copied = dict(w_item)
            copied["waived_by"] = matched
            waived_warnings.append(copied)
        else:
            active_warnings.append(w_item)

    return {
        "errors": errors,
        "warnings": active_warnings,
        "waived_warnings": waived_warnings,
        "error_count": len(errors),
        "warning_count": len(active_warnings),
        "waived_count": len(waived_warnings),
        "symbol_resolution": symbol_resolution,
        "footprint_resolution": footprint_resolution,
    }
