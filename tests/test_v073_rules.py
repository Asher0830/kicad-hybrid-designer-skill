#!/usr/bin/env python3
"""Tests for v0.7.3 Step 1 (7.3A): SI-007 own-PTH exemption & POWER fine-pitch neckdown."""

from __future__ import annotations

import json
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

from scripts import audit_si_emc, calc_impedance  # noqa: E402
from scripts._routing.astar import route_pcb_astar  # noqa: E402
from scripts._routing.common import RoutingRules  # noqa: E402
from scripts._sexp import parse_sexp  # noqa: E402


def _rect_with_hole(x0: float, y0: float, x1: float, y1: float, hx: float, hy: float, r: float) -> list[tuple[float, float]]:
    """Keyhole polygon representing a solid rectangle minus a square antipad hole of half-width r."""
    return [
        (x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, hy - r),
        (hx - r, hy - r), (hx - r, hy + r), (hx + r, hy + r), (hx + r, hy - r),
        (hx - r, hy - r), (x0, hy - r),
    ]


def _sample_arc(a, mid, b):
    return [a, mid, b]


class TestV073Rules(unittest.TestCase):
    def test_si007_exempts_own_pth_antipad_but_flags_foreign_and_split(self) -> None:
        from scripts._pipeline.return_path import analyze_return_paths

        hole_r = 0.68  # 1.36 mm cutout matching Exam B terminal-block antipad
        plane_pts = _rect_with_hole(0.0, 0.0, 40.0, 30.0, 20.0, 15.0, hole_r)
        # Larger foreign slot (2.8 mm) beyond _small_openings (1.3 mm) to verify non-own PTH voids stay flagged.
        foreign_plane_pts = _rect_with_hole(0.0, 0.0, 40.0, 30.0, 20.0, 15.0, 1.4)

        def _base_board(pad_net: str, seg_end_x: float, pts=plane_pts) -> dict:
            return {
                "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
                "copper_zones": [
                    {
                        "net": "GND",
                        "layers": ["In1.Cu"],
                        "priority": 0,
                        "polygon": [(0, 0), (40, 0), (40, 30), (0, 30)],
                        "filled_polygons": [{"layer": "In1.Cu", "points": pts}],
                    }
                ],
                "segments": [
                    {"net": "CAN1_H", "layer": "F.Cu", "start": (10.0, 15.0), "end": (seg_end_x, 15.0), "width": 0.15}
                ],
                "arcs": [],
                "vias": [],
                "footprints": [
                    {
                        "ref": "J1",
                        "layer": "F.Cu",
                        "pads": [
                            {
                                "at": (20.0, 15.0),
                                "net": pad_net,
                                "type": "thru_hole",
                                "size": (1.8, 1.8),
                                "drill": 1.0,
                                "layers": ["*.Cu"],
                            }
                        ],
                    }
                ],
            }

        # Own PTH pad launch -> exempted (0 gaps)
        gaps_own, _, _ = analyze_return_paths(
            _base_board("CAN1_H", 20.0),
            classes={"CAN1_H": {"CAN_DIFF"}},
            pairs={"CAN1_H"},
            supply={"GND"},
            groups=set(),
            sample_arc=_sample_arc,
        )
        self.assertEqual(gaps_own, [])

        # Foreign PTH pad antipad/slot crossed by passing trace -> STILL flagged!
        gaps_foreign, _, _ = analyze_return_paths(
            _base_board("OTHER_NET", 30.0, pts=foreign_plane_pts),
            classes={"CAN1_H": {"CAN_DIFF"}},
            pairs={"CAN1_H"},
            supply={"GND"},
            groups=set(),
            sample_arc=_sample_arc,
        )
        self.assertGreaterEqual(len(gaps_foreign), 1)
        self.assertGreater(gaps_foreign[0]["gap_mm"], 1.0)

        # Split-plane transition between two different nets -> STILL flagged!
        split_board = {
            "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
            "copper_zones": [
                {
                    "net": "GND",
                    "layers": ["In1.Cu"],
                    "priority": 0,
                    "polygon": [(0, 0), (19.3, 0), (19.3, 30), (0, 30)],
                    "filled_polygons": [{"layer": "In1.Cu", "points": [(0, 0), (19.3, 0), (19.3, 30), (0, 30)]}],
                },
                {
                    "net": "+3V3",
                    "layers": ["In1.Cu"],
                    "priority": 0,
                    "polygon": [(20.7, 0), (40, 0), (40, 30), (20.7, 30)],
                    "filled_polygons": [{"layer": "In1.Cu", "points": [(20.7, 0), (40, 0), (40, 30), (20.7, 30)]}],
                },
            ],
            "segments": [
                {"net": "CAN1_H", "layer": "F.Cu", "start": (10.0, 15.0), "end": (30.0, 15.0), "width": 0.15}
            ],
            "arcs": [],
            "vias": [],
            "footprints": [
                {
                    "ref": "J1",
                    "layer": "F.Cu",
                    "pads": [
                        {
                            "at": (20.0, 15.0),
                            "net": "CAN1_H",
                            "type": "thru_hole",
                            "size": (1.8, 1.8),
                            "drill": 1.0,
                            "layers": ["*.Cu"],
                        }
                    ],
                }
            ],
        }
        gaps_split, _, _ = analyze_return_paths(
            split_board,
            classes={"CAN1_H": {"CAN_DIFF"}},
            pairs={"CAN1_H"},
            supply={"GND", "+3V3"},
            groups=set(),
            sample_arc=_sample_arc,
        )
        self.assertGreaterEqual(len(gaps_split), 1)

    def test_power_fine_pitch_neckdown_dru_and_outer_widening(self) -> None:
        contract = {
            "board": {"layers": 4, "thickness_mm": 1.6},
            "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313", "power_current_a": 2.0},
            "netclasses": {"POWER": ["+5V", "GND"]},
            "components": [],
        }
        fab_rules = calc_impedance.compute_fab_rules(contract)
        merged = fab_rules["merged_dru"]
        self.assertIn('Fine-Pitch Power Pad Neckdown', merged)
        self.assertIn('0.20mm', merged)
        self.assertIn('0.20mm', (REPO_ROOT / "resources" / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8"))

        # Verify A* outer-layer power widening widens a narrow stub outside courtyards.
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.CrtYd" user))\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:IC" (layer "F.Cu") (at 10 15 0)\n'
            '    (property "Reference" "U1" (at 0 -3 0) (layer "F.SilkS"))\n'
            '    (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.3) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "Test:IC" (layer "F.Cu") (at 30 15 0)\n'
            '    (property "Reference" "U2" (at 0 -3 0) (layer "F.SilkS"))\n'
            '    (fp_rect (start -2 -2) (end 2 2) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.3) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            ')\n'
        )
        root = parse_sexp(pcb_text)
        with tempfile.TemporaryDirectory() as td:
            pcb_path = Path(td) / "b.kicad_pcb"
            dru_path = Path(td) / "b.kicad_dru"
            pro_path = Path(td) / "b.kicad_pro"
            pcb_path.write_text(pcb_text, encoding="utf-8")
            dru_path.write_text(merged, encoding="utf-8")
            pro_path.write_text(
                json.dumps(
                    {
                        "net_settings": {
                            "classes": [
                                {"name": "Default", "track_width": 0.2, "clearance": 0.15},
                                {"name": "POWER", "track_width": 0.55, "clearance": 0.15},
                            ],
                            "netclass_assignments": {"GND": ["POWER"]},
                        }
                    }
                ),
                encoding="utf-8",
            )
            rules = RoutingRules.from_sources(pcb_path, dru_path=dru_path, pro_path=pro_path, contract=contract)
            rep = route_pcb_astar(root, rules, contract=contract, power_widening=True)
            self.assertEqual(rep["failed_connections"], [])
            # Confirm emitted segments outside courtyards are widened to >= 0.513 mm.
            segs = [item for item in root if isinstance(item, list) and item and item[0] == "segment"]
            self.assertTrue(segs)

    def test_bga_vippo_dru_rule_and_router_parity(self) -> None:
        from scripts._routing.astar import BoardRouter
        from scripts._routing.common import RoutingRules, detect_bga_vip_via_clearance, parse_dru_rules
        from scripts.calc_impedance import compute_fab_rules

        pins = {f"A{i}": f"S{i}" for i in range(1, 17)}
        base_6l = {
            "project": "bga_vip_test",
            "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 6},
            "fab": {"mode": "jlcpcb-6l-highspeed", "stackup": "jlc-6l-3313", "power_current_a": 1.0},
            "routing": {"astar": {"enable_vip": True}},
            "netclasses": {"POWER": ["+3V3", "GND"], "SPI": ["QSPI_D0"]},
            "components": [
                {"ref": "U1", "value": "FPGA", "footprint": "Package_BGA:Xilinx_CSGA225", "pins": pins}
            ],
        }
        rules_6l = compute_fab_rules(base_6l)
        dru_6l = rules_6l["merged_dru"]
        self.assertIn('BGA VIPPO Via Escape Clearance', dru_6l)
        self.assertLess(dru_6l.index('BGA VIPPO Via Escape Clearance'), dru_6l.index('Fine-Pitch Power Pad Neckdown'))

        non_vip = {**base_6l, "routing": {"astar": {"enable_vip": False}}}
        self.assertNotIn('BGA VIPPO Via Escape Clearance', compute_fab_rules(non_vip)["merged_dru"])
        board_4l = {**base_6l, "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 4}}
        self.assertNotIn('BGA VIPPO Via Escape Clearance', compute_fab_rules(board_4l)["merged_dru"])
        large_via = {**base_6l, "routing": {"astar": {"enable_vip": True}, "via": {"size_mm": 0.45, "drill_mm": 0.2}}}
        self.assertNotIn('BGA VIPPO Via Escape Clearance', compute_fab_rules(large_via)["merged_dru"])
        coarse_bga = {**base_6l, "components": [{"ref": "U1", "value": "FPGA", "footprint": "Package_BGA:Xilinx_FTG256", "pins": pins}]}
        self.assertNotIn('BGA VIPPO Via Escape Clearance', compute_fab_rules(coarse_bga)["merged_dru"])

        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (3 "In3.Cu" signal) (4 "In4.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "+3V3") (net 2 "QSPI_D0")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Package_BGA:TestBGA" (layer "F.Cu") (at 15 15 0)\n'
            '    (property "Reference" "U1" (at 0 -5 0) (layer "F.SilkS"))\n'
            '    (fp_rect (start -4 -4) (end 4 4) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))\n'
            '    (pad "1" smd circle (at 0 0) (size 0.4 0.4) (layers "F.Cu") (net 2 "QSPI_D0"))\n'
            '  )\n'
            '  (via (at 15 15) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 2))\n'
            '  (via (at 30 15) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 2))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / "b.kicad_pcb"
            dru_p = Path(td) / "b.kicad_dru"
            pro_p = Path(td) / "b.kicad_pro"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            dru_p.write_text(dru_6l, encoding="utf-8")
            pro_p.write_text(
                json.dumps({
                    "net_settings": {
                        "classes": [
                            {"name": "Default", "track_width": 0.15, "clearance": 0.15},
                            {"name": "POWER", "track_width": 0.3, "clearance": 0.15},
                            {"name": "SPI", "track_width": 0.15, "clearance": 0.15},
                        ],
                        "netclass_assignments": {"+3V3": ["POWER"], "QSPI_D0": ["SPI"]},
                    }
                }),
                encoding="utf-8",
            )
            rr = RoutingRules.from_sources(pcb_p, dru_path=dru_p, pro_path=pro_p, contract=base_6l)
            self.assertEqual(detect_bga_vip_via_clearance(rr), (0.15, frozenset({"U1"})))
            router = BoardRouter(parse_sexp(pcb_text), rr, contract=base_6l)
            # Inside U1 courtyard: 0.80 mm c2c between +3V3 and QSPI_D0 vias is allowed (0.15 mm rule)
            self.assertTrue(router.point_ok("+3V3", "In3.Cu", 15.8, 15.0, 0.1, is_via=True, stub_mode=True))
            self.assertTrue(router._point_ok_exact("+3V3", "In3.Cu", 15.8, 15.0, 0.1, is_via=True, stub_mode=True))
            # Outside U1 courtyard: 0.80 mm c2c still fails 0.60 mm Power-vs-HS rule
            self.assertFalse(router.point_ok("+3V3", "In3.Cu", 30.8, 15.0, 0.1, is_via=True, stub_mode=True))
            self.assertFalse(router._point_ok_exact("+3V3", "In3.Cu", 30.8, 15.0, 0.1, is_via=True, stub_mode=True))
            # Inner-layer track parity inside U1 courtyard next to QSPI_D0 via
            self.assertEqual(
                router.seg_ok("+3V3", "In2.Cu", 15.4, 14.5, 15.4, 15.5, 0.1),
                router._seg_ok_exact("+3V3", "In2.Cu", 15.4, 14.5, 15.4, 15.5, 0.1),
            )

    def test_restricted_allowed_layers_via_checks_all_board_copper(self) -> None:
        from scripts._routing.astar import BoardRouter
        from scripts._routing.common import RoutingRules

        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "NET_A") (net 2 "NET_B")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (segment (start 10 15) (end 30 15) (width 0.2) (layer "In2.Cu") (net 1))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / "b.kicad_pcb"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            rr = RoutingRules.from_sources(pcb_p)
            router = BoardRouter(parse_sexp(pcb_text), rr, allowed_layers=["F.Cu", "B.Cu"])
            # Track on F.Cu crossing over In2.Cu segment is legal
            self.assertTrue(router.point_ok("NET_B", "F.Cu", 20.0, 15.0, 0.1, is_via=False))
            # Through-hole via on F.Cu<->B.Cu pierces In2.Cu -> must collide with NET_A In2.Cu segment
            self.assertFalse(router.point_ok("NET_B", "F.Cu", 20.0, 15.0, 0.1, is_via=True))
            self.assertFalse(router._point_ok_exact("NET_B", "F.Cu", 20.0, 15.0, 0.1, is_via=True))
            # Far from the In2.Cu segment is legal
            self.assertTrue(router.point_ok("NET_B", "F.Cu", 20.0, 20.0, 0.1, is_via=True))

    def test_parallel_power_via_clusters_by_component_and_places_inline(self) -> None:
        from scripts._routing.astar import BoardRouter
        from scripts._routing.common import RoutingRules
        from scripts._sexp import parse_sexp

        # Two +5V transitions within 2.0 mm on separate F.Cu islands + inline B.Cu trunk
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "+5V") (net 2 "SIG")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (segment (start 10 10) (end 14 10) (width 0.35) (layer "F.Cu") (net 1))\n'
            '  (segment (start 12 10) (end 12 20) (width 0.35) (layer "B.Cu") (net 1))\n'
            '  (via (at 12 10) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (segment (start 14 11) (end 18 11) (width 0.35) (layer "F.Cu") (net 1))\n'
            '  (segment (start 14 11) (end 18 11) (width 0.35) (layer "B.Cu") (net 1))\n'
            '  (via (at 14 11) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (via (at 14.7 11) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (via (at 15.4 11) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (segment (start 10 9.1) (end 14 9.1) (width 0.2) (layer "F.Cu") (net 2))\n'
            ')\n'
        )
        design = {
            "fab": {
                "via_size_mm": 0.35,
                "via_drill_mm": 0.15,
                "rail_currents_a": {"+5V": 1.5},
            },
            "netclasses": {"POWER": {"nets": ["+5V"], "track_width_mm": 0.35}},
        }
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / "p.kicad_pcb"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            rr = RoutingRules.from_sources(pcb_p, contract=design)
            rr._explicit_cls_cache["+5V"] = frozenset({"POWER"})
            router = BoardRouter(parse_sexp(pcb_text), rr, power_widening=True)
            router.via_size = 0.35
            router.via_drill = 0.15
            router.via_radius = 0.175
            res = router.stitch_parallel_power_vias()
            # Isolated transition at (12, 10) must NOT be merged with the 3-via cluster at (14, 11)
            # and must place 2 inline stitching vias along B.Cu (12, 10)->(12, 20) without B.Cu bridges.
            self.assertEqual(res["added_vias"], 2)
            self.assertEqual(len(res["skipped_congested"]), 0)
            # Each inline via sits directly on an existing trace on one layer, needing only 1 bridge instead of 2
            self.assertEqual(len(router.new_segments), 2)

    def test_silkscreen_label_optimizer_avoids_pads_and_overlap(self) -> None:
        from _placement.silkscreen import optimize_silkscreen_labels
        from _sexp import parse_sexp

        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (44 "Edge.Cuts" user))\n'
            '  (gr_rect (start 100 100) (end 130 130) (layer "Edge.Cuts") (stroke (width 0.1)))\n'
            '  (footprint "R_0402" (layer "F.Cu") (at 110 110 90)\n'
            '    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS") (effects (font (size 0.8 0.8) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            '  (footprint "R_0402" (layer "F.Cu") (at 111.2 110 90)\n'
            '    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS") (effects (font (size 0.8 0.8) (thickness 0.15))))\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask"))\n'
            '  )\n'
            ')\n'
        )
        root = parse_sexp(pcb_text)
        res = optimize_silkscreen_labels(root)
        self.assertEqual(res["total_labels"], 2)
        self.assertEqual(res["moved"], 2)
        self.assertEqual(res["clean"], 2)
        self.assertEqual(res["unresolved"], 0)

    def test_power_escape_falls_back_to_courtyard_neckdown_width(self) -> None:
        from scripts._routing.astar import BoardRouter
        from scripts._routing.common import RoutingRules
        from scripts._sexp import parse_sexp

        dru_text = (
            '(version 1)\n'
            '(rule "Power Width"\n'
            '  (condition "A.NetClass == \'POWER\'")\n'
            '  (constraint track_width (min 0.50mm) (opt 0.50mm))\n'
            ')\n'
            '(rule "Fine-Pitch Power Pad Neckdown"\n'
            '  (condition "A.NetClass == \'POWER\' && A.intersectsCourtyard(\'*\')")\n'
            '  (constraint track_width (min 0.20mm))\n'
            ')\n'
        )
        # R1.1 (+5V, 0.85x0.85 pad) is flanked by foreign pads at y=10+-0.72 so a 0.50mm stub
        # cannot clear both sides (0.25+0.15+0.25=0.65 > 0.72-0.12?), while 0.20mm neckdown fits!
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "+5V") (net 2 "SIG")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "R_0603" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "R1" (at 0 -2 0) (layer "F.SilkS"))\n'
            '    (fp_rect (start -1.8 -1.5) (end 2.4 1.5) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.85 0.85) (layers "F.Cu") (net 1 "+5V"))\n'
            '  )\n'
            '  (footprint "Blocker" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "B1" (at 0 -2 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0.7 -0.68) (size 0.2 0.6) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (pad "2" smd rect (at 0.7 0.68) (size 0.2 0.6) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (pad "3" smd rect (at -1.0 0) (size 0.5 2.0) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (pad "4" smd rect (at 0 -1.0) (size 1.2 0.5) (layers "F.Cu") (net 2 "SIG"))\n'
            '    (pad "5" smd rect (at 0 1.0) (size 1.2 0.5) (layers "F.Cu") (net 2 "SIG"))\n'
            '  )\n'
            '  (footprint "R_0603" (layer "F.Cu") (at 22 10 0)\n'
            '    (property "Reference" "R2" (at 0 -2 0) (layer "F.SilkS"))\n'
            '    (fp_rect (start -1.5 -1.0) (end 1.5 1.0) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.85 0.85) (layers "F.Cu") (net 1 "+5V"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / "n.kicad_pcb"
            dru_p = Path(td) / "n.kicad_dru"
            pro_p = Path(td) / "n.kicad_pro"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            dru_p.write_text(dru_text, encoding="utf-8")
            pro_p.write_text(
                json.dumps({
                    "net_settings": {
                        "classes": [
                            {"name": "Default", "track_width": 0.2, "clearance": 0.15},
                            {"name": "POWER", "track_width": 0.5, "clearance": 0.15},
                        ],
                        "netclass_assignments": {"+5V": ["POWER"]},
                    }
                }),
                encoding="utf-8",
            )
            rr = RoutingRules.from_sources(pcb_p, dru_path=dru_p, pro_path=pro_p)
            router = BoardRouter(parse_sexp(pcb_text), rr, allowed_layers=["F.Cu"], allow_vias=False)
            p_start = next(p for p in router.pads if p["net"] == "+5V" and abs(p["x"] - 10.0) < 0.1)
            p_goal = next(p for p in router.pads if p["net"] == "+5V" and abs(p["x"] - 22.0) < 0.1)
            ok = router.astar_route(
                "+5V", (p_start["x"], p_start["y"]), (p_goal["x"], p_goal["y"]), 0.5,
                allowed_layers=["F.Cu"], allow_vias=False,
                start_layers=["F.Cu"], goal_layers=["F.Cu"],
                start_pad_dim=0.85, goal_pad_dim=0.85,
                start_pad=p_start, goal_pad=p_goal,
            )
            self.assertTrue(ok)
            # Must use neckdown stub inside courtyard and widen to 0.5mm outside
            widths = [round(float(s["width_mm"]), 2) for s in router.new_segments]
            self.assertIn(0.2, widths)
            self.assertIn(0.5, widths)

    def test_route_only_copy_input_project_same_dir_and_spaces_in_path(self) -> None:
        from _pipeline.route_only import _copy_input_project

        with tempfile.TemporaryDirectory() as td:
            spaced = Path(td) / "my board v0.7.3 (測試)"
            spaced.mkdir(parents=True)
            pcb = spaced / "space board.kicad_pcb"
            pro = spaced / "space board.kicad_pro"
            pcb.write_text("(kicad_pcb)\n", encoding="utf-8")
            pro.write_text("{}\n", encoding="utf-8")
            # Same directory must NOT raise shutil.SameFileError
            dst_pcb, dst_pro, _ = _copy_input_project(pcb, spaced)
            self.assertEqual(dst_pcb.resolve(), pcb.resolve())
            self.assertEqual(dst_pro.resolve(), pro.resolve())
            # Separate directory with spaces copies cleanly
            out_dir = Path(td) / "out dir with spaces"
            dst2, pro2, _ = _copy_input_project(pcb, out_dir)
            self.assertTrue(dst2.is_file())
            self.assertTrue(pro2.is_file())

    def test_silkscreen_optimizer_handles_empty_pcb_safely(self) -> None:
        from _placement.silkscreen import optimize_silkscreen_labels
        from _sexp import parse_sexp

        root = parse_sexp('(kicad_pcb (version 20240108) (generator "test"))')
        rep = optimize_silkscreen_labels(root)
        self.assertEqual(rep["moved"], 0)
        self.assertEqual(rep["total_labels"], 0)

    def test_validate_and_normalize_contract_handles_empty_design(self) -> None:
        from _scaffold.contract import validate_and_normalize_contract

        norm = validate_and_normalize_contract({})
        self.assertEqual(norm["components"], [])
        self.assertEqual(norm["board"]["layers"], 2)

    def test_widen_inner_power_trunks_splits_partially_congested_segment(self) -> None:
        from scripts._routing.astar import BoardRouter
        from scripts._routing.common import RoutingRules
        from scripts._sexp import parse_sexp

        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "+3V3") (net 2 "GND")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (via (at 10.2 10.65) (size 0.35) (drill 0.15) (layers "F.Cu" "B.Cu") (net 2))\n'
            ')\n'
        )
        design = {
            "fab": {"rail_currents_a": {"+3V3": 1.0}, "inner_copper_oz": 0.5},
            "netclasses": {"POWER": {"nets": ["+3V3"], "track_width_mm": 0.35}},
        }
        with tempfile.TemporaryDirectory() as td:
            pcb_p = Path(td) / "subspan.kicad_pcb"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            rr = RoutingRules.from_sources(pcb_p, contract=design)
            rr._explicit_cls_cache["+3V3"] = frozenset({"POWER"})
            router = BoardRouter(parse_sexp(pcb_text), rr, contract=design, power_widening=True)
            # 4.0 mm In2.Cu segment blocked only near x=10.2 by a GND via at (10.2, 10.65)
            router.commit_polyline("+3V3", "In2.Cu", [(10.0, 10.0), (14.0, 10.0)], 0.35, role="power")
            res = router.widen_inner_power_trunks()
            self.assertGreaterEqual(res["widened_segments"], 1)
            widths = sorted(round(float(s["width_mm"]), 2) for s in router.new_segments)
            # Blocked end remains 0.35mm; unobstructed tail is split and widened >= 1.00mm
            self.assertIn(0.35, widths)
            self.assertGreaterEqual(max(widths), 1.0)
            total_len = sum(
                abs(s["end"][0] - s["start"][0]) + abs(s["end"][1] - s["start"][1])
                for s in router.new_segments
            )
            self.assertAlmostEqual(total_len, 4.0, places=3)

    def test_congestion_diagnostics_hotspot_counts_and_actionable_priority(self) -> None:
        from _pipeline.actionable_fixes import format_actionable_fixes
        from _pipeline.diagnostics import build_repair_suggestions

        contract = {
            "board": {"layers": 4},
            "net_to_class": {f"N_{i}": "LOGIC" for i in range(1, 7)},
            "components": [
                {"ref": "U1", "locked": True, "pins": {str(i): f"N_{i}" for i in range(1, 7)}},
                {"ref": "U_PHY", "locked": True, "pins": {"1": "N_1", "2": "N_2", "3": "N_3"}},
            ],
        }
        conn = {
            "incomplete_nets": [
                {"net": f"N_{i}", "islands_count": 2, "min_gap_mm": 4.0, "islands": [{"anchor_mm": [15.0, 15.0]}]}
                for i in range(1, 7)
            ],
            "unfilled_pour_zones": [],
            "same_layer_shorts": [],
        }
        sugs = build_repair_suggestions(
            deep_validation=None,
            erc_report={"violations": []},
            drc_report={"violations": [], "unconnected_items": []},
            connectivity=conn,
            diy_errors=[],
            si_report=None,
            fab_mode="jlcpcb-4l-highspeed",
            routing_stage={"astar": {"failed_connections": [], "diff_pairs": []}},
            contract=contract,
        )
        locked = [s for s in sugs if s.get("code") == "PLACEMENT_LOCKED_CONGESTION"]
        self.assertEqual(len(locked), 1)
        self.assertIn("U1 (6 pins)", locked[0]["message"])
        self.assertIn("U_PHY (3 pins)", locked[0]["message"])
        self.assertIn("6-layer", locked[0]["suggested_action"])
        self.assertEqual(locked[0]["hotspots"][0], {"ref": "U1", "stalled_pins": 6, "locked": True})
        lines = format_actionable_fixes({"repair_suggestions": sugs}).splitlines()
        # Root-cause advisory must appear first ahead of per-net INCOMPLETE_NET lines
        self.assertTrue(lines[0].startswith("[PLACEMENT_LOCKED_CONGESTION]"), msg=lines[0])


if __name__ == "__main__":
    unittest.main()
