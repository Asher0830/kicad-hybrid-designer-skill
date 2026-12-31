"""Electrical sanity and subcircuit checks (VAL-CKT-001..008 & VAL-POUR-001, stdlib only)."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

if __package__ == "scripts._scaffold":
    from .._sexp import is_gnd_name
else:
    from _sexp import is_gnd_name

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
_I2C_NET_RE = re.compile(r"(?:^|_)(?:SDA|SCL)(?:$|_?\d+$)|^I2C\d*_(?:SDA|SCL)$", re.IGNORECASE)
_ACTIVE_OSC_RE = re.compile(r"(?:OSC|MEMS|TCXO|VCXO|CLOCK|CLK_OSC)", re.IGNORECASE)
_OSC_PWR_PIN_RE = re.compile(r"^(?:VDD|VCC|VDDIO|AVDD|DVDD|V\+|PWR|POWER)$", re.IGNORECASE)
_OSC_OUT_PIN_RE = re.compile(r"^(?:OUT|CLK|CLK_OUT|CLKOUT|F_OUT|FOUT|Q|Z|OUTPUT)$", re.IGNORECASE)
_INVERT_PIN_RE = re.compile(r"^(?:XIN|XOUT|XTAL1|XTAL2|XTAL_IN|XTAL_OUT|XI|XO|OSCIN|OSCOUT)$", re.IGNORECASE)
_USBC_CC_RE = re.compile(r"^(?:USB_?|TYPEC_?)?CC[12]$", re.IGNORECASE)
_RKM_CAP_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+)([pnuµμm])(\d+)(?:f)?(?![A-Za-z0-9.])", re.IGNORECASE)
_SI_CAP_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d*)?|\.\d+)\s*([pnuµμm]f?|f)(?![A-Za-z0-9.])", re.IGNORECASE)
_CAP_UNIT_SCALE_UF = {"p": 1e-6, "n": 1e-3, "u": 1.0, "µ": 1.0, "μ": 1.0, "m": 1e3, "f": 1e6}
_CAP_REF_RE = re.compile(r"^C(?:\d+|_)", re.IGNORECASE)
_RES_REF_RE = re.compile(r"^R(?:\d+|_)", re.IGNORECASE)
_IC_REF_RE = re.compile(r"^(?:U|IC)(?:\d+|_)", re.IGNORECASE)
_XTAL_REF_RE = re.compile(r"^(?:Y|X)(?:\d+|_)", re.IGNORECASE)
_JUMPER_OR_PASSIVE_REF_RE = re.compile(r"^(?:J|JP|TP|R|L|FB|C)(?:\d+|_|$)", re.IGNORECASE)
_FINE_PITCH_FP_RE = re.compile(r"(?:QFN|LQFP|TQFP|DFN|BGA|WLCSP|LGA|P0\.[345]MM)", re.IGNORECASE)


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


def _collect_net_endpoints_and_passives(
    contract: dict[str, Any],
    resolved_comp_pins: dict[str, dict[str, str]],
    resolved_comp_nc: dict[str, set[str]],
    net_to_class: dict[str, str],
) -> dict[str, Any]:
    net_endpoints: dict[str, list[str]] = defaultdict(list)
    decoupling_pwr_nets: set[str] = set()
    resistor_pullups: set[str] = set()
    gnd_shunt_cap_nets: set[str] = set()
    cc_gnd_resistor_nets: set[str] = set()

    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        nc_set = resolved_comp_nc[ref]
        for pnum, net_name in resolved_comp_pins[ref].items():
            if net_name and pnum not in nc_set:
                net_endpoints[net_name].append(f"{ref}.{pnum}")
        active_nets = {n for p, n in resolved_comp_pins[ref].items() if n and p not in nc_set}
        has_gnd = any(is_gnd_name(n) for n in active_nets)
        pwr_nets = {n for n in active_nets if _is_power_net(n, net_to_class)}

        if _CAP_REF_RE.match(ref) and has_gnd:
            for n in active_nets:
                if not is_gnd_name(n):
                    gnd_shunt_cap_nets.add(n)
            cap_uf = _parse_cap_uf(comp.get("value", ""))
            if cap_uf is None or cap_uf < 4.7:
                decoupling_pwr_nets.update(pwr_nets)
        elif _RES_REF_RE.match(ref):
            if pwr_nets:
                for n in active_nets:
                    if not _is_power_net(n, net_to_class) and not is_gnd_name(n):
                        resistor_pullups.add(n)
            if has_gnd:
                for n in active_nets:
                    if _USBC_CC_RE.match(n):
                        cc_gnd_resistor_nets.add(n)

    for hole in contract["mounting_holes"]:
        if hole["net"]:
            net_endpoints[hole["net"]].append(f"{hole['ref']}.1")
    for pour in contract.get("pours", []):
        if pour["net"]:
            net_endpoints[pour["net"]].append(f"POUR:{pour['layer']}")

    return {
        "net_endpoints": net_endpoints,
        "decoupling_pwr_nets": decoupling_pwr_nets,
        "resistor_pullups": resistor_pullups,
        "gnd_shunt_cap_nets": gnd_shunt_cap_nets,
        "cc_gnd_resistor_nets": cc_gnd_resistor_nets,
    }


def _check_dangling_nets(net_endpoints: dict[str, list[str]], raw_warnings: list[dict[str, Any]]) -> None:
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


def _check_ic_power_and_decoupling(
    contract: dict[str, Any],
    resolved_comp_pins: dict[str, dict[str, str]],
    resolved_comp_nc: dict[str, set[str]],
    net_to_class: dict[str, str],
    decoupling_pwr_nets: set[str],
    raw_warnings: list[dict[str, Any]],
) -> None:
    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        if not _IC_REF_RE.match(ref):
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


def _check_i2c_pullups(
    net_endpoints: dict[str, list[str]],
    resistor_pullups: set[str],
    raw_warnings: list[dict[str, Any]],
) -> None:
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


def _is_active_oscillator(
    comp: dict[str, Any],
    sym_pin_names: list[str] | tuple[str, ...] = (),
) -> bool:
    """Return True for active CMOS/MEMS/TCXO oscillators via value, lib/footprint prefix, or pin names."""
    if _ACTIVE_OSC_RE.search(str(comp.get("value") or "")):
        return True
    for key in ("lib_id", "symbol", "footprint"):
        if "oscillator:" in str(comp.get(key) or "").lower():
            return True
    pin_names = [
        str(p).strip().lstrip("~")
        for p in (*sym_pin_names, *(comp.get("pins") or {}).keys())
        if str(p).strip()
    ]
    if any(_INVERT_PIN_RE.match(p) for p in pin_names):
        return False
    return any(_OSC_PWR_PIN_RE.match(p) for p in pin_names) and any(_OSC_OUT_PIN_RE.match(p) for p in pin_names)


def _check_crystal_load_caps(
    contract: dict[str, Any],
    resolved_comp_pins: dict[str, dict[str, str]],
    resolved_comp_nc: dict[str, set[str]],
    gnd_shunt_cap_nets: set[str],
    raw_warnings: list[dict[str, Any]],
    *,
    net_to_class: dict[str, str] | None = None,
    decoupling_pwr_nets: set[str] | None = None,
    sym_pin_names_by_ref: dict[str, list[str]] | None = None,
    raw_infos: list[dict[str, Any]] | None = None,
) -> None:
    n2c = net_to_class or {}
    dec_nets = decoupling_pwr_nets or set()
    sym_pins_map = sym_pin_names_by_ref or {}
    for comp in contract["components"]:
        if comp["dnp"]:
            continue
        ref = comp["ref"]
        if not _XTAL_REF_RE.match(ref):
            continue
        nc_set = resolved_comp_nc[ref]
        if _is_active_oscillator(comp, sym_pins_map.get(ref, ())):
            active_nets = {n for p, n in resolved_comp_pins[ref].items() if n and p not in nc_set}
            osc_pwr = sorted(n for n in active_nets if _is_power_net(n, n2c))
            if osc_pwr and (not any(pn in dec_nets for pn in osc_pwr)) and raw_infos is not None:
                raw_infos.append(
                    {
                        "rule_id": "VAL-CKT-005-INFO",
                        "severity": "info",
                        "ref": ref,
                        "target": ref,
                        "message": (
                            f"Active oscillator '{ref}' power rail(s) ({', '.join(osc_pwr)}) lack a decoupling "
                            "capacitor (< 4.7 uF) between rail and GND"
                        ),
                    }
                )
            continue
        xtal_nets = sorted({n for p, n in resolved_comp_pins[ref].items() if n and p not in nc_set and not is_gnd_name(n)})
        missing_load = [xn for xn in xtal_nets if xn not in gnd_shunt_cap_nets]
        if xtal_nets and missing_load:
            raw_warnings.append(
                {
                    "rule_id": "VAL-CKT-005",
                    "severity": "warning",
                    "ref": ref,
                    "target": ref,
                    "message": f"Passive crystal '{ref}' net(s) ({', '.join(missing_load)}) lack load capacitor(s) to GND",
                }
            )


def _check_diy_fine_pitch(
    contract: dict[str, Any],
    min_smd_pitch_by_ref: dict[str, float],
    raw_warnings: list[dict[str, Any]],
) -> None:
    fab = contract.get("fab") or {}
    if not (contract["board"]["layers"] == 1 or fab.get("mode") == "diy-water-wash"):
        return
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


def _check_usbc_cc_resistors(
    net_endpoints: dict[str, list[str]],
    cc_gnd_resistor_nets: set[str],
    raw_warnings: list[dict[str, Any]],
) -> None:
    """Warn if an active USB-C CC1/CC2 net lacks a 5.1k pull-down resistor to GND (VAL-CKT-007)."""
    for net_name in sorted(net_endpoints):
        if _USBC_CC_RE.match(net_name) and net_name not in cc_gnd_resistor_nets:
            raw_warnings.append(
                {
                    "rule_id": "VAL-CKT-007",
                    "severity": "warning",
                    "net": net_name,
                    "target": net_name,
                    "message": f"USB-C CC net '{net_name}' lacks a pull-down resistor (e.g. 5.1k) to GND",
                }
            )


def _check_fine_pitch_fcu_pours(
    contract: dict[str, Any],
    min_smd_pitch_by_ref: dict[str, float],
    raw_warnings: list[dict[str, Any]],
) -> None:
    board = contract.get("board") or {}
    fab_mode = str((contract.get("fab") or {}).get("mode") or "").lower()
    if int(board.get("layers", 2) or 2) < 4 or fab_mode != "jlcpcb-4l-highspeed":
        return
    has_fine = any(p <= 0.50 + 1e-6 for p in min_smd_pitch_by_ref.values()) or any(
        (not comp["dnp"]) and (comp["ref"] not in min_smd_pitch_by_ref) and _FINE_PITCH_FP_RE.search(comp.get("footprint", ""))
        for comp in contract.get("components", [])
    )
    if not has_fine:
        return
    for pour in contract.get("pours", []):
        if pour.get("layer") == "F.Cu" and not bool(pour.get("force", False)):
            raw_warnings.append(
                {
                    "rule_id": "VAL-POUR-001",
                    "severity": "warning",
                    "net": str(pour.get("net") or ""),
                    "target": f"F.Cu:{pour.get('net')}",
                    "message": (
                        "F.Cu copper pour on fine-pitch 4-layer jlcpcb-4l-highspeed board will be omitted "
                        "by default to keep surface escape channels clear (set force=true to override)"
                    ),
                }
            )


def _check_duplicate_power_out(
    contract: dict[str, Any],
    resolved_comp_pins: dict[str, dict[str, str]],
    resolved_comp_nc: dict[str, set[str]],
    sym_pin_elec_types_by_ref: dict[str, dict[str, str]] | None,
    raw_warnings: list[dict[str, Any]],
) -> None:
    """Warn if two or more non-passive power_out pins drive the same net (VAL-CKT-008)."""
    if not sym_pin_elec_types_by_ref:
        return
    drivers_by_net: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for comp in contract.get("components") or ():
        if comp.get("dnp"):
            continue
        ref = str(comp["ref"])
        if _JUMPER_OR_PASSIVE_REF_RE.match(ref):
            continue
        elec_map = sym_pin_elec_types_by_ref.get(ref)
        if not elec_map:
            continue
        nc_set = resolved_comp_nc.get(ref, set())
        for pnum, net_name in resolved_comp_pins.get(ref, {}).items():
            if not net_name or pnum in nc_set:
                continue
            if elec_map.get(str(pnum)) == "power_out":
                drivers_by_net[net_name].add((ref, str(pnum)))
    for net_name in sorted(drivers_by_net):
        drivers = sorted(drivers_by_net[net_name])
        if len(drivers) < 2:
            continue
        driver_list = [f"{r}.{p}" for r, p in drivers]
        raw_warnings.append(
            {
                "rule_id": "VAL-CKT-008",
                "severity": "warning",
                "net": net_name,
                "target": net_name,
                "drivers": driver_list,
                "message": (
                    f"Net '{net_name}' is driven by {len(driver_list)} power_out pins "
                    f"({', '.join(driver_list)}), which will trigger KiCad ERC pin_to_pin errors"
                ),
                "suggested_action": (
                    f"Split '{net_name}' into separate nets (e.g. VCAP1/VCAP2) or review symbol/driver modeling."
                ),
            }
        )


def validate_circuits(
    contract: dict[str, Any],
    resolved_comp_pins: dict[str, dict[str, str]],
    resolved_comp_nc: dict[str, set[str]],
    min_smd_pitch_by_ref: dict[str, float],
    raw_warnings: list[dict[str, Any]],
    *,
    sym_pin_names_by_ref: dict[str, list[str]] | None = None,
    sym_pin_elec_types_by_ref: dict[str, dict[str, str]] | None = None,
    raw_infos: list[dict[str, Any]] | None = None,
) -> None:
    """Run all VAL-CKT-001..008 and VAL-POUR-001 subcircuit sanity checks."""
    net_to_class: dict[str, str] = contract.get("net_to_class", {})
    collected = _collect_net_endpoints_and_passives(
        contract, resolved_comp_pins, resolved_comp_nc, net_to_class
    )
    net_endpoints = collected["net_endpoints"]
    _check_dangling_nets(net_endpoints, raw_warnings)
    _check_ic_power_and_decoupling(
        contract,
        resolved_comp_pins,
        resolved_comp_nc,
        net_to_class,
        collected["decoupling_pwr_nets"],
        raw_warnings,
    )
    _check_i2c_pullups(net_endpoints, collected["resistor_pullups"], raw_warnings)
    _check_crystal_load_caps(
        contract,
        resolved_comp_pins,
        resolved_comp_nc,
        collected["gnd_shunt_cap_nets"],
        raw_warnings,
        net_to_class=net_to_class,
        decoupling_pwr_nets=collected["decoupling_pwr_nets"],
        sym_pin_names_by_ref=sym_pin_names_by_ref,
        raw_infos=raw_infos,
    )
    _check_diy_fine_pitch(contract, min_smd_pitch_by_ref, raw_warnings)
    _check_usbc_cc_resistors(net_endpoints, collected["cc_gnd_resistor_nets"], raw_warnings)
    _check_duplicate_power_out(
        contract, resolved_comp_pins, resolved_comp_nc, sym_pin_elec_types_by_ref, raw_warnings
    )
    _check_fine_pitch_fcu_pours(contract, min_smd_pitch_by_ref, raw_warnings)
