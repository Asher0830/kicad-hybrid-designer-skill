#!/usr/bin/env python3
"""Unit and CLI tests for scripts/audit_si_emc.py (M3: R1 + R2)."""

from __future__ import annotations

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

from scripts import _sexp  # noqa: E402
from scripts import audit_si_emc  # noqa: E402


class TestSexpMigrationAndCliErrors(unittest.TestCase):
    def test_no_duplicate_sexp_helpers_and_reexports_intact(self) -> None:
        src = (SCRIPTS_DIR / "audit_si_emc.py").read_text(encoding="utf-8")
        for fn_name in (
            "parse_sexp",
            "find_sub",
            "find_all_sub",
            "parse_xy",
            "is_gnd_name",
            "resolve_net_name",
        ):
            self.assertNotIn(f"def {fn_name}(", src)
            self.assertIs(getattr(audit_si_emc, fn_name), getattr(_sexp, fn_name))

    def test_optimize_placement_still_imports_cleanly(self) -> None:
        res = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, 'scripts'); import optimize_placement"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_bom_comments_and_escaped_quotes_supported(self) -> None:
        pcb_text = (
            '\ufeff; Leading semicolon comment\n'
            '# Leading hash comment\n'
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.2))\n'
            '  (net 1 "/Power/AGND") ; inline comment\n'
            '  (net 2 "+3V3")\n'
            '  (footprint "Package_QFP:LQFP-32" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "U1")\n'
            '    (property "Value" "MCU \\"Pro\\"")\n'
            '    (pad "1" smd rect (at 0 0) (net 1 "/Power/AGND"))\n'
            '    (pad "2" smd rect (at 1 0) (net 2 "+3V3"))\n'
            '  )\n'
            ')\n'
        )
        ast = audit_si_emc.parse_sexp(pcb_text)
        data = audit_si_emc.extract_board_data(ast)
        self.assertAlmostEqual(data["board_thickness_mm"], 1.2)
        self.assertEqual(len(data["footprints"]), 1)
        self.assertEqual(data["footprints"][0]["value"], 'MCU "Pro"')
        self.assertTrue(audit_si_emc.is_gnd_name(data["nets"][1]))

    def test_malformed_pcb_handled_gracefully_in_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_pcb = Path(tmp) / "malformed.kicad_pcb"
            bad_pcb.write_text("(kicad_pcb (net 1", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(bad_pcb)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)


class TestArcViaAndDiffSkew(unittest.TestCase):
    def test_arc_length_minor_major_and_degenerate(self) -> None:
        # 90-degree minor arc on radius 10 centered at (100, 200)
        r = 10.0
        cx, cy = 100.0, 200.0
        s90 = (cx + r, cy)
        m90 = (cx + r * math.cos(math.pi / 4), cy + r * math.sin(math.pi / 4))
        e90 = (cx, cy + r)
        self.assertAlmostEqual(audit_si_emc.arc_length(s90, m90, e90), 0.5 * math.pi * r, places=6)

        # 270-degree major arc (CCW through (-r, 0))
        s270 = (cx + r, cy)
        m270 = (cx - r, cy)
        e270 = (cx, cy - r)
        self.assertAlmostEqual(audit_si_emc.arc_length(s270, m270, e270), 1.5 * math.pi * r, places=6)

        # 270-degree major arc (CW through (0, -r))
        s270_cw = (cx + r, cy)
        m270_cw = (cx, cy - r)
        e270_cw = (cx, cy + r)
        self.assertAlmostEqual(audit_si_emc.arc_length(s270_cw, m270_cw, e270_cw), 1.5 * math.pi * r, places=6)

        # Collinear degenerate fallback -> chord length
        self.assertAlmostEqual(audit_si_emc.arc_length((0.0, 0.0), (3.0, 4.0), (6.0, 8.0)), 10.0, places=6)

        # Coincident points fallback -> chord length
        self.assertAlmostEqual(audit_si_emc.arc_length((2.0, 3.0), (2.0, 3.0), (5.0, 7.0)), 5.0, places=6)
        self.assertAlmostEqual(audit_si_emc.arc_length((2.0, 3.0), (2.0, 3.0), (2.0, 3.0)), 0.0, places=6)

    def test_extract_arcs_vias_and_thickness(self) -> None:
        pcb = """(kicad_pcb (version 20240108)
  (general (thickness 2.0))
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" power)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 1 "USB_P")
  (net 2 "USB_N")
  (arc (start 10 0) (mid 0 10) (end -10 0) (stroke (width 0.2)) (layer "F.Cu") (net 1))
  (gr_arc (start 0 0) (mid 5 5) (end 10 0) (layer "Edge.Cuts"))
  (via (at 10 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
  (via blind (at -10 0) (size 0.4) (drill 0.2) (layers "F.Cu" "In1.Cu") (net 2))
  (footprint "R" (layer "F.Cu") (at 0 0) (property "Reference" "R1")
    (fp_arc (start 0 0) (mid 1 1) (end 2 0) (layer "F.SilkS"))
  )
)"""
        data = audit_si_emc.extract_board_data(audit_si_emc.parse_sexp(pcb))
        self.assertAlmostEqual(data["board_thickness_mm"], 2.0)
        self.assertEqual(data["copper_layers"], ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual(len(data["arcs"]), 1)
        self.assertAlmostEqual(data["arcs"][0]["width"], 0.2)
        self.assertEqual(len(data["vias"]), 2)
        self.assertEqual(data["vias"][1]["layers"], ["F.Cu", "In1.Cu"])

    def test_diff_skew_includes_arc_and_via_z_length(self) -> None:
        # 2-arg backwards compatibility
        segs_only = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "USB_P", "width": 0.2},
            {"start": (0.0, 1.0), "end": (12.0, 1.0), "layer": "F.Cu", "net": "USB_N", "width": 0.2},
        ]
        self.assertEqual(len(audit_si_emc.check_diff_skew(segs_only, 0.5)), 1)

        # Equal segments (10 mm each), but USB_P has a 90-deg R=4 arc (length = 2*pi ~ 6.283 mm)
        segs = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "USB_P", "width": 0.2},
            {"start": (0.0, 1.0), "end": (10.0, 1.0), "layer": "F.Cu", "net": "USB_N", "width": 0.2},
        ]
        arcs = [
            {
                "start": (14.0, 0.0),
                "mid": (10.0 + 4.0 * math.cos(math.pi / 4), 4.0 * math.sin(math.pi / 4)),
                "end": (10.0, 4.0),
                "layer": "F.Cu",
                "net": "USB_P",
                "width": 0.2,
            }
        ]
        warnings = audit_si_emc.check_diff_skew(segs, 0.5, arcs=arcs)
        self.assertEqual(len(warnings), 1)
        self.assertAlmostEqual(warnings[0]["skew_mm"], 2.0 * math.pi, places=2)

        # Via Z-length: through-hole (1.6 mm) vs blind F.Cu->In1.Cu on 4-layer (1.6/3 = 0.533 mm) -> skew 1.07 mm
        vias = [
            {"at": (10.0, 0.0), "net": "USB_P", "layers": ["F.Cu", "B.Cu"]},
            {"at": (10.0, 1.0), "net": "USB_N", "layers": ["F.Cu", "In1.Cu"]},
        ]
        via_warnings = audit_si_emc.check_diff_skew(
            segs,
            0.5,
            vias=vias,
            board_thickness_mm=1.6,
            copper_layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
        )
        self.assertEqual(len(via_warnings), 1)
        self.assertAlmostEqual(via_warnings[0]["skew_mm"], round(1.6 - 1.6 / 3.0, 2), places=2)

        # Missing thickness fallback uses 1.6 mm for through-hole via
        pcb_no_thick = """(kicad_pcb (version 20240108)
  (net 1 "DP_P")
  (net 2 "DP_N")
  (segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 1))
  (segment (start 0 1) (end 10 1) (width 0.2) (layer "F.Cu") (net 2))
  (via (at 10 0) (net 1))
)"""
        d_no = audit_si_emc.extract_board_data(audit_si_emc.parse_sexp(pcb_no_thick))
        self.assertAlmostEqual(d_no["board_thickness_mm"], 1.6)
        w_no = audit_si_emc.check_diff_skew(
            d_no["segments"], 0.5, arcs=d_no["arcs"], vias=d_no["vias"], board_thickness_mm=d_no["board_thickness_mm"]
        )
        self.assertEqual(len(w_no), 1)
        self.assertAlmostEqual(w_no[0]["skew_mm"], 1.6)


class TestCornerChecks(unittest.TestCase):
    def test_t_junction_and_cross_excluded_while_acute_branch_flagged(self) -> None:
        # 90-deg T-junction (3 segments meeting at (10, 0)) -> should NOT be flagged
        t_junc = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "SIG1", "width": 0.2},
            {"start": (10.0, 0.0), "end": (20.0, 0.0), "layer": "F.Cu", "net": "SIG1", "width": 0.2},
            {"start": (10.0, 0.0), "end": (10.0, 10.0), "layer": "F.Cu", "net": "SIG1", "width": 0.2},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(t_junc), [])

        # 4-way cross -> should NOT be flagged
        cross = t_junc + [
            {"start": (10.0, 0.0), "end": (10.0, -10.0), "layer": "F.Cu", "net": "SIG1", "width": 0.2},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(cross), [])

        # T-junction with an acute 45-deg branch (deg == 3) -> NOT flagged (only deg == 2 bends)
        acute_t = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
            {"start": (10.0, 0.0), "end": (20.0, 0.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
            {"start": (10.0, 0.0), "end": (15.0, 5.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(acute_t), [])

        # Simple deg == 2 45-deg acute bend -> SHOULD be flagged as error
        acute_deg2 = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
            {"start": (10.0, 0.0), "end": (5.0, 5.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
        ]
        hits = audit_si_emc.check_acute_bends(acute_deg2)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["angle_deg"], 45.0, places=1)
        self.assertEqual(hits[0]["severity"], "error")

        # 0-deg overlapping collinear segments -> NOT flagged
        overlap_zero = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
            {"start": (10.0, 0.0), "end": (2.0, 0.0), "layer": "F.Cu", "net": "SIG2", "width": 0.2},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(overlap_zero), [])

        # T-junction with 86-deg branch (>= 85 deg) -> NOT flagged
        dx = math.cos(math.radians(86.0)) * 5.0
        dy = math.sin(math.radians(86.0)) * 5.0
        safe_t = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "SIG3", "width": 0.2},
            {"start": (10.0, 0.0), "end": (20.0, 0.0), "layer": "F.Cu", "net": "SIG3", "width": 0.2},
            {"start": (10.0, 0.0), "end": (10.0 + dx, dy), "layer": "F.Cu", "net": "SIG3", "width": 0.2},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(safe_t), [])

    def test_short_segment_thresholds_and_chamfer(self) -> None:
        # 0.2 mm 90-deg bend (between 0.05 mm and 0.5 mm) on HS net -> flagged
        short_bend = [
            {"start": (0.0, 0.0), "end": (0.2, 0.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
            {"start": (0.2, 0.0), "end": (0.2, 0.2), "layer": "F.Cu", "net": "CLK", "width": 0.15},
        ]
        hits = audit_si_emc.check_acute_bends(short_bend)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["angle_deg"], 90.0)

        # 0.05 mm boundary -> flagged; 0.03 mm sliver (< 0.05 mm) -> ignored
        boundary_bend = [
            {"start": (0.0, 0.0), "end": (0.05, 0.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
            {"start": (0.05, 0.0), "end": (0.05, 0.05), "layer": "F.Cu", "net": "CLK", "width": 0.15},
        ]
        self.assertEqual(len(audit_si_emc.check_acute_bends(boundary_bend)), 1)

        sliver = [
            {"start": (0.0, 0.0), "end": (0.03, 0.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
            {"start": (0.03, 0.0), "end": (0.03, 5.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(sliver), [])

        # 135-deg chamfer -> permitted
        chamfer = [
            {"start": (0.0, 0.0), "end": (5.0, 0.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
            {"start": (5.0, 0.0), "end": (7.0, 2.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(chamfer), [])

    def test_exact_0_05mm_bend_at_shifted_coordinates_flagged_and_0_049mm_filtered(self) -> None:
        # At (100.0, 100.0), IEEE-754 (100.05 - 100.0) == 0.04999999999999716 < 0.05
        shifted_0_05 = [
            {"start": (100.0, 100.0), "end": (100.05, 100.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
            {"start": (100.05, 100.0), "end": (100.05, 100.05), "layer": "F.Cu", "net": "CLK", "width": 0.15},
        ]
        hits = audit_si_emc.check_acute_bends(shifted_0_05)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["angle_deg"], 90.0)

        shifted_0_049 = [
            {"start": (100.0, 100.0), "end": (100.049, 100.0), "layer": "F.Cu", "net": "CLK", "width": 0.15},
            {"start": (100.049, 100.0), "end": (100.049, 100.049), "layer": "F.Cu", "net": "CLK", "width": 0.15},
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(shifted_0_049), [])


class TestKeepoutLiangBarsky(unittest.TestCase):
    def test_diagonal_aabb_overlap_non_crossing_vs_crossing(self) -> None:
        boxes = [(10.0, 10.0, 20.0, 20.0)]

        # Diagonal from (5, 14) to (14, 5): AABB [5, 14] x [5, 14] overlaps [10, 20] x [10, 20],
        # yet line x + y = 19 never enters x >= 10, y >= 10 (where x + y >= 20).
        non_crossing = [{"start": (5.0, 14.0), "end": (14.0, 5.0), "layer": "F.Cu", "net": "SIG"}]
        self.assertEqual(audit_si_emc.check_keepout(non_crossing, boxes), [])

        # Diagonal from (5, 22) to (22, 5) passes directly through the keepout box.
        crossing = [{"start": (5.0, 22.0), "end": (22.0, 5.0), "layer": "F.Cu", "net": "SIG"}]
        self.assertEqual(len(audit_si_emc.check_keepout(crossing, boxes)), 1)

    def test_axis_aligned_boundary_inside_and_arcs(self) -> None:
        # Unnormalized box coordinates (20, 20, 10, 10)
        boxes = [(20.0, 20.0, 10.0, 10.0)]
        cases = [
            ((0.0, 5.0), (30.0, 5.0), False),     # horizontal outside
            ((0.0, 15.0), (5.0, 15.0), False),    # horizontal short of box
            ((0.0, 15.0), (15.0, 15.0), True),    # horizontal entering box
            ((12.0, 12.0), (18.0, 18.0), True),   # completely inside
            ((10.0, 10.0), (10.0, 20.0), True),   # touching left boundary edge
            ((5.0, 15.0), (15.0, 5.0), True),     # touching corner (10, 10)
        ]
        for p1, p2, expected in cases:
            with self.subTest(p1=p1, p2=p2):
                segs = [{"start": p1, "end": p2, "layer": "F.Cu", "net": "NET"}]
                self.assertEqual(bool(audit_si_emc.check_keepout(segs, boxes)), expected)

        # Arc intrusion vs clearance
        arc_in = [{"start": (8.0, 15.0), "mid": (15.0, 15.0), "end": (22.0, 15.0), "layer": "F.Cu", "net": "RF"}]
        arc_out = [{"start": (0.0, 8.0), "mid": (15.0, 9.0), "end": (30.0, 8.0), "layer": "F.Cu", "net": "RF"}]
        self.assertEqual(len(audit_si_emc.check_keepout([], boxes, arcs=arc_in)), 1)
        self.assertEqual(audit_si_emc.check_keepout([], boxes, arcs=arc_out), [])

    def test_large_radius_arc_grazing_keepout_within_0_03mm_caught(self) -> None:
        # 90-degree arc of radius 50 mm centered at (0, 0); at y=2.45 mm, x_arc ~= 49.940 mm
        # while a coarse 16-step chord stays at x <= 49.902 mm. Box [49.91, 2.0, 52.0, 3.0]
        # overlaps the true arc by ~0.03-0.05 mm and must be caught by adaptive chord sampling.
        r = 50.0
        large_arc = [
            {
                "start": (r, 0.0),
                "mid": (r * math.cos(math.pi / 4), r * math.sin(math.pi / 4)),
                "end": (0.0, r),
                "layer": "F.Cu",
                "net": "RF_ARC",
            }
        ]
        grazing_box = [(49.91, 2.0, 52.0, 3.0)]
        hits = audit_si_emc.check_keepout([], grazing_box, arcs=large_arc)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["net"], "RF_ARC")

        clear_box = [(50.01, 2.0, 52.0, 3.0)]
        self.assertEqual(audit_si_emc.check_keepout([], clear_box, arcs=large_arc), [])


class TestDecouplingCapsAndParsing(unittest.TestCase):
    def test_parse_capacitance_uf_formats_and_non_caps(self) -> None:
        expected = {
            "100nF": 0.1,
            "0.1uF": 0.1,
            ".1uF": 0.1,
            "1uF": 1.0,
            "2.2uF": 2.2,
            "4.7uF": 4.7,
            "4.7u": 4.7,
            "100n": 0.1,
            "1000pF": 0.001,
            "10uF": 10.0,
            "22µF": 22.0,
            "47μF": 47.0,
            "100uF": 100.0,
            "1mF": 1000.0,
            "4u7": 4.7,
            "0u1": 0.1,
            "4n7": 0.0047,
            "1p5": 1.5e-6,
            "100nF/25V X7R": 0.1,
            "10uF/16V": 10.0,
            "100nF 50m0": 0.1,
            "10uF 0m5": 10.0,
            "100nF_1n0": 0.1,
        }
        for val, exp_uf in expected.items():
            with self.subTest(val=val):
                parsed = audit_si_emc.parse_capacitance_uf(val)
                self.assertIsNotNone(parsed)
                self.assertAlmostEqual(parsed, exp_uf, places=9)

        for non_cap in ("", None, "0603", "0805", "50V", "X7R", "DNP", "DNI", "CAP"):
            with self.subTest(non_cap=non_cap):
                self.assertIsNone(audit_si_emc.parse_capacitance_uf(non_cap))  # type: ignore[arg-type]

    def test_rotated_pad_to_pad_distance_and_bulk_cap_exclusion(self) -> None:
        # IC U1 origin at (50, 50), rotated 90 deg CCW -> local pad at (20, 0) lands at (50, 30)!
        # Cap C1 origin at (50, 26), rotated 180 deg -> local pad1 (+3V3) at (0, -2) lands at (50, 28)!
        # Center-to-center distance = 24.0 mm (> 5.0 mm), yet pad-to-pad distance = 2.0 mm (<= 5.0 mm)!
        # Cap C2 (100nF) has pads far (> 5.0 mm) and must fail with pad_dist_mm.
        # Bulk caps C3 (4.7uF), C4 (4u7), C5 (10uF), C6 (1mF) and DNP cap C7 must be excluded.
        pcb = """(kicad_pcb (version 20240108)
  (net 1 "GND")
  (net 2 "+3V3")
  (footprint "Package_QFP:BigIC" (layer "F.Cu") (at 50 50 90 unlocked)
    (property "Reference" "U1")
    (property "Value" "ESP32")
    (pad "1" smd rect (at 20 0) (net 2 "+3V3"))
    (pad "2" smd rect (at -20 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 50 26 180)
    (property "Reference" "C1")
    (property "Value" "100nF")
    (pad "1" smd rect (at 0 -2) (net 2 "+3V3"))
    (pad "2" smd rect (at 0 2) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 50 10 0)
    (fp_text reference "C2" (at 0 0))
    (fp_text value "0.1uF/25V" (at 0 1))
    (pad "1" smd rect (at 0 2) (net 2 "+3V3"))
    (pad "2" smd rect (at 0 -2) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0805" (layer "F.Cu") (at 10 10 0)
    (property "Reference" "C3")
    (property "Value" "4.7uF")
    (pad "1" smd rect (at -1 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0805" (layer "F.Cu") (at 10 15 0)
    (property "Reference" "C4")
    (property "Value" "4u7")
    (pad "1" smd rect (at -1 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_1206" (layer "F.Cu") (at 10 20 0)
    (property "Reference" "C5")
    (property "Value" "22uF")
    (pad "1" smd rect (at -1 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:CP_Elec" (layer "F.Cu") (at 10 25 0)
    (property "Reference" "C6")
    (property "Value" "1mF")
    (pad "1" smd rect (at -1 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 10 30 0)
    (attr smd dnp)
    (property "Reference" "C7")
    (property "Value" "100nF")
    (pad "1" smd rect (at -1 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
)"""
        data = audit_si_emc.extract_board_data(audit_si_emc.parse_sexp(pcb))
        warnings = audit_si_emc.check_decoupling_caps(data["footprints"], max_dist_mm=5.0)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["cap"], "C2")
        self.assertEqual(warnings[0]["nearest_ic"], "U1")
        self.assertAlmostEqual(warnings[0]["pad_dist_mm"], 18.0, places=2)
        self.assertAlmostEqual(warnings[0]["center_dist_mm"], 40.0, places=2)

    def test_power_net_ic_preference_and_no_pad_fallback(self) -> None:
        # C1 (+5V/GND) is 2 mm from U2 (+3V3 only) and 12 mm from U1 (+5V) -> must measure to U1 (12 mm > 5 mm)
        fps = [
            {
                "ref": "U1",
                "at": (20.0, 0.0),
                "value": "LDO",
                "dnp": False,
                "nets": ["+5V", "GND"],
                "pads": [{"at": (18.0, 0.0), "net": "+5V"}, {"at": (20.0, 0.0), "net": "GND"}],
            },
            {
                "ref": "U2",
                "at": (4.0, 0.0),
                "value": "MCU",
                "dnp": False,
                "nets": ["+3V3", "GND"],
                "pads": [{"at": (4.0, 0.0), "net": "+3V3"}],
            },
            {
                "ref": "C1",
                "at": (6.0, 0.0),
                "value": "100nF",
                "dnp": False,
                "nets": ["+5V", "GND"],
                "pads": [{"at": (6.0, 0.0), "net": "+5V"}, {"at": (5.0, 0.0), "net": "GND"}],
            },
        ]
        warnings = audit_si_emc.check_decoupling_caps(fps, max_dist_mm=5.0)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["nearest_ic"], "U1")
        self.assertAlmostEqual(warnings[0]["pad_dist_mm"], 12.0, places=2)

    def test_underscore_delimited_dnp_values_detected_and_skipped(self) -> None:
        pcb = """(kicad_pcb (version 20240108)
  (net 1 "GND")
  (net 2 "+3V3")
  (footprint "Package_QFP:IC" (layer "F.Cu") (at 0 0 0)
    (property "Reference" "U1")
    (property "Value" "MCU")
    (pad "1" smd rect (at 0 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 30 0 0)
    (property "Reference" "C1")
    (property "Value" "100nF_DNP")
    (pad "1" smd rect (at 0 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 35 0 0)
    (property "Reference" "C2")
    (property "Value" "DNP_100nF")
    (pad "1" smd rect (at 0 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 40 0 0)
    (property "Reference" "C3")
    (property "Value" "100nF_X7R")
    (pad "1" smd rect (at 0 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
)"""
        data = audit_si_emc.extract_board_data(audit_si_emc.parse_sexp(pcb))
        by_ref = {fp["ref"]: fp for fp in data["footprints"]}
        self.assertTrue(by_ref["C1"]["dnp"])
        self.assertTrue(by_ref["C2"]["dnp"])
        self.assertFalse(by_ref["C3"]["dnp"])

        warnings = audit_si_emc.check_decoupling_caps(data["footprints"], max_dist_mm=5.0)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["cap"], "C3")


class TestAuditSiEmcCliE2E(unittest.TestCase):
    def test_cli_clean_and_failing_boards_with_strict_and_json_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            clean_pcb = root / "clean.kicad_pcb"
            clean_pcb.write_text(
                """\ufeff; Clean board fixture
(kicad_pcb (version 20240108)
  (general (thickness 1.6))
  (net 1 "GND")
  (net 2 "+3V3")
  (net 3 "USB_P")
  (net 4 "USB_N")
  (net 5 "CLK")
  # 135 deg chamfer + 90 deg T-junction on CLK
  (segment (start 0 0) (end 5 0) (width 0.2) (layer "F.Cu") (net 5))
  (segment (start 5 0) (end 7 2) (width 0.2) (layer "F.Cu") (net 5))
  (segment (start 20 0) (end 30 0) (width 0.2) (layer "F.Cu") (net 5))
  (segment (start 30 0) (end 40 0) (width 0.2) (layer "F.Cu") (net 5))
  (segment (start 30 0) (end 30 10) (width 0.2) (layer "F.Cu") (net 5))
  # Differential pair matched with 45-deg R=5mm arc (3.926991 mm) + via
  (segment (start 0 20) (end 10 20) (width 0.2) (layer "F.Cu") (net 3))
  (arc (start 10 20) (mid 11.913417 20.380602) (end 13.535534 21.464466) (width 0.2) (layer "F.Cu") (net 3))
  (via (at 13.535534 21.464466) (layers "F.Cu" "B.Cu") (net 3))
  (segment (start 0 25) (end 13.926991 25) (width 0.2) (layer "F.Cu") (net 4))
  (via (at 13.926991 25) (layers "F.Cu" "B.Cu") (net 4))
  # Return GND vias near high-speed vias
  (via (at 13.5 22.0) (layers "F.Cu" "B.Cu") (net 1))
  (via (at 14.0 25.5) (layers "F.Cu" "B.Cu") (net 1))
  # Non-crossing diagonal segment with AABB overlapping keepout [50, 50, 60, 60]
  (segment (start 45 54) (end 54 45) (width 0.2) (layer "F.Cu") (net 5))
  # Rotated IC + nearby 100nF decoupling cap + distant 10uF bulk cap
  (footprint "Package_QFP:IC" (layer "F.Cu") (at 80 80 90)
    (property "Reference" "U1")
    (property "Value" "MCU")
    (pad "1" smd rect (at 10 0) (net 2 "+3V3"))
    (pad "2" smd rect (at -10 0) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 80 67 0)
    (property "Reference" "C1")
    (property "Value" "100nF")
    (pad "1" smd rect (at 0 1) (net 2 "+3V3"))
    (pad "2" smd rect (at 0 -1) (net 1 "GND"))
  )
  (footprint "Capacitor_SMD:C_0805" (layer "F.Cu") (at 10 90 0)
    (property "Reference" "C2")
    (property "Value" "10uF")
    (pad "1" smd rect (at -1 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
)""",
                encoding="utf-8",
            )
            clean_json = root / "clean_report.json"
            res_clean = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb", str(clean_pcb),
                    "--keepout", "50,50,60,60",
                    "--max-cap-dist-mm", "5.0",
                    "--strict",
                    "--out-json", str(clean_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_clean.returncode, 0, msg=res_clean.stdout + res_clean.stderr)
            report_clean = json.loads(clean_json.read_text(encoding="utf-8"))
            self.assertEqual(report_clean["summary"]["arcs_count"], 1)
            self.assertEqual(report_clean["summary"]["acute_or_90deg_bends"], 0)
            self.assertEqual(report_clean["summary"]["diff_pair_skew_warnings"], 0)
            self.assertEqual(report_clean["summary"]["missing_return_vias"], 0)
            self.assertEqual(report_clean["summary"]["far_decoupling_caps"], 0)
            self.assertEqual(report_clean["summary"]["keepout_intrusions"], 0)

            bad_pcb = root / "bad.kicad_pcb"
            bad_pcb.write_text(
                """(kicad_pcb (version 20240108)
  (general (thickness 1.6))
  (net 1 "GND")
  (net 2 "+3V3")
  (net 3 "RF_SIG")
  # 0.2 mm 90-deg bend (caught on HS net)
  (segment (start 0 0) (end 0.2 0) (width 0.15) (layer "F.Cu") (net 3))
  (segment (start 0.2 0) (end 0.2 0.2) (width 0.15) (layer "F.Cu") (net 3))
  # Crossing diagonal into keepout [50, 50, 60, 60]
  (segment (start 45 65) (end 65 45) (width 0.2) (layer "F.Cu") (net 3))
  # Far 1uF cap
  (footprint "Package_QFP:IC" (layer "F.Cu") (at 80 80 0)
    (property "Reference" "U1")
    (property "Value" "MCU")
    (pad "1" smd rect (at 0 0) (net 2 "+3V3"))
  )
  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 95 80 0)
    (property "Reference" "C1")
    (property "Value" "1uF")
    (pad "1" smd rect (at 0 0) (net 2 "+3V3"))
    (pad "2" smd rect (at 1 0) (net 1 "GND"))
  )
)""",
                encoding="utf-8",
            )
            bad_json = root / "bad_report.json"
            res_bad = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb", str(bad_pcb),
                    "--keepout", "50,50,60,60",
                    "--max-cap-dist-mm", "5.0",
                    "--strict",
                    "--out-json", str(bad_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bad.returncode, 1)
            report_bad = json.loads(bad_json.read_text(encoding="utf-8"))
            self.assertEqual(report_bad["summary"]["acute_or_90deg_bends"], 1)
            self.assertEqual(report_bad["summary"]["keepout_intrusions"], 1)
            self.assertEqual(report_bad["summary"]["far_decoupling_caps"], 1)
            self.assertEqual(report_bad["findings"]["far_decoupling_caps"][0]["pad_dist_mm"], 15.0)


class TestTier5AdversarialAuditSiEmc(unittest.TestCase):
    def test_cli_malformed_nonfinite_keepout_and_empty_pcb_fail_cleanly(self) -> None:
        clean_pcb = REPO_ROOT / "tests" / "fixtures" / "golden_clean_hs_4l.kicad_pcb"
        for bad_ko in ("a,b,c,d", "1,2,3,nan", "1,inf,3,4", "1,2,3"):
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(clean_pcb), "--keepout", bad_ko],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1, msg=f"Expected exit 1 for --keepout {bad_ko}")
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            empty_pcb = Path(tmp) / "comment_only.kicad_pcb"
            empty_pcb.write_text("; comment only\n# hash comment\n", encoding="utf-8")
            res_empty = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(empty_pcb)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_empty.returncode, 1)
            self.assertIn("[FAIL]", res_empty.stdout)
            self.assertNotIn("Traceback", res_empty.stderr)

    def test_diff_skew_plus_minus_suffixes_pass_and_fail(self) -> None:
        # Pass cases: D+/D- and USB_D+/USB_D- within 0.5mm limit
        segs_ok = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "D+", "width": 0.2},
            {"start": (0.0, 1.0), "end": (10.3, 1.0), "layer": "F.Cu", "net": "D-", "width": 0.2},
            {"start": (0.0, 3.0), "end": (15.0, 3.0), "layer": "F.Cu", "net": "USB_D+", "width": 0.2},
            {"start": (0.0, 4.0), "end": (15.4, 4.0), "layer": "F.Cu", "net": "USB_D-", "width": 0.2},
        ]
        self.assertEqual(audit_si_emc.check_diff_skew(segs_ok, 0.5), [])

        # Fail cases: D+/D- (skew 1.0) and USB_D+/USB_D- (skew 1.2)
        segs_bad = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "D+", "width": 0.2},
            {"start": (0.0, 1.0), "end": (11.0, 1.0), "layer": "F.Cu", "net": "D-", "width": 0.2},
            {"start": (0.0, 3.0), "end": (15.0, 3.0), "layer": "F.Cu", "net": "USB_D+", "width": 0.2},
            {"start": (0.0, 4.0), "end": (16.2, 4.0), "layer": "F.Cu", "net": "USB_D-", "width": 0.2},
        ]
        warnings = audit_si_emc.check_diff_skew(segs_bad, 0.5)
        by_pair = {w["pair"]: w for w in warnings}
        self.assertEqual(set(by_pair.keys()), {"D", "USB_D"})
        self.assertAlmostEqual(by_pair["D"]["skew_mm"], 1.0, places=2)
        self.assertAlmostEqual(by_pair["USB_D"]["skew_mm"], 1.2, places=2)

    def test_hs_keywords_and_arc_segment_corners(self) -> None:
        for name in ("SPI_CS", "QSPI_IO0", "LVDS_P", "CAN_H", "MIPI_D0_P"):
            self.assertTrue(audit_si_emc.is_high_speed_name(name), msg=f"Expected HS match for {name}")
        self.assertFalse(audit_si_emc.is_high_speed_name("LED_STAT"))

        vias = [{"at": (10.0, 10.0), "net": "SPI_CS"}, {"at": (15.0, 10.0), "net": "LVDS_P"}]
        self.assertEqual(len(audit_si_emc.check_return_vias(vias, 2.0)), 2)

        # Tangent arc transition (180 deg) -> clean; 90-deg segment+arc corner -> flagged
        segs_tangent = [{"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "CLK", "width": 0.2}]
        arcs_tangent = [
            {
                "start": (10.0, 0.0),
                "mid": (10.0 + 5.0 * math.sin(math.pi / 4), 5.0 - 5.0 * math.cos(math.pi / 4)),
                "end": (15.0, 5.0),
                "layer": "F.Cu",
                "net": "CLK",
                "width": 0.2,
            }
        ]
        self.assertEqual(audit_si_emc.check_acute_bends(segs_tangent, arcs=arcs_tangent), [])

        # 90-deg corner: segment (0,0)->(10,0) meets arc starting at (10,0) with center (15,0) going toward (15,5)
        arcs_90 = [
            {
                "start": (10.0, 0.0),
                "mid": (15.0 - 5.0 * math.cos(math.pi / 4), 5.0 * math.sin(math.pi / 4)),
                "end": (15.0, 5.0),
                "layer": "F.Cu",
                "net": "CLK",
                "width": 0.2,
            }
        ]
        hits = audit_si_emc.check_acute_bends(segs_tangent, arcs=arcs_90)
        self.assertEqual(len(hits), 1)
        self.assertAlmostEqual(hits[0]["angle_deg"], 90.0, places=1)

    def test_si002_kicad_pro_netclass_filtering_suppresses_non_diff_false_positives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "board.kicad_pcb"
            pro = tdir / "board.kicad_pro"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "LED_P") (net 2 "LED_N")\n'
                '  (net 3 "USB_D_P") (net 4 "USB_D_N")\n'
                '  (segment (start 0 0) (end 5 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 2) (end 15 2) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 0 5) (end 10 5) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (segment (start 0 7) (end 12 7) (width 0.2) (layer "F.Cu") (net 4))\n'
                ')\n',
                encoding="utf-8",
            )
            pro.write_text(
                json.dumps(
                    {
                        "net_settings": {
                            "netclass_assignments": {
                                "LED_P": ["DEFAULT"],
                                "LED_N": ["DEFAULT"],
                                "USB_D_P": ["USB_DIFF"],
                                "USB_D_N": ["USB_DIFF"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            out_json = tdir / "audit.json"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--out-json", str(out_json)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            skew_pairs = [item["pair"] for item in rep["findings"]["diff_pair_skew_warnings"]]
            self.assertEqual(skew_pairs, ["USB_D"])

    def test_si005_native_pcb_keepout_zone_polygon_and_layer_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "native_ko.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "RF_SIG") (net 2 "OK_B") (net 3 "POUR_ONLY_SIG")\n'
                '  (zone (net 0) (net_name "") (name "RF_ANT_KO") (layers "F.Cu")\n'
                '    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))\n'
                '    (polygon (pts (xy 20 10) (xy 40 10) (xy 30 30))))\n'
                '  (zone (net 0) (net_name "") (name "POUR_ONLY_KO") (layers "F.Cu" "B.Cu")\n'
                '    (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
                '    (polygon (pts (xy 50 10) (xy 70 10) (xy 70 30) (xy 50 30))))\n'
                '  (segment (start 25 15) (end 35 15) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 25 15) (end 35 15) (width 0.2) (layer "B.Cu") (net 2))\n'
                '  (segment (start 55 15) (end 65 15) (width 0.2) (layer "F.Cu") (net 3))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = tdir / "ko.json"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--strict", "--out-json", str(out_json)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            hits = rep["findings"]["keepout_intrusions"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["net"], "RF_SIG")
            self.assertEqual(hits[0]["zone_name"], "RF_ANT_KO")
            self.assertEqual(hits[0]["source"], "pcb_keepout_zone")

    def test_si006_forbid_diff_vias_bad_clean_and_waive(self) -> None:
        bad_pcb = REPO_ROOT / "tests" / "fixtures" / "si006_diff_via_bad.kicad_pcb"
        clean_pcb = REPO_ROOT / "tests" / "fixtures" / "si006_diff_via_clean.kicad_pcb"
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Clean fixture passes strict with --forbid-diff-vias
            res_clean = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(clean_pcb), "--forbid-diff-vias", "--strict"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_clean.returncode, 0, msg=res_clean.stdout + res_clean.stderr)

            # Bad fixture triggers 2 SI-006 findings under --forbid-diff-vias --strict
            bad_json = tdir / "bad_si006.json"
            res_bad = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb", str(bad_pcb),
                    "--forbid-diff-vias",
                    "--strict",
                    "--out-json", str(bad_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bad.returncode, 1)
            rep = json.loads(bad_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["rule_catalog"]["SI-006"]["severity"], "error")
            self.assertEqual(rep["summary"]["diff_pair_vias"], 2)
            self.assertEqual({f["net"] for f in rep["findings"]["diff_pair_vias"]}, {"USB_D_P", "USB_D_N"})
            self.assertTrue(all(f["severity"] == "error" for f in rep["findings"]["diff_pair_vias"]))

            # Targeted waiver resolves SI-006 cleanly
            res_waived = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb", str(bad_pcb),
                    "--forbid-diff-vias",
                    "--waive-rule", "SI-006@USB_D:Approved layer transition with adjacent return via",
                    "--strict",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_waived.returncode, 0, msg=res_waived.stdout + res_waived.stderr)


class TestPhase1SiEmcCalibration(unittest.TestCase):
    def test_si001_gnd_90deg_ignored_acute_error_and_strict_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "si001.kicad_pcb"
            pro = tdir / "si001.kicad_pro"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 1 "GND") (net 2 "RF_TX")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.55) (layer "In1.Cu") (net 1))\n'
                '  (segment (start 10 0) (end 10 10) (width 0.55) (layer "In1.Cu") (net 1))\n'
                '  (segment (start 20 0) (end 25 0) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 25 0) (end 25 5) (width 0.2) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            pro.write_text(
                json.dumps({"net_settings": {"netclass_assignments": {"GND": ["POWER"], "RF_TX": ["RF_50"]}}}),
                encoding="utf-8",
            )
            out_json = tdir / "si001.json"
            # --strict does NOT block warnings (only RF_TX 90-deg warning; In1.Cu GND 90-deg is excluded)
            res_strict = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--strict", "--out-json", str(out_json)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_strict.returncode, 0, msg=res_strict.stdout + res_strict.stderr)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["error_count"], 0)
            self.assertEqual(rep["summary"]["warning_count"], 1)
            self.assertEqual(rep["findings"]["acute_or_90deg_bends"][0]["net"], "RF_TX")

            # --strict-warnings blocks warnings
            res_sw = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--strict-warnings"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_sw.returncode, 1)

            # < 85 deg acid trap on GND triggers error even under --strict
            pcb_acute = tdir / "acute.kicad_pcb"
            pcb_acute.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power))\n'
                '  (net 1 "GND")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.55) (layer "In1.Cu") (net 1))\n'
                '  (segment (start 10 0) (end 5 5) (width 0.55) (layer "In1.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            res_acute = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb_acute), "--strict"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_acute.returncode, 1)

    def test_si003_netclass_filtering_and_pth_gnd_pad(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "si003.kicad_pcb"
            pro = tdir / "si003.kicad_pro"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "GND") (net 2 "UART0_TX") (net 3 "ETH_LED_ACT") (net 4 "USB_CC1") (net 5 "SPI_SCK")\n'
                '  (via (at 10 10) (layers "F.Cu" "B.Cu") (net 2))\n'
                '  (via (at 20 10) (layers "F.Cu" "B.Cu") (net 3))\n'
                '  (via (at 30 10) (layers "F.Cu" "B.Cu") (net 4))\n'
                '  (via (at 50 10) (layers "F.Cu" "B.Cu") (net 5))\n'
                '  (footprint "Conn:Hdr" (layer "F.Cu") (at 51.0 10.0 0)\n'
                '    (property "Reference" "J1") (property "Value" "HDR")\n'
                '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (layers "*.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            pro.write_text(
                json.dumps(
                    {
                        "net_settings": {
                            "netclass_assignments": {
                                "UART0_TX": ["LOGIC"],
                                "ETH_LED_ACT": ["DEFAULT"],
                                "USB_CC1": ["DEFAULT"],
                                "SPI_SCK": ["SPI"],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            out_json = tdir / "si003.json"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--strict-warnings", "--out-json", str(out_json)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["missing_return_vias"], 0)

    def test_si004_connector_inductor_and_ic_mod_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "si004.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "GND") (net 2 "+3V3")\n'
                '  (footprint "Pkg:QFN" (layer "F.Cu") (at 50 50 0)\n'
                '    (property "Reference" "MOD1") (property "Value" "ESP32")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "+3V3"))\n'
                '    (pad "2" smd rect (at 1 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Conn:RJ45" (layer "F.Cu") (at 10 10 0)\n'
                '    (property "Reference" "J_ETH") (property "Value" "RJ45")\n'
                '    (pad "1" thru_hole rect (at 0 0) (size 1.2 1.2) (layers "*.Cu") (net 2 "+3V3"))\n'
                '  )\n'
                '  (footprint "Cap:C0603" (layer "F.Cu") (at 12 10 0)\n'
                '    (property "Reference" "C1") (property "Value" "100nF")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "+3V3"))\n'
                '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Cap:C0603" (layer "F.Cu") (at 51 50 0)\n'
                '    (property "Reference" "C2") (property "Value" "100nF")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "+3V3"))\n'
                '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--max-cap-dist-mm", "5.0", "--strict-warnings"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_si005_keepout_catches_via_and_pad_and_rejects_waivers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "ko_vp.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
                '  (net 1 "GND") (net 2 "SIG")\n'
                '  (zone (net 0) (net_name "") (name "RF_KEEPOUT") (layers "F.Cu" "B.Cu")\n'
                '    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))\n'
                '    (polygon (pts (xy 10 10) (xy 30 10) (xy 30 30) (xy 10 30)))\n'
                '  )\n'
                '  (via (at 15 15) (size 0.6) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (footprint "R:R0603" (layer "F.Cu") (at 22 22 0)\n'
                '    (property "Reference" "R1") (property "Value" "10k")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = tdir / "ko_vp.json"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--strict", "--out-json", str(out_json)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            kinds = {item["kind"] for item in rep["findings"]["keepout_intrusions"]}
            self.assertEqual(kinds, {"via", "pad"})

            # Waiving SI-005 must be rejected
            res_si005_waive = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--waive-rule", "SI-005@RF_KEEPOUT:Allow"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_si005_waive.returncode, 1)

            # Blank-target wildcard waiver must be rejected
            res_blank_waive = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb), "--waive-rule", "SI-004:Allow all"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_blank_waive.returncode, 1)

    def test_si002_blacklist_tiered_limits_and_termination_stub_exclusion(self) -> None:
        pairs = audit_si_emc.extract_diff_pairs(
            ["DISP", "DISN", "BTN_UP", "BTN_UN", "LED_P", "LED_N", "ETH_TXP", "ETH_TXN", "USB_D+", "USB_D-"]
        )
        self.assertEqual(set(pairs.keys()), {"ETH_TX", "USB_D"})

        # Termination resistor R_TERM (3 mm stub) on ETH_TXP must not trigger false skew
        segs = [
            {"start": (0.0, 0.0), "end": (20.0, 0.0), "layer": "F.Cu", "net": "ETH_TXP", "width": 0.15},
            {"start": (18.0, 0.0), "end": (18.0, 4.0), "layer": "F.Cu", "net": "ETH_TXP", "width": 0.15},
            {"start": (0.0, 1.0), "end": (20.4, 1.0), "layer": "F.Cu", "net": "ETH_TXN", "width": 0.15},
        ]
        fps = [
            {
                "ref": "U1", "dnp": False,
                "pads": [
                    {"at": (0.0, 0.0), "net": "ETH_TXP", "type": "smd", "layers": ["F.Cu"]},
                    {"at": (0.0, 1.0), "net": "ETH_TXN", "type": "smd", "layers": ["F.Cu"]},
                ],
            },
            {
                "ref": "J1", "dnp": False,
                "pads": [
                    {"at": (20.0, 0.0), "net": "ETH_TXP", "type": "smd", "layers": ["F.Cu"]},
                    {"at": (20.4, 1.0), "net": "ETH_TXN", "type": "smd", "layers": ["F.Cu"]},
                ],
            },
            {
                "ref": "R10", "dnp": False,
                "pads": [{"at": (18.0, 4.0), "net": "ETH_TXP", "type": "smd", "layers": ["F.Cu"]}],
            },
        ]
        pro_nc = {"ETH_TXP": {"ETH_DIFF"}, "ETH_TXN": {"ETH_DIFF"}}
        self.assertEqual(
            audit_si_emc.check_diff_skew(
                segs, None, pro_netclasses=pro_nc, footprints=fps, skew_metric="main"
            ),
            [],
        )
        both_warns = audit_si_emc.check_diff_skew(
            segs, None, pro_netclasses=pro_nc, footprints=fps, skew_metric="both"
        )
        self.assertEqual(len(both_warns), 1)
        self.assertAlmostEqual(both_warns[0]["skew_main_mm"], 0.4, places=2)
        self.assertAlmostEqual(both_warns[0]["skew_total_kicad_mm"], 3.6, places=2)

    def test_real_board_regressions_netclass_fallback_leaf_matching_dpdm_and_qfb_targets(self) -> None:
        from scripts._pipeline import diagnostics, power_integrity as pi

        # Default-only .kicad_pro pattern must not disable PI-001, SI-002, or SI-003 heuristics
        default_pat = [("GND", "Default")]
        self.assertTrue(pi.is_power_audit_net("/5V", pro_patterns=default_pat))
        self.assertTrue(pi.is_power_audit_net("GND", pro_patterns=default_pat))
        pairs = audit_si_emc.extract_diff_pairs(
            [
                "/ESP32/USB_D+", "/ESP32/USB_D-",
                "/mcu/usb/power/DP", "/mcu/usb/power/DM",
                "USB_DP", "USB_DM",
                "USB0_DP", "USB0_DM",
                "/Fan/TEMP_P", "/Fan/TEMP_N",
                "/Fan/TEMP_DP", "/Fan/TEMP_DN",
            ],
            pro_patterns=default_pat,
        )
        self.assertEqual(
            set(pairs.keys()),
            {"/ESP32/USB_D", "/mcu/usb/power/D", "USB_D", "USB0_D", "/Fan/TEMP", "/Fan/TEMP_D"},
        )
        self.assertEqual(
            len(audit_si_emc.check_return_vias([{"at": (10.0, 10.0), "net": "/USB_N"}], 2.0, pro_patterns=default_pat)),
            1,
        )

        # Explicit rail_currents_a must always be audited even if NetClass is non-POWER
        board_data = {
            "copper_layers": ["F.Cu", "B.Cu"],
            "segments": [{"start": (0.0, 0.0), "end": (10.0, 0.0), "width": 0.2, "layer": "F.Cu", "net": "CUSTOM_RAIL"}],
            "arcs": [],
            "vias": [],
            "copper_zones": [],
            "footprints": [],
        }
        pi_res = pi.check_power_copper_necking(
            board_data,
            pro_netclasses={"CUSTOM_RAIL": {"LOGIC"}, "+5V": {"POWER"}},
            params=pi.resolve_power_audit_params(rail_currents_a={"CUSTOM_RAIL": 2.0}),
        )
        self.assertEqual([r["net"] for r in pi_res["rails"]], ["CUSTOM_RAIL"])

        # Leaf-node power & HS matching
        for pwr_ok in ("VAA", "VDDA", "+15V", "-15V", "LS_3V3", "/BM1370/0V8", "/5V"):
            self.assertTrue(pi.is_power_audit_net(pwr_ok), msg=pwr_ok)
            self.assertTrue(audit_si_emc.is_pwr_name(pwr_ok), msg=pwr_ok)
        for pwr_no in ("/mcu/usb/power/VBUSCTRL", "/PG_{VBUS}", "/IO Banks/Bank A/Vin+", "/IO Banks/Bank A/Vin-"):
            self.assertFalse(pi.is_power_audit_net(pwr_no), msg=pwr_no)
            self.assertFalse(audit_si_emc.is_pwr_name(pwr_no), msg=pwr_no)

        for hs_ok in ("/USB_N", "/mcu/usb/power/DP", "/mcu/usb/power/DM", "SSP1_SCK", "RX"):
            self.assertTrue(audit_si_emc.is_high_speed_name(hs_ok), msg=hs_ok)
        for hs_no in (
            "/mcu/usb/power/RESET",
            "/mcu/usb/power/I2C1_SCL",
            "/mcu/usb/power/VBUS",
            "/USB/CC1",
            "MIXER_RESETX",
            "RXENABLE",
            "/frontend/!ANT_BIAS",
            "!TX_AMP_PWR",
        ):
            self.assertFalse(audit_si_emc.is_high_speed_name(hs_no), msg=hs_no)

        # SI-004 includes Q* and FB* as decoupling targets
        fps_q = [
            {
                "ref": "Q3", "at": (10.0, 0.0), "dnp": False, "nets": ["VCC"],
                "pads": [{"num": "1", "at": (10.0, 0.0), "net": "VCC"}],
            },
            {
                "ref": "C167", "at": (12.0, 0.0), "value": "100nF", "dnp": False, "nets": ["VCC", "GND"],
                "pads": [
                    {"num": "1", "at": (12.0, 0.0), "net": "VCC"},
                    {"num": "2", "at": (13.0, 0.0), "net": "GND"},
                ],
            },
        ]
        self.assertEqual(audit_si_emc.check_decoupling_caps(fps_q, max_dist_mm=5.0), [])

        # diagnostics.py propagates SI-001 severity="error" as priority="high"
        suggestions: list[dict] = []
        diagnostics._suggest_si_repairs(
            {
                "findings": {
                    "acute_or_90deg_bends": [
                        {"net": "SIG", "layer": "F.Cu", "at_mm": [1.0, 2.0], "angle_deg": 45.0, "severity": "error"},
                        {"net": "CLK", "layer": "F.Cu", "at_mm": [3.0, 4.0], "angle_deg": 90.0, "severity": "warning"},
                    ]
                }
            },
            suggestions,
        )
        self.assertEqual(suggestions[0]["priority"], "high")
        self.assertEqual(suggestions[0]["severity"], "error")
        self.assertEqual(suggestions[1]["priority"], "medium")
        self.assertEqual(suggestions[1]["severity"], "warning")

    def test_blind_test_regressions_si001_0deg_pi001_batt_fb_hdmi_and_si003_power_skip(self) -> None:
        from scripts._pipeline import power_integrity as pi

        # [SI-001] 0.0 deg collinear overlap on HS nets must not fall through into warning
        for hs_net in ("UART_TX", "/Compute module/USB.D_N"):
            overlap = [
                {"net": hs_net, "layer": "F.Cu", "start": (0.0, 0.0), "end": (10.0, 0.0)},
                {"net": hs_net, "layer": "F.Cu", "start": (10.0, 0.0), "end": (4.0, 0.0)},
            ]
            self.assertEqual(audit_si_emc.check_acute_bends(overlap), [], msg=hs_net)

        bend_90 = [
            {"net": "UART_TX", "layer": "F.Cu", "start": (0.0, 0.0), "end": (10.0, 0.0)},
            {"net": "UART_TX", "layer": "F.Cu", "start": (10.0, 0.0), "end": (10.0, 10.0)},
        ]
        hits_90 = audit_si_emc.check_acute_bends(bend_90)
        self.assertEqual(len(hits_90), 1)
        self.assertEqual(hits_90[0]["severity"], "warning")

        # [PI-001] +BATT/VBAT/VBATT included; FB_* and *.{CEC,HPD,SCL,SDA} excluded
        for pwr_ok in ("+BATT", "VBAT", "VBATT", "/Power/+BATT"):
            self.assertTrue(pi.is_power_audit_net(pwr_ok), msg=pwr_ok)
            self.assertTrue(audit_si_emc.is_pwr_name(pwr_ok), msg=pwr_ok)
        for pwr_no in (
            "/Supply/FB_3V3",
            "/Supply/FB_5V",
            "/Compute module/Pf_5V.CEC",
            "/Compute module/Pf_5V.HPD",
            "/Compute module/Pf_5V.SCL",
            "/Compute module/Pf_5V.SDA",
        ):
            self.assertFalse(pi.is_power_audit_net(pwr_no), msg=pwr_no)
            self.assertFalse(audit_si_emc.is_pwr_name(pwr_no), msg=pwr_no)

        # [SI-003] power-net vias must be skipped even when leaf starts with USB_
        vias = [
            {"at": (10.0, 10.0), "net": "/USB/USB_3V3"},
            {"at": (12.0, 10.0), "net": "/USB/USB_1V2"},
            {"at": (14.0, 10.0), "net": "/USB_N"},
        ]
        ret_hits = audit_si_emc.check_return_vias(vias, 2.0)
        self.assertEqual([h["net"] for h in ret_hits], ["/USB_N"])


if __name__ == "__main__":
    unittest.main()
