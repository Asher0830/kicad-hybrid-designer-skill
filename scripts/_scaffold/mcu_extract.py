"""MCU KiCad .kicad_sym auto-extractor with (extends ...) support and VCAP splitting (stdlib only)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .contract import _sort_pin_key
from .symbols import find_symbol_dirs, load_library_symbol

_VCAP_RE = re.compile(r"^VCAP\d*$", re.IGNORECASE)
_VSS_RE = re.compile(r"^(?:VSS|VSSA|VSSUSB|VSSIO\d*|AGND|DGND|PGND|GND)(?:$|_)", re.IGNORECASE)
_VDDA_RE = re.compile(r"^(?:VDDA|VREF\+|AVDD)(?:$|_)", re.IGNORECASE)
_VDD_RE = re.compile(r"^(?:VDD|VDDUSB|VDDIO\d*|VDDMMC|VBAT|VDD\d+|DVDD|VCC)(?:$|_)", re.IGNORECASE)
_NRST_RE = re.compile(r"^(?:NRST|RESET|RST_N|nRESET)$", re.IGNORECASE)
_BOOT_RE = re.compile(r"^(?:BOOT0|BOOT)$", re.IGNORECASE)
_SWD_MAP = {
    "PA13": "SWDIO",
    "PA14": "SWCLK",
    "PB3": "SWO",
    "SWDIO": "SWDIO",
    "SWCLK": "SWCLK",
    "SWO": "SWO",
}
_OSC_MAP = {
    "PH0": "HSE_IN",
    "PH1": "HSE_OUT",
    "PC14": "LSE_IN",
    "PC15": "LSE_OUT",
    "OSC_IN": "HSE_IN",
    "OSC_OUT": "HSE_OUT",
    "OSC32_IN": "LSE_IN",
    "OSC32_OUT": "LSE_OUT",
}


def _classify_mcu_pin(
    pnum: str,
    pname: str,
    elec_type: str,
    state: dict[str, Any],
) -> str:
    clean = re.sub(r"~\{([^}]+)\}", r"\1", str(pname or "").strip())
    base = re.split(r"[(/]", clean, maxsplit=1)[0].strip()
    up = base.upper()
    if _VCAP_RE.match(up) or (elec_type == "power_out" and "VCAP" in clean.upper()):
        state["vcap_idx"] += 1
        net = f"VCAP{state['vcap_idx']}"
        state["vcap_nets"].append(net)
        state["vcap_pins"].append(pnum)
        return net
    if _VSS_RE.match(up):
        state["vss_pins"].append(pnum)
        return "GND"
    if _VDDA_RE.match(up):
        state["vdda_pins"].append(pnum)
        return "VDDA"
    if _VDD_RE.match(up):
        state["vdd_pins"].append(pnum)
        return "+3V3"
    if _NRST_RE.match(up):
        return "NRST"
    if _BOOT_RE.match(up):
        return "BOOT0"
    if up in _SWD_MAP:
        return _SWD_MAP[up]
    if up in _OSC_MAP:
        return _OSC_MAP[up]
    return base if base and base != "~" else f"PIN_{pnum}"


def _build_default_decoupling(
    vdd_count: int,
    vdda_count: int,
    vcap_nets: list[str],
    *,
    cap_start_idx: int = 1,
) -> list[dict[str, Any]]:
    comps: list[dict[str, Any]] = []
    idx = cap_start_idx
    if vdd_count > 0:
        comps.append(
            {
                "ref": f"C{idx}",
                "value": "4.7uF",
                "lib_id": "Device:C",
                "footprint": "Capacitor_SMD:C_0603_1608Metric",
                "pins": {"1": "+3V3", "2": "GND"},
            }
        )
        idx += 1
        for _ in range(min(vdd_count, 16)):
            comps.append(
                {
                    "ref": f"C{idx}",
                    "value": "100nF",
                    "lib_id": "Device:C",
                    "footprint": "Capacitor_SMD:C_0402_1005Metric",
                    "pins": {"1": "+3V3", "2": "GND"},
                }
            )
            idx += 1
    if vdda_count > 0:
        comps.append(
            {
                "ref": "FB1",
                "value": "600R@100MHz",
                "lib_id": "Device:FerriteBead",
                "footprint": "Inductor_SMD:L_0603_1608Metric",
                "pins": {"1": "+3V3", "2": "VDDA"},
            }
        )
        for val in ("1uF", "100nF"):
            comps.append(
                {
                    "ref": f"C{idx}",
                    "value": val,
                    "lib_id": "Device:C",
                    "footprint": "Capacitor_SMD:C_0402_1005Metric",
                    "pins": {"1": "VDDA", "2": "GND"},
                }
            )
            idx += 1
    for vnet in vcap_nets:
        for val, fp in (
            ("2.2uF", "Capacitor_SMD:C_0603_1608Metric"),
            ("100nF", "Capacitor_SMD:C_0402_1005Metric"),
        ):
            comps.append(
                {
                    "ref": f"C{idx}",
                    "value": val,
                    "lib_id": "Device:C",
                    "footprint": fp,
                    "pins": {"1": vnet, "2": "GND"},
                }
            )
            idx += 1
    return comps


def extract_mcu_symbol_contract_stub(
    lib_id: str,
    *,
    ref: str = "U1",
    symbols_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Load an MCU symbol (resolving `(extends ...)`) and emit a Contract v2 component + decoupling stub."""
    search_dirs = find_symbol_dirs(symbols_dirs)
    sym_info, err = load_library_symbol(lib_id, search_dirs)
    if sym_info is None:
        raise ValueError(f"Failed to load MCU symbol '{lib_id}': {err}")

    sym_name = lib_id.split(":", 1)[1] if ":" in lib_id else lib_id
    state: dict[str, Any] = {
        "vcap_idx": 0,
        "vcap_nets": [],
        "vcap_pins": [],
        "vss_pins": [],
        "vdd_pins": [],
        "vdda_pins": [],
    }
    pins_raw = sorted(
        (p for p in sym_info["pins"] if p.get("number")),
        key=lambda p: _sort_pin_key(str(p["number"])),
    )
    pins_map: dict[str, str] = {}
    power_out_pins: list[str] = []
    for p in pins_raw:
        pnum = str(p["number"])
        pname = str(p.get("name") or "")
        etype = str(p.get("elec_type") or "passive")
        if etype == "power_out":
            power_out_pins.append(f"{ref}.{pnum}({pname})")
        pins_map[pnum] = _classify_mcu_pin(pnum, pname, etype, state)

    dec_comps = _build_default_decoupling(
        len(state["vdd_pins"]), len(state["vdda_pins"]), state["vcap_nets"]
    )
    power_nets = ["GND", "+3V3"]
    if state["vdda_pins"]:
        power_nets.append("VDDA")
    power_nets.extend(state["vcap_nets"])

    rail_currents: dict[str, float] = {"GND": 1.0, "+3V3": 1.0}
    if state["vdda_pins"]:
        rail_currents["VDDA"] = 0.1
    for vn in state["vcap_nets"]:
        rail_currents[vn] = 0.2

    return {
        "symbol": lib_id,
        "pin_count": len(pins_map),
        "vcap_nets": state["vcap_nets"],
        "power_summary": {
            "vdd_pins": state["vdd_pins"],
            "vss_pins": state["vss_pins"],
            "vdda_pins": state["vdda_pins"],
            "vcap_pins": state["vcap_pins"],
            "power_out_pins": power_out_pins,
        },
        "netclasses": {
            "POWER": power_nets,
            "HS_CLK": ["HSE_IN", "HSE_OUT"],
        },
        "rail_currents_a": rail_currents,
        "components": [
            {
                "ref": ref,
                "value": sym_name,
                "lib_id": lib_id,
                "footprint": "",
                "pins": pins_map,
            },
            *dec_comps,
        ],
    }
