#!/usr/bin/env python3
"""Unit, geometry, CLI, contract & pipeline tests for lightweight PI-001 power integrity checks."""

from __future__ import annotations

import ast
import json
import math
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

from scripts import audit_si_emc, calc_impedance, run_pipeline  # noqa: E402
from scripts._pipeline import power_integrity as pi  # noqa: E402
from scripts._scaffold import validate_and_normalize_contract  # noqa: E402


def _run_audit(pcb: Path, extra_args: list[str]) -> tuple[subprocess.CompletedProcess[str], dict | None]:
    out_json = pcb.with_suffix(".audit.json")
    cmd = [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--out-json", str(out_json), *extra_args]
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
    data = json.loads(out_json.read_text(encoding="utf-8")) if out_json.is_file() else None
    return proc, data


def _rect_poly(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


class TestPowerIntegrityMath(unittest.TestCase):
    def test_ipc2221_parity_inverses_and_via_ampacity(self) -> None:
        for internal in (False, True):
            for cur, dt, oz in ((1.0, 10.0, 0.5), (1.5, 20.0, 1.0), (3.0, 20.0, 1.0), (5.0, 30.0, 2.0)):
                w_pi = pi.ipc2221_required_width_mm(cur, dt, oz, internal=internal)
                w_ci = calc_impedance.ipc2221_width_mm(cur, dt, oz, internal=internal)
                self.assertAlmostEqual(w_pi, w_ci, places=9)
                self.assertAlmostEqual(pi.ipc2221_max_current_a(w_pi, dt, oz, internal=internal), cur, places=7)
                self.assertAlmostEqual(pi.ipc2221_temp_rise_c(cur, w_pi, oz, internal=internal), dt, places=6)

        j = pi.dc_current_density_a_mm2(3.0, 1.0, 1.0)
        self.assertAlmostEqual(j, 3.0 / 0.035, places=4)
        r_mohm = pi.dc_resistance_mohm(10.0, 1.0, 1.0, temp_c=20.0)
        self.assertAlmostEqual(r_mohm, 1000.0 * 1.68e-5 * 10.0 / 0.035, places=4)
        self.assertGreater(pi.dc_resistance_mohm(10.0, 1.0, 1.0, temp_c=65.0), r_mohm)

        area_03 = pi.via_barrel_area_mm2(0.3, 0.025)
        self.assertAlmostEqual(area_03, math.pi * 0.275 * 0.025, places=6)
        i_03 = pi.via_max_current_a(0.3, 20.0, 0.025)
        self.assertTrue(1.05 <= i_03 <= 1.25, f"Unexpected 0.3mm via ampacity: {i_03}")
        self.assertLess(pi.via_max_current_a(0.2, 20.0), i_03)
        self.assertGreater(pi.via_max_current_a(0.4, 20.0), i_03)

    def test_calc_impedance_summary_includes_current_density_fields(self) -> None:
        summary = calc_impedance.compute_impedance_summary(stackup="jlc-4l-2116", current_a=2.0, temp_rise_c=20.0, copper_oz=1.0)
        pwr = summary["ipc2221_power"]
        self.assertEqual(pwr["inner_copper_oz"], 0.5)
        self.assertGreater(pwr["internal_width_inner_oz_mm"], pwr["internal_width_mm"])
        self.assertGreater(pwr["external_current_density_a_mm2"], 0.0)
        self.assertGreater(pwr["internal_current_density_a_mm2"], 0.0)
        self.assertGreater(pwr["internal_current_density_inner_oz_a_mm2"], 0.0)

    def test_power_integrity_functions_max_120_lines(self) -> None:
        p = SCRIPTS_DIR / "_pipeline" / "power_integrity.py"
        tree = ast.parse(p.read_text(encoding="utf-8"))
        violations = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                lines = (node.end_lineno or node.lineno) - node.lineno + 1
                if lines > 120:
                    violations.append(f"{node.name}={lines}")
        self.assertEqual(violations, [], msg=f"Functions exceeding 120 lines: {violations}")


class TestTraceNeckingChecks(unittest.TestCase):
    def test_wide_trunk_passes_and_chamfered_narrow_run_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "trace.kicad_pcb"
            # Wide 1.8 mm trunk on +5V passes 3 A (1 oz outer requires ~1.37 mm at +20C)
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+5V") (net 2 "GND")\n'
                '  (segment (start 0 0) (end 20 0) (width 1.8) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc, rep = _run_audit(pcb, ["--power-current-a", "3.0", "--strict-warnings"])
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            assert rep is not None
            self.assertEqual(rep["summary"]["power_copper_necking"], 0)
            rail = rep["power_integrity"]["rails"][0]
            self.assertEqual(rail["net"], "+5V")
            self.assertEqual(rail["status"], "ok")
            self.assertAlmostEqual(rail["peak_current_density_a_mm2"], round(3.0 / (1.8 * 0.035), 1), places=1)

            # Multi-segment 45-deg chamfered 0.3 mm run totaling ~12 mm
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+5V")\n'
                '  (segment (start 0 0) (end 5 0) (width 0.3) (layer "F.Cu") (net 1))\n'
                '  (segment (start 5 0) (end 7 2) (width 0.3) (layer "F.Cu") (net 1))\n'
                '  (segment (start 7 2) (end 11.17 2) (width 0.3) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc2, rep2 = _run_audit(pcb, ["--power-current-a", "3.0", "--strict-warnings"])
            self.assertEqual(proc2.returncode, 1)
            assert rep2 is not None
            hits = rep2["findings"]["power_copper_necking"]
            self.assertEqual(len(hits), 1)
            h = hits[0]
            self.assertEqual(h["kind"], "trace_neck")
            self.assertAlmostEqual(h["min_width_mm"], 0.3, places=3)
            self.assertAlmostEqual(h["neck_length_mm"], 5.0 + math.hypot(2.0, 2.0) + 4.17, places=1)
            self.assertGreater(h["current_density_a_mm2"], 250.0)
            self.assertGreater(h["est_temp_rise_c"], 20.0)
            self.assertGreater(h["est_ir_drop_mv"], 0.0)

    def test_pad_escape_exempted_while_mid_trunk_constriction_caught(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "neck_exempt.kicad_pcb"
            # Short 2.0 mm x 0.25 mm escape touching U1 pad at (0,0) -> exempted (at 1.5 A, J=171? Wait 1.5/(0.25*0.035)=171 but cur_a < 2.0 so exempted completely)
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+3V3")\n'
                '  (footprint "Pkg:QFN" (layer "F.Cu") (at 0 0 0)\n'
                '    (property "Reference" "U1") (property "Value" "IC")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "+3V3"))\n'
                '  )\n'
                '  (segment (start 0 0) (end 2.0 0) (width 0.25) (layer "F.Cu") (net 1))\n'
                '  (segment (start 2.0 0) (end 12.0 0) (width 1.2) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc, rep = _run_audit(pcb, ["--power-current-a", "1.5", "--strict-warnings"])
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            assert rep is not None
            self.assertEqual(rep["summary"]["warning_count"], 0)

            # Mid-trunk 2.0 mm x 0.25 mm constriction NOT touching any pad -> caught!
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+3V3")\n'
                '  (segment (start 0 0) (end 5 0) (width 1.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 5 0) (end 7 0) (width 0.25) (layer "F.Cu") (net 1))\n'
                '  (segment (start 7 0) (end 12 0) (width 1.2) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc2, rep2 = _run_audit(pcb, ["--power-current-a", "1.5", "--strict-warnings"])
            self.assertEqual(proc2.returncode, 1)
            assert rep2 is not None
            self.assertEqual(rep2["summary"]["power_copper_necking"], 1)
            self.assertEqual(rep2["findings"]["power_copper_necking"][0]["severity"], "warning")

    def test_inner_oz_vs_outer_oz_rail_override_max_j_and_geometry_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "layers.kicad_pcb"
            # At 1.5 A (+20C): 1 oz outer needs ~0.53 mm (0.8 mm passes); 0.5 oz inner needs ~2.76 mm (0.8 mm fails)
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 1 "+5V") (net 2 "+3V3")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.8) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 5) (end 10 5) (width 0.8) (layer "In2.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            proc, rep = _run_audit(pcb, ["--power-current-a", "1.5", "--strict-warnings"])
            self.assertEqual(proc.returncode, 1)
            assert rep is not None
            hits = rep["findings"]["power_copper_necking"]
            self.assertEqual([(h["net"], h["layer"]) for h in hits], [("+3V3", "In2.Cu")])
            self.assertEqual(hits[0]["copper_oz"], 0.5)

            # Per-rail override raises +5V to 4.0 A -> F.Cu 0.8 mm now flagged; lower +3V3 to 0.3 A -> passes
            proc2, rep2 = _run_audit(pcb, ["--rail-current", "+5V=4.0", "--rail-current", "+3V3=0.3", "--strict-warnings"])
            self.assertEqual(proc2.returncode, 1)
            assert rep2 is not None
            self.assertEqual([h["net"] for h in rep2["findings"]["power_copper_necking"]], ["+5V"])

            # Explicit max current density ceiling flags 0.8 mm F.Cu at 1.5 A (J=53.6 > 40)
            proc3, rep3 = _run_audit(pcb, ["--power-current-a", "1.5", "--max-current-density", "40", "--rail-current", "+3V3=0.1"])
            self.assertEqual(proc3.returncode, 0)
            assert rep3 is not None
            self.assertIn("+5V", [h["net"] for h in rep3["findings"]["power_copper_necking"]])

            # Geometry-only mode (no current, no .kicad_pro): 0.55 mm clean; 0.15 mm emits info and exits 0 under --strict-warnings
            geo = Path(tmp) / "geo.kicad_pcb"
            geo.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+5V") (net 2 "+3V3")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.55) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 5) (end 10 5) (width 0.15) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            proc_g, rep_g = _run_audit(geo, ["--strict-warnings"])
            self.assertEqual(proc_g.returncode, 0, msg=proc_g.stdout + proc_g.stderr)
            assert rep_g is not None
            self.assertEqual(rep_g["summary"]["warning_count"], 0)
            self.assertEqual(rep_g["summary"]["info_count"], 1)
            self.assertEqual(rep_g["findings"]["power_copper_necking"][0]["net"], "+3V3")
            self.assertEqual(rep_g["findings"]["power_copper_necking"][0]["severity"], "info")


class TestPourNeckingAnalyzer(unittest.TestCase):
    def test_wide_rect_edge_and_corner_ties_no_false_positive(self) -> None:
        poly = _rect_poly(0.0, 0.0, 20.0, 20.0)
        res = pi.analyze_polygon_min_neck_mm(poly, [(0.8, 0.8), (19.2, 19.2)], grid_mm=0.25)
        self.assertIsNotNone(res)
        self.assertGreaterEqual(res["min_neck_mm"], 10.0)

    def test_horizontal_bridge_45deg_bridge_and_dead_end_peninsula(self) -> None:
        # Dumbbell with 0.6 mm high horizontal bridge (x=8..14, y=4.7..5.3)
        dumbbell = [
            (0.0, 0.0), (8.0, 0.0), (8.0, 4.7), (14.0, 4.7), (14.0, 0.0), (22.0, 0.0),
            (22.0, 10.0), (14.0, 10.0), (14.0, 5.3), (8.0, 5.3), (8.0, 10.0), (0.0, 10.0),
        ]
        res = pi.analyze_polygon_min_neck_mm(dumbbell, [(3.0, 5.0), (19.0, 5.0)], grid_mm=0.20)
        self.assertIsNotNone(res)
        self.assertTrue(0.4 <= res["min_neck_mm"] <= 0.85, res)
        self.assertTrue(7.5 <= res["at_mm"][0] <= 14.5, res)
        self.assertTrue(4.3 <= res["at_mm"][1] <= 5.7, res)

        # 45-degree rotated 0.7 mm bridge between two wide squares
        ux, uy = math.sqrt(0.5), math.sqrt(0.5)
        nx, ny = -uy, ux
        hw = 0.35
        b0 = (6.0, 6.0)
        b1 = (12.0, 12.0)
        poly_45 = [
            (0.0, 0.0), (8.0, 0.0), (8.0, 4.0),
            (b0[0] - hw * nx, b0[1] - hw * ny), (b1[0] - hw * nx, b1[1] - hw * ny),
            (14.0, 10.0), (20.0, 10.0), (20.0, 20.0), (10.0, 20.0), (10.0, 14.0),
            (b1[0] + hw * nx, b1[1] + hw * ny), (b0[0] + hw * nx, b0[1] + hw * ny),
            (4.0, 8.0), (0.0, 8.0),
        ]
        res_45 = pi.analyze_polygon_min_neck_mm(poly_45, [(2.0, 2.0), (17.0, 17.0)], grid_mm=0.20)
        self.assertIsNotNone(res_45)
        self.assertTrue(0.45 <= res_45["min_neck_mm"] <= 1.05, res_45)

        # Wide island with narrow dead-end peninsula (no tie on tip) -> no neck false positive
        peninsula = [
            (0.0, 0.0), (16.0, 0.0), (16.0, 16.0), (0.0, 16.0),
            (0.0, 8.2), (-6.0, 8.2), (-6.0, 7.95), (0.0, 7.95),
        ]
        res_pen = pi.analyze_polygon_min_neck_mm(peninsula, [(3.0, 4.0), (13.0, 12.0)], grid_mm=0.20)
        self.assertIsNotNone(res_pen)
        self.assertGreaterEqual(res_pen["min_neck_mm"], 10.0)

    def test_via_fence_parallel_webs_higher_prio_cutout_and_keyhole_filled_poly(self) -> None:
        # 12 mm tall x 20 mm wide pour cut by 2 foreign antipads leaving 3 parallel webs (~1.6 mm each -> ~4.8 mm total vs tight ~1.0 mm)
        base = _rect_poly(0.0, 0.0, 20.0, 12.0)
        tight_fence = [(10.0, 1.0, 1.1), (10.0, 4.0, 1.5), (10.0, 7.6, 1.5), (10.0, 11.0, 1.1)]
        res_tight = pi.analyze_polygon_min_neck_mm(base, [(3.0, 6.0), (17.0, 6.0)], grid_mm=0.25, foreign_antipads=tight_fence)
        self.assertIsNotNone(res_tight)
        self.assertLess(res_tight["min_neck_mm"], 2.2, res_tight)

        ample_fence = [(10.0, 6.0, 1.8)]
        res_ample = pi.analyze_polygon_min_neck_mm(base, [(3.0, 6.0), (17.0, 6.0)], grid_mm=0.25, foreign_antipads=ample_fence)
        self.assertIsNotNone(res_ample)
        self.assertGreaterEqual(res_ample["parallel_webs"], 2, res_ample)
        self.assertGreaterEqual(res_ample["min_neck_mm"], 6.0, res_ample)

        # Higher-priority foreign zone pinching background pour to 0.8 mm
        hp = [_rect_poly(8.0, 0.0, 12.0, 11.2)]
        res_hp = pi.analyze_polygon_min_neck_mm(base, [(3.0, 6.0), (17.0, 6.0)], grid_mm=0.20, higher_priority_polys=hp)
        self.assertIsNotNone(res_hp)
        self.assertTrue(0.5 <= res_hp["min_neck_mm"] <= 1.2, res_hp)

        # Keyhole filled_polygon pinching middle to 0.6 mm (KiCad inner-hole style)
        keyhole = [
            (0.0, 0.0), (20.0, 0.0), (20.0, 10.0), (0.0, 10.0),
            (0.0, 5.0), (8.0, 5.0), (8.0, 0.6), (12.0, 0.6), (12.0, 9.4), (8.0, 9.4), (8.0, 5.0), (0.0, 5.0),
        ]
        res_kh = pi.analyze_polygon_min_neck_mm(keyhole, [(3.0, 5.0), (17.0, 5.0)], grid_mm=0.20)
        self.assertIsNotNone(res_kh)
        self.assertLessEqual(res_kh["min_neck_mm"], 1.6, res_kh)

    def test_pour_neck_cli_in3_split_island(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "island.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (3 "In3.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 1 "+1V0")\n'
                '  (via (at 3 5) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 19 5) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (zone (net 1) (net_name "+1V0") (layer "In3.Cu") (priority 2)\n'
                '    (connect_pads (clearance 0.18))\n'
                '    (polygon (pts (xy 0 0) (xy 8 0) (xy 8 4.7) (xy 14 4.7) (xy 14 0) (xy 22 0)\n'
                '                  (xy 22 10) (xy 14 10) (xy 14 5.3) (xy 8 5.3) (xy 8 10) (xy 0 10)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            proc, rep = _run_audit(pcb, ["--power-current-a", "1.2", "--inner-copper-oz", "0.5", "--strict-warnings"])
            self.assertEqual(proc.returncode, 1)
            assert rep is not None
            pour_hits = [h for h in rep["findings"]["power_copper_necking"] if h["kind"] == "pour_neck"]
            self.assertEqual(len(pour_hits), 1)
            self.assertLess(pour_hits[0]["min_neck_mm"], 1.0)
            self.assertEqual(pour_hits[0]["layer"], "In3.Cu")


class TestViaCapacityChecks(unittest.TestCase):
    def test_single_via_flagged_parallel_and_pth_pass_decap_exempted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Single 0.3 mm via bridging 3.0 A F.Cu <-> B.Cu trunk
            pcb_bad = Path(tmp) / "via_bad.kicad_pcb"
            pcb_bad.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+12V")\n'
                '  (segment (start 0 0) (end 10 0) (width 1.8) (layer "F.Cu") (net 1))\n'
                '  (via (at 10 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (segment (start 10 0) (end 20 0) (width 1.8) (layer "B.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc, rep = _run_audit(pcb_bad, ["--power-current-a", "3.0", "--strict-warnings"])
            self.assertEqual(proc.returncode, 1)
            assert rep is not None
            via_hits = [h for h in rep["findings"]["power_copper_necking"] if h["kind"] == "via_capacity"]
            self.assertEqual(len(via_hits), 1)
            self.assertGreaterEqual(via_hits[0]["recommended_via_count"], 3)

            # 3 parallel 0.3 mm vias pass 3.0 A
            pcb_ok = Path(tmp) / "via_ok.kicad_pcb"
            pcb_ok.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+12V")\n'
                '  (segment (start 0 0) (end 10 0) (width 1.8) (layer "F.Cu") (net 1))\n'
                '  (via (at 10 -0.8) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 10 0.0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 10 0.8) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (segment (start 10 0) (end 20 0) (width 1.8) (layer "B.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc_ok, rep_ok = _run_audit(pcb_ok, ["--power-current-a", "3.0", "--strict-warnings"])
            self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stdout + proc_ok.stderr)
            assert rep_ok is not None
            self.assertEqual(rep_ok["summary"]["power_copper_necking"], 0)

            # Single 0.2 mm via on single 100nF decap stub down to B.Cu GND plane -> exempted
            pcb_cap = Path(tmp) / "via_decap.kicad_pcb"
            pcb_cap.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "GND")\n'
                '  (footprint "Cap:C0603" (layer "F.Cu") (at 10 10 0)\n'
                '    (property "Reference" "C1") (property "Value" "100nF")\n'
                '    (pad "2" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 11 10) (width 0.3) (layer "F.Cu") (net 1))\n'
                '  (via (at 11 10) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (zone (net 1) (net_name "GND") (layer "B.Cu") (priority 0)\n'
                '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            proc_cap, rep_cap = _run_audit(pcb_cap, ["--power-current-a", "3.0", "--strict-warnings"])
            self.assertEqual(proc_cap.returncode, 0, msg=proc_cap.stdout + proc_cap.stderr)
            assert rep_cap is not None
            self.assertEqual(rep_cap["summary"]["warning_count"], 0)


class TestPowerIntegrityCliContractAndPipeline(unittest.TestCase):
    def test_waiver_and_malformed_cli_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "w.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "+5V")\n'
                '  (segment (start 0 0) (end 12 0) (width 0.3) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            proc_w, rep_w = _run_audit(
                pcb, ["--power-current-a", "3.0", "--waive-rule", "PI-001@+5V:Reviewed short neck", "--strict-warnings"]
            )
            self.assertEqual(proc_w.returncode, 0, msg=proc_w.stdout + proc_w.stderr)
            assert rep_w is not None
            self.assertEqual(rep_w["summary"]["waived_count"], 1)

            for bad_args in (
                ["--power-current-a", "-1"],
                ["--rail-current", "BAD"],
                ["--max-current-density", "nan"],
            ):
                p_bad, _ = _run_audit(pcb, bad_args)
                self.assertEqual(p_bad.returncode, 1, msg=f"Expected exit 1 for {bad_args}")
                self.assertIn("[FAIL]", p_bad.stdout + p_bad.stderr)
                self.assertNotIn("Traceback", p_bad.stderr)

    def test_contract_normalization_accepts_and_rejects_pi_fields(self) -> None:
        norm = validate_and_normalize_contract({
            "project": "pi_contract",
            "board": {"width_mm": 40, "height_mm": 30, "layers": 4},
            "fab": {
                "mode": "jlcpcb-4l-highspeed",
                "stackup": "jlc-4l-3313",
                "power_current_a": 2.0,
                "inner_copper_oz": 0.5,
                "max_current_density_a_mm2": 80.0,
                "rail_currents_a": {"+5V": 2.5, "+3V3": 0.8},
            },
            "components": [],
        })
        self.assertEqual(norm["fab"]["inner_copper_oz"], 0.5)
        self.assertEqual(norm["fab"]["max_current_density_a_mm2"], 80.0)
        self.assertEqual(norm["fab"]["rail_currents_a"], {"+5V": 2.5, "+3V3": 0.8})

        for bad_fab in (
            {"inner_copper_oz": 0},
            {"max_current_density_a_mm2": -5},
            {"rail_currents_a": {"+5V": -1}},
            {"rail_currents_a": "invalid"},
        ):
            with self.assertRaises(ValueError):
                validate_and_normalize_contract({"project": "bad", "board": {"width_mm": 30, "height_mm": 20}, "fab": bad_fab, "components": []})

    def test_pipeline_forwards_power_budgets_repair_suggestions_and_review_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = tdir / "design.json"
            spec.write_text(
                json.dumps({
                    "project": "pi_pipe",
                    "board": {"width_mm": 40, "height_mm": 30, "layers": 2, "origin_mm": [100, 80]},
                    "fab": {
                        "mode": "jlcpcb-2l",
                        "power_current_a": 3.0,
                        "temp_rise_c": 20.0,
                        "copper_oz": 1.0,
                        "rail_currents_a": {"+5V": 3.5},
                    },
                    "netclasses": {"POWER": ["+5V", "GND"]},
                    "components": [
                        {"ref": "R1", "value": "10k", "x_mm": 110, "y_mm": 95, "locked": True, "pins": {"1": "+5V", "2": "GND"}},
                        {"ref": "R2", "value": "10k", "x_mm": 130, "y_mm": 95, "locked": True, "pins": {"1": "+5V", "2": "GND"}},
                    ],
                    "routes": [
                        {"net": "+5V", "layer": "F.Cu", "width_mm": 0.25, "locked": True, "points_mm": [[110, 95], [130, 95]]},
                    ],
                }),
                encoding="utf-8",
            )
            out_dir = tdir / "out"
            _rc, payload = run_pipeline.run_pipeline(
                spec,
                out_dir,
                skip_kicad_cli=True,
                skip_preview=True,
                no_kicad_lib=True,
                use_cache=False,
                export_review_bundle=True,
                routing_strategy="corridor",
                require_routed=False,
            )
            pi_sugs = [s for s in payload["repair_suggestions"] if s["code"] == "PI-001"]
            self.assertGreaterEqual(len(pi_sugs), 1, payload["repair_suggestions"])
            self.assertIsNotNone(pi_sugs[0]["at_mm"])
            self.assertIn("local_mm", pi_sugs[0])
            rb = json.loads((out_dir / "reports" / "review_bundle.json").read_text(encoding="utf-8"))
            self.assertIn("power_integrity", rb["si_emc_summary"])
            self.assertIn("info_count", rb["si_emc_summary"])
            self.assertEqual(rb["si_emc_summary"]["power_integrity"]["params"]["rail_currents_a"]["+5V"], 3.5)

    def test_parallel_webs_effective_width_and_zones_gated_trunk(self) -> None:
        from unittest import mock

        # 1) eff_nw = nw * parallel_webs prevents false positive on split return webs
        board_web = {
            "copper_layers": ["F.Cu", "In1.Cu", "B.Cu"],
            "segments": [],
            "arcs": [],
            "vias": [
                {"net": "+5V", "at": (3.0, 6.0), "size": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"]},
                {"net": "+5V", "at": (17.0, 6.0), "size": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"]},
            ],
            "copper_zones": [
                {
                    "net": "+5V",
                    "layer": "In1.Cu",
                    "priority": 0,
                    "clearance_mm": 0.2,
                    "polygon": _rect_poly(0.0, 0.0, 20.0, 12.0),
                    "filled_polygons": [],
                }
            ],
            "footprints": [],
        }
        params_web = pi.resolve_power_audit_params(power_current_a=2.0, inner_copper_oz=0.5, temp_rise_c=20.0)
        with mock.patch.object(
            pi,
            "analyze_polygon_min_neck_mm",
            return_value={"min_neck_mm": 1.5, "parallel_webs": 3, "at_mm": [10.0, 6.0]},
        ):
            res_web = pi.check_power_copper_necking(board_web, params=params_web)
        self.assertEqual([f for f in res_web["findings"] if f["kind"] == "pour_neck"], [])

        # 2) zones-gated is_trunk: single short isolated segment on a pourless board is NOT flagged as trunk
        board_short = {
            "copper_layers": ["F.Cu", "B.Cu"],
            "segments": [
                {"net": "+5V", "layer": "F.Cu", "start": (10.0, 10.0), "end": (12.0, 10.0), "width": 0.25},
            ],
            "arcs": [],
            "vias": [
                {"net": "+5V", "at": (12.0, 10.0), "size": 0.5, "drill": 0.25, "layers": ["F.Cu", "B.Cu"]},
            ],
            "copper_zones": [],
            "footprints": [
                {
                    "ref": "C1",
                    "value": "100nF",
                    "dnp": False,
                    "pads": [
                        {"net": "+5V", "at": (10.0, 10.0), "size": (0.8, 0.8), "layers": ["F.Cu"], "type": "smd"},
                    ],
                }
            ],
        }
        params_short = pi.resolve_power_audit_params(power_current_a=2.0, copper_oz=1.0, temp_rise_c=20.0)
        res_short = pi.check_power_copper_necking(board_short, params=params_short)
        self.assertEqual([f for f in res_short["findings"] if f["kind"] == "via_capacity"], [])

    def test_submerged_trace_and_inner_escape_via_exemptions(self) -> None:
        # 1) Narrow trace completely submerged inside same-net pour -> 0 trace_neck findings;
        #    narrow trace outside pour -> caught.
        board = {
            "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
            "segments": [
                {"net": "+3V3", "layer": "In2.Cu", "start": (5.0, 5.0), "end": (15.0, 5.0), "width": 0.25},
                {"net": "+3V3", "layer": "In2.Cu", "start": (35.0, 5.0), "end": (45.0, 5.0), "width": 0.25},
            ],
            "arcs": [],
            "vias": [],
            "copper_zones": [
                {
                    "net": "+3V3",
                    "layers": ["In2.Cu"],
                    "priority": 0,
                    "clearance_mm": 0.2,
                    "polygon": _rect_poly(0.0, 0.0, 20.0, 10.0),
                    "filled_polygons": [{"layer": "In2.Cu", "points": _rect_poly(0.0, 0.0, 20.0, 10.0)}],
                }
            ],
            "footprints": [],
        }
        params = pi.resolve_power_audit_params(power_current_a=1.0, inner_copper_oz=0.5, temp_rise_c=20.0)
        res = pi.check_power_copper_necking(board, params=params)
        t_hits = [f for f in res["findings"] if f["kind"] == "trace_neck"]
        self.assertEqual(len(t_hits), 1, t_hits)
        self.assertAlmostEqual(t_hits[0]["at_mm"][0], 40.0, places=1)

        # 2) Inner-layer short pad-escape via stub (<= 3.0 mm touching via <= 2.5 mm from SMD pad) exempted;
        #    mid-trunk (no pad-escape via) and long (> 3.0 mm) runs still caught.
        board_esc = {
            "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
            "segments": [
                {"net": "+1V8", "layer": "In2.Cu", "start": (10.0, 10.0), "end": (12.5, 10.0), "width": 0.25},
                {"net": "+1V8", "layer": "In2.Cu", "start": (30.0, 10.0), "end": (32.5, 10.0), "width": 0.25},
                {"net": "+1V8", "layer": "In2.Cu", "start": (50.0, 10.0), "end": (54.0, 10.0), "width": 0.25},
            ],
            "arcs": [],
            "vias": [
                {"net": "+1V8", "at": (10.0, 10.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
                {"net": "+1V8", "at": (50.0, 10.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
            ],
            "copper_zones": [],
            "footprints": [
                {
                    "ref": "U1",
                    "value": "IC",
                    "dnp": False,
                    "pads": [
                        {"net": "+1V8", "at": (9.0, 10.0), "size": (0.5, 0.5), "layers": ["F.Cu"], "type": "smd"},
                        {"net": "+1V8", "at": (49.0, 10.0), "size": (0.5, 0.5), "layers": ["F.Cu"], "type": "smd"},
                    ],
                }
            ],
        }
        res_esc = pi.check_power_copper_necking(board_esc, params=params)
        esc_hits = sorted([f for f in res_esc["findings"] if f["kind"] == "trace_neck"], key=lambda x: x["at_mm"][0])
        self.assertEqual(len(esc_hits), 2, esc_hits)
        self.assertAlmostEqual(esc_hits[0]["at_mm"][0], 31.25, places=1)
        self.assertAlmostEqual(esc_hits[1]["at_mm"][0], 52.0, places=1)

    def test_single_tie_pocket_minor_fragment_and_parallel_plane_sharing(self) -> None:
        # 1) Large multi-tie plane with a short (<= 3.0 mm) single-tie pocket -> ignored
        single_tie_poly = [
            (0.0, 8.0), (3.0, 8.0), (3.0, 9.75), (4.0, 9.75), (4.0, 0.0), (24.0, 0.0),
            (24.0, 20.0), (4.0, 20.0), (4.0, 10.25), (3.0, 10.25), (3.0, 12.0), (0.0, 12.0),
        ]
        ties_single = [(1.5, 10.0), (8.0, 4.0), (14.0, 4.0), (20.0, 4.0), (8.0, 16.0), (14.0, 16.0), (20.0, 16.0)]
        res_single = pi.analyze_polygon_min_neck_mm(single_tie_poly, ties_single, grid_mm=0.25, max_neckdown_len_mm=3.0)
        self.assertIsNotNone(res_single)
        self.assertGreaterEqual(res_single["min_neck_mm"], 10.0, res_single)

        # 2) Same 1.0 mm bridge, but long neck (> 3.0 mm) -> still caught
        long_single_poly = [
            (0.0, 8.0), (3.0, 8.0), (3.0, 9.75), (8.0, 9.75), (8.0, 0.0), (28.0, 0.0),
            (28.0, 20.0), (8.0, 20.0), (8.0, 10.25), (3.0, 10.25), (3.0, 12.0), (0.0, 12.0),
        ]
        ties_long = [(1.5, 10.0), (12.0, 4.0), (18.0, 4.0), (24.0, 4.0), (12.0, 16.0), (18.0, 16.0), (24.0, 16.0)]
        res_long = pi.analyze_polygon_min_neck_mm(long_single_poly, ties_long, grid_mm=0.25, max_neckdown_len_mm=3.0)
        self.assertIsNotNone(res_long)
        self.assertLess(res_long["min_neck_mm"], 1.5, res_long)

        # 3) Genuine 3-vs-3 multi-tie split across short 0.5 mm bridge -> still caught
        split_poly = [
            (0.0, 0.0), (10.0, 0.0), (10.0, 9.75), (11.0, 9.75), (11.0, 0.0), (21.0, 0.0),
            (21.0, 20.0), (11.0, 20.0), (11.0, 10.25), (10.0, 10.25), (10.0, 20.0), (0.0, 20.0),
        ]
        ties_split = [(3.0, 5.0), (3.0, 10.0), (3.0, 15.0), (18.0, 5.0), (18.0, 10.0), (18.0, 15.0)]
        res_split = pi.analyze_polygon_min_neck_mm(split_poly, ties_split, grid_mm=0.25, max_neckdown_len_mm=3.0)
        self.assertIsNotNone(res_split)
        self.assertLess(res_split["min_neck_mm"], 1.2, res_split)

        # 4) Minor secondary filled_polygon fragment (< 8% area & < 10 mm) skipped;
        #    parallel dual planes (In1.Cu + In4.Cu) share DC current equally at 0.5 oz each.
        main_poly = _rect_poly(0.0, 0.0, 40.0, 20.0)
        tiny_sliver = [
            (50.0, 0.0), (52.0, 0.0), (52.0, 2.0), (52.5, 2.0), (52.5, 0.0), (54.5, 0.0),
            (54.5, 2.5), (52.5, 2.5), (52.5, 2.3), (52.0, 2.3), (52.0, 2.5), (50.0, 2.5),
        ]
        board_par = {
            "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"],
            "segments": [],
            "arcs": [],
            "vias": [
                {"net": "GND", "at": (5.0, 10.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
                {"net": "GND", "at": (35.0, 10.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
                {"net": "GND", "at": (51.0, 1.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
                {"net": "GND", "at": (53.5, 1.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
            ],
            "copper_zones": [
                {
                    "net": "GND",
                    "layers": ["In1.Cu", "In4.Cu"],
                    "priority": 0,
                    "clearance_mm": 0.2,
                    "polygon": main_poly,
                    "filled_polygons": [
                        {"layer": "In1.Cu", "points": main_poly},
                        {"layer": "In1.Cu", "points": tiny_sliver},
                        {"layer": "In4.Cu", "points": main_poly},
                    ],
                }
            ],
            "footprints": [],
        }
        # Pinched 1.0 mm bridge on 3-vs-3 dual planes at 1.0 A total -> 0.5 A per 0.5 oz inner plane (needs ~0.39 mm < 1.0 mm)
        split_40 = [
            (0.0, 0.0), (19.0, 0.0), (19.0, 9.5), (21.0, 9.5), (21.0, 0.0), (40.0, 0.0),
            (40.0, 20.0), (21.0, 20.0), (21.0, 10.5), (19.0, 10.5), (19.0, 20.0), (0.0, 20.0),
        ]
        board_par["copper_zones"][0]["filled_polygons"][0]["points"] = split_40
        board_par["copper_zones"][0]["filled_polygons"][2]["points"] = split_40
        board_par["vias"].extend([
            {"net": "GND", "at": (5.0, 5.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
            {"net": "GND", "at": (5.0, 15.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
            {"net": "GND", "at": (35.0, 5.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
            {"net": "GND", "at": (35.0, 15.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
        ])
        params_par = pi.resolve_power_audit_params(power_current_a=1.0, inner_copper_oz=0.5, temp_rise_c=20.0)
        res_par = pi.check_power_copper_necking(board_par, params=params_par)
        self.assertEqual([f for f in res_par["findings"] if f["kind"] == "pour_neck"], [], res_par["findings"])

    def test_minor_sliver_and_passive_only_pair_not_flagged_as_via_trunk(self) -> None:
        main_poly = _rect_poly(0.0, 0.0, 40.0, 20.0)
        tiny_sliver = _rect_poly(50.0, 0.0, 53.0, 3.0)
        board = {
            "copper_layers": ["F.Cu", "In1.Cu", "B.Cu"],
            "segments": [
                # Passive-only 2-cap pair joined by 3.6 mm (< 8.0 mm)
                {"net": "+5V", "layer": "F.Cu", "start": (10.0, 10.0), "end": (13.6, 10.0), "width": 0.4},
                # Active long trunk (>= 8.0 mm) bridged by 1 via -> MUST still be flagged
                {"net": "+5V", "layer": "F.Cu", "start": (10.0, 30.0), "end": (20.0, 30.0), "width": 0.4},
                {"net": "+5V", "layer": "B.Cu", "start": (20.0, 30.0), "end": (30.0, 30.0), "width": 0.4},
            ],
            "arcs": [],
            "vias": [
                # Via stitching passive-only 2-cap pair to In1.Cu main plane
                {"net": "+5V", "at": (13.6, 10.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
                # Via stitching tiny sliver to F.Cu short stub
                {"net": "+5V", "at": (51.5, 1.5), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
                # Via bridging real long trunk
                {"net": "+5V", "at": (20.0, 30.0), "size": 0.45, "drill": 0.2, "layers": ["F.Cu", "B.Cu"]},
            ],
            "copper_zones": [
                {
                    "net": "+5V",
                    "layers": ["In1.Cu"],
                    "priority": 0,
                    "clearance_mm": 0.2,
                    "polygon": main_poly,
                    "filled_polygons": [
                        {"layer": "In1.Cu", "points": main_poly},
                        {"layer": "In1.Cu", "points": tiny_sliver},
                    ],
                }
            ],
            "footprints": [
                {
                    "ref": "C1",
                    "value": "10uF",
                    "dnp": False,
                    "pads": [{"net": "+5V", "at": (10.0, 10.0), "size": (0.8, 0.8), "layers": ["F.Cu"], "type": "smd"}],
                },
                {
                    "ref": "C2",
                    "value": "100nF",
                    "dnp": False,
                    "pads": [{"net": "+5V", "at": (13.6, 10.0), "size": (0.6, 0.6), "layers": ["F.Cu"], "type": "smd"}],
                },
                {
                    "ref": "U1",
                    "value": "REG",
                    "dnp": False,
                    "pads": [{"net": "+5V", "at": (10.0, 30.0), "size": (0.8, 0.8), "layers": ["F.Cu"], "type": "smd"}],
                },
                {
                    "ref": "U2",
                    "value": "LOAD",
                    "dnp": False,
                    "pads": [{"net": "+5V", "at": (30.0, 30.0), "size": (0.8, 0.8), "layers": ["B.Cu"], "type": "smd"}],
                },
            ],
        }
        params = pi.resolve_power_audit_params(power_current_a=1.5, inner_copper_oz=0.5, temp_rise_c=20.0)
        res = pi.check_power_copper_necking(board, params=params)
        va_hits = [f for f in res["findings"] if f["kind"] == "via_capacity"]
        self.assertEqual(len(va_hits), 1, va_hits)
        self.assertAlmostEqual(va_hits[0]["at_mm"][0], 20.0, places=1)


if __name__ == "__main__":
    unittest.main()
