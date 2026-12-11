#!/usr/bin/env python3
"""Modular E2E tests split from the 4-tier E2E regression suite."""

from __future__ import annotations

import csv
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests._e2e_helpers import (  # noqa: E402, F401
    CANONICAL_NETCLASSES,
    FIXTURES_DIR,
    LEGACY_FORBIDDEN_NETCLASSES,
    REFERENCES_DIR,
    RESOURCES_DIR,
    SCRIPTS_DIR,
    UUID4_RE,
    _collect_uuids,
    _extract_netclasses_from_dru,
    _find_kicad_cli,
    _find_local_kicad_fp_dir,
    _fp_at,
    _fp_by_ref,
    _inject_pcb_sexp,
    _minimal_clean_contract,
    _net_id_map,
    _route_board_nets,
    _run_script,
    _sexp,
    _write_json,
    calc_impedance,
    kicad_gate,
    optimize_placement,
    scaffold_kicad,
)



# =============================================================================
# TIER 3 — CROSS-FEATURE PAIRWISE WORKFLOWS (10 Multi-Script Pipelines)
# =============================================================================


class TestTier3PairwiseWorkflows(unittest.TestCase):
    def test_t3_01_scaffold_to_sexp_to_optimize_out_pcb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            res_sc = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "t4_02_usb_spi_mcu.json"), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"],
            )
            self.assertEqual(res_sc.returncode, 0, msg=res_sc.stdout + res_sc.stderr)
            src_pcb = tdir / "proj" / "usb_spi_mcu_2l.kicad_pcb"
            orig_ast = _sexp.parse_sexp(src_pcb.read_text(encoding="utf-8"))
            orig_uuids = set(_collect_uuids(orig_ast))

            opt_pcb = tdir / "proj" / "opt.kicad_pcb"
            res_opt = _run_script("optimize_placement.py", ["--pcb", str(src_pcb), "--mode", "compact", "--out-pcb", str(opt_pcb)])
            self.assertEqual(res_opt.returncode, 0, msg=res_opt.stdout + res_opt.stderr)
            opt_ast = _sexp.parse_sexp(opt_pcb.read_text(encoding="utf-8"))
            self.assertEqual(_sexp.find_all_sub(opt_ast, "net"), _sexp.find_all_sub(orig_ast, "net"))
            self.assertEqual(_sexp.find_all_sub(opt_ast, "gr_rect"), _sexp.find_all_sub(orig_ast, "gr_rect"))
            self.assertEqual(set(_collect_uuids(opt_ast)), orig_uuids)

    def test_t3_02_poly_two_sided_scaffold_to_optimize_courtyard_out_pcb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "t4_05_dual_sided_wearable.json"), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"],
            )
            src_pcb = tdir / "proj" / "dual_sided_wearable.kicad_pcb"
            opt_pcb = tdir / "proj" / "opt.kicad_pcb"
            opt_json = tdir / "proj" / "bench.json"
            res_opt = _run_script(
                "optimize_placement.py",
                ["--pcb", str(src_pcb), "--mode", "compact", "--lock", "J1,H1,H2", "--out-pcb", str(opt_pcb), "--out-json", str(opt_json)],
            )
            self.assertEqual(res_opt.returncode, 0, msg=res_opt.stdout + res_opt.stderr)
            bench = json.loads(opt_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)
            self.assertEqual(win["outline_violations"], 0)

    def test_t3_03_scaffold_keepout_and_caps_to_audit_si_emc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = {
                "project": "ko_cap_audit",
                "board": {"width_mm": 80, "height_mm": 60, "layers": 2},
                "netclasses": {"POWER": ["+3V3", "GND"], "USB_DIFF": ["USB_D_P", "USB_D_N"]},
                "components": [
                    {"ref": "U1", "value": "MCU", "footprint": "Package_SO:SOIC-8", "x_mm": 30, "y_mm": 30, "pins": {"1": "+3V3", "2": "GND", "3": "USB_D_P", "4": "USB_D_N"}},
                    {"ref": "C1", "value": "100nF", "footprint": "Capacitor_SMD:C_0603", "x_mm": 24, "y_mm": 30, "pins": {"1": "+3V3", "2": "GND"}},
                    {"ref": "C2", "value": "470uF", "footprint": "Capacitor_SMD:C_1206", "x_mm": 10, "y_mm": 10, "pins": {"1": "+3V3", "2": "GND"}},
                ],
                "keepouts": [[60, 0, 80, 20]],
            }
            cpath = _write_json(tdir / "c.json", contract)
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            pcb = tdir / "proj" / "ko_cap_audit.kicad_pcb"
            nids = _net_id_map(_sexp.parse_sexp(pcb.read_text(encoding="utf-8")))
            _inject_pcb_sexp(pcb, [
                f'(segment (start 32 30) (end 42 30) (width 0.2) (layer "F.Cu") (net {nids["USB_D_P"]}))',
                f'(segment (start 32 32) (end 42 32) (width 0.2) (layer "F.Cu") (net {nids["USB_D_N"]}))',
            ])
            res = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--keepout", "60,0,80,20", "--max-cap-dist-mm", "10.0", "--strict"])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_t3_04_calc_impedance_emit_dru_and_scaffold_netclass_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(
                tdir / "c.json",
                _minimal_clean_contract(project="parity", layers=4, netclasses={"RF_50": ["RF_ANT"], "DIFF_PAIR": ["LVDS_P", "LVDS_N"], "POWER": ["GND", "+3V3"]}),
            )
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            dru_path = tdir / "proj" / "parity.kicad_dru"
            res_imp = _run_script("calc_impedance.py", ["--mode", "cpwg", "--emit-dru", str(dru_path)])
            self.assertEqual(res_imp.returncode, 0, msg=res_imp.stderr)

            pro_data = json.loads((tdir / "proj" / "parity.kicad_pro").read_text(encoding="utf-8"))
            pro_classes = {c["name"] for c in pro_data["net_settings"]["classes"]}
            dru_classes = _extract_netclasses_from_dru(dru_path.read_text(encoding="utf-8"))
            self.assertTrue(dru_classes.issubset(pro_classes))
            self.assertEqual(dru_classes, {"RF_50", "DIFF_PAIR", "POWER"})

    def test_t3_05_single_sided_scaffold_to_diy_gate_pass_and_f_cu_arc_fail(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "c.json", _minimal_clean_contract(project="t3_diy", layers=1, layer="B.Cu"))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            pcb = tdir / "proj" / "t3_diy.kicad_pcb"
            sch = tdir / "proj" / "t3_diy.kicad_sch"
            _route_board_nets(pcb, layers=["B.Cu"], step=0.25, clearance=0.62, default_w=0.85, power_w=1.85)

            exp = tdir / "exp"
            res_ok = _run_script("kicad_gate.py", ["--sch", str(sch), "--pcb", str(pcb), "--mode", "diy-water-wash", "--report-dir", str(tdir / "rep"), "--export-dir", str(exp)])
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)
            self.assertTrue((exp / "etch_mirror_B_Cu.pdf").is_file())

            # Connect F.Cu arc to J1 THT pad 1 (using actual sheet-centered coord) so KiCad DRC has 0 unconn and diy-water-wash fails on F.Cu arc
            pcb_ast_35 = _sexp.parse_sexp(pcb.read_text(encoding="utf-8"))
            nids_35 = _net_id_map(pcb_ast_35)
            from scripts._routing.common import extract_routing_context as _erc_35
            j1_pad1 = next(p for p in _erc_35(pcb_ast_35)["pads"] if p["ref"] == "J1" and p["num"] == "1")
            jx, jy = j1_pad1["x_mm"], j1_pad1["y_mm"]
            _inject_pcb_sexp(pcb, [f'(arc (start {jx} {jy}) (mid {jx + 2.0} {jy + 2.0}) (end {jx + 4.0} {jy}) (width 0.9) (layer "F.Cu") (net {nids_35["+3V3"]}))'])
            res_fail = _run_script("kicad_gate.py", ["--sch", str(sch), "--pcb", str(pcb), "--mode", "diy-water-wash", "--report-dir", str(tdir / "rep2")])
            self.assertEqual(res_fail.returncode, 1)
            self.assertIn("arc", res_fail.stdout.lower())

    def test_t3_06_2l_smt_scaffold_to_jlcpcb_2l_gate_exports(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = {
                "project": "t3_smt2l",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 2},
                "netclasses": {"POWER": ["+3V3", "GND"]},
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805", "x_mm": 20, "y_mm": 20, "layer": "F.Cu", "pins": {"1": "+3V3", "2": "GND"}},
                    {"ref": "C1", "value": "100nF", "footprint": "Capacitor_SMD:C_0603", "x_mm": 40, "y_mm": 20, "layer": "B.Cu", "pins": {"1": "+3V3", "2": "GND"}},
                ],
            }
            cpath = _write_json(tdir / "c.json", contract)
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            _route_board_nets(tdir / "proj" / "t3_smt2l.kicad_pcb", layers=["F.Cu", "B.Cu"])
            exp = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "t3_smt2l.kicad_sch"),
                    "--pcb", str(tdir / "proj" / "t3_smt2l.kicad_pcb"),
                    "--mode", "jlcpcb-2l",
                    "--report-dir", str(tdir / "rep"),
                    "--export-dir", str(exp),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            cpl = (exp / "t3_smt2l_cpl.csv").read_text(encoding="utf-8")
            self.assertIn("top", cpl)
            self.assertIn("bottom", cpl)
            self.assertIn("R1", (exp / "t3_smt2l_bom.csv").read_text(encoding="utf-8"))

    def test_t3_07_hs_4l_with_dru_and_si_strict_gate(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            _run_script("scaffold_kicad.py", ["--contract", str(FIXTURES_DIR / "t4_03_rf_eth_4layer.json"), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            _route_board_nets(
                tdir / "proj" / "rf_eth_4layer.kicad_pcb",
                layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
                step=0.25,
                clearance=0.62,
                default_w=0.25,
                power_w=0.25,
                hs_w=0.20,
                diff_groups=[["ETH_TX_P", "ETH_TX_N", "ETH_RX_P", "ETH_RX_N"]],
                keepout_rect=(75.0, 0.0, 90.0, 20.0),
                priority_nets=("ETH_TX_P", "ETH_TX_N", "ETH_RX_P", "ETH_RX_N", "RF_ANT"),
                allow_clr_retry=False,
            )
            shutil.copy(RESOURCES_DIR / "high_speed_4layer.kicad_dru", tdir / "proj" / "rf_eth_4layer.kicad_dru")
            exp = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "rf_eth_4layer.kicad_sch"),
                    "--pcb", str(tdir / "proj" / "rf_eth_4layer.kicad_pcb"),
                    "--mode", "jlcpcb-4l-highspeed",
                    "--si-strict",
                    "--report-dir", str(tdir / "rep"),
                    "--export-dir", str(exp),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue((tdir / "rep" / "si_emc_audit.json").is_file())
            self.assertTrue((exp / "rf_eth_4layer_cpl.csv").is_file())

    def test_t3_08_calc_impedance_width_routed_diff_pair_arc_via_to_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            imp = json.loads(_run_script("calc_impedance.py", ["--stackup", "jlc-4l-3313", "--mode", "microstrip", "--zdiff", "90", "--json"]).stdout)
            w = imp["differential_pair"]["width_mm"]
            pcb = tdir / "diff_arc_via.kicad_pcb"
            # P: 10mm seg + quarter-circle R=2mm (3.141593mm) + F.Cu->B.Cu via (1.6mm)
            # N: 13.141593mm seg + F.Cu->B.Cu via (1.6mm)
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 1 "GND") (net 2 "USB_D_P") (net 3 "USB_D_N")\n'
                f'  (segment (start 0 10) (end 10 10) (width {w}) (layer "F.Cu") (net 2))\n'
                f'  (arc (start 10 10) (mid 11.414214 10.585786) (end 12 12) (width {w}) (layer "F.Cu") (net 2))\n'
                '  (via (at 12 12) (layers "F.Cu" "B.Cu") (net 2))\n'
                f'  (segment (start 0 15) (end 13.141593 15) (width {w}) (layer "F.Cu") (net 3))\n'
                '  (via (at 13.141593 15) (layers "F.Cu" "B.Cu") (net 3))\n'
                '  (via (at 12 13) (layers "F.Cu" "B.Cu") (net 1))\n'
                '  (via (at 13.2 16) (layers "F.Cu" "B.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            res = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--strict"])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_t3_09_optimize_placement_pulls_far_cap_to_pass_audit_si_emc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "far_cap.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 0 "") (net 1 "GND") (net 2 "+3V3")\n'
                '  (gr_rect (start 0 0) (end 100 80) (layer "Edge.Cuts"))\n'
                '  (footprint "Package_QFP:IC" (layer "F.Cu") (at 20 20 0)\n'
                '    (property "Reference" "U1") (property "Value" "MCU")\n'
                '    (fp_rect (start -3 -3) (end 3 3) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at -1 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "+3V3"))\n'
                '    (pad "2" smd rect (at 1 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at 85 70 0)\n'
                '    (property "Reference" "C1") (property "Value" "100nF")\n'
                '    (fp_rect (start -1.5 -1.0) (end 1.5 1.0) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "+3V3"))\n'
                '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb), "--strict-warnings"]).returncode, 1)
            opt_pcb = tdir / "pulled.kicad_pcb"
            res_opt = _run_script("optimize_placement.py", ["--pcb", str(pcb), "--mode", "compact", "--lock", "U1", "--out-pcb", str(opt_pcb)])
            self.assertEqual(res_opt.returncode, 0, msg=res_opt.stdout + res_opt.stderr)
            res_aud = _run_script("audit_si_emc.py", ["--pcb", str(opt_pcb), "--strict-warnings"])
            self.assertEqual(res_aud.returncode, 0, msg=res_aud.stdout + res_aud.stderr)

    def test_t3_10_full_4_stage_pipeline_impedance_scaffold_optimize_gate(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            proj_dir = tdir / "proj"
            cpath = _write_json(tdir / "c.json", _minimal_clean_contract(project="four_stage", layers=2))
            # Stage 2: Scaffold
            res2 = _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(proj_dir), "--no-kicad-lib"])
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            # Stage 1: Impedance + DRU alongside PCB
            dru_path = proj_dir / "four_stage.kicad_dru"
            res1 = _run_script("calc_impedance.py", ["--stackup", "jlc-2l-1.6", "--current-a", "2.0", "--emit-dru", str(dru_path)])
            self.assertEqual(res1.returncode, 0, msg=res1.stderr)
            # Stage 2b: Optimize placement in-place
            pcb_path = proj_dir / "four_stage.kicad_pcb"
            res3 = _run_script("optimize_placement.py", ["--pcb", str(pcb_path), "--mode", "balanced", "--lock", "J1", "--out-pcb", str(pcb_path)])
            self.assertEqual(res3.returncode, 0, msg=res3.stdout + res3.stderr)
            _route_board_nets(pcb_path, layers=["F.Cu", "B.Cu"], clearance=0.35, default_w=0.25, power_w=0.60)
            # Stage 4: Gate + SI Audit + Exports
            exp_dir = tdir / "exports"
            rep_dir = tdir / "reports"
            res4 = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(proj_dir / "four_stage.kicad_sch"),
                    "--pcb", str(pcb_path),
                    "--mode", "jlcpcb-2l",
                    "--si-strict",
                    "--report-dir", str(rep_dir),
                    "--export-dir", str(exp_dir),
                ],
            )
            self.assertEqual(res4.returncode, 0, msg=res4.stdout + res4.stderr)
            self.assertTrue((rep_dir / "si_emc_audit.json").is_file())
            self.assertTrue((exp_dir / "four_stage_cpl.csv").is_file())
            self.assertTrue((exp_dir / "four_stage_bom.csv").is_file())

if __name__ == "__main__":
    unittest.main()
