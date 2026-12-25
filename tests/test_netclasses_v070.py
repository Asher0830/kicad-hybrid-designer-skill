"""Unit tests for v0.7.0 Phase 7A: 12-class NetClass SSOT, stackups, DRU templates, and CAN_DIFF."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import audit_si_emc  # noqa: E402
import calc_impedance  # noqa: E402
import scaffold_kicad  # noqa: E402
from _routing.astar import _extract_diff_pairs, _resolve_diff_skew_limit  # noqa: E402
from _routing.common import RoutingRules  # noqa: E402
from _scaffold import netclasses as nc_ssot  # noqa: E402
from _scaffold.footprints import resolve_footprint_file  # noqa: E402
from _sexp import parse_sexp_all  # noqa: E402


class TestNetClassSSOT(unittest.TestCase):
    def test_twelve_canonical_netclasses_consistent_across_all_modules(self) -> None:
        expected = (
            "DEFAULT",
            "POWER",
            "RF_50",
            "DIFF_PAIR",
            "USB_DIFF",
            "ETH_DIFF",
            "TMDS_DIFF",
            "CAN_DIFF",
            "LVDS",
            "HS_CLK",
            "SPI",
            "LOGIC",
        )
        self.assertEqual(nc_ssot.CANONICAL_NETCLASSES, expected)
        self.assertEqual(scaffold_kicad.CANONICAL_NETCLASSES, expected)
        self.assertEqual(set(nc_ssot.NETCLASS_REGISTRY.keys()), set(expected))

        schema = json.loads((ROOT / "resources" / "contract.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(tuple(schema["properties"]["netclasses"]["propertyNames"]["enum"]), expected)

        self.assertEqual(audit_si_emc.DIFF_PAIR_NETCLASSES, nc_ssot.DIFF_PAIR_NETCLASSES)
        self.assertEqual(audit_si_emc.HS_90DEG_NETCLASSES, nc_ssot.HS_90DEG_NETCLASSES)
        self.assertEqual(audit_si_emc.HS_RETURN_VIA_NETCLASSES, nc_ssot.HS_RETURN_VIA_NETCLASSES)
        self.assertEqual(audit_si_emc.DIFF_SKEW_DEFAULT_BY_NETCLASS, nc_ssot.DIFF_SKEW_DEFAULT_BY_NETCLASS)
        self.assertAlmostEqual(nc_ssot.DIFF_SKEW_DEFAULT_BY_NETCLASS["TMDS_DIFF"], 0.15)
        self.assertAlmostEqual(nc_ssot.DIFF_SKEW_DEFAULT_BY_NETCLASS["LVDS"], 0.25)
        self.assertAlmostEqual(nc_ssot.DIFF_SKEW_DEFAULT_BY_NETCLASS["CAN_DIFF"], 1.0)
        self.assertIn("TMDS_DIFF", nc_ssot.DEFAULT_HYBRID_LOCK_CLASSES)
        self.assertIn("CAN_DIFF", nc_ssot.DEFAULT_HYBRID_LOCK_CLASSES)
        self.assertIn("LVDS", nc_ssot.DEFAULT_HYBRID_LOCK_CLASSES)

        # Verify all 5 DRU files parse cleanly and reference only canonical NetClasses
        dru_files = sorted((ROOT / "resources").glob("*.kicad_dru"))
        self.assertEqual(len(dru_files), 5)
        for dp in dru_files:
            text = dp.read_text(encoding="utf-8")
            self.assertNotIn(".matches(", text)
            forms = parse_sexp_all(text)
            self.assertEqual(forms[0], ["version", "1"])
            classes = set(re.findall(r"NetClass\s*[!=]=\s*'([^']+)'", text))
            self.assertTrue(classes.issubset(nc_ssot.CANONICAL_NETCLASS_SET), f"{dp.name}: {classes}")

        # Verify build_kicad_pro includes all 12 NetClasses
        contract = scaffold_kicad.validate_and_normalize_contract(
            {
                "project": "nc12_test",
                "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-2116"},
                "netclasses": {
                    "TMDS_DIFF": ["TMDS_D0_P", "TMDS_D0_N"],
                    "CAN_DIFF": ["CAN_H", "CAN_L"],
                    "LVDS": ["LVDS_CLK_P", "LVDS_CLK_N"],
                },
                "components": [],
            }
        )
        fab_rules = calc_impedance.compute_fab_rules(contract)
        for nc in ("TMDS_DIFF", "CAN_DIFF", "LVDS"):
            self.assertIn(nc, fab_rules["netclass_settings"])
            self.assertIn(f"'{nc}'", fab_rules["merged_dru"])
        pro = scaffold_kicad.build_kicad_pro(contract, fab_rules=fab_rules)
        pro_names = {c["name"] for c in pro["net_settings"]["classes"]}
        self.assertTrue(set(expected).issubset(pro_names))
        self.assertGreaterEqual(
            fab_rules["netclass_settings"]["CAN_DIFF"]["track_width"],
            fab_rules["board_design_rules"]["min_track_width"],
        )

    def test_stackups_custom_json_and_can_diff_pairing(self) -> None:
        for st in ("jlc-4l-2116", "jlc-6l-2116", "jlc-6l-7628"):
            res = calc_impedance.compute_impedance_summary(stackup=st)
            self.assertGreater(res["single_ended"]["width_mm"], 0.05)
            self.assertGreater(res["differential_pair"]["width_mm"], 0.05)

        with tempfile.TemporaryDirectory() as td:
            custom_dir = Path(td)
            (custom_dir / "custom_rogers.json").write_text(
                json.dumps({"name": "rogers-4350b-test", "er": 3.48, "h_mm": 0.254, "t_mm": 0.035}),
                encoding="utf-8",
            )
            custom = calc_impedance.load_custom_stackups(custom_dir)
            self.assertIn("rogers-4350b-test", custom)

        # CAN_H / CAN_L paired ONLY when classified under CAN_DIFF
        pro_nc = {"CAN_H": {"CAN_DIFF"}, "CAN_L": {"CAN_DIFF"}, "SIG_H": {"LOGIC"}, "SIG_L": {"LOGIC"}}
        si_pairs = audit_si_emc.extract_diff_pairs(["CAN_H", "CAN_L", "SIG_H", "SIG_L"], pro_netclasses=pro_nc)
        self.assertIn("CAN", si_pairs)
        self.assertNotIn("SIG", si_pairs)

        rules = RoutingRules(
            pro_data={
                "netclass_assignments": {
                    "CAN_H": {"CAN_DIFF"},
                    "CAN_L": {"CAN_DIFF"},
                    "SIG_H": {"LOGIC"},
                    "SIG_L": {"LOGIC"},
                }
            }
        )
        rt_pairs = _extract_diff_pairs(["CAN_H", "CAN_L", "SIG_H", "SIG_L"], rules)
        self.assertEqual(rt_pairs, {"CAN": {"P": "CAN_H", "N": "CAN_L"}})
        self.assertAlmostEqual(_resolve_diff_skew_limit("CAN", rt_pairs["CAN"], rules), 1.0)

        # Cross-version HDMI footprint alias
        with tempfile.TemporaryDirectory() as td:
            hdmi_dir = Path(td) / "Connector_HDMI.pretty"
            hdmi_dir.mkdir()
            target = hdmi_dir / "HDMI_Test.kicad_mod"
            target.write_text("(footprint \"HDMI_Test\")\n", encoding="utf-8")
            found = resolve_footprint_file("Connector_Video:HDMI_Test", [Path(td)])
            self.assertEqual(found, target)

    def test_per_pair_skew_rules_and_no_class_wide_skew(self) -> None:
        dru_path = Path(__file__).resolve().parent.parent / "resources" / "high_speed_4layer.kicad_dru"
        dru_text = dru_path.read_text(encoding="utf-8")
        self.assertNotIn("(constraint skew", dru_text)

        contract = {
            "project": "skew_ssot_test",
            "board": {"width_mm": 80, "height_mm": 60, "layers": 4},
            "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313"},
            "netclasses": {
                "TMDS_DIFF": ["TMDS_CLK_P", "TMDS_CLK_N", "TMDS_D0_P", "TMDS_D0_N"],
                "CAN_DIFF": ["CAN_H", "CAN_L"],
            },
            "components": [],
        }
        fab_rules = calc_impedance.compute_fab_rules(contract)
        merged = fab_rules["merged_dru"]
        self.assertIn('Computed Diff Pair TMDS_CLK Skew', merged)
        self.assertIn('Computed Diff Pair TMDS_D0 Skew', merged)
        self.assertIn('Computed Diff Pair CAN Skew', merged)
        self.assertIn("A.NetName == 'TMDS_CLK_P' || A.NetName == 'TMDS_CLK_N'", merged)
        self.assertIn("A.NetName == 'CAN_H' || A.NetName == 'CAN_L'", merged)
        self.assertNotIn("A.inDiffPair('TMDS_DIFF')", merged)
        self.assertNotIn("A.inDiffPair('CAN_DIFF')", merged)


if __name__ == "__main__":
    unittest.main()
