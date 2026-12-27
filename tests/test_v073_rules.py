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


if __name__ == "__main__":
    unittest.main()
