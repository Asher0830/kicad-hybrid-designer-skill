#!/usr/bin/env python3
"""Unit and live KiCad 10 tests for v0.7.1 Module 7.1F layer-aware power routing & parallel vias."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _kicad_env, _sexp, audit_si_emc, calc_impedance  # noqa: E402
from scripts._pipeline.power_integrity import check_power_copper_necking  # noqa: E402
from scripts._routing.astar import BoardRouter, route_pcb_astar  # noqa: E402
from scripts._routing.common import RoutingRules  # noqa: E402
from scripts._scaffold.generators import build_kicad_pro  # noqa: E402


def _make_6l_power_pcb(
    *,
    block_outer_bcu: bool = False,
    add_inner_congested: bool = False,
    extra_segs: list[str] | None = None,
    extra_vias: list[str] | None = None,
    via_drill_mm: float = 0.20,
    via_size_mm: float = 0.45,
) -> str:
    lines = [
        '(kicad_pcb (version 20240108) (generator "pwr_v071_test")',
        '  (general (thickness 1.6))',
        '  (layers',
        '    (0 "F.Cu" signal)',
        '    (1 "In1.Cu" signal)',
        '    (2 "In2.Cu" signal)',
        '    (3 "In3.Cu" signal)',
        '    (4 "In4.Cu" signal)',
        '    (31 "B.Cu" signal)',
        '    (44 "Edge.Cuts" user)',
        '  )',
        '  (net 0 "")',
        '  (net 1 "+5V")',
        '  (net 2 "GND")',
        '  (net 3 "SIG_BLK")',
        '  (gr_rect (start 0 0) (end 60 40) (stroke (width 0.15) (type solid)) (layer "Edge.Cuts") (uuid "ec-1"))',
        '  (footprint "Test:U1" (layer "F.Cu") (at 10 20) (property "Reference" "U1")',
        '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu" "F.Mask") (net 1 "+5V"))',
        '  )',
        '  (footprint "Test:U2" (layer "F.Cu") (at 40 20) (property "Reference" "U2")',
        '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu" "F.Mask") (net 1 "+5V"))',
        '  )',
        '  (segment (start 10 15) (end 40 15) (width 0.25) (layer "F.Cu") (net 3) (uuid "f-blk1"))',
        '  (segment (start 10 25) (end 40 25) (width 0.25) (layer "F.Cu") (net 3) (uuid "f-blk2"))',
        '  (segment (start 15 15) (end 15 25) (width 0.25) (layer "F.Cu") (net 3) (uuid "f-blk3"))',
    ]
    if block_outer_bcu:
        lines.append('  (segment (start 20 1.0) (end 20 39.0) (width 0.4) (layer "B.Cu") (net 3) (uuid "b-blk"))')
    if add_inner_congested:
        lines.append('  (segment (start 10 19.35) (end 40 19.35) (width 0.2) (layer "In2.Cu") (net 3) (uuid "i2-blk1"))')
        lines.append('  (segment (start 10 20.65) (end 40 20.65) (width 0.2) (layer "In2.Cu") (net 3) (uuid "i2-blk2"))')
    # Solid inner GND plane so only +5V is routed without planes.
    lines.extend([
        '  (zone (net 2) (net_name "GND") (layer "In1.Cu") (uuid "z-gnd") (min_thickness 0.15)',
        '    (polygon (pts (xy 0.5 0.5) (xy 59.5 0.5) (xy 59.5 39.5) (xy 0.5 39.5)))',
        '  )',
    ])
    for s in extra_segs or ():
        lines.append(s)
    for v in extra_vias or ():
        lines.append(v)
    lines.append(')')
    return "\n".join(lines) + "\n"


def _sample_6l_contract() -> dict:
    return {
        "project": "pwr_v071_demo",
        "project_stem": "pwr_v071_demo",
        "board": {"width_mm": 60, "height_mm": 40, "layers": 6, "thickness_mm": 1.6},
        "fab": {
            "mode": "jlcpcb-6l-highspeed",
            "stackup": "jlc-6l-3313",
            "copper_oz": 1.0,
            "temp_rise_c": 20.0,
            "power_current_a": 1.2,
            "rail_currents_a": {"+5V": 1.0, "+3V3": 0.5, "+1V0": 0.8},
        },
        "netclasses": {"POWER": ["+5V", "+3V3", "+1V0", "GND"]},
        "net_to_class": {"+5V": "POWER", "+3V3": "POWER", "+1V0": "POWER", "GND": "POWER"},
        "routing": {"via": {"size_mm": 0.45, "drill_mm": 0.20}},
    }


class TestPowerRoutingV071(unittest.TestCase):
    def test_compute_rail_power_widths_and_pro_kicad10_drc(self) -> None:
        contract = _sample_6l_contract()
        fab_rules = calc_impedance.compute_fab_rules(contract)
        prw = fab_rules["power_rail_widths"]
        self.assertIn("+5V", prw)
        self.assertIn("+3V3", prw)
        self.assertAlmostEqual(prw["+5V"]["inner_oz"], 0.5)
        self.assertAlmostEqual(prw["+5V"]["inner_width_mm"], 1.026, delta=0.05)
        self.assertAlmostEqual(prw["+3V3"]["inner_width_mm"], 0.394, delta=0.03)
        self.assertGreater(prw["+5V"]["inner_width_mm"], prw["+5V"]["outer_width_mm"])

        pro_data = build_kicad_pro(contract, fab_rules=fab_rules)
        self.assertIn("kicad_hybrid_designer", pro_data)
        self.assertEqual(pro_data["kicad_hybrid_designer"]["power_rail_widths"]["+5V"]["current_a"], 1.0)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            pcb_path = tmp_p / "pwr_v071_demo.kicad_pcb"
            pro_path = tmp_p / "pwr_v071_demo.kicad_pro"
            pcb_path.write_text(_make_6l_power_pcb(), encoding="utf-8")
            pro_path.write_text(json.dumps(pro_data, indent=2) + "\n", encoding="utf-8")
            rules = RoutingRules.from_sources(pcb_path, pro_path=pro_path)
            self.assertAlmostEqual(rules.power_track_width_mm("+5V", "In2.Cu"), prw["+5V"]["inner_width_mm"], places=3)
            self.assertAlmostEqual(rules.rail_current_a("+5V") or 0.0, 1.0, places=3)
            self.assertAlmostEqual(rules.power_temp_rise_c(), 20.0, places=3)

            cli = _kicad_env.find_kicad_cli()
            if cli:
                drc_out = tmp_p / "drc.json"
                kcfg = tmp_p / "kicad_cfg"
                kcfg.mkdir(parents=True, exist_ok=True)
                env = os.environ.copy()
                env["APPDATA"] = str(kcfg)
                env["LOCALAPPDATA"] = str(kcfg)
                env["KICAD_CONFIG_HOME"] = str(kcfg)
                env["XDG_CONFIG_HOME"] = str(kcfg)
                proc = subprocess.run(
                    [cli, "pcb", "drc", "--format", "json", "-o", str(drc_out), str(pcb_path)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, env=env,
                )
                filtered_stderr = "\n".join(
                    line for line in proc.stderr.splitlines()
                    if "hkcu\\software\\kicad-cli" not in line.lower() and "registry key" not in line.lower()
                )
                self.assertEqual(proc.returncode, 0, msg=f"kicad-cli stderr={proc.stderr} stdout={proc.stdout}")
                self.assertTrue(drc_out.is_file(), msg="kicad-cli did not emit drc.json")
                json.loads(drc_out.read_text(encoding="utf-8"))
                self.assertNotIn("error", filtered_stderr.lower())
                self.assertNotIn("warning", filtered_stderr.lower())

    def test_widen_inner_power_trunks_uncongested_congested_and_short(self) -> None:
        contract = _sample_6l_contract()
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "widen.kicad_pcb"
            pcb_path.write_text(_make_6l_power_pcb(), encoding="utf-8")
            pro_path = Path(tmp) / "widen.kicad_pro"
            pro_path.write_text(json.dumps(build_kicad_pro(contract, fab_rules=calc_impedance.compute_fab_rules(contract))), encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            rules = RoutingRules.from_sources(pcb_path, pro_path=pro_path, contract=contract)

            # Long uncongested inner +5V run -> widened to >= 1.026 mm.
            router = BoardRouter(pcb_root, rules, contract=contract, power_widening=True)
            router.commit_polyline("+5V", "In2.Cu", [(10.0, 10.0), (28.0, 10.0)], 0.35, role="power")
            # Short neckdown (<= 2.8 mm) -> untouched.
            router.commit_polyline("+5V", "In2.Cu", [(50.0, 5.0), (52.0, 5.0)], 0.35, role="power")
            w_res = router.widen_inner_power_trunks()
            self.assertEqual(w_res["widened_segments"], 1)
            long_s = [s for s in router.new_segments if s["start"] == (10.0, 10.0)][0]
            short_s = [s for s in router.new_segments if s["start"] == (50.0, 5.0)][0]
            self.assertGreaterEqual(long_s["width_mm"], 1.026)
            self.assertAlmostEqual(short_s["width_mm"], 0.35, places=3)

            # Congested inner run -> untouched and counted.
            pcb_c = Path(tmp) / "widen_c.kicad_pcb"
            pcb_c.write_text(_make_6l_power_pcb(add_inner_congested=True), encoding="utf-8")
            router_c = BoardRouter(_sexp.parse_sexp(pcb_c.read_text(encoding="utf-8")), rules, contract=contract, power_widening=True)
            router_c.commit_polyline("+5V", "In2.Cu", [(12.0, 20.0), (35.0, 20.0)], 0.35, role="power")
            w_res_c = router_c.widen_inner_power_trunks()
            self.assertEqual(w_res_c["widened_segments"], 0)
            self.assertEqual(w_res_c["skipped_congested"], 1)

            # Disabled with power_widening=False.
            router_off = BoardRouter(_sexp.parse_sexp(pcb_path.read_text(encoding="utf-8")), rules, contract=contract, power_widening=False)
            router_off.commit_polyline("+5V", "In2.Cu", [(10.0, 10.0), (28.0, 10.0)], 0.35, role="power")
            w_res_off = router_off.widen_inner_power_trunks()
            self.assertEqual(w_res_off["widened_segments"], 0)

    def test_parallel_power_vias_and_bga_skip(self) -> None:
        contract = _sample_6l_contract()
        with tempfile.TemporaryDirectory() as tmp:
            pcb_path = Path(tmp) / "vias.kicad_pcb"
            pcb_path.write_text(_make_6l_power_pcb(), encoding="utf-8")
            pro_path = Path(tmp) / "vias.kicad_pro"
            pro_path.write_text(json.dumps(build_kicad_pro(contract, fab_rules=calc_impedance.compute_fab_rules(contract))), encoding="utf-8")
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            rules = RoutingRules.from_sources(pcb_path, pro_path=pro_path, contract=contract)

            # Non-BGA 0.20 mm via on +5V (0.82 A < 1.00 A) -> adds 1 parallel via cleanly with SI-001 = 0.
            router = BoardRouter(pcb_root, rules, contract=contract, power_widening=True)
            router.commit_polyline("+5V", "F.Cu", [(10.0, 20.0), (14.0, 20.0)], 0.35, vias=[(14.0, 20.0)], role="power")
            router.commit_polyline("+5V", "In2.Cu", [(14.0, 20.0), (30.0, 20.0)], 0.35, role="power")
            # Second under-capacity via inside a BGA bbox -> skipped and recorded.
            router.bga_bboxes.append((44.0, 28.0, 56.0, 38.0))
            router.commit_polyline("+5V", "F.Cu", [(46.0, 32.0), (50.0, 32.0)], 0.35, vias=[(50.0, 32.0)], role="power")
            router.commit_polyline("+5V", "In2.Cu", [(50.0, 32.0), (58.0, 32.0)], 0.35, role="power")

            pv_res = router.stitch_parallel_power_vias()
            self.assertEqual(pv_res["added_vias"], 1)
            self.assertEqual(len(pv_res["skipped_bga"]), 1)
            router.emit_to_pcb_ast()

            data = audit_si_emc.extract_board_data(pcb_root)
            acute = audit_si_emc.check_acute_bends(data["segments"], arcs=data["arcs"])
            self.assertEqual(acute, [], msg=f"Unexpected SI-001 findings: {acute}")
            pi = check_power_copper_necking(
                data,
                params={
                    "rail_currents_a": {"+5V": 1.0},
                    "power_current_a": 1.0,
                    "temp_rise_c": 20.0,
                    "copper_oz": 1.0,
                    "inner_copper_oz": 0.5,
                    "max_neckdown_len_mm": 3.0,
                },
            )
            # Only the skipped-BGA cluster should still report via_capacity; the stitched cluster at (14,20) is resolved.
            stitched_via_warns = [
                f for f in pi["findings"]
                if f.get("kind") == "via_capacity" and f.get("at_mm", [99, 99])[0] < 20.0
            ]
            self.assertEqual(stitched_via_warns, [], msg=f"Stitched via still warned: {stitched_via_warns}")

    def test_outer_layer_bias_and_inner_fallback(self) -> None:
        contract = _sample_6l_contract()
        with tempfile.TemporaryDirectory() as tmp:
            pcb_open = Path(tmp) / "open.kicad_pcb"
            pcb_open.write_text(_make_6l_power_pcb(block_outer_bcu=False), encoding="utf-8")
            pro_path = Path(tmp) / "open.kicad_pro"
            pro_path.write_text(json.dumps(build_kicad_pro(contract, fab_rules=calc_impedance.compute_fab_rules(contract))), encoding="utf-8")
            rules_open = RoutingRules.from_sources(pcb_open, pro_path=pro_path, contract=contract)
            root_open = _sexp.parse_sexp(pcb_open.read_text(encoding="utf-8"))
            rep_open = route_pcb_astar(root_open, rules_open, contract=contract, power_widening=True)
            self.assertEqual(rep_open["status"], "passed")
            segs_open = [s for s in audit_si_emc.extract_board_data(root_open)["segments"] if s["net"] == "+5V"]
            # With B.Cu open, +5V should prefer B.Cu over In2.Cu.
            self.assertTrue(any(s["layer"] == "B.Cu" for s in segs_open), msg=f"Expected B.Cu, got {segs_open}")
            self.assertFalse(any(s["layer"] == "In2.Cu" for s in segs_open), msg=f"Unexpected In2.Cu: {segs_open}")

            # With B.Cu blocked, +5V falls back cleanly to an inner layer (and passes).
            pcb_blk = Path(tmp) / "blk.kicad_pcb"
            pcb_blk.write_text(_make_6l_power_pcb(block_outer_bcu=True), encoding="utf-8")
            root_blk = _sexp.parse_sexp(pcb_blk.read_text(encoding="utf-8"))
            rules_blk = RoutingRules.from_sources(pcb_blk, pro_path=pro_path, contract=contract)
            rep_blk = route_pcb_astar(root_blk, rules_blk, contract=contract, power_widening=True)
            self.assertEqual(rep_blk["status"], "passed")

    def test_new_power_helpers_ast_max_120_lines(self) -> None:
        targets = {
            SCRIPTS_DIR / "calc_impedance.py": {"compute_rail_power_widths", "update_kicad_pro_power_rail_widths"},
            SCRIPTS_DIR / "_routing" / "common.py": {"power_track_width_mm", "rail_current_a", "power_temp_rise_c"},
            SCRIPTS_DIR / "_routing" / "astar.py": {
                "_point_in_same_net_pour",
                "_seg_in_bga_or_courtyard",
                "_inner_power_long_seg_indices",
                "widen_inner_power_trunks",
                "_find_parallel_via_spot",
                "stitch_parallel_power_vias",
            },
            SCRIPTS_DIR / "run_pipeline.py": {"_stage_route", "_stage_refill_and_recover", "_execute_hybrid_fallback"},
        }
        for path, names in targets.items():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            found = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
                    found.add(node.name)
                    length = node.end_lineno - node.lineno + 1
                    self.assertLessEqual(length, 120, msg=f"{path.name}:{node.name} is {length} lines (> 120)")
            self.assertEqual(found, names, msg=f"Missing functions in {path}: {names - found}")


if __name__ == "__main__":
    unittest.main()
