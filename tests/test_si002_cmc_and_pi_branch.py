#!/usr/bin/env python3
"""Tests for v0.7.3 Step 2 (7.3D): 4-pin CMC SI-002 bridging & PI-001 leaf micro-load heuristic."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import audit_si_emc  # noqa: E402
from scripts._pipeline.power_integrity import check_power_copper_necking, resolve_power_audit_params  # noqa: E402


class TestSi002CmcAndPiBranch(unittest.TestCase):
    def test_si002_bridges_4pin_cmc_and_inherits_usb_limit(self) -> None:
        footprints = [
            {
                "ref": "J_USB",
                "footprint": "Connector_USB:USB_C",
                "value": "USB_C",
                "dnp": False,
                "pads": [
                    {"num": "A6", "net": "USB_D_P", "type": "smd", "at": (0.0, 0.0), "size": (0.4, 0.8), "layers": ["F.Cu"]},
                    {"num": "A7", "net": "USB_D_N", "type": "smd", "at": (0.0, 1.0), "size": (0.4, 0.8), "layers": ["F.Cu"]},
                ],
            },
            {
                "ref": "L1",
                "footprint": "Filter:CMC_DLW21",
                "value": "DLW21SN900SQ2",
                "dnp": False,
                "pads": [
                    {"num": "1", "net": "USB_D_P", "type": "smd", "at": (5.0, 0.0), "size": (0.5, 0.5), "layers": ["F.Cu"]},
                    {"num": "2", "net": "USB_D_N", "type": "smd", "at": (5.0, 1.0), "size": (0.5, 0.5), "layers": ["F.Cu"]},
                    {"num": "4", "net": "/USB/AD", "type": "smd", "at": (7.0, 0.0), "size": (0.5, 0.5), "layers": ["F.Cu"]},
                    {"num": "3", "net": "/USB/DD", "type": "smd", "at": (7.0, 1.0), "size": (0.5, 0.5), "layers": ["F.Cu"]},
                ],
            },
            {
                "ref": "U1",
                "footprint": "Package_QFP:LQFP-48",
                "value": "CM4",
                "dnp": False,
                "pads": [
                    {"num": "1", "net": "/USB/AD", "type": "smd", "at": (17.0, 0.0), "size": (0.4, 0.8), "layers": ["F.Cu"]},
                    {"num": "2", "net": "/USB/DD", "type": "smd", "at": (17.0, 1.0), "size": (0.4, 0.8), "layers": ["F.Cu"]},
                ],
            },
        ]
        segments = [
            # Upstream USB_D_P (5.0 mm) + downstream /USB/AD (10.0 mm) = 15.0 mm
            {"net": "USB_D_P", "layer": "F.Cu", "start": (0.0, 0.0), "end": (5.0, 0.0), "width": 0.15},
            {"net": "/USB/AD", "layer": "F.Cu", "start": (7.0, 0.0), "end": (17.0, 0.0), "width": 0.15},
            # Upstream USB_D_N (5.0 mm) + downstream /USB/DD (10.8 mm via dogleg) = 15.8 mm -> skew = 0.8 mm
            {"net": "USB_D_N", "layer": "F.Cu", "start": (0.0, 1.0), "end": (5.0, 1.0), "width": 0.15},
            {"net": "/USB/DD", "layer": "F.Cu", "start": (7.0, 1.0), "end": (12.0, 1.4), "width": 0.15},
            {"net": "/USB/DD", "layer": "F.Cu", "start": (12.0, 1.4), "end": (17.0, 1.0), "width": 0.15},
        ]
        # Give /USB/DD a 0.8 mm skew over USB_D_P:
        # 0.8 mm > 0.5 mm (generic DIFF_PAIR), but <= 1.0 mm (inherited USB_DIFF limit).
        segments[-2] = {"net": "/USB/DD", "layer": "F.Cu", "start": (7.0, 1.0), "end": (12.0, 3.0), "width": 0.15}
        segments[-1] = {"net": "/USB/DD", "layer": "F.Cu", "start": (12.0, 3.0), "end": (17.0, 1.0), "width": 0.15}
        # sqrt(25+4)*2 = 10.770 mm -> skew = 0.77 mm <= 1.0 mm!

        metrics, warnings = audit_si_emc.analyze_diff_pair_skews(
            segments,
            footprints=footprints,
            copper_layers=["F.Cu", "B.Cu"],
        )
        self.assertEqual(len(metrics), 1)
        m = metrics[0]
        self.assertEqual(m["limit_mm"], 1.0)
        self.assertAlmostEqual(m["len_p_mm"], 15.0, places=1)
        self.assertAlmostEqual(m["len_n_mm"], 15.77, places=1)
        self.assertTrue(m["within_limit"])
        self.assertEqual(warnings, [])
        self.assertTrue(any(el["kind"] == "cmc" and el["ref"] == "L1" for el in m["series_elements"]))

    def test_pi001_downgrades_leaf_microload_branch_but_keeps_trunk_warning(self) -> None:
        board_data = {
            "copper_layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
            "copper_zones": [],
            "vias": [],
            "arcs": [],
            "segments": [
                # Narrow 0.15 mm trunk (10 mm long) between U_REG and U_MCU -> MUST remain warning!
                {"net": "+3V3", "layer": "F.Cu", "start": (10.0, 10.0), "end": (20.0, 10.0), "width": 0.15},
                # Wide 1.2 mm trunk hub -> narrow 0.15 mm leaf branch (6 mm long) to R1 (10k pull-up) -> info!
                {"net": "+3V3", "layer": "F.Cu", "start": (20.0, 10.0), "end": (25.0, 10.0), "width": 1.2},
                {"net": "+3V3", "layer": "F.Cu", "start": (25.0, 10.0), "end": (25.0, 16.0), "width": 0.15},
                # Another wide hub -> narrow leaf branch to LED1 -> info!
                {"net": "+3V3", "layer": "F.Cu", "start": (25.0, 10.0), "end": (31.0, 10.0), "width": 0.15},
            ],
            "footprints": [
                {
                    "ref": "U_REG", "value": "LDO", "footprint": "Package_TO_SOT_SMD:SOT-223", "dnp": False,
                    "pads": [{"net": "+3V3", "type": "smd", "at": (10.0, 10.0), "size": (1.0, 1.0), "layers": ["F.Cu"]}],
                },
                {
                    "ref": "U_MCU", "value": "MCU", "footprint": "Package_QFP:LQFP-48", "dnp": False,
                    "pads": [{"net": "+3V3", "type": "smd", "at": (20.0, 10.0), "size": (0.5, 0.8), "layers": ["F.Cu"]}],
                },
                {
                    "ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0402", "dnp": False,
                    "pads": [
                        {"net": "+3V3", "type": "smd", "at": (25.0, 16.0), "size": (0.5, 0.6), "layers": ["F.Cu"]},
                        {"net": "I2C_SDA", "type": "smd", "at": (26.0, 16.0), "size": (0.5, 0.6), "layers": ["F.Cu"]},
                    ],
                },
                {
                    "ref": "D1", "value": "LED_Green", "footprint": "LED_SMD:LED_0603", "dnp": False,
                    "pads": [
                        {"net": "+3V3", "type": "smd", "at": (31.0, 10.0), "size": (0.8, 0.8), "layers": ["F.Cu"]},
                        {"net": "LED_K", "type": "smd", "at": (32.5, 10.0), "size": (0.8, 0.8), "layers": ["F.Cu"]},
                    ],
                },
            ],
        }
        params = resolve_power_audit_params(rail_currents_a={"+3V3": 3.0}, copper_oz=1.0, temp_rise_c=20.0)
        res = check_power_copper_necking(board_data, params=params)
        findings = res["findings"]
        warnings = [f for f in findings if f["severity"] == "warning"]
        infos = [f for f in findings if f["severity"] == "info" and f.get("branch_load_heuristic")]
        self.assertEqual(len(warnings), 1)
        self.assertGreaterEqual(len(infos), 1)
        leaf_refs = {ref for f in infos for ref in f.get("branch_leaf_refs", [])}
        self.assertEqual(leaf_refs, {"R1", "D1"})

    def test_pi001_leaf_microload_excluded_from_max_temp_rise(self) -> None:
        board_data = {
            "copper_layers": ["F.Cu", "B.Cu"],
            "copper_zones": [],
            "vias": [],
            "arcs": [],
            "segments": [
                {"net": "+3V3", "layer": "F.Cu", "start": (0.0, 0.0), "end": (10.0, 0.0), "width": 1.2},
                {"net": "+3V3", "layer": "F.Cu", "start": (10.0, 0.0), "end": (10.0, 6.0), "width": 0.15},
            ],
            "footprints": [
                {
                    "ref": "U_REG", "value": "BUCK", "footprint": "Package_SO:SOIC-8", "dnp": False,
                    "pads": [{"net": "+3V3", "type": "smd", "at": (0.0, 0.0), "size": (1.0, 1.0), "layers": ["F.Cu"]}],
                },
                {
                    "ref": "R10", "value": "10k", "footprint": "Resistor_SMD:R_0402", "dnp": False,
                    "pads": [
                        {"net": "+3V3", "type": "smd", "at": (10.0, 6.0), "size": (0.5, 0.6), "layers": ["F.Cu"]},
                        {"net": "SIG", "type": "smd", "at": (11.0, 6.0), "size": (0.5, 0.6), "layers": ["F.Cu"]},
                    ],
                },
            ],
        }
        params = resolve_power_audit_params(rail_currents_a={"+3V3": 3.0}, copper_oz=1.0, temp_rise_c=20.0)
        res = check_power_copper_necking(board_data, params=params)
        rail = res["rails"][0]
        self.assertEqual(rail["status"], "info")
        # Trunk is 1.2 mm wide so max_est_temp_rise_c stays low (<< 100 C, not 1000+ C from 0.15 mm branch).
        self.assertLess(rail["max_est_temp_rise_c"], 30.0)


if __name__ == "__main__":
    unittest.main()
