#!/usr/bin/env python3
"""One-command closed-loop PCB pipeline: Validate -> Rules -> Scaffold/ECO -> Place -> Route -> Gate -> Fab Pack."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess  # nosec B404 - invokes sibling stdlib scripts and kicad-cli with explicit arg lists (shell=False)
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from . import audit_si_emc, calc_impedance, kicad_gate, optimize_placement, route_freerouting, validate_gerbers
    from ._eco import run_forward_eco, write_utf8_no_bom
    from ._kicad_env import detect_drc_refill_flag, find_kicad_python, respect_offline_mode
    from ._pipeline.cache import (
        cached_project_stage,
        compute_incremental_reroute_targets,
        generated_project_fingerprints,
    )
    from ._pipeline.actionable_fixes import format_actionable_fixes, write_actionable_fixes
    from ._scaffold.frontier import frontier_report
    from ._pipeline import (
        VALID_RESUME_STAGES,
        apply_cached_poses_to_pcb,
        audit_bom,
        build_fab_pack,
        build_repair_suggestions,
        build_review_bundle,
        check_pcb_connectivity,
        compute_pipeline_hashes,
        evaluate_iron_laws,
        load_placement_cache,
        parse_drc_report,
        parse_erc_report,
        save_placement_cache,
        save_stage_snapshot,
        try_restore_stage_snapshot,
    )
    from ._placement.silkscreen import optimize_silkscreen_labels
    from ._routing.astar import detect_exposed_pad, route_pcb_astar
    from ._routing.auto_island import generate_auto_islands
    from ._routing.common import RoutingRules, extract_routing_context, is_item_locked
    from ._routing.corridor import route_corridors_on_ast
    from ._routing.ddr_tuning import tune_length_groups_on_pcb
    from ._routing.polish import polish_pcb_ast
    from ._routing.specctra import export_pcb_to_dsn
    from ._scaffold import build_kicad_pro, run_deep_validation, scaffold_from_contract, validate_and_normalize_contract
    from ._sexp import dump_sexp, find_sub, is_gnd_name, parse_sexp
else:
    import audit_si_emc
    import calc_impedance
    import kicad_gate
    import optimize_placement
    import route_freerouting
    import validate_gerbers
    from _eco import run_forward_eco, write_utf8_no_bom
    from _kicad_env import detect_drc_refill_flag, find_kicad_python, respect_offline_mode
    from _pipeline.cache import (
        cached_project_stage,
        compute_incremental_reroute_targets,
        generated_project_fingerprints,
    )
    from _pipeline.actionable_fixes import format_actionable_fixes, write_actionable_fixes
    from _scaffold.frontier import frontier_report
    from _pipeline import (
        VALID_RESUME_STAGES,
        apply_cached_poses_to_pcb,
        audit_bom,
        build_fab_pack,
        build_repair_suggestions,
        build_review_bundle,
        check_pcb_connectivity,
        compute_pipeline_hashes,
        evaluate_iron_laws,
        load_placement_cache,
        parse_drc_report,
        parse_erc_report,
        save_placement_cache,
        save_stage_snapshot,
        try_restore_stage_snapshot,
    )
    from _placement.silkscreen import optimize_silkscreen_labels
    from _routing.astar import detect_exposed_pad, route_pcb_astar
    from _routing.auto_island import generate_auto_islands
    from _routing.common import RoutingRules, extract_routing_context, is_item_locked
    from _routing.corridor import route_corridors_on_ast
    from _routing.ddr_tuning import tune_length_groups_on_pcb
    from _routing.polish import polish_pcb_ast
    from _routing.specctra import export_pcb_to_dsn
    from _scaffold import build_kicad_pro, run_deep_validation, scaffold_from_contract, validate_and_normalize_contract
    from _sexp import dump_sexp, find_sub, is_gnd_name, parse_sexp

VALID_MODES = (
    "diy-water-wash",
    "jlcpcb",
    "jlcpcb-2l",
    "jlcpcb-4l-highspeed",
    "jlcpcb-6l-highspeed",
    "power-motor-emc",
)
VALID_PREVIEW_MODES = ("on-pass", "always", "never")
_TOP_ONLY_PREVIEW_CODES = frozenset({"REOPTIMIZE_PLACEMENT", "PLACEMENT_LOCKED_CONGESTION"})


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


def _resolve_auto_routing_strategy(
    raw_strategy: str,
    eff_contract: dict[str, Any],
    fab_mode: str,
    pcb_root: list,
) -> tuple[str, bool]:
    """Lock 'auto' strategy to built-in 'astar' on >=4-layer high-speed/fine-pitch/diff-pair boards."""
    if raw_strategy != "auto":
        return raw_strategy, False
    board = eff_contract.get("board") if isinstance(eff_contract.get("board"), dict) else {}
    if int(board.get("layers", 2) or 2) < 4:
        return "auto", False
    if fab_mode in ("jlcpcb-4l-highspeed", "jlcpcb-6l-highspeed"):
        return "astar", True
    netclasses = eff_contract.get("netclasses") if isinstance(eff_contract.get("netclasses"), dict) else {}
    if any(netclasses.get(k) for k in ("DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "HS_CLK", "RF_50")):
        return "astar", True
    ctx = extract_routing_context(pcb_root)
    pads_by_ref: dict[str, list[dict[str, Any]]] = {}
    for p in ctx["pads"]:
        pads_by_ref.setdefault(str(p.get("ref") or ""), []).append(p)
    for fp in ctx["footprints"]:
        fp_copy = dict(fp)
        fp_copy["pads"] = pads_by_ref.get(str(fp.get("ref") or ""), [])
        ep_res = detect_exposed_pad(fp_copy)
        if ep_res.get("min_pitch_mm") is not None and float(ep_res["min_pitch_mm"]) <= 0.50 + 1e-6:
            return "astar", True
    return "auto", False


def _compute_freerouting_advisory(
    eff_contract: dict[str, Any],
    routing_stage: dict[str, Any] | None,
    connectivity: dict[str, Any] | None,
) -> dict[str, Any]:
    """Recommend FreeRouting only for dense low-speed boards (>=80 nets) or >=5 residual low-speed nets."""
    crit_classes = frozenset({"POWER", "RF_50", "HS_CLK", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "SPI"})
    net_to_class = eff_contract.get("net_to_class") or {}
    net_pin_hits: dict[str, int] = {}
    for comp in eff_contract.get("components") or ():
        for n in (comp.get("pins") or {}).values():
            nname = str(n or "").strip()
            if nname:
                net_pin_hits[nname] = net_pin_hits.get(nname, 0) + 1
    low_speed_nets = {
        n for n, cnt in net_pin_hits.items()
        if cnt >= 2 and (not is_gnd_name(n)) and str(net_to_class.get(n) or "").upper() not in crit_classes
    }
    residual_nets: set[str] = set()
    astar_meta = (routing_stage or {}).get("astar") if isinstance(routing_stage, dict) else None
    if isinstance(astar_meta, dict):
        for fc in astar_meta.get("failed_connections") or ():
            fn = str(fc.get("net") or "").strip()
            if fn and fn in low_speed_nets:
                residual_nets.add(fn)
    if isinstance(connectivity, dict):
        for item in connectivity.get("incomplete_nets") or ():
            fn = str(item.get("net") or "").strip()
            if fn and fn in low_speed_nets:
                residual_nets.add(fn)
    ls_count = len(low_speed_nets)
    res_count = len(residual_nets)
    recommend = ls_count >= 80 or res_count >= 5
    reasons: list[str] = []
    if ls_count >= 80:
        reasons.append(f"Low-speed multi-pin nets={ls_count} (>= 80 threshold)")
    if res_count >= 5:
        reasons.append(f"Residual incomplete low-speed nets={res_count} (>= 5 threshold)")
    return {
        "recommend_freerouting": recommend,
        "ask_user_first": True,
        "low_speed_net_count": ls_count,
        "residual_low_speed_count": res_count,
        "reason": "; ".join(reasons) if reasons else "A* threshold not exceeded; pure-Python A* is default.",
    }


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
        if "board_design_rules" in fab_rules:
            updated_pro = calc_impedance.update_kicad_pro_design_rules(
                updated_pro,
                fab_rules["board_design_rules"],
            )
        if fab_rules.get("power_rail_widths"):
            updated_pro = calc_impedance.update_kicad_pro_power_rail_widths(
                updated_pro,
                fab_rules["power_rail_widths"],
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


DEFAULT_SUBPROCESS_TIMEOUT_SEC = 180.0


def _run_subprocess(
    cmd: list[str],
    *,
    timeout: float | None = DEFAULT_SUBPROCESS_TIMEOUT_SEC,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # nosec B603
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=timeout, env=env,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            cmd,
            returncode=124,
            stdout=exc.stdout.decode("utf-8", errors="ignore") if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
            stderr=f"Command timed out after {timeout}s: {' '.join(cmd)}",
        )


def _run_si_audit_in_process(audit_argv: list[str], si_out: Path) -> dict[str, Any] | None:
    """Run audit_si_emc in-process (eliminating extra Python subprocess overhead) and load JSON."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            audit_si_emc.main(audit_argv)
    except (SystemExit, Exception):
        return None
    if not si_out.is_file():
        return None
    try:
        return json.loads(si_out.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _run_placement_in_process(place_argv: list[str]) -> tuple[int, str]:
    """Run optimize_placement.main in-process and capture combined stdout/stderr."""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = optimize_placement.main(place_argv)
        return int(rc), buf.getvalue().strip()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
        return code, buf.getvalue().strip()
    except Exception as exc:
        msg = buf.getvalue().strip()
        return 1, f"{msg}\n{exc}".strip() if msg else str(exc)


def _has_unfilled_copper_zones(pcb_path: Path) -> tuple[int, int]:
    """Return (total_copper_zones, unfilled_copper_zones) for non-keepout zones in `pcb_path`."""
    try:
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return 0, 0
    total = 0
    unfilled = 0
    for item in pcb_root:
        if not isinstance(item, list) or not item or item[0] != "zone":
            continue
        if find_sub(item, "keepout") is not None:
            continue
        total += 1
        if find_sub(item, "filled_polygon") is None:
            unfilled += 1
    return total, unfilled


def _resolve_zone_refill_timeout_sec(
    contract: dict[str, Any] | None = None,
    explicit: float | None = None,
) -> float:
    """Resolve ZONE_FILLER timeout (defaults to 30s on Windows, 90s on POSIX; clamped 10-300s)."""
    env_t = os.environ.get("KICAD_ZONE_REFILL_TIMEOUT_SEC")
    if env_t:
        try:
            return max(10.0, min(300.0, float(env_t)))
        except ValueError:
            pass
    if explicit is not None:
        return max(10.0, min(300.0, float(explicit)))
    cfg_t = ((contract or {}).get("routing") or {}).get("zone_refill_timeout_sec") if isinstance(contract, dict) else None
    if cfg_t is not None:
        try:
            return max(10.0, min(300.0, float(cfg_t)))
        except (TypeError, ValueError):
            pass
    default_t = 30.0 if (os.name == "nt" or sys.platform == "win32") else 90.0
    return default_t


def _make_writable_kicad_cfg_dir(pcb_path: Path) -> Path:
    """Create a writable temporary KiCad config directory (prefers workspace .cache on Windows)."""
    cand_root = pcb_path.parent / ".cache"
    try:
        cand_root.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix="kicad_refill_cfg_", dir=str(cand_root)))
    except OSError:
        return Path(tempfile.mkdtemp(prefix="kicad_refill_cfg_"))


def _stage_refill_zones(
    *,
    pcb_path: Path,
    kicad_cli: str | None,
    skip_kicad_cli: bool,
    force: bool = False,
    timeout_sec: float | None = None,
) -> dict[str, Any]:
    """Stage 3.5: Headless copper zone refill with island cleanup and timeout guard."""
    eff_timeout = _resolve_zone_refill_timeout_sec(explicit=timeout_sec)
    total_zones, unfilled_before = _has_unfilled_copper_zones(pcb_path)
    if total_zones == 0 or (unfilled_before == 0 and not force):
        return {
            "status": "skipped", "reason": "no_unfilled_zones", "unfilled_before": 0,
            "unfilled_after": 0, "drc_refill_flag": None, "ast_unfilled_zones_skipped": False,
        }
    if skip_kicad_cli:
        return {
            "status": "skipped_no_kicad", "reason": "skip_kicad_cli", "unfilled_before": unfilled_before,
            "unfilled_after": unfilled_before, "drc_refill_flag": None, "ast_unfilled_zones_skipped": True,
        }

    kicad_py = find_kicad_python(kicad_cli)
    pcbnew_error = ""
    gerber_warn_msg = (
        "Copper zones were verified in-memory via kicad-cli --refill-zones "
        "(filled_polygon NOT saved to .kicad_pcb); refill zones before exporting Gerbers."
    )
    if kicad_py:
        fill_script = (
            "import sys, time\n"
            "t0 = time.monotonic()\n"
            "try:\n    import wx; wx.Log.EnableLogging(False)\nexcept Exception:\n    pass\n"
            "import pcbnew\n"
            "b = pcbnew.LoadBoard(sys.argv[1])\n"
            "if hasattr(pcbnew, 'ISLAND_REMOVAL_MODE_ALWAYS'):\n"
            "    for z in b.Zones():\n"
            "        if not z.GetIsRuleArea():\n"
            "            z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)\n"
            "pcbnew.ZONE_FILLER(b).Fill(b.Zones())\n"
            "b.Save(sys.argv[1])\n"
            "print(f'ZONE_FILL_ELAPSED={time.monotonic()-t0:.2f}s')\n"
        )
        tmp_cfg = _make_writable_kicad_cfg_dir(pcb_path)
        try:
            sub_env = dict(os.environ)
            for var in ("APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "KICAD_CONFIG_HOME", "KICAD10_CONFIG_HOME", "HOME"):
                sub_env[var] = str(tmp_cfg)
            proc = _run_subprocess([kicad_py, "-c", fill_script, str(pcb_path)], timeout=eff_timeout, env=sub_env)
        finally:
            shutil.rmtree(tmp_cfg, ignore_errors=True)
        _, unfilled_after = _has_unfilled_copper_zones(pcb_path)
        if proc.returncode == 0 and unfilled_after == 0:
            return {
                "status": "refilled_pcbnew", "method": "pcbnew", "kicad_python": kicad_py,
                "unfilled_before": unfilled_before, "unfilled_after": 0, "drc_refill_flag": None,
                "ast_unfilled_zones_skipped": False, "timeout_sec": eff_timeout,
            }
        timed_out = proc.returncode == 124
        pcbnew_error = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        if timed_out:
            diag = (
                f"ZONE_FILLER timed out after {eff_timeout:.0f}s with {unfilled_after}/{total_zones} "
                "unfilled zone(s). Simplify dense split pours or increase routing.zone_refill_timeout_sec."
            )
            print(f"[WARN] {diag}", file=sys.stderr)
            drc_flag = detect_drc_refill_flag(kicad_cli) if kicad_cli else None
            return {
                "status": "timeout", "timed_out": True, "timeout_sec": eff_timeout, "diagnostic": diag,
                "method": "kicad_cli_drc" if drc_flag else None, "unfilled_before": unfilled_before,
                "unfilled_after": unfilled_after, "drc_refill_flag": drc_flag,
                "ast_unfilled_zones_skipped": True, "pcbnew_error": pcbnew_error,
                "unfilled_gerber_warning": bool(unfilled_after > 0),
                "gerber_warning_message": gerber_warn_msg if unfilled_after > 0 else None,
            }

    drc_flag = detect_drc_refill_flag(kicad_cli) if kicad_cli else None
    return {
        "status": "fallback_drc_flag" if drc_flag else "skipped_unavailable",
        "method": "kicad_cli_drc" if drc_flag else None,
        "unfilled_before": unfilled_before, "unfilled_after": unfilled_before,
        "drc_refill_flag": drc_flag, "ast_unfilled_zones_skipped": True,
        "pcbnew_error": pcbnew_error or None,
        "unfilled_gerber_warning": bool(unfilled_before > 0),
        "gerber_warning_message": gerber_warn_msg if unfilled_before > 0 else None,
    }


def _parse_cli_report_or_fail(
    proc: subprocess.CompletedProcess[str] | None,
    out_path: Path,
    *,
    kind: str,
    parser_fn: Any,
) -> dict[str, Any]:
    """Parse ERC/DRC JSON report or fail hard when kicad-cli crashes or emits an empty file."""
    if proc is None:
        return parser_fn(None)
    missing_or_empty = (not out_path.is_file()) or (out_path.stat().st_size == 0)
    if proc.returncode not in (0, 5) or missing_or_empty:
        err_text = (proc.stderr or "").strip()
        out_text = (proc.stdout or "").strip()
        reason = err_text or out_text or f"missing or empty {kind} JSON report ({out_path})"
        print(f"[FAIL] kicad-cli {kind} failed (exit {proc.returncode}): {reason}", file=sys.stderr)
        base: dict[str, Any] = {
            "present": False,
            "error_count": 0,
            "warning_count": 0,
            "violations": [],
            "cli_failed": True,
            "returncode": proc.returncode,
            "stderr": err_text,
            "stdout": out_text,
        }
        if kind == "DRC":
            base["unconnected_count"] = 0
            base["unconnected_items"] = []
        return base
    return parser_fn(out_path)


def _append_power_audit_args(audit_argv: list[str], eff_contract: dict[str, Any]) -> None:
    """Forward declared contract fab power budgets to audit_si_emc.py for PI-001."""
    fab = eff_contract.get("fab") if isinstance(eff_contract.get("fab"), dict) else None
    if not fab:
        return
    has_current = fab.get("power_current_a") is not None or bool(fab.get("rail_currents_a"))
    has_max_j = fab.get("max_current_density_a_mm2") is not None
    if not (has_current or has_max_j):
        return
    if fab.get("power_current_a") is not None:
        audit_argv.extend(["--power-current-a", str(fab["power_current_a"])])
    if fab.get("temp_rise_c") is not None:
        audit_argv.extend(["--temp-rise-c", str(fab["temp_rise_c"])])
    if fab.get("copper_oz") is not None:
        audit_argv.extend(["--copper-oz", str(fab["copper_oz"])])
    inner_oz = fab.get("inner_copper_oz")
    if inner_oz is None and has_current and fab.get("stackup"):
        preset = calc_impedance.get_available_stackups().get(str(fab["stackup"]))
        if isinstance(preset, dict) and preset.get("inner_copper_oz"):
            inner_oz = preset["inner_copper_oz"]
    if inner_oz is not None:
        audit_argv.extend(["--inner-copper-oz", str(inner_oz)])
    if has_max_j:
        audit_argv.extend(["--max-current-density", str(fab["max_current_density_a_mm2"])])
    if isinstance(fab.get("rail_currents_a"), dict):
        for rnet, ramps in fab["rail_currents_a"].items():
            audit_argv.extend(["--rail-current", f"{rnet}={ramps}"])


def _stage_verify_parallel(
    *,
    pcb_path: Path,
    sch_path: Path,
    pro_path: Path,
    reports_dir: Path,
    eff_contract: dict[str, Any],
    fab_mode: str,
    si_strict: bool,
    forbid_diff_vias: bool,
    skip_kicad_cli: bool,
    kicad_cli: str | None = None,
    drc_refill_flag: str | None = None,
) -> dict[str, Any]:
    """Stage 4: Run read-only connectivity, DIY guardrails, SI/EMC, ERC, and DRC checks in parallel."""
    si_out = reports_dir / "si_emc_audit.json"
    erc_out = reports_dir / "erc_report.json"
    drc_out = reports_dir / "drc_report.json"
    for stale_path in (si_out, erc_out, drc_out):
        stale_path.unlink(missing_ok=True)

    ver_cfg = eff_contract.get("verification") if isinstance(eff_contract.get("verification"), dict) else {}
    eff_si_strict = bool(si_strict or ver_cfg.get("si_strict", False))
    audit_argv = ["--pcb", str(pcb_path), "--pro", str(pro_path), "--out-json", str(si_out)]
    _append_power_audit_args(audit_argv, eff_contract)
    if eff_contract.get("length_groups"):
        lg_spec_file = reports_dir / "length_groups_spec.json"
        write_utf8_no_bom(lg_spec_file, json.dumps({"length_groups": eff_contract["length_groups"]}, indent=2) + "\n")
        audit_argv.extend(["--spec", str(lg_spec_file)])
    if eff_si_strict:
        audit_argv.append("--strict")
    if forbid_diff_vias or bool(ver_cfg.get("forbid_diff_vias", False)) or fab_mode == "jlcpcb-6l-highspeed":
        audit_argv.append("--forbid-diff-vias")
    waivers_list = ver_cfg.get("waivers") or []
    if waivers_list:
        waiver_file = reports_dir / "waivers_from_spec.json"
        write_utf8_no_bom(waiver_file, json.dumps({"waivers": waivers_list}, indent=2) + "\n")
        audit_argv.extend(["--waive", str(waiver_file)])

    if not skip_kicad_cli and kicad_cli is None:
        kicad_cli = kicad_gate.find_kicad_cli()
    elif skip_kicad_cli:
        kicad_cli = None

    def _run_connectivity() -> dict[str, Any]:
        return check_pcb_connectivity(parse_sexp(pcb_path.read_text(encoding="utf-8-sig")))

    def _run_diy() -> list[str]:
        return kicad_gate.check_diy_water_wash(pcb_path, 0.8) if fab_mode == "diy-water-wash" else []

    drc_cmd = [kicad_cli, "pcb", "drc", "--format", "json", "--severity-error"] if kicad_cli else []
    if drc_cmd and drc_refill_flag:
        drc_cmd.append(drc_refill_flag)
    if drc_cmd:
        drc_cmd.extend(["-o", str(drc_out), str(pcb_path)])

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        fut_conn = pool.submit(_run_connectivity)
        fut_diy = pool.submit(_run_diy)
        fut_erc = (
            pool.submit(
                _run_subprocess,
                [kicad_cli, "sch", "erc", "--format", "json", "--severity-error", "-o", str(erc_out), str(sch_path)],
            )
            if (kicad_cli and sch_path.is_file())
            else None
        )
        fut_drc = pool.submit(_run_subprocess, drc_cmd) if kicad_cli else None
        si_report = _run_si_audit_in_process(audit_argv, si_out)
        connectivity = fut_conn.result()
        diy_errors = fut_diy.result()
        erc_proc = fut_erc.result() if fut_erc is not None else None
        drc_proc = fut_drc.result() if fut_drc is not None else None

    erc_report = _parse_cli_report_or_fail(erc_proc, erc_out, kind="ERC", parser_fn=parse_erc_report)
    drc_report = _parse_cli_report_or_fail(drc_proc, drc_out, kind="DRC", parser_fn=parse_drc_report)
    return {
        "connectivity": connectivity,
        "diy_errors": diy_errors,
        "si_report": si_report,
        "eff_si_strict": eff_si_strict,
        "kicad_cli": kicad_cli,
        "erc_report": erc_report,
        "drc_report": drc_report,
        "erc_out": erc_out,
        "drc_out": drc_out,
        "si_out": si_out,
    }


def _stage_preflight(
    *,
    contract: dict[str, Any],
    eff_contract: dict[str, Any],
    fab_mode: str,
    spec_path: Path,
    out_dir: Path,
    final_report_path: Path,
    skip_deep_validate: bool,
    strict_validate: bool,
    require_routed: bool,
    si_strict: bool,
    footprints_dirs: list[Path] | None,
    symbols_dirs: list[Path] | None,
    no_kicad_lib: bool,
    t0: float,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    """Stage 0: Deep Pre-Flight Validation (Pin-to-Pad + Subcircuit)."""
    if skip_deep_validate:
        return {"status": "skipped"}, None, None
    deep_res = run_deep_validation(
        eff_contract, footprints_dirs=footprints_dirs, symbols_dirs=symbols_dirs, no_kicad_lib=no_kicad_lib
    )
    deep_failed = deep_res["error_count"] > 0 or (strict_validate and deep_res["warning_count"] > 0)
    stage_meta = {
        "status": "failed" if deep_failed else "passed",
        "error_count": deep_res["error_count"],
        "warning_count": deep_res["warning_count"],
        "waived_count": deep_res["waived_count"],
    }
    if not deep_failed:
        return stage_meta, deep_res, None
    empty_erc = {"present": False, "error_count": 0, "warning_count": 0, "violations": []}
    empty_drc = {"present": False, "error_count": 0, "warning_count": 0, "unconnected_count": 0, "violations": [], "unconnected_items": []}
    empty_conn = {"checked_nets": 0, "fully_connected_nets": 0, "incomplete_nets": [], "unfilled_pour_zones": [], "same_layer_shorts": [], "all_connected": False}
    suggestions = build_repair_suggestions(
        deep_validation=deep_res, erc_report=empty_erc, drc_report=empty_drc, connectivity=empty_conn, diy_errors=[], si_report=None, fab_mode=fab_mode,
        board_origin_mm=eff_contract["board"]["origin_mm"],
    )
    payload = {
        "schema_version": "1.0",
        "project": contract["project"],
        "project_stem": contract["project_stem"],
        "mode": fab_mode,
        "spec": str(spec_path),
        "out_dir": str(out_dir),
        "files": {},
        "stages": {"validate_deep": stage_meta},
        "stage_timings_s": {
            "validate_deep": round(time.monotonic() - t0, 3),
            "fab_rules": 0.0,
            "project_sync": 0.0,
            "placement": 0.0,
            "routing": 0.0,
            "zone_refill": 0.0,
            "verification": 0.0,
            "preview": 0.0,
            "export": 0.0,
        },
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
    return stage_meta, deep_res, payload


def _stage_rules(eff_contract: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Stage 1: Stackup impedance, IPC-2221 & DRU/PRO rule synthesis."""
    fab_rules = calc_impedance.compute_fab_rules(eff_contract)
    stage_meta = {
        "status": "passed",
        "fab_mode": fab_rules["fab_mode"],
        "stackup": fab_rules["stackup"],
        "base_dru_template": fab_rules["base_dru_template"],
    }
    return fab_rules, stage_meta


def _stage_sync(
    *,
    spec_path: Path,
    pcb_path: Path,
    sch_path: Path,
    reports_dir: Path,
    eff_contract: dict[str, Any],
    fab_rules: dict[str, Any],
    force_scaffold: bool,
    preserve_sch: bool,
    sync_poses: bool,
    footprints_dirs: list[Path] | None,
    symbols_dirs: list[Path] | None,
    no_kicad_lib: bool,
    sch_multipage: bool | str | None = None,
) -> dict[str, Any]:
    """Stage 2A/2B: Resolve --preserve-sch and run fresh scaffold or Forward ECO."""
    eff_preserve_sch = bool(preserve_sch or str(eff_contract.get("source_of_truth") or "").lower() == "schematic")
    if eff_preserve_sch and eff_contract.get("source_schematic"):
        cand_src_sch = Path(eff_contract["source_schematic"])
        if not cand_src_sch.is_absolute():
            cand_src_sch = (spec_path.parent / cand_src_sch).resolve()
        if cand_src_sch.is_file():
            sch_path = cand_src_sch

    symbol_fallbacks: list[str] = []
    is_existing_pcb = pcb_path.is_file() and not force_scaffold
    if not is_existing_pcb:
        scaffold_meta: dict[str, Any] = {}
        scaffold_from_contract(
            spec_path, out_sch=sch_path, out_pcb=pcb_path, footprints_dirs=footprints_dirs,
            symbols_dirs=symbols_dirs, no_kicad_lib=no_kicad_lib, preserve_sch=eff_preserve_sch,
            sch_multipage=sch_multipage, meta_out=scaffold_meta,
        )
        symbol_fallbacks = list(scaffold_meta.get("symbol_fallbacks") or [])
        pro_path, dru_path = _sync_pro_and_dru(pcb_path, eff_contract, fab_rules)
        stage_meta = {"status": "passed", "action": "scaffold", "symbol_fallbacks": symbol_fallbacks}
        if scaffold_meta.get("sub_sheets"):
            stage_meta["sub_sheets"] = list(scaffold_meta["sub_sheets"])
    else:
        eco_diff = run_forward_eco(
            spec_path, pcb_path, sch_path=sch_path if sch_path.is_file() else None, preserve_sch=eff_preserve_sch,
            sync_poses=sync_poses, footprints_dirs=footprints_dirs, symbols_dirs=symbols_dirs,
            no_kicad_lib=no_kicad_lib, dry_run=False, no_backup=False,
        )
        eco_diff_path = reports_dir / "eco_diff.json"
        write_utf8_no_bom(eco_diff_path, json.dumps(eco_diff, indent=2) + "\n")
        pro_path, dru_path = _sync_pro_and_dru(pcb_path, eff_contract, fab_rules)
        geom_change_keys = {"footprint", "pose", "layer", "forced_locked_pose", "pins"}
        has_geom_change = bool(
            eco_diff["components"]["added"]
            or eco_diff["components"]["removed"]
            or eco_diff.get("board_changed")
            or eco_diff.get("keepouts_changed")
            or any(geom_change_keys.intersection(u.get("changes") or ()) for u in eco_diff["components"]["updated"])
        )
        stage_meta = {
            "status": "passed",
            "action": "eco_forward",
            "eco_diff_path": str(eco_diff_path),
            "components_added": len(eco_diff["components"]["added"]),
            "components_removed": len(eco_diff["components"]["removed"]),
            "components_updated": len(eco_diff["components"]["updated"]),
            "copper_preserved": eco_diff["copper"]["preserved"],
            "geometry_changed": has_geom_change,
        }
    return {
        "sch_path": sch_path,
        "pro_path": pro_path,
        "dru_path": dru_path,
        "is_existing_pcb": is_existing_pcb,
        "symbol_fallbacks": symbol_fallbacks,
        "stage_meta": stage_meta,
    }


def _stage_place(
    *,
    spec_path: Path,
    pcb_path: Path,
    reports_dir: Path,
    eff_contract: dict[str, Any],
    fab_mode: str,
    is_existing_pcb: bool,
    skip_placement: bool,
    reoptimize_placement: bool,
    placement_mode: str | None,
    seed: int | None,
    cache_dir: Path | None = None,
    placement_sha256: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Stage 2C: In-process constraint-aware placement optimization with SHA-256 cache."""
    has_movable = any(not c.get("locked", False) for c in eff_contract["components"])
    should_place = has_movable and (
        (not is_existing_pcb and not skip_placement)
        or (is_existing_pcb and reoptimize_placement and not skip_placement)
    )
    if not should_place:
        reason = "no_unlocked_components" if not has_movable else ("skip_placement" if skip_placement else "eco_preserved_existing_layout")
        return {"status": "skipped", "reason": reason, "cache_hit": False}

    place_cfg = eff_contract.get("placement") if isinstance(eff_contract.get("placement"), dict) else {}
    eff_place_mode = placement_mode or place_cfg.get("mode") or ("zero-jumper" if fab_mode == "diy-water-wash" else "balanced")
    eff_seed = seed if seed is not None else int(place_cfg.get("seed", 42))
    place_json = reports_dir / "placement_report.json"

    if use_cache and cache_dir is not None and placement_sha256:
        cached = load_placement_cache(cache_dir, placement_sha256)
        if cached is not None:
            applied = apply_cached_poses_to_pcb(pcb_path, cached["poses"])
            hit_report = {
                "pcb": str(pcb_path),
                "mode": eff_place_mode,
                "seed": eff_seed,
                "winner": cached.get("winner"),
                "cache_hit": True,
                "cache_sha256": placement_sha256,
                "applied_count": applied,
            }
            write_utf8_no_bom(place_json, json.dumps(hit_report, indent=2) + "\n")
            return {
                "status": "passed",
                "mode": eff_place_mode,
                "seed": eff_seed,
                "winner": cached.get("winner"),
                "deltas_count": int(cached.get("deltas_count", 0)),
                "cache_hit": True,
                "cache_sha256": placement_sha256,
                "report_path": str(place_json),
            }

    place_argv = [
        "--pcb", str(pcb_path),
        "--contract", str(spec_path),
        "--mode", str(eff_place_mode),
        "--seed", str(eff_seed),
        "--out-pcb", str(pcb_path),
        "--out-json", str(place_json),
    ]
    if not is_existing_pcb:
        place_argv.append("--no-backup")
    rc, output = _run_placement_in_process(place_argv)
    if rc != 0:
        return {"status": "failed", "mode": eff_place_mode, "seed": eff_seed, "error": output, "cache_hit": False}
    p_data = json.loads(place_json.read_text(encoding="utf-8")) if place_json.is_file() else {}
    if use_cache and cache_dir is not None and placement_sha256:
        save_placement_cache(
            cache_dir, placement_sha256, pcb_path=pcb_path, place_report=p_data, mode=str(eff_place_mode), seed=eff_seed
        )
    return {
        "status": "passed",
        "mode": eff_place_mode,
        "seed": eff_seed,
        "winner": p_data.get("winner"),
        "deltas_count": len(p_data.get("deltas") or []),
        "cache_hit": False,
        "cache_sha256": placement_sha256,
        "report_path": str(place_json),
    }


def _count_locked_copper(pcb_root: list) -> dict[str, int]:
    """Count natively locked `(segment ...)` and `(via ...)` items in a KiCad PCB AST."""
    segs = 0
    vias = 0
    for item in pcb_root:
        if not isinstance(item, list) or not item:
            continue
        if item[0] == "segment" and is_item_locked(item):
            segs += 1
        elif item[0] == "via" and is_item_locked(item):
            vias += 1
    return {"segments": segs, "vias": vias, "total": segs + vias}


def _execute_freerouting_step(
    *,
    eff_strategy: str,
    spec_path: Path,
    pcb_path: Path,
    pcb_root: list,
    reports_dir: Path,
    eff_contract: dict[str, Any],
    routing_cfg: dict[str, Any],
    has_corridor_specs: bool,
    is_existing_pcb: bool,
    plane_nets: set[str],
    java_exe: str | None,
    jar_path: str | None,
) -> tuple[dict[str, Any], bool]:
    """Run Stage 3 FreeRouting handoff (or skip cleanly if already routed or missing tools)."""
    if eff_strategy == "hybrid":
        conn_pre_fr = check_pcb_connectivity(pcb_root)
        remaining_pre_fr = [
            item["net"]
            for item in (conn_pre_fr.get("incomplete_nets") or ())
            if item.get("net") and item["net"] not in plane_nets
        ]
        if not remaining_pre_fr:
            return {"status": "skipped_already_routed", "remaining_nets": []}, False

    fr_cfg = routing_cfg.get("freerouting") if isinstance(routing_cfg.get("freerouting"), dict) else {}
    raw_fr_max_passes: int | None = None
    if eff_strategy == "hybrid" and spec_path.is_file():
        raw_spec = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        raw_fr = (raw_spec.get("routing") or {}).get("freerouting") if isinstance(raw_spec, dict) and isinstance(raw_spec.get("routing"), dict) else {}
        if isinstance(raw_fr, dict) and raw_fr.get("max_passes") is not None:
            raw_fr_max_passes = int(raw_fr["max_passes"])
    eff_max_passes = (
        raw_fr_max_passes
        if raw_fr_max_passes is not None
        else (25 if eff_strategy == "hybrid" else int(fr_cfg.get("max_passes", 25)))
    )
    fr_timeout_sec = float(fr_cfg.get("timeout_sec", 300.0))
    fr_cli_profile = str(fr_cfg.get("cli_profile", "auto"))
    locked_before = _count_locked_copper(pcb_root)

    eff_java = java_exe or (str(fr_cfg.get("java")).strip() if fr_cfg.get("java") else None)
    raw_jar = jar_path or (str(fr_cfg.get("jar")).strip() if fr_cfg.get("jar") else None)
    eff_jar: str | None = None
    if raw_jar:
        p_jar = Path(raw_jar)
        if p_jar.is_absolute():
            eff_jar = str(p_jar)
        else:
            rel_cand = (spec_path.parent / p_jar).resolve()
            eff_jar = str(rel_cand if rel_cand.is_file() or not p_jar.is_file() else p_jar.resolve())

    fr_env = route_freerouting.check_freerouting_env(explicit_java=eff_java, explicit_jar=eff_jar)
    dsn_path, ses_path = pcb_path.with_suffix(".dsn"), pcb_path.with_suffix(".ses")
    protect_flag = bool(has_corridor_specs) if eff_strategy == "hybrid" else bool(has_corridor_specs or is_existing_pcb)
    if not fr_env["ready"]:
        dsn_text, dsn_meta = export_pcb_to_dsn(
            pcb_root, pcb_path=pcb_path, contract=eff_contract, protect_existing=protect_flag
        )
        write_utf8_no_bom(dsn_path, dsn_text)
        return {
            "status": "skipped_missing_tool",
            "dsn_path": str(dsn_path),
            "dsn_meta": dsn_meta,
            "locked_before": locked_before,
            "missing_reasons": fr_env["missing_reasons"],
        }, True

    fr_json = reports_dir / "freerouting_report.json"
    fr_cmd = [
        sys.executable, str(SCRIPT_DIR / "route_freerouting.py"), "--pcb", str(pcb_path),
        "--spec", str(spec_path), "--dsn", str(dsn_path), "--ses", str(ses_path),
        "--max-passes", str(eff_max_passes),
        "--timeout-sec", str(fr_timeout_sec),
        "--cli-profile", fr_cli_profile,
        "--no-polish", "--no-backup", "--out-json", str(fr_json),
    ]
    if protect_flag:
        fr_cmd.append("--protect-existing")
    if eff_java:
        fr_cmd.extend(["--java", eff_java])
    if eff_jar:
        fr_cmd.extend(["--jar", eff_jar])
    fr_proc = _run_subprocess(fr_cmd, timeout=max(DEFAULT_SUBPROCESS_TIMEOUT_SEC, fr_timeout_sec + 30.0))
    fr_data = json.loads(fr_json.read_text(encoding="utf-8")) if fr_json.is_file() else {}
    pcb_post_fr = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    return {
        "status": "passed" if fr_proc.returncode == 0 else "failed",
        "returncode": fr_proc.returncode,
        "max_passes": eff_max_passes,
        "locked_before": locked_before,
        "locked_after": _count_locked_copper(pcb_post_fr),
        "detail": fr_data or (fr_proc.stderr or fr_proc.stdout).strip(),
    }, False


def _execute_hybrid_fallback(
    *,
    pcb_path: Path,
    rules: RoutingRules,
    eff_contract: dict[str, Any],
    astar_cfg: dict[str, Any],
    plane_nets: set[str],
    eff_forbid_diff_vias: bool,
    is_diy_single: bool,
    power_widening: bool = True,
) -> dict[str, Any]:
    """Run Stage 4 built-in A* residual fallback finisher without unlocking Stage 1-2 traces."""
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    conn_post_fr = check_pcb_connectivity(pcb_root)
    residual_nets = sorted(
        item["net"]
        for item in (conn_post_fr.get("incomplete_nets") or ())
        if item.get("net") and item["net"] not in plane_nets
    )
    if not residual_nets:
        return {"status": "skipped_no_residual_nets", "residual_nets_before": []}
    fallback_res = route_pcb_astar(
        pcb_root,
        rules,
        contract=eff_contract,
        grid_mm=astar_cfg.get("grid_mm"),
        lock_mode="none",
        forbid_diff_vias=eff_forbid_diff_vias,
        skip_plane_trunks=bool(astar_cfg.get("skip_plane_trunks", True)),
        max_expansions=astar_cfg.get("max_expansions"),
        allowed_layers=["B.Cu"] if is_diy_single else None,
        allow_vias=False if is_diy_single else None,
        target_nets=set(residual_nets),
        critical_only=False,
        power_widening=power_widening,
    )
    write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
    return {
        "status": fallback_res["status"],
        "residual_nets_before": residual_nets,
        "astar": fallback_res,
    }


def _count_copper_items(pcb_root: list) -> tuple[int, int]:
    segs = sum(1 for it in pcb_root if isinstance(it, list) and it and it[0] == "segment")
    vias = sum(1 for it in pcb_root if isinstance(it, list) and it and it[0] == "via")
    return segs, vias


def _prepare_incremental_reroute(
    pcb_root: list,
    pcb_path: Path,
    cache_dir: Path | None,
    routing_cfg: dict[str, Any],
    routing_stage: dict[str, Any],
) -> tuple[list, set[str] | None]:
    """Strip unlocked copper for affected nets when a small incremental reroute is eligible."""
    prev_routed = (cache_dir / "stage_routing.kicad_pcb") if cache_dir is not None else None
    if prev_routed is None or not prev_routed.is_file() or not bool(routing_cfg.get("incremental_reroute", True)):
        return pcb_root, None
    segs_before, vias_before = _count_copper_items(pcb_root)
    if segs_before == 0 and vias_before == 0:
        prev_root = parse_sexp(prev_routed.read_text(encoding="utf-8-sig"))
        p_segs, p_vias = _count_copper_items(prev_root)
        if p_segs > 0 or p_vias > 0:
            move_check = compute_incremental_reroute_targets(prev_routed, pcb_path)
            if not move_check.get("moved_refs") and not move_check.get("added_or_removed_refs"):
                pcb_root = prev_root
                write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
                segs_before, vias_before = p_segs, p_vias
    inc_plan = compute_incremental_reroute_targets(prev_routed, pcb_path)
    inc_plan["segments_before"] = segs_before
    inc_plan["vias_before"] = vias_before
    routing_stage["incremental_reroute"] = inc_plan
    if not inc_plan.get("eligible"):
        inc_plan["segments_preserved"] = segs_before
        inc_plan["vias_preserved"] = vias_before
        return pcb_root, None
    inc_target_nets = set(inc_plan["affected_nets"])
    id_to_net: dict[int, str] = {}
    for it in pcb_root:
        if isinstance(it, list) and len(it) >= 3 and it[0] == "net":
            try:
                id_to_net[int(it[1])] = str(it[2])
            except (TypeError, ValueError):
                pass
    kept_root = []
    for it in pcb_root:
        if isinstance(it, list) and it and it[0] in ("segment", "via") and not is_item_locked(it):
            nsub = find_sub(it, "net")
            nname = ""
            if nsub and len(nsub) >= 2:
                try:
                    nname = id_to_net.get(int(nsub[1]), str(nsub[1]))
                except (TypeError, ValueError):
                    nname = str(nsub[1])
            if nname in inc_target_nets:
                continue
        kept_root.append(it)
    segs_kept, vias_kept = _count_copper_items(kept_root)
    inc_plan["segments_preserved"] = segs_kept
    inc_plan["vias_preserved"] = vias_kept
    total_before = segs_before + vias_before
    total_stripped = total_before - (segs_kept + vias_kept)
    if total_before >= 40 and total_stripped > 0.45 * total_before:
        inc_plan["eligible"] = False
        inc_plan["reason"] = "exceeds_copper_churn_threshold"
        inc_plan["segments_preserved"] = segs_before
        inc_plan["vias_preserved"] = vias_before
        return pcb_root, None
    return kept_root, inc_target_nets


def _run_post_route_passes(
    *,
    pcb_path: Path,
    rules: Any,
    eff_contract: dict[str, Any],
    routing_stage: dict[str, Any],
    polish_enabled: bool,
    chamfer_mm: float,
    is_existing_pcb: bool,
) -> None:
    """Run optional post-route polish, DDR length tuning, and silkscreen label placement."""
    if polish_enabled and (routing_stage["astar"] is None or routing_stage["freerouting"] is not None):
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        polish_summary = polish_pcb_ast(pcb_root, chamfer_mm=chamfer_mm, respect_locked=True, split_junctions=True, rules=rules)
        if (
            polish_summary["splits_performed"] > 0
            or polish_summary["bends_chamfered"] > 0
            or polish_summary.get("power_via_stubs_cleaned", 0) > 0
            or polish_summary["segments_after"] != polish_summary["segments_before"]
        ):
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
        routing_stage["polish"] = polish_summary
    elif polish_enabled:
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        polish_summary = polish_pcb_ast(
            pcb_root, chamfer_mm=0.0, respect_locked=True, split_junctions=False, rules=rules,
            clean_locked_power_stubs=(str(routing_stage.get("strategy") or "") != "hybrid"),
        )
        if polish_summary.get("power_via_stubs_cleaned", 0) > 0:
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
        routing_stage["polish"] = polish_summary

    if eff_contract.get("length_groups"):
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        ddr_res = tune_length_groups_on_pcb(pcb_root, rules, eff_contract)
        if ddr_res.get("segments_modified", 0) > 0:
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
        routing_stage["ddr_tuning"] = ddr_res

    place_cfg = eff_contract.get("placement") if isinstance(eff_contract.get("placement"), dict) else {}
    if not is_existing_pcb and place_cfg.get("optimize_silkscreen", True):
        pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        silk_res = optimize_silkscreen_labels(pcb_root)
        if silk_res.get("moved", 0) > 0:
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
        routing_stage["silkscreen"] = silk_res


def _strip_unlocked_copper(pcb_root: list[Any]) -> tuple[list[Any], dict[str, int]]:
    """Remove unlocked segment/arc/via copper before a full reroute while keeping locked copper and zones."""
    stripped = {"segments": 0, "vias": 0, "arcs": 0}
    key_map = {"segment": "segments", "via": "vias", "arc": "arcs"}
    kept: list[Any] = []
    for it in pcb_root:
        if isinstance(it, list) and it and it[0] in key_map and not is_item_locked(it):
            stripped[key_map[it[0]]] += 1
            continue
        kept.append(it)
    return kept, stripped


def _stage_route(
    *,
    spec_path: Path,
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    reports_dir: Path,
    eff_contract: dict[str, Any],
    fab_mode: str,
    is_existing_pcb: bool,
    routing_strategy: str | None,
    java_exe: str | None,
    jar_path: str | None,
    forbid_diff_vias: bool = False,
    power_widening: bool = True,
    cache_dir: Path | None = None,
    sync_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Stage 3: Hybrid routing (Built-in A* / Corridor / FreeRouting / Auto) + 45-deg polish."""
    routing_cfg = eff_contract.get("routing") if isinstance(eff_contract.get("routing"), dict) else {}
    ver_cfg = eff_contract.get("verification") if isinstance(eff_contract.get("verification"), dict) else {}
    eff_strategy = (routing_strategy or routing_cfg.get("strategy") or "auto").strip().lower()
    has_corridor_specs = bool(eff_contract.get("routes") or eff_contract.get("buses"))
    polish_enabled = bool(routing_cfg.get("polish_45deg", True))
    chamfer_mm = float(routing_cfg.get("chamfer_mm", 0.5))
    eff_forbid_diff_vias = bool(forbid_diff_vias or ver_cfg.get("forbid_diff_vias", False) or fab_mode == "jlcpcb-6l-highspeed")

    freerouting_skipped = False
    routing_stage: dict[str, Any] = {
        "strategy": eff_strategy,
        "corridor": None,
        "astar": None,
        "freerouting": None,
        "astar_fallback": None,
        "polish": None,
    }
    if eff_strategy == "skip":
        routing_stage["status"] = "skipped"
        return routing_stage, freerouting_skipped

    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    eff_strategy, resolved_from_auto = _resolve_auto_routing_strategy(eff_strategy, eff_contract, fab_mode, pcb_root)
    routing_stage["strategy"] = eff_strategy
    routing_stage["resolved_from_auto"] = resolved_from_auto
    rules = RoutingRules.from_sources(
        pcb_path, dru_path=dru_path if dru_path.is_file() else None, pro_path=pro_path if pro_path.is_file() else None, contract=eff_contract
    )
    if eff_strategy in ("corridor", "astar", "hybrid", "auto") and has_corridor_specs:
        cor_report = route_corridors_on_ast(pcb_root, eff_contract, rules, replace_existing=True)
        write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
        routing_stage["corridor"] = cor_report

    astar_cfg = routing_cfg.get("astar") if isinstance(routing_cfg.get("astar"), dict) else {}
    hybrid_cfg = routing_cfg.get("hybrid") if isinstance(routing_cfg.get("hybrid"), dict) else {}
    is_diy_single = fab_mode == "diy-water-wash" or rules.is_single_sided_bcu()
    if eff_strategy in ("astar", "hybrid") or (eff_strategy == "auto" and not check_pcb_connectivity(pcb_root)["all_connected"]):
        is_hybrid = eff_strategy == "hybrid"
        inc_target_nets: set[str] | None = None
        skip_redundant_astar = False
        if is_existing_pcb and not is_hybrid:
            pcb_root, inc_target_nets = _prepare_incremental_reroute(
                pcb_root, pcb_path, cache_dir, routing_cfg, routing_stage
            )
            if inc_target_nets is None:
                segs_now, vias_now = _count_copper_items(pcb_root)
                if segs_now > 0 or vias_now > 0:
                    eco_geom_changed = bool((sync_meta or {}).get("geometry_changed", True))
                    if (not eco_geom_changed) and check_pcb_connectivity(pcb_root)["all_connected"]:
                        skip_redundant_astar = True
                        routing_stage["astar"] = {
                            "status": "skipped_preserved_existing",
                            "segments_preserved": segs_now,
                            "vias_preserved": vias_now,
                            "failed_connections": [],
                        }
                    else:
                        pcb_root, stripped_counts = _strip_unlocked_copper(pcb_root)
                        routing_stage["full_reroute_stripped_unlocked"] = stripped_counts
        if not skip_redundant_astar:
            astar_report = route_pcb_astar(
                pcb_root, rules, contract=eff_contract, grid_mm=astar_cfg.get("grid_mm"),
                lock_mode="all" if is_hybrid else str(astar_cfg.get("lock_mode") or "none"),
                forbid_diff_vias=eff_forbid_diff_vias, skip_plane_trunks=bool(astar_cfg.get("skip_plane_trunks", True)),
                max_expansions=astar_cfg.get("max_expansions"), allowed_layers=["B.Cu"] if is_diy_single else None,
                allow_vias=False if is_diy_single else None,
                target_nets=inc_target_nets,
                critical_only=is_hybrid,
                lock_classes=hybrid_cfg.get("lock_classes") if is_hybrid else None,
                power_widening=power_widening,
                allow_in2_short_routing=bool(astar_cfg.get("allow_in2_short_routing", False)),
            )
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
            routing_stage["astar"] = astar_report

    plane_nets = set((routing_stage["astar"] or {}).get("plane_nets_via_only") or ())
    if eff_strategy in ("freerouting", "hybrid"):
        routing_stage["freerouting"], freerouting_skipped = _execute_freerouting_step(
            eff_strategy=eff_strategy, spec_path=spec_path, pcb_path=pcb_path, pcb_root=pcb_root,
            reports_dir=reports_dir, eff_contract=eff_contract, routing_cfg=routing_cfg,
            has_corridor_specs=has_corridor_specs, is_existing_pcb=is_existing_pcb, plane_nets=plane_nets,
            java_exe=java_exe, jar_path=jar_path,
        )

    if eff_strategy == "hybrid":
        routing_stage["astar_fallback"] = _execute_hybrid_fallback(
            pcb_path=pcb_path, rules=rules, eff_contract=eff_contract, astar_cfg=astar_cfg,
            plane_nets=plane_nets, eff_forbid_diff_vias=eff_forbid_diff_vias, is_diy_single=is_diy_single,
            power_widening=power_widening,
        )

    _run_post_route_passes(
        pcb_path=pcb_path,
        rules=rules,
        eff_contract=eff_contract,
        routing_stage=routing_stage,
        polish_enabled=polish_enabled,
        chamfer_mm=chamfer_mm,
        is_existing_pcb=is_existing_pcb,
    )
    astar_meta = routing_stage.get("astar") or {}
    copper_changed = bool(
        (astar_meta.get("segments_added") or 0) > 0
        or (astar_meta.get("vias_added") or 0) > 0
        or (routing_stage.get("corridor") or {}).get("segments_added")
        or (routing_stage.get("freerouting") or {}).get("status") == "passed"
        or routing_stage.get("full_reroute_stripped_unlocked")
    )
    if copper_changed:
        cur_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        stale_cleared = 0
        for item in cur_root:
            if isinstance(item, list) and item and item[0] == "zone" and find_sub(item, "keepout") is None:
                before_len = len(item)
                item[:] = [el for el in item if not (isinstance(el, list) and el and el[0] == "filled_polygon")]
                if len(item) != before_len:
                    stale_cleared += 1
        if stale_cleared > 0:
            write_utf8_no_bom(pcb_path, dump_sexp(cur_root) + "\n")
            routing_stage["stale_pour_fills_cleared"] = stale_cleared

    cor_errs = (routing_stage["corridor"] or {}).get("errors") or []
    routing_stage["status"] = "failed" if cor_errs else "passed"
    return routing_stage, freerouting_skipped


def _recover_split_plane_nets(
    pcb_root, rules, eff_contract, astar_cfg, forbid_diff_vias, power_widening,
    is_diy_single, split_nets, measured,
):
    """Route high-current split rails off inner planes first, then remaining split rails."""
    rail_currents = ((eff_contract.get("fab") or {}).get("rail_currents_a") or {})
    plane_layers = {
        str(p.get("layer"))
        for p in (eff_contract.get("pours") or ())
        if isinstance(p, dict) and str(p.get("layer") or "") not in ("", "F.Cu", "B.Cu")
    }
    board_layers = extract_routing_context(pcb_root).get("copper_layers") or []
    sig_only_layers = [ly for ly in board_layers if ly not in plane_layers] or None
    hc_split = [] if is_diy_single else [n for n in split_nets if float(rail_currents.get(n, 0.0) or 0.0) > 0.5]
    lc_split = split_nets if is_diy_single else [n for n in split_nets if n not in set(hc_split)]
    common_kw = dict(
        contract=eff_contract, grid_mm=astar_cfg.get("grid_mm"),
        lock_mode=str(astar_cfg.get("lock_mode") or "none"), forbid_diff_vias=forbid_diff_vias,
        skip_plane_trunks=False, max_expansions=min(int(astar_cfg.get("max_expansions") or 50000), 15000),
        measured_plane_islands=measured, power_widening=power_widening,
    )
    rec_res = None
    added_copper = 0
    lc_failed_nets: set[str] = set()
    if hc_split:
        rec_res = route_pcb_astar(
            pcb_root, rules, allowed_layers=sig_only_layers, allow_vias=None, target_nets=set(hc_split), **common_kw,
        )
        added_copper += int((rec_res or {}).get("segments_added") or 0) + int((rec_res or {}).get("vias_added") or 0)
    if lc_split:
        rec_lc = route_pcb_astar(
            pcb_root, rules, allowed_layers=["B.Cu"] if is_diy_single else None,
            allow_vias=False if is_diy_single else None, target_nets=set(lc_split), **common_kw,
        )
        added_copper += int((rec_lc or {}).get("segments_added") or 0) + int((rec_lc or {}).get("vias_added") or 0)
        lc_failed_nets = {str(fc.get("net") or "") for fc in ((rec_lc or {}).get("failed_connections") or ())}
        rec_res = rec_lc if rec_res is None else rec_res
    return rec_res, lc_failed_nets, added_copper


def _stage_refill_and_recover(
    *,
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    eff_contract: dict[str, Any],
    fab_mode: str,
    routing_stage: dict[str, Any],
    kicad_cli: str | None,
    skip_kicad_cli: bool,
    forbid_diff_vias: bool,
    power_widening: bool = True,
) -> dict[str, Any]:
    """Run Stage 3.5 auto_island generation, zone refill, and split-plane recovery."""
    ai_res: dict[str, Any] | None = None
    if any(bool(p.get("auto_island")) for p in (eff_contract.get("pours") or ())):
        pcb_root_ai = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        ai_res = generate_auto_islands(pcb_root_ai, eff_contract)
        if ai_res.get("islands"):
            write_utf8_no_bom(pcb_path, dump_sexp(pcb_root_ai) + "\n")
        routing_stage["auto_island"] = ai_res
    refill_timeout = _resolve_zone_refill_timeout_sec(eff_contract)
    refill_stage = _stage_refill_zones(pcb_path=pcb_path, kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, timeout_sec=refill_timeout)
    if ai_res is not None:
        refill_stage["auto_island"] = ai_res
    astar_res = routing_stage.get("astar")
    plane_nets = set(astar_res.get("plane_nets_via_only") or ()) if isinstance(astar_res, dict) else set()
    if not plane_nets or refill_stage.get("unfilled_after", 1) != 0 or refill_stage.get("ast_unfilled_zones_skipped"):
        return refill_stage
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    conn = check_pcb_connectivity(pcb_root)
    measured = {
        item["net"]: [island["pads"] for island in item["islands"]]
        for item in conn.get("incomplete_nets", ()) if item["net"] in plane_nets
    }
    split_nets = sorted(measured)
    if not split_nets:
        return refill_stage

    routing_cfg = eff_contract.get("routing") if isinstance(eff_contract.get("routing"), dict) else {}
    astar_cfg = routing_cfg.get("astar") if isinstance(routing_cfg.get("astar"), dict) else {}
    rules = RoutingRules.from_sources(
        pcb_path, dru_path=dru_path if dru_path.is_file() else None, pro_path=pro_path if pro_path.is_file() else None, contract=eff_contract
    )
    is_diy_single = fab_mode == "diy-water-wash" or rules.is_single_sided_bcu()
    rec_res, lc_failed_nets, added_pass1 = _recover_split_plane_nets(
        pcb_root, rules, eff_contract, astar_cfg, forbid_diff_vias, power_widening,
        is_diy_single, split_nets, measured,
    )
    recovery_info: dict[str, Any] = {"recovered_nets": split_nets, "astar_recovery": rec_res}
    if added_pass1 > 0:
        if bool(routing_cfg.get("polish_45deg", True)):
            polish_pcb_ast(pcb_root, chamfer_mm=float(routing_cfg.get("chamfer_mm", 0.5)), respect_locked=True, split_junctions=True, rules=rules)
        write_utf8_no_bom(pcb_path, dump_sexp(pcb_root) + "\n")
        final_refill = _stage_refill_zones(pcb_path=pcb_path, kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, force=True, timeout_sec=refill_timeout)
    else:
        final_refill = refill_stage

    # Fallback pass: retry split plane nets unless an unconstrained lc_split attempt failed with identical islands.
    if not is_diy_single and final_refill.get("unfilled_after", 1) == 0 and not final_refill.get("ast_unfilled_zones_skipped"):
        pcb_root2 = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        conn2 = check_pcb_connectivity(pcb_root2)
        measured2 = {
            item["net"]: [island["pads"] for island in item["islands"]]
            for item in conn2.get("incomplete_nets", ())
            if item["net"] in plane_nets
            and not (item["net"] in lc_failed_nets and [island["pads"] for island in item["islands"]] == measured.get(item["net"]))
        }
        if measured2:
            split_nets2 = sorted(measured2)
            rec_res2 = route_pcb_astar(
                pcb_root2, rules, contract=eff_contract, grid_mm=astar_cfg.get("grid_mm"),
                lock_mode=str(astar_cfg.get("lock_mode") or "none"), forbid_diff_vias=forbid_diff_vias,
                skip_plane_trunks=False, max_expansions=min(int(astar_cfg.get("max_expansions") or 50000), 15000),
                allowed_layers=None, allow_vias=None, target_nets=set(split_nets2),
                measured_plane_islands=measured2, power_widening=power_widening,
            )
            recovery_info["fallback_recovered_nets"] = split_nets2
            recovery_info["fallback_astar_recovery"] = rec_res2
            added_pass2 = int((rec_res2 or {}).get("segments_added") or 0) + int((rec_res2 or {}).get("vias_added") or 0)
            if added_pass2 > 0:
                if bool(routing_cfg.get("polish_45deg", True)):
                    polish_pcb_ast(pcb_root2, chamfer_mm=float(routing_cfg.get("chamfer_mm", 0.5)), respect_locked=True, split_junctions=True, rules=rules)
                write_utf8_no_bom(pcb_path, dump_sexp(pcb_root2) + "\n")
                final_refill = _stage_refill_zones(pcb_path=pcb_path, kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, force=True, timeout_sec=refill_timeout)

    routing_stage["plane_island_recovery"] = recovery_info
    if ai_res is not None:
        final_refill["auto_island"] = ai_res
    return final_refill


def _resolve_preview_mode(preview_mode: str | None, skip_preview: bool) -> str:
    if skip_preview:
        return "never"
    eff = (preview_mode or "on-pass").strip().lower()
    if eff not in VALID_PREVIEW_MODES:
        raise ValueError(f"Invalid preview_mode {preview_mode!r}; allowed: {', '.join(VALID_PREVIEW_MODES)}")
    return eff


def _stage_preview(
    *,
    pcb_path: Path,
    sch_path: Path,
    reports_dir: Path,
    kicad_cli: str | None,
    skip_preview: bool = False,
    preview_mode: str | None = None,
    all_passed: bool = True,
    repair_suggestions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Non-fatal visual preview export respecting `--preview-mode {on-pass,always,never}`."""
    eff_mode = _resolve_preview_mode(preview_mode, skip_preview)
    if eff_mode == "never":
        return {"status": "skipped", "mode": "never", "reason": "skip_preview enabled", "pcb_top_png": None, "pcb_bottom_png": None, "sch_svg": None, "warnings": []}

    top_only = False
    if eff_mode == "on-pass" and not all_passed:
        codes = {str(s.get("code") or "") for s in (repair_suggestions or ())}
        if codes & _TOP_ONLY_PREVIEW_CODES:
            top_only = True
        else:
            return {"status": "skipped_on_fail", "mode": "on-pass", "reason": "preview_mode=on-pass deferred until all Iron Laws pass", "pcb_top_png": None, "pcb_bottom_png": None, "sch_svg": None, "warnings": []}

    if not kicad_cli:
        return {"status": "skipped_no_kicad_cli", "mode": eff_mode, "reason": "kicad-cli unavailable", "pcb_top_png": None, "pcb_bottom_png": None, "sch_svg": None, "warnings": []}

    top_png = reports_dir / "preview_pcb_top.png"
    bot_png = reports_dir / "preview_pcb_bottom.png"
    sch_svg = reports_dir / "preview_sch.svg"

    def _render_side(side: str, out_file: Path) -> tuple[str | None, str | None]:
        out_file.unlink(missing_ok=True)
        proc = _run_subprocess(
            [kicad_cli, "pcb", "render", "--side", side, "-w", "1600", "-h", "1000", "--background", "opaque", "-o", str(out_file), str(pcb_path)],
            timeout=90.0,
        )
        if proc.returncode == 0 and out_file.is_file() and out_file.stat().st_size > 0:
            return str(out_file), None
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return None, f"PCB {side} render failed: {detail}"

    def _export_sch_svg() -> tuple[str | None, str | None]:
        if not sch_path.is_file():
            return None, None
        sch_svg.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory(prefix="kicad_sch_svg_") as tmp_dir:
            proc = _run_subprocess([kicad_cli, "sch", "export", "svg", "-o", tmp_dir, str(sch_path)], timeout=60.0)
            tmp_root = Path(tmp_dir)
            cand = tmp_root / f"{sch_path.stem}.svg"
            if not cand.is_file():
                svgs = sorted(tmp_root.glob("*.svg"))
                cand = svgs[0] if svgs else cand
            if proc.returncode == 0 and cand.is_file() and cand.stat().st_size > 0:
                shutil.copyfile(cand, sch_svg)
                return str(sch_svg), None
            detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return None, f"Schematic SVG export failed: {detail}"

    if top_only:
        top_out, top_warn = _render_side("top", top_png)
        return {"status": "diagnostic_top_only" if top_out else "failed", "mode": eff_mode, "pcb_top_png": top_out, "pcb_bottom_png": None, "sch_svg": None, "warnings": [top_warn] if top_warn else []}

    attempted = 2 + (1 if sch_path.is_file() else 0)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        fut_top = pool.submit(_render_side, "top", top_png)
        fut_bot = pool.submit(_render_side, "bottom", bot_png)
        fut_sch = pool.submit(_export_sch_svg)
        top_out, top_warn = fut_top.result()
        bot_out, bot_warn = fut_bot.result()
        sch_out, sch_warn = fut_sch.result()

    warnings = [w for w in (top_warn, bot_warn, sch_warn) if w]
    succeeded = sum(1 for r in (top_out, bot_out, sch_out) if r is not None)
    status = "passed" if succeeded == attempted else ("partial" if succeeded > 0 else "failed")
    return {"status": status, "mode": eff_mode, "pcb_top_png": top_out, "pcb_bottom_png": bot_out, "sch_svg": sch_out, "warnings": warnings}


def _run_bom_audit_stage(
    *,
    fab_mode: str,
    eff_contract: dict[str, Any],
    reports_dir: Path,
    exports_manifest: dict[str, Any] | None,
    check_lcsc_online: bool,
    lcsc_cache: Path | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Ensure BOM-001/BOM-002 audit runs for non-DIY boards and extract cpl_audit if exported."""
    fab_pack = (exports_manifest or {}).get("fab_pack") if isinstance((exports_manifest or {}).get("fab_pack"), dict) else {}
    cpl_audit = fab_pack.get("cpl_audit") if isinstance(fab_pack.get("cpl_audit"), dict) else None
    if fab_mode == "diy-water-wash":
        return None, cpl_audit
    bom_data = fab_pack.get("bom_audit") if isinstance(fab_pack.get("bom_audit"), dict) else None
    if bom_data is None:
        bom_csv = Path(fab_pack["jlcpcb_bom_csv"]) if fab_pack.get("jlcpcb_bom_csv") else None
        bom_data = audit_bom(
            eff_contract,
            bom_csv,
            check_online=check_lcsc_online,
            cache_path=lcsc_cache,
        )
        reports_dir.mkdir(parents=True, exist_ok=True)
        write_utf8_no_bom(reports_dir / "bom_audit.json", json.dumps(bom_data, indent=2) + "\n")
    return bom_data, cpl_audit


def _stage_export(
    *,
    export_dir: Path | None,
    export_anyway: bool,
    all_passed: bool,
    kicad_cli: str | None,
    sch_path: Path,
    pcb_path: Path,
    fab_mode: str,
    spec_path: Path,
    eff_contract: dict[str, Any],
    require_routed: bool = True,
    routing_skipped: bool = False,
    reports_dir: Path | None = None,
    check_lcsc_online: bool = False,
    lcsc_cache: Path | None = None,
    strict_cpl: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[str]]:
    """Stage 5: Optional lightweight manufacturing pack export."""
    if export_dir is None:
        return None, None, []
    export_dir = export_dir.resolve()
    if not (all_passed or export_anyway):
        return None, {
            "status": "skipped_gate_failed",
            "reason": "Export blocked because not all 4 Iron Laws passed (pass --export-anyway to force).",
        }, []
    if kicad_cli:
        pack_info: dict[str, Any] = {}
        export_errors = kicad_gate.export_artifacts(
            kicad_cli,
            sch_path if sch_path.is_file() else None,
            pcb_path,
            fab_mode,
            export_dir,
            spec_path=spec_path,
            out_pack_info=pack_info,
            check_lcsc_online=check_lcsc_online,
            lcsc_cache=lcsc_cache,
            strict_cpl=strict_cpl,
            report_dir=reports_dir,
        )
        gerber_val: dict[str, Any] | None = None
        if (export_dir / "gerbers").is_dir() or (export_dir / "gerbers_and_drill.zip").is_file():
            gerber_val = validate_gerbers.validate_gerbers(export_dir, contract=eff_contract)
            write_utf8_no_bom(export_dir / "gerber_validation.json", json.dumps(gerber_val, indent=2) + "\n")
            if not gerber_val["passed"]:
                blocking_errs = list(gerber_val["errors"])
                if not require_routed or routing_skipped:
                    _unrouted_tokens = ("Empty copper Gerber layer", "zero drill hits", "Empty solder mask layer")
                    blocking_errs = [e for e in blocking_errs if not any(tok in e for tok in _unrouted_tokens)]
                if blocking_errs:
                    export_errors = [*export_errors, *(f"GERBER: {e}" for e in blocking_errs)]
        manifest = {
            "export_dir": str(export_dir),
            "kicad_cli_used": True,
            "errors": export_errors,
            "files": sorted(str(p.relative_to(export_dir)) for p in export_dir.rglob("*") if p.is_file()),
            "fab_pack": pack_info or None,
            "gerber_validation": gerber_val,
        }
        return manifest, {"status": "failed" if export_errors else "passed", **manifest}, export_errors
    pack_info = build_fab_pack(
        fab_mode, export_dir, pcb_path=pcb_path, sch_path=sch_path if sch_path.is_file() else None, contract=eff_contract,
        strict_cpl=strict_cpl,
    )
    manifest = {"export_dir": str(export_dir), "kicad_cli_used": False, "errors": [], "fab_pack": pack_info}
    return manifest, {"status": "passed", **manifest}, []


def _finalize_pipeline_report(
    *,
    contract: dict[str, Any],
    eff_contract: dict[str, Any] | None = None,
    fab_mode: str,
    spec_path: Path,
    out_dir: Path,
    sch_path: Path,
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    final_report_path: Path,
    stages: dict[str, Any],
    iron_laws: dict[str, Any],
    deep_res: dict[str, Any] | None,
    refill_stage: dict[str, Any],
    v_res: dict[str, Any],
    repair_suggestions: list[dict[str, Any]],
    exports_manifest: dict[str, Any] | None,
    export_errors: list[str],
    preview_stage: dict[str, Any],
    skip_kicad_cli: bool,
    t0: float,
    stage_timings_s: dict[str, float] | None = None,
    resume_meta: dict[str, Any] | None = None,
    export_review_bundle: bool = False,
    bom_audit: dict[str, Any] | None = None,
    cpl_audit: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    fr_adv = _compute_freerouting_advisory(eff_contract or contract, stages.get("routing"), v_res.get("connectivity"))
    if isinstance(stages.get("routing"), dict):
        stages["routing"]["freerouting_advisory"] = fr_adv
    timings = {
        k: round(float((stage_timings_s or {}).get(k, 0.0)), 3)
        for k in ("validate_deep", "fab_rules", "project_sync", "placement", "routing", "zone_refill", "verification", "preview", "export")
    }
    elapsed = round(time.monotonic() - t0, 3)
    files_map: dict[str, Any] = {
        "sch": str(sch_path) if sch_path.is_file() else None,
        "pcb": str(pcb_path),
        "pro": str(pro_path),
        "dru": str(dru_path),
    }
    bom_json_path = out_dir / "reports" / "bom_audit.json"
    if bom_json_path.is_file():
        files_map["bom_audit"] = str(bom_json_path)
    previews_map = {
        "pcb_top_png": preview_stage.get("pcb_top_png"),
        "pcb_bottom_png": preview_stage.get("pcb_bottom_png"),
        "sch_svg": preview_stage.get("sch_svg"),
    }
    payload: dict[str, Any] = {
        "schema_version": "1.0", "project": contract["project"], "project_stem": contract["project_stem"], "mode": fab_mode,
        "spec": str(spec_path), "out_dir": str(out_dir),
        "files": files_map,
        "previews": previews_map,
        "stages": stages, "stage_timings_s": timings, "iron_laws": iron_laws,
        "freerouting_advisory": fr_adv,
        "bom_audit": bom_audit,
        "diagnostics": {"deep_validation": deep_res, "zone_refill": refill_stage, "erc": v_res["erc_report"], "drc": v_res["drc_report"], "connectivity": v_res["connectivity"], "diy_guardrail_errors": v_res["diy_errors"], "si_emc": v_res["si_report"]},
        "repair_suggestions": repair_suggestions, "exports": exports_manifest, "elapsed_sec": elapsed,
    }
    write_actionable_fixes(payload, out_dir / "reports")
    if export_review_bundle:
        rb_path = out_dir / "reports" / "review_bundle.json"
        bundle = build_review_bundle(
            contract=contract, eff_contract=eff_contract or contract, fab_mode=fab_mode,
            files=files_map, previews=previews_map, stages=stages, iron_laws=iron_laws,
            connectivity=v_res.get("connectivity"), si_report=v_res.get("si_report"),
            exports_manifest=exports_manifest, repair_suggestions=repair_suggestions,
            stage_timings_s=timings, elapsed_sec=elapsed,
            bom_audit=bom_audit, cpl_audit=cpl_audit,
        )
        write_utf8_no_bom(rb_path, json.dumps(bundle, indent=2) + "\n")
        files_map["review_bundle"] = str(rb_path)
        payload["review_bundle_path"] = str(rb_path)
    if resume_meta is not None:
        payload["resume"] = resume_meta
    write_utf8_no_bom(final_report_path, json.dumps(payload, indent=2) + "\n")
    exit_code = 1 if export_errors else (0 if (iron_laws["all_passed"] or (skip_kicad_cli and iron_laws["status"] == "partial_no_kicad")) else 1)
    return exit_code, payload


def _prepare_resume_state(
    resume_from: str | None,
    *,
    cache_dir: Path,
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    hashes: dict[str, str],
    eff_contract: dict[str, Any],
) -> tuple[str | None, dict[str, Any]]:
    if not resume_from:
        return None, {"requested": None, "active": False}
    ok, reason, info = try_restore_stage_snapshot(
        cache_dir, resume_from, pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path, hashes=hashes, eff_contract=eff_contract
    )
    if ok:
        return resume_from, {"requested": resume_from, "active": True, "reason": reason, **info}
    return None, {"requested": resume_from, "active": False, "fallback_reason": reason}


def _execute_build_stages(
    *,
    spec_path: Path, out_dir: Path, sch_path: Path, pcb_path: Path, pro_path: Path, dru_path: Path,
    reports_dir: Path, cache_dir: Path, eff_contract: dict[str, Any], fab_rules: dict[str, Any], fab_mode: str,
    hashes: dict[str, str], active_resume: str | None, force_scaffold: bool, preserve_sch: bool,
    sync_poses: bool, skip_placement: bool, reoptimize_placement: bool, placement_mode: str | None,
    seed: int | None, use_cache: bool, routing_strategy: str | None, java_exe: str | None, jar_path: str | None,
    forbid_diff_vias: bool, skip_kicad_cli: bool, footprints_dirs: list[Path] | None, symbols_dirs: list[Path] | None,
    no_kicad_lib: bool, stages: dict[str, Any], timings: dict[str, float],
    sch_multipage: bool | str | None = None,
    power_widening: bool = True,
) -> tuple[Path, Path, Path, bool, list[str], dict[str, Any], str | None]:
    skip_order = ("placement", "routing", "pour", "verify")
    r_idx = skip_order.index(active_resume) if active_resume in skip_order else -1
    symbol_fallbacks: list[str] = []
    is_existing_pcb = pcb_path.is_file() and not force_scaffold

    t_s = time.monotonic()
    if r_idx >= 0:
        stages["project_sync"] = {"status": "resumed_skipped", "action": "resume"}
    else:
        sync_res = _stage_sync(
            spec_path=spec_path, pcb_path=pcb_path, sch_path=sch_path, reports_dir=reports_dir, eff_contract=eff_contract,
            fab_rules=fab_rules, force_scaffold=force_scaffold, preserve_sch=preserve_sch, sync_poses=sync_poses,
            footprints_dirs=footprints_dirs, symbols_dirs=symbols_dirs, no_kicad_lib=no_kicad_lib,
            sch_multipage=sch_multipage,
        )
        sch_path, pro_path, dru_path = sync_res["sch_path"], sync_res["pro_path"], sync_res["dru_path"]
        is_existing_pcb, symbol_fallbacks = sync_res["is_existing_pcb"], sync_res["symbol_fallbacks"]
        stages["project_sync"] = sync_res["stage_meta"]
        save_stage_snapshot(cache_dir, "sync", pcb_path, hashes)
    timings["project_sync"] = round(time.monotonic() - t_s, 3)

    t_s = time.monotonic()
    if r_idx >= 1:
        stages["placement"] = {"status": "resumed_skipped", "cache_hit": True}
    else:
        stages["placement"] = _stage_place(
            spec_path=spec_path, pcb_path=pcb_path, reports_dir=reports_dir, eff_contract=eff_contract, fab_mode=fab_mode,
            is_existing_pcb=is_existing_pcb, skip_placement=skip_placement, reoptimize_placement=reoptimize_placement,
            placement_mode=placement_mode, seed=seed, cache_dir=cache_dir, placement_sha256=hashes["placement_sha256"], use_cache=use_cache,
        )
        save_stage_snapshot(cache_dir, "placement", pcb_path, hashes)
    timings["placement"] = round(time.monotonic() - t_s, 3)

    freerouting_skipped = False
    t_s = time.monotonic()
    if r_idx >= 2:
        stages["routing"] = {"status": "resumed_skipped"}
    else:
        stages["routing"], freerouting_skipped = _stage_route(
            spec_path=spec_path, pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path, reports_dir=reports_dir,
            eff_contract=eff_contract, fab_mode=fab_mode, is_existing_pcb=is_existing_pcb, routing_strategy=routing_strategy,
            java_exe=java_exe, jar_path=jar_path, forbid_diff_vias=forbid_diff_vias, power_widening=power_widening,
            cache_dir=cache_dir,
            sync_meta=stages.get("project_sync"),
        )
        save_stage_snapshot(cache_dir, "routing", pcb_path, hashes)
    timings["routing"] = round(time.monotonic() - t_s, 3)

    kicad_cli = None if skip_kicad_cli else kicad_gate.find_kicad_cli()
    t_s = time.monotonic()
    if r_idx >= 3:
        refill_stage: dict[str, Any] = {"status": "resumed_skipped", "unfilled_after": 0, "drc_refill_flag": None, "ast_unfilled_zones_skipped": False}
    else:
        refill_stage = _stage_refill_and_recover(
            pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path, eff_contract=eff_contract, fab_mode=fab_mode,
            routing_stage=stages["routing"], kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli,
            forbid_diff_vias=forbid_diff_vias, power_widening=power_widening,
        )
        timings["zone_refill"] = round(time.monotonic() - t_s, 3)
        _maybe_auto_repair_residual(
            pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path, reports_dir=reports_dir,
            eff_contract=eff_contract, fab_mode=fab_mode, routing_stage=stages["routing"],
            kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, forbid_diff_vias=forbid_diff_vias,
            power_widening=power_widening,
        )
        if use_cache:
            extra = {"generated_project": generated_project_fingerprints((pcb_path, sch_path, pro_path, dru_path)),
                     "symbol_fallbacks": symbol_fallbacks, "zone_refill": refill_stage}
            save_stage_snapshot(cache_dir, "pour", pcb_path, hashes, extra=extra)
    stages["zone_refill"] = refill_stage
    timings.setdefault("zone_refill", round(time.monotonic() - t_s, 3))
    return sch_path, pro_path, dru_path, freerouting_skipped, symbol_fallbacks, refill_stage, kicad_cli


def _run_export_and_preview(
    *,
    iron_laws, export_dir, export_anyway, v_res, sch_path, pcb_path, fab_mode,
    spec_path, eff_contract, require_routed, stages, reports_dir,
    check_lcsc_online, lcsc_cache, strict_cpl, skip_preview, eff_preview_mode,
    deep_res, freerouting_skipped, timings,
):
    """Run export and preview concurrently when all Iron Laws pass."""
    export_kwargs = dict(
        export_dir=export_dir, export_anyway=export_anyway, all_passed=iron_laws["all_passed"],
        kicad_cli=v_res["kicad_cli"], sch_path=sch_path, pcb_path=pcb_path, fab_mode=fab_mode,
        spec_path=spec_path, eff_contract=eff_contract, require_routed=require_routed,
        routing_skipped=(str((stages.get("routing") or {}).get("strategy") or "") == "skip"),
        reports_dir=reports_dir, check_lcsc_online=check_lcsc_online, lcsc_cache=lcsc_cache, strict_cpl=strict_cpl,
    )
    want_export = export_dir is not None and (iron_laws["all_passed"] or export_anyway)
    overlap = want_export and iron_laws["all_passed"] and eff_preview_mode != "never" and not skip_preview
    t_post = time.monotonic()
    if overlap:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            exp_fut = pool.submit(_stage_export, **export_kwargs)
            prev_fut = pool.submit(
                _stage_preview,
                pcb_path=pcb_path, sch_path=sch_path, reports_dir=reports_dir, kicad_cli=v_res["kicad_cli"],
                skip_preview=skip_preview, preview_mode=eff_preview_mode, all_passed=True, repair_suggestions=None,
            )
            exports_manifest, export_stage, export_errors = exp_fut.result()
            preview_stage = prev_fut.result()
        timings["export"] = round(time.monotonic() - t_post, 3)
        timings["preview"] = 0.0
    else:
        exports_manifest, export_stage, export_errors = _stage_export(**export_kwargs)
        timings["export"] = round(time.monotonic() - t_post, 3)
        preview_stage = None
    bom_audit, cpl_audit = _run_bom_audit_stage(
        fab_mode=fab_mode, eff_contract=eff_contract, reports_dir=reports_dir,
        exports_manifest=exports_manifest, check_lcsc_online=check_lcsc_online, lcsc_cache=lcsc_cache,
    )
    repair_suggestions = build_repair_suggestions(
        deep_validation=deep_res, erc_report=v_res["erc_report"], drc_report=v_res["drc_report"],
        connectivity=v_res["connectivity"], diy_errors=v_res["diy_errors"], si_report=v_res["si_report"],
        fab_mode=fab_mode, freerouting_skipped=freerouting_skipped, board_origin_mm=eff_contract["board"]["origin_mm"],
        routing_stage=stages["routing"], contract=eff_contract, bom_audit=bom_audit, cpl_audit=cpl_audit,
    )
    if export_stage is not None:
        stages["export"] = export_stage
    if preview_stage is None:
        t_s = time.monotonic()
        preview_stage = _stage_preview(
            pcb_path=pcb_path, sch_path=sch_path, reports_dir=reports_dir, kicad_cli=v_res["kicad_cli"],
            skip_preview=skip_preview, preview_mode=eff_preview_mode, all_passed=bool(iron_laws["all_passed"]),
            repair_suggestions=repair_suggestions,
        )
        timings["preview"] = round(time.monotonic() - t_s, 3)
    stages["preview"] = preview_stage
    return exports_manifest, export_errors, preview_stage, bom_audit, cpl_audit, repair_suggestions


def _run_post_build_stages(
    *,
    contract: dict[str, Any],
    eff_contract: dict[str, Any],
    fab_mode: str,
    spec_path: Path,
    out_dir: Path,
    sch_path: Path,
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    reports_dir: Path,
    final_report_path: Path,
    export_dir: Path | None,
    export_anyway: bool,
    require_routed: bool,
    si_strict: bool,
    forbid_diff_vias: bool,
    skip_kicad_cli: bool,
    skip_preview: bool,
    eff_preview_mode: str,
    kicad_cli: str | None,
    freerouting_skipped: bool,
    symbol_fallbacks: list[dict[str, Any]],
    refill_stage: dict[str, Any],
    stages: dict[str, Any],
    timings: dict[str, float],
    deep_res: dict[str, Any],
    resume_meta: dict[str, Any],
    t0: float,
    export_review_bundle: bool = False,
    check_lcsc_online: bool = False,
    lcsc_cache: Path | None = None,
    strict_cpl: bool = False,
) -> tuple[int, dict[str, Any]]:
    t_s = time.monotonic()
    v_res = _stage_verify_parallel(
        pcb_path=pcb_path, sch_path=sch_path, pro_path=pro_path, reports_dir=reports_dir, eff_contract=eff_contract,
        fab_mode=fab_mode, si_strict=si_strict, forbid_diff_vias=forbid_diff_vias, skip_kicad_cli=skip_kicad_cli,
        kicad_cli=kicad_cli, drc_refill_flag=refill_stage.get("drc_refill_flag"),
    )
    iron_laws = evaluate_iron_laws(
        erc_report=v_res["erc_report"], drc_report=v_res["drc_report"], connectivity=v_res["connectivity"],
        diy_errors=v_res["diy_errors"], si_report=v_res["si_report"], require_routed=require_routed,
        si_strict=v_res["eff_si_strict"], kicad_cli_used=bool(v_res["kicad_cli"]),
        pcb_only=not sch_path.is_file(), symbol_fallbacks=symbol_fallbacks,
    )
    stages["verification"] = {
        "status": iron_laws["status"], "kicad_cli": v_res["kicad_cli"],
        "erc_report_path": str(v_res["erc_out"]) if v_res["erc_report"]["present"] else None,
        "drc_report_path": str(v_res["drc_out"]) if v_res["drc_report"]["present"] else None,
        "si_audit_path": str(v_res["si_out"]) if v_res["si_out"].is_file() else None,
    }
    timings["verification"] = round(time.monotonic() - t_s, 3)

    exports_manifest, export_errors, preview_stage, bom_audit, cpl_audit, repair_suggestions = _run_export_and_preview(
        iron_laws=iron_laws, export_dir=export_dir, export_anyway=export_anyway, v_res=v_res,
        sch_path=sch_path, pcb_path=pcb_path, fab_mode=fab_mode, spec_path=spec_path, eff_contract=eff_contract,
        require_routed=require_routed, stages=stages, reports_dir=reports_dir,
        check_lcsc_online=check_lcsc_online, lcsc_cache=lcsc_cache, strict_cpl=strict_cpl,
        skip_preview=skip_preview, eff_preview_mode=eff_preview_mode,
        deep_res=deep_res, freerouting_skipped=freerouting_skipped, timings=timings,
    )
    return _finalize_pipeline_report(
        contract=contract, eff_contract=eff_contract, fab_mode=fab_mode, spec_path=spec_path, out_dir=out_dir, sch_path=sch_path,
        pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path, final_report_path=final_report_path,
        stages=stages, iron_laws=iron_laws, deep_res=deep_res, refill_stage=refill_stage, v_res=v_res,
        repair_suggestions=repair_suggestions, exports_manifest=exports_manifest, export_errors=export_errors,
        preview_stage=preview_stage, skip_kicad_cli=skip_kicad_cli, t0=t0, stage_timings_s=timings, resume_meta=resume_meta,
        export_review_bundle=export_review_bundle, bom_audit=bom_audit, cpl_audit=cpl_audit,
    )


def _resolve_automatic_resume(
    resume_from, use_cache, force_scaffold, preserve_sch, sync_poses,
    reoptimize_placement, skip_placement, skip_kicad_cli, cache_dir, project_paths, hashes,
):
    can_resume = use_cache and not (force_scaffold or preserve_sch or sync_poses or reoptimize_placement or skip_placement)
    if resume_from is None and can_resume and not skip_kicad_cli:
        next_stage = cached_project_stage(cache_dir, project_paths, hashes)
        if next_stage == "rebuild":
            force_scaffold = True  # Refresh DRU/PRO; placement cache has its own key.
        else:
            resume_from = next_stage
    return force_scaffold, resume_from


def _restore_verification_metadata(active_resume, resume_meta, symbol_fallbacks, refill_stage, stages):
    if active_resume == "verify":
        cached = resume_meta.get("extra") or {}
        symbol_fallbacks = list(cached.get("symbol_fallbacks") or ())
        if cached.get("zone_refill"):
            refill_stage = {**cached["zone_refill"], "status": "resumed_skipped"}
            stages["zone_refill"] = refill_stage
    return symbol_fallbacks, refill_stage


@respect_offline_mode
def run_pipeline(
    spec_path: Path,
    out_dir: Path,
    *,
    mode: str | None = None,
    force_scaffold: bool = False,
    preserve_sch: bool = False,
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
    skip_preview: bool = False,
    preview_mode: str | None = None,
    resume_from: str | None = None,
    use_cache: bool = True,
    export_dir: Path | None = None,
    export_anyway: bool = False,
    report_path: Path | None = None,
    footprints_dirs: list[Path] | None = None,
    symbols_dirs: list[Path] | None = None,
    no_kicad_lib: bool = False,
    sch_multipage: bool | str | None = None,
    export_review_bundle: bool = False,
    check_lcsc_online: bool = False,
    lcsc_cache: Path | None = None,
    strict_cpl: bool = False,
    power_widening: bool = True,
) -> tuple[int, dict[str, Any]]:
    """Run the full closed-loop KiCad design pipeline and return `(exit_code, report_dict)`."""
    t0 = time.monotonic()
    eff_preview_mode = _resolve_preview_mode(preview_mode, skip_preview)
    spec_path, out_dir = spec_path.resolve(), out_dir.resolve()
    reports_dir, cache_dir = out_dir / "reports", out_dir / ".cache"
    reports_dir.mkdir(parents=True, exist_ok=True)
    final_report_path = report_path.resolve() if report_path else (reports_dir / "pipeline_report.json")

    contract = validate_and_normalize_contract(json.loads(spec_path.read_text(encoding="utf-8-sig")), default_project=spec_path.stem, base_dir=spec_path.parent)
    if blocked := frontier_report(contract, out_dir):
        if report_path:
            report_path.parent.mkdir(parents=True, exist_ok=True)
            write_utf8_no_bom(report_path, json.dumps(blocked, indent=2) + "\n")
        return 1, blocked
    fab_mode = _infer_fab_mode(contract, mode)
    eff_contract = _effective_contract_for_fab(contract, fab_mode)
    stem = contract["project_stem"]
    sch_path, pcb_path = out_dir / f"{stem}.kicad_sch", out_dir / f"{stem}.kicad_pcb"
    pro_path, dru_path = pcb_path.with_suffix(".kicad_pro"), pcb_path.with_suffix(".kicad_dru")
    stages: dict[str, Any] = {}
    timings: dict[str, float] = {}
    t_s = time.monotonic()
    pre_stage, deep_res, fail_payload = _stage_preflight(
        contract=contract, eff_contract=eff_contract, fab_mode=fab_mode, spec_path=spec_path, out_dir=out_dir,
        final_report_path=final_report_path, skip_deep_validate=skip_deep_validate, strict_validate=strict_validate,
        require_routed=require_routed, si_strict=si_strict, footprints_dirs=footprints_dirs, symbols_dirs=symbols_dirs, no_kicad_lib=no_kicad_lib, t0=t0,
    )
    timings["validate_deep"] = round(time.monotonic() - t_s, 3)
    stages["validate_deep"] = pre_stage
    if fail_payload is not None:
        write_actionable_fixes(fail_payload, reports_dir)
        write_utf8_no_bom(final_report_path, json.dumps(fail_payload, indent=2) + "\n")
        return 1, fail_payload

    t_s = time.monotonic()
    fab_rules, stages["fab_rules"] = _stage_rules(eff_contract)
    timings["fab_rules"] = round(time.monotonic() - t_s, 3)

    eff_preserve_sch = bool(preserve_sch or str(eff_contract.get("source_of_truth") or "").lower() == "schematic")
    hashes = compute_pipeline_hashes(
        eff_contract, fab_mode=fab_mode, placement_mode=placement_mode, seed=seed,
        routing_strategy=routing_strategy, forbid_diff_vias=forbid_diff_vias,
        no_kicad_lib=no_kicad_lib, preserve_sch=eff_preserve_sch,
        routing_options={"power_widening": power_widening, "java": java_exe, "jar": jar_path,
                         "skip_kicad_cli": skip_kicad_cli, "sch_multipage": sch_multipage,
                         "symbols_dirs": [str(d.resolve()) for d in symbols_dirs or ()],
                         "footprints_dirs": [str(d.resolve()) for d in footprints_dirs or ()]},
    )
    force_scaffold, resume_from = _resolve_automatic_resume(
        resume_from, use_cache, force_scaffold, eff_preserve_sch, sync_poses, reoptimize_placement,
        skip_placement, skip_kicad_cli, cache_dir, (pcb_path, sch_path, pro_path, dru_path), hashes,
    )
    active_resume, resume_meta = _prepare_resume_state(
        None if force_scaffold else resume_from, cache_dir=cache_dir, pcb_path=pcb_path,
        pro_path=pro_path, dru_path=dru_path, hashes=hashes, eff_contract=eff_contract,
    )
    sch_path, pro_path, dru_path, freerouting_skipped, symbol_fallbacks, refill_stage, kicad_cli = _execute_build_stages(
        spec_path=spec_path, out_dir=out_dir, sch_path=sch_path, pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path,
        reports_dir=reports_dir, cache_dir=cache_dir, eff_contract=eff_contract, fab_rules=fab_rules, fab_mode=fab_mode,
        hashes=hashes, active_resume=active_resume, force_scaffold=force_scaffold, preserve_sch=preserve_sch,
        sync_poses=sync_poses, skip_placement=skip_placement, reoptimize_placement=reoptimize_placement,
        placement_mode=placement_mode, seed=seed, use_cache=use_cache, routing_strategy=routing_strategy,
        java_exe=java_exe, jar_path=jar_path, forbid_diff_vias=forbid_diff_vias, skip_kicad_cli=skip_kicad_cli,
        footprints_dirs=footprints_dirs, symbols_dirs=symbols_dirs, no_kicad_lib=no_kicad_lib, stages=stages, timings=timings,
        sch_multipage=sch_multipage, power_widening=power_widening,
    )
    symbol_fallbacks, refill_stage = _restore_verification_metadata(
        active_resume, resume_meta, symbol_fallbacks, refill_stage, stages,
    )
    return _run_post_build_stages(
        contract=contract, eff_contract=eff_contract, fab_mode=fab_mode, spec_path=spec_path, out_dir=out_dir,
        sch_path=sch_path, pcb_path=pcb_path, pro_path=pro_path, dru_path=dru_path, reports_dir=reports_dir,
        final_report_path=final_report_path, export_dir=export_dir, export_anyway=export_anyway,
        require_routed=require_routed, si_strict=si_strict, forbid_diff_vias=forbid_diff_vias,
        skip_kicad_cli=skip_kicad_cli, skip_preview=skip_preview, eff_preview_mode=eff_preview_mode,
        kicad_cli=kicad_cli, freerouting_skipped=freerouting_skipped, symbol_fallbacks=symbol_fallbacks,
        refill_stage=refill_stage, stages=stages, timings=timings, deep_res=deep_res, resume_meta=resume_meta, t0=t0,
        export_review_bundle=export_review_bundle, check_lcsc_online=check_lcsc_online, lcsc_cache=lcsc_cache,
        strict_cpl=strict_cpl,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="One-command closed-loop KiCad design pipeline (Contract v2 -> Place -> Route -> 4 Iron Laws -> Fab Pack).",
    )
    parser.add_argument("--spec", "--contract", dest="spec", default=None, help="Path to design.json / Hardware Contract")
    parser.add_argument("--audit-only", type=Path, metavar="PCB", default=None, help="Audit an existing PCB without modifying it")
    parser.add_argument("--route-only", type=Path, metavar="PCB", default=None, help="Route an existing placed .kicad_pcb (optional --contract)")
    parser.add_argument("--repair-only", type=Path, metavar="PCB", default=None, help="Repair incomplete or SI/DRC-violating nets on a routed .kicad_pcb preserving clean copper")
    parser.add_argument("--pcb-only", action="store_true", help="In --repair-only mode, skip ERC and BOM checks during repair loops")
    parser.add_argument("--enable-vip", action="store_true", help="Enable 6L+ BGA via-in-pad fanout in --route-only mode")
    parser.add_argument("--validate-only", action="store_true", help="Validate the design without creating or routing a board")
    parser.add_argument("--out-dir", "--out", dest="out_dir", help="Output KiCad project & reports directory")
    parser.add_argument("--bom", type=Path, help="Optional assembly BOM for --audit-only")
    parser.add_argument("--cpl", type=Path, help="Optional placement CSV for --audit-only")
    parser.add_argument("--rail-currents", type=Path, help="Optional JSON mapping of rail names to amperes for --audit-only")
    parser.add_argument("--mode", choices=VALID_MODES, default=None, help="Override fabrication mode")
    parser.add_argument("--force-scaffold", action="store_true", help="Force fresh scaffold even if .kicad_pcb already exists")
    parser.add_argument("--preserve-sch", action="store_true", help="Treat existing .kicad_sch as read-only (SHA-256 verified)")
    parser.add_argument("--sync-poses", action="store_true", help="In ECO mode, overwrite PCB poses from design.json")
    parser.add_argument("--skip-deep-validate", action="store_true", help="Skip Pin-to-Pad & subcircuit pre-flight checks")
    parser.add_argument("--strict-validate", action="store_true", help="Fail pre-flight on unwaived deep validation warnings")
    parser.add_argument("--skip-placement", action="store_true", help="Skip optimize_placement.py")
    parser.add_argument("--reoptimize-placement", action="store_true", help="Re-run optimize_placement.py even in ECO mode")
    parser.add_argument("--placement-mode", choices=["balanced", "zero-jumper", "compact"], default=None)
    parser.add_argument("--seed", type=int, default=None, help="Deterministic placement PRNG seed")
    parser.add_argument("--no-cache", action="store_true", help="Bypass Placement SHA-256 cache")
    parser.add_argument(
        "--resume-from",
        choices=VALID_RESUME_STAGES,
        default=None,
        help="Resume pipeline from cached stage snapshot (falls back safely if upstream hashes changed)",
    )
    parser.add_argument(
        "--routing-strategy",
        choices=["auto", "astar", "corridor", "freerouting", "hybrid", "skip"],
        default=None,
        help="Override Stage 3 routing strategy",
    )
    parser.add_argument("--java", default=None, help="Explicit path to Java 17+ executable for FreeRouting")
    parser.add_argument("--jar", default=None, help="Explicit path to freerouting.jar")
    parser.add_argument("--no-require-routed", action="store_true", help="Do not fail Iron Law #2 on unconnected items")
    parser.add_argument("--si-strict", action="store_true", help="Fail Iron Law #4 on any unwaived SI/EMC warning")
    parser.add_argument("--forbid-diff-vias", action="store_true", help="Enable SI-006 diff-pair via check")
    parser.add_argument("--skip-kicad-cli", action="store_true", help="Run offline AST/SI checks only without calling kicad-cli")
    parser.add_argument(
        "--preview-mode",
        choices=VALID_PREVIEW_MODES,
        default=None,
        help="Preview render mode: on-pass (default), always, or never",
    )
    parser.add_argument("--skip-preview", action="store_true", help="Equivalent to --preview-mode never")
    parser.add_argument("--export-dir", default=None, help="Optional directory for lightweight JLCPCB or DIY fab pack")
    parser.add_argument("--export-anyway", action="store_true", help="Export fab pack even if Iron Laws did not all pass")
    parser.add_argument("--check-lcsc-online", action="store_true", help="Enable optional stdlib LCSC stock/status check (BOM-002)")
    parser.add_argument("--lcsc-cache", default=None, help="Optional JSON cache path for --check-lcsc-online (24h TTL)")
    parser.add_argument("--strict-cpl", action="store_true", help="Promote CPL-001 manual review advisories to warnings")
    parser.add_argument("--no-power-widening", action="store_true", help="Disable layer-aware power track widening and parallel power via stitching")
    parser.add_argument("--report", default=None, help="Optional path for pipeline_report.json (default <out-dir>/reports/pipeline_report.json)")
    parser.add_argument("--footprints-dir", action="append", dest="footprints_dirs", help="Optional KiCad footprint library directory")
    parser.add_argument("--symbols-dir", action="append", dest="symbols_dirs", help="Optional KiCad symbol library directory")
    parser.add_argument("--no-kicad-lib", action="store_true", help="Use parametric fallback symbols/footprints")
    parser.add_argument("--sch-multipage", action="store_true", default=None, help="Generate multi-page hierarchical schematics")
    parser.add_argument("--export-review-bundle", action="store_true", help="Write structured reports/review_bundle.json")
    parser.add_argument("--json", action="store_true", help="Print full pipeline_report.json to stdout")
    return parser


def _validation_cli(args: argparse.Namespace) -> int:
    spec = Path(args.spec).resolve()
    raw = json.loads(spec.read_text(encoding="utf-8-sig"))
    contract = validate_and_normalize_contract(raw, default_project=spec.stem, base_dir=spec.parent)
    mode = _infer_fab_mode(contract, args.mode)
    contract = _effective_contract_for_fab(contract, mode)
    checked = run_deep_validation(
        contract, footprints_dirs=[Path(p) for p in args.footprints_dirs] if args.footprints_dirs else None,
        symbols_dirs=[Path(p) for p in args.symbols_dirs] if args.symbols_dirs else None, no_kicad_lib=args.no_kicad_lib,
    )
    bom = audit_bom(contract, None) if mode != "diy-water-wash" else None
    failures = checked["error_count"] + ((bom or {}).get("summary") or {}).get("error_count", 0)
    warnings = checked["warning_count"] + ((bom or {}).get("summary") or {}).get("warning_count", 0)
    rc = int(bool(failures or (warnings and args.strict_validate)))
    fixes = [
        {"code": f["rule_id"], "target": f.get("target") or f.get("ref"), "severity": f["severity"],
         "message": f["message"], "suggested_action": f.get("suggested_action")}
        for f in [*checked["errors"], *checked["warnings"]]
    ]
    fixes.extend(
        {"code": f["rule_id"], "target": ", ".join(f.get("refs", [])), "severity": f["severity"],
         "message": f["message"], "suggested_action": "Check components[].lcsc in design.json"}
        for f in (bom or {}).get("findings", [])
    )
    result = {"status": "failed" if rc else "passed", "deep_validation": checked, "bom_audit": bom,
              "repair_suggestions": fixes}
    if args.out_dir:
        write_actionable_fixes(result, Path(args.out_dir) / "reports")
    print(json.dumps(result, indent=2) if args.json else format_actionable_fixes(result).rstrip())
    return rc


def _audit_cli(args: argparse.Namespace) -> int:
    if __package__ == "scripts":
        from ._pipeline.audit_only import run_audit_only
    else:
        from _pipeline.audit_only import run_audit_only
    try:
        report = run_audit_only(
            args.audit_only, bom_csv=args.bom, cpl_csv=args.cpl, rail_currents_json=args.rail_currents,
            out_dir=args.out_dir, check_lcsc_online=args.check_lcsc_online, lcsc_cache=args.lcsc_cache,
            strict_cpl=args.strict_cpl, skip_kicad_cli=args.skip_kicad_cli, si_strict=args.si_strict,
            forbid_diff_vias=args.forbid_diff_vias,
        )
    except (OSError, ValueError) as exc:
        print(f"[FAIL] Audit error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2) if args.json else format_actionable_fixes(report).rstrip())
    return report["exit_code"]


def _route_only_cli(args: argparse.Namespace) -> int:
    if __package__ == "scripts":
        from ._pipeline.route_only import run_route_only
    else:
        from _pipeline.route_only import run_route_only
    try:
        report = run_route_only(
            args.route_only,
            contract_path=args.spec,
            out_dir=args.out_dir,
            enable_vip=bool(args.enable_vip),
            skip_preview=bool(args.skip_preview),
            skip_kicad_cli=bool(args.skip_kicad_cli),
            si_strict=bool(args.si_strict),
            forbid_diff_vias=bool(args.forbid_diff_vias),
            power_widening=not bool(args.no_power_widening),
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Route-only error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        laws = report["iron_laws"]
        tag = "[PASS]" if report["exit_code"] == 0 else "[FAIL]"
        print(
            f"{tag} Route-only status={laws['status']} | out={report['out_dir']} | "
            f"Unconn(DRC={laws['routed_100_percent']['drc_unconnected_count']}, "
            f"AST={laws['routed_100_percent']['ast_incomplete_nets']}) | "
            f"DRC_err={laws['drc_zero_errors']['error_count']} | "
            f"{report['elapsed_sec']}s"
        )
        fixes_file = Path(report["files"]["actionable_fixes"])
        if fixes_file.is_file():
            print(fixes_file.read_text(encoding="utf8").rstrip())
    return int(report["exit_code"])


def _maybe_auto_repair_residual(
    *,
    pcb_path: Path, pro_path: Path, dru_path: Path, reports_dir: Path,
    eff_contract: dict[str, Any], fab_mode: str, routing_stage: dict[str, Any],
    kicad_cli: str | None, skip_kicad_cli: bool, forbid_diff_vias: bool, power_widening: bool,
) -> None:
    """Auto-trigger 1 targeted repair pass when 1..5 residual unconnected nets remain after Stage 3.5."""
    if fab_mode == "diy-water-wash" or str(routing_stage.get("strategy") or "") in ("skip", "corridor"):
        return
    plane_nets = set((routing_stage.get("astar") or {}).get("plane_nets_via_only") or ())
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    conn = check_pcb_connectivity(pcb_root)
    residual = [
        str(it.get("net") or "")
        for it in (conn.get("incomplete_nets") or ())
        if it.get("net") and str(it["net"]) not in plane_nets
    ]
    if not (1 <= len(residual) <= 5):
        return
    if __package__ == "scripts":
        from ._pipeline.repair_only import run_targeted_repair_pass
    else:
        from _pipeline.repair_only import run_targeted_repair_pass
    routing_stage["auto_repair"] = run_targeted_repair_pass(
        pcb_path, pro_path, dru_path, eff_contract,
        kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli,
        forbid_diff_vias=forbid_diff_vias, power_widening=power_widening,
        max_rounds=3, nudge_first_round=(1 <= len(residual) <= 3),
        reports_dir=reports_dir, plane_nets=plane_nets,
    )


def _repair_only_cli(args: argparse.Namespace) -> int:
    if __package__ == "scripts":
        from ._pipeline.repair_only import run_repair_only
    else:
        from _pipeline.repair_only import run_repair_only
    try:
        report = run_repair_only(
            args.repair_only,
            contract_path=args.spec,
            out_dir=args.out_dir,
            max_rounds=2,
            pcb_only=bool(args.pcb_only) if args.pcb_only else True,
            skip_kicad_cli=bool(args.skip_kicad_cli),
            si_strict=bool(args.si_strict),
            forbid_diff_vias=bool(args.forbid_diff_vias),
            power_widening=not bool(args.no_power_widening),
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Repair-only error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        laws = report["iron_laws"]
        tag = "[PASS]" if report["exit_code"] == 0 else "[FAIL]"
        print(
            f"{tag} Repair-only status={report['repair']['status']} | out={report['out_dir']} | "
            f"Unconn(DRC={laws['routed_100_percent']['drc_unconnected_count']}, "
            f"AST={laws['routed_100_percent']['ast_incomplete_nets']}) | "
            f"DRC_err={laws['drc_zero_errors']['error_count']} | {report['elapsed_sec']}s"
        )
    return int(report["exit_code"])


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    modes_set = sum(bool(x) for x in (args.audit_only, args.route_only, args.repair_only))
    if modes_set > 1:
        parser.error("Choose at most one of --audit-only, --route-only, or --repair-only")
    if args.audit_only and args.spec:
        parser.error("--audit-only cannot be combined with --spec/--contract")
    if not (args.audit_only or args.route_only or args.repair_only or args.spec):
        parser.error("One of --spec/--contract, --audit-only, --route-only, or --repair-only is required")

    if args.repair_only:
        if args.validate_only:
            parser.error("--validate-only requires --spec")
        if args.bom or args.cpl or args.rail_currents:
            parser.error("--bom, --cpl and --rail-currents require --audit-only")
        return _repair_only_cli(args)

    if args.route_only:
        if args.validate_only:
            parser.error("--validate-only requires --spec")
        if args.bom or args.cpl or args.rail_currents:
            parser.error("--bom, --cpl and --rail-currents require --audit-only")
        return _route_only_cli(args)

    if args.audit_only:
        if args.validate_only:
            parser.error("--validate-only requires --spec")
        return _audit_cli(args)
    if args.bom or args.cpl or args.rail_currents:
        parser.error("--bom, --cpl and --rail-currents require --audit-only")
    if args.validate_only:
        try:
            return _validation_cli(args)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] Validation error: {exc}", file=sys.stderr)
            return 1
    if not args.out_dir:
        parser.error("--spec requires --out-dir")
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
            preserve_sch=bool(args.preserve_sch),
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
            skip_preview=bool(args.skip_preview),
            preview_mode=args.preview_mode,
            resume_from=args.resume_from,
            use_cache=not bool(args.no_cache),
            export_dir=Path(args.export_dir) if args.export_dir else None,
            export_anyway=bool(args.export_anyway),
            report_path=Path(args.report) if args.report else None,
            footprints_dirs=[Path(p) for p in args.footprints_dirs] if args.footprints_dirs else None,
            symbols_dirs=[Path(p) for p in args.symbols_dirs] if args.symbols_dirs else None,
            no_kicad_lib=bool(args.no_kicad_lib),
            sch_multipage=True if args.sch_multipage else None,
            export_review_bundle=bool(args.export_review_bundle),
            check_lcsc_online=bool(args.check_lcsc_online),
            lcsc_cache=Path(args.lcsc_cache) if args.lcsc_cache else None,
            strict_cpl=bool(args.strict_cpl),
            power_widening=not bool(args.no_power_widening),
        )
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"[FAIL] Pipeline error: {exc}", file=sys.stderr)
        return 1

    fixes = write_actionable_fixes(report, Path(args.out_dir).resolve() / "reports")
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
        print(fixes.read_text(encoding="utf8").rstrip())
    return rc


if __name__ == "__main__":
    sys.exit(main())
