#!/usr/bin/env python3
"""One-command closed-loop PCB pipeline: Validate -> Rules -> Scaffold/ECO -> Place -> Route -> Gate -> Fab Pack."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess  # nosec B404 - invokes sibling stdlib scripts and kicad-cli with explicit arg lists (shell=False)
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from . import calc_impedance, kicad_gate, route_freerouting
    from ._eco import run_forward_eco, write_utf8_no_bom
    from ._pipeline import (
        build_fab_pack,
        build_repair_suggestions,
        check_pcb_connectivity,
        evaluate_iron_laws,
        parse_drc_report,
        parse_erc_report,
    )
    from ._routing.common import RoutingRules
    from ._routing.corridor import route_corridors_on_ast
    from ._routing.polish import polish_pcb_ast
    from ._routing.specctra import export_pcb_to_dsn
    from ._scaffold import build_kicad_pro, run_deep_validation, scaffold_from_contract, validate_and_normalize_contract
    from ._sexp import dump_sexp, parse_sexp
else:
    import calc_impedance
    import kicad_gate
    import route_freerouting
    from _eco import run_forward_eco, write_utf8_no_bom
    from _pipeline import (
        build_fab_pack,
        build_repair_suggestions,
        check_pcb_connectivity,
        evaluate_iron_laws,
        parse_drc_report,
        parse_erc_report,
    )
    from _routing.common import RoutingRules
    from _routing.corridor import route_corridors_on_ast
    from _routing.polish import polish_pcb_ast
    from _routing.specctra import export_pcb_to_dsn
    from _scaffold import build_kicad_pro, run_deep_validation, scaffold_from_contract, validate_and_normalize_contract
    from _sexp import dump_sexp, parse_sexp

VALID_MODES = (
    "diy-water-wash",
    "jlcpcb",
    "jlcpcb-2l",
    "jlcpcb-4l-highspeed",
    "jlcpcb-6l-highspeed",
    "power-motor-emc",
)


def _infer_fab_mode(contract: dict[str, Any], override_mode: str | None) -> str:
    if override_mode:
        return override_mode.strip().lower()
    fab = contract.get("fab") if isinstance(contract.get("fab"), dict) else {}
    if fab and fab.get("mode"):
        return str(fab["mode"]).strip().lower()
    layers = int((contract.get("board") or {}).get("layers") or 2)
    if layers == 1:
        return "diy-water-wash"
    if layers == 4:
        return "jlcpcb-4l-highspeed"
    if layers == 6:
        return "jlcpcb-6l-highspeed"
    return "jlcpcb-2l"


def _effective_contract_for_fab(contract: dict[str, Any], fab_mode: str) -> dict[str, Any]:
    out = copy.deepcopy(contract)
    fab = out.get("fab")
    if not isinstance(fab, dict):
        fab = {}
        out["fab"] = fab
    fab["mode"] = fab_mode
    return out


def _sync_pro_and_dru(
    pcb_path: Path,
    contract: dict[str, Any],
    fab_rules: dict[str, Any],
) -> tuple[Path, Path]:
    pro_path = pcb_path.with_suffix(".kicad_pro")
    dru_path = pcb_path.with_suffix(".kicad_dru")

    if pro_path.is_file():
        try:
            existing_pro = json.loads(pro_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            existing_pro = build_kicad_pro(contract, fab_rules=fab_rules)
        updated_pro = calc_impedance.update_kicad_pro_netclasses(
            existing_pro,
            fab_rules["netclass_settings"],
        )
        # Ensure netclass assignments from contract are reflected
        net_settings = updated_pro.setdefault("net_settings", {})
        assigns = net_settings.setdefault("netclass_assignments", {})
        for net_name, nc_name in contract["net_to_class"].items():
            assigns[net_name] = [nc_name]
    else:
        updated_pro = build_kicad_pro(contract, fab_rules=fab_rules)

    write_utf8_no_bom(pro_path, json.dumps(updated_pro, indent=2) + "\n")
    write_utf8_no_bom(dru_path, fab_rules["merged_dru"])
    return pro_path, dru_path


def _run_subprocess(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)  # nosec B603


def run_pipeline(
    spec_path: Path,
    out_dir: Path,
    *,
    mode: str | None = None,
    force_scaffold: bool = False,
    sync_poses: bool = False,
    skip_deep_validate: bool = False,
    strict_validate: bool = False,
    skip_placement: bool = False,
    reoptimize_placement: bool = False,
    placement_mode: str | None = None,
    seed: int | None = None,
    routing_strategy: str | None = None,
    java_exe: str | None = None,
    jar_path: str | None = None,
    require_routed: bool = True,
    si_strict: bool = False,
    forbid_diff_vias: bool = False,
    skip_kicad_cli: bool = False,
    export_dir: Path | None = None,
    export_anyway: bool = False,
    report_path: Path | None = None,
    footprints_dirs: list[Path] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run the full closed-loop KiCad design pipeline and return `(exit_code, report_dict)`."""
    t0 = time.monotonic()
    spec_path = spec_path.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    reports_dir = out_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    final_report_path = report_path.resolve() if report_path else (reports_dir / "pipeline_report.json")

    raw_data = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    contract = validate_and_normalize_contract(raw_data, default_project=spec_path.stem)
    fab_mode = _infer_fab_mode(contract, mode)
    eff_contract = _effective_contract_for_fab(contract, fab_mode)
    stem = contract["project_stem"]
    sch_path = out_dir / f"{stem}.kicad_sch"
    pcb_path = out_dir / f"{stem}.kicad_pcb"

    stages: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Stage 0: Deep Pre-Flight Validation (Pin-to-Pad + Subcircuit)
    # ------------------------------------------------------------------
    deep_res: dict[str, Any] | None = None
    if skip_deep_validate:
        stages["validate_deep"] = {"status": "skipped"}
    else:
        deep_res = run_deep_validation(
            eff_contract,
            footprints_dirs=footprints_dirs,
            symbols_dirs=symbols_dirs,
            no_kicad_lib=no_kicad_lib,
        )
        deep_failed = deep_res["error_count"] > 0 or (strict_validate and deep_res["warning_count"] > 0)
        stages["validate_deep"] = {
            "status": "failed" if deep_failed else "passed",
            "error_count": deep_res["error_count"],
            "warning_count": deep_res["warning_count"],
            "waived_count": deep_res["waived_count"],
        }
        if deep_failed:
            empty_erc = {"present": False, "error_count": 0, "warning_count": 0, "violations": []}
            empty_drc = {"present": False, "error_count": 0, "warning_count": 0, "unconnected_count": 0, "violations": [], "unconnected_items": []}
            empty_conn = {"checked_nets": 0, "fully_connected_nets": 0, "incomplete_nets": [], "unfilled_pour_zones": [], "same_layer_shorts": [], "all_connected": False}
            suggestions = build_repair_suggestions(
                deep_validation=deep_res,
                erc_report=empty_erc,
                drc_report=empty_drc,
                connectivity=empty_conn,
                diy_errors=[],
                si_report=None,
                fab_mode=fab_mode,
            )
            payload = {
                "schema_version": "1.0",
                "project": contract["project"],
                "project_stem": stem,
                "mode": fab_mode,
                "spec": str(spec_path),
                "out_dir": str(out_dir),
                "files": {},
                "stages": stages,
                "iron_laws": {
                    "erc_zero_errors": {"passed": None, "skipped": True, "error_count": 0, "warning_count": 0, "symbol_fallbacks": []},
                    "routed_100_percent": {"passed": False, "require_routed": require_routed, "drc_unconnected_count": None, "ast_incomplete_nets": 0, "same_layer_shorts": 0},
                    "drc_zero_errors": {"passed": None, "skipped": True, "error_count": 0, "diy_guardrail_errors": 0},
                    "si_emc_zero_unwaived": {"passed": None, "si_strict": si_strict, "unwaived_errors": 0, "unwaived_warnings": 0, "waived_count": 0},
                    "all_passed": False,
                    "status": "failed_preflight",
                },
                "diagnostics": {"deep_validation": deep_res},
                "repair_suggestions": suggestions,
                "exports": None,
                "elapsed_sec": round(time.monotonic() - t0, 3),
            }
            write_utf8_no_bom(final_report_path, json.dumps(payload, indent=2) + "\n")
            return 1, payload

    # ------------------------------------------------------------------
    # Stage 1: Stackup Impedance, IPC-2221 & DRU/PRO Rule Synthesis
    # ------------------------------------------------------------------
    fab_rules = calc_impedance.compute_fab_rules(eff_contract)
    stages["fab_rules"] = {
        "status": "passed",
        "fab_mode": fab_rules["fab_mode"],
        "stackup": fab_rules["stackup"],
        "base_dru_template": fab_rules["base_dru_template"],
    }

    # ------------------------------------------------------------------
    # Stage 2A / 2B: Scaffold (fresh) vs Forward ECO (existing PCB)
    # ------------------------------------------------------------------
    symbol_fallbacks: list[str] = []
    is_existing_pcb = pcb_path.is_file() and not force_scaffold
    if not is_existing_pcb:
        scaffold_meta: dict[str, Any] = {}
        scaffold_from_contract(
            spec_path,
            out_sch=sch_path,
            out_pcb=pcb_path,
            footprints_dirs=footprints_dirs,
            symbols_dirs=symbols_dirs,
            no_kicad_lib=no_kicad_lib,
            meta_out=scaffold_meta,
        )
        symbol_fallbacks = list(scaffold_meta.get("symbol_fallbacks") or [])
        pro_path, dru_path = _sync_pro_and_dru(pcb_path, eff_contract, fab_rules)
        stages["project_sync"] = {
            "status": "passed",
            "action": "scaffold",
            "symbol_fallbacks": symbol_fallbacks,
        }
    else:
        eco_diff = run_forward_eco(
            spec_path,
            pcb_path,
            sch_path=sch_path if sch_path.is_file() else None,
            sync_poses=sync_poses,
            footprints_dirs=footprints_dirs,
            symbols_dirs=symbols_dirs,
            no_kicad_lib=no_kicad_lib,
            dry_run=False,
            no_backup=False,
        )
        eco_diff_path = reports_dir / "eco_diff.json"
        write_utf8_no_bom(eco_diff_path, json.dumps(eco_diff, indent=2) + "\n")
        pro_path, dru_path = _sync_pro_and_dru(pcb_path, eff_contract, fab_rules)
        stages["project_sync"] = {
            "status": "passed",
            "action": "eco_forward",
            "eco_diff_path": str(eco_diff_path),
            "components_added": len(eco_diff["components"]["added"]),
            "components_removed": len(eco_diff["components"]["removed"]),
            "components_updated": len(eco_diff["components"]["updated"]),
            "copper_preserved": eco_diff["copper"]["preserved"],
        }

    # ------------------------------------------------------------------
    # Stage 2C: Constraint-Aware Placement Optimization
    # ------------------------------------------------------------------
    has_movable = any(not c.get("locked", False) for c in eff_contract["components"])
    should_place = (
        has_movable
        and (
            (not is_existing_pcb and not skip_placement)
            or (is_existing_pcb and reoptimize_placement and not skip_placement)
        )
    )
    if should_place:
        place_cfg = eff_contract.get("placement") if isinstance(eff_contract.get("placement"), dict) else {}
        eff_place_mode = placement_mode or place_cfg.get("mode") or ("zero-jumper" if fab_mode == "diy-water-wash" else "balanced")
        eff_seed = seed if seed is not None else int(place_cfg.get("seed", 42))
        place_json = reports_dir / "placement_report.json"
        place_cmd = [
            sys.executable,
            str(SCRIPT_DIR / "optimize_placement.py"),
            "--pcb", str(pcb_path),
            "--contract", str(spec_path),
            "--mode", str(eff_place_mode),
            "--seed", str(eff_seed),
            "--out-pcb", str(pcb_path),
            "--out-json", str(place_json),
        ]
        if not is_existing_pcb:
            place_cmd.append("--no-backup")
        p_res = _run_subprocess(place_cmd)
        if p_res.returncode != 0:
            stages["placement"] = {
                "status": "failed",
                "mode": eff_place_mode,
                "seed": eff_seed,
                "error": (p_res.stderr or p_res.stdout).strip(),
            }
        else:
            p_data = json.loads(place_json.read_text(encoding="utf-8")) if place_json.is_file() else {}
            stages["placement"] = {
                "status": "passed",
                "mode": eff_place_mode,
                "seed": eff_seed,
                "winner": p_data.get("winner"),
                "deltas_count": len(p_data.get("deltas") or []),
                "report_path": str(place_json),
            }
    else:
        reason = "no_unlocked_components" if not has_movable else ("skip_placement" if skip_placement else "eco_preserved_existing_layout")
        stages["placement"] = {"status": "skipped", "reason": reason}

    # ------------------------------------------------------------------
    # Stage 3: Hybrid Routing (Corridor / FreeRouting / Auto) + 45-deg Polish
    # ------------------------------------------------------------------
    routing_cfg = eff_contract.get("routing") if isinstance(eff_contract.get("routing"), dict) else {}
    eff_strategy = (routing_strategy or routing_cfg.get("strategy") or "auto").strip().lower()
    has_corridor_specs = bool(eff_contract.get("routes") or eff_contract.get("buses"))
    polish_enabled = bool(routing_cfg.get("polish_45deg", True))
    chamfer_mm = float(routing_cfg.get("chamfer_mm", 0.5))

    freerouting_skipped = False
    routing_stage: dict[str, Any] = {"strategy": eff_strategy, "corridor": None, "freerouting": None, "polish": None}

    if eff_strategy == "skip":
        routing_stage["status"] = "skipped"
    else:
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        rules = RoutingRules.from_sources(
            pcb_path,
            dru_path=dru_path if dru_path.is_file() else None,
            pro_path=pro_path if pro_path.is_file() else None,
            contract=eff_contract,
        )

        if eff_strategy in ("corridor", "hybrid", "auto") and has_corridor_specs:
            cor_report = route_corridors_on_ast(pcb_root, eff_contract, rules, replace_existing=True)
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
            routing_stage["corridor"] = cor_report

        need_freerouting = False
        if eff_strategy in ("freerouting", "hybrid"):
            need_freerouting = True
        elif eff_strategy == "auto":
            pre_conn = check_pcb_connectivity(pcb_root)
            if not pre_conn["all_connected"] and fab_mode != "diy-water-wash":
                need_freerouting = True

        if need_freerouting:
            fr_env = route_freerouting.check_freerouting_env(explicit_java=java_exe, explicit_jar=jar_path)
            dsn_path = pcb_path.with_suffix(".dsn")
            ses_path = pcb_path.with_suffix(".ses")
            if fr_env["ready"]:
                fr_json = reports_dir / "freerouting_report.json"
                fr_cmd = [
                    sys.executable,
                    str(SCRIPT_DIR / "route_freerouting.py"),
                    "--pcb", str(pcb_path),
                    "--spec", str(spec_path),
                    "--dsn", str(dsn_path),
                    "--ses", str(ses_path),
                    "--no-polish",
                    "--no-backup",
                    "--out-json", str(fr_json),
                ]
                if has_corridor_specs or is_existing_pcb:
                    fr_cmd.append("--protect-existing")
                if java_exe:
                    fr_cmd.extend(["--java", java_exe])
                if jar_path:
                    fr_cmd.extend(["--jar", jar_path])
                fr_proc = _run_subprocess(fr_cmd)
                fr_data = json.loads(fr_json.read_text(encoding="utf-8")) if fr_json.is_file() else {}
                routing_stage["freerouting"] = {
                    "status": "passed" if fr_proc.returncode == 0 else "failed",
                    "returncode": fr_proc.returncode,
                    "detail": fr_data or (fr_proc.stderr or fr_proc.stdout).strip(),
                }
            else:
                dsn_text, dsn_meta = export_pcb_to_dsn(
                    pcb_root,
                    pcb_path=pcb_path,
                    contract=eff_contract,
                    protect_existing=bool(has_corridor_specs or is_existing_pcb),
                )
                write_utf8_no_bom(dsn_path, dsn_text)
                freerouting_skipped = True
                routing_stage["freerouting"] = {
                    "status": "skipped_missing_tool",
                    "dsn_path": str(dsn_path),
                    "dsn_meta": dsn_meta,
                    "missing_reasons": fr_env["missing_reasons"],
                }

        if polish_enabled:
            pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
            polish_summary = polish_pcb_ast(pcb_root, chamfer_mm=chamfer_mm, respect_locked=True, split_junctions=True)
            if polish_summary["splits_performed"] > 0 or polish_summary["bends_chamfered"] > 0:
                write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
            routing_stage["polish"] = polish_summary

        cor_errs = (routing_stage["corridor"] or {}).get("errors") or []
        routing_stage["status"] = "failed" if cor_errs else "passed"

    stages["routing"] = routing_stage

    # ------------------------------------------------------------------
    # Stage 4: Full Verification Gate (ERC + DRC + Connectivity + DIY + SI/EMC)
    # ------------------------------------------------------------------
    final_pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    connectivity = check_pcb_connectivity(final_pcb_root)

    diy_errors = kicad_gate.check_diy_water_wash(pcb_path, 0.8) if fab_mode == "diy-water-wash" else []

    si_out = reports_dir / "si_emc_audit.json"
    audit_cmd = [
        sys.executable,
        str(SCRIPT_DIR / "audit_si_emc.py"),
        "--pcb", str(pcb_path),
        "--pro", str(pro_path),
        "--out-json", str(si_out),
    ]
    ver_cfg = eff_contract.get("verification") if isinstance(eff_contract.get("verification"), dict) else {}
    eff_si_strict = bool(si_strict or ver_cfg.get("si_strict", False))
    if eff_si_strict:
        audit_cmd.append("--strict")
    if forbid_diff_vias or bool(ver_cfg.get("forbid_diff_vias", False)) or fab_mode == "jlcpcb-6l-highspeed":
        audit_cmd.append("--forbid-diff-vias")
    waivers_list = ver_cfg.get("waivers") or []
    if waivers_list:
        waiver_file = reports_dir / "waivers_from_spec.json"
        write_utf8_no_bom(waiver_file, json.dumps({"waivers": waivers_list}, indent=2) + "\n")
        audit_cmd.extend(["--waive", str(waiver_file)])

    _run_subprocess(audit_cmd)
    si_report = json.loads(si_out.read_text(encoding="utf-8-sig")) if si_out.is_file() else None

    kicad_cli = None if skip_kicad_cli else kicad_gate.find_kicad_cli()
    kicad_cli_used = bool(kicad_cli)
    erc_out = reports_dir / "erc_report.json"
    drc_out = reports_dir / "drc_report.json"

    if kicad_cli:
        if sch_path.is_file():
            _run_subprocess([
                kicad_cli, "sch", "erc", "--format", "json",
                "--severity-error", "-o", str(erc_out), str(sch_path),
            ])
        _run_subprocess([
            kicad_cli, "pcb", "drc", "--format", "json",
            "--severity-error", "-o", str(drc_out), str(pcb_path),
        ])

    erc_report = parse_erc_report(erc_out if kicad_cli else None)
    drc_report = parse_drc_report(drc_out if kicad_cli else None)

    iron_laws = evaluate_iron_laws(
        erc_report=erc_report,
        drc_report=drc_report,
        connectivity=connectivity,
        diy_errors=diy_errors,
        si_report=si_report,
        require_routed=require_routed,
        si_strict=eff_si_strict,
        kicad_cli_used=kicad_cli_used,
        pcb_only=not sch_path.is_file(),
        symbol_fallbacks=symbol_fallbacks,
    )

    repair_suggestions = build_repair_suggestions(
        deep_validation=deep_res,
        erc_report=erc_report,
        drc_report=drc_report,
        connectivity=connectivity,
        diy_errors=diy_errors,
        si_report=si_report,
        fab_mode=fab_mode,
        freerouting_skipped=freerouting_skipped,
    )

    stages["verification"] = {
        "status": iron_laws["status"],
        "kicad_cli": kicad_cli,
        "erc_report_path": str(erc_out) if erc_report["present"] else None,
        "drc_report_path": str(drc_out) if drc_report["present"] else None,
        "si_audit_path": str(si_out) if si_out.is_file() else None,
    }

    # ------------------------------------------------------------------
    # Stage 5: Optional Lightweight Manufacturing Pack Export
    # ------------------------------------------------------------------
    exports_manifest: dict[str, Any] | None = None
    export_errors: list[str] = []
    if export_dir is not None:
        export_dir = export_dir.resolve()
        if iron_laws["all_passed"] or export_anyway:
            if kicad_cli:
                export_errors = kicad_gate.export_artifacts(
                    kicad_cli,
                    sch_path if sch_path.is_file() else None,
                    pcb_path,
                    fab_mode,
                    export_dir,
                    spec_path=spec_path,
                )
                exports_manifest = {
                    "export_dir": str(export_dir),
                    "kicad_cli_used": True,
                    "errors": export_errors,
                    "files": sorted(str(p.relative_to(export_dir)) for p in export_dir.rglob("*") if p.is_file()),
                }
            else:
                pack_info = build_fab_pack(
                    fab_mode,
                    export_dir,
                    pcb_path=pcb_path,
                    sch_path=sch_path if sch_path.is_file() else None,
                    contract=eff_contract,
                )
                exports_manifest = {
                    "export_dir": str(export_dir),
                    "kicad_cli_used": False,
                    "errors": [],
                    "fab_pack": pack_info,
                }
            stages["export"] = {"status": "failed" if export_errors else "passed", **exports_manifest}
        else:
            stages["export"] = {
                "status": "skipped_gate_failed",
                "reason": "Export blocked because not all 4 Iron Laws passed (pass --export-anyway to force).",
            }

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "project": contract["project"],
        "project_stem": stem,
        "mode": fab_mode,
        "spec": str(spec_path),
        "out_dir": str(out_dir),
        "files": {
            "sch": str(sch_path) if sch_path.is_file() else None,
            "pcb": str(pcb_path),
            "pro": str(pro_path),
            "dru": str(dru_path),
        },
        "stages": stages,
        "iron_laws": iron_laws,
        "diagnostics": {
            "deep_validation": deep_res,
            "erc": erc_report,
            "drc": drc_report,
            "connectivity": connectivity,
            "diy_guardrail_errors": diy_errors,
            "si_emc": si_report,
        },
        "repair_suggestions": repair_suggestions,
        "exports": exports_manifest,
        "elapsed_sec": round(time.monotonic() - t0, 3),
    }

    write_utf8_no_bom(final_report_path, json.dumps(payload, indent=2) + "\n")

    if export_errors:
        exit_code = 1
    elif iron_laws["all_passed"]:
        exit_code = 0
    elif skip_kicad_cli and iron_laws["status"] == "partial_no_kicad":
        exit_code = 0
    else:
        exit_code = 1
    return exit_code, payload


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="One-command closed-loop KiCad design pipeline (Contract v2 -> Place -> Route -> 4 Iron Laws -> Fab Pack).",
    )
    parser.add_argument("--spec", "--contract", dest="spec", required=True, help="Path to design.json / Hardware Contract")
    parser.add_argument("--out-dir", required=True, help="Output KiCad project & reports directory")
    parser.add_argument("--mode", choices=VALID_MODES, default=None, help="Override fabrication mode")
    parser.add_argument("--force-scaffold", action="store_true", help="Force fresh scaffold even if .kicad_pcb already exists")
    parser.add_argument("--sync-poses", action="store_true", help="In ECO mode, overwrite PCB poses from design.json")
    parser.add_argument("--skip-deep-validate", action="store_true", help="Skip Pin-to-Pad & subcircuit pre-flight checks")
    parser.add_argument("--strict-validate", action="store_true", help="Fail pre-flight on unwaived deep validation warnings")
    parser.add_argument("--skip-placement", action="store_true", help="Skip optimize_placement.py")
    parser.add_argument("--reoptimize-placement", action="store_true", help="Re-run optimize_placement.py even in ECO mode")
    parser.add_argument("--placement-mode", choices=["balanced", "zero-jumper", "compact"], default=None)
    parser.add_argument("--seed", type=int, default=None, help="Deterministic placement PRNG seed")
    parser.add_argument(
        "--routing-strategy",
        choices=["auto", "corridor", "freerouting", "hybrid", "skip"],
        default=None,
        help="Override Stage 3 routing strategy",
    )
    parser.add_argument("--java", default=None, help="Explicit path to Java 17+ executable for FreeRouting")
    parser.add_argument("--jar", default=None, help="Explicit path to freerouting.jar")
    parser.add_argument("--no-require-routed", action="store_true", help="Do not fail Iron Law #2 on unconnected items")
    parser.add_argument("--si-strict", action="store_true", help="Fail Iron Law #4 on any unwaived SI/EMC warning")
    parser.add_argument("--forbid-diff-vias", action="store_true", help="Enable SI-006 diff-pair via check")
    parser.add_argument("--skip-kicad-cli", action="store_true", help="Run offline AST/SI checks only without calling kicad-cli")
    parser.add_argument("--export-dir", default=None, help="Optional directory for lightweight JLCPCB or DIY fab pack")
    parser.add_argument("--export-anyway", action="store_true", help="Export fab pack even if Iron Laws did not all pass")
    parser.add_argument("--report", default=None, help="Optional path for pipeline_report.json (default <out-dir>/reports/pipeline_report.json)")
    parser.add_argument("--footprints-dir", action="append", dest="footprints_dirs", help="Optional KiCad footprint library directory")
    parser.add_argument("--symbols-dir", action="append", dest="symbols_dirs", help="Optional KiCad symbol library directory")
    parser.add_argument("--no-kicad-lib", action="store_true", help="Use parametric fallback symbols/footprints")
    parser.add_argument("--json", action="store_true", help="Print full pipeline_report.json to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    spec_path = Path(args.spec).resolve()
    if not spec_path.is_file():
        print(f"[FAIL] Spec file not found: {spec_path}", file=sys.stderr)
        return 1

    try:
        rc, report = run_pipeline(
            spec_path,
            Path(args.out_dir),
            mode=args.mode,
            force_scaffold=bool(args.force_scaffold),
            sync_poses=bool(args.sync_poses),
            skip_deep_validate=bool(args.skip_deep_validate),
            strict_validate=bool(args.strict_validate),
            skip_placement=bool(args.skip_placement),
            reoptimize_placement=bool(args.reoptimize_placement),
            placement_mode=args.placement_mode,
            seed=args.seed,
            routing_strategy=args.routing_strategy,
            java_exe=args.java,
            jar_path=args.jar,
            require_routed=not bool(args.no_require_routed),
            si_strict=bool(args.si_strict),
            forbid_diff_vias=bool(args.forbid_diff_vias),
            skip_kicad_cli=bool(args.skip_kicad_cli),
            export_dir=Path(args.export_dir) if args.export_dir else None,
            export_anyway=bool(args.export_anyway),
            report_path=Path(args.report) if args.report else None,
            footprints_dirs=[Path(p) for p in args.footprints_dirs] if args.footprints_dirs else None,
            symbols_dirs=[Path(p) for p in args.symbols_dirs] if args.symbols_dirs else None,
            no_kicad_lib=bool(args.no_kicad_lib),
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Pipeline error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        laws = report["iron_laws"]
        tag = "[PASS]" if rc == 0 else "[FAIL]"
        print(
            f"{tag} Pipeline status={laws['status']} | mode={report['mode']} | "
            f"ERC_err={laws['erc_zero_errors']['error_count']} | "
            f"Unconn(DRC={laws['routed_100_percent']['drc_unconnected_count']}, "
            f"AST={laws['routed_100_percent']['ast_incomplete_nets']}) | "
            f"DRC_err={laws['drc_zero_errors']['error_count']} | "
            f"SI(err={laws['si_emc_zero_unwaived']['unwaived_errors']}, "
            f"warn={laws['si_emc_zero_unwaived']['unwaived_warnings']}, "
            f"waived={laws['si_emc_zero_unwaived']['waived_count']}) | "
            f"{report['elapsed_sec']}s"
        )
        for sug in report.get("repair_suggestions") or []:
            loc = f" @ {sug['at_mm']}" if sug.get("at_mm") else ""
            print(f"  [{sug['code']}{loc}] {sug['message']} -> {sug['suggested_action']}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
