#!/usr/bin/env python3
"""Phase 1 (v0.2.5) regression tests for Specctra, FreeRouting v2.6, Polish, and Deep Validation."""

from __future__ import annotations

import json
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

from scripts import audit_si_emc, route_freerouting  # noqa: E402
from scripts._routing.polish import polish_pcb_ast  # noqa: E402
from scripts._routing.specctra import export_pcb_to_dsn  # noqa: E402
from scripts._scaffold.contract import validate_and_normalize_contract  # noqa: E402
from scripts._scaffold.deep_validate import run_deep_validation  # noqa: E402
from scripts._sexp import parse_sexp  # noqa: E402


class TestPhase1SpecctraAndFreeRouting(unittest.TestCase):
    def test_specctra_dsn_pins_keep_hyphen_unquoted(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "USB_DP") (net 2 "SIG_SP")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Conn:USBC" (layer "F.Cu") (at 10 15 0)\n'
            '    (property "Reference" "J_USBC")\n'
            '    (pad "A4" smd rect (at 0 0) (size 0.5 1.0) (layers "F.Cu") (net 1 "USB_DP"))\n'
            '  )\n'
            '  (footprint "R:R0603" (layer "F.Cu") (at 25 15 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "USB_DP"))\n'
            '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG_SP"))\n'
            '  )\n'
            '  (footprint "Conn:Spaced" (layer "F.Cu") (at 30 15 0)\n'
            '    (property "Reference" "J 1")\n'
            '    (pad "A1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG_SP"))\n'
            '  )\n'
            ')\n'
        )
        dsn_text, meta = export_pcb_to_dsn(parse_sexp(pcb_text))
        self.assertEqual(meta["nets_exported"], 2)
        self.assertIn("(pins J_USBC-A4 R1-1)", dsn_text)
        self.assertNotIn('"J_USBC-A4"', dsn_text)
        self.assertIn('(pins R1-2 "J 1"-A1)', dsn_text)

    def test_freerouting_v26_java25_flags_and_zero_imported_nets_failure(self) -> None:
        self.assertEqual(route_freerouting.detect_freerouting_jar_version("freerouting-2.6.0.jar"), (2, 6, 0))
        self.assertEqual(route_freerouting.required_java_major_for_jar("freerouting-2.6.0.jar"), 25)
        self.assertEqual(route_freerouting.required_java_major_for_jar("freerouting-1.9.0.jar"), 17)

        cmd = route_freerouting.build_freerouting_cmd(
            "java",
            "freerouting-2.6.0.jar",
            "board.dsn",
            "board.ses",
            max_passes=15,
            cli_profile="auto",
            user_data_dir="/tmp/fr_home",
        )
        self.assertIn("-Duser.home=/tmp/fr_home", cmd)
        self.assertIn("--usage_and_diagnostic_data.disable_analytics=true", cmd)
        self.assertIn("--router.autorouter.max_passes=15", cmd)
        self.assertIn("--router.optimizer.enabled=false", cmd)
        self.assertIn("--router.autorouter.fallback_strategies=none", cmd)
        self.assertNotIn("--router.auto_route.multi_strategy=false", cmd)
        self.assertNotIn("-da", cmd)
        self.assertNotIn("-mp", cmd)

        # Default timeout_sec elevated to 300s
        norm = validate_and_normalize_contract(
            {
                "project": "fr_timeout_test",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "routing": {"strategy": "freerouting"},
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "A", "2": "B"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "A", "2": "B"}},
                ],
            }
        )
        self.assertEqual(norm["routing"]["freerouting"]["timeout_sec"], 300.0)

        # nets_exported > 0 but nets_imported == 0 must fail and not overwrite PCB
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "board.kicad_pcb"
            pcb_text = (
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG")\n'
                '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
                '  (footprint "R:R0603" (layer "F.Cu") (at 10 10 0)\n'
                '    (property "Reference" "R1")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG"))\n'
                '  )\n'
                '  (footprint "R:R0603" (layer "F.Cu") (at 20 10 0)\n'
                '    (property "Reference" "R2")\n'
                '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "SIG"))\n'
                '  )\n'
                ')\n'
            )
            pcb_path.write_text(pcb_text, encoding="utf-8")
            orig_bytes = pcb_path.read_bytes()
            ses_path = tdir / "board.ses"
            out_json = tdir / "fr_report.json"

            fake_env = {
                "ready": True,
                "java_path": "java",
                "java_major": 25,
                "java_version_raw": 'openjdk version "25.0.0"',
                "freerouting_jar": "freerouting-2.6.0.jar",
                "detected_jar_version": "2.6.0",
                "recommended_version": "1.9.0",
                "min_java_major": 25,
                "releases_url": route_freerouting.UPSTREAM_RELEASES_URL,
                "missing_reasons": [],
            }

            def fake_run_cli(*args, **kwargs):
                ses_path.write_text('(session "board.ses" (routes (resolution um 10) (network_out)))', encoding="utf-8")
                return {"ok": True, "returncode": 0, "timed_out": False, "cmd": [], "error": None}

            with mock.patch.object(route_freerouting, "check_freerouting_env", return_value=fake_env), mock.patch.object(
                route_freerouting, "run_freerouting_cli", side_effect=fake_run_cli
            ):
                rc = route_freerouting.main(
                    ["--pcb", str(pcb_path), "--ses", str(ses_path), "--out-json", str(out_json), "--no-backup"]
                )
            self.assertEqual(rc, 1)
            self.assertEqual(pcb_path.read_bytes(), orig_bytes)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "failed")
            self.assertEqual(rep["import_summary"]["nets_imported"], 0)


class TestPhase1PolishAndDeepValidate(unittest.TestCase):
    def test_polish_skips_inner_layers_and_wide_power_traces(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "+3V3") (net 2 "SIG")\n'
            '  (segment (start 0 0) (end 20 0) (width 0.55) (layer "In2.Cu") (net 1))\n'
            '  (segment (start 20 0) (end 20 20) (width 0.55) (layer "In2.Cu") (net 1))\n'
            '  (segment (start 5 5) (end 15 5) (width 0.55) (layer "F.Cu") (net 1))\n'
            '  (segment (start 15 5) (end 15 15) (width 0.55) (layer "F.Cu") (net 1))\n'
            '  (segment (start 30 30) (end 40 30) (width 0.2) (layer "F.Cu") (net 2))\n'
            '  (segment (start 40 30) (end 40 40) (width 0.2) (layer "F.Cu") (net 2))\n'
            ')\n'
        )
        root = parse_sexp(pcb_text)
        stats = polish_pcb_ast(root, chamfer_mm=0.5)
        self.assertEqual(stats["skipped_width_or_layer"], 4)
        self.assertEqual(stats["bends_chamfered"], 1)

    def test_deep_validate_diy_checks_physical_pad_pitch(self) -> None:
        mod_text = (
            '(footprint "CustomPart"\n'
            '  (pad "1" smd rect (at 0 0) (size 0.4 0.8) (layers "F.Cu"))\n'
            '  (pad "2" smd rect (at 0.8 0) (size 0.4 0.8) (layers "F.Cu"))\n'
            '  (pad "3" smd rect (at 1.6 0) (size 0.4 0.8) (layers "F.Cu"))\n'
            '  (pad "4" smd rect (at 2.4 0) (size 0.4 0.8) (layers "F.Cu"))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fp_dir = tdir / "CustomLib.pretty"
            fp_dir.mkdir()
            (fp_dir / "MyFineChip.kicad_mod").write_text(mod_text, encoding="utf-8")
            contract = validate_and_normalize_contract(
                {
                    "project": "diy_pitch_test",
                    "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 1},
                    "fab": {"mode": "diy-water-wash"},
                    "components": [
                        {
                            "ref": "U1",
                            "value": "CUSTOM_IC",
                            "footprint": "CustomLib:MyFineChip",
                            "pins": {"1": "+3V3", "2": "GND", "3": "SIG1", "4": "SIG2"},
                        },
                        {
                            "ref": "C1",
                            "value": "100nF",
                            "footprint": "Capacitor_SMD:C_0805_2012Metric",
                            "pins": {"1": "+3V3", "2": "GND"},
                        },
                        {
                            "ref": "J1",
                            "value": "HDR",
                            "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
                            "pins": {"1": "SIG1", "2": "SIG2"},
                        },
                    ],
                }
            )
            res = run_deep_validation(contract, footprints_dirs=[fp_dir], symbols_dirs=[], no_kicad_lib=False)
            ckt006 = [w for w in res["warnings"] if w["rule_id"] == "VAL-CKT-006"]
            self.assertEqual(len(ckt006), 1)
            self.assertIn("0.80 mm", ckt006[0]["message"])

    def test_si001_catches_zero_degree_hairpin_overlap(self) -> None:
        segments = [
            {"net": "SIG", "layer": "F.Cu", "start": (10.0, 10.0), "end": (20.0, 10.0)},
            {"net": "SIG", "layer": "F.Cu", "start": (20.0, 10.0), "end": (15.0, 10.0)},
        ]
        findings = audit_si_emc.check_acute_bends(segments)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], "error")
        self.assertEqual(findings[0]["angle_deg"], 0.0)


if __name__ == "__main__":
    unittest.main()
