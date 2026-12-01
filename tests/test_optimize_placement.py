#!/usr/bin/env python3
"""Comprehensive unit and CLI regression tests for scripts/optimize_placement.py (M4)."""

from __future__ import annotations

import json
import math
import random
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

from scripts import _sexp  # noqa: E402
from scripts import optimize_placement as opt  # noqa: E402


def _make_rect_board_header(w: float = 100.0, h: float = 80.0, nets: list[tuple[int, str]] | None = None) -> str:
    net_lines = "\n".join(f'  (net {nid} "{nname}")' for nid, nname in (nets or [(0, ""), (1, "GND"), (2, "SIG_A")]))
    return (
        '(kicad_pcb (version 20240108) (generator "test")\n'
        f"{net_lines}\n"
        f'  (gr_rect (start 0 0) (end {w} {h}) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts"))\n'
    )


class TestSexpMigrationAndCliErrors(unittest.TestCase):
    def test_sexp_identity_and_no_audit_si_emc_dependency(self) -> None:
        src = (SCRIPTS_DIR / "optimize_placement.py").read_text(encoding="utf-8")
        self.assertNotIn("audit_si_emc", src)
        self.assertNotIn("import copy", src)
        for fn_name in (
            "parse_sexp",
            "dump_sexp",
            "find_sub",
            "find_all_sub",
            "parse_xy",
            "is_gnd_name",
            "resolve_net_name",
        ):
            self.assertNotIn(f"def {fn_name}(", src)
            self.assertIs(getattr(opt, fn_name), getattr(_sexp, fn_name))

    def test_dual_import_styles_in_subprocess(self) -> None:
        cmds = [
            "import sys; sys.path.insert(0, 'scripts'); import optimize_placement, _sexp; assert optimize_placement.parse_sexp is _sexp.parse_sexp",
            "from scripts import optimize_placement, _sexp; assert optimize_placement.dump_sexp is _sexp.dump_sexp",
        ]
        for code in cmds:
            res = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"Import check failed ({code}): {res.stderr}")

    def test_malformed_and_empty_pcb_cli_exit_1_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, content in (("malformed.kicad_pcb", "(kicad_pcb (net 1"), ("empty.kicad_pcb", "; comment only\n")):
                bad_pcb = Path(tmp) / name
                bad_pcb.write_text(content, encoding="utf-8")
                res = subprocess.run(
                    [sys.executable, str(SCRIPTS_DIR / "optimize_placement.py"), "--pcb", str(bad_pcb)],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 1, msg=f"Expected exit 1 for {name}, got {res.returncode}")
                self.assertIn("[FAIL]", res.stdout)
                self.assertNotIn("Traceback", res.stderr)


class TestCourtyardAndRotation(unittest.TestCase):
    def test_y_down_ccw_rotation_angles_on_asymmetric_courtyard(self) -> None:
        pcb = (
            _make_rect_board_header()
            + '  (footprint "Test:Asym" (layer "F.Cu") (at 50 40 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start 1 -1) (end 5 1) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "SIG_A"))\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "asym.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            c = prob["components"][0]

            expected = {
                0.0: (51.0, 39.0, 55.0, 41.0),
                90.0: (49.0, 35.0, 51.0, 39.0),
                180.0: (45.0, 39.0, 49.0, 41.0),
                270.0: (49.0, 41.0, 51.0, 45.0),
            }
            for angle, exp_box in expected.items():
                got = opt.comp_bbox(c, 50.0, 40.0, angle)
                for a, b in zip(got, exp_box):
                    self.assertAlmostEqual(a, b, places=6, msg=f"Angle {angle}: {got} vs {exp_box}")

            # 45 deg CCW rotation in Y-down coordinates: (lx, ly) -> (lx*c + ly*s, -lx*s + ly*c) where c=s=sqrt(2)/2
            s2 = math.sqrt(0.5)
            corners = [(1.0, -1.0), (5.0, -1.0), (5.0, 1.0), (1.0, 1.0)]
            xs = [50.0 + lx * s2 + ly * s2 for lx, ly in corners]
            ys = [40.0 - lx * s2 + ly * s2 for lx, ly in corners]
            got45 = opt.comp_bbox(c, 50.0, 40.0, 45.0)
            for a, b in zip(got45, (min(xs), min(ys), max(xs), max(ys))):
                self.assertAlmostEqual(a, b, places=6)

    def test_courtyard_primitives_fp_line_fp_poly_fp_arc_fp_circle(self) -> None:
        pcb = (
            _make_rect_board_header()
            + '  (footprint "Test:Prims" (layer "F.Cu") (at 20 20 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_line (start -4 -1) (end 2 -1) (layer "F.CrtYd"))\n'
            '    (fp_poly (pts (xy -2 0) (xy 2 0) (arc (start 2 0) (mid 0 4) (end -2 0))) (layer "F.CrtYd"))\n'
            '    (fp_arc (start 0 -3) (mid 3 0) (end 0 3) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (footprint "Test:Circle" (layer "F.Cu") (at 50 50 45)\n'
            '    (property "Reference" "U2")\n'
            '    (fp_circle (center 3 0) (end 4 0) (layer "F.CrtYd"))\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "prims.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            u1, u2 = prob["components"]

            b1 = opt.comp_bbox(u1, 20.0, 20.0, 0.0)
            self.assertAlmostEqual(b1[0], 16.0, delta=0.05)
            self.assertAlmostEqual(b1[1], 17.0, delta=0.05)
            self.assertAlmostEqual(b1[2], 23.0, delta=0.05)
            self.assertAlmostEqual(b1[3], 24.0, delta=0.05)

            # Offset circle at (3, 0), r=1: at rot=45 deg CCW in Y-down, center moves to (3*cos(-45), 3*sin(-45))
            b2 = opt.comp_bbox(u2, 50.0, 50.0, u2["rot"])
            self.assertAlmostEqual(u2["rot"], 45.0, places=6)
            cx_w = 50.0 + 3.0 * math.cos(-math.pi / 4)
            cy_w = 50.0 + 3.0 * math.sin(-math.pi / 4)
            for a, b in zip(b2, (cx_w - 1.0, cy_w - 1.0, cx_w + 1.0, cy_w + 1.0)):
                self.assertAlmostEqual(a, b, places=6)

    def test_pad_fallback_0402_size_and_pad_rotation(self) -> None:
        pcb = (
            _make_rect_board_header()
            + '  (footprint "Resistor_SMD:R_0402" (layer "B.Cu") (at 30 30 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.5 0.6) (layers "B.Cu") (net 2 "SIG_A"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.5 0.6) (layers "B.Cu") (net 1 "GND"))\n'
            "  )\n"
            '  (footprint "Test:RotPad" (layer "F.Cu") (at 40 40 90)\n'
            '    (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0 90) (size 2.0 0.5) (layers "F.Cu") (net 2 "SIG_A"))\n'
            "  )\n"
            '  (footprint "Test:Empty" (layer "F.Cu") (at 60 40 0)\n'
            '    (property "Reference" "FID1")\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "padfb.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            r1, r2, fid1 = prob["components"]

            # 0402 spans x in [-0.75, 0.75], y in [-0.3, 0.3], plus 0.25mm margin => 2.0 x 1.1 mm (NOT 3.0x3.0!)
            sb1 = opt.comp_side_bboxes(r1, 30.0, 30.0, 0.0)
            self.assertIn("B.Cu", sb1)
            self.assertNotIn("F.Cu", sb1)
            b1 = sb1["B.Cu"]
            self.assertAlmostEqual(b1[2] - b1[0], 2.0, places=6)
            self.assertAlmostEqual(b1[3] - b1[1], 1.1, places=6)

            # R2 has frot=90 and pad at 90 (pad_local_rot=0 => local 2.0x0.5; at rot=90 => world 1.0x2.5 with 0.25 margin)
            b2 = opt.comp_bbox(r2, 40.0, 40.0, 90.0)
            self.assertAlmostEqual(b2[2] - b2[0], 1.0, places=6)
            self.assertAlmostEqual(b2[3] - b2[1], 2.5, places=6)

            # Empty footprint fallback (-1.5, -1.5, 1.5, 1.5)
            b3 = opt.comp_bbox(fid1, 60.0, 40.0, 0.0)
            self.assertEqual(b3, (58.5, 38.5, 61.5, 41.5))


class TestTwoSidedLayerCollision(unittest.TestCase):
    def _build_two_comp_pcb(self, layer1: str, layer2: str, crtyd1: str, crtyd2: str) -> str:
        return (
            _make_rect_board_header()
            + f'  (footprint "Test:FP1" (layer "{layer1}") (at 40 40 0)\n'
            '    (property "Reference" "U1")\n'
            f'    (fp_rect (start -5 -5) (end 5 5) (layer "{crtyd1}"))\n'
            f'    (pad "1" smd rect (at -4 0) (size 0.5 0.5) (layers "{layer1}") (net 2 "SIG_A"))\n'
            "  )\n"
            f'  (footprint "Test:FP2" (layer "{layer2}") (at 42 40 0)\n'
            '    (property "Reference" "U2")\n'
            f'    (fp_rect (start -5 -5) (end 5 5) (layer "{crtyd2}"))\n'
            f'    (pad "1" smd rect (at 4 0) (size 0.5 0.5) (layers "{layer2}") (net 2 "SIG_A"))\n'
            "  )\n)\n"
        )

    def test_same_layer_penalized_opposite_layer_allowed(self) -> None:
        weights = opt.MODE_WEIGHTS["balanced"]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, (l1, l2, c1, c2, exp_ov) in enumerate(
                (
                    ("F.Cu", "F.Cu", "F.CrtYd", "F.CrtYd", 1),
                    ("B.Cu", "B.Cu", "B.CrtYd", "B.CrtYd", 1),
                    ("F.Cu", "B.Cu", "F.CrtYd", "B.CrtYd", 0),
                )
            ):
                p = Path(tmp) / f"case_{idx}.kicad_pcb"
                p.write_text(self._build_two_comp_pcb(l1, l2, c1, c2), encoding="utf-8")
                prob = opt.extract_placement_problem(p, set())
                st = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
                res = opt.evaluate_state(prob, st, weights)
                self.assertEqual(res["overlaps"], exp_ov, msg=f"Failed for {l1}/{l2}: {res}")

    def test_dual_sided_courtyard_and_jmp_exemption(self) -> None:
        pcb = (
            _make_rect_board_header()
            + '  (footprint "Test:THT" (layer "F.Cu") (at 40 40 0)\n'
            '    (property "Reference" "J1")\n'
            '    (fp_rect (start -3 -3) (end 3 3) (layer "F.CrtYd"))\n'
            '    (fp_rect (start -3 -3) (end 3 3) (layer "B.CrtYd"))\n'
            "  )\n"
            '  (footprint "Test:Back" (layer "B.Cu") (at 41 40 0)\n'
            '    (property "Reference" "U2")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "B.CrtYd"))\n'
            "  )\n"
            '  (footprint "Test:Jmp" (layer "F.Cu") (at 40 40 0)\n'
            '    (property "Reference" "JMP1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dual.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            st = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
            res = opt.evaluate_state(prob, st, opt.MODE_WEIGHTS["balanced"])
            # J1 (F+B) collides with U2 (B), while JMP1 is exempt
            self.assertEqual(res["overlaps"], 1)

    def test_sa_resolves_same_layer_collision_and_permits_opposite_layer(self) -> None:
        weights = opt.MODE_WEIGHTS["balanced"]
        with tempfile.TemporaryDirectory() as tmp:
            p_same = Path(tmp) / "same.kicad_pcb"
            p_same.write_text(self._build_two_comp_pcb("F.Cu", "F.Cu", "F.CrtYd", "F.CrtYd"), encoding="utf-8")
            prob_same = opt.extract_placement_problem(p_same, set())
            base_same = [(c["x"], c["y"], c["rot"]) for c in prob_same["components"]]
            self.assertEqual(opt.evaluate_state(prob_same, base_same, weights)["overlaps"], 1)
            sa_same = opt.run_simulated_annealing(prob_same, base_same, weights, random.Random(42))
            self.assertEqual(opt.evaluate_state(prob_same, sa_same, weights)["overlaps"], 0)

            p_opp = Path(tmp) / "opp.kicad_pcb"
            p_opp.write_text(self._build_two_comp_pcb("F.Cu", "B.Cu", "F.CrtYd", "B.CrtYd"), encoding="utf-8")
            prob_opp = opt.extract_placement_problem(p_opp, set())
            base_opp = [(c["x"], c["y"], c["rot"]) for c in prob_opp["components"]]
            sa_opp = opt.run_simulated_annealing(prob_opp, base_opp, weights, random.Random(42))
            self.assertEqual(opt.evaluate_state(prob_opp, sa_opp, weights)["overlaps"], 0)


class TestEdgeCutsOutlines(unittest.TestCase):
    def test_gr_poly_l_shape_notch_rejection_and_clamping(self) -> None:
        pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 1 "SIG_A")\n'
            '  (gr_poly (pts (xy 0 0) (xy 60 0) (xy 60 30) (xy 30 30) (xy 30 60) (xy 0 60)) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:Small" (layer "F.Cu") (at 15 45 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG_A"))\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "lshape.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            u1 = prob["components"][0]
            w = opt.MODE_WEIGHTS["balanced"]

            in_arm = opt.evaluate_state(prob, [(15.0, 45.0, 0.0)], w)
            in_notch = opt.evaluate_state(prob, [(45.0, 45.0, 0.0)], w)
            self.assertEqual(in_arm["outline_violations"], 0)
            self.assertEqual(in_notch["outline_violations"], 1)
            self.assertGreater(in_notch["score"], in_arm["score"] + 4000.0)

            cx, cy = opt.clamp_to_board(
                u1, 45.0, 45.0, 0.0, prob["board"], prob["outline_polygons"], prob["outline_anchor"]
            )
            clamped = opt.evaluate_state(prob, [(cx, cy, 0.0)], w)
            self.assertEqual(clamped["outline_violations"], 0)

    def test_gr_poly_cutout_hole_rejection(self) -> None:
        pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (gr_rect (start 0 0) (end 80 80) (layer "Edge.Cuts"))\n'
            '  (gr_poly (pts (xy 30 30) (xy 50 30) (xy 50 50) (xy 30 50)) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:Small" (layer "F.Cu") (at 15 15 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cutout.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            w = opt.MODE_WEIGHTS["balanced"]

            self.assertEqual(opt.evaluate_state(prob, [(15.0, 15.0, 0.0)], w)["outline_violations"], 0)
            self.assertEqual(opt.evaluate_state(prob, [(40.0, 40.0, 0.0)], w)["outline_violations"], 1)

    def test_gr_arc_circular_and_rounded_corner_chaining(self) -> None:
        # 50 mm radius circle centered at (50, 50) composed of two chained semicircles
        pcb_circle = (
            '(kicad_pcb (version 20240108)\n'
            '  (gr_arc (start 0 50) (mid 50 0) (end 100 50) (layer "Edge.Cuts"))\n'
            '  (gr_arc (start 100 50) (mid 50 100) (end 0 50) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:Small" (layer "F.Cu") (at 50 50 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            "  )\n)\n"
        )
        # Bulging top arc over [0, 60] from y=20 (center (30,20), r=30, bulge up to y=-10)
        pcb_bulge = (
            '(kicad_pcb (version 20240108)\n'
            '  (gr_line (start 0 20) (end 0 60) (layer "Edge.Cuts"))\n'
            '  (gr_line (start 0 60) (end 60 60) (layer "Edge.Cuts"))\n'
            '  (gr_line (start 60 60) (end 60 20) (layer "Edge.Cuts"))\n'
            '  (gr_arc (start 60 20) (mid 30 -10) (end 0 20) (layer "Edge.Cuts"))\n'
            '  (gr_arc (start 0 0) (end 10 0) (angle 90) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:Small" (layer "F.Cu") (at 30 30 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            "  )\n)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "circle.kicad_pcb"
            p1.write_text(pcb_circle, encoding="utf-8")
            prob1 = opt.extract_placement_problem(p1, set())
            w = opt.MODE_WEIGHTS["balanced"]
            self.assertEqual(len(prob1["outline_polygons"]), 1)
            self.assertEqual(opt.evaluate_state(prob1, [(50.0, 50.0, 0.0)], w)["outline_violations"], 0)
            # Corner (5, 5) is inside AABB [0..100]^2, but outside r=50 circle around (50, 50)
            self.assertEqual(opt.evaluate_state(prob1, [(5.0, 5.0, 0.0)], w)["outline_violations"], 1)

            p2 = Path(tmp) / "bulge.kicad_pcb"
            p2.write_text(pcb_bulge, encoding="utf-8")
            prob2 = opt.extract_placement_problem(p2, set())
            # (30, 5) lies inside the arc bulge above the y=20 chord
            self.assertEqual(opt.evaluate_state(prob2, [(30.0, 5.0, 0.0)], w)["outline_violations"], 0)


class TestIncrementalEvaluatorParity(unittest.TestCase):
    def _build_complex_fixture(self) -> str:
        return (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "GND") (net 2 "CLK") (net 3 "DATA") (net 4 "SDA") (net 5 "SCL")\n'
            '  (gr_poly (pts (xy 0 0) (xy 90 0) (xy 90 45) (xy 45 45) (xy 45 90) (xy 0 90)) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:H" (layer "F.Cu") (at 5 5 0)\n'
            '    (property "Reference" "H1")\n'
            '    (fp_circle (center 0 0) (end 2 0) (layer "F.CrtYd"))\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 3 3) (net 1 "GND"))\n'
            "  )\n"
            '  (footprint "Test:JMP" (layer "F.Cu") (at 20 20 0)\n'
            '    (property "Reference" "JMP1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            '    (pad "1" thru_hole circle (at -1 0) (size 1 1) (net 2 "CLK"))\n'
            '    (pad "2" thru_hole circle (at 1 0) (size 1 1) (net 2 "CLK"))\n'
            "  )\n"
            '  (footprint "Test:U1" (layer "F.Cu") (at 20 20 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -4 -3) (end 4 3) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -2 -1) (size 0.8 0.8) (net 2 "CLK"))\n'
            '    (pad "2" smd rect (at 2 -1) (size 0.8 0.8) (net 2 "CLK"))\n'
            '    (pad "3" smd rect (at -2 1) (size 0.8 0.8) (net 3 "DATA"))\n'
            '    (pad "4" smd rect (at 2 1) (size 0.8 0.8) (net 4 "SDA"))\n'
            '    (pad "5" smd rect (at 0 0) (size 0.8 0.8) (net 1 "GND"))\n'
            "  )\n"
            '  (footprint "Test:U2" (layer "F.Cu") (at 35 20 90)\n'
            '    (property "Reference" "U2")\n'
            '    (fp_rect (start -3 -2) (end 3 2) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (net 3 "DATA"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (net 5 "SCL"))\n'
            "  )\n"
            '  (footprint "Test:U3" (layer "B.Cu") (at 22 22 180)\n'
            '    (property "Reference" "U3")\n'
            '    (fp_rect (start -3 -3) (end 3 3) (layer "B.CrtYd"))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (net 4 "SDA"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (net 5 "SCL"))\n'
            "  )\n"
            '  (footprint "Test:U4" (layer "B.Cu") (at 24 60 0)\n'
            '    (property "Reference" "U4")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "B.CrtYd"))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (net 2 "CLK"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (net 5 "SCL"))\n'
            "  )\n)\n"
        )

    def _assert_parity(self, ev: opt.IncrementalEvaluator, prob: dict, weights: dict, step_label: str) -> None:
        full = opt.evaluate_state(prob, ev.state, weights)
        inc_m = ev.metrics()
        self.assertEqual(inc_m["crossings"], full["crossings"], msg=step_label)
        self.assertEqual(inc_m["overlaps"], full["overlaps"], msg=step_label)
        self.assertEqual(inc_m["outline_violations"], full["outline_violations"], msg=step_label)
        self.assertLessEqual(abs(inc_m["hpwl_mm"] - full["hpwl_mm"]), 1e-9, msg=step_label)
        self.assertLessEqual(abs(inc_m["bbox_area_mm2"] - full["bbox_area_mm2"]), 1e-9, msg=step_label)
        self.assertLessEqual(abs(inc_m["score"] - full["score"]), 1e-9, msg=step_label)

        # Also check raw unrounded consistency by comparing against a fresh IncrementalEvaluator
        fresh = opt.IncrementalEvaluator(prob, ev.state, weights)
        raw_inc = ev.raw_metrics()
        raw_fresh = fresh.raw_metrics()
        for k in ("hpwl", "area", "overlap_pen", "outline_pen", "score"):
            self.assertLessEqual(abs(raw_inc[k] - raw_fresh[k]), 1e-9, msg=f"{step_label} raw {k}")
        for k in ("crossings", "overlaps", "outline_violations"):
            self.assertEqual(raw_inc[k], raw_fresh[k], msg=f"{step_label} raw {k}")

    def test_randomized_sa_moves_rotations_swaps_and_rollbacks_parity(self) -> None:
        weights = opt.MODE_WEIGHTS["zero-jumper"]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "complex.kicad_pcb"
            p.write_text(self._build_complex_fixture(), encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            comps = prob["components"]
            movable = [i for i, c in enumerate(comps) if not c["locked"]]
            init_state = [(c["x"], c["y"], c["rot"]) for c in comps]

            ev = opt.IncrementalEvaluator(prob, init_state, weights)
            self._assert_parity(ev, prob, weights, "init")

            rng = random.Random(12345)
            for step in range(220):
                r = rng.random()
                changes: dict[int, tuple[float, float, float]] = {}
                if r < 0.05:
                    idx = rng.choice(movable)
                    changes[idx] = ev.state[idx]  # explicit no-op move
                elif r < 0.55:
                    idx = rng.choice(movable)
                    changes[idx] = (
                        rng.uniform(-5.0, 95.0),
                        rng.uniform(-5.0, 95.0),
                        ev.state[idx][2],
                    )
                elif r < 0.80:
                    idx = rng.choice(movable)
                    changes[idx] = (ev.state[idx][0], ev.state[idx][1], rng.choice([0.0, 90.0, 180.0, 270.0, 45.0]))
                else:
                    i1, i2 = rng.sample(movable, 2)
                    changes[i1] = (ev.state[i2][0], ev.state[i2][1], ev.state[i1][2])
                    changes[i2] = (ev.state[i1][0], ev.state[i1][1], ev.state[i2][2])

                undo = ev.apply_moves(changes)
                self._assert_parity(ev, prob, weights, f"step {step} applied")
                if step % 2 == 1:
                    ev.rollback(undo)
                    self._assert_parity(ev, prob, weights, f"step {step} rolled back")

    def test_ga_clone_and_multi_component_diffs_parity(self) -> None:
        weights = opt.MODE_WEIGHTS["compact"]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "complex.kicad_pcb"
            p.write_text(self._build_complex_fixture(), encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            comps = prob["components"]
            movable = [i for i, c in enumerate(comps) if not c["locked"]]
            init_state = [(c["x"], c["y"], c["rot"]) for c in comps]

            parent_ev = opt.IncrementalEvaluator(prob, init_state, weights)
            parent_snapshot = list(parent_ev.state)
            parent_raw = parent_ev.raw_metrics()

            child_ev = parent_ev.clone()
            diff = {
                movable[0]: (15.0, 25.0, 90.0),
                movable[1]: (35.0, 25.0, 180.0),
                movable[2]: (15.0, 65.0, 270.0),
            }
            child_ev.apply_moves(diff)
            self._assert_parity(child_ev, prob, weights, "cloned multi-diff")
            # Parent evaluator must remain untouched
            self.assertEqual(parent_ev.state, parent_snapshot)
            self.assertEqual(parent_ev.raw_metrics(), parent_raw)

    def test_edge_cases_0_1_all_locked_zero_nets(self) -> None:
        weights = opt.MODE_WEIGHTS["balanced"]
        fixtures = [
            _make_rect_board_header(50, 50, [(0, "")]) + ")\n",
            _make_rect_board_header(50, 50, [(0, ""), (1, "GND")])
            + '  (footprint "Test:One" (layer "F.Cu") (at 25 25 0)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (net 1 "GND"))\n'
            "  )\n)\n",
            _make_rect_board_header(50, 50, [(0, "")])
            + '  (footprint "Test:H1" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "H1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 2 2))\n'
            "  )\n)\n",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for idx, txt in enumerate(fixtures):
                p = Path(tmp) / f"edge_{idx}.kicad_pcb"
                p.write_text(txt, encoding="utf-8")
                prob = opt.extract_placement_problem(p, set())
                st = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
                res = opt.evaluate_state(prob, st, weights)
                ev = opt.IncrementalEvaluator(prob, st, weights)
                self.assertEqual(ev.metrics(), res)
                rng = random.Random(7)
                fd = opt.run_force_directed(prob, st, weights, steps=10)
                sa = opt.run_simulated_annealing(prob, st, weights, rng, iters=20)
                ga = opt.run_genetic_algorithm(prob, [st, fd, sa], weights, rng, pop_size=6, generations=4)
                self.assertEqual(len(ga), len(st))


class TestOutPcbMutationAndCli(unittest.TestCase):
    def _build_ast_mutation_fixture(self) -> str:
        return (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (net 0 "")\n'
            '  (net 1 "/Power/AGND")\n'
            '  (net 2 "SIG A")\n'
            '  (net 3 "SIG_B")\n'
            '  (gr_rect (start 0 0) (end 100 80) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:U1" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG A"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (layers "F.Cu") (net 3 "SIG_B"))\n'
            "  )\n"
            '  (footprint "Test:R1" (layer "F.Cu") (at 70 60 90)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "SIG A"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "/Power/AGND"))\n'
            "  )\n"
            '  (footprint "Test:R2" (layer "F.Cu") (at 80 60 unlocked)\n'
            '    (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "F.Cu") (net 3 "SIG_B"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "/Power/AGND"))\n'
            "  )\n"
            '  (footprint "Test:C1" (layer "B.Cu") (at 40 40 180 unlocked)\n'
            '    (property "Reference" "C1")\n'
            '    (pad "1" smd rect (at -1 0) (size 0.6 0.6) (layers "B.Cu") (net 2 "SIG A"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.6 0.6) (layers "B.Cu") (net 3 "SIG_B"))\n'
            "  )\n"
            '  (footprint "MountingHole:MH" (layer "F.Cu") (at 5 5 45)\n'
            '    (property "Reference" "H1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 3 3) (layers "*.Cu") (net 1 "/Power/AGND"))\n'
            "  )\n"
            '  (footprint "Test:NativeLocked" (layer "F.Cu") (at 90 70 33.5) (locked yes)\n'
            '    (property "Reference" "U_NAT")\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "SIG A"))\n'
            "  )\n"
            '  (footprint "Test:CliLocked" (layer "F.Cu") (at 60 15 15)\n'
            '    (property "Reference" "U_CLI")\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 3 "SIG_B"))\n'
            "  )\n"
            '  (footprint "Test:Dup1" (layer "F.Cu") (at 25 65 0)\n'
            '    (property "Reference" "REF**")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG A"))\n'
            "  )\n"
            '  (footprint "Test:Dup2" (layer "F.Cu") (at 85 15 0)\n'
            '    (property "Reference" "REF**")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 3 "SIG_B"))\n'
            "  )\n"
            '  (footprint "Test:FidGraphic" (layer "F.Cu") (at 50 50)\n'
            '    (fp_circle (center 0 0) (end 0.5 0) (layer "F.Cu"))\n'
            "  )\n"
            '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 2))\n'
            '  (arc (start 20 10) (mid 25 15) (end 30 10) (width 0.25) (layer "F.Cu") (net 2))\n'
            '  (via (at 30 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2))\n'
            '  (zone (net 1) (net_name "/Power/AGND") (layer "B.Cu") (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10))))\n'
            ")\n"
        )

    def test_out_pcb_new_nested_file_and_inplace_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            src_pcb = tmp_dir / "board.kicad_pcb"
            src_pcb.write_text(self._build_ast_mutation_fixture(), encoding="utf-8")
            out_pcb = tmp_dir / "nested" / "sub" / "optimized.kicad_pcb"
            out_json = tmp_dir / "nested" / "bench.json"

            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(src_pcb),
                    "--mode",
                    "balanced",
                    "--lock",
                    "U_CLI",
                    "--seed",
                    "42",
                    "--out-pcb",
                    str(out_pcb),
                    "--out-json",
                    str(out_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue(out_pcb.exists())
            raw_bytes = out_pcb.read_bytes()
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"), "Output PCB must not have UTF-8 BOM")

            reparsed = _sexp.parse_sexp(raw_bytes.decode("utf-8"))
            self.assertEqual(reparsed[0], "kicad_pcb")

            # Verify non-footprint nodes & quoted nets preserved
            self.assertEqual(len(_sexp.find_all_sub(reparsed, "segment")), 1)
            self.assertEqual(len(_sexp.find_all_sub(reparsed, "arc")), 1)
            self.assertEqual(len(_sexp.find_all_sub(reparsed, "via")), 1)
            self.assertEqual(len(_sexp.find_all_sub(reparsed, "zone")), 1)
            net_nodes = _sexp.find_all_sub(reparsed, "net")
            self.assertEqual([str(n[2]) for n in net_nodes], ["", "/Power/AGND", "SIG A", "SIG_B"])
            self.assertIsInstance(net_nodes[2][2], _sexp.QuotedStr)

            # Inspect footprints by library name
            fps = {str(fp[1]): fp for fp in _sexp.find_all_sub(reparsed, "footprint")}
            # Locked footprints must keep exact original (at ...)
            self.assertEqual([float(v) for v in _sexp.find_sub(fps["MountingHole:MH"], "at")[1:4]], [5.0, 5.0, 45.0])
            self.assertEqual([float(v) for v in _sexp.find_sub(fps["Test:NativeLocked"], "at")[1:4]], [90.0, 70.0, 33.5])
            self.assertEqual([float(v) for v in _sexp.find_sub(fps["Test:CliLocked"], "at")[1:4]], [60.0, 15.0, 15.0])
            # Unannotated graphic footprint must stay untouched
            self.assertEqual([float(v) for v in _sexp.find_sub(fps["Test:FidGraphic"], "at")[1:3]], [50.0, 50.0])
            self.assertEqual(len(_sexp.find_sub(fps["Test:FidGraphic"], "at")), 3)

            # Trailing 'unlocked' token preserved on R2 and C1
            r2_at = _sexp.find_sub(fps["Test:R2"], "at")
            c1_at = _sexp.find_sub(fps["Test:C1"], "at")
            self.assertEqual(len(r2_at), 5)
            self.assertEqual(str(r2_at[4]), "unlocked")
            self.assertEqual(len(c1_at), 5)
            self.assertEqual(str(c1_at[4]), "unlocked")

            # Duplicate REF** footprints remain distinct and were independently updated
            dup1_at = _sexp.find_sub(fps["Test:Dup1"], "at")
            dup2_at = _sexp.find_sub(fps["Test:Dup2"], "at")
            self.assertNotEqual(
                (float(dup1_at[1]), float(dup1_at[2])),
                (float(dup2_at[1]), float(dup2_at[2])),
            )

            # Re-evaluating the written PCB as Baseline must match the winning leaderboard entry
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            win_name = bench["winner"]
            win_entry = next(r for r in bench["leaderboard"] if r["algorithm"] == win_name)
            prob_after = opt.extract_placement_problem(out_pcb, {"U_CLI"})
            st_after = [(c["x"], c["y"], c["rot"]) for c in prob_after["components"]]
            eval_after = opt.evaluate_state(prob_after, st_after, opt.MODE_WEIGHTS["balanced"])
            self.assertAlmostEqual(eval_after["score"], win_entry["score"], delta=0.05)
            self.assertEqual(eval_after["overlaps"], win_entry["overlaps"])
            self.assertEqual(eval_after["crossings"], win_entry["crossings"])

            # In-place overwrite (--out-pcb == --pcb)
            inplace_pcb = tmp_dir / "inplace.kicad_pcb"
            inplace_pcb.write_text(self._build_ast_mutation_fixture(), encoding="utf-8")
            res2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(inplace_pcb),
                    "--mode",
                    "balanced",
                    "--lock",
                    "U_CLI",
                    "--seed",
                    "42",
                    "--out-pcb",
                    str(inplace_pcb),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            self.assertEqual(inplace_pcb.read_bytes(), raw_bytes)


class TestTier5AdversarialOptimize(unittest.TestCase):
    def test_apply_placement_updates_child_pad_property_fp_text_rotations_and_live_drc(self) -> None:
        from scripts import kicad_gate

        # 1. Asymmetric 0.5x4.0mm pad rotated 90 -> 0 next to probe pad -> 0 shorting_items in KiCad DRC
        pcb_asym = (
            '(kicad_pcb (version 20240108) (generator "t5")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "SIG_A") (net 2 "SIG_B")\n'
            '  (gr_rect (start 0 0) (end 60 40) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:AsymPad" (layer "F.Cu") (at 20 20 90)\n'
            '    (property "Reference" "R1" (at 0 -3 90) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (fp_text user "MARK" (at 0 3 90) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (fp_rect (start -0.5 -2.2) (end 0.5 2.2) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0 90) (size 0.5 4.0) (layers "F.Cu" "F.Mask") (net 1 "SIG_A"))\n'
            '  )\n'
            '  (footprint "Test:Probe" (layer "F.Cu") (at 21.5 20 0) (locked yes)\n'
            '    (property "Reference" "J1" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at 0 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 2 "SIG_B"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "asym_rot.kicad_pcb"
            pcb_path.write_text(pcb_asym, encoding="utf-8")
            prob = opt.extract_placement_problem(pcb_path, set())
            new_state = [(20.0, 20.0, 0.0), (21.5, 20.0, 0.0)]
            eval_res = opt.evaluate_state(prob, new_state, opt.MODE_WEIGHTS["balanced"])
            self.assertEqual(eval_res["overlaps"], 0)

            mutated = opt.apply_placement_to_ast(prob["root"], prob, new_state)
            out_pcb = tdir / "asym_rot_out.kicad_pcb"
            out_pcb.write_text(_sexp.dump_sexp(mutated) + "\n", encoding="utf-8")
            reparsed = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))
            r1 = _sexp.find_all_sub(reparsed, "footprint")[0]
            self.assertEqual(float(_sexp.find_sub(r1, "at")[3]), 0.0)
            self.assertEqual(float(_sexp.find_sub(_sexp.find_sub(r1, "pad"), "at")[3]), 0.0)
            self.assertEqual(float(_sexp.find_sub(_sexp.find_sub(r1, "property"), "at")[3]), 0.0)
            self.assertEqual(float(_sexp.find_sub(_sexp.find_sub(r1, "fp_text"), "at")[3]), 0.0)

            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                drc_json = tdir / "drc.json"
                proc = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(out_pcb)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertIn(proc.returncode, (0, 5), msg=proc.stderr)
                vtypes = [v.get("type") for v in json.loads(drc_json.read_text(encoding="utf-8")).get("violations", [])]
                self.assertNotIn("shorting_items", vtypes)

        # 2. CustomR_Asym (pad1 local 15 deg) rotated 90 -> 0 preserves local 15 deg across 2nd pass
        #    and omitted rot slot on asymmetric pad gets rot inserted while circle pad stays clean
        pcb_custom = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "A") (net 2 "B")\n'
            '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
            '  (footprint "custom_lib:CustomR_Asym" (layer "F.Cu") (at 30 20 90)\n'
            '    (property "Reference" "R1" (at 0 -1.6 90))\n'
            '    (fp_text user "LBL" (at 0 1.6 90))\n'
            '    (fp_rect (start -1.0 -0.9) (end 2.2 0.9) (layer "F.CrtYd"))\n'
            '    (pad "1" smd roundrect (at -0.8 0 105) (size 0.9 1.2) (layers "F.Cu") (net 1 "A"))\n'
            '    (pad "2" smd roundrect (at 1.2 0 90) (size 0.9 1.2) (layers "F.Cu") (net 2 "B"))\n'
            '  )\n'
            '  (footprint "Test:NoRotSlot" (layer "F.Cu") (at 45 20 0)\n'
            '    (property "Reference" "R2" (at 0 -2))\n'
            '    (pad "1" smd rect (at -1 0) (size 0.5 2.0) (layers "F.Cu") (net 1 "A"))\n'
            '    (pad "2" smd circle (at 1 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "B"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p2 = Path(tmp) / "custom_rot.kicad_pcb"
            p2.write_text(pcb_custom, encoding="utf-8")
            prob2 = opt.extract_placement_problem(p2, set())
            opt.apply_placement_to_ast(prob2["root"], prob2, [(28.0, 18.0, 0.0), (45.0, 20.0, 90.0)])
            p2_out = Path(tmp) / "custom_rot_out.kicad_pcb"
            p2_out.write_text(_sexp.dump_sexp(prob2["root"]) + "\n", encoding="utf-8")

            ast_after = _sexp.parse_sexp(p2_out.read_text(encoding="utf-8"))
            r1_fp, r2_fp = _sexp.find_all_sub(ast_after, "footprint")
            r1_pads = _sexp.find_all_sub(r1_fp, "pad")
            self.assertAlmostEqual(float(_sexp.find_sub(r1_pads[0], "at")[3]), 15.0, places=4)
            self.assertAlmostEqual(float(_sexp.find_sub(r1_pads[1], "at")[3]), 0.0, places=4)
            self.assertAlmostEqual(float(_sexp.find_sub(_sexp.find_sub(r1_fp, "property"), "at")[3]), 0.0, places=4)
            self.assertAlmostEqual(float(_sexp.find_sub(_sexp.find_sub(r1_fp, "fp_text"), "at")[3]), 0.0, places=4)

            # R2: asymmetric pad 1 got rot=90 inserted; symmetric circle pad 2 kept len 3; property got rot=90
            r2_pads = _sexp.find_all_sub(r2_fp, "pad")
            self.assertAlmostEqual(float(_sexp.find_sub(r2_pads[0], "at")[3]), 90.0, places=4)
            self.assertEqual(len(_sexp.find_sub(r2_pads[1], "at")), 3)
            self.assertAlmostEqual(float(_sexp.find_sub(_sexp.find_sub(r2_fp, "property"), "at")[3]), 90.0, places=4)

            # 2nd pass preserves pad 1 local 15 deg when rotated back to 180 deg
            prob3 = opt.extract_placement_problem(p2_out, set())
            opt.apply_placement_to_ast(prob3["root"], prob3, [(28.0, 18.0, 180.0), (45.0, 20.0, 90.0)])
            r1_pads_p3 = _sexp.find_all_sub(_sexp.find_all_sub(prob3["root"], "footprint")[0], "pad")
            self.assertAlmostEqual(float(_sexp.find_sub(r1_pads_p3[0], "at")[3]), 195.0, places=4)

    def test_degenerate_fp_line_courtyard_detects_concave_notch_crossing(self) -> None:
        # U-shape board with concave notch [20..25, 30..60]
        pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 1 "SIG")\n'
            '  (gr_poly (pts (xy 0 0) (xy 60 0) (xy 60 60) (xy 25 60) (xy 25 30) (xy 20 30) (xy 20 60) (xy 0 60)) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:HorizLine" (layer "F.Cu") (at 30 45 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_line (start -15 0) (end 15 0) (layer "F.CrtYd"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "notch.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            u1 = prob["components"][0]
            # Span [15..45] at y=45 crosses notch [20..25, 30..60]
            self.assertFalse(opt.bbox_inside_outlines(opt.comp_bbox(u1, 30.0, 45.0, 0.0), prob["outline_polygons"]))
            ev = opt.evaluate_state(prob, [(30.0, 45.0, 0.0)], opt.MODE_WEIGHTS["balanced"])
            self.assertEqual(ev["outline_violations"], 1)
            # Inside solid upper bar (30, 15) -> valid
            self.assertTrue(opt.bbox_inside_outlines(opt.comp_bbox(u1, 30.0, 15.0, 0.0), prob["outline_polygons"]))
            # Zero-width vertical fp_line spanning horizontal notch [30..60, 20..25]
            self.assertFalse(opt.bbox_inside_outlines((22.5, 20.0, 22.5, 40.0), prob["outline_polygons"]))
            self.assertTrue(opt.bbox_inside_outlines((10.0, 10.0, 10.0, 50.0), prob["outline_polygons"]))

    def test_tht_pad_no_courtyard_dual_side_collision_fallback(self) -> None:
        pcb = (
            _make_rect_board_header()
            + '  (footprint "Test:THT" (layer "F.Cu") (at 40 40 0)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 2.0 2.0) (drill 1.0) (layers "*.Cu" "*.Mask") (net 2 "SIG_A"))\n'
            '  )\n'
            '  (footprint "Test:BackSMD" (layer "B.Cu") (at 40 40 0)\n'
            '    (property "Reference" "R1")\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "B.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 1 "GND"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tht_dual.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            sb_j1 = opt.comp_side_bboxes(prob["components"][0], 40.0, 40.0, 0.0)
            self.assertIn("F.Cu", sb_j1)
            self.assertIn("B.Cu", sb_j1)
            ev = opt.evaluate_state(prob, [(40.0, 40.0, 0.0), (40.0, 40.0, 0.0)], opt.MODE_WEIGHTS["balanced"])
            self.assertEqual(ev["overlaps"], 1)

    def test_edge_cuts_gr_poly_with_nested_arc(self) -> None:
        pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 1 "SIG")\n'
            '  (gr_poly (pts (xy 0 0) (xy 40 0) (arc (start 40 0) (mid 50 20) (end 40 40)) (xy 0 40)) (layer "Edge.Cuts"))\n'
            '  (footprint "T:A" (layer "F.Cu") (at 46 20 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "poly_arc.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            u1 = prob["components"][0]
            # (46, 20) lies inside the right-bulging arc out to x=50
            self.assertTrue(opt.bbox_inside_outlines(opt.comp_bbox(u1, 46.0, 20.0, 0.0), prob["outline_polygons"]))
            # (48, 38) is outside the rounded lobe corner
            self.assertFalse(opt.bbox_inside_outlines(opt.comp_bbox(u1, 48.0, 38.0, 0.0), prob["outline_polygons"]))

    def test_omitted_pad_rot_on_rotated_footprint_matches_explicit_zero_and_live_drc(self) -> None:
        from scripts import kicad_gate

        def _make_pcb(pad_at: str) -> str:
            return (
                '(kicad_pcb (version 20240108) (generator "t5_11")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG_A") (net 2 "SIG_B")\n'
                '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (footprint "Test:NoCrtYd" (layer "F.Cu") (at 20 15 90)\n'
                '    (property "Reference" "R1" (at 0 -3 90) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                f'    (pad "1" smd rect {pad_at} (size 0.5 4.0) (layers "F.Cu" "F.Mask") (net 1 "SIG_A"))\n'
                '  )\n'
                '  (footprint "Test:Probe" (layer "F.Cu") (at 21.5 15 0) (locked yes)\n'
                '    (property "Reference" "J1" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at 0 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 2 "SIG_B"))\n'
                '  )\n'
                ')\n'
            )

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            p_omit = tdir / "omitted_rot.kicad_pcb"
            p_exp = tdir / "explicit_zero.kicad_pcb"
            p_omit.write_text(_make_pcb("(at 0 0)"), encoding="utf-8")
            p_exp.write_text(_make_pcb("(at 0 0 0)"), encoding="utf-8")

            prob_omit = opt.extract_placement_problem(p_omit, set())
            prob_exp = opt.extract_placement_problem(p_exp, set())
            w = opt.MODE_WEIGHTS["balanced"]

            ev_omit_90 = opt.evaluate_state(prob_omit, [(20.0, 15.0, 90.0), (21.5, 15.0, 0.0)], w)
            ev_omit_0 = opt.evaluate_state(prob_omit, [(20.0, 15.0, 0.0), (21.5, 15.0, 0.0)], w)
            ev_exp_90 = opt.evaluate_state(prob_exp, [(20.0, 15.0, 90.0), (21.5, 15.0, 0.0)], w)
            ev_exp_0 = opt.evaluate_state(prob_exp, [(20.0, 15.0, 0.0), (21.5, 15.0, 0.0)], w)

            self.assertEqual(ev_omit_90["overlaps"], 0)
            self.assertEqual(ev_omit_0["overlaps"], 1)
            self.assertEqual(ev_omit_90["overlaps"], ev_exp_90["overlaps"])
            self.assertEqual(ev_omit_0["overlaps"], ev_exp_0["overlaps"])
            self.assertEqual(opt.evaluate_state(prob_omit, [(20.0, 15.0, 180.0), (21.5, 15.0, 0.0)], w)["overlaps"], 1)
            self.assertEqual(opt.evaluate_state(prob_omit, [(20.0, 15.0, 270.0), (21.5, 15.0, 0.0)], w)["overlaps"], 0)

            # Rotating R1 (at 20 15 90) -> (20 15 270) with omitted pad rot (delta_rot = 180 -> pad rot 180) keeps pad vertical (0 DRC shorts)
            mutated = opt.apply_placement_to_ast(prob_omit["root"], prob_omit, [(20.0, 15.0, 270.0), (21.5, 15.0, 0.0)])
            out_pcb = tdir / "omitted_rot_270.kicad_pcb"
            out_pcb.write_text(_sexp.dump_sexp(mutated) + "\n", encoding="utf-8")
            reparsed = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))
            r1_fp = _sexp.find_all_sub(reparsed, "footprint")[0]
            r1_pad_at = _sexp.find_sub(_sexp.find_sub(r1_fp, "pad"), "at")
            self.assertGreaterEqual(len(r1_pad_at), 4)
            self.assertAlmostEqual(float(r1_pad_at[3]), 180.0, places=4)

            # Constrained CLI --out-pcb test starting at rot=0 with omitted pad rot -> optimizer rotates 90/270 -> 0 DRC shorts
            p_cli = tdir / "cli_omit.kicad_pcb"
            p_cli.write_text(
                '(kicad_pcb (version 20240108) (generator "t5_11_cli")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG_A") (net 2 "SIG_B") (net 3 "SIG_C")\n'
                '  (gr_rect (start 17.5 12.0) (end 22.5 18.0) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (footprint "Test:NoCrtYd" (layer "F.Cu") (at 20 15 0)\n'
                '    (property "Reference" "R1" (at 0 -3 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (pad "1" smd rect (at 0 0) (size 4.0 0.5) (layers "F.Cu" "F.Mask") (net 1 "SIG_A"))\n'
                '  )\n'
                '  (footprint "Test:Probe" (layer "F.Cu") (at 18.5 15 0) (locked yes)\n'
                '    (property "Reference" "J1" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (fp_rect (start -0.4 -2.5) (end 0.4 2.5) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 0 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 2 "SIG_B"))\n'
                '  )\n'
                '  (footprint "Test:Probe" (layer "F.Cu") (at 21.5 15 0) (locked yes)\n'
                '    (property "Reference" "J2" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (fp_rect (start -0.4 -2.5) (end 0.4 2.5) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 0 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 3 "SIG_C"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            cli_out = tdir / "cli_omit_out.kicad_pcb"
            cli_json = tdir / "cli_omit.json"
            cli_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(p_cli),
                    "--mode",
                    "balanced",
                    "--seed",
                    "42",
                    "--out-pcb",
                    str(cli_out),
                    "--out-json",
                    str(cli_json),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(cli_res.returncode, 0, msg=cli_res.stdout + cli_res.stderr)
            cli_bench = json.loads(cli_json.read_text(encoding="utf-8"))
            cli_win = next(r for r in cli_bench["leaderboard"] if r["algorithm"] == cli_bench["winner"])
            self.assertEqual(cli_win["overlaps"], 0)
            self.assertEqual(cli_win["outline_violations"], 0)

            # Offset-drill & asymmetric oval-drill circular pads with omitted rot also get delta_rot inserted
            p_drill = tdir / "drill_omit.kicad_pcb"
            p_drill.write_text(
                '(kicad_pcb (version 20240108) (generator "t5_11_drill")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "A") (net 2 "B") (net 3 "C")\n'
                '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (footprint "Test:DrillPads" (layer "F.Cu") (at 20 15 0)\n'
                '    (property "Reference" "J1" (at 0 -2 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (pad "1" thru_hole circle (at -3 0) (size 1.6 1.6) (drill 0.8 (offset 0.3 0)) (layers "*.Cu" "*.Mask") (net 1 "A"))\n'
                '    (pad "2" thru_hole circle (at 0 0) (size 1.6 1.6) (drill oval 0.6 1.2) (layers "*.Cu" "*.Mask") (net 2 "B"))\n'
                '    (pad "3" thru_hole circle (at 3 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask") (net 3 "C"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            prob_d = opt.extract_placement_problem(p_drill, set())
            mut_d = opt.apply_placement_to_ast(prob_d["root"], prob_d, [(20.0, 15.0, 90.0)])
            d_pads = _sexp.find_all_sub(_sexp.find_sub(mut_d, "footprint"), "pad")
            self.assertAlmostEqual(float(_sexp.find_sub(d_pads[0], "at")[3]), 90.0, places=4)
            self.assertAlmostEqual(float(_sexp.find_sub(d_pads[1], "at")[3]), 90.0, places=4)
            self.assertEqual(len(_sexp.find_sub(d_pads[2], "at")), 3)

            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                for idx, drc_pcb in enumerate((out_pcb, cli_out)):
                    drc_json = tdir / f"drc_{idx}.json"
                    proc = subprocess.run(
                        [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(drc_pcb)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertIn(proc.returncode, (0, 5), msg=proc.stderr)
                    vtypes = [v.get("type") for v in json.loads(drc_json.read_text(encoding="utf-8")).get("violations", [])]
                    self.assertNotIn("shorting_items", vtypes)
                    self.assertNotIn("solder_mask_bridge", vtypes)


if __name__ == "__main__":
    unittest.main()
