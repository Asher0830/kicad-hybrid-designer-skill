"""Preflight limits for automatic FPGA routing, before invoking any external tool."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

if __package__ == "scripts._scaffold":
    from .._routing.bga_fanout import MAX_BGA_BALLS
else:
    from _routing.bga_fanout import MAX_BGA_BALLS

_BALL_COUNT = re.compile(r"(?:BGA|FBG|FFG|FGG|FTG|CSGA|CLG)[_-]?(\d{3,4})(?!\d)", re.I)
_DDR3 = re.compile(r"DDR3|MT41[JK]|AS4C\w+16D3|K4B[1248]", re.I)
_ADDRESS = re.compile(r"(?:^|_)(?:A(?:DD?R)?\d+|BA[012]|RAS|CAS|WE)(?:_|$)", re.I)
_VTT = re.compile(r"(?:^|[+_])VTT(?:_|$)", re.I)
PREFLIGHT_TIMEOUT_S = 5.0


def _issue(code: str, target: str, message: str, action: str) -> dict:
    return {
        "code": code, "priority": "high", "severity": "error", "target": target,
        "message": message, "suggested_action": action,
    }


def check_routing_limits(contract: dict, *, timeout_s: float = PREFLIGHT_TIMEOUT_S) -> list[dict]:
    """Reject known unsupported packages or DDR topologies without attempting fanout.

    Package size comes from the footprint identifier. Counting only connected
    pads would let a lightly populated large BGA bypass the capability limit.
    Two DDR chips with shared address lines could be a tree or fly-by; both
    are beyond the supported single-device topology.
    """
    deadline = time.monotonic() + timeout_s
    issues: list[dict] = []
    ddr_address: dict[str, set[str]] = {}
    for component in contract.get("components") or []:
        if time.monotonic() >= deadline:
            issues.append(_issue("LIMIT-TIME", "components", f"Preflight exceeded {timeout_s:g} s.",
                                 "Split the design into smaller boards or run --audit-only."))
            return issues
        ref = component["ref"]
        footprint = component["footprint"].split(":")[-1]
        match = _BALL_COUNT.search(footprint)
        if match and int(match[1]) > MAX_BGA_BALLS:
            issues.append(_issue(
                "LIMIT-BGA", ref, f"{ref}: {match[1]} balls exceed the {MAX_BGA_BALLS}-ball fanout limit.",
                "Choose a supported package or route externally and use --audit-only.",
            ))
        if _DDR3.search(str(component.get("value")) + " " + str(component.get("lib_id"))):
            for net in component["pins"].values():
                if _ADDRESS.search(net):
                    ddr_address.setdefault(net, set()).add(ref)
    shared = sorted(net for net, refs in ddr_address.items() if len(refs) > 1)
    if shared:
        refs = sorted(set().union(*(ddr_address[n] for n in shared)))
        issues.append(_issue(
            "LIMIT-DDR", ", ".join(refs),
            f"Multiple DDR3 devices share {', '.join(shared[:5])}; fly-by/multidrop routing is unsupported.",
            "Use a single DDR3 device or constrain and route the memory interface externally.",
        ))
    if ddr_address:
        for net in contract.get("net_to_id") or {}:
            if _VTT.search(net):
                issues.append(_issue(
                    "LIMIT-VTT", net, f"{net}: DDR3 VTT termination synthesis is unsupported.",
                    "Verify termination values, rail current and placement externally.",
                ))
    return issues


def frontier_report(contract: dict, out_dir: Path) -> dict | None:
    """Persist a usable, explicitly incomplete result even when routing cannot start."""
    start = time.monotonic()
    issues = check_routing_limits(contract)
    if not issues:
        return None
    reports = out_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    preflight = reports / "frontier_preflight.json"
    fixes = reports / "actionable_fixes.txt"
    checklist = {
        "status": "unsupported",
        "timeout_s": PREFLIGHT_TIMEOUT_S,
        "component_count": len(contract["components"]),
        "net_count": len(contract["net_to_id"]) - 1,
        "findings": issues,
    }
    preflight.write_text(json.dumps(checklist, indent=2) + "\n", encoding="utf-8")
    fixes.write_text("".join(
        f"[{i['code']}] {i['message']} -> {i['suggested_action']}\n" for i in issues[:30]
    ), encoding="utf-8")
    unchecked = {"passed": None, "skipped": True, "error_count": None}
    elapsed = round(time.monotonic() - start, 6)
    payload = {
        "schema_version": "1.0", "project": contract["project"], "project_stem": contract["project_stem"],
        "mode": (contract.get("fab") or {}).get("mode"), "out_dir": str(out_dir),
        "files": {"frontier_preflight": str(preflight), "actionable_fixes": str(fixes)},
        "stages": {"routing_preflight": checklist, "routing": {"status": "skipped", "reason": "unsupported"}},
        "stage_timings_s": {"routing_preflight": elapsed},
        "iron_laws": {
            "erc_zero_errors": unchecked,
            "routed_100_percent": {**unchecked, "drc_unconnected_count": None, "ast_incomplete_nets": None},
            "drc_zero_errors": unchecked,
            "si_emc_zero_unwaived": {**unchecked, "unwaived_errors": None, "unwaived_warnings": None, "waived_count": 0},
            "all_passed": False, "status": "failed_preflight",
        },
        "diagnostics": {"routing_preflight": checklist},
        "repair_suggestions": issues, "exports": None, "elapsed_sec": elapsed,
    }
    (reports / "pipeline_report.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload
