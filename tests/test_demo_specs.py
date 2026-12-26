#!/usr/bin/env python3
"""Fast contract, schematic, and visual-asset tests for files in `demo/` and `docs/images/`."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DEMO_DIR = REPO_ROOT / "demo"
FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures"
DOCS_IMAGES_DIR = REPO_ROOT / "docs" / "images"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _kicad_env, import_schematic  # noqa: E402
from scripts._scaffold import run_deep_validation, validate_and_normalize_contract  # noqa: E402
from scripts._scaffold.symbols import find_symbol_dirs  # noqa: E402
from scripts._sexp import find_all_sub, find_sub, parse_sexp  # noqa: E402


class TestDemoSpecs(unittest.TestCase):
    _PERSONAL_PATH_RE = re.compile(
        r"(?:[A-Za-z]:\\Users\\|[A-Za-z]:/Users/|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"
    )

    def test_4l_highspeed_demo_contract_valid(self) -> None:
        spec_path = FIXTURES_DIR / "reference_4l_highspeed_eth.json"
        self.assertTrue(spec_path.is_file(), f"Missing demo spec: {spec_path}")
        raw_text = spec_path.read_text(encoding="utf-8")
        self.assertIsNone(
            self._PERSONAL_PATH_RE.search(raw_text),
            f"Personal absolute path leaked in {spec_path}",
        )

        raw = json.loads(raw_text)
        norm = validate_and_normalize_contract(raw, base_dir=spec_path.parent)
        self.assertEqual(norm["board"]["layers"], 4)
        self.assertEqual(norm["fab"]["mode"], "jlcpcb-4l-highspeed")
        self.assertEqual(len(norm["components"]), 43)

    def test_2l_blocks_demo_resolves_includes(self) -> None:
        spec_path = FIXTURES_DIR / "reference_2l_blocks_demo.json"
        self.assertTrue(spec_path.is_file(), f"Missing demo spec: {spec_path}")
        raw = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertEqual(len(raw.get("includes") or []), 2)

        norm = validate_and_normalize_contract(raw, base_dir=spec_path.parent)
        self.assertEqual(norm["board"]["layers"], 2)
        self.assertEqual(norm["board"]["width_mm"], 60.0)
        self.assertEqual(norm["board"]["height_mm"], 40.0)
        self.assertEqual(norm["fab"]["mode"], "jlcpcb-2l")

        refs = {c["ref"] for c in norm["components"]}
        self.assertTrue({"U_LDO", "R_I2C_SDA", "R_I2C_SCL", "J_PWR", "J_HOST", "J_SENSOR"}.issubset(refs))
        self.assertEqual(len(norm["placement"]["groups"]), 1)
        self.assertEqual(norm["placement"]["groups"][0]["anchor"], "U_LDO")

    def test_scenario_b_sample_schematic_valid(self) -> None:
        sch_path = DEMO_DIR / "scenario_b_sample" / "sample_ldo_board.kicad_sch"
        self.assertTrue(sch_path.is_file(), f"Missing Scenario B schematic: {sch_path}")
        sch_text = sch_path.read_text(encoding="utf-8")
        ast = parse_sexp(sch_text)
        self.assertIsInstance(ast, list)
        self.assertEqual(ast[0], "kicad_sch")
        self.assertIsNotNone(find_sub(ast, "lib_symbols"))

        sym_instances = [
            node
            for node in ast
            if isinstance(node, list) and node and node[0] == "symbol" and find_sub(node, "lib_id") is not None
        ]
        self.assertGreaterEqual(len(sym_instances), 8)
        self.assertGreater(len(find_all_sub(ast, "wire")), 0)

        def _count_prop_level_hide(node: object) -> int:
            if not isinstance(node, list) or not node:
                return 0
            count = 0
            if node[0] == "property":
                count += sum(1 for c in node[1:] if isinstance(c, list) and c and c[0] == "hide")
            for child in node:
                count += _count_prop_level_hide(child)
            return count

        self.assertEqual(
            _count_prop_level_hide(ast),
            0,
            "KiCad 8/9 compatibility requires (hide yes) inside (effects ...) rather than directly under (property ...)",
        )

        def _find_power_with_args(node: object) -> list[list]:
            if not isinstance(node, list) or not node:
                return []
            bad = [node] if node[0] == "power" and len(node) != 1 else []
            for child in node[1:]:
                bad.extend(_find_power_with_args(child))
            return bad

        self.assertEqual(
            _find_power_with_args(ast),
            [],
            "KiCad 8/9 compatibility requires no-argument (power) rather than KiCad 10 (power global)",
        )

        def _find_pin_list_hide(node: object) -> list[list]:
            if not isinstance(node, list) or not node:
                return []
            bad = (
                [node]
                if node[0] in ("pin_numbers", "pin_names")
                and any(isinstance(c, list) and c and c[0] == "hide" for c in node[1:])
                else []
            )
            for child in node[1:]:
                bad.extend(_find_pin_list_hide(child))
            return bad

        self.assertEqual(
            _find_pin_list_hide(ast),
            [],
            "KiCad 8.0 compatibility requires bare `hide` rather than `(hide yes)` inside `pin_numbers`/`pin_names`",
        )

        kicad_cli = _kicad_env.find_kicad_cli()
        if kicad_cli:
            with tempfile.TemporaryDirectory() as tmp:
                out_spec = Path(tmp) / "design.json"
                summary = import_schematic.import_schematic_to_contract(
                    sch_path,
                    out_spec,
                    mode="jlcpcb-2l",
                    width_mm=50.0,
                    height_mm=35.0,
                    layers=2,
                    kicad_cli=kicad_cli,
                )
                self.assertEqual(summary["components_count"], 8)
                imported = json.loads(out_spec.read_text(encoding="utf-8"))
                self.assertEqual(imported["source_of_truth"], "schematic")

    def _assert_demo_clean(self, demo_subdir: str) -> tuple[Path, dict]:
        spec_path = DEMO_DIR / demo_subdir / "design.json"
        self.assertTrue(spec_path.is_file(), f"Missing demo spec: {spec_path}")
        raw_text = spec_path.read_text(encoding="utf-8")
        self.assertIsNone(
            self._PERSONAL_PATH_RE.search(raw_text),
            f"Personal absolute path leaked in {spec_path}",
        )
        raw = json.loads(raw_text)
        norm = validate_and_normalize_contract(raw, base_dir=spec_path.parent)
        return spec_path, norm

    def _assert_demo_warnings(self, result: dict) -> None:
        # Parametric courtyard estimates can overstate the actual package body.
        # Keep all warnings on real footprints subject to the full assertion.
        synthetic = {ref for ref, source in result["footprint_resolution"].items()
                     if source == "no_footprint_dirs" or source.startswith("not_found:")}
        unexpected = [
            w for w in result["warnings"]
            if w.get("rule_id") != "VAL-MECH-002"
            or not any(ref in synthetic for ref in w.get("ref", "").split(","))
        ]
        self.assertEqual(unexpected, [], unexpected)

    def test_demo1_diy_pwm_driver_valid(self) -> None:
        spec_path, norm = self._assert_demo_clean("demo1_diy_pwm_driver")
        self.assertEqual(norm["board"]["layers"], 1)
        self.assertEqual(norm["fab"]["mode"], "diy-water-wash")
        self.assertEqual(len(norm["components"]), 21)
        res = run_deep_validation(norm, symbols_dirs=find_symbol_dirs())
        self.assertEqual(res["error_count"], 0, res["errors"])
        self._assert_demo_warnings(res)

    def test_demo2_stm32_data_logger_valid(self) -> None:
        spec_path, norm = self._assert_demo_clean("demo2_stm32_data_logger")
        self.assertEqual(norm["board"]["layers"], 4)
        self.assertEqual(norm["fab"]["mode"], "jlcpcb-4l-highspeed")
        self.assertEqual(len(norm["components"]), 63)
        res = run_deep_validation(norm, symbols_dirs=find_symbol_dirs())
        self.assertEqual(res["error_count"], 0, res["errors"])
        self._assert_demo_warnings(res)

    def test_demo3_artix7_fpga_carrier_valid_zero_warnings(self) -> None:
        spec_path, norm = self._assert_demo_clean("demo3_artix7_fpga_carrier")
        sym_dir = spec_path.parent / "symbols"
        self.assertTrue((sym_dir / "FPGA_Artix7_Demo3.kicad_sym").is_file())
        self.assertTrue((spec_path.parent / "xc7a35tftg256pkg.txt").is_file())
        self.assertEqual(norm["board"]["layers"], 6)
        self.assertEqual(norm["fab"]["mode"], "jlcpcb-6l-highspeed")
        self.assertEqual(len(norm["components"]), 102)
        self.assertEqual(len(norm.get("routes", [])), 0)
        tmds_nets = norm.get("netclasses", {}).get("TMDS_DIFF", [])
        self.assertEqual(
            set(tmds_nets),
            {
                "TMDS_CLK_P", "TMDS_CLK_N",
                "TMDS_D0_P", "TMDS_D0_N",
                "TMDS_D1_P", "TMDS_D1_N",
                "TMDS_D2_P", "TMDS_D2_N",
            },
        )
        in3_pours = {p["net"]: p for p in norm.get("pours", []) if p.get("layer") == "In3.Cu"}
        self.assertTrue(in3_pours.get("+3V3", {}).get("background"), in3_pours)
        self.assertTrue(in3_pours.get("+1V0", {}).get("auto_island"), in3_pours)
        self.assertTrue(in3_pours.get("+1V8", {}).get("auto_island"), in3_pours)
        self.assertTrue(norm.get("routing", {}).get("astar", {}).get("enable_vip"))
        res = run_deep_validation(norm, symbols_dirs=[sym_dir, *find_symbol_dirs()])
        self.assertEqual(res["error_count"], 0, res["errors"])
        self._assert_demo_warnings(res)
        self.assertFalse(any(w["rule_id"] == "VAL-CKT-005" for w in res["warnings"]), res["warnings"])

    def test_docs_preview_images_exist(self) -> None:
        expected = (
            "4l_highspeed_top.png",
            "4l_highspeed_bottom.png",
            "diy_esp32_bottom.png",
            "demo1_diy_bottom.png",
            "demo2_4l_logger_top.png",
            "demo2_4l_logger_bottom.png",
            "demo3_6l_fpga_top.png",
            "demo3_6l_fpga_bottom.png",
        )
        for name in expected:
            img_path = DOCS_IMAGES_DIR / name
            self.assertTrue(img_path.is_file(), f"Missing preview PNG: {img_path}")
            header = img_path.read_bytes()[:8]
            self.assertEqual(header, b"\x89PNG\r\n\x1a\n", f"Invalid PNG signature in {img_path}")


if __name__ == "__main__":
    unittest.main()
