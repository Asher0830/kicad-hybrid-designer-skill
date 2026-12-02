#!/usr/bin/env python3
"""Unit and live-KiCad tests for v0.2.0 Phase 2 (Contract v2, pours, .kicad_sym + PWR_FLAG, --validate --deep, 6L fab)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp, scaffold_kicad as sk  # noqa: E402


def _find_kicad_cli() -> str | None:
    return sk.find_footprint_dirs and __import__("scripts.kicad_gate", fromlist=["find_kicad_cli"]).find_kicad_cli()


def _find_local_kicad_sym_dir() -> Path | None:
    for d in sk.find_symbol_dirs():
        if (d / "Device.kicad_sym").is_file():
            return d
    return None


class TestV020Phase2(unittest.TestCase):
    def test_contract_v2_pours_bom_nc_and_fab_scaffolding(self) -> None:
        contract = {
            "project": "v2_hs6_demo",
            "board": {"width_mm": 70.0, "height_mm": 50.0, "layers": 6},
            "fab": {
                "mode": "jlcpcb-6l-highspeed",
                "stackup": "jlc-6l-3313",
                "impedance": {"z0_ohm": 50, "zdiff_ohm": 90, "mode": "microstrip", "gap_mm": 0.15},
                "power_current_a": 3.5,
            },
            "netclasses": {
                "POWER": ["+3V3", "GND"],
                "USB_DIFF": ["USB_D_P", "USB_D_N"],
            },
            "pours": [
                {"net": "GND", "layer": "In1.Cu", "clearance_mm": 0.25, "priority": 1},
                {"net": "GND", "layer": "B.Cu"},
            ],
            "components": [
                {
                    "ref": "R1",
                    "value": "10k",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "lib_id": "Device:R",
                    "lcsc": "C17414",
                    "mpn": "0805W8F1002T5E",
                    "datasheet": "https://example.com/r.pdf",
                    "x_mm": 20.0,
                    "y_mm": 20.0,
                    "pins": {"1": "+3V3", "2": "GND"},
                }
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = tdir / "design.json"
            cpath.write_text(json.dumps(contract), encoding="utf-8")
            outputs = sk.scaffold_from_contract(cpath, out_dir=tdir / "out", no_kicad_lib=True)
            self.assertIn("pro", outputs)
            self.assertIn("dru", outputs)
            self.assertTrue(outputs["pro"].is_file())
            self.assertTrue(outputs["dru"].is_file())

            pcb_ast = _sexp.parse_sexp(outputs["pcb"].read_text(encoding="utf-8"))
            zones = [z for z in _sexp.find_all_sub(pcb_ast, "zone") if _sexp.find_sub(z, "keepout") is None]
            self.assertEqual(len(zones), 2)
            self.assertEqual(str(_sexp.find_sub(zones[0], "layer")[1]), "In1.Cu")
            self.assertEqual(str(_sexp.find_sub(zones[0], "net_name")[1]), "GND")

            fp = _sexp.find_sub(pcb_ast, "footprint")
            props = {str(p[1]): str(p[2]) for p in _sexp.find_all_sub(fp, "property")}
            self.assertEqual(props["LCSC"], "C17414")
            self.assertEqual(props["MPN"], "0805W8F1002T5E")
            self.assertEqual(props["Datasheet"], "https://example.com/r.pdf")

            pro_data = json.loads(outputs["pro"].read_text(encoding="utf-8"))
            cls_map = {c["name"]: c for c in pro_data["net_settings"]["classes"]}
            self.assertGreater(cls_map["POWER"]["track_width"], 0.35)
            self.assertIn("diff_pair_gap", cls_map["USB_DIFF"])

    def test_official_symbol_extends_pin_name_mapping_pwr_flag_and_multiunit_fallback(self) -> None:
        sym_dir = FIXTURES_DIR / "custom_symbols"
        fp_dir = FIXTURES_DIR / "custom_lib.pretty"
        contract = {
            "project": "sym_test",
            "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 2},
            "components": [
                {
                    "ref": "U1",
                    "value": "ChildReg_3V3",
                    "footprint": "custom_lib:CustomQFN_EP",
                    "lib_id": "TestLib:ChildReg_3V3",
                    "x_mm": 25.0,
                    "y_mm": 20.0,
                    # Uses symbol pin names ("VIN", "EN", "VOUT") AND pin numbers ("2", "EP")!
                    "pins": {"VIN": "+5V", "EN": "REG_EN", "2": "GND", "VOUT": "+3V3"},
                    "nc": ["EP"],
                },
                {
                    "ref": "U2",
                    "value": "DualOpAmp",
                    "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                    "lib_id": "TestLib:DualOpAmp",
                    "x_mm": 45.0,
                    "y_mm": 20.0,
                    "pins": {"1": "OUT_A", "2": "IN_N", "3": "REG_EN"},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = tdir / "sym_contract.json"
            cpath.write_text(json.dumps(contract), encoding="utf-8")
            outputs = sk.scaffold_from_contract(
                cpath,
                out_dir=tdir / "out",
                footprints_dirs=[fp_dir],
                symbols_dirs=[sym_dir],
                no_kicad_lib=False,
            )
            sch_ast = _sexp.parse_sexp(outputs["sch"].read_text(encoding="utf-8"))
            pcb_ast = _sexp.parse_sexp(outputs["pcb"].read_text(encoding="utf-8"))

            # Verify ChildReg_3V3 was flattened (no extends) & PWR_FLAG was auto-inserted for +5V/GND power_in
            lib_syms = _sexp.find_sub(sch_ast, "lib_symbols")
            lib_ids = [str(s[1]) for s in _sexp.find_all_sub(lib_syms, "symbol")]
            self.assertIn("TestLib:ChildReg_3V3", lib_ids)
            self.assertIn("power:PWR_FLAG", lib_ids)
            self.assertIn("TestLib:DualOpAmp", lib_ids)  # fallback generic box

            child_sym = next(s for s in _sexp.find_all_sub(lib_syms, "symbol") if str(s[1]) == "TestLib:ChildReg_3V3")
            self.assertIsNone(_sexp.find_sub(child_sym, "extends"))

            # Verify PWR_FLAG instances placed in schematic
            flg_refs = [
                str(_sexp.find_sub(inst, "property")[2])
                for inst in _sexp.find_all_sub(sch_ast, "symbol")
                if str(_sexp.find_sub(inst, "lib_id")[1]) == "power:PWR_FLAG"
            ]
            self.assertGreaterEqual(len(flg_refs), 2)

            # Verify symbol pin-name mapping ("VIN"->"1", "EN"->"A1", "VOUT"->"B1") propagated onto PCB pads!
            u1_fp = next(fp for fp in _sexp.find_all_sub(pcb_ast, "footprint") if any(p[1] == "Reference" and p[2] == "U1" for p in _sexp.find_all_sub(fp, "property")))
            pad_nets = {str(pad[1]): str(_sexp.find_sub(pad, "net")[2]) for pad in _sexp.find_all_sub(u1_fp, "pad") if _sexp.find_sub(pad, "net")}
            self.assertEqual(pad_nets["1"], "+5V")
            self.assertEqual(pad_nets["A1"], "REG_EN")
            self.assertEqual(pad_nets["B1"], "+3V3")
            self.assertEqual(pad_nets["2"], "GND")
            self.assertEqual(pad_nets["EP"], "")  # explicitly in nc

    def test_validate_deep_pin_to_pad_and_subcircuit_checks(self) -> None:
        fp_dir = FIXTURES_DIR / "custom_lib.pretty"
        sym_dir = FIXTURES_DIR / "custom_symbols"
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # 1. Hallucinated pin -> VAL-P2P-001 Error -> exit 1
            bad_p2p = tdir / "bad_p2p.json"
            bad_p2p.write_text(
                json.dumps(
                    {
                        "project": "bad_p2p",
                        "board": {"layers": 2},
                        "components": [
                            {
                                "ref": "U1",
                                "value": "QFN_PART",
                                "footprint": "custom_lib:CustomQFN_EP",
                                "lib_id": "Custom:QFN",
                                "pins": {"1": "+3V3", "2": "GND", "99": "BOGUS"},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res_err = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "scaffold_kicad.py"),
                    "--contract", str(bad_p2p),
                    "--validate", "--deep", "--json",
                    "--footprints-dir", str(fp_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_err.returncode, 1)
            err_data = json.loads(res_err.stdout)
            self.assertFalse(err_data["valid"])
            self.assertTrue(any(e["rule_id"] == "VAL-P2P-001" for e in err_data["deep"]["errors"]))

            # 2. Warnings only (unconnected EP, single-pin net, missing decoupling, I2C pull-up, crystal load cap, DIY fine-pitch)
            warn_contract = tdir / "warn_only.json"
            warn_contract.write_text(
                json.dumps(
                    {
                        "project": "warn_only",
                        "board": {"layers": 1},
                        "components": [
                            {
                                "ref": "U1",
                                "value": "TestReg",
                                "footprint": "custom_lib:CustomQFN_EP",
                                "lib_id": "TestLib:BaseReg",
                                "pins": {"VIN": "+3V3", "EN": "I2C_SDA", "2": "GND", "B1": "XTAL_IN"},
                            },
                            {
                                "ref": "Y1",
                                "value": "16MHz",
                                "footprint": "Resistor_SMD:R_0402_1005Metric",
                                "pins": {"1": "XTAL_IN", "2": "XTAL_OUT"},
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # Default --validate --deep exits 0 on warnings
            res_warn0 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "scaffold_kicad.py"),
                    "--contract", str(warn_contract),
                    "--validate", "--deep", "--json",
                    "--footprints-dir", str(fp_dir),
                    "--symbols-dir", str(sym_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_warn0.returncode, 0, msg=res_warn0.stdout + res_warn0.stderr)
            wdata = json.loads(res_warn0.stdout)
            warn_ids = {w["rule_id"] for w in wdata["deep"]["warnings"]}
            for expected_id in ("VAL-P2P-003", "VAL-CKT-001", "VAL-CKT-003", "VAL-CKT-004", "VAL-CKT-005", "VAL-CKT-006"):
                self.assertIn(expected_id, warn_ids, msg=f"Missing {expected_id} in {warn_ids}")

            # With --strict, warnings cause exit 1
            res_strict = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "scaffold_kicad.py"),
                    "--contract", str(warn_contract),
                    "--validate", "--deep", "--strict", "--json",
                    "--footprints-dir", str(fp_dir),
                    "--symbols-dir", str(sym_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_strict.returncode, 1)

            # 3. Clean design with nc + waivers passes --validate --deep --strict with exit 0
            clean_c = tdir / "clean_deep.json"
            clean_c.write_text(
                json.dumps(
                    {
                        "project": "clean_deep",
                        "board": {"layers": 2},
                        "components": [
                            {
                                "ref": "U1",
                                "value": "BaseReg",
                                "footprint": "custom_lib:CustomQFN_EP",
                                "lib_id": "TestLib:BaseReg",
                                "pins": {"VIN": "+3V3", "EN": "+3V3", "2": "GND", "VOUT": "+1V8"},
                                "nc": ["EP"],
                            },
                            {
                                "ref": "C1",
                                "value": "100nF",
                                "footprint": "custom_lib:CustomR_Asym",
                                "pins": {"1": "+3V3", "2": "GND"},
                            },
                            {
                                "ref": "R1",
                                "value": "1k",
                                "footprint": "custom_lib:CustomR_Asym",
                                "pins": {"1": "+1V8", "2": "GND"},
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res_clean = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "scaffold_kicad.py"),
                    "--contract", str(clean_c),
                    "--validate", "--deep", "--strict", "--json",
                    "--footprints-dir", str(fp_dir),
                    "--symbols-dir", str(sym_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_clean.returncode, 0, msg=res_clean.stdout + res_clean.stderr)

    def test_live_kicad_erc_and_drc_with_real_official_symbols_pwr_flag_and_pours(self) -> None:
        kicad_cli = _find_kicad_cli()
        sym_dir = _find_local_kicad_sym_dir()
        fp_dirs = sk.find_footprint_dirs()
        if not kicad_cli or not sym_dir or not fp_dirs:
            self.skipTest("Local KiCad CLI or official libraries not installed")

        contract = {
            "project": "live_sym_pours",
            "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 2},
            "fab": {"mode": "jlcpcb-2l", "stackup": "jlc-2l-1.6", "power_current_a": 2.0},
            "netclasses": {"POWER": ["+5V", "GND"]},
            "pours": [{"net": "GND", "layer": "B.Cu", "clearance_mm": 0.3}],
            "components": [
                {
                    "ref": "R1",
                    "value": "1k",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "lib_id": "Device:R",
                    "x_mm": 25.0,
                    "y_mm": 20.0,
                    "pins": {"1": "+5V", "2": "GND"},
                },
                {
                    "ref": "C1",
                    "value": "100nF",
                    "footprint": "Capacitor_SMD:C_0603_1608Metric",
                    "lib_id": "Device:C",
                    "x_mm": 35.0,
                    "y_mm": 20.0,
                    "pins": {"1": "+5V", "2": "GND"},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = tdir / "live.json"
            cpath.write_text(json.dumps(contract), encoding="utf-8")
            outputs = sk.scaffold_from_contract(
                cpath,
                out_dir=tdir / "out",
                footprints_dirs=fp_dirs,
                symbols_dirs=[sym_dir],
                no_kicad_lib=False,
            )
            erc_json = tdir / "erc.json"
            erc_proc = subprocess.run(
                [kicad_cli, "sch", "erc", "--format", "json", "--severity-error", "--exit-code-violations", "-o", str(erc_json), str(outputs["sch"])],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(erc_proc.returncode, 0, msg=f"ERC failed: {erc_proc.stdout}\n{erc_proc.stderr}")

            drc_json = tdir / "drc.json"
            drc_proc = subprocess.run(
                [kicad_cli, "pcb", "drc", "--format", "json", "--severity-error", "-o", str(drc_json), str(outputs["pcb"])],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn(drc_proc.returncode, (0, 5), msg=f"DRC failed: {drc_proc.stdout}\n{drc_proc.stderr}")
            drc_data = json.loads(drc_json.read_text(encoding="utf-8"))
            self.assertEqual(drc_data.get("violations", []), [])
            self.assertEqual(drc_data.get("schematic_parity", []), [])


if __name__ == "__main__":
    unittest.main()
