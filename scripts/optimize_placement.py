#!/usr/bin/env python3
"""Multi-algorithm PCB placement optimizer & comparator (stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

if __package__ == "scripts":
    from ._placement import (  # noqa: F401
        MODE_WEIGHTS,
        IncrementalEvaluator,
        IncrementalPlacementEvaluator,
        PlacementHyperParams,
        _DEFAULT_EMPTY_HALF_EXTENT_MM,
        _OUTLINE_CHAIN_TOL_MM,
        _PAD_FALLBACK_MARGIN_MM,
        _active_signal_nets,
        _arc_geometry,
        _chain_polylines,
        _comp_geom,
        _comp_keepout,
        _comp_outline,
        _count_cross_between,
        _count_cross_internal,
        _dist_point_to_segment,
        _edges_cross_pair,
        _eval_net,
        _eval_proximity_group,
        _extract_courtyard_primitives,
        _extract_poly_pts,
        _find_fp_node_fallback,
        _find_interior_anchor,
        _is_finite_float,
        _is_footprint_locked_native,
        _min_dist_to_outlines,
        _norm_rot_key,
        _pair_overlap,
        _parse_at_pose,
        _rotate_geom_aabb,
        _sample_arc_points,
        _segment_intersects_box_liang_barsky,
        _union_side_bboxes,
        adaptive_solver_budget,
        apply_placement_to_ast,
        bbox_edge_gap,
        bbox_inside_outlines,
        bbox_intersects_polygon,
        clamp_to_board,
        comp_bbox,
        comp_side_bboxes,
        evaluate_state,
        extract_placement_problem,
        legalize_placement,
        local_to_board_xy,
        pad_world_xy,
        point_in_outlines,
        run_force_directed,
        run_genetic_algorithm,
        run_simulated_annealing,
        segments_intersect,
        snap_to_grid,
        sweep_ic_rotations,
    )
    from ._sexp import (  # noqa: F401
        dump_sexp,
        find_all_sub,
        find_sub,
        is_gnd_name,
        parse_sexp,
        parse_xy,
        resolve_net_name,
    )
else:
    from _placement import (  # noqa: F401
        MODE_WEIGHTS,
        IncrementalEvaluator,
        IncrementalPlacementEvaluator,
        PlacementHyperParams,
        _DEFAULT_EMPTY_HALF_EXTENT_MM,
        _OUTLINE_CHAIN_TOL_MM,
        _PAD_FALLBACK_MARGIN_MM,
        _active_signal_nets,
        _arc_geometry,
        _chain_polylines,
        _comp_geom,
        _comp_keepout,
        _comp_outline,
        _count_cross_between,
        _count_cross_internal,
        _dist_point_to_segment,
        _edges_cross_pair,
        _eval_net,
        _eval_proximity_group,
        _extract_courtyard_primitives,
        _extract_poly_pts,
        _find_fp_node_fallback,
        _find_interior_anchor,
        _is_finite_float,
        _is_footprint_locked_native,
        _min_dist_to_outlines,
        _norm_rot_key,
        _pair_overlap,
        _parse_at_pose,
        _rotate_geom_aabb,
        _sample_arc_points,
        _segment_intersects_box_liang_barsky,
        _union_side_bboxes,
        adaptive_solver_budget,
        apply_placement_to_ast,
        bbox_edge_gap,
        bbox_inside_outlines,
        bbox_intersects_polygon,
        clamp_to_board,
        comp_bbox,
        comp_side_bboxes,
        evaluate_state,
        extract_placement_problem,
        legalize_placement,
        local_to_board_xy,
        pad_world_xy,
        point_in_outlines,
        run_force_directed,
        run_genetic_algorithm,
        run_simulated_annealing,
        segments_intersect,
        snap_to_grid,
        sweep_ic_rotations,
    )
    from _sexp import (  # noqa: F401
        dump_sexp,
        find_all_sub,
        find_sub,
        is_gnd_name,
        parse_sexp,
        parse_xy,
        resolve_net_name,
    )


def _fmt_angle(deg: float) -> int | float:
    r = round(float(deg) % 360.0, 2)
    if r >= 360.0:
        r = 0.0
    if abs(r - round(r)) < 1e-9:
        return int(round(r))
    return r


def _parse_cli_group(spec: str) -> dict:
    parts = [p.strip() for p in spec.split(":")]
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(
            f"Invalid --group '{spec}'; expected ANCHOR:M1,M2 or ANCHOR:M1,M2:MAX_DIST_MM"
        )
    anchor = parts[0]
    members = [m.strip() for m in parts[1].split(",") if m.strip()]
    if not members:
        raise ValueError(f"Invalid --group '{spec}'; members list is empty")
    max_dist = 5.0
    if len(parts) == 3 and parts[2]:
        ok_d, d_val = _is_finite_float(parts[2])
        if not ok_d or d_val <= 0.0:
            raise ValueError(f"Invalid --group max_dist_mm '{parts[2]}'; must be > 0")
        max_dist = d_val
    return {"anchor": anchor, "members": members, "max_dist_mm": max_dist, "weight": 1.0}


def _parse_contract_placement(contract_path: Path) -> tuple[str | None, int | None, float | None, list[dict]]:
    raw = json.loads(contract_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError("Contract root must be a JSON object")
    placement = raw.get("placement")
    if placement is None:
        return None, None, None, []
    if not isinstance(placement, dict):
        raise ValueError("Contract 'placement' must be an object")

    c_mode: str | None = None
    if placement.get("mode") is not None:
        m = str(placement["mode"]).strip().lower()
        if m not in MODE_WEIGHTS:
            raise ValueError(f"Invalid placement.mode '{m}' in contract")
        c_mode = m

    c_seed: int | None = None
    if placement.get("seed") is not None:
        s = placement["seed"]
        if isinstance(s, bool) or not isinstance(s, int):
            raise ValueError("Contract 'placement.seed' must be an integer")
        c_seed = s

    c_grid: float | None = None
    if placement.get("grid_mm") is not None:
        ok_g, g_val = _is_finite_float(placement["grid_mm"])
        if not ok_g or g_val <= 0.0:
            raise ValueError("Contract 'placement.grid_mm' must be > 0")
        c_grid = g_val

    groups: list[dict] = []
    raw_groups = placement.get("groups") or []
    if not isinstance(raw_groups, list):
        raise ValueError("Contract 'placement.groups' must be a list")
    for idx, grp in enumerate(raw_groups):
        if not isinstance(grp, dict):
            raise ValueError(f"Contract 'placement.groups[{idx}]' must be an object")
        anchor = str(grp.get("anchor", "")).strip()
        members = [str(m).strip() for m in (grp.get("members") or []) if str(m).strip()]
        if not anchor or not members:
            raise ValueError(f"Contract 'placement.groups[{idx}]' requires anchor and non-empty members")
        ok_d, d_val = _is_finite_float(grp.get("max_dist_mm", 5.0))
        if not ok_d or d_val <= 0.0:
            raise ValueError(f"Contract 'placement.groups[{idx}].max_dist_mm' must be > 0")
        ok_w, w_val = _is_finite_float(grp.get("weight", 1.0))
        if not ok_w or w_val <= 0.0:
            raise ValueError(f"Contract 'placement.groups[{idx}].weight' must be > 0")
        groups.append({"anchor": anchor, "members": members, "max_dist_mm": d_val, "weight": w_val})
    return c_mode, c_seed, c_grid, groups


def _is_state_on_grid(comps: list[dict], state: list[tuple[float, float, float]], grid_mm: float) -> bool:
    for c, (x, y, _) in zip(comps, state):
        if c["locked"]:
            continue
        if abs(x - snap_to_grid(x, grid_mm)) > 1e-6 or abs(y - snap_to_grid(y, grid_mm)) > 1e-6:
            return False
    return True


def _placement_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark multiple PCB placement algorithms for shortest path & min crossings."
    )
    parser.add_argument("--pcb", required=True, help="Path to .kicad_pcb")
    parser.add_argument("--contract", "--spec", dest="contract", help="Optional design.json / contract path for placement.groups & defaults")
    parser.add_argument("--mode", choices=sorted(MODE_WEIGHTS.keys()), default=None)
    parser.add_argument("--lock", default="", help="Comma-separated component references to lock (e.g. U1,J_PWR,H1)")
    parser.add_argument(
        "--group",
        action="append",
        default=[],
        help="Proximity group ANCHOR:M1,M2[:MAX_DIST_MM] (repeatable)",
    )
    parser.add_argument("--grid-mm", type=float, default=None, help="Optional placement snap grid in mm (must be > 0)")
    parser.add_argument("--no-legalize", action="store_true", help="Disable deterministic post-processing legalization")
    parser.add_argument("--seed", type=int, default=None, help="Deterministic PRNG seed (default 42)")
    parser.add_argument("--out-json", help="Optional path to save benchmark & winner placement deltas")
    parser.add_argument("--out-pcb", help="Optional path to write updated .kicad_pcb with winning placement")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run benchmark and report deltas only; never write --out-pcb",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Disable automatic .bak creation when --out-pcb overwrites --pcb in place",
    )
    return parser


def _run_placement_benchmark(problem, eff_mode, eff_seed, eff_grid_mm, no_legalize):
    weights = MODE_WEIGHTS[eff_mode]
    rng = random.Random(eff_seed)

    comps = problem["components"]
    base_state = [(c["x"], c["y"], c["rot"]) for c in comps]

    leg_base_state = base_state
    if not no_legalize:
        leg_base_state = legalize_placement(problem, base_state, weights, grid_mm=eff_grid_mm)
        leg_base_state = sweep_ic_rotations(problem, leg_base_state, weights, grid_mm=eff_grid_mm)

    fd_state = run_force_directed(problem, base_state, weights)
    fd_state = sweep_ic_rotations(problem, fd_state, weights, ignore_overlap_first=True)
    if not no_legalize:
        fd_state = legalize_placement(problem, fd_state, weights, grid_mm=eff_grid_mm)
        fd_state = sweep_ic_rotations(problem, fd_state, weights, grid_mm=eff_grid_mm)

    fd_score = evaluate_state(problem, fd_state, weights)["score"]
    leg_base_score = evaluate_state(problem, leg_base_state, weights)["score"]
    sa_seed_state = fd_state if fd_score < leg_base_score else leg_base_state
    sa_state = run_simulated_annealing(problem, sa_seed_state, weights, rng, grid_mm=eff_grid_mm)
    sa_state = sweep_ic_rotations(problem, sa_state, weights, grid_mm=eff_grid_mm)
    if not no_legalize:
        sa_state = legalize_placement(problem, sa_state, weights, grid_mm=eff_grid_mm)
        sa_state = sweep_ic_rotations(problem, sa_state, weights, grid_mm=eff_grid_mm)
        if evaluate_state(problem, sa_state, weights)["score"] > leg_base_score:
            sa_state = leg_base_state

    ga_seeds = [leg_base_state, fd_state, sa_state] if not no_legalize else [base_state, fd_state, sa_state]
    ga_state = run_genetic_algorithm(problem, ga_seeds, weights, rng)
    ga_state = sweep_ic_rotations(problem, ga_state, weights, grid_mm=eff_grid_mm)
    if not no_legalize:
        ga_state = legalize_placement(problem, ga_state, weights, grid_mm=eff_grid_mm)
        ga_state = sweep_ic_rotations(problem, ga_state, weights, grid_mm=eff_grid_mm)

    candidates = [
        ("Baseline (Original)", base_state),
        ("Force-Directed", fd_state),
        ("Simulated Annealing", sa_state),
        ("Genetic Algorithm", ga_state),
    ]

    results = []
    for name, st in candidates:
        metrics = evaluate_state(problem, st, weights)
        results.append({"algorithm": name, **metrics, "state": st})

    if eff_grid_mm is not None and not no_legalize and not _is_state_on_grid(comps, base_state, eff_grid_mm):
        on_grid_cands = [r for r in results[1:] if _is_state_on_grid(comps, r["state"], eff_grid_mm)]
        winner = min(on_grid_cands or results[1:], key=lambda r: r["score"])
    else:
        winner = min(results, key=lambda r: r["score"])
    base_metrics = results[0]

    deltas = []
    for c, b_st, w_st in zip(comps, base_state, winner["state"]):
        dx = round(w_st[0] - b_st[0], 2)
        dy = round(w_st[1] - b_st[1], 2)
        drot = _fmt_angle(w_st[2] - b_st[2])
        dist = math.hypot(dx, dy)
        if dist >= 0.5 or drot != 0 or (eff_grid_mm is not None and (abs(w_st[0] - b_st[0]) > 1e-4 or abs(w_st[1] - b_st[1]) > 1e-4)):
            deltas.append(
                {
                    "ref": c["ref"],
                    "from": [round(b_st[0], 2), round(b_st[1], 2), _fmt_angle(b_st[2])],
                    "to": [round(w_st[0], 2), round(w_st[1], 2), _fmt_angle(w_st[2])],
                    "move_mm": round(dist, 2),
                    "rot_delta_deg": drot,
                }
            )
    deltas.sort(key=lambda d: -d["move_mm"])

    return comps, results, winner, base_metrics, deltas


def _print_placement_benchmark(pcb_path, eff_mode, eff_seed, eff_grid_mm, problem, elapsed, comps, results, winner, base_metrics, deltas):
    locked_cnt = sum(1 for c in comps if c["locked"])
    grid_tag = f" | grid={eff_grid_mm}mm" if eff_grid_mm is not None else ""
    print(
        f"Placement Benchmark ({pcb_path.name} | mode={eff_mode} | seed={eff_seed}{grid_tag} | "
        f"comps={len(comps)}, locked={locked_cnt}, keepouts={len(problem.get('keepout_zones', []))}, "
        f"groups={len(problem.get('proximity_groups', []))} | {elapsed}s)"
    )
    print(
        f"{'Algorithm':<22} {'HPWL(mm)':>9} {'Cross':>7} {'Area(mm2)':>10} {'Overlaps':>8} "
        f"{'OutViol':>7} {'KeepViol':>8} {'GrpViol':>7} {'Score':>10}"
    )
    print("-" * 97)
    for r in results:
        mark = " *WIN*" if r["algorithm"] == winner["algorithm"] else ""
        print(
            f"{r['algorithm']:<22} {r['hpwl_mm']:>9.1f} {r['crossings']:>7d} "
            f"{r['bbox_area_mm2']:>10.1f} {r['overlaps']:>8d} {r['outline_violations']:>7d} "
            f"{r['keepout_violations']:>8d} {r['group_violations']:>7d} {r['score']:>10.1f}{mark}"
        )

    hpwl_diff = base_metrics["hpwl_mm"] - winner["hpwl_mm"]
    cross_diff = base_metrics["crossings"] - winner["crossings"]
    print(f"\nWinner: {winner['algorithm']} (HPWL delta: {hpwl_diff:+.1f} mm, Crossings delta: {cross_diff:+d})")
    if problem.get("unresolved_group_refs"):
        print(f"[INFO] Unresolved proximity group ref(s): {', '.join(problem['unresolved_group_refs'])}")
    if deltas:
        print("Top suggested component moves/rotations (apply via Python generator or KiCad GUI + reverse ECO):")
        for d in deltas[:10]:
            print(f"  - {d['ref']}: {d['from']} -> {d['to']} (shift {d['move_mm']} mm, dRot {d['rot_delta_deg']} deg)")

def main(argv: list[str] | None = None) -> int:
    args = _placement_parser().parse_args(argv)

    pcb_path = Path(args.pcb).resolve()
    if not pcb_path.exists():
        print(f"[FAIL] PCB not found: {pcb_path}")
        return 1

    contract_mode: str | None = None
    contract_seed: int | None = None
    contract_grid: float | None = None
    proximity_groups: list[dict] = []
    if args.contract:
        contract_path = Path(args.contract).resolve()
        if not contract_path.is_file():
            print(f"[FAIL] Contract file not found: {contract_path}")
            return 1
        try:
            contract_mode, contract_seed, contract_grid, c_groups = _parse_contract_placement(contract_path)
            proximity_groups.extend(c_groups)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"[FAIL] Failed to parse contract placement config: {exc}")
            return 1

    for raw_grp in args.group:
        try:
            proximity_groups.append(_parse_cli_group(raw_grp))
        except ValueError as exc:
            print(f"[FAIL] {exc}")
            return 1

    eff_mode = args.mode or contract_mode or "zero-jumper"
    eff_seed = args.seed if args.seed is not None else (contract_seed if contract_seed is not None else 42)
    eff_grid_mm = args.grid_mm if args.grid_mm is not None else contract_grid
    if eff_grid_mm is not None:
        ok_g, g_val = _is_finite_float(eff_grid_mm)
        if not ok_g or g_val <= 0.0:
            print(f"[FAIL] --grid-mm must be a finite number > 0, got {eff_grid_mm!r}")
            return 1
        eff_grid_mm = g_val

    t0 = time.monotonic()
    lock_refs = {r.strip() for r in args.lock.split(",") if r.strip()}
    try:
        problem = extract_placement_problem(pcb_path, lock_refs, proximity_groups=proximity_groups or None)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] Failed to parse PCB S-expression: {exc}")
        return 1

    comps, results, winner, base_metrics, deltas = _run_placement_benchmark(
        problem, eff_mode, eff_seed, eff_grid_mm, args.no_legalize,
    )
    elapsed = round(time.monotonic() - t0, 2)
    _print_placement_benchmark(pcb_path, eff_mode, eff_seed, eff_grid_mm, problem, elapsed, comps, results, winner, base_metrics, deltas)

    wrote_pcb: str | None = None
    backup_pcb: str | None = None
    if args.out_pcb and not args.dry_run:
        out_pcb_path = Path(args.out_pcb).resolve()
        out_pcb_path.parent.mkdir(parents=True, exist_ok=True)
        if out_pcb_path == pcb_path and not args.no_backup:
            bak_path = pcb_path.with_name(pcb_path.name + ".bak")
            shutil.copy2(pcb_path, bak_path)
            backup_pcb = str(bak_path)
            print(f"[INFO] Backed up original PCB before in-place overwrite -> {bak_path}")
        root = problem["root"]
        apply_placement_to_ast(root, problem, winner["state"])
        out_pcb_path.write_text(dump_sexp(root) + "\n", encoding="utf-8")
        wrote_pcb = str(out_pcb_path)
    elif args.out_pcb and args.dry_run:
        print(f"[DRY-RUN] Skipped writing PCB to {Path(args.out_pcb).resolve()}")

    if args.out_json:
        out_p = Path(args.out_json).resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pcb": str(pcb_path),
            "mode": eff_mode,
            "seed": eff_seed,
            "grid_mm": eff_grid_mm,
            "keepout_zones_count": len(problem.get("keepout_zones", [])),
            "proximity_groups_count": len(problem.get("proximity_groups", [])),
            "dry_run": bool(args.dry_run),
            "wrote_pcb": wrote_pcb,
            "backup_pcb": backup_pcb,
            "elapsed_sec": elapsed,
            "leaderboard": [{k: v for k, v in r.items() if k != "state"} for r in results],
            "winner": winner["algorithm"],
            "deltas": deltas,
        }
        out_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    sys.exit(main())
