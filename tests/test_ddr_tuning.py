#!/usr/bin/env python3
"""Unit and integration tests for v0.7.1 Module 7.1D experimental DDR3 length-group tuning."""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp, audit_si_emc  # noqa: E402
from scripts._pipeline import build_review_bundle  # noqa: E402
from scripts._routing.common import RoutingRules, segment_to_segment_dist  # noqa: E402
from scripts._routing.ddr_tuning import (  # noqa: E402
    compute_tuning_targets,
    measure_group_lengths,
    tune_length_groups_on_pcb,
)
from scripts._scaffold.contract import validate_and_normalize_contract  # noqa: E402


def _make_ddr_byte_lane_pcb(
    net_specs: list[tuple[str, float, float]],
    *,
    width_mm: float = 0.15,
    guard_traces: list[tuple[str, float, float, float, float]] | None = None,
) -> str:
    """Build a synthetic 4-layer PCB with parallel horizontal DDR byte-lane traces on F.Cu."""
    all_nets = [name for name, _, _ in net_specs]
    for gnet, *_ in guard_traces or ():
        if gnet not in all_nets:
            all_nets.append(gnet)
    net_id_map = {n: i + 1 for i, n in enumerate(all_nets)}

    lines = [
        '(kicad_pcb (version 20240108) (generator "ddr_tuning_test")',
        '  (general (thickness 1.6))',
        '  (layers',
        '    (0 "F.Cu" signal)',
        '    (1 "In1.Cu" signal)',
        '    (2 "In2.Cu" signal)',
        '    (31 "B.Cu" signal)',
        '    (44 "Edge.Cuts" user)',
        '  )',
        '  (net 0 "")',
    ]
    for name, nid in net_id_map.items():
        lines.append(f'  (net {nid} "{name}")')
    lines.extend([
        '  (gr_rect (start 0 0) (end 80 80) (stroke (width 0.15) (type solid)) (layer "Edge.Cuts") (uuid "ec-1"))',
        '  (footprint "Host:U1" (layer "F.Cu") (at 10 10) (property "Reference" "U1")',
    ])
    for idx, (name, y_mm, _) in enumerate(net_specs, start=1):
        nid = net_id_map[name]
        lines.append(
            f'    (pad "{idx}" smd rect (at 0 {y_mm - 10.0:.3f}) (size 0.4 0.3) (layers "F.Cu" "F.Mask") (net {nid} "{name}"))'
        )
    lines.append('  )')
    lines.append('  (footprint "DDR3:U2" (layer "F.Cu") (at 50 10) (property "Reference" "U2")')
    for idx, (name, y_mm, length_mm) in enumerate(net_specs, start=1):
        nid = net_id_map[name]
        lines.append(
            f'    (pad "{idx}" smd rect (at {length_mm - 40.0:.3f} {y_mm - 10.0:.3f}) (size 0.4 0.3) (layers "F.Cu" "F.Mask") (net {nid} "{name}"))'
        )
    lines.append('  )')
    for name, y_mm, length_mm in net_specs:
        nid = net_id_map[name]
        x_end = 10.0 + length_mm
        lines.append(
            f'  (segment (start 10.0 {y_mm:.3f}) (end {x_end:.3f} {y_mm:.3f}) (width {width_mm:.3f}) (layer "F.Cu") (net {nid}) (uuid "seg-{name}"))'
        )
    for gidx, (gnet, x1, y1, x2, y2) in enumerate(guard_traces or (), start=1):
        nid = net_id_map[gnet]
        lines.append(
            f'  (segment (start {x1:.3f} {y1:.3f}) (end {x2:.3f} {y2:.3f}) (width {width_mm:.3f}) (layer "F.Cu") (net {nid}) (uuid "gseg-{gidx}"))'
        )
    lines.append(')')
    return "\n".join(lines) + "\n"


def _minimal_contract(length_groups: list[dict]) -> dict:
    return {
        "project": "ddr_byte0_test",
        "board": {"width_mm": 80, "height_mm": 80, "layers": 4, "center_on_sheet": False},
        "components": [],
        "length_groups": length_groups,
    }


class TestDdrTuning(unittest.TestCase):
    def test_schema_and_contract_normalization(self) -> None:
        schema = json.loads((RESOURCES_DIR / "contract.schema.json").read_text(encoding="utf-8"))
        self.assertIn("length_groups", schema["properties"])
        lg_raw = [{
            "name": "DDR3_BYTE0",
            "reference_net": "DDR_DQS0_P",
            "members": ["DDR_DQ0", "DDR_DQ1", "DDR_DQS0_P", "DDR_DQ0"],
            "tolerance_mm": 0.25,
            "min_amplitude_mm": 0.40,
            "package_delay_mm": {"DDR_DQ0": 1.25},
        }]
        norm = validate_and_normalize_contract(_minimal_contract(lg_raw))
        self.assertEqual(len(norm["length_groups"]), 1)
        g = norm["length_groups"][0]
        self.assertEqual(g["members"], ["DDR_DQ0", "DDR_DQ1", "DDR_DQS0_P"])
        self.assertEqual(g["package_delay_mm"]["DDR_DQ0"], 1.25)

        with self.assertRaises(ValueError):
            validate_and_normalize_contract(_minimal_contract(lg_raw + lg_raw))
        with self.assertRaises(ValueError):
            validate_and_normalize_contract(_minimal_contract([{
                "name": "BAD_TOL", "reference_net": "A", "members": ["A"], "tolerance_mm": 0,
            }]))
        with self.assertRaises(ValueError):
            validate_and_normalize_contract(_minimal_contract([{
                "name": "BAD_DELAY", "reference_net": "A", "members": ["A"], "package_delay_mm": {"A": -0.1},
            }]))

    def test_byte_lane_tuning_with_package_delay_3w_and_si001(self) -> None:
        width = 0.15
        # 10 traces spaced 5.0 mm apart so every byte-lane net has ample room for 3W-cleared trombones.
        net_specs = [
            ("DDR_DQ0", 8.0, 26.0),
            ("DDR_DQ1", 13.0, 27.5),
            ("DDR_DQ2", 18.0, 28.0),
            ("DDR_DQ3", 23.0, 26.5),
            ("DDR_DQ4", 28.0, 29.0),
            ("DDR_DQ5", 33.0, 27.0),
            ("DDR_DQ6", 38.0, 28.2),
            ("DDR_DQ7", 43.0, 29.4),
            ("DDR_DM0", 48.0, 26.8),
            ("DDR_DQS0_P", 53.0, 30.0),
        ]
        group = {
            "name": "DDR3_BYTE0",
            "reference_net": "DDR_DQS0_P",
            "members": [n for n, _, _ in net_specs],
            "tolerance_mm": 0.25,
            "min_amplitude_mm": 0.40,
            "package_delay_mm": {
                "DDR_DQ0": 1.2,
                "DDR_DQ3": 0.8,
                "DDR_DQS0_P": 0.5,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "ddr_lane.kicad_pcb"
            pcb_path.write_text(_make_ddr_byte_lane_pcb(net_specs, width_mm=width), encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            contract = validate_and_normalize_contract(_minimal_contract([group]))
            rules = RoutingRules.from_sources(pcb_path, contract=contract)

            before = measure_group_lengths(pcb_root, group)
            self.assertAlmostEqual(before["DDR_DQS0_P"], 30.5, places=2)
            self.assertAlmostEqual(before["DDR_DQ0"], 27.2, places=2)
            targets = compute_tuning_targets(before, "DDR_DQS0_P", tolerance_mm=0.25)
            self.assertIn("DDR_DQ0", targets)

            res = tune_length_groups_on_pcb(pcb_root, rules, contract)
            self.assertGreater(res["segments_modified"], 0)
            self.assertEqual(res["blocked_nets"], [])

            data = audit_si_emc.extract_board_data(pcb_root)
            si_lg = audit_si_emc.evaluate_length_groups(data, [group])
            self.assertTrue(si_lg["all_within_limit"], msg=f"DDR tuning report: {res}")
            self.assertLessEqual(si_lg["groups"][0]["skew_mm"], 0.25)

            acute = audit_si_emc.check_acute_bends(data["segments"], arcs=data["arcs"])
            self.assertEqual(acute, [], msg=f"Unexpected SI-001 acute/90deg bends: {acute}")

            # Verify >= 3W edge-to-edge clearance between distinct nets.
            segs = data["segments"]
            min_gap = 999.0
            for i in range(len(segs)):
                for j in range(i + 1, len(segs)):
                    if segs[i]["net"] == segs[j]["net"] or segs[i]["layer"] != segs[j]["layer"]:
                        continue
                    c2c = segment_to_segment_dist(
                        segs[i]["start"], segs[i]["end"], segs[j]["start"], segs[j]["end"]
                    )
                    gap = c2c - 0.5 * (segs[i]["width"] + segs[j]["width"])
                    min_gap = min(min_gap, gap)
            self.assertGreaterEqual(min_gap, 3.0 * width - 1e-4)

            bundle = build_review_bundle(
                contract=contract,
                eff_contract=contract,
                fab_mode="jlcpcb-4l-highspeed",
                files={},
                previews={},
                stages={"routing": {"strategy": "astar", "ddr_tuning": res}},
                iron_laws={},
                connectivity=None,
                si_report=audit_si_emc_like_report(si_lg),
                exports_manifest=None,
                repair_suggestions=[],
                stage_timings_s={},
                elapsed_sec=0.1,
            )
            self.assertEqual(bundle["routing_summary"]["ddr_tuning"]["segments_modified"], res["segments_modified"])
            self.assertTrue(bundle["si_emc_summary"]["length_groups"]["all_within_limit"])

    def test_congested_blocked_net_keeps_original_trace_and_reports_remaining(self) -> None:
        width = 0.15
        net_specs = [
            ("DDR_SHORT", 20.0, 20.0),
            ("DDR_DQS0_P", 40.0, 25.0),
        ]
        # Foreign guard traces sit 0.55 mm away (< 3W + width = 0.60 mm + lobe amplitude), blocking meanders.
        guards = [
            ("GUARD_TOP", 10.0, 19.35, 30.0, 19.35),
            ("GUARD_BOT", 10.0, 20.65, 30.0, 20.65),
        ]
        group = {
            "name": "DDR3_BLOCKED",
            "reference_net": "DDR_DQS0_P",
            "members": ["DDR_SHORT", "DDR_DQS0_P"],
            "tolerance_mm": 0.25,
            "min_amplitude_mm": 0.40,
        }
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "blocked.kicad_pcb"
            pcb_path.write_text(_make_ddr_byte_lane_pcb(net_specs, width_mm=width, guard_traces=guards), encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            before_segs = [
                s for s in audit_si_emc.extract_board_data(pcb_root)["segments"] if s["net"] == "DDR_SHORT"
            ]
            contract = validate_and_normalize_contract(_minimal_contract([group]))
            rules = RoutingRules.from_sources(pcb_path, contract=contract)

            res = tune_length_groups_on_pcb(pcb_root, rules, contract)
            self.assertEqual(res["segments_modified"], 0)
            self.assertIn("DDR_SHORT", res["blocked_nets"])
            detail = res["groups"][0]["tuning"]["DDR_SHORT"]
            self.assertEqual(detail["status"], "blocked")
            self.assertGreater(detail["remaining_mm"], 4.5)

            after_segs = [
                s for s in audit_si_emc.extract_board_data(pcb_root)["segments"] if s["net"] == "DDR_SHORT"
            ]
            self.assertEqual(len(after_segs), len(before_segs))
            self.assertEqual(after_segs[0]["start"], before_segs[0]["start"])
            self.assertEqual(after_segs[0]["end"], before_segs[0]["end"])

    def test_meander_bulges_away_from_close_parallel_bus_neighbor_with_3w_on_open_side(self) -> None:
        width = 0.15
        net_specs = [
            ("DDR_SHORT", 20.0, 20.0),
            ("DDR_DQS0_P", 40.0, 25.0),
        ]
        # BUS_ADJ sits 0.40 mm south (< 3W + width = 0.60 mm); GUARD_TOP sits 3.0 mm north (open side).
        guards = [
            ("BUS_ADJ", 10.0, 20.40, 30.0, 20.40),
            ("GUARD_TOP", 10.0, 17.0, 30.0, 17.0),
        ]
        group = {
            "name": "DDR3_BUS_ADJ",
            "reference_net": "DDR_DQS0_P",
            "members": ["DDR_SHORT", "DDR_DQS0_P"],
            "tolerance_mm": 0.25,
            "min_amplitude_mm": 0.40,
        }
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "bus_adj.kicad_pcb"
            pcb_path.write_text(_make_ddr_byte_lane_pcb(net_specs, width_mm=width, guard_traces=guards), encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            contract = validate_and_normalize_contract(_minimal_contract([group]))
            rules = RoutingRules.from_sources(pcb_path, contract=contract)

            res = tune_length_groups_on_pcb(pcb_root, rules, contract)
            self.assertGreater(res["segments_modified"], 0)
            self.assertEqual(res["blocked_nets"], [])

            data = audit_si_emc.extract_board_data(pcb_root)
            si_lg = audit_si_emc.evaluate_length_groups(data, [group])
            self.assertTrue(si_lg["all_within_limit"], msg=f"DDR tuning report: {res}")
            self.assertLessEqual(si_lg["groups"][0]["skew_mm"], 0.25)

            short_segs = [s for s in data["segments"] if s["net"] == "DDR_SHORT"]
            # Must bulge North (y < 20.0), never closer than 0.40 mm to BUS_ADJ (y = 20.40).
            self.assertTrue(any(min(s["start"][1], s["end"][1]) < 19.5 for s in short_segs))
            need_c2c = width + 3.0 * width
            for s in short_segs:
                d_adj = segment_to_segment_dist(s["start"], s["end"], (10.0, 20.40), (30.0, 20.40))
                self.assertGreaterEqual(d_adj, 0.40 - 1e-4)
                if s["start"][1] < 19.95 and s["end"][1] < 19.95:
                    self.assertGreaterEqual(d_adj, need_c2c - 1e-4)
                d_top = segment_to_segment_dist(s["start"], s["end"], (10.0, 17.0), (30.0, 17.0))
                self.assertGreaterEqual(d_top, need_c2c - 1e-4)

    def test_chamfered_trombone_train_matches_large_delta_in_tight_channel(self) -> None:
        width = 0.15
        net_specs = [
            ("DDR_SHORT", 20.0, 20.0),
            ("DDR_DQS0_P", 40.0, 27.5),
        ]
        # Parallel neighbors at +/- 1.55 mm (with base_clearance=0.20, 3W leaves 0.95 mm) block single-U trombone (~1.3 mm)
        # while the multi-lobe chamfered trombone train clears 0.886 mm excursion and matches +7.5 mm.
        guards = [
            ("GUARD_TOP", 10.0, 18.45, 30.0, 18.45),
            ("GUARD_BOT", 10.0, 21.55, 30.0, 21.55),
        ]
        group = {
            "name": "DDR3_TRAIN",
            "reference_net": "DDR_DQS0_P",
            "members": ["DDR_SHORT", "DDR_DQS0_P"],
            "tolerance_mm": 0.25,
            "min_amplitude_mm": 0.40,
        }
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "train.kicad_pcb"
            pcb_path.write_text(_make_ddr_byte_lane_pcb(net_specs, width_mm=width, guard_traces=guards), encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            contract = validate_and_normalize_contract(_minimal_contract([group]))
            rules = RoutingRules.from_sources(pcb_path, contract=contract)

            res = tune_length_groups_on_pcb(pcb_root, rules, contract)
            self.assertEqual(res["blocked_nets"], [], msg=res)
            data = audit_si_emc.extract_board_data(pcb_root)
            si_lg = audit_si_emc.evaluate_length_groups(data, [group])
            self.assertTrue(si_lg["all_within_limit"], msg=f"DDR tuning report: {res}")
            self.assertLessEqual(si_lg["groups"][0]["skew_mm"], 0.25)

            acute = audit_si_emc.check_acute_bends(
                data["segments"], data.get("arcs"), pro_netclasses={"DDR_SHORT": {"HS_CLK"}, "DDR_DQS0_P": {"HS_CLK"}},
            )
            self.assertEqual(acute, [], msg=acute)
            need_c2c = width + 3.0 * width
            for s in data["segments"]:
                if s["net"] == "DDR_SHORT":
                    self.assertGreaterEqual(segment_to_segment_dist(s["start"], s["end"], (10.0, 18.45), (30.0, 18.45)), need_c2c - 1e-4)
                    self.assertGreaterEqual(segment_to_segment_dist(s["start"], s["end"], (10.0, 21.55), (30.0, 21.55)), need_c2c - 1e-4)

    def test_skips_unconnected_multi_island_net(self) -> None:
        net_specs = [
            ("DDR_CONN", 20.0, 36.0),
            ("DDR_OPEN", 26.0, 40.0),
            ("DDR_DQS0_P", 32.0, 40.0),
        ]
        group = {
            "name": "DDR3_SKIP_OPEN",
            "reference_net": "DDR_DQS0_P",
            "members": ["DDR_CONN", "DDR_OPEN", "DDR_DQS0_P"],
            "tolerance_mm": 0.25,
            "min_amplitude_mm": 0.40,
        }
        with tempfile.TemporaryDirectory() as tmp:
            pcb_text = _make_ddr_byte_lane_pcb(net_specs, width_mm=0.15)
            pcb_text = pcb_text.replace(
                '(segment (start 10.0 26.000) (end 50.000 26.000)',
                '(segment (start 10.0 26.000) (end 20.000 26.000)',
            )
            pcb_path = Path(tmp) / "skip_open.kicad_pcb"
            pcb_path.write_text(pcb_text, encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            contract = validate_and_normalize_contract(_minimal_contract([group]))
            rules = RoutingRules.from_sources(pcb_path, contract=contract)

            res = tune_length_groups_on_pcb(pcb_root, rules, contract)
            data = audit_si_emc.extract_board_data(pcb_root)
            open_segs = [s for s in data["segments"] if s["net"] == "DDR_OPEN"]
            self.assertEqual(len(open_segs), 1)
            self.assertAlmostEqual(open_segs[0]["end"][0], 20.0, places=3)
            self.assertNotIn("DDR_OPEN", res["groups"][0]["tuning"])
            self.assertIn("DDR_CONN", res["tuned_nets"])

    def test_ddr_tuning_ast_length_and_stdlib_only(self) -> None:
        mod_path = SCRIPTS_DIR / "_routing" / "ddr_tuning.py"
        src = mod_path.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                length = node.end_lineno - node.lineno + 1
                self.assertLessEqual(length, 120, msg=f"{node.name} is {length} lines (> 120)")
        local_modules = {p.stem for p in SCRIPTS_DIR.glob("*.py")} | {
            p.name for p in SCRIPTS_DIR.iterdir() if p.is_dir() and not p.name.startswith("__")
        }
        stdlib = sys.stdlib_module_names
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    self.assertTrue(top in stdlib or top in local_modules, msg=f"Non-stdlib import: {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".")[0]
                self.assertTrue(top in stdlib or top in local_modules, msg=f"Non-stdlib import: {node.module}")


def audit_si_emc_like_report(si_lg: dict) -> dict:
    return {"summary": {}, "findings": {}, "length_groups": si_lg}


if __name__ == "__main__":
    unittest.main()
