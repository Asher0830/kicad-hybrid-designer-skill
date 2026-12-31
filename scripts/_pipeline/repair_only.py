"""Targeted incremental repair engine (--repair-only) preserving clean copper (stdlib only)."""

from __future__ import annotations

import copy
import json
import math
import shutil
import time
from pathlib import Path
from typing import Any

from .actionable_fixes import write_actionable_fixes
from .audit_only import infer_board_context
from .connectivity import check_pcb_connectivity
from .diagnostics import build_repair_suggestions, evaluate_iron_laws

if __package__ == "scripts._pipeline":
    from .._eco import write_utf8_no_bom
    from .._kicad_env import find_kicad_cli
    from .._routing.astar import route_pcb_astar
    from .._routing.common import RoutingRules, extract_routing_context, is_item_locked, point_to_segment_dist
    from .._routing.polish import polish_pcb_ast
    from .._scaffold.contract import validate_and_normalize_contract
    from .._sexp import dump_sexp, find_sub, is_gnd_name, parse_sexp
else:
    from _eco import write_utf8_no_bom
    from _kicad_env import find_kicad_cli
    from _routing.astar import route_pcb_astar
    from _routing.common import RoutingRules, extract_routing_context, is_item_locked, point_to_segment_dist
    from _routing.polish import polish_pcb_ast
    from _scaffold.contract import validate_and_normalize_contract
    from _sexp import dump_sexp, find_sub, is_gnd_name, parse_sexp


def _build_id_to_net(pcb_root: list) -> dict[int, str]:
    id_to_net: dict[int, str] = {}
    for item in pcb_root:
        if isinstance(item, list) and len(item) >= 3 and item[0] == "net":
            try:
                id_to_net[int(item[1])] = str(item[2])
            except (TypeError, ValueError):
                pass
    return id_to_net


def _node_net_name(node: list, id_to_net: dict[int, str]) -> str:
    nsub = find_sub(node, "net")
    if not nsub or len(nsub) < 2:
        return ""
    try:
        return id_to_net.get(int(nsub[1]), str(nsub[1]))
    except (TypeError, ValueError):
        return str(nsub[1])


def _node_uuid(node: list) -> str:
    usub = find_sub(node, "uuid")
    return str(usub[1]) if usub and len(usub) >= 2 else ""


def _set_node_locked(node: list, locked: bool) -> None:
    if locked:
        if not is_item_locked(node):
            node.append(["locked", "yes"])
        return
    node[:] = [
        el for el in node
        if not (
            (isinstance(el, list) and el and el[0] == "locked")
            or (not isinstance(el, list) and str(el).lower() == "locked")
        )
    ]


def collect_repair_target_nets(
    pcb_root: list,
    *,
    drc_report: dict[str, Any] | None = None,
    si_report: dict[str, Any] | None = None,
    plane_nets: set[str] | None = None,
) -> tuple[set[str], dict[str, list[str]]]:
    """Identify incomplete and SI/DRC-violating nets while leaving clean nets untouched."""
    skip_planes = plane_nets or set()
    by_reason: dict[str, set[str]] = {
        "unconnected": set(),
        "si_001": set(),
        "si_002": set(),
        "si_007": set(),
        "drc": set(),
    }
    conn = check_pcb_connectivity(pcb_root)
    for item in conn.get("incomplete_nets") or ():
        net = str(item.get("net") or "").strip()
        if net and net not in skip_planes:
            by_reason["unconnected"].add(net)

    known_nets = {n for n in _build_id_to_net(pcb_root).values() if n}
    for u_item in (drc_report or {}).get("unconnected_items") or ():
        for sub in u_item.get("items") or ():
            desc = str(sub.get("description") or "")
            if "[" in desc and "]" in desc:
                cand = desc.split("[", 1)[1].split("]", 1)[0].strip()
                if cand in known_nets and cand not in skip_planes:
                    by_reason["unconnected"].add(cand)

    for viol in (drc_report or {}).get("violations") or ():
        vtype = str(viol.get("type") or "").lower()
        if vtype in ("clearance", "track_width", "shorting_items"):
            for sub in viol.get("items") or ():
                desc = str(sub.get("description") or "")
                if "[" in desc and "]" in desc:
                    cand = desc.split("[", 1)[1].split("]", 1)[0].strip()
                    if cand in known_nets and cand not in skip_planes:
                        by_reason["drc"].add(cand)

    findings = (si_report or {}).get("findings") or {}
    for hit in findings.get("acute_or_90deg_bends") or ():
        net = str(hit.get("net") or "").strip()
        if net:
            by_reason["si_001"].add(net)
    for hit in findings.get("split_plane_crossings") or ():
        net = str(hit.get("net") or "").strip()
        if net:
            by_reason["si_007"].add(net)
    bad_pairs = {str(w.get("pair") or "") for w in (findings.get("diff_pair_skew_warnings") or ())}
    if bad_pairs:
        for dm in (si_report or {}).get("diff_pair_skews") or ():
            if str(dm.get("pair") or "") in bad_pairs:
                for n in (*(dm.get("p_nets") or ()), *(dm.get("n_nets") or ())):
                    if n:
                        by_reason["si_002"].add(str(n))

    targets: set[str] = set()
    for vals in by_reason.values():
        targets.update(vals)
    return targets, {k: sorted(v) for k, v in by_reason.items()}


def strip_target_and_lock_clean_copper(
    pcb_root: list,
    target_nets: set[str],
) -> tuple[list, set[str], dict[str, int]]:
    """Strip unlocked copper on `target_nets` and temporarily lock all clean routed nets."""
    id_to_net = _build_id_to_net(pcb_root)
    kept: list[Any] = []
    temp_locked_uuids: set[str] = set()
    stats = {
        "preserved_segments": 0,
        "preserved_vias": 0,
        "stripped_segments": 0,
        "stripped_vias": 0,
    }
    for node in pcb_root:
        if isinstance(node, list) and node and node[0] in ("segment", "via"):
            kind = node[0]
            net = _node_net_name(node, id_to_net)
            locked = is_item_locked(node)
            if net in target_nets and not locked:
                stats[f"stripped_{kind}s"] += 1
                continue
            if net and net not in target_nets and not locked:
                _set_node_locked(node, True)
                uid = _node_uuid(node)
                if uid:
                    temp_locked_uuids.add(uid)
            stats[f"preserved_{kind}s"] += 1
        kept.append(node)
    return kept, temp_locked_uuids, stats


def restore_temporary_locks(pcb_root: list, temp_locked_uuids: set[str]) -> None:
    """Restore original unlocked flag for copper temporarily locked during repair."""
    if not temp_locked_uuids:
        return
    for node in pcb_root:
        if isinstance(node, list) and node and node[0] in ("segment", "via"):
            if _node_uuid(node) in temp_locked_uuids:
                _set_node_locked(node, False)


def _quick_pcb_check(
    pcb_path: Path,
    pro_path: Path,
    reports_dir: Path,
    eff_contract: dict[str, Any],
    *,
    kicad_cli: str | None,
    skip_kicad_cli: bool,
    forbid_diff_vias: bool,
    drc_refill_flag: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    if __package__ == "scripts._pipeline":
        from ..run_pipeline import _stage_verify_parallel
    else:
        from run_pipeline import _stage_verify_parallel

    v_res = _stage_verify_parallel(
        pcb_path=pcb_path,
        sch_path=pcb_path.parent / "__repair_pcb_only_no_sch__.kicad_sch",
        pro_path=pro_path,
        reports_dir=reports_dir,
        eff_contract=eff_contract,
        fab_mode=str((eff_contract.get("fab") or {}).get("mode") or "repair_only"),
        si_strict=False,
        forbid_diff_vias=forbid_diff_vias,
        skip_kicad_cli=skip_kicad_cli,
        kicad_cli=kicad_cli,
        drc_refill_flag=drc_refill_flag,
    )
    return v_res["connectivity"], v_res["drc_report"], v_res["si_report"]


def _find_blocking_neighbor_nets(
    pcb_root: list,
    residual_nets: set[str],
    rules: RoutingRules,
    *,
    radius_mm: float = 2.5,
    max_neighbors: int = 4,
) -> set[str]:
    """Find up to `max_neighbors` nearest non-critical DEFAULT/LOGIC nets blocking `residual_nets` pads."""
    protected_classes = frozenset(
        {"POWER", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "TMDS_DIFF", "LVDS", "HS_CLK", "RF_50", "SPI"}
    )
    ctx = extract_routing_context(pcb_root)
    pad_pts: list[tuple[float, float]] = [
        (float(p["x_mm"]), float(p["y_mm"]))
        for p in ctx["pads"]
        if str(p.get("net") or "") in residual_nets
    ]
    if not pad_pts:
        return set()
    best_dist: dict[str, float] = {}
    for seg in ctx["segments"]:
        net = str(seg.get("net") or "").strip()
        if not net or net in residual_nets or is_gnd_name(net):
            continue
        if {c.upper() for c in rules.net_classes(net)} & protected_classes:
            continue
        s0, s1 = seg["start"], seg["end"]
        for pt in pad_pts:
            d = point_to_segment_dist(pt, s0, s1)
            if d <= radius_mm:
                prev = best_dist.get(net)
                if prev is None or d < prev:
                    best_dist[net] = d
    for via in ctx["vias"]:
        net = str(via.get("net") or "").strip()
        if not net or net in residual_nets or is_gnd_name(net):
            continue
        if {c.upper() for c in rules.net_classes(net)} & protected_classes:
            continue
        vx, vy = float(via["at"][0]), float(via["at"][1])
        for px, py in pad_pts:
            d = math.hypot(vx - px, vy - py)
            if d <= radius_mm:
                prev = best_dist.get(net)
                if prev is None or d < prev:
                    best_dist[net] = d
    return {n for n, _ in sorted(best_dist.items(), key=lambda kv: (kv[1], kv[0]))[:max_neighbors]}


def _run_single_repair_round(
    r_idx: int,
    pcb_path: Path,
    pro_path: Path,
    rep_dir: Path,
    eff_contract: dict[str, Any],
    rules: RoutingRules,
    *,
    kicad_cli: str | None,
    skip_kicad_cli: bool,
    forbid_diff_vias: bool,
    power_widening: bool,
    cur_drc: dict[str, Any] | None,
    cur_si: dict[str, Any] | None,
    plane_nets: set[str] | None,
    nudge_nets: set[str],
    all_temp_locks: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None, set[str], bool]:
    """Execute one targeted repair round; returns `(round_meta, drc, si, rem_nets, clean_done)`."""
    if __package__ == "scripts._pipeline":
        from ..run_pipeline import _stage_refill_zones
    else:
        from run_pipeline import _stage_refill_zones

    routing_cfg = eff_contract.get("routing") if isinstance(eff_contract.get("routing"), dict) else {}
    astar_cfg = routing_cfg.get("astar") if isinstance(routing_cfg.get("astar"), dict) else {}
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    targets, by_reason = collect_repair_target_nets(
        pcb_root, drc_report=cur_drc, si_report=cur_si, plane_nets=plane_nets
    )
    if nudge_nets:
        targets = targets | nudge_nets
        restore_temporary_locks(pcb_root, all_temp_locks)
        all_temp_locks.clear()
    if not targets:
        return None, cur_drc, cur_si, set(), True
    kept_root, temp_locks, strip_stats = strip_target_and_lock_clean_copper(pcb_root, targets)
    all_temp_locks.update(temp_locks)
    eff_exp = max(int(astar_cfg.get("max_expansions") or 0), 60000)
    astar_res = route_pcb_astar(
        kept_root, rules, contract=eff_contract, grid_mm=astar_cfg.get("grid_mm"), lock_mode="none",
        forbid_diff_vias=forbid_diff_vias, skip_plane_trunks=bool(astar_cfg.get("skip_plane_trunks", True)),
        max_expansions=eff_exp, target_nets=targets, power_widening=power_widening,
        allow_in2_short_routing=bool(astar_cfg.get("allow_in2_short_routing", False)),
    )
    if bool(routing_cfg.get("polish_45deg", True)):
        polish_pcb_ast(
            kept_root, chamfer_mm=float(routing_cfg.get("chamfer_mm", 0.5)),
            respect_locked=True, split_junctions=True, rules=rules,
        )
    write_utf8_no_bom(pcb_path, dump_sexp(kept_root) + "\n")
    refill_res = _stage_refill_zones(pcb_path=pcb_path, kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, force=True)
    conn_after, next_drc, next_si = _quick_pcb_check(
        pcb_path, pro_path, rep_dir, eff_contract,
        kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, forbid_diff_vias=forbid_diff_vias,
        drc_refill_flag=refill_res.get("drc_refill_flag"),
    )
    rem_nets = {
        str(it.get("net") or "") for it in (conn_after.get("incomplete_nets") or ())
        if it.get("net") and str(it["net"]) not in (plane_nets or set())
    }
    si_errs = int(((next_si or {}).get("summary") or {}).get("error_count") or 0)
    meta = {
        "round": r_idx, "target_nets": sorted(targets), "by_reason": by_reason, **strip_stats,
        "segments_added": int(astar_res.get("segments_added") or 0),
        "vias_added": int(astar_res.get("vias_added") or 0),
        "remaining_incomplete_nets": len(rem_nets), "si_errors_after": si_errs,
    }
    converged = len(rem_nets) == 0 and si_errs == 0 and int(next_drc.get("error_count") or 0) == 0
    return meta, next_drc, next_si, rem_nets, converged


def _repair_state_score(
    pcb_path: Path,
    drc_report: dict[str, Any] | None,
    si_report: dict[str, Any] | None,
    plane_nets: set[str] | None,
) -> tuple[tuple[int, int, int], set[str]]:
    conn = check_pcb_connectivity(parse_sexp(pcb_path.read_text(encoding="utf-8-sig")))
    rem = {
        str(it.get("net") or "")
        for it in (conn.get("incomplete_nets") or ())
        if it.get("net") and str(it["net"]) not in (plane_nets or set())
    }
    drc_err = int((drc_report or {}).get("error_count") or 0)
    si_err = int(((si_report or {}).get("summary") or {}).get("error_count") or 0)
    return (len(rem), drc_err, si_err), rem


def run_targeted_repair_pass(
    pcb_path: Path,
    pro_path: Path,
    dru_path: Path,
    eff_contract: dict[str, Any],
    *,
    kicad_cli: str | None = None,
    skip_kicad_cli: bool = False,
    forbid_diff_vias: bool = False,
    power_widening: bool = True,
    max_rounds: int = 2,
    nudge_first_round: bool = False,
    reports_dir: Path | None = None,
    drc_report: dict[str, Any] | None = None,
    si_report: dict[str, Any] | None = None,
    plane_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Run up to `max_rounds` targeted rip-up & reroute loops on incomplete/violating nets only."""
    t_rep = time.monotonic()
    rep_dir = reports_dir or (pcb_path.parent / "reports")
    rep_dir.mkdir(parents=True, exist_ok=True)
    rules = RoutingRules.from_sources(
        pcb_path, dru_path=dru_path if dru_path.is_file() else None,
        pro_path=pro_path if pro_path.is_file() else None, contract=eff_contract,
    )
    cur_drc, cur_si = drc_report, si_report
    cur_score, init_rem = _repair_state_score(pcb_path, cur_drc, cur_si, plane_nets)
    rounds: list[dict[str, Any]] = []
    all_temp_locks: set[str] = set()
    nudge_nets: set[str] = set()
    if nudge_first_round and 1 <= len(init_rem) <= 3:
        init_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
        nudge_nets = _find_blocking_neighbor_nets(init_root, init_rem, rules, radius_mm=2.5, max_neighbors=4)
    status = "clean"
    try:
        eff_max = max(1, int(max_rounds))
        for r_idx in range(1, eff_max + 1):
            pre_bytes = pcb_path.read_bytes()
            pre_drc, pre_si, pre_score = cur_drc, cur_si, cur_score
            pre_locks = set(all_temp_locks)
            meta, next_drc, next_si, rem_nets, done = _run_single_repair_round(
                r_idx, pcb_path, pro_path, rep_dir, eff_contract, rules,
                kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, forbid_diff_vias=forbid_diff_vias,
                power_widening=power_widening, cur_drc=cur_drc, cur_si=cur_si,
                plane_nets=plane_nets, nudge_nets=nudge_nets, all_temp_locks=all_temp_locks,
            )
            nudge_nets = set()
            if meta is None:
                status = "clean" if r_idx == 1 else "converged"
                break
            next_score = (
                len(rem_nets),
                int((next_drc or {}).get("error_count") or 0),
                int(((next_si or {}).get("summary") or {}).get("error_count") or 0),
            )
            if next_score > pre_score:
                pcb_path.write_bytes(pre_bytes)
                all_temp_locks.clear()
                all_temp_locks.update(pre_locks)
                cur_drc, cur_si, cur_score = pre_drc, pre_si, pre_score
                meta["rolled_back"] = True
                _, rem_nets = _repair_state_score(pcb_path, cur_drc, cur_si, plane_nets)
                done = False
            else:
                cur_drc, cur_si, cur_score = next_drc, next_si, next_score
            rounds.append(meta)
            if done:
                status = "converged"
                break
            if 1 <= len(rem_nets) <= 3 and r_idx < eff_max:
                nudge_rad = min(3.5, 2.5 + 0.5 * r_idx)
                nudge_cap = min(8, 4 + 2 * r_idx)
                cur_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
                nudge_nets = _find_blocking_neighbor_nets(
                    cur_root, rem_nets, rules, radius_mm=nudge_rad, max_neighbors=nudge_cap
                )
            status = "partial"
    finally:
        if all_temp_locks and pcb_path.is_file():
            final_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
            restore_temporary_locks(final_root, all_temp_locks)
            write_utf8_no_bom(pcb_path, dump_sexp(final_root) + "\n")

    return {"status": status, "rounds": rounds, "rounds_run": len(rounds), "elapsed_sec": round(time.monotonic() - t_rep, 3)}


def _copy_project_files(pcb_src: Path, work_dir: Path) -> tuple[Path, Path, Path]:
    work_dir.mkdir(parents=True, exist_ok=True)
    dst_pcb = work_dir / pcb_src.name
    if dst_pcb.resolve() != pcb_src.resolve():
        shutil.copy2(pcb_src, dst_pcb)
    for ext in (".kicad_pro", ".kicad_dru"):
        src_s = pcb_src.with_suffix(ext)
        dst_s = dst_pcb.with_suffix(ext)
        if src_s.is_file() and dst_s.resolve() != src_s.resolve():
            shutil.copy2(src_s, dst_s)
    return dst_pcb, dst_pcb.with_suffix(".kicad_pro"), dst_pcb.with_suffix(".kicad_dru")


def run_repair_only(
    pcb_path: str | Path,
    *,
    contract_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    max_rounds: int = 2,
    pcb_only: bool = True,
    skip_kicad_cli: bool = False,
    si_strict: bool = False,
    forbid_diff_vias: bool = False,
    power_widening: bool = True,
) -> dict[str, Any]:
    """Repair an existing routed .kicad_pcb in-place (in out_dir) preserving clean copper."""
    if __package__ == "scripts._pipeline":
        from ..run_pipeline import _stage_verify_parallel
    else:
        from run_pipeline import _stage_verify_parallel

    t0 = time.monotonic()
    pcb_src = Path(pcb_path).resolve()
    if pcb_src.suffix.lower() != ".kicad_pcb" or not pcb_src.is_file():
        raise ValueError(f"Expected an existing .kicad_pcb: {pcb_src}")
    work_dir = Path(out_dir).resolve() if out_dir else (pcb_src.parent / f"{pcb_src.stem}_repaired")
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    dst_pcb, dst_pro, dst_dru = _copy_project_files(pcb_src, work_dir)

    if contract_path is not None:
        cpath = Path(contract_path).resolve()
        raw = json.loads(cpath.read_text(encoding="utf-8-sig"))
        eff_contract = copy.deepcopy(
            validate_and_normalize_contract(raw, default_project=pcb_src.stem, base_dir=cpath.parent)
        )
    else:
        eff_contract = copy.deepcopy(infer_board_context(pcb_src))

    kicad_cli = None if skip_kicad_cli else find_kicad_cli()
    _, init_drc, init_si = _quick_pcb_check(
        dst_pcb, dst_pro, reports_dir, eff_contract,
        kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, forbid_diff_vias=forbid_diff_vias,
    )
    repair_res = run_targeted_repair_pass(
        dst_pcb, dst_pro, dst_dru, eff_contract,
        kicad_cli=kicad_cli, skip_kicad_cli=skip_kicad_cli, forbid_diff_vias=forbid_diff_vias,
        power_widening=power_widening, max_rounds=max_rounds, reports_dir=reports_dir,
        drc_report=init_drc, si_report=init_si,
    )

    sch_cand = pcb_src.with_suffix(".kicad_sch")
    use_sch = (not pcb_only) and sch_cand.is_file()
    v_res = _stage_verify_parallel(
        pcb_path=dst_pcb,
        sch_path=sch_cand if use_sch else (work_dir / "__repair_only_no_sch__.kicad_sch"),
        pro_path=dst_pro,
        reports_dir=reports_dir,
        eff_contract=eff_contract,
        fab_mode=str((eff_contract.get("fab") or {}).get("mode") or "repair_only"),
        si_strict=si_strict,
        forbid_diff_vias=forbid_diff_vias,
        skip_kicad_cli=skip_kicad_cli,
        kicad_cli=kicad_cli,
    )
    iron_laws = evaluate_iron_laws(
        erc_report=v_res["erc_report"], drc_report=v_res["drc_report"], connectivity=v_res["connectivity"],
        diy_errors=v_res["diy_errors"], si_report=v_res["si_report"], require_routed=True,
        si_strict=v_res["eff_si_strict"], kicad_cli_used=bool(v_res["kicad_cli"]),
        pcb_only=not use_sch, symbol_fallbacks=[],
    )
    repair_suggestions = build_repair_suggestions(
        deep_validation=None, erc_report=v_res["erc_report"], drc_report=v_res["drc_report"],
        connectivity=v_res["connectivity"], diy_errors=v_res["diy_errors"], si_report=v_res["si_report"],
        fab_mode=str((eff_contract.get("fab") or {}).get("mode") or "repair_only"),
        board_origin_mm=(eff_contract.get("board") or {}).get("origin_mm") or [0.0, 0.0],
        contract=eff_contract,
    )
    exit_code = 0 if (iron_laws["all_passed"] or (skip_kicad_cli and iron_laws["status"] == "partial_no_kicad")) else 1
    report: dict[str, Any] = {
        "schema_version": "1.0",
        "mode": "repair_only",
        "pcb_only": bool(pcb_only),
        "project": pcb_src.stem,
        "input_pcb": str(pcb_src),
        "out_dir": str(work_dir),
        "files": {"pcb": str(dst_pcb), "pro": str(dst_pro) if dst_pro.is_file() else None, "dru": str(dst_dru) if dst_dru.is_file() else None},
        "repair": repair_res,
        "iron_laws": iron_laws,
        "diagnostics": {"drc": v_res["drc_report"], "connectivity": v_res["connectivity"], "si_emc": v_res["si_report"]},
        "repair_suggestions": repair_suggestions,
        "elapsed_sec": round(time.monotonic() - t0, 3),
        "exit_code": exit_code,
    }
    fixes_path = write_actionable_fixes(report, reports_dir)
    report["files"]["actionable_fixes"] = str(fixes_path)
    write_utf8_no_bom(reports_dir / "pipeline_report.json", json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    return report
