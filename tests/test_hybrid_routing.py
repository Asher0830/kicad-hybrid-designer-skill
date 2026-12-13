#!/usr/bin/env python3
"""Phase 3 (v0.3.0-beta) tests for Hybrid Routing (Stage 1-2 Locked A* + FreeRouting 2.6 + Stage 4 A* Fallback)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import (  # noqa: E402
    _routing,
    _sexp,
    audit_si_emc,
    kicad_gate,
    route_freerouting,
    run_pipeline,
)
from scripts._pipeline import check_pcb_connectivity  # noqa: E402
from scripts._routing.astar import route_pcb_astar  # noqa: E402
from scripts._routing.common import (  # noqa: E402
    RoutingRules,
    _segment_to_pad_edge_dist,
    extract_routing_context,
    segment_to_segment_dist,
)
from scripts._routing.polish import polish_pcb_ast  # noqa: E402
from scripts._routing.specctra import (  # noqa: E402
    export_pcb_to_dsn,
    import_ses_into_pcb,
    parse_specctra_sexp,
)


def _qfn24_mod_text() -> str:
    lines = [
        '(footprint "QFN-24-1EP_P0.5mm" (layer "F.Cu")',
        '  (fp_text reference "U1" (at 0 -4.0) (layer "F.SilkS"))',
        '  (fp_text value "MCU_QFN" (at 0 4.0) (layer "F.Fab"))',
        '  (fp_rect (start -3.2 -3.2) (end 3.2 3.2) (stroke (width 0.05)) (layer "F.CrtYd"))',
    ]
    offs = (-1.25, -0.75, -0.25, 0.25, 0.75, 1.25)
    pidx = 1
    for o in offs:
        lines.append(f'  (pad "{pidx}" smd rect (at -2.45 {o}) (size 0.80 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    for o in offs:
        lines.append(f'  (pad "{pidx}" smd rect (at {o} 2.45) (size 0.28 0.80) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    for o in reversed(offs):
        lines.append(f'  (pad "{pidx}" smd rect (at 2.45 {o}) (size 0.80 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    for o in reversed(offs):
        lines.append(f'  (pad "{pidx}" smd rect (at {o} -2.45) (size 0.28 0.80) (layers "F.Cu" "F.Paste" "F.Mask"))')
        pidx += 1
    lines.append('  (pad "25" smd rect (at 0 0) (size 2.5 2.5) (layers "F.Cu" "F.Paste" "F.Mask"))')
    lines.append(")")
    return "\n".join(lines) + "\n"


def _make_hybrid_4layer_spec(fp_dir: Path, *, strategy: str = "hybrid") -> dict:
    return {
        "project": "qfn_4l_hybrid",
        "board": {"width_mm": 80.0, "height_mm": 58.0, "layers": 4},
        "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313", "power_current_a": 1.0},
        "netclasses": {
            "POWER": ["+3V3", "GND"],
            "USB_DIFF": ["USB_D_P", "USB_D_N"],
            "SPI": ["SPI_SCK", "SPI_MOSI"],
            "LOGIC": ["GPIO1", "GPIO2", "GPIO3", "GPIO4"],
            "DEFAULT": ["LED_STAT", "BTN_RST"],
        },
        "pours": [
            {"net": "GND", "layer": "In1.Cu"},
            {"net": "+3V3", "layer": "In2.Cu"},
        ],
        "keepouts": [
            {
                "name": "RF_KEEPOUT",
                "x1_mm": 62.0,
                "y1_mm": 0.0,
                "x2_mm": 80.0,
                "y2_mm": 18.0,
                "layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
                "disallow": ["tracks", "vias", "copperpour"],
            },
        ],
        "routing": {"strategy": strategy},
        "components": [
            {
                "ref": "U1",
                "value": "MCU_QFN",
                "footprint": "TestQFN:QFN24_EP",
                "x_mm": 36.0,
                "y_mm": 28.0,
                "locked": True,
                "pins": {
                    "2": "USB_D_P",
                    "3": "USB_D_N",
                    "5": "+3V3",
                    "6": "GND",
                    "8": "GPIO1",
                    "9": "GPIO2",
                    "10": "GPIO3",
                    "11": "GPIO4",
                    "14": "SPI_SCK",
                    "16": "SPI_MOSI",
                    "18": "+3V3",
                    "20": "LED_STAT",
                    "22": "BTN_RST",
                    "24": "GND",
                    "25": "GND",
                },
                "nc": ["1", "4", "7", "12", "13", "15", "17", "19", "21", "23"],
            },
            {
                "ref": "J_USB",
                "value": "USB_HDR",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                "x_mm": 10.0,
                "y_mm": 24.5,
                "locked": True,
                "pins": {"1": "+3V3", "2": "USB_D_P", "3": "USB_D_N", "4": "GND"},
            },
            {
                "ref": "J_SPI",
                "value": "SPI_HDR",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                "x_mm": 64.0,
                "y_mm": 36.0,
                "locked": True,
                "pins": {"1": "SPI_SCK", "2": "SPI_MOSI", "3": "+3V3", "4": "GND"},
            },
            {
                "ref": "J_IO",
                "value": "IO_HDR",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                "x_mm": 32.0,
                "y_mm": 47.0,
                "rot_deg": 90.0,
                "locked": True,
                "pins": {"1": "GPIO1", "2": "GPIO2", "3": "GPIO3", "4": "GPIO4"},
            },
            {
                "ref": "R_G1",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "x_mm": 24.0,
                "y_mm": 40.0,
                "locked": True,
                "pins": {"1": "GPIO1", "2": "GPIO2"},
            },
            {
                "ref": "R_G2",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "x_mm": 48.0,
                "y_mm": 40.0,
                "locked": True,
                "pins": {"1": "GPIO3", "2": "GPIO4"},
            },
            {
                "ref": "R_LED",
                "value": "1k",
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "x_mm": 50.0,
                "y_mm": 20.0,
                "locked": True,
                "pins": {"1": "LED_STAT", "2": "BTN_RST"},
            },
            {
                "ref": "J_AUX",
                "value": "AUX_HDR",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
                "x_mm": 44.0,
                "y_mm": 10.0,
                "locked": True,
                "pins": {"1": "LED_STAT", "2": "BTN_RST"},
            },
            {
                "ref": "C1",
                "value": "100nF",
                "footprint": "Capacitor_SMD:C_0603_1608Metric",
                "x_mm": 28.0,
                "y_mm": 23.0,
                "locked": True,
                "pins": {"1": "+3V3", "2": "GND"},
            },
        ],
        "mounting_holes": [
            {"ref": "H1", "x_mm": 5.0, "y_mm": 5.0, "drill_mm": 3.2},
            {"ref": "H2", "x_mm": 75.0, "y_mm": 53.0, "drill_mm": 3.2},
        ],
    }


def _locked_snapshot(pcb_root: list) -> tuple[set[tuple], set[tuple]]:
    ctx = extract_routing_context(pcb_root)
    segs = {
        (s["net"], s["layer"], s["width_mm"], s["start"], s["end"])
        for s in ctx["segments"]
        if s["locked"]
    }
    vias = {
        (v["net"], v["size_mm"], v["drill_mm"], v["at"])
        for v in ctx["vias"]
        if v["locked"]
    }
    return segs, vias


class TestPhase3HybridRouting(unittest.TestCase):
    def test_astar_critical_only_locks_critical_and_defers_low_speed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fp_dir = tdir / "TestQFN.pretty"
            fp_dir.mkdir()
            (fp_dir / "QFN24_EP.kicad_mod").write_text(_qfn24_mod_text(), encoding="utf-8")

            spec = _make_hybrid_4layer_spec(fp_dir, strategy="hybrid")
            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            # Run pipeline up to Stage 1-2 via skip routing? Better: scaffold via run_pipeline(routing_strategy="skip") then invoke route_pcb_astar(critical_only=True)
            build_dir = tdir / "build"
            run_pipeline.run_pipeline(
                spec_path,
                build_dir,
                routing_strategy="skip",
                skip_kicad_cli=True,
                require_routed=False,
                footprints_dirs=[fp_dir],
                symbols_dirs=[],
                no_kicad_lib=False,
            )
            pcb_path = build_dir / "qfn_4l_hybrid.kicad_pcb"
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
            rules = RoutingRules.from_sources(pcb_path, contract=spec)

            rep = route_pcb_astar(pcb_root, rules, contract=spec, lock_mode="all", critical_only=True)
            self.assertTrue(rep["critical_only"])
            self.assertEqual(rep["lock_mode"], "all")
            self.assertEqual(rep["failed_connections"], [])
            # Lean v0.3.0 default lock_classes: USB_DIFF locked, SPI & low-speed deferred to FreeRouting
            self.assertIn("USB_D_P", rep["critical_nets_routed"])
            self.assertIn("USB_D_N", rep["critical_nets_routed"])
            self.assertNotIn("SPI_SCK", rep["critical_nets_routed"])
            self.assertNotIn("SPI_MOSI", rep["critical_nets_routed"])
            for deferred_net in ("SPI_SCK", "SPI_MOSI", "GPIO1", "GPIO2", "GPIO3", "GPIO4", "LED_STAT", "BTN_RST"):
                self.assertIn(deferred_net, rep["deferred_nets"])

            # Every emitted segment and via must be locked
            ctx = extract_routing_context(pcb_root)
            self.assertGreater(len(ctx["segments"]), 0)
            self.assertTrue(all(s["locked"] for s in ctx["segments"]))
            self.assertTrue(all(v["locked"] for v in ctx["vias"]))

            # Critical nets are 100% connected; SPI and low-speed nets remain incomplete until Stage 3/4
            conn = check_pcb_connectivity(pcb_root)
            incomplete_names = {item["net"] for item in conn["incomplete_nets"]}
            self.assertNotIn("USB_D_P", incomplete_names)
            self.assertNotIn("USB_D_N", incomplete_names)
            self.assertIn("SPI_SCK", incomplete_names)
            self.assertIn("SPI_MOSI", incomplete_names)
            self.assertIn("GPIO1", incomplete_names)

            # Custom lock_classes including SPI explicitly locks SPI in Stage 1-2
            pcb_root_spi = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
            rep_spi = route_pcb_astar(
                pcb_root_spi,
                rules,
                contract=spec,
                lock_mode="all",
                critical_only=True,
                lock_classes=["RF_50", "HS_CLK", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "SPI"],
            )
            self.assertIn("SPI_SCK", rep_spi["critical_nets_routed"])
            self.assertIn("SPI_MOSI", rep_spi["critical_nets_routed"])
            self.assertNotIn("SPI_SCK", rep_spi["deferred_nets"])
            self.assertIn("GPIO1", rep_spi["deferred_nets"])

    def test_specctra_dsn_class_class_alignment_and_single_vs_split_planes(self) -> None:
        # 1. 4-layer board with single-net inner planes (In1.Cu=GND, In2.Cu=+3V3) + high_speed_4layer.kicad_dru
        pcb_4l_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "+3V3") (net 3 "USB_D_P") (net 4 "USB_D_N") (net 5 "SPI_SCK") (net 6 "GPIO1")\n'
            '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
            '  (footprint "U:QFN" (layer "F.Cu") (at 20 20 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.3) (layers "F.Cu") (net 3 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 0.5) (size 0.5 0.3) (layers "F.Cu") (net 4 "USB_D_N"))\n'
            '    (pad "3" smd rect (at 0 1.0) (size 0.5 0.3) (layers "F.Cu") (net 5 "SPI_SCK"))\n'
            '    (pad "4" smd rect (at 0 1.5) (size 0.5 0.3) (layers "F.Cu") (net 6 "GPIO1"))\n'
            '    (pad "5" smd rect (at 0 2.0) (size 0.5 0.3) (layers "F.Cu") (net 2 "+3V3"))\n'
            '    (pad "6" smd rect (at 0 2.5) (size 0.5 0.3) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "J:HDR" (layer "F.Cu") (at 45 20 0) (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 3 "USB_D_P"))\n'
            '    (pad "2" thru_hole circle (at 0 2.54) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 4 "USB_D_N"))\n'
            '    (pad "3" thru_hole circle (at 0 5.08) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 5 "SPI_SCK"))\n'
            '    (pad "4" thru_hole circle (at 0 7.62) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 6 "GPIO1"))\n'
            '    (pad "5" thru_hole circle (at 0 10.16) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "+3V3"))\n'
            '    (pad "6" thru_hole circle (at 0 12.70) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (name "RF_KEEPOUT") (layers "F.Cu" "In1.Cu" "In2.Cu" "B.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 50 0) (xy 60 0) (xy 60 12) (xy 50 12)))\n'
            '  )\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39)))\n'
            '  )\n'
            '  (zone (net 2) (net_name "+3V3") (layer "In2.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39)))\n'
            '  )\n'
            ')\n'
        )
        contract_4l = {
            "netclasses": {
                "POWER": ["GND", "+3V3"],
                "USB_DIFF": ["USB_D_P", "USB_D_N"],
                "SPI": ["SPI_SCK"],
                "LOGIC": ["GPIO1"],
            }
        }
        dsn_text, dsn_meta = export_pcb_to_dsn(
            _sexp.parse_sexp(pcb_4l_text),
            dru_path=RESOURCES_DIR / "high_speed_4layer.kicad_dru",
            contract=contract_4l,
        )
        self.assertEqual(dsn_meta["planes_exported"], 2)
        self.assertEqual(dsn_meta["power_plane_layers"], ["In1.Cu", "In2.Cu"])
        self.assertGreaterEqual(dsn_meta["class_class_rules_exported"], 4)

        dsn_ast = parse_specctra_sexp(dsn_text)
        struct = _sexp.find_sub(dsn_ast, "structure")
        layer_nodes = {str(ly[1]): ly for ly in _sexp.find_all_sub(struct, "layer")}
        self.assertEqual(str(_sexp.find_sub(layer_nodes["In1.Cu"], "type")[1]), "power")
        self.assertEqual(str(_sexp.find_sub(layer_nodes["In1.Cu"], "use_net")[1]), "GND")
        self.assertEqual(str(_sexp.find_sub(layer_nodes["In2.Cu"], "type")[1]), "power")
        self.assertEqual(str(_sexp.find_sub(layer_nodes["In2.Cu"], "use_net")[1]), "+3V3")
        self.assertEqual(str(_sexp.find_sub(layer_nodes["F.Cu"], "type")[1]), "signal")

        plane_nodes = _sexp.find_all_sub(struct, "plane")
        self.assertEqual(len(plane_nodes), 2)
        # Keepouts on In1.Cu/In2.Cu should only emit via_keepout, not track keepout
        track_ko_layers = {str(_sexp.find_sub(k, "polygon")[1]) for k in _sexp.find_all_sub(struct, "keepout")}
        self.assertNotIn("In1.Cu", track_ko_layers)
        self.assertNotIn("In2.Cu", track_ko_layers)
        via_ko_layers = {str(_sexp.find_sub(k, "polygon")[1]) for k in _sexp.find_all_sub(struct, "via_keepout")}
        self.assertIn("In1.Cu", via_ko_layers)

        # Verify class and class_class clearance alignment (explicit pad vs wire_wire separation)
        network = _sexp.find_sub(dsn_ast, "network")
        classes = {str(c[1]): c for c in _sexp.find_all_sub(network, "class")}
        usb_rule = _sexp.find_sub(classes["USB_DIFF"], "rule")
        usb_clrs = _sexp.find_all_sub(usb_rule, "clearance")
        # USB_DIFF keeps 0.15 mm intra-class clearance across fallback, pad, and wire types
        self.assertEqual([str(c[1]) for c in usb_clrs], ["1500", "1500", "1500"])
        spi_rule = _sexp.find_sub(classes["SPI"], "rule")
        spi_clrs = _sexp.find_all_sub(spi_rule, "clearance")
        self.assertEqual([str(c[1]) for c in spi_clrs], ["1500", "1500", "4500"])
        spi_pad_types = [str(x) for x in _sexp.find_sub(spi_clrs[1], "type")[1:]]
        spi_wire_types = [str(x) for x in _sexp.find_sub(spi_clrs[2], "type")[1:]]
        self.assertEqual(spi_pad_types, ["smd_smd", "smd_wire", "smd_via", "smd_pin", "pin_pin", "pin_wire", "pin_via"])
        self.assertEqual(spi_wire_types, ["wire_wire", "wire_via", "via_via"])

        cc_map: dict[tuple[str, str], list] = {}
        for cc in _sexp.find_all_sub(network, "class_class"):
            pair = tuple(sorted(str(x) for x in _sexp.find_sub(cc, "classes")[1:]))
            cc_map[pair] = cc
        # LOGIC vs SPI -> 0.15 mm (1500) fallback/pad + 0.45 mm (4500) wire_wire/via
        # POWER vs USB_DIFF -> 0.15 mm (1500) fallback/pad + 0.60 mm (6000) wire_wire/via
        self.assertIn(("LOGIC", "SPI"), cc_map)
        clrs_ls = _sexp.find_all_sub(_sexp.find_sub(cc_map[("LOGIC", "SPI")], "rule"), "clearance")
        self.assertEqual([str(c[1]) for c in clrs_ls], ["1500", "1500", "4500"])
        self.assertEqual(
            [str(x) for x in _sexp.find_sub(clrs_ls[1], "type")[1:]],
            ["smd_smd", "smd_wire", "smd_via", "smd_pin", "pin_pin", "pin_wire", "pin_via"],
        )
        self.assertEqual([str(x) for x in _sexp.find_sub(clrs_ls[2], "type")[1:]], ["wire_wire", "wire_via", "via_via"])

        self.assertIn(("POWER", "USB_DIFF"), cc_map)
        clrs_pu = _sexp.find_all_sub(_sexp.find_sub(cc_map[("POWER", "USB_DIFF")], "rule"), "clearance")
        self.assertEqual([str(c[1]) for c in clrs_pu], ["1500", "1500", "6000"])
        self.assertEqual(
            [str(x) for x in _sexp.find_sub(clrs_pu[1], "type")[1:]],
            ["smd_smd", "smd_wire", "smd_via", "smd_pin", "pin_pin", "pin_wire", "pin_via"],
        )
        self.assertEqual([str(x) for x in _sexp.find_sub(clrs_pu[2], "type")[1:]], ["wire_wire", "wire_via", "via_via"])

        # 2. Split plane safety: 2 distinct nets on In2.Cu MUST stay (type signal) with 0 (plane ...) on In2.Cu
        pcb_split_text = pcb_4l_text.replace(
            '  (zone (net 2) (net_name "+3V3") (layer "In2.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 39) (xy 1 39)))\n'
            '  )\n',
            '  (zone (net 2) (net_name "+3V3") (layer "In2.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 29 1) (xy 29 39) (xy 1 39)))\n'
            '  )\n'
            '  (zone (net 1) (net_name "GND") (layer "In2.Cu")\n'
            '    (polygon (pts (xy 31 1) (xy 59 1) (xy 59 39) (xy 31 39)))\n'
            '  )\n',
        )
        split_dsn, split_meta = export_pcb_to_dsn(
            _sexp.parse_sexp(pcb_split_text),
            dru_path=RESOURCES_DIR / "high_speed_4layer.kicad_dru",
            contract=contract_4l,
        )
        self.assertEqual(split_meta["power_plane_layers"], ["In1.Cu"])
        self.assertEqual(split_meta["planes_exported"], 1)
        split_struct = _sexp.find_sub(parse_specctra_sexp(split_dsn), "structure")
        split_layers = {str(ly[1]): ly for ly in _sexp.find_all_sub(split_struct, "layer")}
        self.assertEqual(str(_sexp.find_sub(split_layers["In2.Cu"], "type")[1]), "signal")

        # 3. power_motor_emc.kicad_dru untyped class_class (0.80 mm = 8000 units)
        pcb_pwr_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "VM") (net 2 "SIG_A")\n'
            '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
            '  (footprint "J:1" (layer "F.Cu") (at 10 10 0) (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "VM"))\n'
            '    (pad "2" thru_hole circle (at 0 3) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "SIG_A"))\n'
            '  )\n'
            '  (footprint "J:2" (layer "F.Cu") (at 35 10 0) (property "Reference" "J2")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "VM"))\n'
            '    (pad "2" thru_hole circle (at 0 3) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 2 "SIG_A"))\n'
            '  )\n'
            ')\n'
        )
        pwr_dsn, _ = export_pcb_to_dsn(
            _sexp.parse_sexp(pcb_pwr_text),
            dru_path=RESOURCES_DIR / "power_motor_emc.kicad_dru",
            contract={"netclasses": {"POWER": ["VM"], "LOGIC": ["SIG_A"]}},
        )
        pwr_net = _sexp.find_sub(parse_specctra_sexp(pwr_dsn), "network")
        pwr_ccs = _sexp.find_all_sub(pwr_net, "class_class")
        self.assertEqual(len(pwr_ccs), 1)
        self.assertEqual(str(_sexp.find_sub(_sexp.find_sub(pwr_ccs[0], "rule"), "clearance")[1]), "8000")

    def test_ses_import_preserves_100pct_locked_and_deduplicates_untagged_echo(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "USB_D_P") (net 2 "GPIO1")\n'
            '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
            '  (segment (start 10 20) (end 30 20) (width 0.2) (layer "F.Cu") (net 1) (locked yes) (uuid "00000000-0000-4000-8000-000000000001"))\n'
            '  (via (at 30 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (locked yes) (uuid "00000000-0000-4000-8000-000000000002"))\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        # SES echoes the locked segment/via WITHOUT (type protect) plus adds a new GPIO1 wire
        ses_text = (
            '(session "board.ses"\n'
            '  (routes\n'
            '    (resolution um 10)\n'
            '    (library_out (padstack "Via[0-1]_600:300_um" (shape (circle "F.Cu" 6000)) (shape (circle "B.Cu" 6000))))\n'
            '    (network_out\n'
            '      (net "USB_D_P"\n'
            '        (wire (path "F.Cu" 2000 100000 -200000 300000 -200000))\n'
            '        (via "Via[0-1]_600:300_um" 300000 -200000)\n'
            '      )\n'
            '      (net "GPIO1"\n'
            '        (wire (path "B.Cu" 2000 150000 -250000 400000 -250000))\n'
            '      )\n'
            '    )\n'
            '  )\n'
            ')\n'
        )
        imp = import_ses_into_pcb(pcb_root, ses_text, keep_locked=True)
        self.assertEqual(imp["locked_total_before"], 2)
        self.assertEqual(imp["locked_preserved"], 2)
        self.assertEqual(imp["segments_added"], 1)  # Only GPIO1 added, locked USB_D_P not duplicated
        self.assertEqual(imp["vias_added"], 0)
        ctx = extract_routing_context(pcb_root)
        self.assertEqual(len([s for s in ctx["segments"] if s["net"] == "USB_D_P"]), 1)
        self.assertEqual(len([v for v in ctx["vias"] if v["net"] == "USB_D_P"]), 1)

    def test_ses_import_calibrates_freerouting_v26_10x_session_scale(self) -> None:
        base_pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GPIO1")\n'
            '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts"))\n'
            '  (footprint "Test:R_0603" (layer "F.Cu") (at 36 28) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "GPIO1"))\n'
            '  )\n'
            ')\n'
        )
        # 10x FreeRouting 2.6.0 sessionScale bug: (resolution um 10) header but 10x coords
        ses_10x = (
            '(session "board.ses"\n'
            '  (placement\n'
            '    (resolution um 10)\n'
            '    (component "Test:R_0603" (place "U1" 3600000 -2800000 front 0))\n'
            '  )\n'
            '  (routes\n'
            '    (resolution um 10)\n'
            '    (library_out (padstack "Via[0-1]_600:300_um" (shape (circle "F.Cu" 60000)) (shape (circle "B.Cu" 60000))))\n'
            '    (network_out\n'
            '      (net "GPIO1"\n'
            '        (wire (path "F.Cu" 20000 3600000 -2800000 4100000 -2800000))\n'
            '        (via "Via[0-1]_600:300_um" 4100000 -2800000)\n'
            '      )\n'
            '    )\n'
            '  )\n'
            ')\n'
        )
        pcb_10x = _sexp.parse_sexp(base_pcb)
        imp_10x = import_ses_into_pcb(pcb_10x, ses_10x, keep_locked=True)
        self.assertEqual(imp_10x["segments_added"], 1)
        self.assertEqual(imp_10x["vias_added"], 1)
        ctx_10x = extract_routing_context(pcb_10x)
        seg = ctx_10x["segments"][0]
        via = ctx_10x["vias"][0]
        self.assertAlmostEqual(seg["start"][0], 36.0, places=3)
        self.assertAlmostEqual(seg["start"][1], 28.0, places=3)
        self.assertAlmostEqual(seg["end"][0], 41.0, places=3)
        self.assertAlmostEqual(seg["width_mm"], 0.20, places=3)
        self.assertAlmostEqual(via["at"][0], 41.0, places=3)
        self.assertAlmostEqual(via["at"][1], 28.0, places=3)
        self.assertAlmostEqual(via["size_mm"], 0.60, places=3)

        # Standard 1x Specctra coordinates remain unscaled
        ses_1x = (
            '(session "board.ses"\n'
            '  (placement\n'
            '    (resolution um 10)\n'
            '    (component "Test:R_0603" (place "U1" 360000 -280000 front 0))\n'
            '  )\n'
            '  (routes\n'
            '    (resolution um 10)\n'
            '    (network_out\n'
            '      (net "GPIO1" (wire (path "F.Cu" 2000 360000 -280000 410000 -280000)))\n'
            '    )\n'
            '  )\n'
            ')\n'
        )
        pcb_1x = _sexp.parse_sexp(base_pcb)
        import_ses_into_pcb(pcb_1x, ses_1x, keep_locked=True)
        seg_1x = extract_routing_context(pcb_1x)["segments"][0]
        self.assertAlmostEqual(seg_1x["start"][0], 36.0, places=3)
        self.assertAlmostEqual(seg_1x["end"][0], 41.0, places=3)
        self.assertAlmostEqual(seg_1x["width_mm"], 0.20, places=3)

    def test_polish_respects_rectangular_pad_corner_and_hs_foreign_trace_clearance(self) -> None:
        # 1) QFN 0.28x0.80mm rectangular pad corner: 90-deg bend at (35.75, 29.7983)
        # has 0.1517mm pad-edge clearance, which a naive chamfer would cut to 0.1252mm.
        pcb_qfn_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GPIO2") (net 2 "GPIO3")\n'
            '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts"))\n'
            '  (footprint "TestQFN:QFN24_EP" (layer "F.Cu") (at 36 28) (property "Reference" "U1")\n'
            '    (pad "9" smd rect (at -0.25 2.45) (size 0.28 0.80) (layers "F.Cu") (net 1 "GPIO2"))\n'
            '    (pad "10" smd rect (at 0.25 2.45) (size 0.28 0.80) (layers "F.Cu") (net 2 "GPIO3"))\n'
            '  )\n'
            '  (segment (start 35.75 30.45) (end 35.75 29.7983) (width 0.2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000000101"))\n'
            '  (segment (start 35.75 29.7983) (end 37.5194 29.7983) (width 0.2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000000102"))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            pcb_qfn = _sexp.parse_sexp(pcb_qfn_text)
            qfn_path = Path(tmp) / "qfn.kicad_pcb"
            qfn_path.write_text(pcb_qfn_text, encoding="utf-8")
            rules_qfn = RoutingRules.from_sources(
                qfn_path,
                dru_path=RESOURCES_DIR / "high_speed_4layer.kicad_dru",
                contract={"netclasses": {"LOGIC": ["GPIO2", "GPIO3"]}},
            )
            polish_pcb_ast(pcb_qfn, chamfer_mm=0.5, respect_locked=True, split_junctions=True, rules=rules_qfn)
            ctx_qfn = extract_routing_context(pcb_qfn)
            pad10 = [p for p in ctx_qfn["pads"] if p["num"] == "10"][0]
            for seg in ctx_qfn["segments"]:
                edge_clr = _segment_to_pad_edge_dist(seg["start"], seg["end"], pad10) - 0.5 * seg["width_mm"]
                self.assertGreaterEqual(
                    edge_clr,
                    0.15 - 1e-4,
                    msg=f"Chamfered segment {seg['start']}->{seg['end']} violated 0.15mm pad-corner clearance ({edge_clr:.4f}mm)",
                )

        # 2) Class-to-Class high-speed foreign trace clearance: LOGIC (0.46mm from SPI) must stay >= 0.45mm.
        pcb_hs_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GPIO1") (net 2 "SPI_SCK")\n'
            '  (gr_rect (start 0 0) (end 60 50) (layer "Edge.Cuts"))\n'
            '  (segment (start 20 22) (end 20 20) (width 0.2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000000201"))\n'
            '  (segment (start 20 20) (end 22 20) (width 0.2) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-000000000202"))\n'
            '  (segment (start 20.66 20.66) (end 24.0 20.66) (width 0.2) (layer "F.Cu") (net 2) (locked yes) (uuid "00000000-0000-4000-8000-000000000203"))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            pcb_hs = _sexp.parse_sexp(pcb_hs_text)
            hs_path = Path(tmp) / "hs.kicad_pcb"
            hs_path.write_text(pcb_hs_text, encoding="utf-8")
            rules_hs = RoutingRules.from_sources(
                hs_path,
                dru_path=RESOURCES_DIR / "high_speed_4layer.kicad_dru",
                contract={"netclasses": {"LOGIC": ["GPIO1"], "SPI": ["SPI_SCK"]}},
            )
            polish_pcb_ast(pcb_hs, chamfer_mm=0.5, respect_locked=True, split_junctions=True, rules=rules_hs)
            ctx_hs = extract_routing_context(pcb_hs)
            spi_seg = [s for s in ctx_hs["segments"] if s["net"] == "SPI_SCK"][0]
            for seg in ctx_hs["segments"]:
                if seg["net"] != "GPIO1":
                    continue
                edge_clr = segment_to_segment_dist(seg["start"], seg["end"], spi_seg["start"], spi_seg["end"]) - 0.5 * (
                    seg["width_mm"] + spi_seg["width_mm"]
                )
                self.assertGreaterEqual(
                    edge_clr,
                    0.45 - 1e-4,
                    msg=f"Chamfered LOGIC segment {seg['start']}->{seg['end']} violated 0.45mm SPI clearance ({edge_clr:.4f}mm)",
                )

    def test_hybrid_pipeline_mock_freerouting_residual_astar_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fp_dir = tdir / "TestQFN.pretty"
            fp_dir.mkdir()
            (fp_dir / "QFN24_EP.kicad_mod").write_text(_qfn24_mod_text(), encoding="utf-8")

            spec = _make_hybrid_4layer_spec(fp_dir, strategy="hybrid")
            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            fake_env = {
                "ready": True,
                "java_path": sys.executable,
                "java_major": 25,
                "java_version_raw": 'openjdk version "25.0.5"',
                "freerouting_jar": str(tdir / "freerouting-2.6.0.jar"),
                "detected_jar_version": "2.6.0",
                "recommended_version": "1.9.0",
                "min_java_major": 25,
                "releases_url": route_freerouting.UPSTREAM_RELEASES_URL,
                "missing_reasons": [],
            }
            locked_before_holder: dict[str, tuple[set[tuple], set[tuple]]] = {}

            def fake_run_cli(java_exe, jar_path, dsn_path, ses_path, **kwargs):
                # Capture locked Stage 1-2 copper directly from the PCB on disk before FreeRouting imports SES
                pcb_disk = _sexp.parse_sexp(Path(dsn_path).with_suffix(".kicad_pcb").read_text(encoding="utf-8-sig"))
                locked_before_holder["snap"] = _locked_snapshot(pcb_disk)
                # Route ONLY GPIO1..GPIO4 + SPI_SCK + SPI_MOSI in SES using collision-free A* into SES format;
                # leave LED_STAT & BTN_RST unconnected for Stage 4 A* residual fallback!
                pcb_copy = _sexp.parse_sexp(Path(dsn_path).with_suffix(".kicad_pcb").read_text(encoding="utf-8-sig"))
                rules_copy = RoutingRules.from_sources(Path(dsn_path).with_suffix(".kicad_pcb"), contract=spec)
                pre_ctx = extract_routing_context(pcb_copy)
                pre_seg_cnt = len(pre_ctx["segments"])
                pre_via_cnt = len(pre_ctx["vias"])
                ses_nets = {"GPIO1", "GPIO2", "GPIO3", "GPIO4", "SPI_SCK", "SPI_MOSI"}
                route_pcb_astar(pcb_copy, rules_copy, contract=spec, target_nets=ses_nets)
                post_ctx = extract_routing_context(pcb_copy)
                net_wires: dict[str, list[str]] = {}
                for seg in post_ctx["segments"][pre_seg_cnt:]:
                    n = seg["net"]
                    if n in ses_nets:
                        w_u = int(round(seg["width_mm"] * 10000))
                        x1 = int(round(seg["start"][0] * 10000))
                        y1 = int(round(-seg["start"][1] * 10000))
                        x2 = int(round(seg["end"][0] * 10000))
                        y2 = int(round(-seg["end"][1] * 10000))
                        net_wires.setdefault(n, []).append(f'(wire (path "{seg["layer"]}" {w_u} {x1} {y1} {x2} {y2}))')
                for via in post_ctx["vias"][pre_via_cnt:]:
                    n = via["net"]
                    if n in ses_nets:
                        vx = int(round(via["at"][0] * 10000))
                        vy = int(round(-via["at"][1] * 10000))
                        net_wires.setdefault(n, []).append(f'(via "Via[0-3]_600:300_um" {vx} {vy})')
                net_outs = [f'      (net "{n}" {" ".join(items)})' for n, items in sorted(net_wires.items())]
                ses_path.write_text(
                    '(session "qfn_4l_hybrid.ses"\n'
                    '  (routes (resolution um 10)\n'
                    '    (library_out (padstack "Via[0-3]_600:300_um" (shape (circle "F.Cu" 6000)) (shape (circle "B.Cu" 6000))))\n'
                    '    (network_out\n' + "\n".join(net_outs) + '\n    )\n'
                    '  )\n'
                    ')\n',
                    encoding="utf-8",
                )
                return {
                    "ok": True,
                    "returncode": 0,
                    "timed_out": False,
                    "cmd": [],
                    "error": None,
                    "passes_observed": 3,
                    "startup_violations": [],
                    "stdout_tail": [],
                    "stderr_tail": [],
                }

            real_run_subprocess = run_pipeline._run_subprocess

            def fake_run_subprocess(cmd, **kwargs):
                if len(cmd) >= 2 and Path(str(cmd[1])).name == "route_freerouting.py":
                    rc_fr = route_freerouting.main([str(x) for x in cmd[2:]])
                    return subprocess.CompletedProcess(cmd, rc_fr, "", "")
                return real_run_subprocess(cmd, **kwargs)

            build_dir = tdir / "build_mock_hybrid"
            with mock.patch.object(route_freerouting, "check_freerouting_env", return_value=fake_env), mock.patch.object(
                route_freerouting, "run_freerouting_cli", side_effect=fake_run_cli
            ), mock.patch.object(run_pipeline, "_run_subprocess", side_effect=fake_run_subprocess):
                rc, rep = run_pipeline.run_pipeline(
                    spec_path,
                    build_dir,
                    routing_strategy="hybrid",
                    skip_kicad_cli=True,
                    require_routed=False,
                    footprints_dirs=[fp_dir],
                    symbols_dirs=[],
                    no_kicad_lib=False,
                )

            self.assertEqual(rc, 0, msg=json.dumps(rep["iron_laws"], indent=2) + "\n" + json.dumps(rep["repair_suggestions"], indent=2))
            r_stage = rep["stages"]["routing"]
            self.assertEqual(r_stage["strategy"], "hybrid")
            self.assertTrue(r_stage["astar"]["critical_only"])
            self.assertEqual(r_stage["astar"]["lock_mode"], "all")
            self.assertEqual(r_stage["freerouting"]["status"], "passed")
            self.assertEqual(r_stage["freerouting"]["max_passes"], 25)
            self.assertEqual(r_stage["freerouting"]["locked_before"], r_stage["freerouting"]["locked_after"])
            self.assertGreater(r_stage["freerouting"]["locked_before"]["total"], 0)

            fb = r_stage["astar_fallback"]
            self.assertEqual(fb["status"], "passed")
            self.assertEqual(sorted(fb["residual_nets_before"]), ["BTN_RST", "LED_STAT"])
            self.assertEqual(fb["astar"]["failed_connections"], [])

            # Verify 100% of Stage 1-2 locked segments & vias remained untouched on final PCB
            final_pcb = _sexp.parse_sexp((build_dir / "qfn_4l_hybrid.kicad_pcb").read_text(encoding="utf-8-sig"))
            final_locked_segs, final_locked_vias = _locked_snapshot(final_pcb)
            pre_segs, pre_vias = locked_before_holder["snap"]
            self.assertTrue(pre_segs.issubset(final_locked_segs))
            self.assertTrue(pre_vias.issubset(final_locked_vias))

            # Verify residual nets (non-plane) are now connected and zero shorts
            conn_final = check_pcb_connectivity(final_pcb)
            inc_non_plane = [item["net"] for item in conn_final["incomplete_nets"] if item["net"] not in ("GND", "+3V3")]
            self.assertEqual(inc_non_plane, [])
            self.assertEqual(conn_final["same_layer_shorts"], [])

    def test_hybrid_pipeline_missing_jar_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fp_dir = tdir / "TestQFN.pretty"
            fp_dir.mkdir()
            (fp_dir / "QFN24_EP.kicad_mod").write_text(_qfn24_mod_text(), encoding="utf-8")

            spec = _make_hybrid_4layer_spec(fp_dir, strategy="hybrid")
            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            build_dir = tdir / "build_no_jar"

            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                build_dir,
                routing_strategy="hybrid",
                jar_path=str(tdir / "missing_freerouting.jar"),
                skip_kicad_cli=True,
                require_routed=False,
                footprints_dirs=[fp_dir],
                symbols_dirs=[],
                no_kicad_lib=False,
            )
            self.assertEqual(rc, 0, msg=json.dumps(rep["iron_laws"], indent=2))
            r_stage = rep["stages"]["routing"]
            self.assertEqual(r_stage["freerouting"]["status"], "skipped_missing_tool")
            self.assertTrue(Path(r_stage["freerouting"]["dsn_path"]).is_file())
            self.assertEqual(r_stage["astar_fallback"]["status"], "passed")
            self.assertEqual(r_stage["astar_fallback"]["astar"]["failed_connections"], [])
            final_pcb = _sexp.parse_sexp((build_dir / "qfn_4l_hybrid.kicad_pcb").read_text(encoding="utf-8-sig"))
            conn_final = check_pcb_connectivity(final_pcb)
            inc_non_plane = [item["net"] for item in conn_final["incomplete_nets"] if item["net"] not in ("GND", "+3V3")]
            self.assertEqual(inc_non_plane, [])

    def test_live_freerouting_v26_hybrid_4layer_qfn_all_4_iron_laws(self) -> None:
        jar_env = os.environ.get("FREEROUTING_JAR") or ""
        jar_cand = Path(jar_env) if jar_env else None
        if jar_cand is None or not jar_cand.is_file():
            self.skipTest("FREEROUTING_JAR not set or missing")
        fr_env = route_freerouting.check_freerouting_env(explicit_jar=str(jar_cand))
        if not fr_env["ready"]:
            self.skipTest(f"FreeRouting env not ready: {fr_env['missing_reasons']}")
        if not kicad_gate.find_kicad_cli():
            self.skipTest("kicad-cli not installed")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fp_dir = tdir / "TestQFN.pretty"
            fp_dir.mkdir()
            (fp_dir / "QFN24_EP.kicad_mod").write_text(_qfn24_mod_text(), encoding="utf-8")

            spec = _make_hybrid_4layer_spec(fp_dir, strategy="hybrid")
            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            build_dir = tdir / "build_live_hybrid"

            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                build_dir,
                routing_strategy="hybrid",
                jar_path=str(jar_cand),
                footprints_dirs=[fp_dir],
                symbols_dirs=[],
                no_kicad_lib=False,
            )
            self.assertEqual(rc, 0, msg=json.dumps(rep["iron_laws"], indent=2) + "\n" + json.dumps(rep["repair_suggestions"], indent=2))
            r_stage = rep["stages"]["routing"]
            self.assertEqual(r_stage["freerouting"]["status"], "passed", msg=json.dumps(r_stage["freerouting"], indent=2))
            self.assertEqual(r_stage["freerouting"]["max_passes"], 25)
            self.assertEqual(r_stage["freerouting"]["locked_before"], r_stage["freerouting"]["locked_after"])
            fr_detail = r_stage["freerouting"]["detail"]
            self.assertEqual(fr_detail["dsn_meta"]["planes_exported"], 2)
            self.assertGreaterEqual(fr_detail["dsn_meta"]["class_class_rules_exported"], 4)
            self.assertEqual(fr_detail["import_summary"]["locked_preserved"], fr_detail["import_summary"]["locked_total_before"])
            self.assertEqual(fr_detail["freerouting"].get("fixable_startup_violations", 0), 0)
            passes_obs = fr_detail["freerouting"].get("passes_observed")
            self.assertIsInstance(passes_obs, int)
            self.assertLessEqual(passes_obs, 25)

            if rep["stages"]["zone_refill"].get("status") == "refilled_pcbnew":
                self.assertEqual(rep["stages"]["zone_refill"]["unfilled_after"], 0)

            self.assertTrue(rep["iron_laws"]["all_passed"], msg=json.dumps(rep["iron_laws"], indent=2))
            self.assertEqual(rep["iron_laws"]["erc_zero_errors"]["error_count"], 0)
            self.assertEqual(rep["iron_laws"]["routed_100_percent"]["drc_unconnected_count"], 0)
            self.assertEqual(rep["iron_laws"]["drc_zero_errors"]["error_count"], 0)
            self.assertEqual(rep["iron_laws"]["si_emc_zero_unwaived"]["unwaived_errors"], 0)

    def test_odd_even_high_clearance_fine_pitch_prefanout_and_pth_drill_guard(self) -> None:
        from scripts._routing.astar import BoardRouter

        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SPI_CS") (net 3 "SPI_SCK") (net 4 "SPI_MISO") (net 5 "SPI_MOSI")\n'
            '  (gr_rect (start 0 0) (end 50 40) (layer "Edge.Cuts"))\n'
            '  (footprint "U:LQFP_NO_EP" (layer "F.Cu") (at 20 20 0) (property "Reference" "U1")\n'
            '    (fp_rect (start -6.5 -6.5) (end 6.5 6.5) (layer "F.CrtYd"))\n'
            '    (pad "1" smd roundrect (at -4.16 0.00) (size 1.48 0.30) (layers "F.Cu") (net 2 "SPI_CS"))\n'
            '    (pad "2" smd roundrect (at -4.16 0.50) (size 1.48 0.30) (layers "F.Cu") (net 3 "SPI_SCK"))\n'
            '    (pad "3" smd roundrect (at -4.16 1.00) (size 1.48 0.30) (layers "F.Cu") (net 4 "SPI_MISO"))\n'
            '    (pad "4" smd roundrect (at -4.16 1.50) (size 1.48 0.30) (layers "F.Cu") (net 5 "SPI_MOSI"))\n'
            '    (pad "5" smd roundrect (at 4.16 -1.50) (size 1.48 0.30) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "6" smd roundrect (at 0.00 -4.16) (size 0.30 1.48) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "7" smd roundrect (at 0.00 4.16) (size 0.30 1.48) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "J:CONN" (layer "F.Cu") (at 8 20 0) (property "Reference" "J1")\n'
            '    (pad "SH" thru_hole oval (at 0 0) (size 1.6 2.2) (drill oval 1.0 1.6) (layers "*.Cu") (net 1 "GND"))\n'
            '    (pad "1" smd rect (at 4 -1) (size 1.2 0.8) (layers "F.Cu") (net 2 "SPI_CS"))\n'
            '    (pad "2" smd rect (at 4 0) (size 1.2 0.8) (layers "F.Cu") (net 3 "SPI_SCK"))\n'
            '    (pad "3" smd rect (at 4 1) (size 1.2 0.8) (layers "F.Cu") (net 4 "SPI_MISO"))\n'
            '    (pad "4" smd rect (at 4 2) (size 1.2 0.8) (layers "F.Cu") (net 5 "SPI_MOSI"))\n'
            '  )\n'
            ')\n'
        )
        contract = {
            "netclasses": {"SPI": ["SPI_CS", "SPI_SCK", "SPI_MISO", "SPI_MOSI"]},
            "design_rules": {"netclasses": {"SPI": {"clearance_mm": 0.45, "track_width_mm": 0.2}}},
        }
        pcb_root = _sexp.parse_sexp(pcb_text)
        with tempfile.TemporaryDirectory() as tmp:
            dru_copy = Path(tmp) / "test.kicad_dru"
            dru_copy.write_text((RESOURCES_DIR / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8"), encoding="utf-8")
            rules = RoutingRules.from_sources(dru_path=dru_copy, contract=contract)
            router_chk = BoardRouter(pcb_root, rules, contract=contract, grid_mm=0.2)
            # Same-net GND via inside J1.SH thru-hole drill wall MUST be rejected
            self.assertFalse(router_chk.point_ok("GND", "F.Cu", 8.0, 20.0, 0.25, is_via=True))
            self.assertFalse(router_chk.point_ok("GND", "F.Cu", 8.5, 20.0, 0.25, is_via=True))

            rep = route_pcb_astar(pcb_root, rules, contract=contract, grid_mm=0.2, lock_mode="all", critical_only=True)
            self.assertEqual(rep["high_clearance_prefanout_pins"], 2)
            ctx = extract_routing_context(pcb_root)
            spi_segs = [s for s in ctx["segments"] if s["net"].startswith("SPI_")]
            spi_vias = [v for v in ctx["vias"] if v["net"].startswith("SPI_")]
            # Only parity-1 SPI pins get cross-layer vias (soft-unlocked for FreeRouting); parity-0 pins stay bare (0 outward stubs)
            self.assertTrue(spi_segs and all(not s["locked"] for s in spi_segs))
            self.assertTrue(spi_vias and all(not v["locked"] for v in spi_vias))
            via_nets = {v["net"] for v in spi_vias}
            self.assertEqual(len(via_nets), 2)
            self.assertEqual({s["net"] for s in spi_segs}, via_nets)
            for vn in via_nets:
                for s in [seg for seg in spi_segs if seg["net"] == vn]:
                    # Inward stub starts inside inner half of pad (>= 16.2 mm), separated from outward pad centers (15.84 mm)
                    self.assertGreaterEqual(min(s["start"][0], s["end"][0]), 16.20)

    def test_critical_only_pathfinder_reroute_executes_when_critical_net_blocked(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "CLK_A") (net 2 "CLK_B")\n'
            '  (gr_rect (start 0 0) (end 24 14) (layer "Edge.Cuts"))\n'
            '  (footprint "R:R0603" (layer "F.Cu") (at 4 4 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "CLK_A"))\n'
            '    (pad "2" smd rect (at 0 4) (size 1.0 1.0) (layers "F.Cu") (net 2 "CLK_B"))\n'
            '  )\n'
            '  (footprint "R:R0603" (layer "F.Cu") (at 18 4 0) (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 4) (size 1.0 1.0) (layers "F.Cu") (net 1 "CLK_A"))\n'
            '    (pad "2" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 2 "CLK_B"))\n'
            '  )\n'
            ')\n'
        )
        contract = {"netclasses": {"HS_CLK": ["CLK_A", "CLK_B"]}}
        pcb_root = _sexp.parse_sexp(pcb_text)
        rules = RoutingRules(contract=contract)
        with mock.patch("scripts._routing.astar._run_pathfinder_reroute", wraps=__import__("scripts._routing.astar", fromlist=["_run_pathfinder_reroute"])._run_pathfinder_reroute) as pf_spy:
            orig_mst = __import__("scripts._routing.astar", fromlist=["BoardRouter"]).BoardRouter.route_net_mst
            calls = {"n": 0}

            def _fail_first_clkb(self_r, net, *args, **kwargs):
                calls["n"] += 1
                if net == "CLK_B" and calls["n"] <= 2:
                    self_r.failed_connections.append({
                        "net": "CLK_B", "from": "R1.2", "to": "R2.2",
                        "from_xy": [4.0, 8.0], "to_xy": [18.0, 4.0],
                    })
                    return False
                return orig_mst(self_r, net, *args, **kwargs)

            with mock.patch("scripts._routing.astar.BoardRouter.route_net_mst", side_effect=_fail_first_clkb, autospec=True):
                rep = route_pcb_astar(pcb_root, rules, contract=contract, grid_mm=0.25, lock_mode="all", critical_only=True)
            self.assertEqual(pf_spy.call_count, 1)
            self.assertGreaterEqual(rep["ripup_reroute_rounds"], 1)
            self.assertGreaterEqual(rep["ripup_reroute_recovered"], 1)
            self.assertEqual(rep["failed_connections"], [])
            ctx = extract_routing_context(pcb_root)
            self.assertTrue(all(s["locked"] for s in ctx["segments"]))
            self.assertTrue(all(v["locked"] for v in ctx["vias"]))

    def test_critical_only_releases_incomplete_diff_pair_both_sides_unlocked(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "ETH_RX_P") (net 2 "ETH_RX_N")\n'
            '  (gr_rect (start 0 0) (end 30 20) (layer "Edge.Cuts"))\n'
            '  (footprint "U:U1" (layer "F.Cu") (at 6 10 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -0.5) (size 0.8 0.4) (layers "F.Cu") (net 1 "ETH_RX_P"))\n'
            '    (pad "2" smd rect (at 0 0.5) (size 0.8 0.4) (layers "F.Cu") (net 2 "ETH_RX_N"))\n'
            '  )\n'
            '  (footprint "J:J1" (layer "F.Cu") (at 24 10 0) (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -0.5) (size 0.8 0.4) (layers "F.Cu") (net 1 "ETH_RX_P"))\n'
            '    (pad "2" smd rect (at 0 0.5) (size 0.8 0.4) (layers "F.Cu") (net 2 "ETH_RX_N"))\n'
            '  )\n'
            ')\n'
        )
        contract = {"netclasses": {"ETH_DIFF": ["ETH_RX_P", "ETH_RX_N"]}}
        pcb_root = _sexp.parse_sexp(pcb_text)
        rules = RoutingRules(contract=contract)
        astar_mod = __import__("scripts._routing.astar", fromlist=["BoardRouter"])
        orig_coupled = astar_mod.BoardRouter.route_diff_pair_coupled

        def _half_fail(self_r, p_net, n_net, *args, **kwargs):
            # Let N side route cleanly while simulating persistent P-side partial failure
            self_r.route_net_mst(n_net, *args, role="diff", **{k: v for k, v in kwargs.items() if k != "companion_field"})
            self_r.failed_connections.append(
                {"net": p_net, "from": "U1.1", "to": "J1.1", "from_xy": [6.0, 9.5], "to_xy": [24.0, 9.5]}
            )
            return False, True

        with mock.patch("scripts._routing.astar.BoardRouter.route_diff_pair_coupled", side_effect=_half_fail, autospec=True):
            rep = route_pcb_astar(pcb_root, rules, contract=contract, grid_mm=0.25, lock_mode="all", critical_only=True)
        self.assertEqual(rep["released_diff_pairs"], ["ETH_RX"])
        self.assertEqual(rep["critical_nets_routed"], [])
        self.assertEqual(sorted(rep["deferred_nets"]), ["ETH_RX_N", "ETH_RX_P"])
        self.assertEqual(rep["diff_pairs"], [])
        self.assertEqual(rep["failed_connections"], [])
        ctx = extract_routing_context(pcb_root)
        # Neither P nor N should remain half-locked in the PCB when released to FreeRouting
        self.assertEqual([s for s in ctx["segments"] if s["net"] in ("ETH_RX_P", "ETH_RX_N")], [])
        self.assertEqual([v for v in ctx["vias"] if v["net"] in ("ETH_RX_P", "ETH_RX_N")], [])

    def test_extract_pcb_pours_string_net_name_and_ses_keep_locked_no_promotion(self) -> None:
        from scripts._routing.common import extract_pcb_pours

        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SPI_MOSI")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (segment (start 5 5) (end 10 5) (width 0.2) (layer "F.Cu") (net 1) (locked yes) (uuid "00000000-0000-4000-8000-000000000011"))\n'
            '  (zone (net "GND") (layer "In1.Cu") (polygon (pts (xy 1 1) (xy 39 1) (xy 39 29) (xy 1 29))))\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        pours = extract_pcb_pours(pcb_root, {0: "", 1: "GND", 2: "SPI_MOSI"})
        self.assertEqual(len(pours), 1)
        self.assertEqual(pours[0][1]["net"], "GND")

        ses_text = (
            '(session "board.ses"\n'
            '  (routes (resolution um 10)\n'
            '    (library_out (padstack "Via[0-3]_600:300_um" (shape (circle "F.Cu" 6000)) (shape (circle "B.Cu" 6000))))\n'
            '    (network_out\n'
            '      (net "SPI_MOSI"\n'
            '        (wire (path "F.Cu" 1564 100000 -100000 120000 -100000) (type protect))\n'
            '        (via "Via[0-3]_600:300_um" 120000 -100000 (type fix))\n'
            '      )\n'
            '    )\n'
            '  )\n'
            ')\n'
        )
        imp = import_ses_into_pcb(pcb_root, ses_text, keep_locked=True)
        self.assertEqual(imp["segments_added"], 1)
        self.assertEqual(imp["vias_added"], 1)
        ctx = extract_routing_context(pcb_root)
        spi_segs = [s for s in ctx["segments"] if s["net"] == "SPI_MOSI"]
        spi_vias = [v for v in ctx["vias"] if v["net"] == "SPI_MOSI"]
        self.assertFalse(any(s["locked"] for s in spi_segs))
        self.assertFalse(any(v["locked"] for v in spi_vias))

    def test_critical_only_diff_pair_single_priority_retry_before_release(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "CLK_X") (net 2 "ETH_RX_P") (net 3 "ETH_RX_N")\n'
            '  (gr_rect (start 0 0) (end 36 24) (layer "Edge.Cuts"))\n'
            '  (footprint "U:U1" (layer "F.Cu") (at 6 12 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -4) (size 0.8 0.4) (layers "F.Cu") (net 1 "CLK_X"))\n'
            '    (pad "2" smd rect (at 0 -0.5) (size 0.8 0.4) (layers "F.Cu") (net 2 "ETH_RX_P"))\n'
            '    (pad "3" smd rect (at 0 0.5) (size 0.8 0.4) (layers "F.Cu") (net 3 "ETH_RX_N"))\n'
            '  )\n'
            '  (footprint "J:J1" (layer "F.Cu") (at 30 12 0) (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -4) (size 0.8 0.4) (layers "F.Cu") (net 1 "CLK_X"))\n'
            '    (pad "2" smd rect (at 0 -0.5) (size 0.8 0.4) (layers "F.Cu") (net 2 "ETH_RX_P"))\n'
            '    (pad "3" smd rect (at 0 0.5) (size 0.8 0.4) (layers "F.Cu") (net 3 "ETH_RX_N"))\n'
            '  )\n'
            ')\n'
        )
        contract = {"netclasses": {"HS_CLK": ["CLK_X"], "ETH_DIFF": ["ETH_RX_P", "ETH_RX_N"]}}
        pcb_root = _sexp.parse_sexp(pcb_text)
        rules = RoutingRules(contract=contract)
        astar_mod = __import__("scripts._routing.astar", fromlist=["BoardRouter"])
        orig_coupled = astar_mod.BoardRouter.route_diff_pair_coupled
        seen_preexisting_clk: list[bool] = []

        def _fail_when_clk_already_routed(self_r, p_net, n_net, *args, **kwargs):
            clk_routed = any(s["net"] == "CLK_X" for s in self_r.new_segments)
            seen_preexisting_clk.append(clk_routed)
            if clk_routed:
                self_r.failed_connections.append(
                    {"net": p_net, "from": "U1.2", "to": "J1.2", "from_xy": [6.0, 11.5], "to_xy": [30.0, 11.5]}
                )
                return False, False
            return orig_coupled(self_r, p_net, n_net, *args, **kwargs)

        with mock.patch("scripts._routing.astar.BoardRouter.route_diff_pair_coupled", side_effect=_fail_when_clk_already_routed, autospec=True):
            rep = route_pcb_astar(pcb_root, rules, contract=contract, grid_mm=0.25, lock_mode="all", critical_only=True)
        self.assertTrue(any(seen_preexisting_clk) and seen_preexisting_clk[-1] is False)
        self.assertEqual(rep["diff_priority_retry_pairs"], ["ETH_RX"])
        self.assertEqual(rep["released_diff_pairs"], [])
        self.assertEqual(rep["failed_connections"], [])
        self.assertEqual(rep["critical_nets_routed"], ["CLK_X", "ETH_RX_N", "ETH_RX_P"])

    def test_fine_pitch_power_neckdown_prebridge_and_breakout_via(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "VBUS") (net 3 "SIG_A")\n'
            '  (gr_rect (start 0 0) (end 45 30) (layer "Edge.Cuts"))\n'
            '  (footprint "U:TSOT6" (layer "F.Cu") (at 12 15 0) (property "Reference" "U1")\n'
            '    (fp_rect (start -2.0 -1.7) (end 2.0 1.7) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -1.14 -0.95) (size 1.32 0.6) (layers "F.Cu") (net 3 "SIG_A"))\n'
            '    (pad "2" smd rect (at -1.14 0.00) (size 1.32 0.6) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "3" smd rect (at -1.14 0.95) (size 1.32 0.6) (layers "F.Cu"))\n'
            '    (pad "4" smd rect (at 1.14 0.95) (size 1.32 0.6) (layers "F.Cu"))\n'
            '    (pad "5" smd rect (at 1.14 0.00) (size 1.32 0.6) (layers "F.Cu") (net 2 "VBUS"))\n'
            '    (pad "6" smd rect (at 1.14 -0.95) (size 1.32 0.6) (layers "F.Cu"))\n'
            '  )\n'
            '  (footprint "U:TSOT6" (layer "F.Cu") (at 30 15 0) (property "Reference" "U2")\n'
            '    (fp_rect (start -2.0 -1.7) (end 2.0 1.7) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -1.14 -0.95) (size 1.32 0.6) (layers "F.Cu") (net 3 "SIG_A"))\n'
            '    (pad "2" smd rect (at -1.14 0.00) (size 1.32 0.6) (layers "F.Cu") (net 2 "VBUS"))\n'
            '    (pad "3" smd rect (at -1.14 0.95) (size 1.32 0.6) (layers "F.Cu") (net 2 "VBUS"))\n'
            '    (pad "4" smd rect (at 1.14 0.95) (size 1.32 0.6) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "5" smd rect (at 1.14 0.00) (size 1.32 0.6) (layers "F.Cu"))\n'
            '    (pad "6" smd rect (at 1.14 -0.95) (size 1.32 0.6) (layers "F.Cu"))\n'
            '  )\n'
            ')\n'
        )
        dru_text = (
            '(version 1)\n'
            '(rule "Std" (constraint clearance (min 0.15mm)))\n'
            '(rule "PowerWidth" (condition "A.NetClass == \'POWER\'") (constraint track_width (min 0.513mm)))\n'
            '(rule "FinePitchClr" (condition "A.Type == \'Pad\' || B.Type == \'Pad\' || ((A.Layer == \'F.Cu\' || A.Layer == \'B.Cu\') && A.intersectsCourtyard(\'*\') && B.intersectsCourtyard(\'*\'))") (constraint clearance (min 0.15mm)))\n'
            '(rule "FinePitchPwrNeck" (condition "A.NetClass == \'POWER\' && (A.Layer == \'F.Cu\' || A.Layer == \'B.Cu\') && A.intersectsCourtyard(\'*\')") (constraint track_width (min 0.25mm)))\n'
        )
        contract = {
            "netclasses": {"POWER": ["VBUS"]},
            "design_rules": {"netclasses": {"POWER": {"track_width_mm": 0.5131, "clearance_mm": 0.254}}},
        }
        pcb_root = _sexp.parse_sexp(pcb_text)
        with tempfile.TemporaryDirectory() as tmp:
            dru_path = Path(tmp) / "p.kicad_dru"
            dru_path.write_text(dru_text, encoding="utf-8")
            rules = RoutingRules.from_sources(dru_path=dru_path, contract=contract)
            rep = route_pcb_astar(pcb_root, rules, contract=contract, grid_mm=0.25, lock_mode="all", critical_only=False)
        self.assertEqual(rep["failed_connections"], [])
        self.assertGreaterEqual(rep["fanout_vias_placed"], 2)
        self.assertGreaterEqual(rep["adjacent_shared_bridges"], 1)
        ctx = extract_routing_context(pcb_root)
        vbus_segs = [s for s in ctx["segments"] if s["net"] == "VBUS"]
        self.assertTrue(any(abs(s["width_mm"] - 0.25) < 0.02 for s in vbus_segs))
        conn = check_pcb_connectivity(pcb_root)
        self.assertFalse(any(it["net"] == "VBUS" for it in conn["incomplete_nets"]))

    def test_astar_fallback_residual_fine_pitch_belly_via_and_unlocked_victim_ripup(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "ETH_LED_ACT") (net 3 "SPI_MISO") (net 4 "SPI_MOSI")\n'
            '  (gr_rect (start 0 0) (end 48 36) (layer "Edge.Cuts"))\n'
            '  (footprint "U:LQFP_NO_EP" (layer "F.Cu") (at 24 18 0) (property "Reference" "U1")\n'
            '    (fp_rect (start -6.5 -6.5) (end 6.5 6.5) (layer "F.CrtYd"))\n'
            '    (pad "1" smd roundrect (at -4.16 -1.50) (size 1.48 0.30) (layers "F.Cu") (net 2 "ETH_LED_ACT"))\n'
            '    (pad "2" smd roundrect (at -4.16 0.00) (size 1.48 0.30) (layers "F.Cu") (net 3 "SPI_MISO"))\n'
            '    (pad "3" smd roundrect (at -4.16 0.50) (size 1.48 0.30) (layers "F.Cu") (net 4 "SPI_MOSI"))\n'
            '    (pad "4" smd roundrect (at 4.16 -1.50) (size 1.48 0.30) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "5" smd roundrect (at 0.00 -4.16) (size 0.30 1.48) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "6" smd roundrect (at 0.00 4.16) (size 0.30 1.48) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "J:J1" (layer "F.Cu") (at 8 18 0) (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -4) (size 1.2 0.8) (layers "F.Cu") (net 2 "ETH_LED_ACT"))\n'
            '    (pad "2" smd rect (at 0 0) (size 1.2 0.8) (layers "F.Cu") (net 3 "SPI_MISO"))\n'
            '    (pad "3" smd rect (at 0 4) (size 1.2 0.8) (layers "F.Cu") (net 4 "SPI_MOSI"))\n'
            '  )\n'
            '  (segment (start 19.84 16.0) (end 17.0 16.0) (width 0.2) (layer "F.Cu") (net 1) (locked yes) (uuid "00000000-0000-4000-8000-000000000301"))\n'
            '  (segment (start 17.0 16.0) (end 17.0 17.4) (width 0.2) (layer "F.Cu") (net 1) (locked yes) (uuid "00000000-0000-4000-8000-000000000302"))\n'
            '  (segment (start 19.84 18.5) (end 16.0 18.5) (width 0.16) (layer "F.Cu") (net 4) (uuid "00000000-0000-4000-8000-000000000303"))\n'
            '  (segment (start 16.0 18.5) (end 8.0 22.0) (width 0.16) (layer "F.Cu") (net 4) (uuid "00000000-0000-4000-8000-000000000304"))\n'
            ')\n'
        )
        contract = {
            "netclasses": {"SPI": ["SPI_MISO", "SPI_MOSI"]},
            "design_rules": {"netclasses": {"SPI": {"clearance_mm": 0.45, "track_width_mm": 0.16}}},
        }
        pcb_root = _sexp.parse_sexp(pcb_text)
        rules = RoutingRules(contract=contract)
        rep = route_pcb_astar(
            pcb_root, rules, contract=contract, grid_mm=0.25, lock_mode="none",
            target_nets={"ETH_LED_ACT", "SPI_MISO"}, critical_only=False,
        )
        self.assertEqual(rep["failed_connections"], [])
        self.assertGreaterEqual(rep["belly_vias_placed"], 1)
        conn = check_pcb_connectivity(pcb_root)
        inc_sig = [it["net"] for it in conn["incomplete_nets"] if it["net"] != "GND"]
        self.assertEqual(inc_sig, [])


if __name__ == "__main__":
    unittest.main()
