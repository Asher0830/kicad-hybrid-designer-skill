#!/usr/bin/env python3
"""Unit, integration, and live-KiCad tests for v0.2.2 Phase 4 (Stage 3 Hybrid Routing & Geometry Post-Processing)."""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import (  # noqa: E402
    _routing,
    _sexp,
    audit_si_emc,
    kicad_gate,
    polish_routes,
    route_corridor,
    route_freerouting,
    scaffold_kicad as sk,
)


def _run_audit_json(pcb_path: Path, out_json: Path, *, strict: bool = False) -> tuple[int, dict]:
    cmd = [
        sys.executable,
        str(SCRIPTS_DIR / "audit_si_emc.py"),
        "--pcb",
        str(pcb_path),
        "--out-json",
        str(out_json),
    ]
    if strict:
        cmd.append("--strict")
    res = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
    data = json.loads(out_json.read_text(encoding="utf-8"))
    return res.returncode, data


def _run_kicad_drc(kicad_cli: str, pcb_path: Path, drc_json: Path) -> dict:
    res = subprocess.run(
        [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(pcb_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode not in (0, 5):
        raise AssertionError(f"kicad-cli pcb drc failed ({res.returncode}): {res.stdout}\n{res.stderr}")
    return json.loads(drc_json.read_text(encoding="utf-8"))


class TestContractV2RoutingValidation(unittest.TestCase):
    def _base_2l_contract(self) -> dict:
        return {
            "project": "contract_v2_test",
            "board": {"width_mm": 80.0, "height_mm": 60.0, "layers": 2},
            "netclasses": {"POWER": ["+5V", "GND"], "SPI": ["SCK", "MOSI"]},
            "components": [
                {
                    "ref": "U1",
                    "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                    "x_mm": 20.0,
                    "y_mm": 30.0,
                    "pins": {"1": "+5V", "2": "GND", "3": "SCK", "4": "MOSI"},
                },
                {
                    "ref": "J1",
                    "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                    "x_mm": 60.0,
                    "y_mm": 30.0,
                    "pins": {"1": "+5V", "2": "GND", "3": "SCK", "4": "MOSI"},
                },
            ],
        }

    def test_valid_contract_v2_normalizes_and_registers_nets(self) -> None:
        raw = self._base_2l_contract()
        raw["routing"] = {
            "strategy": "hybrid",
            "polish_45deg": True,
            "chamfer_mm": 0.4,
            "default_layer": "B.Cu",
            "via": {"size_mm": 0.7, "drill_mm": 0.35},
            "freerouting": {"max_passes": 15, "timeout_sec": 90, "cli_profile": "v1.9"},
        }
        raw["routes"] = [
            {
                "net": "ROUTE_ONLY_NET",
                "layer": "F.Cu",
                "width_mm": 0.3,
                "points_mm": [[10.0, 10.0], [20.0, 10.0], [20.0, 20.0]],
                "vias": [{"x_mm": 20.0, "y_mm": 20.0, "size_mm": 0.8, "drill_mm": 0.4, "layers": ["F.Cu", "B.Cu"]}],
                "locked": True,
                "snap_endpoints": False,
            }
        ]
        raw["buses"] = [
            {
                "name": "SPI_BUS",
                "layer": "F.Cu",
                "nets": ["SCK", "MOSI", "BUS_ONLY_NET"],
                "spacing_mode": "3w",
                "extra_clearance_mm": 0.1,
                "axis": "horizontal",
                "corridor_offset_mm": 1.5,
                "waypoints_mm": [[25.0, 30.0], [40.0, 30.0], [55.0, 35.0]],
                "source_ref": "U1",
                "target_ref": "J1",
                "free_bridge_refs": ["R1"],
                "locked": False,
            }
        ]

        norm = sk.validate_and_normalize_contract(raw)
        self.assertEqual(norm["routing"]["strategy"], "hybrid")
        self.assertTrue(norm["routing"]["polish_45deg"])
        self.assertAlmostEqual(norm["routing"]["chamfer_mm"], 0.4)
        self.assertEqual(norm["routing"]["default_layer"], "B.Cu")
        self.assertEqual(norm["routing"]["via"], {"size_mm": 0.7, "drill_mm": 0.35})
        self.assertEqual(
            norm["routing"]["freerouting"],
            {"max_passes": 15, "timeout_sec": 90.0, "cli_profile": "v1.9"},
        )

        self.assertEqual(len(norm["routes"]), 1)
        self.assertTrue(norm["routes"][0]["locked"])
        self.assertFalse(norm["routes"][0]["snap_endpoints"])
        self.assertEqual(norm["routes"][0]["vias"][0]["layers"], ["F.Cu", "B.Cu"])

        self.assertEqual(len(norm["buses"]), 1)
        self.assertEqual(norm["buses"][0]["spacing_mode"], "3w")
        self.assertEqual(norm["buses"][0]["free_bridge_refs"], ["R1"])

        self.assertIn("ROUTE_ONLY_NET", norm["net_to_id"])
        self.assertIn("BUS_ONLY_NET", norm["net_to_id"])
        self.assertGreater(norm["net_to_id"]["ROUTE_ONLY_NET"], 0)
        self.assertGreater(norm["net_to_id"]["BUS_ONLY_NET"], 0)

    def test_invalid_contract_v2_cases_raise_value_error(self) -> None:
        base = self._base_2l_contract()

        # 1. drill_mm >= size_mm in routing.via and routes[*].vias
        for bad_via in ({"size_mm": 0.4, "drill_mm": 0.4}, {"size_mm": 0.4, "drill_mm": 0.5}):
            c = dict(base, routing={"via": bad_via})
            with self.assertRaises(ValueError, msg=f"Should reject routing.via={bad_via}"):
                sk.validate_and_normalize_contract(c)

            c_route = dict(
                base,
                routes=[{"net": "SCK", "points_mm": [[0, 0], [10, 0]], "vias": [{"x_mm": 5, "y_mm": 0, **bad_via}]}],
            )
            with self.assertRaises(ValueError, msg=f"Should reject route via={bad_via}"):
                sk.validate_and_normalize_contract(c_route)

        # 2. Empty buses[*].nets
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(dict(base, buses=[{"name": "B0", "nets": []}]))

        # 3. Duplicate net in single bus
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(dict(base, buses=[{"name": "B1", "nets": ["SCK", "SCK"]}]))

        # 4. spacing_mode="fixed" without pitch_mm
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(
                dict(base, buses=[{"name": "B2", "nets": ["SCK", "MOSI"], "spacing_mode": "fixed"}])
            )

        # 5. < 2 points_mm in routes
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(dict(base, routes=[{"net": "SCK", "points_mm": [[10.0, 10.0]]}]))

        # 6. 1-layer board with F.Cu or vias
        one_layer = dict(base, board={"width_mm": 80.0, "height_mm": 60.0, "layers": 1})
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(dict(one_layer, routing={"default_layer": "F.Cu"}))
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(
                dict(one_layer, routes=[{"net": "SCK", "layer": "F.Cu", "points_mm": [[0, 0], [10, 0]]}])
            )
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(
                dict(
                    one_layer,
                    routes=[{"net": "SCK", "layer": "B.Cu", "points_mm": [[0, 0], [10, 0]], "vias": [[5, 0]]}],
                )
            )
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(
                dict(one_layer, buses=[{"name": "B_FCU", "layer": "F.Cu", "nets": ["SCK", "MOSI"]}])
            )


class TestCorridorAndBusRouter(unittest.TestCase):
    def test_dru_pitch_formula_and_3w_mode(self) -> None:
        contract = {
            "netclasses": {"POWER": ["+5V"], "LOGIC": ["STEP1", "DIR1"]},
        }
        rules = _routing.RoutingRules.from_sources(
            dru_path=RESOURCES_DIR / "diy_water_wash.kicad_dru",
            contract=contract,
        )
        self.assertTrue(rules.is_single_sided_bcu())
        self.assertEqual(rules.default_signal_layer(), "B.Cu")
        self.assertAlmostEqual(rules.track_width_mm("STEP1"), 0.8)
        self.assertAlmostEqual(rules.track_width_mm("+5V"), 1.8)
        self.assertAlmostEqual(rules.clearance_mm("STEP1", "DIR1"), 0.6)

        # w1/2 + clr + w2/2: 0.8/2 + 0.6 + 0.8/2 = 1.4 mm
        self.assertAlmostEqual(rules.center_pitch_mm("STEP1", "DIR1", spacing_mode="dru"), 1.4)
        # POWER (1.8) + 0.6 + LOGIC (0.8) => 0.9 + 0.6 + 0.4 = 1.9 mm
        self.assertAlmostEqual(rules.center_pitch_mm("+5V", "STEP1", spacing_mode="dru"), 1.9)
        # 3w mode: max(clr, 3 * max(w1, w2)) = max(0.6, 2.4) = 2.4 => 0.4 + 2.4 + 0.4 = 3.2 mm
        self.assertAlmostEqual(rules.center_pitch_mm("STEP1", "DIR1", spacing_mode="3w"), 3.2)

    def test_auto_parallel_bus_keepout_shift_probe_and_no_crossings(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "bus_auto_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "D0") (net 2 "D1") (net 3 "D2")\n'
            '  (gr_rect (start 0 0) (end 90 60) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "H:HDR3" (layer "B.Cu") (at 15 30 0)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 -2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "D0"))\n'
            '    (pad "2" thru_hole circle (at 0 0.0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "D1"))\n'
            '    (pad "3" thru_hole circle (at 0 2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 3 "D2"))\n'
            '  )\n'
            '  (footprint "H:HDR3" (layer "B.Cu") (at 70 30 0)\n'
            '    (property "Reference" "J2")\n'
            '    (pad "1" thru_hole circle (at 0 -2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "D0"))\n'
            '    (pad "2" thru_hole circle (at 0 0.0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "D1"))\n'
            '    (pad "3" thru_hole circle (at 0 2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 3 "D2"))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (name "MID_KO") (layers "B.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 35 29.2) (xy 50 29.2) (xy 50 30.8) (xy 35 30.8)))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        contract = {
            "board": {"width_mm": 90.0, "height_mm": 60.0, "layers": 1},
            "fab": {"mode": "diy-water-wash"},
            "buses": [
                {
                    "name": "DATA_BUS",
                    "layer": "B.Cu",
                    "nets": ["D0", "D1", "D2"],
                    "spacing_mode": "dru",
                    "axis": "horizontal",
                    "source_ref": "J1",
                    "target_ref": "J2",
                }
            ],
        }
        rules = _routing.RoutingRules(
            dru_data=_routing.parse_dru_rules(RESOURCES_DIR / "diy_water_wash.kicad_dru"),
            contract=contract,
        )
        rep = _routing.route_corridors_on_ast(pcb_root, contract, rules)
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["buses_applied"], 1)
        self.assertEqual(rep["crossings_detected"], [])
        self.assertEqual(rep["keepout_violations"], [])
        self.assertEqual(rep["lane_pitches_mm"]["DATA_BUS"], [1.4, 1.4])

        # Verify monotone horizontal lane ordering along the corridor trunk
        ctx = _routing.extract_routing_context(pcb_root)
        trunk_ys: dict[str, list[float]] = {}
        for seg in ctx["segments"]:
            if abs(seg["start"][1] - seg["end"][1]) < 1e-6 and abs(seg["end"][0] - seg["start"][0]) > 5.0:
                trunk_ys.setdefault(seg["net"], []).append(seg["start"][1])
        self.assertEqual(set(trunk_ys.keys()), {"D0", "D1", "D2"})
        y0, y1, y2 = trunk_ys["D0"][0], trunk_ys["D1"][0], trunk_ys["D2"][0]
        self.assertTrue(y0 < y1 < y2 or y0 > y1 > y2, msg=f"Non-monotone trunk Ys: {y0}, {y1}, {y2}")
        self.assertAlmostEqual(abs(y1 - y0), 1.4, places=3)
        self.assertAlmostEqual(abs(y2 - y1), 1.4, places=3)

    def test_explicit_waypoints_spine_and_t_tap_multi_pad(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "bus_wp_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "S0") (net 2 "S1") (net 3 "S2")\n'
            '  (gr_rect (start 0 0) (end 100 80) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "H:SRC" (layer "F.Cu") (at 15 20 0)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -1.5) (size 0.8 0.8) (layers "F.Cu") (net 1 "S0"))\n'
            '    (pad "2" smd rect (at 0 0.0) (size 0.8 0.8) (layers "F.Cu") (net 2 "S1"))\n'
            '    (pad "3" smd rect (at 0 1.5) (size 0.8 0.8) (layers "F.Cu") (net 3 "S2"))\n'
            '  )\n'
            '  (footprint "H:DST" (layer "F.Cu") (at 75 50 0)\n'
            '    (property "Reference" "J2")\n'
            '    (pad "1" smd rect (at 0 -1.5) (size 0.8 0.8) (layers "F.Cu") (net 1 "S0"))\n'
            '    (pad "2" smd rect (at 0 0.0) (size 0.8 0.8) (layers "F.Cu") (net 2 "S1"))\n'
            '    (pad "3" smd rect (at 0 1.5) (size 0.8 0.8) (layers "F.Cu") (net 3 "S2"))\n'
            '  )\n'
            '  (footprint "H:TAP" (layer "F.Cu") (at 40 14 0)\n'
            '    (property "Reference" "J3")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "S0"))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        contract = {
            "board": {"width_mm": 100.0, "height_mm": 80.0, "layers": 2},
            "buses": [
                {
                    "name": "WP_BUS",
                    "layer": "F.Cu",
                    "nets": ["S0", "S1", "S2"],
                    "spacing_mode": "fixed",
                    "pitch_mm": 1.0,
                    "width_mm": 0.3,
                    "source_ref": "J1",
                    "target_ref": "J2",
                    "waypoints_mm": [[25.0, 20.0], [50.0, 20.0], [65.0, 50.0]],
                }
            ],
        }
        rules = _routing.RoutingRules(contract=contract)
        rep = _routing.route_corridors_on_ast(pcb_root, contract, rules)
        self.assertEqual(rep["errors"], [])
        self.assertEqual(rep["buses_applied"], 1)
        self.assertEqual(rep["crossings_detected"], [])
        self.assertEqual(rep["lane_pitches_mm"]["WP_BUS"], [1.0, 1.0])

        # Verify T-tap pad J3-1 at (40, 14) on S0 has an attached segment
        ctx = _routing.extract_routing_context(pcb_root)
        s0_pts = [pt for seg in ctx["segments"] if seg["net"] == "S0" for pt in (seg["start"], seg["end"])]
        self.assertTrue(
            any(math.hypot(pt[0] - 40.0, pt[1] - 14.0) < 1e-3 for pt in s0_pts),
            msg=f"T-tap pad (40, 14) not connected in S0 segments: {s0_pts}",
        )

    def test_free_bridge_refs_and_jumper_annotation_idempotency(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "diy_bridge_jmp")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "+5V") (net 2 "GND") (net 3 "SIG_A") (net 4 "SIG_B")\n'
            '  (gr_rect (start 0 0) (end 80 50) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "H:J1" (layer "B.Cu") (at 10 25 0)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 -1.27) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 3 "SIG_A"))\n'
            '    (pad "2" thru_hole circle (at 0 1.27) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 4 "SIG_B"))\n'
            '  )\n'
            '  (footprint "H:J2" (layer "B.Cu") (at 60 25 0)\n'
            '    (property "Reference" "J2")\n'
            '    (pad "1" thru_hole circle (at 0 -1.27) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 3 "SIG_A"))\n'
            '    (pad "2" thru_hole circle (at 0 1.27) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 4 "SIG_B"))\n'
            '  )\n'
            '  (footprint "Resistor_THT:R_Axial_DIN0207" (layer "B.Cu") (at 35 25 90)\n'
            '    (property "Reference" "R_WIDE")\n'
            '    (pad "1" thru_hole circle (at -5.08 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 1 "+5V"))\n'
            '    (pad "2" thru_hole circle (at 5.08 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "Resistor_SMD:R_0603" (layer "B.Cu") (at 45 25 90)\n'
            '    (property "Reference" "R_NARROW")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "B.Cu") (net 1 "+5V"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "B.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "Jumper:Jumper_2_Open" (layer "B.Cu") (at 25 10 0)\n'
            '    (property "Reference" "JMP1")\n'
            '    (pad "1" thru_hole circle (at -3.0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 3 "SIG_A"))\n'
            '    (pad "2" thru_hole circle (at 3.0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 3 "SIG_A"))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        contract = {
            "board": {"width_mm": 80.0, "height_mm": 50.0, "layers": 1},
            "fab": {"mode": "diy-water-wash"},
            "buses": [
                {
                    "name": "PAIR",
                    "layer": "B.Cu",
                    "nets": ["SIG_A", "SIG_B"],
                    "source_ref": "J1",
                    "target_ref": "J2",
                    "free_bridge_refs": ["R_WIDE", "R_NARROW"],
                }
            ],
        }
        rules = _routing.RoutingRules(
            dru_data=_routing.parse_dru_rules(RESOURCES_DIR / "diy_water_wash.kicad_dru"),
            contract=contract,
        )
        rep1 = _routing.route_corridors_on_ast(pcb_root, contract, rules)
        by_ref = {fb["ref"]: fb for fb in rep1["free_bridges"]}
        self.assertTrue(by_ref["R_WIDE"]["ok"], msg=by_ref["R_WIDE"])
        self.assertFalse(by_ref["R_NARROW"]["ok"], msg=by_ref["R_NARROW"])
        self.assertTrue(any("R_NARROW" in w for w in rep1["warnings"]))

        self.assertEqual(len(rep1["jumpers"]), 1)
        self.assertEqual(rep1["jumpers"][0]["ref"], "JMP1")
        self.assertAlmostEqual(rep1["jumpers"][0]["span_mm"], 6.0)
        silks_lines_1 = [
            node
            for node in _sexp.find_all_sub(pcb_root, "gr_line")
            if _sexp.find_sub(node, "layer") and str(_sexp.find_sub(node, "layer")[1]) == "F.SilkS"
        ]
        self.assertEqual(len(silks_lines_1), 1)

        # Second pass must be idempotent for F.SilkS jumper annotation
        rep2 = _routing.route_corridors_on_ast(pcb_root, contract, rules, replace_existing=True)
        self.assertEqual(len(rep2["jumpers"]), 1)
        silks_lines_2 = [
            node
            for node in _sexp.find_all_sub(pcb_root, "gr_line")
            if _sexp.find_sub(node, "layer") and str(_sexp.find_sub(node, "layer")[1]) == "F.SilkS"
        ]
        self.assertEqual(len(silks_lines_2), 1)

    def test_diy_1layer_guardrail_rejects_fcu_and_vias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "diy.kicad_pcb"
            pcb_path.write_text(
                '(kicad_pcb (version 20240108) (generator "diy_guard")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG")\n'
                '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
                ')\n',
                encoding="utf-8",
            )
            dru_path = RESOURCES_DIR / "diy_water_wash.kicad_dru"

            # Contract has layers=2 in JSON to bypass scaffold validator, while DRU enforces F.Cu disallow,
            # OR route_corridors_on_ast receives a route on F.Cu / with vias under DIY rules.
            spec_fcu = tdir / "spec_fcu.json"
            spec_fcu.write_text(
                json.dumps(
                    {
                        "project": "diy_guard",
                        "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2},
                        "routes": [{"net": "SIG", "layer": "F.Cu", "points_mm": [[5.0, 5.0], [20.0, 5.0]]}],
                    }
                ),
                encoding="utf-8",
            )
            res_fcu = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "route_corridor.py"),
                    "--spec",
                    str(spec_fcu),
                    "--pcb",
                    str(pcb_path),
                    "--dru",
                    str(dru_path),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_fcu.returncode, 1)
            payload_fcu = json.loads(res_fcu.stdout)
            self.assertTrue(payload_fcu["errors"])

            # Direct AST guardrail for vias on single-sided B.Cu
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            diy_contract = {
                "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 1},
                "fab": {"mode": "diy-water-wash"},
                "routes": [
                    {
                        "net": "SIG",
                        "layer": "B.Cu",
                        "points_mm": [[5.0, 5.0], [20.0, 5.0]],
                        "vias": [{"x_mm": 12.0, "y_mm": 5.0}],
                    }
                ],
            }
            rules = _routing.RoutingRules(dru_data=_routing.parse_dru_rules(dru_path), contract=diy_contract)
            rep_via = _routing.route_corridors_on_ast(pcb_root, diy_contract, rules)
            self.assertTrue(any("via" in err.lower() for err in rep_via["errors"]))

    def test_live_kicad_corridor_bus_fixture_passes_gate(self) -> None:
        kicad_cli = kicad_gate.find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed; skipping live DRC corridor gate test")

        spec_path = FIXTURES_DIR / "corridor_bus_spec.json"
        with tempfile.TemporaryDirectory() as tmp:
            proj_dir = Path(tmp) / "corridor_proj"
            out = sk.scaffold_from_contract(spec_path, out_dir=proj_dir, no_kicad_lib=False)
            pcb_path = out["pcb"]
            sch_path = out["sch"]

            route_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "route_corridor.py"),
                    "--spec",
                    str(spec_path),
                    "--pcb",
                    str(pcb_path),
                    "--polish",
                    "--no-backup",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(route_res.returncode, 0, msg=route_res.stdout + route_res.stderr)
            route_rep = json.loads(route_res.stdout)
            self.assertEqual(route_rep["errors"], [])
            self.assertEqual(route_rep["crossings_detected"], [])

            report_dir = Path(tmp) / "gate_reports"
            gate_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "kicad_gate.py"),
                    "--sch",
                    str(sch_path),
                    "--pcb",
                    str(pcb_path),
                    "--mode",
                    "diy-water-wash",
                    "--require-routed",
                    "--si-audit",
                    "--report-dir",
                    str(report_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(gate_res.returncode, 0, msg=gate_res.stdout + gate_res.stderr)

            drc_data = json.loads((report_dir / "drc_report.json").read_text(encoding="utf-8"))
            drc_errs = [v for v in drc_data.get("violations", []) if v.get("severity") == "error"]
            self.assertEqual(drc_errs, [])
            self.assertEqual(len(drc_data.get("unconnected_items", [])), 0)

            si_data = json.loads((report_dir / "si_emc_audit.json").read_text(encoding="utf-8"))
            bus_si001 = [
                f for f in si_data["findings"]["acute_or_90deg_bends"] if f["net"] in {"STEP1", "DIR1", "EN1"}
            ]
            self.assertEqual(bus_si001, [])
            self.assertEqual(route_rep["polish"]["skipped_locked"], 6)

            # Also verify unlocked non-pad-corner routes with --polish yield SI-001 == 0 and pass --si-strict
            unlocked_spec = json.loads(spec_path.read_text(encoding="utf-8"))
            unlocked_spec["routes"] = [
                {
                    "net": "+5V",
                    "layer": "B.Cu",
                    "width_mm": 1.8,
                    "locked": False,
                    "snap_endpoints": True,
                    "points_mm": [
                        [12.0, 35.0],
                        [16.0, 35.0],
                        [16.0, 28.0],
                        [20.0, 28.0],
                        [40.0, 28.0],
                        [62.0, 28.0],
                        [62.0, 26.0],
                    ],
                },
                {
                    "net": "GND",
                    "layer": "B.Cu",
                    "width_mm": 1.8,
                    "locked": False,
                    "snap_endpoints": True,
                    "points_mm": [[12.0, 32.46], [10.0, 32.46], [10.0, 14.0], [40.0, 14.0], [40.0, 17.84]],
                },
            ]
            unlocked_spec_path = Path(tmp) / "corridor_unlocked.json"
            unlocked_spec_path.write_text(json.dumps(unlocked_spec, indent=2), encoding="utf-8")
            unlocked_dir = Path(tmp) / "corridor_unlocked_proj"
            out_u = sk.scaffold_from_contract(unlocked_spec_path, out_dir=unlocked_dir, no_kicad_lib=False)
            route_u_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "route_corridor.py"),
                    "--spec",
                    str(unlocked_spec_path),
                    "--pcb",
                    str(out_u["pcb"]),
                    "--polish",
                    "--no-backup",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(route_u_res.returncode, 0, msg=route_u_res.stdout + route_u_res.stderr)
            report_u_dir = Path(tmp) / "gate_u_reports"
            gate_u_res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "kicad_gate.py"),
                    "--sch",
                    str(out_u["sch"]),
                    "--pcb",
                    str(out_u["pcb"]),
                    "--mode",
                    "diy-water-wash",
                    "--require-routed",
                    "--si-audit",
                    "--report-dir",
                    str(report_u_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(gate_u_res.returncode, 0, msg=gate_u_res.stdout + gate_u_res.stderr)
            si_u_data = json.loads((report_u_dir / "si_emc_audit.json").read_text(encoding="utf-8"))
            self.assertEqual(si_u_data["summary"]["acute_or_90deg_bends"], 0)


class TestRoutePolisher(unittest.TestCase):
    def test_split_collinear_junctions_splits_t_via_pad_and_respects_locked(self) -> None:
        segments = [
            # Long unlocked segment split by T-junction (20,10), via (30,10), and pad (40,10)
            {
                "start": (10.0, 10.0),
                "end": (50.0, 10.0),
                "width_mm": 0.25,
                "layer": "F.Cu",
                "net_id": 1,
                "net": "SIG",
                "locked": False,
            },
            # T-branch meeting at (20,10)
            {
                "start": (20.0, 10.0),
                "end": (20.0, 20.0),
                "width_mm": 0.25,
                "layer": "F.Cu",
                "net_id": 1,
                "net": "SIG",
                "locked": False,
            },
            # Locked collinear segment with a branch at (15, 30) should stay intact
            {
                "start": (10.0, 30.0),
                "end": (25.0, 30.0),
                "width_mm": 0.25,
                "layer": "F.Cu",
                "net_id": 1,
                "net": "SIG",
                "locked": True,
            },
            {
                "start": (15.0, 30.0),
                "end": (15.0, 35.0),
                "width_mm": 0.25,
                "layer": "F.Cu",
                "net_id": 1,
                "net": "SIG",
                "locked": False,
            },
            # Degenerate zero-length segment should be removed
            {
                "start": (5.0, 5.0),
                "end": (5.0, 5.0),
                "width_mm": 0.25,
                "layer": "F.Cu",
                "net_id": 1,
                "net": "SIG",
                "locked": False,
            },
        ]
        vias = [{"at": (30.0, 10.0), "layers": ["F.Cu", "B.Cu"], "net_id": 1, "net": "SIG"}]
        pads = [{"x_mm": 40.0, "y_mm": 10.0, "layers": ["F.Cu"], "net_id": 1, "net": "SIG", "is_npth": False}]

        cleaned, splits = _routing.split_collinear_junctions(
            segments,
            pads=pads,
            vias=vias,
            respect_locked=True,
        )
        self.assertEqual(splits, 3)
        # 4 pieces from (10,10)-(50,10) + 1 T-branch + 1 locked intact + 1 locked branch = 7
        self.assertEqual(len(cleaned), 7)
        locked_segs = [s for s in cleaned if s["locked"]]
        self.assertEqual(len(locked_segs), 1)
        self.assertEqual(locked_segs[0]["start"], (10.0, 30.0))
        self.assertEqual(locked_segs[0]["end"], (25.0, 30.0))

    def test_polish_zeroes_si001_on_golden_and_bad_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # 1. golden_bad_si_emc.kicad_pcb (0.2 mm corner) -> SI-001 == 0
            gold_out = tdir / "golden_polished.kicad_pcb"
            gold_json = tdir / "golden_polish.json"
            res_gold = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "polish_routes.py"),
                    "--pcb",
                    str(FIXTURES_DIR / "golden_bad_si_emc.kicad_pcb"),
                    "--out-pcb",
                    str(gold_out),
                    "--out-json",
                    str(gold_json),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_gold.returncode, 0, msg=res_gold.stdout + res_gold.stderr)
            gp = json.loads(gold_json.read_text(encoding="utf-8"))
            self.assertEqual(gp["bends_before"], 1)
            self.assertEqual(gp["bends_chamfered"], 1)
            self.assertEqual(gp["bends_after"], 0)
            _, audit_gold = _run_audit_json(gold_out, tdir / "audit_gold.json")
            self.assertEqual(audit_gold["summary"]["acute_or_90deg_bends"], 0)

            # 2. polish_bends_bad.kicad_pcb -> reduces SI-001 to only protected pad/locked/keepout bends
            bad_out = tdir / "bad_polished.kicad_pcb"
            bad_json = tdir / "bad_polish.json"
            _, audit_before = _run_audit_json(FIXTURES_DIR / "polish_bends_bad.kicad_pcb", tdir / "audit_before.json")
            self.assertEqual(audit_before["summary"]["acute_or_90deg_bends"], 7)

            res_bad = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "polish_routes.py"),
                    "--pcb",
                    str(FIXTURES_DIR / "polish_bends_bad.kicad_pcb"),
                    "--out-pcb",
                    str(bad_out),
                    "--out-json",
                    str(bad_json),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bad.returncode, 0, msg=res_bad.stdout + res_bad.stderr)
            bp = json.loads(bad_json.read_text(encoding="utf-8"))
            self.assertEqual(bp["splits_performed"], 1)
            self.assertEqual(bp["bends_chamfered"], 4)
            self.assertEqual(bp["bends_before"], 7)
            self.assertEqual(bp["bends_after"], 3)
            self.assertEqual(bp["skipped_pad_anchored"], 1)
            self.assertEqual(bp["skipped_locked"], 1)
            self.assertEqual(bp["skipped_keepout"], 1)

            _, audit_after = _run_audit_json(bad_out, tdir / "audit_after.json")
            self.assertEqual(audit_after["summary"]["acute_or_90deg_bends"], 3)
            self.assertEqual(audit_after["summary"]["keepout_intrusions"], 0)
            remaining_nets = {f["net"] for f in audit_after["findings"]["acute_or_90deg_bends"]}
            self.assertEqual(remaining_nets, {"SIG_PAD_CORNER", "SIG_LOCKED", "SIG_KEEPOUT"})

            # Live KiCad DRC keeps unconnected_items == 0 (pad-anchored corner stayed connected)
            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                drc_data = _run_kicad_drc(kicad_cli, bad_out, tdir / "bad_polished_drc.json")
                self.assertEqual(len(drc_data.get("unconnected_items", [])), 0)

    def test_polish_idempotent_on_clean_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            clean_out = tdir / "clean_polished.kicad_pcb"
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "polish_routes.py"),
                    "--pcb",
                    str(FIXTURES_DIR / "polish_bends_clean.kicad_pcb"),
                    "--out-pcb",
                    str(clean_out),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            rep = json.loads(res.stdout)
            self.assertEqual(rep["splits_performed"], 0)
            self.assertEqual(rep["bends_chamfered"], 0)
            self.assertEqual(rep["bends_after"], 0)

            rc_audit, audit_clean = _run_audit_json(clean_out, tdir / "audit_clean.json", strict=True)
            self.assertEqual(rc_audit, 0)
            self.assertEqual(audit_clean["summary"]["acute_or_90deg_bends"], 0)

    def test_polish_protections_bare_locked_include_locked_dry_run_and_backup(self) -> None:
        pcb_bare_locked = (
            '(kicad_pcb (version 20240108) (generator "bare_locked_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "LNET")\n'
            '  (gr_rect (start 0 0) (end 50 50) (layer "Edge.Cuts"))\n'
            '  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1) locked)\n'
            '  (segment (start 20 10) (end 20 20) (width 0.25) (layer "F.Cu") (net 1) locked)\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "bare.kicad_pcb"
            pcb_path.write_text(pcb_bare_locked, encoding="utf-8")
            orig_bytes = pcb_path.read_bytes()

            # --dry-run leaves file untouched and creates no .bak
            res_dry = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "polish_routes.py"), "--pcb", str(pcb_path), "--dry-run", "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_dry.returncode, 0)
            self.assertEqual(pcb_path.read_bytes(), orig_bytes)
            self.assertFalse(pcb_path.with_name(pcb_path.name + ".bak").exists())
            dry_rep = json.loads(res_dry.stdout)
            self.assertEqual(dry_rep["bends_chamfered"], 0)
            self.assertEqual(dry_rep["skipped_locked"], 1)

            # Default in-place overwrite skips bare `locked`, creates .bak
            res_def = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "polish_routes.py"), "--pcb", str(pcb_path), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_def.returncode, 0)
            self.assertTrue(pcb_path.with_name(pcb_path.name + ".bak").is_file())
            def_rep = json.loads(res_def.stdout)
            self.assertEqual(def_rep["bends_chamfered"], 0)
            self.assertEqual(def_rep["skipped_locked"], 1)

            # --include-locked chamfers bare `locked` bend cleanly
            res_inc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "polish_routes.py"),
                    "--pcb",
                    str(pcb_path),
                    "--include-locked",
                    "--no-backup",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_inc.returncode, 0)
            inc_rep = json.loads(res_inc.stdout)
            self.assertEqual(inc_rep["bends_chamfered"], 1)
            self.assertEqual(inc_rep["bends_after"], 0)


class TestSpecctraAndFreeRoutingBridge(unittest.TestCase):
    def test_specctra_parser_hash_and_string_quote_and_units(self) -> None:
        dsn_sample = (
            '(pcb "demo.dsn"\n'
            '  (parser (string_quote ") (space_in_quoted_tokens on))\n'
            '  (image Package#1 (pin Pad_1#rect 1 0 0))\n'
            '  (net "NET#A" (pins U1-1 U2-1))\n'
            ')\n'
        )
        ast_node = _routing.parse_specctra_sexp(dsn_sample)
        self.assertEqual(ast_node[0], "pcb")
        img = _sexp.find_sub(ast_node, "image")
        self.assertEqual(str(img[1]), "Package#1")
        pin = _sexp.find_sub(img, "pin")
        self.assertEqual(str(pin[1]), "Pad_1#rect")
        dumped = _routing.dump_specctra_sexp(ast_node)
        self.assertIn('(string_quote ")', dumped)
        self.assertIn("Package#1", dumped)

        # specctra_to_mm across all 4 resolution units
        self.assertAlmostEqual(_routing.specctra_to_mm(10000, "um", 10), 1.0, places=7)
        self.assertAlmostEqual(_routing.specctra_to_mm(25, "mm", 10), 2.5, places=7)
        self.assertAlmostEqual(_routing.specctra_to_mm(1000, "mil", 10), 2.54, places=7)
        self.assertAlmostEqual(_routing.specctra_to_mm(10, "inch", 10), 25.4, places=7)
        self.assertAlmostEqual(_routing.specctra_to_mm(10, "in", 10), 25.4, places=7)
        with self.assertRaises(ValueError):
            _routing.specctra_to_mm(10, "km", 1)
        with self.assertRaises(ValueError):
            _routing.specctra_to_mm(10, "mm", 0)

    def test_dsn_ses_roundtrip_rotated_bcu_keepouts_npth_netclasses_locked_and_pours(self) -> None:
        # 2-layer PCB with rotated 33.5 deg SMD footprint on B.Cu, NPTH hole, native keepout,
        # locked track, unlocked track, and filled_polygon pour.
        pcb_2l_text = (
            '(kicad_pcb (version 20240108) (generator "dsn_rt")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "+5V") (net 2 "SIG_RT") (net 3 "SIG_LOCKED")\n'
            '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts"))\n'
            '  (footprint "Package_SO:ROT" (layer "B.Cu") (at 30 25 33.5)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 2 0 33.5) (size 1.2 0.6) (layers "B.Cu") (net 2 "SIG_RT"))\n'
            '    (pad "2" smd rect (at -2 0 33.5) (size 1.2 0.6) (layers "B.Cu") (net 3 "SIG_LOCKED"))\n'
            '  )\n'
            '  (footprint "Connector:HDR" (layer "F.Cu") (at 55 25 0)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "SIG_RT"))\n'
            '    (pad "2" thru_hole circle (at 0 2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 3 "SIG_LOCKED"))\n'
            '  )\n'
            '  (footprint "MountingHole:MH_3.2" (layer "F.Cu") (at 5 5 0)\n'
            '    (property "Reference" "H1")\n'
            '    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu"))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (name "ANT_KO") (layers "F.Cu" "B.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 65 5) (xy 78 5) (xy 78 20) (xy 65 20)))\n'
            '  )\n'
            '  (zone (net 1) (net_name "+5V") (layer "B.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 79 1) (xy 79 59) (xy 1 59)))\n'
            '    (filled_polygon (layer "B.Cu") (pts (xy 1 1) (xy 79 1) (xy 79 59) (xy 1 59)))\n'
            '  )\n'
            '  (segment (start 28.3324 26.1039) (end 55 27.54) (width 0.4) (layer "B.Cu") (net 3) (locked yes) (uuid "00000000-0000-4000-8000-000000000901"))\n'
            '  (segment (start 31.6676 23.8961) (end 40 23.8961) (width 0.25) (layer "B.Cu") (net 2) (uuid "00000000-0000-4000-8000-000000000902"))\n'
            ')\n'
        )
        pro_data = {
            "net_settings": {
                "classes": [
                    {"name": "Default", "track_width": 0.25, "clearance": 0.2, "via_diameter": 0.6, "via_drill": 0.3},
                    {"name": "POWER", "track_width": 1.2, "clearance": 0.4, "via_diameter": 1.0, "via_drill": 0.5},
                ],
                "netclass_assignments": {"+5V": "POWER"},
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "rt.kicad_pcb"
            pro_path = tdir / "rt.kicad_pro"
            pcb_path.write_text(pcb_2l_text, encoding="utf-8")
            pro_path.write_text(json.dumps(pro_data), encoding="utf-8")

            pcb_root = _sexp.parse_sexp(pcb_2l_text)
            dsn_text, dsn_meta = _routing.export_pcb_to_dsn(pcb_root, pcb_path=pcb_path)
            self.assertEqual(dsn_meta["npth_keepouts"], 1)
            self.assertEqual(dsn_meta["wires_protected"], 1)
            self.assertEqual(dsn_meta["wires_routed"], 1)

            dsn_ast = _routing.parse_specctra_sexp(dsn_text)
            # Check rotated pad position in image pin and (place U1 ... front 0 (lock_type position))
            placement_node = _sexp.find_sub(dsn_ast, "placement")
            places = [
                p
                for comp in _sexp.find_all_sub(placement_node, "component")
                for p in _sexp.find_all_sub(comp, "place")
            ]
            place_u1 = [p for p in places if str(p[1]) == "U1"][0]
            self.assertEqual(str(place_u1[4]), "front")
            self.assertEqual(str(place_u1[5]), "0")
            self.assertEqual(str(_sexp.find_sub(place_u1, "lock_type")[1]), "position")

            # Verify board-relative pad 1 offset: local (2, 0) rotated 33.5 deg CCW in KiCad Y-down -> (+1.6676, -1.1039)
            ctx = _routing.extract_routing_context(pcb_root)
            u1_pad1 = next(p for p in ctx["pads"] if p["ref"] == "U1" and p["num"] == "1")
            expected_bx = 30.0 + 2.0 * math.cos(math.radians(33.5))
            expected_by = 25.0 - 2.0 * math.sin(math.radians(33.5))
            self.assertAlmostEqual(u1_pad1["x_mm"], expected_bx, places=3)
            self.assertAlmostEqual(u1_pad1["y_mm"], expected_by, places=3)

            # Verify rotated rectangle exported as polygon in padstack and NPTH 16-vertex keepout
            library_node = _sexp.find_sub(dsn_ast, "library")
            self.assertTrue(
                any(
                    _sexp.find_sub(sh, "polygon") is not None
                    for ps in _sexp.find_all_sub(library_node, "padstack")
                    for sh in _sexp.find_all_sub(ps, "shape")
                )
            )
            structure_node = _sexp.find_sub(dsn_ast, "structure")
            npth_kos = [k for k in _sexp.find_all_sub(structure_node, "keepout") if "H1_NPTH" in str(k[1])]
            self.assertEqual(len(npth_kos), 2)  # F.Cu + B.Cu
            npth_poly = _sexp.find_sub(npth_kos[0], "polygon")
            # polygon tag + layer + aperture(0) + 17*(x,y) closed = 3 + 34 = 37 elements
            self.assertEqual(len(npth_poly), 37)

            # Verify NetClass rules exported
            network_node = _sexp.find_sub(dsn_ast, "network")
            classes = {str(c[1]): c for c in _sexp.find_all_sub(network_node, "class")}
            self.assertIn("Default", classes)
            def_rule = _sexp.find_sub(classes["Default"], "rule")
            self.assertEqual(_sexp.find_sub(def_rule, "width")[1], "2500")
            self.assertEqual(_sexp.find_sub(def_rule, "clearance")[1], "2000")

            # Verify locked track exported as (type protect)
            wiring_node = _sexp.find_sub(dsn_ast, "wiring")
            wires = _sexp.find_all_sub(wiring_node, "wire")
            locked_wire = [w for w in wires if str(_sexp.find_sub(w, "net")[1]) == "SIG_LOCKED"][0]
            self.assertEqual(_sexp.find_sub(locked_wire, "type")[1], "protect")

            # Re-import .ses echoing locked track + new routed segment for SIG_RT + unknown net
            ses_text = (
                '(session "rt.ses"\n'
                '  (routes\n'
                '    (resolution um 10)\n'
                '    (library_out\n'
                '      (padstack "Via[0-1]_600:300_um" (shape (circle "F.Cu" 6000)) (shape (circle "B.Cu" 6000)))\n'
                '    )\n'
                '    (network_out\n'
                '      (net "SIG_LOCKED"\n'
                '        (wire (path "B.Cu" 4000 283324 -261039 550000 -275400) (type protect))\n'
                '      )\n'
                '      (net "SIG_RT"\n'
                '        (wire (path "B.Cu" 2500 316676 -238961 450000 -238961 550000 -250000))\n'
                '        (via "Via[0-1]_600:300_um" 450000 -238961)\n'
                '      )\n'
                '      (net "GHOST_NET"\n'
                '        (wire (path "F.Cu" 2500 0 0 10000 0))\n'
                '      )\n'
                '    )\n'
                '  )\n'
                ')\n'
            )
            imp_summary = _routing.import_ses_into_pcb(pcb_root, ses_text)
            self.assertEqual(imp_summary["nets_imported"], 2)
            self.assertEqual(imp_summary["unknown_nets"], ["GHOST_NET"])
            self.assertEqual(imp_summary["locked_preserved"], 1)
            self.assertEqual(imp_summary["unlocked_replaced"], 1)
            self.assertEqual(imp_summary["segments_added"], 2)
            self.assertEqual(imp_summary["vias_added"], 1)

            # Locked segment was NOT duplicated and filled_polygon pour survived
            ctx_after = _routing.extract_routing_context(pcb_root)
            sig_locked_segs = [s for s in ctx_after["segments"] if s["net"] == "SIG_LOCKED"]
            self.assertEqual(len(sig_locked_segs), 1)
            self.assertTrue(sig_locked_segs[0]["locked"])
            pour_zones = [z for z in _sexp.find_all_sub(pcb_root, "zone") if _sexp.find_sub(z, "keepout") is None]
            self.assertEqual(len(pour_zones), 1)
            self.assertIsNotNone(_sexp.find_sub(pour_zones[0], "filled_polygon"))

            # Verify DIY 1-layer board emits F.Cu keepout and via_keepout
            pcb_1l = _sexp.parse_sexp(
                '(kicad_pcb (version 20240108)\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "S")\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
                ')\n'
            )
            diy_dsn, diy_meta = _routing.export_pcb_to_dsn(
                pcb_1l, contract={"board": {"layers": 1}, "fab": {"mode": "diy-water-wash"}}
            )
            self.assertTrue(diy_meta["single_sided_bcu"])
            diy_struct = _sexp.find_sub(_routing.parse_specctra_sexp(diy_dsn), "structure")
            fcu_kos = [
                k
                for k in _sexp.find_all_sub(diy_struct, "keepout")
                if _sexp.find_sub(k, "polygon") and str(_sexp.find_sub(k, "polygon")[1]) == "F.Cu"
            ]
            fcu_vkos = [
                k
                for k in _sexp.find_all_sub(diy_struct, "via_keepout")
                if _sexp.find_sub(k, "polygon") and str(_sexp.find_sub(k, "polygon")[1]) == "F.Cu"
            ]
            self.assertGreaterEqual(len(fcu_kos), 1)
            self.assertGreaterEqual(len(fcu_vkos), 1)

    def test_java_version_parser_and_freerouting_cmd_profiles(self) -> None:
        self.assertEqual(route_freerouting.parse_java_major_version('openjdk version "1.8.0_401"'), 8)
        self.assertEqual(route_freerouting.parse_java_major_version('openjdk version "17.0.10" 2024-01-16'), 17)
        self.assertEqual(route_freerouting.parse_java_major_version('java version "21.0.2"'), 21)
        self.assertIsNone(route_freerouting.parse_java_major_version(""))

        cmd_19 = route_freerouting.build_freerouting_cmd(
            "java", "fr.jar", "a.dsn", "a.ses", max_passes=12, cli_profile="v1.9"
        )
        self.assertEqual(cmd_19, ["java", "-jar", "fr.jar", "-de", "a.dsn", "-do", "a.ses", "-mp", "12"])
        cmd_20 = route_freerouting.build_freerouting_cmd(
            "java", "fr.jar", "a.dsn", "a.ses", max_passes=8, cli_profile="v2.0"
        )
        self.assertIn("--gui.enabled=false", cmd_20)
        self.assertIn("-da", cmd_20)

    def test_mock_freerouting_cli_success_polish_timeout_java8_check_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "fr_demo.kicad_pcb"
            pcb_path.write_text(
                '(kicad_pcb (version 20240108) (generator "fr_mock")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG")\n'
                '  (gr_rect (start 0 0) (end 50 40) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts"))\n'
                '  (footprint "R:R0603" (layer "F.Cu") (at 10 20 0)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG"))\n'
                '  )\n'
                '  (footprint "R:R0603" (layer "F.Cu") (at 30 10 0)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            dsn_path = tdir / "fr_demo.dsn"
            ses_path = tdir / "fr_demo.ses"
            mock_script = tdir / "mock_fr.py"
            mock_script.write_text(
                "import sys, time\n"
                "from pathlib import Path\n"
                "mode = sys.argv[1]\n"
                "if mode == 'sleep':\n"
                "    time.sleep(2.0)\n"
                "elif mode == 'java8':\n"
                "    sys.stderr.write('Exception in thread \"main\" java.lang.UnsupportedClassVersionError: bad version\\n')\n"
                "    sys.exit(1)\n"
                "elif mode == 'route':\n"
                "    ses = Path(sys.argv[2])\n"
                "    ses.write_text(\n"
                "        '(session \"fr_demo.ses\"\\n'\n"
                "        '  (routes (resolution um 10)\\n'\n"
                "        '    (network_out\\n'\n"
                "        '      (net \"SIG\" (wire (path \"F.Cu\" 2500 100000 -200000 300000 -200000 300000 -100000)))\\n'\n"
                "        '    )\\n'\n"
                "  '  )\\n'\n"
                "        ')\\n',\n"
                "        encoding='utf-8',\n"
                "    )\n",
                encoding="utf-8",
            )

            # 1. Timeout handling
            with mock.patch.object(
                route_freerouting,
                "build_freerouting_cmd",
                return_value=[sys.executable, str(mock_script), "sleep"],
            ):
                res_to = route_freerouting.run_freerouting_cli("java", "fr.jar", dsn_path, ses_path, timeout_sec=0.1)
                self.assertFalse(res_to["ok"])
                self.assertTrue(res_to["timed_out"])
                self.assertIn("timed out", res_to["error"].lower())

            # 2. Java 8 UnsupportedClassVersionError diagnostic
            with mock.patch.object(
                route_freerouting,
                "build_freerouting_cmd",
                return_value=[sys.executable, str(mock_script), "java8"],
            ):
                res_j8 = route_freerouting.run_freerouting_cli("java", "fr.jar", dsn_path, ses_path, timeout_sec=5.0)
                self.assertFalse(res_j8["ok"])
                self.assertIn("UnsupportedClassVersionError", res_j8["error"])

            # 3. Normal .ses generation + --polish via main()
            out_pcb = tdir / "fr_routed.kicad_pcb"
            fake_env = {
                "ready": True,
                "java_path": sys.executable,
                "java_major": 21,
                "java_version_raw": 'openjdk version "21.0.2"',
                "freerouting_jar": str(mock_script),
                "recommended_version": route_freerouting.RECOMMENDED_FREEROUTING_VERSION,
                "min_java_major": route_freerouting.MIN_JAVA_MAJOR_VERSION,
                "releases_url": route_freerouting.UPSTREAM_RELEASES_URL,
                "missing_reasons": [],
            }
            out_json = tdir / "fr_report.json"
            with mock.patch.object(route_freerouting, "check_freerouting_env", return_value=fake_env), mock.patch.object(
                route_freerouting,
                "build_freerouting_cmd",
                return_value=[sys.executable, str(mock_script), "route", str(ses_path)],
            ):
                rc = route_freerouting.main(
                    [
                        "--pcb",
                        str(pcb_path),
                        "--out-pcb",
                        str(out_pcb),
                        "--dsn",
                        str(dsn_path),
                        "--ses",
                        str(ses_path),
                        "--polish",
                        "--chamfer-mm",
                        "0.5",
                        "--out-json",
                        str(out_json),
                        "--no-backup",
                    ]
                )
            self.assertEqual(rc, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "ok")
            self.assertEqual(rep["import_summary"]["segments_added"], 2)
            self.assertEqual(rep["polish_summary"]["bends_chamfered"], 1)
            self.assertEqual(rep["polish_summary"]["bends_after"], 0)
            _, audit_fr = _run_audit_json(out_pcb, tdir / "audit_fr.json")
            self.assertEqual(audit_fr["summary"]["acute_or_90deg_bends"], 0)

            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                drc_data = _run_kicad_drc(kicad_cli, out_pcb, tdir / "fr_drc.json")
                drc_errs = [v for v in drc_data.get("violations", []) if v.get("severity") == "error"]
                self.assertEqual(drc_errs, [])
                self.assertEqual(len(drc_data.get("unconnected_items", [])), 0)

            # 4. --check --json
            chk_json = tdir / "check.json"
            res_chk = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "route_freerouting.py"),
                    "--check",
                    "--jar",
                    str(tdir / "missing_freerouting.jar"),
                    "--out-json",
                    str(chk_json),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_chk.returncode, 0)
            chk_data = json.loads(chk_json.read_text(encoding="utf-8"))
            self.assertIn("ready", chk_data)
            self.assertFalse(chk_data["ready"])

            # 5. Missing tool graceful degradation: exit 2 with .dsn written; --allow-missing exits 0
            dsn_miss = tdir / "missing_tool.dsn"
            res_miss2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "route_freerouting.py"),
                    "--pcb",
                    str(pcb_path),
                    "--dsn",
                    str(dsn_miss),
                    "--jar",
                    str(tdir / "nonexistent.jar"),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_miss2.returncode, 2)
            self.assertTrue(dsn_miss.is_file())
            self.assertEqual(json.loads(res_miss2.stdout)["status"], "skipped_missing_tool")

            res_miss0 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "route_freerouting.py"),
                    "--pcb",
                    str(pcb_path),
                    "--dsn",
                    str(dsn_miss),
                    "--jar",
                    str(tdir / "nonexistent.jar"),
                    "--allow-missing",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_miss0.returncode, 0)
            self.assertEqual(json.loads(res_miss0.stdout)["status"], "skipped_missing_tool")


class TestPhase4StdlibAndDualImport(unittest.TestCase):
    def test_ast_stdlib_only_imports(self) -> None:
        files = [
            *sorted((SCRIPTS_DIR / "_routing").glob("*.py")),
            SCRIPTS_DIR / "route_corridor.py",
            SCRIPTS_DIR / "polish_routes.py",
            SCRIPTS_DIR / "route_freerouting.py",
        ]
        allowed_top = set(sys.stdlib_module_names) | {
            "__future__",
            "_eco",
            "_placement",
            "_routing",
            "_scaffold",
            "_sexp",
            "scripts",
        }
        allowed_rel = {"common", "corridor", "polish", "specctra", "_eco", "_placement", "_routing", "_scaffold", "_sexp"}
        for fpath in files:
            tree = ast.parse(fpath.read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        if node.module:
                            self.assertIn(
                                node.module.split(".")[0],
                                allowed_rel,
                                msg=f"Unexpected relative import in {fpath.name}: {node.module}",
                            )
                    elif node.module:
                        imported.add(node.module.split(".")[0])
            self.assertFalse(
                imported - allowed_top,
                msg=f"Non-stdlib imports in {fpath.name}: {sorted(imported - allowed_top)}",
            )

    def test_dual_import_and_cli_help(self) -> None:
        expected_exports = (
            "RoutingRules",
            "route_corridors_on_ast",
            "split_collinear_junctions",
            "chamfer_bends_45deg",
            "polish_pcb_ast",
            "parse_specctra_sexp",
            "parse_specctra_sexp_all",
            "dump_specctra_sexp",
            "specctra_to_mm",
            "export_pcb_to_dsn",
            "import_ses_into_pcb",
        )
        exports_tuple_repr = repr(expected_exports)

        for snippet in (
            (
                "import sys; sys.path.insert(0, 'scripts'); "
                "import _routing, route_corridor, polish_routes, route_freerouting; "
                f"assert all(hasattr(_routing, s) for s in {exports_tuple_repr}); "
                "assert route_corridor.route_corridors_on_ast is _routing.route_corridors_on_ast"
            ),
            (
                "from scripts import _routing, route_corridor, polish_routes, route_freerouting; "
                f"assert all(hasattr(_routing, s) for s in {exports_tuple_repr}); "
                "assert route_freerouting.export_pcb_to_dsn is _routing.export_pcb_to_dsn"
            ),
        ):
            res = subprocess.run(
                [sys.executable, "-c", snippet],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

        for script_name in ("route_corridor.py", "polish_routes.py", "route_freerouting.py"):
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / script_name), "--help"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"{script_name} --help failed: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
