"""Route an existing placed .kicad_pcb without running scaffold or placement (stdlib only)."""

from __future__ import annotations

import copy
import json
import shutil
import time
from pathlib import Path
from typing import Any

from .actionable_fixes import write_actionable_fixes
from .audit_only import infer_board_context
from .diagnostics import build_repair_suggestions, evaluate_iron_laws

if __package__ == "scripts._pipeline":
    from .._eco import write_utf8_no_bom
    from .._kicad_env import find_kicad_cli
    from .._routing.astar import route_pcb_astar
    from .._routing.common import RoutingRules
    from .._routing.ddr_tuning import tune_length_groups_on_pcb
    from .._routing.polish import polish_pcb_ast
    from .._scaffold.contract import validate_and_normalize_contract
    from .._sexp import dump_sexp, parse_sexp
else:
    from _eco import write_utf8_no_bom
    from _kicad_env import find_kicad_cli
    from _routing.astar import route_pcb_astar
    from _routing.common import RoutingRules
    from _routing.ddr_tuning import tune_length_groups_on_pcb
    from _routing.polish import polish_pcb_ast
    from _scaffold.contract import validate_and_normalize_contract
    from _sexp import dump_sexp, parse_sexp


def _json(path: Path, data: dict[str, Any]) -> None:
    write_utf8_no_bom(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _prepare_route_contract(
    pcb_src: Path,
    contract_path: Path | None,
    *,
    enable_vip: bool,
    allow_in2_short_routing: bool,
    forbid_diff_vias: bool,
) -> dict[str, Any]:
    if contract_path is not None:
        raw = json.loads(contract_path.read_text(encoding="utf-8-sig"))
        eff = validate_and_normalize_contract(raw, default_project=pcb_src.stem, base_dir=contract_path.parent)
    else:
        eff = infer_board_context(pcb_src)
        eff.setdefault("routing", {})
    eff = copy.deepcopy(eff)
    routing = eff.setdefault("routing", {})
    if not isinstance(routing, dict):
        routing = {}
        eff["routing"] = routing
    astar_cfg = routing.setdefault("astar", {})
    if not isinstance(astar_cfg, dict):
        astar_cfg = {}
        routing["astar"] = astar_cfg
    if enable_vip:
        astar_cfg["enable_vip"] = True
    if allow_in2_short_routing:
        astar_cfg["allow_in2_short_routing"] = True
    if forbid_diff_vias:
        ver = eff.setdefault("verification", {})
        if isinstance(ver, dict):
            ver["forbid_diff_vias"] = True
    return eff


def _copy_input_project(pcb_src: Path, work_dir: Path) -> tuple[Path, Path, Path]:
    work_dir.mkdir(parents=True, exist_ok=True)
    dst_pcb = work_dir / pcb_src.name
    if dst_pcb.resolve() != pcb_src.resolve():
        shutil.copy2(pcb_src, dst_pcb)
    for ext in (".kicad_pro", ".kicad_dru"):
        src_side = pcb_src.with_suffix(ext)
        dst_side = dst_pcb.with_suffix(ext)
        if src_side.is_file() and dst_side.resolve() != src_side.resolve():
            shutil.copy2(src_side, dst_side)
    return dst_pcb, dst_pcb.with_suffix(".kicad_pro"), dst_pcb.with_suffix(".kicad_dru")


def _execute_route_only_core(
    dst_pcb: Path,
    dst_pro: Path,
    dst_dru: Path,
    eff_contract: dict[str, Any],
    *,
    forbid_diff_vias: bool,
    power_widening: bool,
) -> dict[str, Any]:
    routing_cfg = eff_contract.get("routing") if isinstance(eff_contract.get("routing"), dict) else {}
    astar_cfg = routing_cfg.get("astar") if isinstance(routing_cfg.get("astar"), dict) else {}
    ver_cfg = eff_contract.get("verification") if isinstance(eff_contract.get("verification"), dict) else {}
    eff_forbid = bool(forbid_diff_vias or ver_cfg.get("forbid_diff_vias", False))

    rules = RoutingRules.from_sources(
        dst_pcb,
        dru_path=dst_dru if dst_dru.is_file() else None,
        pro_path=dst_pro if dst_pro.is_file() else None,
        contract=eff_contract,
    )
    pcb_root = parse_sexp(dst_pcb.read_text(encoding="utf-8-sig"))
    if not isinstance(pcb_root, list) or not pcb_root or pcb_root[0] != "kicad_pcb":
        raise ValueError(f"Invalid KiCad PCB S-expression: {dst_pcb}")

    astar_report = route_pcb_astar(
        pcb_root,
        rules,
        contract=eff_contract,
        grid_mm=astar_cfg.get("grid_mm"),
        lock_mode=str(astar_cfg.get("lock_mode") or "none"),
        forbid_diff_vias=eff_forbid,
        skip_plane_trunks=bool(astar_cfg.get("skip_plane_trunks", True)),
        max_expansions=astar_cfg.get("max_expansions"),
        power_widening=power_widening,
        allow_in2_short_routing=bool(astar_cfg.get("allow_in2_short_routing", False)),
    )
    write_utf8_no_bom(dst_pcb, dump_sexp(pcb_root) + "\n")

    routing_stage: dict[str, Any] = {
        "strategy": "astar",
        "astar": astar_report,
        "ddr_tuning": None,
        "polish": None,
        "status": "passed",
    }
    if bool(routing_cfg.get("polish_45deg", True)):
        pcb_root = parse_sexp(dst_pcb.read_text(encoding="utf-8-sig"))
        polish_summary = polish_pcb_ast(
            pcb_root,
            chamfer_mm=float(routing_cfg.get("chamfer_mm", 0.5)),
            respect_locked=True,
            split_junctions=True,
            rules=rules,
        )
        if (
            polish_summary["splits_performed"] > 0
            or polish_summary["bends_chamfered"] > 0
            or polish_summary["segments_after"] != polish_summary["segments_before"]
        ):
            write_utf8_no_bom(dst_pcb, dump_sexp(pcb_root) + "\n")
        routing_stage["polish"] = polish_summary

    if eff_contract.get("length_groups"):
        pcb_root = parse_sexp(dst_pcb.read_text(encoding="utf-8-sig"))
        ddr_res = tune_length_groups_on_pcb(pcb_root, rules, eff_contract)
        if ddr_res.get("segments_modified", 0) > 0:
            write_utf8_no_bom(dst_pcb, dump_sexp(pcb_root) + "\n")
        routing_stage["ddr_tuning"] = ddr_res

    return routing_stage


def run_route_only(
    pcb_path: str | Path,
    *,
    contract_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    enable_vip: bool = False,
    allow_in2_short_routing: bool = False,
    skip_preview: bool = False,
    skip_kicad_cli: bool = False,
    si_strict: bool = False,
    forbid_diff_vias: bool = False,
    power_widening: bool = True,
) -> dict[str, Any]:
    """Route an already-placed .kicad_pcb into out_dir without touching the input file."""
    if __package__ == "scripts._pipeline":
        from ..run_pipeline import _stage_preview, _stage_refill_and_recover, _stage_verify_parallel
    else:
        from run_pipeline import _stage_preview, _stage_refill_and_recover, _stage_verify_parallel

    t0 = time.monotonic()
    pcb_src = Path(pcb_path).resolve()
    if pcb_src.suffix.lower() != ".kicad_pcb" or not pcb_src.is_file():
        raise ValueError(f"Expected an existing .kicad_pcb: {pcb_src}")
    cpath = Path(contract_path).resolve() if contract_path else None
    if cpath is not None and not cpath.is_file():
        raise ValueError(f"Contract file not found: {cpath}")

    work_dir = Path(out_dir).resolve() if out_dir else (pcb_src.parent / f"{pcb_src.stem}_routed")
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    dst_pcb, dst_pro, dst_dru = _copy_input_project(pcb_src, work_dir)

    eff_contract = _prepare_route_contract(
        pcb_src,
        cpath,
        enable_vip=enable_vip,
        allow_in2_short_routing=allow_in2_short_routing,
        forbid_diff_vias=forbid_diff_vias,
    )
    fab_mode = str((eff_contract.get("fab") or {}).get("mode") or "route_only")
    t_rt = time.monotonic()
    routing_stage = _execute_route_only_core(
        dst_pcb, dst_pro, dst_dru, eff_contract,
        forbid_diff_vias=forbid_diff_vias, power_widening=power_widening,
    )
    route_s = round(time.monotonic() - t_rt, 3)

    kicad_cli = None if skip_kicad_cli else find_kicad_cli()
    t_rf = time.monotonic()
    refill_stage = _stage_refill_and_recover(
        pcb_path=dst_pcb, pro_path=dst_pro, dru_path=dst_dru, eff_contract=eff_contract,
        fab_mode=fab_mode, routing_stage=routing_stage, kicad_cli=kicad_cli,
        skip_kicad_cli=skip_kicad_cli, forbid_diff_vias=forbid_diff_vias, power_widening=power_widening,
    )
    refill_s = round(time.monotonic() - t_rf, 3)

    t_v = time.monotonic()
    v_res = _stage_verify_parallel(
        pcb_path=dst_pcb, sch_path=work_dir / "__route_only_no_sch__.kicad_sch",
        pro_path=dst_pro, reports_dir=reports_dir, eff_contract=eff_contract,
        fab_mode=fab_mode, si_strict=si_strict, forbid_diff_vias=forbid_diff_vias,
        skip_kicad_cli=skip_kicad_cli, kicad_cli=kicad_cli, drc_refill_flag=refill_stage.get("drc_refill_flag"),
    )
    iron_laws = evaluate_iron_laws(
        erc_report=v_res["erc_report"], drc_report=v_res["drc_report"], connectivity=v_res["connectivity"],
        diy_errors=v_res["diy_errors"], si_report=v_res["si_report"], require_routed=True,
        si_strict=v_res["eff_si_strict"], kicad_cli_used=bool(v_res["kicad_cli"]),
        pcb_only=True, symbol_fallbacks=[],
    )
    verify_s = round(time.monotonic() - t_v, 3)

    board_origin = (eff_contract.get("board") or {}).get("origin_mm") or [0.0, 0.0]
    repair_suggestions = build_repair_suggestions(
        deep_validation=None, erc_report=v_res["erc_report"], drc_report=v_res["drc_report"],
        connectivity=v_res["connectivity"], diy_errors=v_res["diy_errors"], si_report=v_res["si_report"],
        fab_mode=fab_mode, board_origin_mm=board_origin, routing_stage=routing_stage, contract=eff_contract,
    )
    preview_stage = _stage_preview(
        pcb_path=dst_pcb, sch_path=work_dir / "__route_only_no_sch__.kicad_sch",
        reports_dir=reports_dir, kicad_cli=v_res["kicad_cli"], skip_preview=skip_preview,
        preview_mode="never" if skip_preview else "on-pass", all_passed=bool(iron_laws["all_passed"]),
        repair_suggestions=repair_suggestions,
    )
    exit_code = 0 if (iron_laws["all_passed"] or (skip_kicad_cli and iron_laws["status"] == "partial_no_kicad")) else 1
    report: dict[str, Any] = {
        "schema_version": "1.0",
        "mode": "route_only",
        "project": pcb_src.stem,
        "input_pcb": str(pcb_src),
        "out_dir": str(work_dir),
        "files": {"pcb": str(dst_pcb), "pro": str(dst_pro) if dst_pro.is_file() else None, "dru": str(dst_dru) if dst_dru.is_file() else None},
        "previews": preview_stage,
        "stages": {"routing": routing_stage, "zone_refill": refill_stage, "verification": {"status": iron_laws["status"]}, "preview": preview_stage},
        "stage_timings_s": {"routing": route_s, "zone_refill": refill_s, "verification": verify_s},
        "iron_laws": iron_laws,
        "diagnostics": {"zone_refill": refill_stage, "drc": v_res["drc_report"], "connectivity": v_res["connectivity"], "si_emc": v_res["si_report"]},
        "repair_suggestions": repair_suggestions,
        "elapsed_sec": round(time.monotonic() - t0, 3),
        "exit_code": exit_code,
    }
    fixes_path = write_actionable_fixes(report, reports_dir)
    report["files"]["actionable_fixes"] = str(fixes_path)
    _json(reports_dir / "pipeline_report.json", report)
    return report
