#!/usr/bin/env python3
"""Offline contract, acceptance-checker, and preview-asset tests for Boss Demo 6."""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DEMO6_DIR = REPO_ROOT / "demo" / "demo6_spartan7_ddr3l_devboard"
DOCS_IMAGES_DIR = REPO_ROOT / "docs" / "images"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from demo.run_acceptance import DEMO4_BYTE_NETS, DEMO6_BYTE1_NETS, demo6_acceptance_issues  # noqa: E402
from scripts._scaffold import run_deep_validation, validate_and_normalize_contract  # noqa: E402
from scripts._scaffold.symbols import find_symbol_dirs  # noqa: E402


class TestDemo6Boss(unittest.TestCase):
    _PERSONAL_PATH_RE = re.compile(
        r"(?:[A-Za-z]:\\Users\\|[A-Za-z]:/Users/|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"
    )

    def test_demo6_contract_and_deep_validation(self) -> None:
        spec_path = DEMO6_DIR / "design.json"
        sym_dir = DEMO6_DIR / "symbols"
        self.assertTrue(spec_path.is_file(), f"Missing Demo 6 spec: {spec_path}")
        self.assertTrue((sym_dir / "Spartan7_Demo4.kicad_sym").is_file())

        raw_text = spec_path.read_text(encoding="utf-8")
        self.assertIsNone(self._PERSONAL_PATH_RE.search(raw_text))

        norm = validate_and_normalize_contract(json.loads(raw_text), base_dir=DEMO6_DIR)
        self.assertEqual(norm["board"]["layers"], 6)
        self.assertEqual(norm["board"]["width_mm"], 115.0)
        self.assertEqual(norm["board"]["height_mm"], 85.0)
        self.assertEqual(norm["fab"]["mode"], "jlcpcb-6l-highspeed")
        self.assertEqual(len(norm["components"]), 94)
        self.assertEqual(len(norm["mounting_holes"]), 4)
        self.assertEqual(len(norm.get("routes", [])), 0)
        self.assertTrue(norm["routing"]["astar"]["enable_vip"])
        self.assertEqual(norm["routing"]["via"]["size_mm"], 0.35)
        self.assertEqual(norm["routing"]["via"]["drill_mm"], 0.15)

        by_ref = {c["ref"]: c for c in norm["components"]}
        u1, u2 = by_ref["U1"], by_ref["U2"]
        self.assertEqual(len(u1["pins"]), 141)
        self.assertEqual(len(u1["nc"]), 84)
        self.assertEqual(len(u1["pins"]) + len(u1["nc"]), 225)
        self.assertEqual(len(u2["pins"]), 91)
        self.assertEqual(len(u2["nc"]), 5)
        self.assertEqual(len(u2["pins"]) + len(u2["nc"]), 96)
        self.assertEqual(u1["pins"]["B3"], "DDR_DQS1_N")
        self.assertEqual(u1["pins"]["B4"], "DDR_DQS1_P")
        self.assertEqual(u1["pins"]["D3"], "DDR_DQS0_N")
        self.assertEqual(u1["pins"]["E3"], "DDR_DQS0_P")
        self.assertEqual(u1["pins"]["J1"], "DDR_CK_N")
        self.assertEqual(u1["pins"]["K1"], "DDR_CK_P")

        lgs = {g["name"]: g for g in norm.get("length_groups", [])}
        self.assertEqual(set(lgs), {"DDR3L_BYTE0", "DDR3L_BYTE1"})
        for gname, expected_nets in (("DDR3L_BYTE0", DEMO4_BYTE_NETS), ("DDR3L_BYTE1", DEMO6_BYTE1_NETS)):
            g = lgs[gname]
            self.assertEqual(g["tolerance_mm"], 0.25)
            self.assertEqual({g["reference_net"], *g["members"]}, expected_nets)

        in3_pours = {p["net"]: p for p in norm.get("pours", []) if p.get("layer") == "In3.Cu"}
        self.assertTrue(in3_pours.get("+3V3", {}).get("background"), in3_pours)
        self.assertTrue(in3_pours.get("+1V0", {}).get("auto_island"), in3_pours)
        self.assertTrue(in3_pours.get("+1V35", {}).get("auto_island"), in3_pours)

        res = run_deep_validation(norm, symbols_dirs=[sym_dir, *find_symbol_dirs()])
        self.assertEqual(res["error_count"], 0, res["errors"])
        synthetic = {
            ref for ref, source in res["footprint_resolution"].items()
            if source == "no_footprint_dirs" or source.startswith("not_found:")
        }
        unexpected = [
            w for w in res["warnings"]
            if w.get("rule_id") != "VAL-MECH-002"
            or not any(ref in synthetic for ref in w.get("ref", "").split(","))
        ]
        self.assertEqual(unexpected, [], unexpected)

    def test_demo6_acceptance_issues_strict_checks(self) -> None:
        with TemporaryDirectory() as tmp:
            svg = Path(tmp) / "cpl_orientation_check.svg"
            svg.write_text("<svg/>", encoding="utf-8")
            base_si = {
                "summary": {
                    "split_plane_crossings": 0,
                    "power_copper_necking": 0,
                    "error_count": 0,
                    "warning_count": 0,
                    "waived_count": 0,
                },
                "length_groups": {
                    "groups": [
                        {
                            "name": "DDR3L_BYTE0",
                            "within_limit": True,
                            "skew_mm": 0.1238,
                            "lengths_mm": {net: 48.5 for net in DEMO4_BYTE_NETS},
                        },
                        {
                            "name": "DDR3L_BYTE1",
                            "within_limit": True,
                            "skew_mm": 0.086,
                            "lengths_mm": {net: 49.0 for net in DEMO6_BYTE1_NETS},
                        },
                    ]
                },
            }
            base_pack = {
                "bom_audit": {"summary": {"error_count": 0, "warning_count": 0}},
                "cpl_audit": {"findings": []},
                "cpl_orientation_svg": str(svg),
            }
            self.assertEqual(demo6_acceptance_issues(base_si, base_pack), [])

            missing_b1 = {
                **base_si,
                "length_groups": {"groups": [base_si["length_groups"]["groups"][0]]},
            }
            self.assertTrue(any("DDR3L_BYTE1" in msg for msg in demo6_acceptance_issues(missing_b1, base_pack)))

            bad_skew = {
                **base_si,
                "length_groups": {
                    "groups": [
                        {**base_si["length_groups"]["groups"][0], "skew_mm": 0.26},
                        base_si["length_groups"]["groups"][1],
                    ]
                },
            }
            self.assertTrue(any("DDR3L_BYTE0" in msg for msg in demo6_acceptance_issues(bad_skew, base_pack)))

            bad_sum = {
                **base_si,
                "summary": {
                    "split_plane_crossings": 1,
                    "power_copper_necking": 1,
                    "error_count": 0,
                    "warning_count": 1,
                    "waived_count": 1,
                },
            }
            self.assertEqual(len(demo6_acceptance_issues(bad_sum, base_pack)), 4)

            bad_pack = {
                "bom_audit": {"summary": {"error_count": 0, "warning_count": 1}},
                "cpl_audit": {"findings": [{"severity": "warning"}]},
                "cpl_orientation_svg": str(svg),
            }
            self.assertEqual(len(demo6_acceptance_issues(base_si, bad_pack)), 2)

            self.assertEqual(len(demo6_acceptance_issues({}, {})), 9)

    def test_demo6_preview_images_exist(self) -> None:
        for name in ("demo6_boss_6l_ddr3l_top.png", "demo6_boss_6l_ddr3l_bottom.png"):
            img_path = DOCS_IMAGES_DIR / name
            self.assertTrue(img_path.is_file(), f"Missing preview PNG: {img_path}")
            self.assertEqual(img_path.read_bytes()[:8], b"\x89PNG\r\n\x1a\n", f"Invalid PNG: {img_path}")


if __name__ == "__main__":
    unittest.main()
