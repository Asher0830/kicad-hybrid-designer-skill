#!/usr/bin/env python3
"""Release tests for v0.4.0: pure-Python A* upgrades, HyperParams dataclasses, and pre-flight guardrails."""

from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp, run_pipeline  # noqa: E402
from scripts._pipeline import build_repair_suggestions  # noqa: E402
from scripts._placement import (  # noqa: E402
    MODE_WEIGHTS,
    IncrementalEvaluator,
    PlacementHyperParams,
    adaptive_solver_budget,
    evaluate_state,
    extract_placement_problem,
    legalize_placement,
    run_simulated_annealing,
)
from scripts._routing import RoutingHyperParams, RoutingRules, extract_routing_context, route_pcb_astar  # noqa: E402
from scripts._scaffold import build_kicad_pcb, run_deep_validation, validate_and_normalize_contract  # noqa: E402


def _qfn24_mod_text() -> str:
    lines = [
        '(footprint "QFN-24-1EP_P0.5mm" (layer "F.Cu")',
        '  (fp_text reference "U1" (at 0 -4.0) (layer "F.SilkS"))',
        '  (fp_text value "MCU_QFN" (at 0 4.0) (layer "F.Fab"))',
        '  (fp_rect (start -3.2 -3.2) (end 3.2 3.2) (stroke (width 0.05)) (layer "F.CrtYd"))',
    ]
    offs = (-1.25, -0.75, -0.25, 0.25, 0.75, 1.25)
    pidx = 1
    for o in offs:
        lines.append(f'  (pad "{pidx}" smd rect (at -2.45 {o}) (size 0.80 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    for o in offs:
        lines.append(f'  (pad "{pidx}" smd rect (at {o} 2.45) (size 0.28 0.80) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    for o in reversed(offs):
        lines.append(f'  (pad "{pidx}" smd rect (at 2.45 {o}) (size 0.80 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    for o in reversed(offs):
        lines.append(f'  (pad "{pidx}" smd rect (at {o} -2.45) (size 0.28 0.80) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    lines.append('  (pad "25" smd rect (at 0 0) (size 2.5 2.5) (layers "F.Cu" "F.Paste" "F.Mask"))')
    lines.append(")")
    return "\n".join(lines) + "\n"


def _simple_2l_routing_pcb() -> str:
    return (
        '(kicad_pcb (version 20240108)\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (net 0 "") (net 1 "GND") (net 2 "SIG_A") (net 3 "SIG_B")\n'
        '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
        '  (footprint "R:0805" (layer "F.Cu") (at 12 12 0) (property "Reference" "R1")\n'
        '    (pad "1" smd rect (at -1 0) (size 1.0 1.2) (layers "F.Cu") (net 2 "SIG_A"))\n'
        '    (pad "2" smd rect (at 1 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "GND"))\n'
        '  )\n'
        '  (footprint "R:0805" (layer "F.Cu") (at 38 12 0) (property "Reference" "R2")\n'
        '    (pad "1" smd rect (at -1 0) (size 1.0 1.2) (layers "F.Cu") (net 2 "SIG_A"))\n'
        '    (pad "2" smd rect (at 1 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "GND"))\n'
        '  )\n'
        '  (footprint "R:0805" (layer "F.Cu") (at 25 28 0) (property "Reference" "R3")\n'
        '    (pad "1" smd rect (at -1 0) (size 1.0 1.2) (layers "F.Cu") (net 3 "SIG_B"))\n'
        '    (pad "2" smd rect (at 1 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "GND"))\n'
        '  )\n'
        '  (footprint "R:0805" (layer "F.Cu") (at 25 6 0) (property "Reference" "R4")\n'
        '    (pad "1" smd rect (at -1 0) (size 1.0 1.2) (layers "F.Cu") (net 3 "SIG_B"))\n'
        '    (pad "2" smd rect (at 1 0) (size 1.0 1.2) (layers "F.Cu") (net 1 "GND"))\n'
        '  )\n'
        ')\n'
    )


class TestV040McpAndFreeRouting(unittest.TestCase):
    def test_mcp_files_removed(self) -> None:
        self.assertFalse((REPO_ROOT / "scripts" / "setup_kicad_mcp.py").exists())
        self.assertFalse((REPO_ROOT / "tests" / "test_setup_kicad_mcp.py").exists())
        self.assertFalse((REPO_ROOT / ".mcp.json.example").exists())

    def test_freerouting_advisory_thresholds(self) -> None:
        # < 80 low-speed multi-pin nets and 0 residual -> do not recommend
        comps_small = [
            {"ref": f"R{i}", "pins": {"1": f"N{i}", "2": "GND"}}
            for i in range(20)
        ] + [
            {"ref": f"J{i}", "pins": {"1": f"N{i}", "2": "GND"}}
            for i in range(20)
        ]
        contract_small = {"components": comps_small, "net_to_class": {}}
        adv_small = run_pipeline._compute_freerouting_advisory(contract_small, None, None)
        self.assertFalse(adv_small["recommend_freerouting"])
        self.assertTrue(adv_small["ask_user_first"])
        self.assertEqual(adv_small["low_speed_net_count"], 20)

        # >= 80 low-speed multi-pin nets -> recommend FreeRouting with ask_user_first
        comps_dense = [
            {"ref": f"R{i}", "pins": {"1": f"SIG{i}", "2": "GND"}}
            for i in range(85)
        ] + [
            {"ref": f"J{i}", "pins": {"1": f"SIG{i}", "2": "GND"}}
            for i in range(85)
        ]
        contract_dense = {"components": comps_dense, "net_to_class": {}}
        adv_dense = run_pipeline._compute_freerouting_advisory(contract_dense, None, None)
        self.assertTrue(adv_dense["recommend_freerouting"])
        self.assertTrue(adv_dense["ask_user_first"])
        self.assertGreaterEqual(adv_dense["low_speed_net_count"], 80)

        # >= 5 residual failed low-speed nets -> recommend FreeRouting
        routing_res = {"astar": {"failed_connections": [{"net": f"N{i}"} for i in range(5)]}}
        adv_res = run_pipeline._compute_freerouting_advisory(contract_small, routing_res, None)
        self.assertTrue(adv_res["recommend_freerouting"])
        self.assertEqual(adv_res["residual_low_speed_count"], 5)


class TestV040HyperParamsDataclasses(unittest.TestCase):
    def test_placement_hyperparams_defaults_match_none_bit_for_bit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "board.kicad_pcb"
            pcb_path.write_text(_simple_2l_routing_pcb(), encoding="utf-8")
            prob = extract_placement_problem(pcb_path, set())
        init_state = [(comp["x"], comp["y"], comp["rot"]) for comp in prob["components"]]
        weights = MODE_WEIGHTS["balanced"]
        hp_default = PlacementHyperParams()

        eval_none = evaluate_state(prob, init_state, weights, hparams=None)
        eval_def = evaluate_state(prob, init_state, weights, hparams=hp_default)
        self.assertEqual(eval_none, eval_def)

        inc_none = IncrementalEvaluator(prob, init_state, weights, hparams=None)
        inc_def = IncrementalEvaluator(prob, init_state, weights, hparams=hp_default)
        self.assertEqual(inc_none.raw_metrics(), inc_def.raw_metrics())

        sa_none = run_simulated_annealing(prob, init_state, weights, random.Random(42), hparams=None)
        sa_def = run_simulated_annealing(prob, init_state, weights, random.Random(42), hparams=hp_default)
        self.assertEqual(sa_none, sa_def)

        leg_none = legalize_placement(prob, init_state, weights, hparams=None)
        leg_def = legalize_placement(prob, init_state, weights, hparams=hp_default)
        self.assertEqual(leg_none, leg_def)

        # Non-default overrides take effect
        hp_custom = PlacementHyperParams(sa_steps_scale=0.5, crossing_weight=3.0)
        b_def = adaptive_solver_budget(4, sa_steps_scale=1.0)
        b_half = adaptive_solver_budget(4, sa_steps_scale=hp_custom.sa_steps_scale)
        self.assertLess(b_half["sa_iters"], b_def["sa_iters"])
        eval_custom = evaluate_state(prob, init_state, weights, hparams=hp_custom)
        self.assertIsNotNone(eval_custom)

    def test_routing_hyperparams_defaults_match_none_and_override_changes_cost(self) -> None:
        pcb_a = _sexp.parse_sexp(_simple_2l_routing_pcb())
        pcb_b = _sexp.parse_sexp(_simple_2l_routing_pcb())
        rules = RoutingRules()
        rep_none = route_pcb_astar(pcb_a, rules, hparams=None)
        rep_def = route_pcb_astar(pcb_b, rules, hparams=RoutingHyperParams())
        self.assertEqual(rep_none["segments_added"], rep_def["segments_added"])
        self.assertEqual(rep_none["vias_added"], rep_def["vias_added"])
        self.assertEqual(rep_none["failed_connections"], rep_def["failed_connections"])
        ctx_a = extract_routing_context(pcb_a)
        ctx_b = extract_routing_context(pcb_b)
        segs_a = [(s["start"], s["end"], s["width_mm"], s["layer"], s["net"]) for s in ctx_a["segments"]]
        segs_b = [(s["start"], s["end"], s["width_mm"], s["layer"], s["net"]) for s in ctx_b["segments"]]
        vias_a = [(v["at"], v["size_mm"], v["drill_mm"], v["net"]) for v in ctx_a["vias"]]
        vias_b = [(v["at"], v["size_mm"], v["drill_mm"], v["net"]) for v in ctx_b["vias"]]
        self.assertEqual(segs_a, segs_b)
        self.assertEqual(vias_a, vias_b)

        # via_cost override trades off B.Cu via hop vs longer F.Cu detour around an F.Cu obstacle
        obstacle_pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "SIG_TEST")\n'
            '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
            '  (zone (net 0) (net_name "") (name "FCU_BAR") (layers "F.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 22 14) (xy 28 14) (xy 28 26) (xy 22 26)))\n'
            '  )\n'
            '  (footprint "R:1" (layer "F.Cu") (at 14 20 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG_TEST"))\n'
            '  )\n'
            '  (footprint "R:2" (layer "F.Cu") (at 36 20 0) (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG_TEST"))\n'
            '  )\n'
            ')\n'
        )
        pcb_low_via = _sexp.parse_sexp(obstacle_pcb)
        rep_low_via = route_pcb_astar(pcb_low_via, rules, hparams=RoutingHyperParams(via_cost=0.5))
        self.assertEqual(rep_low_via["failed_connections"], [])
        self.assertGreaterEqual(rep_low_via["vias_added"], 2)

        pcb_high_via = _sexp.parse_sexp(obstacle_pcb)
        rep_high_via = route_pcb_astar(pcb_high_via, rules, hparams=RoutingHyperParams(via_cost=100.0))
        self.assertEqual(rep_high_via["vias_added"], 0)
        self.assertEqual(rep_high_via["failed_connections"], [])


class TestV040AstarUpgrades(unittest.TestCase):
    def test_fine_pitch_raises_max_expansions_and_keeps_020_grid(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SIG1")\n'
            '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:QFN24" (layer "F.Cu") (at 20 20 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at -2.4 -0.75) (size 0.8 0.28) (layers "F.Cu") (net 2 "SIG1"))\n'
            '    (pad "2" smd rect (at -2.4 -0.25) (size 0.8 0.28) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "3" smd rect (at -2.4 0.25) (size 0.8 0.28) (layers "F.Cu"))\n'
            '    (pad "4" smd rect (at -2.4 0.75) (size 0.8 0.28) (layers "F.Cu"))\n'
            '    (pad "5" smd rect (at 2.4 0.75) (size 0.8 0.28) (layers "F.Cu"))\n'
            '    (pad "6" smd rect (at 2.4 0.25) (size 0.8 0.28) (layers "F.Cu"))\n'
            '    (pad "7" smd rect (at 2.4 -0.25) (size 0.8 0.28) (layers "F.Cu"))\n'
            '    (pad "8" smd rect (at 2.4 -0.75) (size 0.8 0.28) (layers "F.Cu"))\n'
            '  )\n'
            '  (footprint "J:HDR" (layer "F.Cu") (at 40 20 0) (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "SIG1"))\n'
            '    (pad "2" thru_hole circle (at 0 2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "GND"))\n'
            '  )\n'
            ')\n'
        )
        rep = route_pcb_astar(_sexp.parse_sexp(pcb_text), RoutingRules())
        self.assertTrue(rep["has_ultra_fine_pitch"])
        self.assertEqual(rep["grid_mm"], 0.2)
        self.assertGreaterEqual(rep["effective_max_expansions"], 60000)
        self.assertLessEqual(rep["effective_max_expansions"], 80000)

    def test_diff_pair_alternate_layer_fallback_and_gnd_stitch(self) -> None:
        # F.Cu straight corridor is blocked by a F.Cu-only keepout wall between pads; B.Cu is free + L2 GND plane exists
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "USB_D_P") (net 3 "USB_D_N")\n'
            '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39))))\n'
            '  (zone (net 0) (net_name "") (name "FCU_BLOCK") (layers "F.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 26 1) (xy 32 1) (xy 32 39) (xy 26 39)))\n'
            '  )\n'
            '  (footprint "U:MCU" (layer "F.Cu") (at 14 20 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -0.6) (size 0.8 0.35) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 0.6) (size 0.8 0.35) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '  )\n'
            '  (footprint "J:USB" (layer "F.Cu") (at 44 20 0) (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -0.8) (size 0.9 0.45) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 0.8) (size 0.9 0.45) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '  )\n'
            ')\n'
        )
        contract = {"netclasses": {"USB_DIFF": ["USB_D_P", "USB_D_N"], "POWER": ["GND"]}}
        pcb_root = _sexp.parse_sexp(pcb_text)
        rep = route_pcb_astar(pcb_root, RoutingRules.from_sources(Path("dummy.kicad_pcb"), contract=contract), contract=contract)
        self.assertEqual(rep["failed_connections"], [])
        self.assertIn("USB_D", rep["alt_layer_diff_pairs"])
        self.assertEqual(rep["alt_layer_diff_pairs"]["USB_D"], "B.Cu")
        self.assertGreaterEqual(rep["gnd_stitch_vias_placed"], 1)

        # Pre-existing same-net via nearby must not raise KeyError: 'x_mm' in _escape_smd_pads_to_layer
        from scripts._routing.astar import BoardRouter

        router_pre = BoardRouter(_sexp.parse_sexp(pcb_text), RoutingRules())
        router_pre.vias.append(("USB_D_P", 15.2, 19.4, router_pre.via_radius))
        placed_cnt = router_pre._escape_smd_pads_to_layer("USB_D_P", 0.25, "B.Cu")
        self.assertGreaterEqual(placed_cnt, 1)

    def test_residual_2via_escape_closes_stubborn_single_ended_net(self) -> None:
        # Both SMD pads sit on F.Cu across an F.Cu-only barrier wall, and we test direct route_residual_2via_escape
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "RES_SIG")\n'
            '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
            '  (zone (net 0) (net_name "") (name "WALL") (layers "F.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 22 0) (xy 28 0) (xy 28 40) (xy 22 40)))\n'
            '  )\n'
            '  (footprint "R:1" (layer "F.Cu") (at 12 20 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 2 "RES_SIG"))\n'
            '  )\n'
            '  (footprint "R:2" (layer "F.Cu") (at 38 20 0) (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 2 "RES_SIG"))\n'
            '  )\n'
            ')\n'
        )
        from scripts._routing.astar import BoardRouter

        router = BoardRouter(_sexp.parse_sexp(pcb_text), RoutingRules())
        # On F.Cu only it fails
        ok_fcu = router.route_net_mst("RES_SIG", 0.25, ["F.Cu"], allow_vias=False, fallback_vias=False)
        self.assertFalse(ok_fcu)
        self.assertEqual(len(router.failed_connections), 1)
        # 2-Via auto-escape clears across B.Cu and drops GND stitch via
        ok_2via = router.route_residual_2via_escape("RES_SIG", 0.25, alt_layer="B.Cu", gnd_stitch=True)
        self.assertTrue(ok_2via)
        self.assertEqual(router.failed_connections, [])
        self.assertGreaterEqual(len(router.stitch_vias), 1)

    def test_monotonic_diff_priority_retry_rolls_back_worse_retry(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "USB_A_P") (net 3 "USB_A_N") (net 4 "USB_B_P") (net 5 "USB_B_N")\n'
            '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
            '  (footprint "U:1" (layer "F.Cu") (at 15 15 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -1) (size 0.8 0.4) (layers "F.Cu") (net 2 "USB_A_P"))\n'
            '    (pad "2" smd rect (at 0 1) (size 0.8 0.4) (layers "F.Cu") (net 3 "USB_A_N"))\n'
            '    (pad "3" smd rect (at 0 3) (size 0.8 0.4) (layers "F.Cu") (net 4 "USB_B_P"))\n'
            '    (pad "4" smd rect (at 0 5) (size 0.8 0.4) (layers "F.Cu") (net 5 "USB_B_N"))\n'
            '  )\n'
            '  (footprint "U:2" (layer "F.Cu") (at 42 15 0) (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at 0 -1) (size 0.8 0.4) (layers "F.Cu") (net 2 "USB_A_P"))\n'
            '    (pad "2" smd rect (at 0 1) (size 0.8 0.4) (layers "F.Cu") (net 3 "USB_A_N"))\n'
            '    (pad "3" smd rect (at 0 3) (size 0.8 0.4) (layers "F.Cu") (net 4 "USB_B_P"))\n'
            '    (pad "4" smd rect (at 0 5) (size 0.8 0.4) (layers "F.Cu") (net 5 "USB_B_N"))\n'
            '  )\n'
            ')\n'
        )
        contract = {"netclasses": {"USB_DIFF": ["USB_A_P", "USB_A_N", "USB_B_P", "USB_B_N"], "POWER": ["GND"]}}
        orig_exec = sys.modules["scripts._routing.astar"]._execute_routing_tiers
        calls = {"n": 0}

        def _fake_tiers(router, rules, *args, **kwargs):
            calls["n"] += 1
            res = orig_exec(router, rules, *args, **kwargs)
            if calls["n"] == 1:
                # Simulate 1 failure on USB_B while USB_A succeeded -> triggers retry
                router.failed_connections = [{"net": "USB_B_N", "from": "U1.4", "to": "U2.4"}]
            else:
                # Priority retry breaks MORE nets (worse score) -> must be rejected and rolled back!
                router.failed_connections = [
                    {"net": "USB_A_P", "from": "U1.1", "to": "U2.1"},
                    {"net": "USB_B_N", "from": "U1.4", "to": "U2.4"},
                ]
            return res

        with mock.patch("scripts._routing.astar._execute_routing_tiers", side_effect=_fake_tiers), mock.patch(
            "scripts._routing.astar._run_pathfinder_reroute", return_value=(0, 0)
        ):
            rep = route_pcb_astar(
                _sexp.parse_sexp(pcb_text),
                RoutingRules.from_sources(Path("d.kicad_pcb"), contract=contract),
                contract=contract,
            )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(rep["diff_priority_retry_pairs"], ["USB_B"])
        self.assertFalse(rep["diff_priority_retry_accepted"])
        self.assertEqual(len(rep["failed_connections"]), 1)
        self.assertEqual(rep["failed_connections"][0]["net"], "USB_B_N")


class TestV040PipelineDefaultsAndGuardrails(unittest.TestCase):
    def test_auto_strategy_locks_to_astar_on_4l_fine_pitch_or_diff(self) -> None:
        c_4l = validate_and_normalize_contract(
            {
                "project": "hs4l",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed"},
                "netclasses": {"USB_DIFF": ["D_P", "D_N"]},
                "routing": {"strategy": "auto"},
                "components": [],
            }
        )
        dummy_pcb = _sexp.parse_sexp('(kicad_pcb (version 20240108) (layers (0 "F.Cu" signal) (31 "B.Cu" signal)))')
        strat4, locked4 = run_pipeline._resolve_auto_routing_strategy("auto", c_4l, "jlcpcb-4l-highspeed", dummy_pcb)
        self.assertEqual(strat4, "astar")
        self.assertTrue(locked4)

        c_2l = validate_and_normalize_contract(
            {
                "project": "std2l",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 2},
                "fab": {"mode": "jlcpcb-2l"},
                "routing": {"strategy": "auto"},
                "components": [],
            }
        )
        strat2, locked2 = run_pipeline._resolve_auto_routing_strategy("auto", c_2l, "jlcpcb-2l", dummy_pcb)
        self.assertEqual(strat2, "auto")
        self.assertFalse(locked2)

    def test_fine_pitch_4l_fcu_pour_omitted_unless_forced_and_val_pour_001_warns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp_dir = Path(tmp) / "TestQFN.pretty"
            fp_dir.mkdir()
            (fp_dir / "QFN24_EP.kicad_mod").write_text(_qfn24_mod_text(), encoding="utf-8")

            raw = {
                "project": "fine_pour_test",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed"},
                "netclasses": {"POWER": ["+3V3", "GND"]},
                "pours": [
                    {"net": "GND", "layer": "F.Cu"},
                    {"net": "GND", "layer": "In1.Cu"},
                    {"net": "+3V3", "layer": "In2.Cu"},
                ],
                "components": [
                    {
                        "ref": "U1",
                        "value": "MCU",
                        "footprint": "TestQFN:QFN24_EP",
                        "x_mm": 30,
                        "y_mm": 20,
                        "pins": {"6": "GND", "18": "+3V3", "25": "GND"},
                    }
                ],
            }
            norm = validate_and_normalize_contract(raw)
            dv = run_deep_validation(norm, footprints_dirs=[fp_dir], symbols_dirs=[], no_kicad_lib=False)
            self.assertIn("VAL-POUR-001", [w["rule_id"] for w in dv["warnings"]])

            pcb_ast = build_kicad_pcb(norm, footprint_dirs=[fp_dir], no_kicad_lib=False)
            zone_layers = [str(_sexp.find_sub(z, "layer")[1]) for z in _sexp.find_all_sub(pcb_ast, "zone")]
            self.assertNotIn("F.Cu", zone_layers)
            self.assertIn("In1.Cu", zone_layers)
            self.assertIn("In2.Cu", zone_layers)

            # With force=true, F.Cu pour is emitted and VAL-POUR-001 is suppressed
            raw_forced = json.loads(json.dumps(raw))
            raw_forced["pours"][0]["force"] = True
            norm_forced = validate_and_normalize_contract(raw_forced)
            dv_forced = run_deep_validation(norm_forced, footprints_dirs=[fp_dir], symbols_dirs=[], no_kicad_lib=False)
            self.assertNotIn("VAL-POUR-001", [w["rule_id"] for w in dv_forced["warnings"]])
            pcb_forced = build_kicad_pcb(norm_forced, footprint_dirs=[fp_dir], no_kicad_lib=False)
            zone_layers_forced = [str(_sexp.find_sub(z, "layer")[1]) for z in _sexp.find_all_sub(pcb_forced, "zone")]
            self.assertIn("F.Cu", zone_layers_forced)

    def test_repair_suggestions_include_local_mm(self) -> None:
        suggestions = build_repair_suggestions(
            deep_validation=None,
            erc_report={"present": True, "error_count": 0, "warning_count": 0, "violations": []},
            drc_report={
                "present": True,
                "error_count": 1,
                "warning_count": 0,
                "unconnected_count": 0,
                "violations": [{"type": "clearance", "severity": "error", "description": "gap", "at_mm": [118.5, 85.0]}],
                "unconnected_items": [],
            },
            connectivity={"incomplete_nets": [], "unfilled_pour_zones": [], "same_layer_shorts": []},
            diy_errors=[],
            si_report=None,
            fab_mode="jlcpcb-4l-highspeed",
            board_origin_mm=[108.5, 65.0],
        )
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["at_mm"], [118.5, 85.0])
        self.assertEqual(suggestions[0]["local_mm"], [10.0, 20.0])

    def test_val_coord_ref_and_mech_guardrails(self) -> None:
        raw = {
            "project": "guardrails",
            "board": {"width_mm": 60, "height_mm": 40, "layers": 2, "center_on_sheet": True},
            "netclasses": {"LOGIC": ["SIG1"]},
            "components": [
                {
                    "ref": "1U-BAD",
                    "value": "R",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "x_mm": 20,
                    "y_mm": 20,
                    "pins": {"1": "SIG1", "2": "SIG1"},
                }
            ],
            "mounting_holes": [
                {"ref": "H1", "x_mm": 1.0, "y_mm": 1.0, "drill_mm": 3.2, "pad_mm": 5.0},
            ],
            "routes": [
                {"net": "SIG1", "layer": "F.Cu", "points_mm": [[10, 10], [80, 10]]},
            ],
        }
        norm = validate_and_normalize_contract(raw)
        dv = run_deep_validation(norm, no_kicad_lib=True)
        rule_ids = {e["rule_id"] for e in dv["errors"]}
        self.assertIn("VAL-REF-001", rule_ids)
        self.assertIn("VAL-MECH-001", rule_ids)
        self.assertIn("VAL-COORD-001", rule_ids)


if __name__ == "__main__":
    unittest.main()
