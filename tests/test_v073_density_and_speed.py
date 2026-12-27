#!/usr/bin/env python3
"""Tests for v0.7.3 Step 3 (7.3B): VAL-ROUTE-002, allow_in2_short_routing, ZONE_FILLER timeout, incremental reroute."""

from __future__ import annotations

import subprocess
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

from scripts import run_pipeline  # noqa: E402
from scripts._pipeline.cache import compute_incremental_reroute_targets  # noqa: E402
from scripts._routing.astar import BoardRouter  # noqa: E402
from scripts._routing.common import RoutingRules  # noqa: E402
from scripts._scaffold._validate_geometry import check_routing_density  # noqa: E402
from scripts._sexp import parse_sexp  # noqa: E402


def _make_dense_contract(layers: int = 4, *, comp_count: int = 96, allow_in2: bool = False) -> dict:
    comps = []
    for i in range(comp_count):
        if i < 5:
            fp = "Package_QFP:LQFP-64_10x10mm_P0.5mm"
            pins = {str(p): f"N_{i}_{p}" for p in range(1, 25)}
        else:
            fp = "Resistor_SMD:R_0402_1005Metric"
            pins = {"1": f"N_{i}_1", "2": "GND"}
        comps.append({"ref": f"U{i}" if i < 5 else f"R{i}", "footprint": fp, "pins": pins, "nc": []})
    pours = [{"net": "GND", "layer": "In1.Cu"}, {"net": "+3V3", "layer": "In2.Cu"}] if layers == 4 else []
    return {
        "board": {"width_mm": 65.0, "height_mm": 45.0, "layers": layers},
        "components": comps,
        "pours": pours,
        "routing": {"astar": {"allow_in2_short_routing": allow_in2}},
    }


class TestV073DensityAndSpeed(unittest.TestCase):
    def test_val_route_002_density_warning(self) -> None:
        warns_dense: list[dict] = []
        check_routing_density(_make_dense_contract(4, comp_count=96, allow_in2=False), warns_dense)
        self.assertTrue(any(w["rule_id"] == "VAL-ROUTE-002" for w in warns_dense))

        warns_in2: list[dict] = []
        check_routing_density(_make_dense_contract(4, comp_count=96, allow_in2=True), warns_in2)
        self.assertFalse(any(w["rule_id"] == "VAL-ROUTE-002" for w in warns_in2))

        warns_6l: list[dict] = []
        check_routing_density(_make_dense_contract(6, comp_count=96, allow_in2=False), warns_6l)
        self.assertFalse(any(w["rule_id"] == "VAL-ROUTE-002" for w in warns_6l))

        warns_sparse: list[dict] = []
        check_routing_density(_make_dense_contract(4, comp_count=20, allow_in2=False), warns_sparse)
        self.assertFalse(any(w["rule_id"] == "VAL-ROUTE-002" for w in warns_sparse))

    def test_allow_in2_short_routing_flag_and_guard(self) -> None:
        # 4L board with In1.Cu=GND and In2.Cu=+3V3 (non-GND), where SIG_A is fenced on F.Cu & B.Cu
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "+3V3") (net 3 "SIG_A") (net 4 "BLK")\n'
            '  (gr_rect (start 0 0) (end 30 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20))))\n'
            '  (zone (net 2) (net_name "+3V3") (layer "In2.Cu") (polygon (pts (xy 0 0) (xy 30 0) (xy 30 20) (xy 0 20))))\n'
            '  (segment (start 15 0.5) (end 15 19.5) (width 0.25) (layer "F.Cu") (net 4))\n'
            '  (segment (start 15 0.5) (end 15 19.5) (width 0.25) (layer "B.Cu") (net 4))\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 12 10 0)\n'
            '    (property "Reference" "R1" (at 0 -1 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "SIG_A"))\n'
            '  )\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 18 10 0)\n'
            '    (property "Reference" "R2" (at 0 -1 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "SIG_A"))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "b.kicad_pcb"
            p.write_text(pcb_text, encoding="utf-8")
            root_off = parse_sexp(pcb_text)
            rules = RoutingRules.from_sources(p)
            r_off = BoardRouter(root_off, rules, contract={}, allow_in2_short_routing=False)
            self.assertFalse(r_off.try_in2_short_route("SIG_A", 0.2, ["F.Cu", "B.Cu"], "F.Cu"))

            root_on = parse_sexp(pcb_text)
            r_on = BoardRouter(root_on, rules, contract={}, allow_in2_short_routing=True)
            ok = r_on.try_in2_short_route("SIG_A", 0.2, ["F.Cu", "B.Cu"], "F.Cu", max_in2_mm=8.0)
            self.assertTrue(ok)
            self.assertIn("SIG_A", r_on.in2_short_routed_nets)
            self.assertTrue(any(s["layer"] == "In2.Cu" and s["net"] == "SIG_A" for s in r_on.new_segments))

    def test_zone_filler_timeout_guard(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "pcbnew")\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "z.kicad_pcb"
            p.write_text(pcb_text, encoding="utf-8")
            fake_timeout = subprocess.CompletedProcess(["python"], returncode=124, stdout="", stderr="timed out")
            with (
                mock.patch.object(run_pipeline, "find_kicad_python", return_value=sys.executable),
                mock.patch.object(run_pipeline, "_run_subprocess", return_value=fake_timeout),
                mock.patch.object(run_pipeline, "detect_drc_refill_flag", return_value=None),
            ):
                res = run_pipeline._stage_refill_zones(
                    pcb_path=p, kicad_cli="kicad-cli", skip_kicad_cli=False, timeout_sec=15.0
                )
            self.assertEqual(res["status"], "timeout")
            self.assertTrue(res["timed_out"])
            self.assertEqual(res["timeout_sec"], 15.0)
            self.assertIn("ZONE_FILLER timed out", res["diagnostic"])

    def test_incremental_reroute_targets_only_moved_and_incomplete(self) -> None:
        def _pcb(c1_x: float) -> str:
            return (
                '(kicad_pcb (version 20240108)\n'
                '  (net 0 "") (net 1 "N1") (net 2 "N2") (net 3 "N3") (net 4 "N4") (net 5 "N5")\n'
                f'  (footprint "R:R_0402" (layer "F.Cu") (at {c1_x} 10 0)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "N1"))\n'
                '  )\n'
                '  (footprint "R:R_0402" (layer "F.Cu") (at 30 10 0)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "N2"))\n'
                '  )\n'
                '  (segment (start 10 10) (end 14 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 30 10) (end 34 10) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 50 10) (end 54 10) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (segment (start 70 10) (end 74 10) (width 0.2) (layer "F.Cu") (net 4))\n'
                '  (segment (start 90 10) (end 94 10) (width 0.2) (layer "F.Cu") (net 5))\n'
                ')\n'
            )

        with tempfile.TemporaryDirectory() as td:
            p0 = Path(td) / "prev.kicad_pcb"
            p1 = Path(td) / "cur.kicad_pcb"
            p0.write_text(_pcb(10.0), encoding="utf-8")
            p1.write_text(_pcb(11.5), encoding="utf-8")
            plan = compute_incremental_reroute_targets(p0, p1)
            self.assertTrue(plan["eligible"])
            self.assertEqual(plan["moved_refs"], ["R1"])
            self.assertIn("N1", plan["affected_nets"])
            self.assertIn("N2", plan["preserved_nets"])
            self.assertNotIn("N2", plan["affected_nets"])


if __name__ == "__main__":
    unittest.main()
