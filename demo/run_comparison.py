#!/usr/bin/env python3
"""Reproducible 3-way single-sided placement comparison on the ESP32 DIY reference board (stdlib only)."""

from __future__ import annotations

import argparse
import heapq
import json
import math
import random
import statistics
import subprocess  # nosec B404 - runs kicad-cli pcb drc with explicit argument list (shell=False)
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEMO_DIR = Path(__file__).resolve().parent
REPO_ROOT = DEMO_DIR.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import kicad_gate  # noqa: E402
from scripts._placement import (  # noqa: E402
    MODE_WEIGHTS,
    apply_placement_to_ast,
    bbox_inside_outlines,
    bbox_intersects_polygon,
    comp_bbox,
    evaluate_state,
    extract_placement_problem,
    legalize_placement,
    run_force_directed,
    run_genetic_algorithm,
    run_simulated_annealing,
    snap_to_grid,
)
from scripts._routing.common import write_utf8_no_bom  # noqa: E402
from scripts._scaffold import scaffold_from_contract  # noqa: E402
from scripts._sexp import QuotedStr, dump_sexp, find_all_sub, find_sub, is_gnd_name, parse_sexp  # noqa: E402

DEFAULT_SPEC = REPO_ROOT / "tests" / "fixtures" / "reference_esp32_diy.json"


def _planar_bcu_route_and_measure(
    pcb_path: Path,
    *,
    dru_path: Path | None,
    kicad_cli: str | None,
) -> dict[str, Any]:
    """Attempt single-sided B.Cu planar routing (0 vias) and measure jumpers & live DRC."""
    ast = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))

    # Board bounds
    xs: list[float] = []
    ys: list[float] = []
    for item in ast:
        if isinstance(item, list) and item and item[0] in ("gr_rect", "gr_line"):
            ln = find_sub(item, "layer")
            if ln and len(ln) >= 2 and str(ln[1]) == "Edge.Cuts":
                for tag in ("start", "end"):
                    pt = find_sub(item, tag)
                    if pt and len(pt) >= 3:
                        xs.append(float(pt[1]))
                        ys.append(float(pt[2]))
    min_x, max_x = (min(xs), max(xs)) if xs else (0.0, 120.0)
    min_y, max_y = (min(ys), max(ys)) if ys else (0.0, 85.0)
    step = 0.5
    nx = int(round((max_x - min_x) / step)) + 1
    ny = int(round((max_y - min_y) / step)) + 1

    def to_grid(x: float, y: float) -> tuple[int, int]:
        return (
            max(1, min(nx - 2, int(round((x - min_x) / step)))),
            max(1, min(ny - 2, int(round((y - min_y) / step)))),
        )

    def to_xy(gx: int, gy: int) -> tuple[float, float]:
        return (round(min_x + gx * step, 4), round(min_y + gy * step, 4))

    id_to_name: dict[int, str] = {}
    for n in find_all_sub(ast, "net"):
        if len(n) >= 3:
            id_to_name[int(n[1])] = str(n[2])

    pads_by_net: dict[int, list[tuple[float, float]]] = {}
    pad_boxes: list[tuple[int, float, float, float, float]] = []
    for fp in find_all_sub(ast, "footprint"):
        at = find_sub(fp, "at")
        fx, fy = float(at[1]), float(at[2])
        frot = float(at[3]) if len(at) >= 4 and not isinstance(at[3], bool) else 0.0
        rad = math.radians(-frot)
        ca, sa = math.cos(rad), math.sin(rad)
        for pad in find_all_sub(fp, "pad"):
            pat = find_sub(pad, "at")
            sz = find_sub(pad, "size")
            pnet = find_sub(pad, "net")
            if not pat or not sz:
                continue
            wx = fx + float(pat[1]) * ca - float(pat[2]) * sa
            wy = fy + float(pat[1]) * sa + float(pat[2]) * ca
            pw, ph = float(sz[1]), float(sz[2])
            if abs((frot % 180.0) - 90.0) < 1e-3:
                pw, ph = ph, pw
            nid = int(pnet[1]) if pnet and len(pnet) >= 2 else 0
            pad_boxes.append((nid, wx - pw * 0.5, wy - ph * 0.5, wx + pw * 0.5, wy + ph * 0.5))
            if nid > 0:
                pads_by_net.setdefault(nid, []).append((round(wx, 4), round(wy, 4)))

    clearance = 0.65
    sig_w = 0.85
    pwr_w = 1.85
    margin_edge = int(math.ceil(1.8 / step))

    def net_w(nid: int) -> float:
        nm = id_to_name.get(nid, "").upper()
        if is_gnd_name(nm) or "+5V" in nm or "V5_" in nm:
            return pwr_w
        return sig_w

    blocked_sig: dict[tuple[int, int], int] = {}
    blocked_pwr: dict[tuple[int, int], int] = {}

    def _mark_dilated(gx: int, gy: int, nid: int, rw: float) -> None:
        for target_map, tw in ((blocked_sig, sig_w), (blocked_pwr, pwr_w)):
            rad_mm = clearance + (rw + tw) * 0.5 + 0.04
            rc = max(1, int(math.ceil(rad_mm / step)))
            x0, y0 = to_xy(gx, gy)
            for dx in range(-rc, rc + 1):
                for dy in range(-rc, rc + 1):
                    nx_, ny_ = gx + dx, gy + dy
                    if 0 <= nx_ < nx and 0 <= ny_ < ny:
                        ox, oy = to_xy(nx_, ny_)
                        if math.hypot(ox - x0, oy - y0) < rad_mm:
                            prev_n = target_map.get((nx_, ny_))
                            if prev_n is None:
                                target_map[(nx_, ny_)] = nid
                            elif prev_n != nid:
                                target_map[(nx_, ny_)] = -1

    pad_nid_map_sig: dict[tuple[int, int], int] = {}
    pad_nid_map_pwr: dict[tuple[int, int], int] = {}
    for pid, x0, y0, x1, y1 in pad_boxes:
        for tmap, tw in ((pad_nid_map_sig, sig_w), (pad_nid_map_pwr, pwr_w)):
            need = clearance + tw * 0.5 + 0.05
            gx0 = max(0, int(math.floor((x0 - need - min_x) / step)))
            gx1 = min(nx - 1, int(math.ceil((x1 + need - min_x) / step)))
            gy0 = max(0, int(math.floor((y0 - need - min_y) / step)))
            gy1 = min(ny - 1, int(math.ceil((y1 + need - min_y) / step)))
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    px, py = to_xy(gx, gy)
                    dx = max(x0 - px, 0.0, px - x1)
                    dy = max(y0 - py, 0.0, py - y1)
                    if math.hypot(dx, dy) < need:
                        prev_p = tmap.get((gx, gy))
                        if prev_p is None:
                            tmap[(gx, gy)] = pid
                        elif prev_p != pid:
                            tmap[(gx, gy)] = -1

    def cell_ok(gx: int, gy: int, nid: int, rw: float) -> bool:
        if gx < margin_edge or gx >= nx - margin_edge or gy < margin_edge or gy >= ny - margin_edge:
            return False
        pmap = pad_nid_map_pwr if rw > 1.0 else pad_nid_map_sig
        p_occ = pmap.get((gx, gy))
        if p_occ is not None and p_occ != nid:
            return False
        tmap = blocked_pwr if rw > 1.0 else blocked_sig
        t_occ = tmap.get((gx, gy))
        if t_occ is not None and t_occ != nid:
            return False
        return True

    def find_path(p1: tuple[float, float], p2: tuple[float, float], nid: int, rw: float) -> list[tuple[float, float]] | None:
        sx, sy = to_grid(p1[0], p1[1])
        ex, ey = to_grid(p2[0], p2[1])
        start = (sx, sy)
        goal = (ex, ey)
        dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)]
        pq: list[tuple[float, float, tuple[int, int]]] = [(math.hypot(sx - ex, sy - ey), 0.0, start)]
        dist: dict[tuple[int, int], float] = {start: 0.0}
        prev: dict[tuple[int, int], tuple[int, int]] = {}
        expansions = 0
        while pq:
            _, g, cur = heapq.heappop(pq)
            if g > dist.get(cur, 1e18):
                continue
            expansions += 1
            if expansions > 8000:
                return None
            if cur == goal:
                pts = [p2]
                c = cur
                while c in prev:
                    pts.append(to_xy(*c))
                    c = prev[c]
                pts.append(p1)
                pts.reverse()
                return pts
            cx, cy = cur
            for dx, dy in dirs:
                nx_, ny_ = cx + dx, cy + dy
                nxt = (nx_, ny_)
                if nxt != goal and not cell_ok(nx_, ny_, nid, rw):
                    continue
                ng = g + math.hypot(dx, dy)
                if ng < dist.get(nxt, 1e18):
                    dist[nxt] = ng
                    prev[nxt] = cur
                    heapq.heappush(pq, (ng + 1.3 * math.hypot(nx_ - ex, ny_ - ey), ng, nxt))
        return None

    # Route signals first (2-pin short nets first), then power/GND
    order = sorted(
        [nid for nid, plist in pads_by_net.items() if len(plist) >= 2],
        key=lambda nid: (
            1 if (is_gnd_name(id_to_name.get(nid, "")) or "+5V" in id_to_name.get(nid, "")) else 0,
            len(pads_by_net[nid]),
            nid,
        ),
    )

    routed_edges = 0
    jumpers_needed = 0
    for nid in order:
        rw = net_w(nid)
        pts = list(pads_by_net[nid])
        # Prim MST over net pads
        connected = [pts[0]]
        remaining = pts[1:]
        while remaining:
            best_pair = min(
                ((a, b) for a in connected for b in remaining),
                key=lambda ab: math.hypot(ab[1][0] - ab[0][0], ab[1][1] - ab[0][1]),
            )
            a, b = best_pair
            remaining.remove(b)
            connected.append(b)
            path = find_path(a, b, nid, rw)
            if path is None:
                jumpers_needed += 1
            else:
                routed_edges += 1
                for k in range(len(path) - 1):
                    p1, p2 = path[k], path[k + 1]
                    if math.hypot(p2[0] - p1[0], p2[1] - p1[1]) <= 1e-4:
                        continue
                    ast.append(
                        [
                            "segment",
                            ["start", p1[0], p1[1]],
                            ["end", p2[0], p2[1]],
                            ["width", rw],
                            ["layer", QuotedStr("B.Cu")],
                            ["net", nid],
                        ]
                    )
                    seg_len = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                    steps = max(2, int(math.ceil(seg_len / (step * 0.5))))
                    for s_i in range(steps + 1):
                        t = s_i / steps
                        gx_s, gy_s = to_grid(p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))
                        _mark_dilated(gx_s, gy_s, nid, rw)

    routed_pcb = pcb_path.with_name(pcb_path.stem + ".routed.kicad_pcb")
    write_utf8_no_bom(routed_pcb, dump_sexp(ast) + "\n")
    if dru_path and dru_path.is_file():
        write_utf8_no_bom(routed_pcb.with_suffix(".kicad_dru"), dru_path.read_text(encoding="utf-8"))

    drc_unconn: int | None = None
    drc_errors: int | None = None
    if kicad_cli:
        drc_json = pcb_path.with_name(pcb_path.stem + "_drc.json")
        subprocess.run(  # nosec B603
            [kicad_cli, "pcb", "drc", "--format", "json", "--severity-error", "-o", str(drc_json), str(routed_pcb)],
            capture_output=True,
            text=True,
            check=False,
        )
        if drc_json.is_file():
            ddata = json.loads(drc_json.read_text(encoding="utf-8-sig"))
            drc_unconn = len(ddata.get("unconnected_items") or [])
            drc_errors = sum(1 for v in (ddata.get("violations") or []) if str(v.get("severity", "error")).lower() == "error")

    return {
        "routed_edges": routed_edges,
        "jumpers_needed": jumpers_needed,
        "drc_unconnected": drc_unconn,
        "drc_errors": drc_errors,
    }


def _random_feasible_state(problem: dict[str, Any], rng: random.Random) -> list[tuple[float, float, float]]:
    comps = problem["components"]
    outlines = problem["outline_polygons"]
    keepouts = problem["keepout_zones"]
    xmin, ymin, xmax, ymax = problem["board"]
    state = [(c["x"], c["y"], c["rot"]) for c in comps]

    for idx, c in enumerate(comps):
        if c["locked"]:
            continue
        for _ in range(80):
            rot = rng.choice([0.0, 90.0, 180.0, 270.0])
            x = snap_to_grid(rng.uniform(xmin + 6.0, xmax - 6.0), 0.5)
            y = snap_to_grid(rng.uniform(ymin + 6.0, ymax - 6.0), 0.5)
            bb = comp_bbox(c, x, y, rot)
            if not bbox_inside_outlines(bb, outlines):
                continue
            if any(bbox_intersects_polygon(bb, ko["polygon"]) for ko in keepouts):
                continue
            state[idx] = (x, y, rot)
            break

    return legalize_placement(problem, state, MODE_WEIGHTS["zero-jumper"], grid_mm=0.5)


def run_comparison(
    spec_path: Path,
    *,
    seeds: int = 10,
    skip_kicad_cli: bool = False,
) -> dict[str, Any]:
    """Run the 3-way placement & single-sided B.Cu routability comparison."""
    kicad_cli = None if skip_kicad_cli else kicad_gate.find_kicad_cli()
    weights = MODE_WEIGHTS["zero-jumper"]

    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp)
        proj = tdir / "proj"
        outputs = scaffold_from_contract(spec_path, out_dir=proj)
        base_pcb = outputs["pcb"]
        dru_path = outputs.get("dru") or (RESOURCES_DIR / "diy_water_wash.kicad_dru")

        raw_contract = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        prox_groups = ((raw_contract.get("placement") or {}).get("groups") or []) if isinstance(raw_contract, dict) else []
        problem = extract_placement_problem(base_pcb, set(), proximity_groups=prox_groups or None)
        comps = problem["components"]
        base_state = [(c["x"], c["y"], c["rot"]) for c in comps]

        # 1. Random placement (N seeds -> median)
        rand_runs: list[dict[str, Any]] = []
        for s_idx in range(seeds):
            seed_val = 101 + s_idx
            t_r = time.monotonic()
            r_state = _random_feasible_state(problem, random.Random(seed_val))
            r_elapsed = time.monotonic() - t_r
            r_metrics = evaluate_state(problem, r_state, weights)

            r_pcb = proj / f"rand_{seed_val}.kicad_pcb"
            r_ast = parse_sexp(base_pcb.read_text(encoding="utf-8-sig"))
            apply_placement_to_ast(r_ast, problem, r_state)
            write_utf8_no_bom(r_pcb, dump_sexp(r_ast) + "\n")
            r_route = _planar_bcu_route_and_measure(r_pcb, dru_path=dru_path, kicad_cli=kicad_cli)
            rand_runs.append(
                {
                    "seed": seed_val,
                    "hpwl_mm": round(r_metrics["hpwl_mm"], 1),
                    "crossings": int(r_metrics["crossings"]),
                    "overlaps": int(r_metrics["overlaps"]),
                    "jumpers_needed": r_route["jumpers_needed"],
                    "drc_unconnected": r_route["drc_unconnected"],
                    "drc_errors": r_route["drc_errors"],
                    "elapsed_sec": round(r_elapsed, 3),
                }
            )

        def _median_int(vals: list[int | None]) -> int | None:
            clean = [v for v in vals if v is not None]
            return int(round(statistics.median(clean))) if clean else None

        random_summary = {
            "method": f"Random Placement (median of {seeds} seeds)",
            "seeds": seeds,
            "hpwl_mm": round(float(statistics.median(r["hpwl_mm"] for r in rand_runs)), 1),
            "crossings": int(round(statistics.median(r["crossings"] for r in rand_runs))),
            "overlaps": int(round(statistics.median(r["overlaps"] for r in rand_runs))),
            "jumpers_needed": int(round(statistics.median(r["jumpers_needed"] for r in rand_runs))),
            "drc_unconnected": _median_int([r["drc_unconnected"] for r in rand_runs]),
            "drc_errors": _median_int([r["drc_errors"] for r in rand_runs]),
            "elapsed_sec": round(float(statistics.median(r["elapsed_sec"] for r in rand_runs)), 3),
            "runs": rand_runs,
        }

        # 2. Manual Baseline
        m_metrics = evaluate_state(problem, base_state, weights)
        m_route = _planar_bcu_route_and_measure(base_pcb, dru_path=dru_path, kicad_cli=kicad_cli)
        manual_summary = {
            "method": "Manual Baseline",
            "hpwl_mm": round(m_metrics["hpwl_mm"], 1),
            "crossings": int(m_metrics["crossings"]),
            "overlaps": int(m_metrics["overlaps"]),
            "jumpers_needed": m_route["jumpers_needed"],
            "drc_unconnected": m_route["drc_unconnected"],
            "drc_errors": m_route["drc_errors"],
            "elapsed_sec": 0.0,
        }

        # 3. optimize_placement.py (--mode zero-jumper --seed 42)
        t_opt = time.monotonic()
        rng = random.Random(42)
        fd_st = legalize_placement(problem, run_force_directed(problem, base_state, weights), weights, grid_mm=0.5)
        sa_st = legalize_placement(problem, run_simulated_annealing(problem, base_state, weights, rng, grid_mm=0.5), weights, grid_mm=0.5)
        ga_st = legalize_placement(problem, run_genetic_algorithm(problem, [base_state, fd_st, sa_st], weights, rng), weights, grid_mm=0.5)
        cands = [(st, evaluate_state(problem, st, weights)) for st in (base_state, fd_st, sa_st, ga_st)]
        win_state, win_metrics = min(cands, key=lambda pair: pair[1]["score"])
        opt_elapsed = time.monotonic() - t_opt

        opt_pcb = proj / "optimized.kicad_pcb"
        opt_ast = parse_sexp(base_pcb.read_text(encoding="utf-8-sig"))
        apply_placement_to_ast(opt_ast, problem, win_state)
        write_utf8_no_bom(opt_pcb, dump_sexp(opt_ast) + "\n")
        opt_route = _planar_bcu_route_and_measure(opt_pcb, dru_path=dru_path, kicad_cli=kicad_cli)
        opt_summary = {
            "method": "optimize_placement.py (--mode zero-jumper --seed 42)",
            "hpwl_mm": round(win_metrics["hpwl_mm"], 1),
            "crossings": int(win_metrics["crossings"]),
            "overlaps": int(win_metrics["overlaps"]),
            "jumpers_needed": opt_route["jumpers_needed"],
            "drc_unconnected": opt_route["drc_unconnected"],
            "drc_errors": opt_route["drc_errors"],
            "elapsed_sec": round(opt_elapsed, 3),
        }

    return {
        "spec": spec_path.name,
        "kicad_cli": kicad_cli,
        "components_count": len(comps),
        "locked_count": sum(1 for c in comps if c["locked"]),
        "results": [random_summary, manual_summary, opt_summary],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare Random (median) vs Manual vs optimize_placement.py on the ESP32 DIY reference board.",
    )
    parser.add_argument("--spec", default=str(DEFAULT_SPEC), help="Path to reference spec JSON")
    parser.add_argument("--seeds", type=int, default=10, help="Number of random placement seeds (default 10)")
    parser.add_argument("--out-json", default=None, help="Optional path to save comparison JSON")
    parser.add_argument("--skip-kicad-cli", action="store_true", help="Skip live kicad-cli DRC checks")
    args = parser.parse_args(argv)

    spec_path = Path(args.spec).resolve()
    if not spec_path.is_file():
        print(f"[FAIL] Spec not found: {spec_path}", file=sys.stderr)
        return 1

    res = run_comparison(spec_path, seeds=max(1, args.seeds), skip_kicad_cli=bool(args.skip_kicad_cli))
    if args.out_json:
        write_utf8_no_bom(Path(args.out_json).resolve(), json.dumps(res, indent=2) + "\n")

    print(f"Reference Board: {res['spec']} (components={res['components_count']}, locked={res['locked_count']}, kicad_cli={bool(res['kicad_cli'])})")
    print("| Method | HPWL (mm) | Crossings | Overlaps | Jumpers Needed | KiCad DRC Unconnected | DRC Errors | Time (s) |")
    print("| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in res["results"]:
        unconn = row["drc_unconnected"] if row["drc_unconnected"] is not None else "N/A"
        drc_e = row["drc_errors"] if row["drc_errors"] is not None else "N/A"
        print(
            f"| {row['method']} | {row['hpwl_mm']:.1f} | {row['crossings']} | {row['overlaps']} | "
            f"{row['jumpers_needed']} | {unconn} | {drc_e} | {row['elapsed_sec']:.2f} |"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
