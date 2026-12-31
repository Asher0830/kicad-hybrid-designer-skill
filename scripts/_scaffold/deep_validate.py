"""Deep pre-flight validation orchestrator: schema, geometry, circuits & waivers (stdlib only)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ._validate_circuits import _parse_cap_uf, validate_circuits
from ._validate_geometry import validate_geometry
from ._validate_schema import (
    _extract_footprint_courtyard,
    _extract_footprint_pads,
    _identify_ep_pads,
    check_ref_identifiers,
    validate_pins_and_footprints,
)
from .footprints import find_footprint_dirs
from .symbols import resolve_symbol_dirs

__all__ = [
    "_extract_footprint_courtyard",
    "_extract_footprint_pads",
    "_identify_ep_pads",
    "_parse_cap_uf",
    "run_deep_validation",
]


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
    """Run Pin-to-Pad consistency, geometry bounds, and beginner subcircuit sanity checks."""
    errors: list[dict[str, Any]] = []
    raw_warnings: list[dict[str, Any]] = []
    raw_infos: list[dict[str, Any]] = []

    fp_dirs = [] if no_kicad_lib else (footprints_dirs if footprints_dirs is not None else find_footprint_dirs())
    sym_dirs = resolve_symbol_dirs(symbols_dirs, no_kicad_lib=no_kicad_lib)

    check_ref_identifiers(contract, errors)
    schema_res = validate_pins_and_footprints(
        contract,
        fp_dirs=fp_dirs,
        sym_dirs=sym_dirs,
        no_kicad_lib=no_kicad_lib,
        errors=errors,
        raw_warnings=raw_warnings,
    )
    validate_geometry(
        contract,
        errors,
        raw_warnings,
        world_pads_by_ref=schema_res.get("world_pads_by_ref"),
        world_courtyards_by_ref=schema_res.get("world_courtyards_by_ref"),
        raw_infos=raw_infos,
        min_smd_pitch_by_ref=schema_res.get("min_smd_pitch_by_ref"),
    )
    validate_circuits(
        contract,
        schema_res["resolved_comp_pins"],
        schema_res["resolved_comp_nc"],
        schema_res["min_smd_pitch_by_ref"],
        raw_warnings,
        sym_pin_names_by_ref=schema_res.get("sym_pin_names_by_ref"),
        sym_pin_elec_types_by_ref=schema_res.get("sym_pin_elec_types_by_ref"),
        raw_infos=raw_infos,
    )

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
        "infos": raw_infos,
        "error_count": len(errors),
        "warning_count": len(active_warnings),
        "waived_count": len(waived_warnings),
        "info_count": len(raw_infos),
        "symbol_resolution": schema_res["symbol_resolution"],
        "footprint_resolution": schema_res["footprint_resolution"],
    }
