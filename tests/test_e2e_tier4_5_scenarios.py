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
# TIER 4 — REAL-WORLD APPLICATION SCENARIOS (5 Complete PCB Workloads)
# =============================================================================


class TestTier4RealWorldScenarios(unittest.TestCase):
    def test_t4_01_diy_water_wash_sensor_led_controller(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            proj = tdir / "diy_proj"
            res1 = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "t4_01_diy_water_wash.json"), "--out-dir", str(proj), "--no-kicad-lib"],
            )
            self.assertEqual(res1.returncode, 0, msg=res1.stdout + res1.stderr)
            pcb = proj / "diy_sensor_led_controller.kicad_pcb"
            sch = proj / "diy_sensor_led_controller.kicad_sch"

            init_by_ref = _fp_by_ref(_sexp.parse_sexp(pcb.read_text(encoding="utf-8")))
            init_jpwr_xy = _fp_at(init_by_ref["J_PWR"])[:2]
            init_h1_xy = _fp_at(init_by_ref["H1"])[:2]
            rect0 = [g for g in _sexp.find_all_sub(_sexp.parse_sexp(pcb.read_text(encoding="utf-8")), "gr_rect") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"][0]
            ox0, oy0 = _sexp.parse_xy(_sexp.find_sub(rect0, "start"))

            opt_json = tdir / "opt.json"
            res2 = _run_script(
                "optimize_placement.py",
                ["--pcb", str(pcb), "--mode", "zero-jumper", "--lock", "J_PWR,H1,H2,H3,H4", "--out-pcb", str(pcb), "--out-json", str(opt_json)],
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            bench = json.loads(opt_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)
            self.assertEqual(win["outline_violations"], 0)

            by_ref = _fp_by_ref(_sexp.parse_sexp(pcb.read_text(encoding="utf-8")))
            self.assertEqual(_fp_at(by_ref["J_PWR"])[:2], init_jpwr_xy)
            self.assertEqual(_fp_at(by_ref["H1"])[:2], init_h1_xy)
            self.assertAlmostEqual(init_jpwr_xy[0] - ox0, 12.0, places=4)
            self.assertAlmostEqual(init_jpwr_xy[1] - oy0, 15.0, places=4)
            self.assertAlmostEqual(init_h1_xy[0] - ox0, 5.0, places=4)
            self.assertAlmostEqual(init_h1_xy[1] - oy0, 5.0, places=4)

            # Route all nets cleanly on single-sided B.Cu + attach diy_water_wash.kicad_dru
            nids = _net_id_map(_sexp.parse_sexp(pcb.read_text(encoding="utf-8")))
            _route_board_nets(
                pcb,
                layers=["B.Cu"],
                step=0.25,
                clearance=0.62,
                pad_clearance=0.62,
                default_w=0.85,
                power_w=1.85,
                priority_nets=("V5_REG", "+5V", "GND"),
            )
            shutil.copy(RESOURCES_DIR / "diy_water_wash.kicad_dru", proj / "diy_sensor_led_controller.kicad_dru")

            exp = tdir / "exports"
            res3 = _run_script(
                "kicad_gate.py",
                ["--sch", str(sch), "--pcb", str(pcb), "--mode", "diy-water-wash", "--si-audit", "--report-dir", str(tdir / "rep"), "--export-dir", str(exp)],
            )
            self.assertEqual(res3.returncode, 0, msg=res3.stdout + res3.stderr)
            self.assertTrue((exp / "etch_mirror_B_Cu.pdf").is_file())
            self.assertTrue((exp / "diy_sensor_led_controller.step").is_file())
            self.assertTrue((exp / "diy_sensor_led_controller_schematic.pdf").is_file())
            self.assertTrue(list(exp.glob("*.drl")))

            # Negative variant: F.Cu trace fails diy-water-wash gate
            bad_pcb = proj / "bad_fcu.kicad_pcb"
            shutil.copy(pcb, bad_pcb)
            _inject_pcb_sexp(bad_pcb, [f'(arc (start {ox0 + 35} {oy0 + 52}) (mid {ox0 + 38} {oy0 + 54}) (end {ox0 + 41} {oy0 + 52}) (width 0.9) (layer "F.Cu") (net {nids["LED_A"]}))'])
            res_bad = _run_script("kicad_gate.py", ["--sch", str(sch), "--pcb", str(bad_pcb), "--mode", "diy-water-wash", "--report-dir", str(tdir / "rep_bad")])
            self.assertEqual(res_bad.returncode, 1)

    def test_t4_02_2layer_usb_spi_mcu_board(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            proj = tdir / "usb_proj"
            _run_script("scaffold_kicad.py", ["--contract", str(FIXTURES_DIR / "t4_02_usb_spi_mcu.json"), "--out-dir", str(proj), "--no-kicad-lib"])
            pcb = proj / "usb_spi_mcu_2l.kicad_pcb"
            sch = proj / "usb_spi_mcu_2l.kicad_sch"

            res_imp = _run_script("calc_impedance.py", ["--stackup", "jlc-2l-1.6", "--zdiff", "90", "--current-a", "1.5", "--emit-dru", str(proj / "usb_spi_mcu_2l.kicad_dru"), "--json"])
            self.assertEqual(res_imp.returncode, 0, msg=res_imp.stderr)
            imp_data = json.loads(res_imp.stdout)
            self.assertGreaterEqual(imp_data["ipc2221_power"]["external_width_mm"], 0.127)

            opt_json = tdir / "opt.json"
            res_opt = _run_script(
                "optimize_placement.py",
                ["--pcb", str(pcb), "--mode", "balanced", "--lock", "J1,H1,H2", "--out-pcb", str(pcb), "--out-json", str(opt_json)],
            )
            self.assertEqual(res_opt.returncode, 0, msg=res_opt.stdout + res_opt.stderr)
            bench = json.loads(opt_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)

            _route_board_nets(
                pcb,
                layers=["F.Cu", "B.Cu"],
                step=0.25,
                clearance=0.25,
                pad_clearance=0.18,
                default_w=0.25,
                power_w=0.35,
                hs_w=0.25,
                diff_groups=[["USB_D_P", "USB_D_N"]],
                priority_nets=("USB_D_P", "USB_D_N"),
            )

            rep = tdir / "rep"
            exp = tdir / "exp"
            res_gate = _run_script(
                "kicad_gate.py",
                ["--sch", str(sch), "--pcb", str(pcb), "--mode", "jlcpcb-2l", "--si-audit", "--si-strict", "--report-dir", str(rep), "--export-dir", str(exp)],
            )
            self.assertEqual(res_gate.returncode, 0, msg=res_gate.stdout + res_gate.stderr)
            audit = json.loads((rep / "si_emc_audit.json").read_text(encoding="utf-8"))
            for key in ("acute_or_90deg_bends", "diff_pair_skew_warnings", "missing_return_vias", "far_decoupling_caps", "keepout_intrusions"):
                self.assertEqual(audit["summary"][key], 0)
            self.assertTrue((exp / "usb_spi_mcu_2l_cpl.csv").is_file())
            self.assertTrue((exp / "usb_spi_mcu_2l_bom.csv").is_file())

    def test_t4_03_4layer_high_speed_rf_cpwg_and_ethernet(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            imp = json.loads(
                _run_script(
                    "calc_impedance.py",
                    ["--stackup", "jlc-4l-3313", "--mode", "cpwg", "--coplanar-gap-mm", "0.2", "--solder-mask-thickness-mm", "0.025", "--z0", "50", "--zdiff", "100", "--json"],
                ).stdout
            )
            w_rf = imp["single_ended"]["width_mm"]
            self.assertTrue(0.10 <= w_rf <= 0.25)

            proj = tdir / "rf_proj"
            _run_script("scaffold_kicad.py", ["--contract", str(FIXTURES_DIR / "t4_03_rf_eth_4layer.json"), "--out-dir", str(proj), "--no-kicad-lib"])
            pcb = proj / "rf_eth_4layer.kicad_pcb"
            sch = proj / "rf_eth_4layer.kicad_sch"
            shutil.copy(RESOURCES_DIR / "high_speed_4layer.kicad_dru", proj / "rf_eth_4layer.kicad_dru")

            pcb_ast_rf = _sexp.parse_sexp(pcb.read_text(encoding="utf-8"))
            nids = _net_id_map(pcb_ast_rf)
            rf_rect = [g for g in _sexp.find_all_sub(pcb_ast_rf, "gr_rect") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"][0]
            rf_ox, rf_oy = _sexp.parse_xy(_sexp.find_sub(rf_rect, "start"))
            # Route all nets outside RF_KEEPOUT [ox+75,oy+0,ox+90,oy+20] with matched ETH_DIFF length & GND return vias
            _route_board_nets(
                pcb,
                layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
                step=0.25,
                clearance=0.62,
                default_w=0.25,
                power_w=0.25,
                hs_w=max(w_rf, 0.20),
                diff_groups=[["ETH_TX_P", "ETH_TX_N", "ETH_RX_P", "ETH_RX_N"]],
                keepout_rect=(rf_ox + 75.0, rf_oy + 0.0, rf_ox + 90.0, rf_oy + 20.0),
                priority_nets=("ETH_TX_P", "ETH_TX_N", "ETH_RX_P", "ETH_RX_N", "RF_ANT"),
                allow_clr_retry=False,
            )
            exp = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                ["--sch", str(sch), "--pcb", str(pcb), "--mode", "jlcpcb-4l-highspeed", "--si-strict", "--report-dir", str(tdir / "rep"), "--export-dir", str(exp)],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue((exp / "rf_eth_4layer_cpl.csv").is_file())

            # Negative check: intruding RF_KEEPOUT fails both audit_si_emc and kicad-cli DRC
            bad_pcb = proj / "rf_ko_hit.kicad_pcb"
            shutil.copy(pcb, bad_pcb)
            _inject_pcb_sexp(bad_pcb, [f'(segment (start {rf_ox + 78} {rf_oy + 5}) (end {rf_ox + 85} {rf_oy + 15}) (width {w_rf}) (layer "F.Cu") (net {nids["RF_ANT"]}))'])
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(bad_pcb), "--keepout", f"{rf_ox + 75},{rf_oy},{rf_ox + 90},{rf_oy + 20}", "--strict"]).returncode, 1)
            shutil.copy(RESOURCES_DIR / "high_speed_4layer.kicad_dru", proj / "rf_ko_hit.kicad_dru")
            drc_bad = tdir / "drc_ko.json"
            p_drc = subprocess.run([_find_kicad_cli(), "pcb", "drc", "--format", "json", "--exit-code-violations", "-o", str(drc_bad), str(bad_pcb)], capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(p_drc.returncode, 5)

    def test_t4_04_24v_bldc_motor_driver_and_bulk_cap_exclusion(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            imp = json.loads(_run_script("calc_impedance.py", ["--current-a", "5.0", "--temp-rise-c", "20", "--copper-oz", "1.0", "--json"]).stdout)
            self.assertGreaterEqual(imp["ipc2221_power"]["external_width_mm"], 1.5)

            # Verify power_motor_emc.kicad_dru AST uses native LIBEVAL globs
            dru_text = (RESOURCES_DIR / "power_motor_emc.kicad_dru").read_text(encoding="utf-8")
            self.assertEqual(_sexp.parse_sexp_all(dru_text)[0], ["version", "1"])
            self.assertIn("A.NetName == 'MOTOR*'", dru_text)
            self.assertIn("A.NetName == 'SW*'", dru_text)
            self.assertNotIn(".matches(", dru_text)

            proj = tdir / "motor_proj"
            _run_script("scaffold_kicad.py", ["--contract", str(FIXTURES_DIR / "t4_04_motor_smps_24v.json"), "--out-dir", str(proj), "--no-kicad-lib"])
            pcb = proj / "bldc_motor_driver_24v.kicad_pcb"
            sch = proj / "bldc_motor_driver_24v.kicad_sch"

            res_opt = _run_script(
                "optimize_placement.py",
                ["--pcb", str(pcb), "--mode", "balanced", "--lock", "J_VM,H1,H2", "--out-pcb", str(pcb)],
            )
            self.assertEqual(res_opt.returncode, 0, msg=res_opt.stdout + res_opt.stderr)
            _route_board_nets(pcb, layers=["F.Cu", "B.Cu"], step=0.25, clearance=0.22, pad_clearance=0.20, default_w=0.22, power_w=0.35)

            # C3 (470uF) and C4 (22uF) are bulk (>= 4.7uF) and excluded even if placed > 15mm away
            res_aud = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--strict"])
            self.assertEqual(res_aud.returncode, 0, msg=res_aud.stdout + res_aud.stderr)

            exp = tdir / "exp"
            rep = tdir / "rep"
            res_gate = _run_script(
                "kicad_gate.py",
                ["--sch", str(sch), "--pcb", str(pcb), "--mode", "power-motor-emc", "--si-strict", "--report-dir", str(rep), "--export-dir", str(exp)],
            )
            self.assertEqual(res_gate.returncode, 0, msg=res_gate.stdout + res_gate.stderr)
            self.assertTrue((rep / "si_emc_audit.json").is_file())
            self.assertTrue((exp / "bldc_motor_driver_24v_cpl.csv").is_file())
            self.assertTrue((exp / "bldc_motor_driver_24v_bom.csv").is_file())

            # Glob-adapted DRU live kicad-cli DRC verification (LIBEVAL-compatible == 'SW*' / 'MOTOR*')
            motor_ast = _sexp.parse_sexp(pcb.read_text(encoding="utf-8"))
            nids = _net_id_map(motor_ast)
            m_rect = [g for g in _sexp.find_all_sub(motor_ast, "gr_rect") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"][0]
            m_ox, m_oy = _sexp.parse_xy(_sexp.find_sub(m_rect, "start"))
            if "SW_BUCK" in nids and "+3V3" in nids:
                glob_pcb = proj / "glob_neg.kicad_pcb"
                shutil.copy(pcb, glob_pcb)
                shutil.copy(proj / "bldc_motor_driver_24v.kicad_pro", proj / "glob_neg.kicad_pro")
                (proj / "glob_neg.kicad_dru").write_text(dru_text, encoding="utf-8")
                _inject_pcb_sexp(glob_pcb, [
                    f'(segment (start {m_ox + 10} {m_oy + 52}) (end {m_ox + 20} {m_oy + 52}) (width 0.25) (layer "F.Cu") (net {nids["SW_BUCK"]}))',
                    f'(segment (start {m_ox + 10} {m_oy + 52.4}) (end {m_ox + 20} {m_oy + 52.4}) (width 0.25) (layer "F.Cu") (net {nids["+3V3"]}))',
                ])
                drc_glob = tdir / "drc_glob.json"
                p_glob = subprocess.run(
                    [_find_kicad_cli(), "pcb", "drc", "--format", "json", "--exit-code-violations", "-o", str(drc_glob), str(glob_pcb)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_glob.returncode, 5)
                v_descs = " | ".join(v.get("description", "") for v in json.loads(drc_glob.read_text(encoding="utf-8")).get("violations", []))
                self.assertIn("Motor/SMPS", v_descs)

    def test_t4_05_dense_dual_sided_smd_placement_and_full_smt_gate(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            proj = tdir / "wear_proj"
            res1 = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "t4_05_dual_sided_wearable.json"), "--out-dir", str(proj), "--no-kicad-lib"],
            )
            self.assertEqual(res1.returncode, 0, msg=res1.stdout + res1.stderr)
            pcb = proj / "dual_sided_wearable.kicad_pcb"
            sch = proj / "dual_sided_wearable.kicad_sch"

            # Verify initial B.Cu mirroring & DNP attribute on C5
            wear_ast = _sexp.parse_sexp(pcb.read_text(encoding="utf-8"))
            init_by_ref = _fp_by_ref(wear_ast)
            edge_pts: list[tuple[float, float]] = []
            for g in wear_ast:
                if not (isinstance(g, list) and g and g[0] in ("gr_rect", "gr_line", "gr_arc", "gr_poly")):
                    continue
                lyr = _sexp.find_sub(g, "layer")
                if not (lyr and len(lyr) > 1 and str(lyr[1]) == "Edge.Cuts"):
                    continue
                for tag in ("start", "mid", "end"):
                    sub = _sexp.find_sub(g, tag)
                    if sub is not None:
                        edge_pts.append(_sexp.parse_xy(sub))
                pts = _sexp.find_sub(g, "pts")
                if pts is not None:
                    for xy in _sexp.find_all_sub(pts, "xy"):
                        edge_pts.append(_sexp.parse_xy(xy))
            w_ox = min(p[0] for p in edge_pts)
            w_oy = min(p[1] for p in edge_pts)
            init_j1_xy = _fp_at(init_by_ref["J1"])[:2]
            init_h1_xy = _fp_at(init_by_ref["H1"])[:2]
            self.assertEqual(_sexp.find_sub(init_by_ref["C1"], "layer"), ["layer", "B.Cu"])
            self.assertEqual(_sexp.find_sub(init_by_ref["C5"], "attr"), ["attr", "smd", "dnp"])

            opt_pcb = proj / "dual_sided_wearable_opt.kicad_pcb"
            opt_json = tdir / "opt.json"
            res2 = _run_script(
                "optimize_placement.py",
                ["--pcb", str(pcb), "--mode", "compact", "--lock", "J1,H1,H2", "--out-pcb", str(opt_pcb), "--out-json", str(opt_json)],
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            bench = json.loads(opt_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)
            self.assertEqual(win["outline_violations"], 0)

            opt_by_ref = _fp_by_ref(_sexp.parse_sexp(opt_pcb.read_text(encoding="utf-8")))
            self.assertEqual(_fp_at(opt_by_ref["J1"])[:2], init_j1_xy)
            self.assertEqual(_fp_at(opt_by_ref["H1"])[:2], init_h1_xy)
            self.assertAlmostEqual(init_j1_xy[0] - w_ox, 8.0, places=4)
            self.assertAlmostEqual(init_j1_xy[1] - w_oy, 15.0, places=4)
            self.assertAlmostEqual(init_h1_xy[0] - w_ox, 4.0, places=4)
            self.assertAlmostEqual(init_h1_xy[1] - w_oy, 4.0, places=4)
            self.assertEqual(_sexp.find_sub(opt_by_ref["C5"], "attr"), ["attr", "smd", "dnp"])

            # Gate on optimized PCB (overwrite original pcb path so schematic parity matches project name cleanly)
            shutil.copy(opt_pcb, pcb)
            _route_board_nets(pcb, layers=["F.Cu", "B.Cu"], step=0.25, clearance=0.20, pad_clearance=0.16, default_w=0.20, power_w=0.22)
            exp = tdir / "exp"
            rep = tdir / "rep"
            res3 = _run_script(
                "kicad_gate.py",
                ["--sch", str(sch), "--pcb", str(pcb), "--mode", "jlcpcb-2l", "--si-audit", "--report-dir", str(rep), "--export-dir", str(exp)],
            )
            self.assertEqual(res3.returncode, 0, msg=res3.stdout + res3.stderr)
            cpl_text = (exp / "dual_sided_wearable_cpl.csv").read_text(encoding="utf-8")
            self.assertIn("top", cpl_text)
            self.assertIn("bottom", cpl_text)
            self.assertTrue((exp / "dual_sided_wearable_bom.csv").is_file())
            self.assertTrue(list((exp / "gerbers").glob("*.g*")))
            self.assertTrue((exp / "dual_sided_wearable.step").is_file())
            self.assertTrue((exp / "dual_sided_wearable_schematic.pdf").is_file())


class TestTier5E2EAdversarial(unittest.TestCase):
    def test_t5_01_cli_out_pcb_rotates_asymmetric_pad_cleanly_under_kicad_drc(self) -> None:
        kicad_cli = _find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "asym_e2e.kicad_pcb"
            # Constrain R1 inside a tight 5.0 x 6.0mm board between locked J1 and J2 so R1 MUST rotate from 90 to 0/180
            # (at rot=90/270 its 4.4mm X-span cannot fit without overlapping J1/J2 or violating Edge.Cuts).
            pcb.write_text(
                '(kicad_pcb (version 20240108) (generator "t5_e2e")\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG_A") (net 2 "SIG_B") (net 3 "SIG_C")\n'
                '  (gr_rect (start 17.5 12.0) (end 22.5 18.0) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (footprint "Test:AsymBar" (layer "F.Cu") (at 20 15 90)\n'
                '    (property "Reference" "R1" (at 0 -3 90) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (fp_rect (start -0.4 -2.2) (end 0.4 2.2) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 0 0 90) (size 0.5 4.0) (layers "F.Cu" "F.Mask") (net 1 "SIG_A"))\n'
                '  )\n'
                '  (footprint "Test:Probe" (layer "F.Cu") (at 18.5 15 0) (locked yes)\n'
                '    (property "Reference" "J1" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (fp_rect (start -0.4 -2.5) (end 0.4 2.5) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 0 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 2 "SIG_B"))\n'
                '  )\n'
                '  (footprint "Test:Probe" (layer "F.Cu") (at 21.5 15 0) (locked yes)\n'
                '    (property "Reference" "J2" (at 0 -1 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))\n'
                '    (fp_rect (start -0.4 -2.5) (end 0.4 2.5) (stroke (width 0.05)) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at 0 0 0) (size 0.4 0.4) (layers "F.Cu" "F.Mask") (net 3 "SIG_C"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            out_pcb = tdir / "asym_e2e_opt.kicad_pcb"
            out_json = tdir / "asym_e2e.json"
            res = _run_script(
                "optimize_placement.py",
                ["--pcb", str(pcb), "--mode", "balanced", "--seed", "42", "--out-pcb", str(out_pcb), "--out-json", str(out_json)],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)
            self.assertEqual(win["outline_violations"], 0)

            opt_ast = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))
            r1_fp = _fp_by_ref(opt_ast)["R1"]
            r1_at = _sexp.find_sub(r1_fp, "at")
            self.assertGreaterEqual(len(r1_at), 4)
            r1_rot = round(float(r1_at[3]) % 360.0, 4)
            self.assertNotAlmostEqual(r1_rot, 90.0, places=3)
            self.assertIn(r1_rot, (0.0, 180.0))

            r1_pad_at = _sexp.find_sub(_sexp.find_sub(r1_fp, "pad"), "at")
            self.assertGreaterEqual(len(r1_pad_at), 4)
            pad_rot = round(float(r1_pad_at[3]) % 360.0, 4)
            self.assertEqual(pad_rot, r1_rot)

            drc_json = tdir / "drc.json"
            drc_proc = subprocess.run(
                [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(out_pcb)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn(drc_proc.returncode, (0, 5), msg=drc_proc.stderr)
            vtypes = [v.get("type") for v in json.loads(drc_json.read_text(encoding="utf-8")).get("violations", [])]
            self.assertNotIn("shorting_items", vtypes)
            self.assertNotIn("solder_mask_bridge", vtypes)

if __name__ == "__main__":
    unittest.main()
