"""Structured ERC/DRC parsers, 4 Iron Laws evaluation, and AI repair suggestion builder."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

if __package__ == "scripts._pipeline":
    from .._scaffold.contract import _rf
    from .._scaffold.netclasses import DIFF_PAIR_NETCLASSES
else:
    from _scaffold.contract import _rf
    from _scaffold.netclasses import DIFF_PAIR_NETCLASSES


def _extract_pos_mm(entry: dict[str, Any]) -> list[float] | None:
    pos = entry.get("pos")
    if isinstance(pos, dict) and "x" in pos and "y" in pos:
        try:
            return [_rf(float(pos["x"])), _rf(float(pos["y"]))]
        except (TypeError, ValueError):
            return None
    items = entry.get("items")
    if isinstance(items, list):
        for sub in items:
            if isinstance(sub, dict):
                sub_pos = sub.get("pos")
                if isinstance(sub_pos, dict) and "x" in sub_pos and "y" in sub_pos:
                    try:
                        return [_rf(float(sub_pos["x"])), _rf(float(sub_pos["y"]))]
                    except (TypeError, ValueError):
                        pass
    return None


def parse_erc_report(erc_json_path: Path | None) -> dict[str, Any]:
    """Parse KiCad 8/9/10 JSON ERC report into structured violation counts and coordinates."""
    if erc_json_path is None or not erc_json_path.is_file():
        return {
            "present": False,
            "error_count": 0,
            "warning_count": 0,
            "violations": [],
        }

    data = json.loads(erc_json_path.read_text(encoding="utf-8-sig"))
    violations: list[dict[str, Any]] = []

    def _collect(raw_list: Any, sheet_name: str) -> None:
        if not isinstance(raw_list, list):
            return
        for v in raw_list:
            if not isinstance(v, dict):
                continue
            sev = str(v.get("severity") or "error").lower()
            violations.append(
                {
                    "type": str(v.get("type") or "erc_violation"),
                    "severity": sev,
                    "description": str(v.get("description") or ""),
                    "at_mm": _extract_pos_mm(v),
                    "sheet": sheet_name,
                }
            )

    for sheet in data.get("sheets") or []:
        if isinstance(sheet, dict):
            _collect(sheet.get("violations"), str(sheet.get("path") or "/"))
    _collect(data.get("violations"), "/")

    error_count = sum(1 for v in violations if v["severity"] == "error")
    warning_count = sum(1 for v in violations if v["severity"] == "warning")
    return {
        "present": True,
        "error_count": error_count,
        "warning_count": warning_count,
        "violations": violations,
    }


def parse_drc_report(drc_json_path: Path | None) -> dict[str, Any]:
    """Parse KiCad 8/9/10 JSON DRC report into violations, parity issues, and unconnected items."""
    if drc_json_path is None or not drc_json_path.is_file():
        return {
            "present": False,
            "error_count": 0,
            "warning_count": 0,
            "unconnected_count": 0,
            "violations": [],
            "unconnected_items": [],
        }

    data = json.loads(drc_json_path.read_text(encoding="utf-8-sig"))
    violations: list[dict[str, Any]] = []
    for bucket in ("violations", "schematic_parity"):
        for v in data.get(bucket) or []:
            if not isinstance(v, dict):
                continue
            sev = str(v.get("severity") or "error").lower()
            violations.append(
                {
                    "source_bucket": bucket,
                    "type": str(v.get("type") or "drc_violation"),
                    "severity": sev,
                    "description": str(v.get("description") or ""),
                    "at_mm": _extract_pos_mm(v),
                }
            )

    unconnected_items: list[dict[str, Any]] = []
    for item in data.get("unconnected_items") or []:
        if isinstance(item, dict):
            unconnected_items.append(
                {
                    "type": str(item.get("type") or "unconnected"),
                    "description": str(item.get("description") or "unconnected item"),
                    "at_mm": _extract_pos_mm(item),
                }
            )
        else:
            unconnected_items.append(
                {
                    "type": "unconnected",
                    "description": str(item),
                    "at_mm": None,
                }
            )

    error_count = sum(1 for v in violations if v["severity"] == "error")
    warning_count = sum(1 for v in violations if v["severity"] == "warning")
    return {
        "present": True,
        "error_count": error_count,
        "warning_count": warning_count,
        "unconnected_count": len(unconnected_items),
        "violations": violations,
        "unconnected_items": unconnected_items,
    }


def _count_si_findings(si_report: dict[str, Any] | None) -> tuple[int, int, int]:
    if not si_report:
        return 0, 0, 0
    summary = si_report.get("summary") or {}
    waived = int(summary.get("waived_count", 0))
    if "error_count" in summary and "warning_count" in summary:
        return int(summary["error_count"]), int(summary["warning_count"]), waived
    catalog = si_report.get("rule_catalog") or {}
    findings_dict = si_report.get("findings") or {}
    cat_to_default_sev: dict[str, str] = {}
    for meta in catalog.values():
        cat = meta.get("category")
        if cat:
            cat_to_default_sev[cat] = str(meta.get("severity") or "warning").lower()
    errors = 0
    warnings = 0
    for cat, items in findings_dict.items():
        default_sev = cat_to_default_sev.get(cat, "warning")
        for item in items or ():
            sev = str(item.get("severity") or default_sev).lower() if isinstance(item, dict) else default_sev
            if sev == "error":
                errors += 1
            elif sev == "warning":
                warnings += 1
    return errors, warnings, waived


def evaluate_iron_laws(
    *,
    erc_report: dict[str, Any],
    drc_report: dict[str, Any],
    connectivity: dict[str, Any],
    diy_errors: list[str],
    si_report: dict[str, Any] | None,
    require_routed: bool,
    si_strict: bool,
    kicad_cli_used: bool,
    pcb_only: bool,
    symbol_fallbacks: list[str],
) -> dict[str, Any]:
    """Evaluate the 4 automated Iron Laws for KiCad Hybrid Designer acceptance."""
    erc_cli_failed = bool(erc_report.get("cli_failed")) or (
        kicad_cli_used and (not pcb_only) and (not erc_report.get("present"))
    )
    erc_skipped = (not kicad_cli_used) or pcb_only or ((not erc_report.get("present")) and (not erc_cli_failed))
    erc_ok = True if pcb_only else ((not erc_cli_failed) and (not erc_skipped) and erc_report["error_count"] == 0)

    drc_cli_failed = bool(drc_report.get("cli_failed")) or (kicad_cli_used and (not drc_report.get("present")))
    drc_skipped = (not kicad_cli_used) or ((not drc_report.get("present")) and (not drc_cli_failed))
    drc_ok = (not drc_cli_failed) and (not drc_skipped) and (drc_report["error_count"] == 0) and (len(diy_errors) == 0)

    ast_incomplete = len(connectivity.get("incomplete_nets") or [])
    ast_shorts = len(connectivity.get("same_layer_shorts") or [])
    drc_unconn = drc_report["unconnected_count"] if drc_report.get("present") else None

    if require_routed:
        routed_ok = (
            (ast_incomplete == 0)
            and (ast_shorts == 0)
            and (True if drc_unconn is None else drc_unconn == 0)
        )
    else:
        routed_ok = ast_shorts == 0

    si_missing = si_report is None
    si_errs, si_warns, si_waived = _count_si_findings(si_report)
    si_ok = (not si_missing) and (si_errs == 0) and ((not si_strict) or si_warns == 0)

    offline_ok = (
        (len(diy_errors) == 0)
        and (ast_shorts == 0)
        and ((not require_routed) or ast_incomplete == 0)
        and si_ok
    )

    if not kicad_cli_used:
        all_passed = False
        status = "partial_no_kicad" if offline_ok else "failed"
    else:
        all_passed = bool(erc_ok and routed_ok and drc_ok and si_ok)
        status = "passed" if all_passed else "failed"

    return {
        "erc_zero_errors": {
            "passed": erc_ok if kicad_cli_used else (True if pcb_only else None),
            "skipped": erc_skipped,
            "cli_failed": erc_cli_failed,
            "returncode": erc_report.get("returncode"),
            "stderr": erc_report.get("stderr", ""),
            "error_count": erc_report["error_count"],
            "warning_count": erc_report["warning_count"],
            "symbol_fallbacks": list(symbol_fallbacks),
        },
        "routed_100_percent": {
            "passed": routed_ok,
            "require_routed": require_routed,
            "drc_unconnected_count": drc_unconn,
            "ast_incomplete_nets": ast_incomplete,
            "same_layer_shorts": ast_shorts,
        },
        "drc_zero_errors": {
            "passed": drc_ok if kicad_cli_used else (len(diy_errors) == 0),
            "skipped": drc_skipped,
            "cli_failed": drc_cli_failed,
            "returncode": drc_report.get("returncode"),
            "stderr": drc_report.get("stderr", ""),
            "error_count": drc_report["error_count"],
            "diy_guardrail_errors": len(diy_errors),
        },
        "si_emc_zero_unwaived": {
            "passed": si_ok,
            "audit_failed": si_missing,
            "si_strict": si_strict,
            "unwaived_errors": si_errs,
            "unwaived_warnings": si_warns,
            "waived_count": si_waived,
        },
        "all_passed": all_passed,
        "status": status,
    }


def _rank_congested_components(stalled_nets, failed_diff_nets, contract):
    trigger_nets = stalled_nets | failed_diff_nets
    unlocked_hits: list[tuple[int, str]] = []
    locked_hits: list[tuple[int, str]] = []
    for comp in contract.get("components") or ():
        if not isinstance(comp, dict):
            continue
        ref = str(comp.get("ref") or "").strip()
        if not ref:
            continue
        pins = comp.get("pins") or {}
        hits = sum(1 for n in pins.values() if str(n or "").strip() in trigger_nets)
        if hits <= 0:
            continue
        if bool(comp.get("locked", False)):
            locked_hits.append((hits, ref))
        else:
            unlocked_hits.append((hits, ref))
    return unlocked_hits, locked_hits


def _format_hotspot_summary(hits_list: list[tuple[int, str]], limit: int = 6) -> tuple[list[str], str, int]:
    ordered = sorted(hits_list, key=lambda x: (-x[0], x[1]))
    refs = [ref for _, ref in ordered]
    detail = ", ".join(f"{ref} ({cnt} pins)" for cnt, ref in ordered[:limit])
    top_hits = ordered[0][0] if ordered else 0
    return refs, detail, top_hits


def _stackup_congestion_hint(contract: dict[str, Any], fab_mode: str, top_hits: int, stalled_count: int) -> str:
    board = contract.get("board") if isinstance(contract.get("board"), dict) else {}
    layers = int(board.get("layers") or 0)
    if layers == 0:
        layers = len(board.get("copper_layers") or ())
    if layers == 0:
        fm = str(fab_mode or "").lower()
        if "2l" in fm or "single" in fm:
            layers = 2
        elif "4l" in fm:
            layers = 4
    if 0 < layers <= 4 and (top_hits >= 5 or stalled_count >= 8):
        return (
            " On a dense <=4-layer board, also consider upgrading to a 6-layer stackup "
            "(smaller 0.40/0.20 mm vias + dedicated inner signal layers) or raising routing.astar.max_expansions."
        )
    return ""


def _build_replacement_advisory_suggestion(
    *,
    connectivity: dict[str, Any],
    routing_stage: dict[str, Any] | None,
    contract: dict[str, Any] | None,
    fab_mode: str = "",
) -> dict[str, Any] | None:
    """Emit structured re-placement diagnostics when >=5 nets stall or diff-pairs fail."""
    if not isinstance(contract, dict) or not (contract.get("components") or ()):
        return None

    unfilled_nets = {
        str(z["net"])
        for z in (connectivity.get("unfilled_pour_zones") or ())
        if isinstance(z, dict) and z.get("net")
    }
    stalled_nets: set[str] = set()
    for net_info in connectivity.get("incomplete_nets") or ():
        net = str((net_info or {}).get("net") or "").strip()
        if net and net not in unfilled_nets:
            stalled_nets.add(net)

    astar_meta = routing_stage.get("astar") if isinstance(routing_stage, dict) else None
    if isinstance(astar_meta, dict):
        for fc in astar_meta.get("failed_connections") or ():
            net = str((fc or {}).get("net") or "").strip()
            if net and net not in unfilled_nets:
                stalled_nets.add(net)

    diff_classes = DIFF_PAIR_NETCLASSES
    net_to_class = dict(contract.get("net_to_class") or {})
    if not net_to_class and isinstance(contract.get("netclasses"), dict):
        for nc_name, nets in contract["netclasses"].items():
            for n in nets or ():
                net_to_class[str(n)] = str(nc_name)

    failed_diff_nets: set[str] = {
        n for n in stalled_nets if str(net_to_class.get(n) or "").upper() in diff_classes
    }
    if isinstance(astar_meta, dict):
        for entry in astar_meta.get("diff_pairs") or ():
            if not isinstance(entry, dict):
                continue
            status = str(entry.get("status") or "").lower()
            if entry.get("routed") is False or status in ("failed", "partial"):
                p_net = str(entry.get("p_net") or "").strip()
                n_net = str(entry.get("n_net") or "").strip()
                pair_name = str(entry.get("pair") or "").strip()
                if p_net:
                    failed_diff_nets.add(p_net)
                if n_net:
                    failed_diff_nets.add(n_net)
                if not p_net and not n_net and pair_name:
                    failed_diff_nets.add(pair_name)

    if len(stalled_nets) < 5 and not failed_diff_nets:
        return None

    unlocked_hits, locked_hits = _rank_congested_components(stalled_nets, failed_diff_nets, contract)

    if not unlocked_hits and not locked_hits:
        return None

    unlocked_refs, unlocked_detail, top_unlocked = _format_hotspot_summary(unlocked_hits)
    locked_refs, locked_detail, top_locked = _format_hotspot_summary(locked_hits)
    hotspots = [
        {"ref": ref, "stalled_pins": cnt, "locked": False}
        for cnt, ref in sorted(unlocked_hits, key=lambda x: (-x[0], x[1]))[:6]
    ] + [
        {"ref": ref, "stalled_pins": cnt, "locked": True}
        for cnt, ref in sorted(locked_hits, key=lambda x: (-x[0], x[1]))[:6]
    ]
    stackup_hint = _stackup_congestion_hint(contract, fab_mode, max(top_unlocked, top_locked), len(stalled_nets))

    reasons: list[str] = []
    if len(stalled_nets) >= 5:
        reasons.append(f"{len(stalled_nets)} incomplete non-pour net(s)")
    if failed_diff_nets:
        reasons.append(f"failed differential-pair net(s) ({', '.join(sorted(failed_diff_nets)[:6])})")
    trigger_summary = " and ".join(reasons)

    if unlocked_refs:
        locked_note = f" (adjacent locked refs: {locked_detail})" if locked_refs else ""
        return {
            "priority": "high",
            "source": "placement",
            "code": "REOPTIMIZE_PLACEMENT",
            "at_mm": None,
            "target": ", ".join(unlocked_refs[:6]),
            "hotspots": hotspots,
            "message": (
                f"Routing stalled with {trigger_summary}; congested unlocked component(s): "
                f"{unlocked_detail}{locked_note}."
            ),
            "suggested_action": (
                "Inspect reports/preview_pcb_top.png, adjust IC orientation / placement.groups / component spacing "
                f"around {', '.join(unlocked_refs[:6])}, and re-run run_pipeline.py with --reoptimize-placement "
                f"(or try a different --seed).{stackup_hint}"
            ),
        }

    return {
        "priority": "high",
        "source": "placement",
        "code": "PLACEMENT_LOCKED_CONGESTION",
        "at_mm": None,
        "target": ", ".join(locked_refs[:6]),
        "hotspots": hotspots,
        "message": (
            f"Routing stalled with {trigger_summary}, and all congested component(s) "
            f"({locked_detail}) have locked=true."
        ),
        "suggested_action": (
            "Inspect reports/preview_pcb_top.png, unlock/rotate/reposition those components in design.json, "
            f"enlarge the board outline, or pin-swap swappable GPIOs before re-running run_pipeline.py.{stackup_hint}"
        ),
    }


def _suggest_validation_and_cli_repairs(deep_validation, suggestions, erc_report, drc_report):
    if deep_validation:
        for err in deep_validation.get("errors") or []:
            suggestions.append(
                {
                    "priority": "high",
                    "source": "deep_validate",
                    "code": str(err.get("rule_id") or "VAL-ERR"),
                    "at_mm": err.get("at_mm"),
                    "target": str(err.get("target") or err.get("ref") or ""),
                    "message": str(err.get("message") or ""),
                    "suggested_action": str(
                        err.get("suggested_action")
                        or "Fix component pins, footprint pad mapping, geometry preflight error, or DIY package size in design.json."
                    ),
                }
            )

    if erc_report.get("cli_failed"):
        rc = erc_report.get("returncode")
        err_msg = str(erc_report.get("stderr") or "").strip()
        suggestions.append(
            {
                "priority": "high",
                "source": "erc",
                "code": "ERC_CLI_CRASH",
                "at_mm": None,
                "target": "/",
                "message": f"kicad-cli sch erc failed (exit {rc}){': ' + err_msg if err_msg else ''}.",
                "suggested_action": "Inspect the generated .kicad_sch syntax / embedded symbols and re-run kicad-cli sch erc.",
            }
        )

    if drc_report.get("cli_failed"):
        rc = drc_report.get("returncode")
        err_msg = str(drc_report.get("stderr") or "").strip()
        suggestions.append(
            {
                "priority": "high",
                "source": "drc",
                "code": "DRC_CLI_CRASH",
                "at_mm": None,
                "target": "",
                "message": f"kicad-cli pcb drc failed (exit {rc}){': ' + err_msg if err_msg else ''}.",
                "suggested_action": "Inspect .kicad_pcb / .kicad_dru / .kicad_pro syntax and re-run kicad-cli pcb drc.",
            }
        )

    for v in erc_report.get("violations") or []:
        if v["severity"] != "error":
            continue
        vtype = v["type"]
        action = "Inspect schematic pin electrical type and net connectivity in design.json / .kicad_sch."
        if "power_pin_not_driven" in vtype:
            action = "Verify power rail driver pin or ensure local KiCad power:PWR_FLAG symbol is resolved."
        suggestions.append(
            {
                "priority": "high",
                "source": "erc",
                "code": vtype,
                "at_mm": v.get("at_mm"),
                "target": v.get("sheet") or "/",
                "message": v.get("description") or vtype,
                "suggested_action": action,
            }
        )

    for v in drc_report.get("violations") or []:
        if v["severity"] != "error":
            continue
        vtype = v["type"]
        action = "Adjust trace geometry, clearance, or component pose in design.json / KiCad GUI."
        if "clearance" in vtype or "short" in vtype:
            action = "Increase spacing between copper items, shift corridor_offset_mm, or lock fixed parts and re-route."
        elif "width" in vtype:
            action = "Increase trace width_mm or NetClass width in calc_impedance.py / design.json."
        suggestions.append(
            {
                "priority": "high",
                "source": "drc",
                "code": vtype,
                "at_mm": v.get("at_mm"),
                "target": "",
                "message": v.get("description") or vtype,
                "suggested_action": action,
            }
        )


def _suggest_connectivity_repairs(
    connectivity, unfilled_nets, fab_mode, freerouting_skipped, suggestions, drc_report, diy_errors,
):
    for net_info in connectivity.get("incomplete_nets") or []:
        net = net_info["net"]
        anchor = net_info["islands"][0]["anchor_mm"] if net_info.get("islands") else None
        if net in unfilled_nets:
            action = (
                f"Net '{net}' has an unfilled pour zone ({unfilled_nets[net]['layer']}). "
                "Run headless zone refill (pcbnew) or press 'B' in KiCad PCB Editor, or add explicit copper routes."
            )
        elif fab_mode == "diy-water-wash":
            action = (
                f"Add declarative route/bus on B.Cu, assign axial free_bridge_refs, or add a JMP* jumper for '{net}'."
            )
        elif freerouting_skipped:
            action = (
                f"Install Java 17+ & freerouting.jar (or import exported .dsn in KiCad/FreeRouting GUI) to route '{net}'."
            )
        else:
            action = f"Add declarative route/bus or refine placement/A* routing for '{net}'."
        suggestions.append(
            {
                "priority": "high",
                "source": "connectivity",
                "code": "INCOMPLETE_NET",
                "at_mm": anchor,
                "target": net,
                "message": f"Net '{net}' split into {net_info['islands_count']} copper islands (min_gap={net_info['min_gap_mm']} mm).",
                "suggested_action": action,
            }
        )

    if not (connectivity.get("incomplete_nets") or []) and drc_report.get("unconnected_items"):
        for item in drc_report["unconnected_items"][:10]:
            suggestions.append(
                {
                    "priority": "high",
                    "source": "drc",
                    "code": "UNCONNECTED_ITEM",
                    "at_mm": item.get("at_mm"),
                    "target": "",
                    "message": item.get("description") or "Unconnected item reported by KiCad DRC",
                    "suggested_action": "Route missing connection or refill copper zones (headless pcbnew refill / GUI 'B').",
                }
            )

    for short in connectivity.get("same_layer_shorts") or []:
        suggestions.append(
            {
                "priority": "high",
                "source": "connectivity",
                "code": "SAME_LAYER_SHORT",
                "at_mm": short.get("at_mm"),
                "target": f"{short['net_a']} / {short['net_b']}",
                "message": f"Same-layer copper crossing between '{short['net_a']}' and '{short['net_b']}' on {short['layer']}.",
                "suggested_action": "Reroute one net via corridor_offset_mm, another copper layer, or a DIY top-side JMP* jumper.",
            }
        )

    for derr in diy_errors:
        suggestions.append(
            {
                "priority": "high",
                "source": "diy_guardrail",
                "code": "DIY_SINGLE_SIDED",
                "at_mm": None,
                "target": "B.Cu",
                "message": derr,
                "suggested_action": "Keep all tracks/zones strictly on B.Cu, remove vias, and maintain >= 0.8 mm trace width.",
            }
        )


def _suggest_return_repairs(findings: dict):
    for item in findings.get("split_plane_crossings") or ():
        net, layer, ref = item["net"], item["layer"], item["reference_layer"]
        before, after = item["before_net"], item["after_net"]
        issue = f"{before} to {after} boundary" if before and after and before != after else f"{item['gap_mm']} mm gap"
        yield {
            "priority": "high" if item["severity"] == "error" else "medium",
            "source": "si_emc", "code": "SI-007", "at_mm": item["at_mm"], "target": net,
            "message": f"{net} on {layer} crosses a {issue} on {ref}.",
            "suggested_action": f"Move the trace over continuous reference copper or repair the zone on {ref} and refill.",
        }
    for item in findings.get("missing_return_stitches") or ():
        target = item["reference_net"]
        yield {
            "priority": "medium", "source": "si_emc", "code": "SI-008",
            "at_mm": item["via_at_mm"], "target": item["net"],
            "message": f"Reference change across {item['reference_layers']} lacks a nearby {target} return via.",
            "suggested_action": f"Check clearance near {item['suggested_at_mm']} and add a {target} via within {item['limit_mm']} mm.",
        }


def _suggest_si_repairs(si_report, suggestions):
    if si_report:
        findings = si_report.get("findings") or {}
        suggestions.extend(_suggest_return_repairs(findings))
        for item in findings.get("acute_or_90deg_bends") or []:
            sev = item.get("severity") or "warning"
            suggestions.append(
                {
                    "priority": "high" if sev == "error" else "medium",
                    "severity": sev,
                    "source": "si_emc",
                    "code": "SI-001",
                    "at_mm": item.get("at_mm"),
                    "target": str(item.get("net") or ""),
                    "message": f"Sharp {item.get('angle_deg')} deg bend on net '{item.get('net')}' ({item.get('layer')}).",
                    "suggested_action": "Enable routing.polish_45deg=true (or run polish_routes.py) / unlock locked 90-deg segments.",
                }
            )
        for item in findings.get("diff_pair_skew_warnings") or []:
            suggestions.append(
                {
                    "priority": "high",
                    "source": "si_emc",
                    "code": "SI-002",
                    "at_mm": None,
                    "target": str(item.get("pair") or ""),
                    "message": (f"Diff pair '{item.get('pair')}' skew {item.get('skew_mm')} mm "
                                f"(limit {item.get('limit_mm')} mm), via difference {item.get('via_diff', 0)}."),
                    "suggested_action": "Match P/N via counts and lengths in design.json routes or via KiCad interactive length tuning.",
                }
            )
        for item in findings.get("missing_return_vias") or []:
            suggestions.append(
                {
                    "priority": "medium",
                    "source": "si_emc",
                    "code": "SI-003",
                    "at_mm": item.get("via_at_mm"),
                    "target": str(item.get("net") or ""),
                    "message": f"HS via on '{item.get('net')}' lacks GND return via within {item.get('limit_mm')} mm.",
                    "suggested_action": "Place a GND stitching via within 2.0 mm of the signal via.",
                }
            )
        for item in findings.get("far_decoupling_caps") or []:
            suggestions.append(
                {
                    "priority": "medium",
                    "source": "si_emc",
                    "code": "SI-004",
                    "at_mm": None,
                    "target": str(item.get("cap") or ""),
                    "message": (
                        f"Decoupling cap '{item.get('cap')}' is {item.get('pad_dist_mm')} mm from "
                        f"'{item.get('nearest_ic')}' (> {item.get('limit_mm')} mm)."
                    ),
                    "suggested_action": (
                        f"Add placement.groups for '{item.get('nearest_ic')}' -> ['{item.get('cap')}'], "
                        "or add a justified waiver in verification.waivers if it is a power-entry cap."
                    ),
                }
            )
        for item in findings.get("keepout_intrusions") or []:
            suggestions.append(
                {
                    "priority": "high",
                    "source": "si_emc",
                    "code": "SI-005",
                    "at_mm": None,
                    "target": str(item.get("zone_name") or item.get("net") or ""),
                    "message": f"Copper trace on '{item.get('net')}' ({item.get('layer')}) enters keepout.",
                    "suggested_action": "Adjust corridor_offset_mm / waypoints_mm or reroute around the keepout zone.",
                }
            )
        for item in findings.get("diff_pair_vias") or []:
            suggestions.append(
                {
                    "priority": "high",
                    "source": "si_emc",
                    "code": "SI-006",
                    "at_mm": item.get("via_at_mm"),
                    "target": str(item.get("pair") or item.get("net") or ""),
                    "message": f"Differential pair '{item.get('pair')}' uses via on '{item.get('net')}'.",
                    "suggested_action": "Keep differential pair on a single reference layer or add a justified waiver.",
                }
            )
        for item in findings.get("power_copper_necking") or []:
            kind = str(item.get("kind") or "")
            net_name = str(item.get("net") or "")
            sev = str(item.get("severity") or "warning").lower()
            if kind == "pour_neck":
                action = (
                    f"Widen the copper pour/island bridge for '{net_name}' on {item.get('layer')} "
                    f"(>= {item.get('required_width_mm')} mm), reduce antipad crowding, or shift foreign vias."
                )
            elif kind == "via_capacity":
                action = (
                    f"Add parallel power stitching vias on '{net_name}' ({item.get('layer')}) "
                    f"up to >= {item.get('recommended_via_count')} vias (or enlarge via drill)."
                )
            else:
                action = (
                    f"Widen '{net_name}' trace on {item.get('layer')} to >= {item.get('required_width_mm')} mm "
                    "or add a parallel copper pour / justified waiver in verification.waivers."
                )
            suggestions.append(
                {
                    "priority": "low" if sev == "info" else "medium",
                    "source": "si_emc",
                    "code": "PI-001",
                    "at_mm": item.get("at_mm"),
                    "target": net_name,
                    "message": str(item.get("message") or f"Power copper necking/current-density advisory on '{net_name}'."),
                    "suggested_action": action,
                }
            )


def _suggest_assembly_repairs(bom_audit, suggestions, cpl_audit):
    if isinstance(bom_audit, dict):
        for item in bom_audit.get("findings") or []:
            sev = str(item.get("severity") or "warning").lower()
            if sev == "info" and not item.get("online_check_skipped"):
                continue
            rid = str(item.get("rule_id") or "BOM-001")
            refs = item.get("refs") or []
            target = ", ".join(str(r) for r in refs[:6]) if refs else str(item.get("lcsc") or "")
            action = (
                "Update LCSC part number in design.json (format C<digits>), keep footprint/value consistent, or check stock."
                if rid == "BOM-001"
                else "Verify LCSC availability/stock online or choose an active alternate part."
            )
            suggestions.append(
                {
                    "priority": "high" if sev == "error" else ("medium" if sev == "warning" else "low"),
                    "source": "bom_audit",
                    "code": rid,
                    "at_mm": None,
                    "target": target,
                    "message": str(item.get("message") or rid),
                    "suggested_action": action,
                }
            )

    if isinstance(cpl_audit, dict):
        for item in cpl_audit.get("findings") or []:
            sev = str(item.get("severity") or "info").lower()
            if sev == "info":
                continue
            ref = str(item.get("ref") or "")
            suggestions.append(
                {
                    "priority": "medium",
                    "source": "cpl_orientation",
                    "code": "CPL-001",
                    "at_mm": None,
                    "target": ref,
                    "message": str(item.get("message") or f"Review CPL orientation for {ref}."),
                    "suggested_action": (
                        f"Inspect fab/cpl_orientation_check.svg and JLCPCB 3D preview, then set jlcpcb_rot_offset on '{ref}' if needed."
                    ),
                }
            )


def build_repair_suggestions(
    *,
    deep_validation: dict[str, Any] | None,
    erc_report: dict[str, Any],
    drc_report: dict[str, Any],
    connectivity: dict[str, Any],
    diy_errors: list[str],
    si_report: dict[str, Any] | None,
    fab_mode: str,
    freerouting_skipped: bool = False,
    board_origin_mm: list[float] | tuple[float, float] | None = None,
    routing_stage: dict[str, Any] | None = None,
    contract: dict[str, Any] | None = None,
    bom_audit: dict[str, Any] | None = None,
    cpl_audit: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build actionable, coordinate-bearing repair suggestions for AI closed-loop iteration."""
    suggestions: list[dict[str, Any]] = []

    _suggest_validation_and_cli_repairs(deep_validation, suggestions, erc_report, drc_report)

    unfilled_nets = {z["net"]: z for z in (connectivity.get("unfilled_pour_zones") or [])}
    _suggest_connectivity_repairs(
        connectivity, unfilled_nets, fab_mode, freerouting_skipped, suggestions, drc_report, diy_errors,
    )

    _suggest_si_repairs(si_report, suggestions)

    _suggest_assembly_repairs(bom_audit, suggestions, cpl_audit)

    replacement_sug = _build_replacement_advisory_suggestion(
        connectivity=connectivity,
        routing_stage=routing_stage,
        contract=contract,
        fab_mode=fab_mode,
    )
    if replacement_sug is not None:
        suggestions.append(replacement_sug)

    if board_origin_mm is not None and len(board_origin_mm) >= 2:
        try:
            ox = float(board_origin_mm[0])
            oy = float(board_origin_mm[1])
            for sug in suggestions:
                at_xy = sug.get("at_mm")
                if isinstance(at_xy, (list, tuple)) and len(at_xy) >= 2:
                    sug["local_mm"] = [_rf(float(at_xy[0]) - ox), _rf(float(at_xy[1]) - oy)]
        except (TypeError, ValueError):
            pass

    return suggestions


__all__ = [
    "build_repair_suggestions",
    "evaluate_iron_laws",
    "parse_drc_report",
    "parse_erc_report",
]
