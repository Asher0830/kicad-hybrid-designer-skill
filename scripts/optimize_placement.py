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
        _DEFAULT_EMPTY_HALF_EXTENT_MM,
        _OUTLINE_CHAIN_TOL_MM,
        _PAD_FALLBACK_MARGIN_MM,
        _active_signal_nets,
        _arc_geometry,
        _chain_polylines,
        _comp_geom,
        _comp_outline,
        _count_cross_between,
        _count_cross_internal,
        _dist_point_to_segment,
        _edges_cross_pair,
        _eval_net,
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
        apply_placement_to_ast,
        bbox_inside_outlines,
        clamp_to_board,
        comp_bbox,
        comp_side_bboxes,
        evaluate_state,
        extract_placement_problem,
        local_to_board_xy,
        pad_world_xy,
        point_in_outlines,
        run_force_directed,
        run_genetic_algorithm,
        run_simulated_annealing,
        segments_intersect,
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
        _DEFAULT_EMPTY_HALF_EXTENT_MM,
        _OUTLINE_CHAIN_TOL_MM,
        _PAD_FALLBACK_MARGIN_MM,
        _active_signal_nets,
        _arc_geometry,
        _chain_polylines,
        _comp_geom,
        _comp_outline,
        _count_cross_between,
        _count_cross_internal,
        _dist_point_to_segment,
        _edges_cross_pair,
        _eval_net,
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
        apply_placement_to_ast,
        bbox_inside_outlines,
        clamp_to_board,
        comp_bbox,
        comp_side_bboxes,
        evaluate_state,
        extract_placement_problem,
        local_to_board_xy,
        pad_world_xy,
        point_in_outlines,
        run_force_directed,
        run_genetic_algorithm,
        run_simulated_annealing,
        segments_intersect,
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


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Benchmark multiple PCB placement algorithms for shortest path & min crossings."
    )
    parser.add_argument("--pcb", required=True, help="Path to .kicad_pcb")
    parser.add_argument("--mode", choices=sorted(MODE_WEIGHTS.keys()), default="zero-jumper")
    parser.add_argument("--lock", default="", help="Comma-separated component references to lock (e.g. U1,J_PWR,H1)")
    parser.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed (default 42)")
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
    args = parser.parse_args()

    pcb_path = Path(args.pcb).resolve()
    if not pcb_path.exists():
        print(f"[FAIL] PCB not found: {pcb_path}")
        return 1

    t0 = time.monotonic()
    lock_refs = {r.strip() for r in args.lock.split(",") if r.strip()}
    try:
        problem = extract_placement_problem(pcb_path, lock_refs)
    except (OSError, ValueError) as exc:
        print(f"[FAIL] Failed to parse PCB S-expression: {exc}")
        return 1

    weights = MODE_WEIGHTS[args.mode]
    rng = random.Random(args.seed)

    comps = problem["components"]
    base_state = [(c["x"], c["y"], c["rot"]) for c in comps]

    fd_state = run_force_directed(problem, base_state, weights)
    sa_state = run_simulated_annealing(problem, base_state, weights, rng)
    ga_state = run_genetic_algorithm(problem, [base_state, fd_state, sa_state], weights, rng)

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

    winner = min(results, key=lambda r: r["score"])
    base_metrics = results[0]

    deltas = []
    for c, b_st, w_st in zip(comps, base_state, winner["state"]):
        dx = round(w_st[0] - b_st[0], 2)
        dy = round(w_st[1] - b_st[1], 2)
        drot = _fmt_angle(w_st[2] - b_st[2])
        dist = math.hypot(dx, dy)
        if dist >= 0.5 or drot != 0:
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

    elapsed = round(time.monotonic() - t0, 2)
    locked_cnt = sum(1 for c in comps if c["locked"])
    print(f"Placement Benchmark ({pcb_path.name} | mode={args.mode} | seed={args.seed} | comps={len(comps)}, locked={locked_cnt} | {elapsed}s)")
    print(f"{'Algorithm':<22} {'HPWL(mm)':>10} {'Crossings':>10} {'Area(mm2)':>11} {'Overlaps':>9} {'OutViol':>8} {'Score':>10}")
    print("-" * 85)
    for r in results:
        mark = " *WIN*" if r["algorithm"] == winner["algorithm"] else ""
        print(
            f"{r['algorithm']:<22} {r['hpwl_mm']:>10.1f} {r['crossings']:>10d} "
            f"{r['bbox_area_mm2']:>11.1f} {r['overlaps']:>9d} {r['outline_violations']:>8d} {r['score']:>10.1f}{mark}"
        )

    hpwl_diff = base_metrics["hpwl_mm"] - winner["hpwl_mm"]
    cross_diff = base_metrics["crossings"] - winner["crossings"]
    print(f"\nWinner: {winner['algorithm']} (HPWL delta: {hpwl_diff:+.1f} mm, Crossings delta: {cross_diff:+d})")
    if deltas:
        print("Top suggested component moves/rotations (apply via KiCad MCP or Python generator):")
        for d in deltas[:10]:
            print(f"  - {d['ref']}: {d['from']} -> {d['to']} (shift {d['move_mm']} mm, dRot {d['rot_delta_deg']} deg)")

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
            "mode": args.mode,
            "seed": args.seed,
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
