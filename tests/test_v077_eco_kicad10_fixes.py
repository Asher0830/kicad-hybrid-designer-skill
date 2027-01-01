"""Regression tests for KiCad 10 string-net Forward ECO, zone refill invalidation, and A* budget guardrail."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import run_pipeline  # noqa: E402
from _eco.forward import run_forward_eco  # noqa: E402
from _pipeline.cache import _extract_fp_pad_boxes_and_nets  # noqa: E402
from _routing.astar import BoardRouter, RoutingRules  # noqa: E402
from _sexp import find_all_sub, find_sub, parse_sexp  # noqa: E402


def _kicad10_pcb_text() -> str:
    return (
        '(kicad_pcb (version 20260101) (generator "pcbnew")\n'
        '  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (4 "In1.Cu" power) (31 "B.Cu" signal))\n'
        '  (footprint "Resistor_SMD:R_0603_1608Metric" (locked yes) (layer "F.Cu") (at 10 10 0)\n'
        '    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))\n'
        '    (property "Value" "10k" (at 0 0 0) (layer "F.Fab"))\n'
        '    (pad "1" smd roundrect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") (net "+3V3"))\n'
        '    (pad "2" smd roundrect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") (net "GND"))\n'
        '  )\n'
        '  (footprint "Resistor_SMD:R_0603_1608Metric" (locked yes) (layer "F.Cu") (at 20 10 0)\n'
        '    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))\n'
        '    (property "Value" "10k" (at 0 0 0) (layer "F.Fab"))\n'
        '    (pad "1" smd roundrect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") (net "+3V3"))\n'
        '    (pad "2" smd roundrect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu" "F.Mask") (net "SIG_A"))\n'
        '  )\n'
        '  (segment (start 9.2 10) (end 19.2 10) (width 0.25) (layer "F.Cu") (net "+3V3"))\n'
        '  (via (at 10.8 10) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net "GND"))\n'
        '  (zone (net "GND") (layer "In1.Cu") (priority 1)\n'
        '    (connect_pads (clearance 0.15)) (min_thickness 0.15)\n'
        '    (fill yes (thermal_gap 0.25) (thermal_bridge_width 0.25))\n'
        '    (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20)))\n'
        '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 29 1) (xy 29 19) (xy 1 19)))\n'
        '  )\n'
        ')\n'
    )


def _spec_data(r2_y: float = 10.0) -> dict:
    return {
        "schema_version": 2,
        "project": "k10_eco_test",
        "board": {"width_mm": 30.0, "height_mm": 20.0, "layers": 4, "center_on_sheet": False},
        "components": [
            {
                "ref": "R1", "value": "10k", "lib_id": "Device:R",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
                "x_mm": 10.0, "y_mm": 10.0, "rot_deg": 0, "locked": True,
                "pins": {"1": "+3V3", "2": "GND"},
            },
            {
                "ref": "R2", "value": "10k", "lib_id": "Device:R",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
                "x_mm": 20.0, "y_mm": r2_y, "rot_deg": 0, "locked": True,
                "pins": {"1": "+3V3", "2": "SIG_A"},
            },
        ],
    }


class TestKiCad10EcoAndBudgetFixes(unittest.TestCase):
    def test_forward_eco_handles_kicad10_string_nets_and_restores_zone_net_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t = Path(td)
            pcb = t / "board.kicad_pcb"
            spec = t / "design.json"
            pcb.write_text(_kicad10_pcb_text(), encoding="utf-8")
            spec.write_text(json.dumps(_spec_data(r2_y=11.0), indent=2), encoding="utf-8")

            diff = run_forward_eco(spec, pcb, pcb_only=True, no_kicad_lib=True, no_backup=True)
            self.assertEqual(diff["nets"]["added"], [])
            self.assertEqual(diff["nets"]["removed"], [])
            self.assertEqual([u["ref"] for u in diff["components"]["updated"]], ["R2"])
            self.assertNotIn("pins", diff["components"]["updated"][0]["changes"])

            root = parse_sexp(pcb.read_text(encoding="utf-8"))
            zones = [it for it in root if isinstance(it, list) and it and it[0] == "zone" and find_sub(it, "keepout") is None]
            self.assertEqual(len(zones), 1)
            nn = find_sub(zones[0], "net_name")
            self.assertIsNotNone(nn)
            self.assertEqual(str(nn[1]), "GND")

            # Verify no string/integer net mixing on surviving vias/segments
            for it in root:
                if isinstance(it, list) and it and it[0] in ("segment", "via"):
                    ns = find_sub(it, "net")
                    self.assertIsNotNone(ns)
                    self.assertTrue(str(ns[1]).isdigit(), ns)

    def test_cache_extracts_kicad10_string_pad_nets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pcb = Path(td) / "board.kicad_pcb"
            pcb.write_text(_kicad10_pcb_text(), encoding="utf-8")
            _poses, _boxes, fp_nets = _extract_fp_pad_boxes_and_nets(pcb)
            self.assertEqual(fp_nets["R1"], {"+3V3", "GND"})
            self.assertEqual(fp_nets["R2"], {"+3V3", "SIG_A"})

    def test_strip_unlocked_copper_preserves_locked_and_zones(self) -> None:
        root = parse_sexp(
            '(kicad_pcb\n'
            '  (segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net 1) (locked yes))\n'
            '  (segment (start 0 1) (end 1 1) (width 0.2) (layer "F.Cu") (net 1))\n'
            '  (via (at 2 2) (size 0.4) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu"))\n'
            ')\n'
        )
        kept, counts = run_pipeline._strip_unlocked_copper(root)
        self.assertEqual(counts, {"segments": 1, "vias": 1, "arcs": 0})
        tags = [it[0] for it in kept if isinstance(it, list) and it]
        self.assertEqual(tags, ["segment", "zone"])

    def test_astar_warns_on_runaway_fine_grid_and_high_budget(self) -> None:
        root = parse_sexp(
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (gr_rect (start 0 0) (end 20 20) (layer "Edge.Cuts"))\n'
            '  (net 0 "") (net 1 "SIG")\n'
            ')\n'
        )
        rules = RoutingRules()
        router = BoardRouter(root, rules, grid_mm=0.125, max_expansions=500000)
        self.assertTrue(
            any("High A* search budget" in w for w in router.budget_warnings),
            router.budget_warnings,
        )


if __name__ == "__main__":
    unittest.main()
