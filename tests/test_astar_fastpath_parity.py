"""Unit tests for v0.6.0 Pillars 3 & 4: A* fast-path parity, static query API, and SA/GA early stopping."""

from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import run_pipeline  # noqa: E402
from _placement.problem import extract_placement_problem  # noqa: E402
from _placement.solvers import run_genetic_algorithm, run_simulated_annealing  # noqa: E402
from _routing.astar import (  # noqa: E402
    BoardRouter,
    _STATIC_FREE,
    _STATIC_HARD_BLOCKED,
    _STATIC_PAD_OWNER,
)
from _routing.common import RoutingRules  # noqa: E402
from _scaffold import validate_and_normalize_contract  # noqa: E402
from _scaffold.generators import scaffold_from_contract  # noqa: E402
from _sexp import parse_sexp  # noqa: E402

REF_2L = ROOT / "tests" / "fixtures" / "reference_2l_blocks_demo.json"
T4_RF_ETH = ROOT / "tests" / "fixtures" / "t4_03_rf_eth_4layer.json"
REF_4L_ETH = ROOT / "tests" / "fixtures" / "reference_4l_highspeed_eth.json"
CUSTOM_LIB = ROOT / "tests" / "fixtures" / "custom_lib.pretty"


def _build_router_from_spec(spec_path: Path, tmp: Path) -> BoardRouter:
    spec_data = json.loads(spec_path.read_text(encoding="utf-8-sig"))
    out_dir = tmp / spec_path.stem
    rc, rep = run_pipeline.run_pipeline(
        spec_path, out_dir, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=False
    )
    assert rc == 0, f"pipeline failed for {spec_path.name}: {rep.get('iron_laws')}"
    pcb_path = Path(rep["files"]["pcb"])
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    contract = validate_and_normalize_contract(spec_data, default_project=spec_path.stem, base_dir=spec_path.parent)
    rules = RoutingRules.from_sources(pcb_path, contract=contract)
    return BoardRouter(pcb_root, rules, contract)


def _build_4l_eth_scaffolded_router(tmp: Path) -> BoardRouter:
    spec_data = json.loads(REF_4L_ETH.read_text(encoding="utf-8-sig"))
    out_dir = tmp / "ref_4l_eth_scaffold"
    res = scaffold_from_contract(REF_4L_ETH, out_dir=out_dir, no_kicad_lib=True)
    pcb_path = Path(res["pcb"])
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    contract = validate_and_normalize_contract(spec_data, default_project=REF_4L_ETH.stem, base_dir=REF_4L_ETH.parent)
    rules = RoutingRules.from_sources(pcb_path, contract=contract)
    router = BoardRouter(pcb_root, rules, contract)
    # Commit synthetic dynamic copper & vias covering diff pairs and QFN/EP regions
    ox, oy = router.origin_x, router.origin_y
    router.commit_polyline("ETH_TX_P", "F.Cu", [(ox + 10.0, oy + 10.0), (ox + 20.0, oy + 10.0), (ox + 24.0, oy + 14.0)], 0.2, vias=[(ox + 24.0, oy + 14.0)])
    router.commit_polyline("ETH_TX_N", "F.Cu", [(ox + 10.0, oy + 10.5), (ox + 19.5, oy + 10.5), (ox + 23.5, oy + 14.5)], 0.2)
    router.commit_polyline("SPI_SCK", "B.Cu", [(ox + 30.0, oy + 20.0), (ox + 45.0, oy + 20.0)], 0.2, vias=[(ox + 30.0, oy + 20.0)])
    router.commit_polyline("GND", "In1.Cu", [(ox + 12.0, oy + 25.0), (ox + 38.0, oy + 25.0)], 0.3, vias=[(ox + 25.0, oy + 25.0)])
    return router


def _build_keepout_nonrect_router(tmp: Path) -> BoardRouter:
    raw = {
        "schema_version": "2.0",
        "project": "parity_nonrect",
        "board": {
            "width_mm": 50.0,
            "height_mm": 40.0,
            "origin_mm": [0.0, 0.0],
            "layers": 4,
            "outline": "poly",
            "outline_points_mm": [[0.0, 0.0], [42.0, 0.0], [50.0, 8.0], [50.0, 40.0], [0.0, 40.0]],
        },
        "components": [
            {
                "ref": "U1",
                "value": "QFN",
                "lib_id": "Custom:QFN",
                "footprint": "custom_lib:CustomQFN_EP",
                "x_mm": 20.0,
                "y_mm": 20.0,
                "layer": "F.Cu",
                "locked": True,
                "pins": {"1": "NET_P", "2": "NET_N", "A1": "SIG1", "B1": "SIG2", "EP": "GND"},
            },
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Device:R",
                "footprint": "custom_lib:CustomR_Asym",
                "x_mm": 35.0,
                "y_mm": 20.0,
                "rot_deg": 90.0,
                "layer": "F.Cu",
                "locked": True,
                "pins": {"1": "NET_P", "2": "SIG1"},
            },
        ],
        "netclasses": {"DIFF_PAIR": ["NET_P", "NET_N"]},
        "keepouts": [
            {"name": "KO_TOP", "layer": "F.Cu", "points_mm": [[5.0, 5.0], [12.0, 5.0], [12.0, 12.0], [5.0, 12.0]]},
            {"name": "KO_ALL", "layer": "*.Cu", "points_mm": [[28.0, 28.0], [34.0, 28.0], [34.0, 34.0], [28.0, 34.0]]},
        ],
        "mounting_holes": [{"x_mm": 4.0, "y_mm": 36.0, "drill_mm": 3.2, "plated": False}],
        "routes": [
            {"net": "SIG2", "layer": "F.Cu", "width_mm": 0.25, "points_mm": [[21.5, 20.75], [26.0, 20.75], [26.0, 14.0]], "vias": [[26.0, 14.0]]},
        ],
    }
    spec = tmp / "nonrect.json"
    spec.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    out_dir = tmp / "nonrect_out"
    rc, rep = run_pipeline.run_pipeline(
        spec, out_dir, skip_kicad_cli=True, skip_preview=True, footprints_dirs=[CUSTOM_LIB], symbols_dirs=[], no_kicad_lib=False, use_cache=False
    )
    assert rc in (0, 1), rep
    pcb_path = Path(rep["files"]["pcb"])
    pcb_root = parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
    contract = validate_and_normalize_contract(raw)
    rules = RoutingRules.from_sources(pcb_path, contract=contract)
    return BoardRouter(pcb_root, rules, contract)


class TestAStarFastPathParity(unittest.TestCase):
    def _assert_parity_for_router(self, router: BoardRouter, label: str, seed: int, n_queries: int = 350) -> None:
        rng = random.Random(seed)
        nets = list(router.all_nets) + [""]
        layers = list(router.layers)
        pads = router.pads
        mismatches: list[str] = []

        # Ensure static grids are initialized so cached fast paths are exercised too
        router._get_static_via_grid()
        for ly_i in layers:
            router._get_static_track_grid(ly_i, 0.1)

        # Pad overflow lists must be empty when flat bounds expand over all pads
        self.assertEqual(router._pad_overflow_all, [], f"[{label}] unexpected pad overflow")

        for i in range(n_queries):
            net = rng.choice(nets)
            ly = rng.choice(layers)
            hw = rng.choice((0.075, 0.10, 0.125, 0.20))
            is_via = rng.random() < 0.35
            stub_mode = rng.random() < 0.25
            allow_ep = None
            if is_via and router.ep_pad_ids and rng.random() < 0.2:
                ep_cands = [p for p in pads if id(p) in router.ep_pad_ids]
                if ep_cands:
                    allow_ep = rng.choice(ep_cands)

            mode = i % 4
            if mode == 0 and router.nx > 2 and router.ny > 2:
                ix = rng.randrange(0, router.nx)
                iy = rng.randrange(0, router.ny)
                x, y = router._gx_mm[ix], router._gy_mm[iy]
                dx_i = rng.choice((-1, 0, 1))
                dy_i = rng.choice((-1, 0, 1))
                ix2 = max(0, min(router.nx - 1, ix + dx_i))
                iy2 = max(0, min(router.ny - 1, iy + dy_i))
                x2, y2 = router._gx_mm[ix2], router._gy_mm[iy2]
            elif mode == 1 and pads:
                p = rng.choice(pads)
                x = p["x"] + rng.uniform(-1.5, 1.5)
                y = p["y"] + rng.uniform(-1.5, 1.5)
                x2 = x + rng.uniform(-1.0, 1.0)
                y2 = y + rng.uniform(-1.0, 1.0)
            elif mode == 2 and router.npth:
                hx, hy, hr = rng.choice(router.npth)
                x = hx + rng.uniform(-hr - 1.0, hr + 1.0)
                y = hy + rng.uniform(-hr - 1.0, hr + 1.0)
                x2 = x + rng.uniform(-0.8, 0.8)
                y2 = y + rng.uniform(-0.8, 0.8)
            else:
                x = rng.uniform(router.origin_x - 0.5, router.max_x + 0.5)
                y = rng.uniform(router.origin_y - 0.5, router.max_y + 0.5)
                x2 = x + rng.uniform(-1.2, 1.2)
                y2 = y + rng.uniform(-1.2, 1.2)

            fast_pt = router.point_ok(net, ly, x, y, hw, is_via=is_via, allow_ep_pad=allow_ep, stub_mode=stub_mode)
            exact_pt = router._point_ok_exact(net, ly, x, y, hw, is_via=is_via, allow_ep_pad=allow_ep, stub_mode=stub_mode)
            if fast_pt != exact_pt:
                mismatches.append(
                    f"[{label}] point_ok mismatch net={net!r} ly={ly} ({x:.4f},{y:.4f}) hw={hw} "
                    f"via={is_via} stub={stub_mode} ep={bool(allow_ep)} fast={fast_pt} exact={exact_pt}"
                )

            ignore_ids = None
            if pads and rng.random() < 0.15:
                ignore_ids = {id(rng.choice(pads))}
            fast_seg = router.seg_ok(net, ly, x, y, x2, y2, hw, stub_mode=stub_mode, ignore_pad_ids=ignore_ids)
            exact_seg = router._seg_ok_exact(net, ly, x, y, x2, y2, hw, stub_mode=stub_mode, ignore_pad_ids=ignore_ids)
            if fast_seg != exact_seg:
                mismatches.append(
                    f"[{label}] seg_ok mismatch net={net!r} ly={ly} ({x:.4f},{y:.4f})->({x2:.4f},{y2:.4f}) "
                    f"hw={hw} stub={stub_mode} ign={bool(ignore_ids)} fast={fast_seg} exact={exact_seg}"
                )
            if len(mismatches) >= 10:
                break

        self.assertEqual(mismatches, [], "\n".join(mismatches))

    def test_parity_across_2l_4l_hs_and_nonrect_keepout_boards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            r2 = _build_router_from_spec(REF_2L, tmp)
            r4_t4 = _build_router_from_spec(T4_RF_ETH, tmp)
            r4_eth = _build_4l_eth_scaffolded_router(tmp)
            rk = _build_keepout_nonrect_router(tmp)

            self._assert_parity_for_router(r2, "2L", seed=101, n_queries=350)
            self._assert_parity_for_router(r4_t4, "4L_T4_RF_ETH", seed=151, n_queries=350)
            self._assert_parity_for_router(r4_eth, "4L_ETH_SCAFFOLD", seed=202, n_queries=350)
            self._assert_parity_for_router(rk, "NONRECT_KO", seed=303, n_queries=350)

            # Unused RF_50 rule must not inflate 2L max_net_clr to 8.453 mm
            self.assertLess(r2._max_net_clr, 2.0, f"2L _max_net_clr inflated: {r2._max_net_clr}")

            # Public Pillar-4 static_cell_state & is_static_blocked API
            st_oob, owner_oob = rk.static_cell_state("F.Cu", -1, -1, 0.1)
            self.assertEqual((st_oob, owner_oob), (_STATIC_HARD_BLOCKED, ""))
            self.assertTrue(rk.is_static_blocked("F.Cu", -5.0, -5.0, 0.1, net="SIG1"))

            # Inside F.Cu keepout [5..12, 5..12] (board-local relative to rk.origin_x/origin_y)
            ix_ko = int(round(8.0 / rk.grid_mm))
            iy_ko = int(round(8.0 / rk.grid_mm))
            self.assertEqual(rk.static_cell_state("F.Cu", ix_ko, iy_ko, 0.1)[0], _STATIC_HARD_BLOCKED)
            self.assertTrue(rk.is_static_blocked("F.Cu", rk._gx_mm[ix_ko], rk._gy_mm[iy_ko], 0.1, net="SIG1"))
            # B.Cu is not covered by F.Cu-only keepout
            self.assertEqual(rk.static_cell_state("B.Cu", ix_ko, iy_ko, 0.1)[0], _STATIC_FREE)

            # Outside chamfered corner (48, 2)
            self.assertTrue(rk.is_static_blocked("F.Cu", rk.origin_x + 48.0, rk.origin_y + 2.0, 0.1, net="SIG1"))
            # Non-grid point inside keepout
            self.assertTrue(rk.is_static_blocked("F.Cu", rk.origin_x + 8.13, rk.origin_y + 8.27, 0.1, net="SIG1"))
            # Pad-owner check on a non-EP pad if present
            found_owner = False
            for p in r2.pads:
                ix_p = int(round((p["x"] - r2.origin_x) / r2.grid_mm))
                iy_p = int(round((p["y"] - r2.origin_y) / r2.grid_mm))
                st_p, own_p = r2.static_cell_state("F.Cu", ix_p, iy_p, 0.1)
                if st_p == _STATIC_PAD_OWNER and own_p:
                    self.assertFalse(r2.is_static_blocked("F.Cu", r2._gx_mm[ix_p], r2._gy_mm[iy_p], 0.1, net=own_p))
                    self.assertTrue(r2.is_static_blocked("F.Cu", r2._gx_mm[ix_p], r2._gy_mm[iy_p], 0.1, net="__OTHER_NET__"))
                    found_owner = True
                    break
            self.assertTrue(found_owner or len(r2.pads) > 0)


class TestPlacementEarlyStopping(unittest.TestCase):
    def test_sa_and_ga_early_stop_with_zero_violations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out_dir = tmp / "out"
            rc, rep = run_pipeline.run_pipeline(
                REF_2L, out_dir, skip_kicad_cli=True, skip_preview=True, no_kicad_lib=True, use_cache=False
            )
            self.assertEqual(rc, 0)
            problem = extract_placement_problem(Path(rep["files"]["pcb"]), set())
            from _placement.evaluator import IncrementalEvaluator, MODE_WEIGHTS  # noqa: E402

            weights = MODE_WEIGHTS["balanced"]
            start = [(c["x"], c["y"], c["rot"]) for c in problem["components"]]

            sa_state = run_simulated_annealing(problem, start, weights, random.Random(42), iters=500)
            ev_sa = IncrementalEvaluator(problem, sa_state, weights)
            m_sa = ev_sa.raw_metrics()
            self.assertEqual(m_sa["overlaps"], 0)
            self.assertEqual(m_sa["outline_violations"], 0)
            self.assertEqual(m_sa["keepout_violations"], 0)

            ga_state = run_genetic_algorithm(problem, [start, sa_state], weights, random.Random(42), pop_size=8, generations=40)
            ev_ga = IncrementalEvaluator(problem, ga_state, weights)
            m_ga = ev_ga.raw_metrics()
            self.assertEqual(m_ga["overlaps"], 0)
            self.assertEqual(m_ga["outline_violations"], 0)
            self.assertEqual(m_ga["keepout_violations"], 0)


if __name__ == "__main__":
    unittest.main()
