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
# TIER 1 — FEATURE COVERAGE (45 Happy-Path Tests: 5 per Feature F1–F9)
# =============================================================================


class TestTier1F1SexpCore(unittest.TestCase):
    def test_t1_f1_01_kicad_pcb_parse_and_lossless_roundtrip(self) -> None:
        pcb_text = (FIXTURES_DIR / "golden_clean_hs_4l.kicad_pcb").read_text(encoding="utf-8")
        ast1 = _sexp.parse_sexp(pcb_text)
        dumped = _sexp.dump_sexp(ast1)
        ast2 = _sexp.parse_sexp(dumped)
        self.assertEqual(ast2, ast1)
        nets = _sexp.find_all_sub(ast2, "net")
        self.assertIsInstance(nets[0][2], _sexp.QuotedStr)
        self.assertEqual(nets[0][2], "")
        self.assertIn('(net 0 "")', dumped)

    def test_t1_f1_02_multi_form_kicad_dru_parse_and_dump_all(self) -> None:
        dru_text = (RESOURCES_DIR / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8")
        forms = _sexp.parse_sexp_all(dru_text)
        self.assertEqual(forms[0], ["version", "1"])
        self.assertGreaterEqual(len(forms), 7)
        dumped = _sexp.dump_sexp_all(forms)
        self.assertEqual(_sexp.parse_sexp_all(dumped), forms)

    def test_t1_f1_03_tree_query_helpers_find_sub_all_parse_xy(self) -> None:
        fp = _sexp.parse_sexp(
            '(footprint "R" (at 12.5 -4.25 90) (pad "1" smd rect (at -1 0)) (pad "2" smd rect (at 1 0)))'
        )
        at_node = _sexp.find_sub(fp, "at")
        self.assertEqual(at_node, ["at", "12.5", "-4.25", "90"])
        self.assertEqual(len(_sexp.find_all_sub(fp, "pad")), 2)
        self.assertEqual(_sexp.parse_xy(at_node), (12.5, -4.25))

    def test_t1_f1_04_ground_name_and_net_resolution_helpers(self) -> None:
        for gnd in ("GND", "AGND", "/Power/DGND", "VSS"):
            self.assertTrue(_sexp.is_gnd_name(gnd))
        self.assertFalse(_sexp.is_gnd_name("+3V3"))
        self.assertEqual(_sexp.resolve_net_name("3", {3: _sexp.QuotedStr("SPI_CLK")}), "SPI_CLK")
        self.assertIs(type(_sexp.resolve_net_name("3", {3: _sexp.QuotedStr("SPI_CLK")})), str)

    def test_t1_f1_05_dual_import_aliasing_identity_both_orders(self) -> None:
        for snippet in (
            "import sys; sys.path.insert(0, 'scripts'); import scripts._sexp as a, _sexp as b; assert a is b and a.QuotedStr is b.QuotedStr",
            "import sys; sys.path.insert(0, 'scripts'); import _sexp as b, scripts._sexp as a; assert a is b and a.QuotedStr is b.QuotedStr",
        ):
            res = subprocess.run(
                [sys.executable, "-c", snippet],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)


class TestTier1F2KicadGateDiy(unittest.TestCase):
    def test_t1_f2_01_clean_b_cu_board_passes_check_diy_water_wash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "diy_clean.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (segment (start 0 0) (end 10 0) (width 0.8) (layer "B.Cu") (net 1))\n'
                '  (arc (start 10 0) (mid 12 2) (end 14 0) (width 0.85) (layer "B.Cu") (net 1))\n'
                '  (zone (net 1) (net_name "GND") (layer "B.Cu") (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20))))\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertEqual(kicad_gate.check_diy_water_wash(pcb, 0.8), [])

    def test_t1_f2_02_live_kicad_gate_diy_water_wash_passes(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "diy.json", _minimal_clean_contract(project="diy_ok", layers=1, layer="B.Cu"))
            res_sc = _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            self.assertEqual(res_sc.returncode, 0, msg=res_sc.stdout + res_sc.stderr)

            pcb_path = tdir / "proj" / "diy_ok.kicad_pcb"
            _route_board_nets(pcb_path, layers=["B.Cu"], step=0.25, clearance=0.62, default_w=0.85, power_w=1.85)
            rep_dir = tdir / "reports"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "diy_ok.kicad_sch"),
                    "--pcb", str(pcb_path),
                    "--mode", "diy-water-wash",
                    "--report-dir", str(rep_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertIn("[PASS]", res.stdout)
            self.assertTrue((rep_dir / "erc_report.json").is_file())
            self.assertTrue((rep_dir / "drc_report.json").is_file())

    def test_t1_f2_03_diy_water_wash_exports_step_mirror_pdf_drill_sch_pdf(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "diy.json", _minimal_clean_contract(project="diy_exp", layers=1, layer="B.Cu"))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            pcb_path = tdir / "proj" / "diy_exp.kicad_pcb"
            _route_board_nets(pcb_path, layers=["B.Cu"], step=0.25, clearance=0.62, default_w=0.85, power_w=1.85)

            exp_dir = tdir / "exports"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "diy_exp.kicad_sch"),
                    "--pcb", str(pcb_path),
                    "--mode", "diy-water-wash",
                    "--report-dir", str(tdir / "reports"),
                    "--export-dir", str(exp_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue((exp_dir / "diy_exp.step").is_file())
            self.assertTrue((exp_dir / "etch_mirror_B_Cu.pdf").is_file())
            self.assertTrue((exp_dir / "diy_exp_schematic.pdf").is_file())
            self.assertTrue(list(exp_dir.glob("*.drl")))

    def test_t1_f2_04_custom_min_trace_mm_acceptance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "custom_min.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108) (segment (start 0 0) (end 10 0) (width 1.0) (layer "B.Cu") (net 1)))',
                encoding="utf-8",
            )
            self.assertEqual(kicad_gate.check_diy_water_wash(pcb, 1.0), [])

    def test_t1_f2_05_f_cu_keepout_zone_allowed_on_diy_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "keepout_ok.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (segment (start 0 0) (end 10 0) (width 0.8) (layer "B.Cu") (net 1))\n'
                '  (zone (net 0) (layers "F.Cu" "B.Cu") (keepout (tracks not_allowed)) (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertEqual(kicad_gate.check_diy_water_wash(pcb, 0.8), [])


class TestTier1F3KicadGateSmt(unittest.TestCase):
    def test_t1_f3_01_jlcpcb_2l_exports_all_6_smt_deliverables(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "smt.json", _minimal_clean_contract(project="smt_2l", layers=2))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            _route_board_nets(tdir / "proj" / "smt_2l.kicad_pcb", layers=["F.Cu", "B.Cu"])
            exp_dir = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "smt_2l.kicad_sch"),
                    "--pcb", str(tdir / "proj" / "smt_2l.kicad_pcb"),
                    "--mode", "jlcpcb-2l",
                    "--report-dir", str(tdir / "rep"),
                    "--export-dir", str(exp_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue(list((exp_dir / "gerbers").glob("*.g*")))
            self.assertTrue(list((exp_dir / "gerbers").glob("*.drl")))
            self.assertTrue((exp_dir / "smt_2l_cpl.csv").is_file())
            self.assertTrue((exp_dir / "smt_2l_bom.csv").is_file())
            self.assertTrue((exp_dir / "smt_2l.step").is_file())
            self.assertTrue((exp_dir / "smt_2l_schematic.pdf").is_file())

    def test_t1_f3_02_jlcpcb_mode_alias_exports_nonempty_csvs(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "smt.json", _minimal_clean_contract(project="smt_alias", layers=2))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            _route_board_nets(tdir / "proj" / "smt_alias.kicad_pcb", layers=["F.Cu", "B.Cu"])
            exp_dir = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "smt_alias.kicad_sch"),
                    "--pcb", str(tdir / "proj" / "smt_alias.kicad_pcb"),
                    "--mode", "jlcpcb",
                    "--report-dir", str(tdir / "rep"),
                    "--export-dir", str(exp_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            cpl_text = (exp_dir / "smt_alias_cpl.csv").read_text(encoding="utf-8")
            bom_text = (exp_dir / "smt_alias_bom.csv").read_text(encoding="utf-8")
            self.assertIn("R1", cpl_text)
            self.assertIn("R1", bom_text)

    def test_t1_f3_03_jlcpcb_4l_highspeed_auto_triggers_si_audit_and_exports(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "hs.json", _minimal_clean_contract(project="hs_4l", layers=4))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            _route_board_nets(tdir / "proj" / "hs_4l.kicad_pcb", layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
            rep_dir = tdir / "rep"
            exp_dir = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "hs_4l.kicad_sch"),
                    "--pcb", str(tdir / "proj" / "hs_4l.kicad_pcb"),
                    "--mode", "jlcpcb-4l-highspeed",
                    "--report-dir", str(rep_dir),
                    "--export-dir", str(exp_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue((rep_dir / "si_emc_audit.json").is_file())
            self.assertTrue((exp_dir / "hs_4l_cpl.csv").is_file())
            self.assertTrue((exp_dir / "hs_4l_bom.csv").is_file())

    def test_t1_f3_04_power_motor_emc_auto_triggers_si_audit_and_exports(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "pwr.json", _minimal_clean_contract(project="pwr_2l", layers=2))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            _route_board_nets(tdir / "proj" / "pwr_2l.kicad_pcb", layers=["F.Cu", "B.Cu"])
            rep_dir = tdir / "rep"
            exp_dir = tdir / "exp"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "pwr_2l.kicad_sch"),
                    "--pcb", str(tdir / "proj" / "pwr_2l.kicad_pcb"),
                    "--mode", "power-motor-emc",
                    "--report-dir", str(rep_dir),
                    "--export-dir", str(exp_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            for fn in ("si_emc_audit.json", "erc_report.json", "drc_report.json"):
                self.assertTrue((rep_dir / fn).is_file())
            self.assertTrue((exp_dir / "pwr_2l_cpl.csv").is_file())
            self.assertTrue((exp_dir / "pwr_2l_bom.csv").is_file())
            self.assertTrue(list((exp_dir / "gerbers").glob("*.g*")))

    def test_t1_f3_05_export_artifacts_argv_for_pos_and_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sch = tdir / "unit.kicad_sch"
            pcb = tdir / "unit.kicad_pcb"
            sch.write_text('(kicad_sch (version 20231120))', encoding="utf-8")
            pcb.write_text('(kicad_pcb (version 20240108))', encoding="utf-8")
            recorded: list[list[str]] = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                recorded.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            exp = tdir / "out"
            with mock.patch.object(kicad_gate, "run_cmd", side_effect=fake_run):
                errs = kicad_gate.export_artifacts("kicad-cli", sch, pcb, "jlcpcb-2l", exp)
            self.assertEqual(errs, [])
            pos_cmd = next(c for c in recorded if c[1:4] == ["pcb", "export", "pos"])
            self.assertEqual(
                pos_cmd,
                ["kicad-cli", "pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both", "-o", str(exp / "unit_cpl.csv"), str(pcb)],
            )
            bom_cmd = next(c for c in recorded if c[1:4] == ["sch", "export", "bom"])
            self.assertEqual(
                bom_cmd,
                ["kicad-cli", "sch", "export", "bom", "-o", str(exp / "unit_bom.csv"), str(sch)],
            )


class TestTier1F4NetClassDru(unittest.TestCase):
    def test_t1_f4_01_canonical_netclasses_across_docs_without_legacy_names(self) -> None:
        doc_paths = [REPO_ROOT / "SKILL.md"] + sorted(REFERENCES_DIR.glob("*.md"))
        skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        for nc in CANONICAL_NETCLASSES:
            self.assertIn(f"`{nc}`", skill_text)
        combined = "\n".join(p.read_text(encoding="utf-8") for p in doc_paths)
        for nc in CANONICAL_NETCLASSES:
            self.assertIn(nc, combined)
        for bad in LEGACY_FORBIDDEN_NETCLASSES:
            self.assertNotIn(bad, combined, msg=f"Legacy NetClass {bad} found in docs")

    def test_t1_f4_02_resources_dru_parse_and_use_canonical_netclasses(self) -> None:
        dru_files = sorted(RESOURCES_DIR.glob("*.kicad_dru"))
        self.assertEqual(len(dru_files), 5)
        for dru_path in dru_files:
            text = dru_path.read_text(encoding="utf-8")
            forms = _sexp.parse_sexp_all(text)
            self.assertEqual(forms[0], ["version", "1"])
            classes = _extract_netclasses_from_dru(text)
            self.assertTrue(classes.issubset(CANONICAL_NETCLASSES), msg=f"{dru_path.name}: {classes}")

    def test_t1_f4_03_calc_impedance_emit_dru_canonical_netclasses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dru = Path(tmp) / "emitted.kicad_dru"
            res = _run_script("calc_impedance.py", ["--stackup", "jlc-4l-3313", "--emit-dru", str(out_dru)])
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            text = out_dru.read_text(encoding="utf-8")
            forms = _sexp.parse_sexp_all(text)
            self.assertEqual(forms[0], ["version", "1"])
            self.assertEqual(_extract_netclasses_from_dru(text), {"RF_50", "DIFF_PAIR", "POWER"})

    def test_t1_f4_04_high_speed_4layer_and_diy_dru_pass_live_drc(self) -> None:
        kicad_cli = _find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Clean DIY 1-layer board matching diy_water_wash.kicad_dru
            diy_pcb = tdir / "diy.kicad_pcb"
            diy_pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "+5V") (net 2 "SIG")\n'
                '  (gr_rect (start 0 0) (end 50 40) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (segment (start 5 5) (end 25 5) (width 1.9) (layer "B.Cu") (net 1))\n'
                '  (segment (start 5 15) (end 25 15) (width 0.9) (layer "B.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            (tdir / "diy.kicad_pro").write_text(
                json.dumps({"net_settings": {"classes": [{"name": "Default"}, {"name": "POWER"}], "netclass_assignments": {"+5V": ["POWER"]}}}),
                encoding="utf-8",
            )
            shutil.copy(RESOURCES_DIR / "diy_water_wash.kicad_dru", tdir / "diy.kicad_dru")
            drc_diy = tdir / "drc_diy.json"
            p1 = subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "--severity-error", "--exit-code-violations", "-o", str(drc_diy), str(diy_pcb)], capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(p1.returncode, 0, msg=p1.stdout + p1.stderr)
            self.assertEqual(json.loads(drc_diy.read_text(encoding="utf-8")).get("violations", []), [])

            # Clean 4-layer board matching high_speed_4layer.kicad_dru
            hs_pcb = tdir / "hs.kicad_pcb"
            hs_pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "+3V3") (net 2 "SPI_CLK") (net 3 "USB_D_P") (net 4 "USB_D_N")\n'
                '  (gr_rect (start 0 0) (end 60 50) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (segment (start 5 5) (end 25 5) (width 0.25) (layer "F.Cu") (net 1))\n'
                '  (segment (start 5 10) (end 25 10) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 5 15) (end 25 15) (width 0.25) (layer "F.Cu") (net 3))\n'
                '  (segment (start 5 16) (end 25 16) (width 0.25) (layer "F.Cu") (net 4))\n'
                ')\n',
                encoding="utf-8",
            )
            (tdir / "hs.kicad_pro").write_text(
                json.dumps({"net_settings": {"classes": [{"name": "Default"}, {"name": "POWER"}, {"name": "SPI"}, {"name": "USB_DIFF"}], "netclass_assignments": {"+3V3": ["POWER"], "SPI_CLK": ["SPI"], "USB_D_P": ["USB_DIFF"], "USB_D_N": ["USB_DIFF"]}}}),
                encoding="utf-8",
            )
            shutil.copy(RESOURCES_DIR / "high_speed_4layer.kicad_dru", tdir / "hs.kicad_dru")
            drc_hs = tdir / "drc_hs.json"
            p2 = subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "--severity-error", "--exit-code-violations", "-o", str(drc_hs), str(hs_pcb)], capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(p2.returncode, 0, msg=p2.stdout + p2.stderr)
            self.assertEqual(json.loads(drc_hs.read_text(encoding="utf-8")).get("violations", []), [])

    def test_t1_f4_05_power_motor_emc_dru_matches_and_canonical_clauses(self) -> None:
        text = (RESOURCES_DIR / "power_motor_emc.kicad_dru").read_text(encoding="utf-8")
        forms = _sexp.parse_sexp_all(text)
        self.assertEqual(forms[0], ["version", "1"])
        self.assertIn("A.NetName == 'MOTOR*'", text)
        self.assertIn("A.NetName == 'SW*'", text)
        self.assertNotIn("A.NetClass == 'POWER'", text)
        self.assertIn("B.NetClass == 'LOGIC'", text)
        self.assertNotIn(".matches(", text)


class TestTier1F5CalcImpedance(unittest.TestCase):
    def test_t1_f5_01_microstrip_json_schema_and_accuracy(self) -> None:
        res = _run_script("calc_impedance.py", ["--stackup", "jlc-4l-3313", "--mode", "microstrip", "--z0", "50", "--zdiff", "90", "--json"])
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        for key in ("stackup", "mode", "description", "params", "single_ended", "differential_pair", "ipc2221_power"):
            self.assertIn(key, data)
        self.assertAlmostEqual(data["single_ended"]["actual_ohm"], 50.0, delta=0.1)
        self.assertAlmostEqual(data["differential_pair"]["actual_ohm"], 90.0, delta=0.1)

    def test_t1_f5_02_cpwg_mode_narrows_width_vs_microstrip(self) -> None:
        ms = json.loads(_run_script("calc_impedance.py", ["--stackup", "jlc-4l-3313", "--mode", "microstrip", "--json"]).stdout)
        cpw = json.loads(_run_script("calc_impedance.py", ["--stackup", "jlc-4l-3313", "--mode", "cpwg", "--coplanar-gap-mm", "0.2", "--json"]).stdout)
        self.assertEqual(cpw["mode"], "cpwg")
        self.assertEqual(cpw["params"]["coplanar_gap_mm"], 0.2)
        self.assertLess(cpw["single_ended"]["width_mm"], ms["single_ended"]["width_mm"])

    def test_t1_f5_03_custom_er_h_t_overrides(self) -> None:
        res = _run_script("calc_impedance.py", ["--er", "3.66", "--h-mm", "0.168", "--t-mm", "0.035", "--mode", "cpwg", "--coplanar-gap-mm", "0.15", "--json"])
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["params"]["er"], 3.66)
        self.assertEqual(data["params"]["h_mm"], 0.168)
        self.assertEqual(data["params"]["t_mm"], 0.035)
        self.assertAlmostEqual(data["single_ended"]["actual_ohm"], 50.0, delta=0.1)

    def test_t1_f5_04_solder_mask_override_lowers_z0_in_both_modes(self) -> None:
        for mode in ("microstrip", "cpwg"):
            uncoated = json.loads(_run_script("calc_impedance.py", ["--mode", mode, "--solder-mask-thickness-mm", "0.0", "--json"]).stdout)
            thick_sm = json.loads(_run_script("calc_impedance.py", ["--mode", mode, "--solder-mask-thickness-mm", "0.035", "--solder-mask-er", "3.8", "--json"]).stdout)
            self.assertEqual(thick_sm["params"]["solder_mask_thickness_mm"], 0.035)
            self.assertEqual(thick_sm["params"]["solder_mask_er"], 3.8)
            self.assertLess(thick_sm["single_ended"]["width_mm"], uncoated["single_ended"]["width_mm"])
            self.assertGreater(thick_sm["single_ended"]["eeff"], uncoated["single_ended"]["eeff"])

    def test_t1_f5_05_ipc2221_power_and_human_readable_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dru = Path(tmp) / "pwr.kicad_dru"
            res = _run_script("calc_impedance.py", ["--current-a", "5.0", "--temp-rise-c", "20", "--copper-oz", "2.0", "--emit-dru", str(dru)])
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            for label in ("Stackup:", "Single-Ended", "Diff Pair", "IPC-2221", "Emitted KiCad custom DRC rules"):
                self.assertIn(label, res.stdout)
            jres = json.loads(_run_script("calc_impedance.py", ["--current-a", "5.0", "--temp-rise-c", "20", "--copper-oz", "2.0", "--json"]).stdout)
            self.assertLess(jres["ipc2221_power"]["external_width_mm"], jres["ipc2221_power"]["internal_width_mm"])


class TestTier1F6AuditSiEmc(unittest.TestCase):
    def test_t1_f6_01_clean_hs_board_passes_strict_out_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "clean.json"
            res = _run_script(
                "audit_si_emc.py",
                [
                    "--pcb", str(FIXTURES_DIR / "golden_clean_hs_4l.kicad_pcb"),
                    "--keepout", "40,40,50,50",
                    "--max-cap-dist-mm", "5.0",
                    "--strict",
                    "--out-json", str(out_json),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            for key in ("acute_or_90deg_bends", "diff_pair_skew_warnings", "missing_return_vias", "far_decoupling_caps", "keepout_intrusions"):
                self.assertEqual(rep["summary"][key], 0, msg=f"{key} non-zero: {rep}")

    def test_t1_f6_02_acute_90deg_bend_detected_and_45deg_chamfer_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "bends.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "RF_90") (net 2 "SIG_45")\n'
                '  (segment (start 0 0) (end 5 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 5 0) (end 5 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 10) (end 5 10) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 5 10) (end 7 12) (width 0.2) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "rep.json"
            res = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--strict-warnings", "--out-json", str(out_json)])
            self.assertEqual(res.returncode, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["acute_or_90deg_bends"], 1)
            self.assertEqual(rep["findings"]["acute_or_90deg_bends"][0]["net"], "RF_90")

    def test_t1_f6_03_diff_pair_skew_detected_underscore_and_plus_minus(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "skew.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "USB_D_P") (net 2 "USB_D_N")\n'
                '  (net 3 "D+") (net 4 "D-")\n'
                '  (net 5 "ETH_TX+") (net 6 "ETH_TX-")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 2) (end 11.2 2) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 0 4) (end 10 4) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (segment (start 0 6) (end 11.5 6) (width 0.2) (layer "F.Cu") (net 4))\n'
                '  (segment (start 0 8) (end 10 8) (width 0.2) (layer "F.Cu") (net 5))\n'
                '  (segment (start 0 10) (end 10.2 10) (width 0.2) (layer "F.Cu") (net 6))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "skew.json"
            res = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--out-json", str(out_json)])
            self.assertEqual(res.returncode, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["diff_pair_skew_warnings"], 2)
            by_pair = {w["pair"]: w for w in rep["findings"]["diff_pair_skew_warnings"]}
            self.assertEqual(set(by_pair.keys()), {"USB_D", "D"})
            self.assertAlmostEqual(by_pair["USB_D"]["skew_mm"], 1.2, places=2)
            self.assertAlmostEqual(by_pair["D"]["skew_mm"], 1.5, places=2)

            # USB_D+ vs USB_D- fail case
            pcb_pm_fail = Path(tmp) / "skew_pm_fail.kicad_pcb"
            pcb_pm_fail.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "USB_D+") (net 2 "USB_D-")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 2) (end 11.2 2) (width 0.2) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            out_pm_json = Path(tmp) / "skew_pm.json"
            res_pm = _run_script("audit_si_emc.py", ["--pcb", str(pcb_pm_fail), "--strict", "--out-json", str(out_pm_json)])
            self.assertEqual(res_pm.returncode, 1)
            rep_pm = json.loads(out_pm_json.read_text(encoding="utf-8"))
            self.assertEqual(rep_pm["summary"]["diff_pair_skew_warnings"], 1)
            self.assertEqual(rep_pm["findings"]["diff_pair_skew_warnings"][0]["pair"], "USB_D")
            self.assertAlmostEqual(rep_pm["findings"]["diff_pair_skew_warnings"][0]["skew_mm"], 1.2, places=2)

    def test_t1_f6_04_missing_gnd_return_via_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "retvia.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "GND") (net 2 "SPI_CLK")\n'
                '  (via (at 20 20) (layers "F.Cu" "B.Cu") (net 2))\n'
                '  (via (at 30 20) (layers "F.Cu" "B.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "ret.json"
            res = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--out-json", str(out_json)])
            self.assertEqual(res.returncode, 0)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["missing_return_vias"], 1)
            self.assertAlmostEqual(rep["findings"]["missing_return_vias"][0]["nearest_gnd_via_mm"], 10.0, places=2)

    def test_t1_f6_05_far_decoupling_cap_and_keepout_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "bad.json"
            res = _run_script(
                "audit_si_emc.py",
                [
                    "--pcb", str(FIXTURES_DIR / "golden_bad_si_emc.kicad_pcb"),
                    "--keepout", "40,40,50,50",
                    "--max-cap-dist-mm", "15.0",
                    "--strict",
                    "--out-json", str(out_json),
                ],
            )
            self.assertEqual(res.returncode, 1)
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(rep["summary"]["far_decoupling_caps"], 1)
            self.assertEqual(rep["summary"]["keepout_intrusions"], 1)


class TestTier1F7OptimizeOutPcb(unittest.TestCase):
    def test_t1_f7_01_out_pcb_writes_valid_updated_file_matching_winner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            out_pcb = tdir / "opt.kicad_pcb"
            out_json = tdir / "bench.json"
            res = _run_script(
                "optimize_placement.py",
                [
                    "--pcb", str(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"),
                    "--mode", "balanced",
                    "--seed", "42",
                    "--out-pcb", str(out_pcb),
                    "--out-json", str(out_json),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue(out_pcb.is_file())
            reparsed = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))
            self.assertEqual(reparsed[0], "kicad_pcb")
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            by_ref = _fp_by_ref(reparsed)
            for delta in bench["deltas"]:
                if delta["ref"] != "REF**":
                    x, y, rot = _fp_at(by_ref[delta["ref"]])
                    self.assertAlmostEqual(x, delta["to"][0], delta=0.02)
                    self.assertAlmostEqual(y, delta["to"][1], delta=0.02)
                    self.assertAlmostEqual(rot % 360.0, delta["to"][2] % 360.0, delta=0.05)
            dup_fps = [fp for fp in _sexp.find_all_sub(reparsed, "footprint") if str(fp[1]) in ("Test:Dup1", "Test:Dup2")]
            dup_deltas = [d for d in bench["deltas"] if d["ref"] == "REF**"]
            self.assertEqual(len(dup_fps), 2)
            self.assertEqual(len(dup_deltas), 2)
            for fp_node, delta in zip(dup_fps, dup_deltas):
                x, y, rot = _fp_at(fp_node)
                self.assertAlmostEqual(x, delta["to"][0], delta=0.02)
                self.assertAlmostEqual(y, delta["to"][1], delta=0.02)
                self.assertAlmostEqual(rot % 360.0, delta["to"][2] % 360.0, delta=0.05)

    def test_t1_f7_02_out_pcb_preserves_non_placement_ast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_pcb = Path(tmp) / "preserved.kicad_pcb"
            res = _run_script(
                "optimize_placement.py",
                [
                    "--pcb", str(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"),
                    "--out-pcb", str(out_pcb),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            orig = _sexp.parse_sexp((FIXTURES_DIR / "golden_legacy_placement.kicad_pcb").read_text(encoding="utf-8"))
            mutated = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))
            for tag in ("net", "segment", "arc", "via", "zone", "gr_text", "gr_rect"):
                self.assertEqual(_sexp.find_all_sub(mutated, tag), _sexp.find_all_sub(orig, tag))

    def test_t1_f7_03_out_pcb_supports_inplace_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "inplace.kicad_pcb"
            shutil.copy(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb", pcb)
            res = _run_script("optimize_placement.py", ["--pcb", str(pcb), "--seed", "42", "--out-pcb", str(pcb)])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            raw = pcb.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(_sexp.parse_sexp(raw.decode("utf-8"))[0], "kicad_pcb")

    def test_t1_f7_04_lock_prevents_listed_refs_from_moving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_pcb = Path(tmp) / "locked.kicad_pcb"
            res = _run_script(
                "optimize_placement.py",
                [
                    "--pcb", str(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"),
                    "--lock", "U1,R1",
                    "--out-pcb", str(out_pcb),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            by_ref = _fp_by_ref(_sexp.parse_sexp(out_pcb.read_text(encoding="utf-8")))
            self.assertEqual(_fp_at(by_ref["U1"])[:2], (15.0, 15.0))
            self.assertEqual(_fp_at(by_ref["R1"])[:2], (75.0, 60.0))

    def test_t1_f7_05_all_three_modes_produce_valid_out_pcb_and_leaderboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for mode in ("balanced", "zero-jumper", "compact"):
                out_pcb = Path(tmp) / f"{mode}.kicad_pcb"
                out_json = Path(tmp) / f"{mode}.json"
                res = _run_script(
                    "optimize_placement.py",
                    [
                        "--pcb", str(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"),
                        "--mode", mode,
                        "--seed", "42",
                        "--out-pcb", str(out_pcb),
                        "--out-json", str(out_json),
                    ],
                )
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                bench = json.loads(out_json.read_text(encoding="utf-8"))
                self.assertEqual(len(bench["leaderboard"]), 4)
                self.assertIn(bench["winner"], [r["algorithm"] for r in bench["leaderboard"]])
                self.assertTrue(out_pcb.is_file())


class TestTier1F8OptimizeModel(unittest.TestCase):
    def test_t1_f8_01_two_sided_fcu_bcu_courtyard_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "twoside.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "SIG")\n'
                '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts"))\n'
                '  (footprint "T:A" (layer "F.Cu") (at 30 30 0) (property "Reference" "U1") (fp_rect (start -4 -4) (end 4 4) (layer "F.CrtYd")) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG")))\n'
                '  (footprint "T:B" (layer "F.Cu") (at 31 30 0) (property "Reference" "U2") (fp_rect (start -4 -4) (end 4 4) (layer "F.CrtYd")) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG")))\n'
                '  (footprint "T:C" (layer "B.Cu") (at 30 30 0) (property "Reference" "U3") (fp_rect (start -4 -4) (end 4 4) (layer "B.CrtYd")) (pad "1" smd rect (at 0 0) (size 1 1) (layers "B.Cu") (net 1 "SIG")))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "res.json"
            res = _run_script("optimize_placement.py", ["--pcb", str(pcb), "--mode", "balanced", "--out-json", str(out_json)])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)

    def test_t1_f8_02_courtyard_primitives_extraction_all_5_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cpath = _write_json(
                Path(tmp) / "prims.json",
                {
                    "project": "prims_test",
                    "board": {"width_mm": 60, "height_mm": 40, "layers": 2},
                    "components": [
                        {"ref": "U1", "value": "PA", "footprint": "custom_lib:CustomPolyArc_Part", "x_mm": 25.0, "y_mm": 20.0, "pins": {"1": "A", "2": "B"}},
                        {"ref": "R1", "value": "1k", "footprint": "custom_lib:CustomR_Asym", "x_mm": 40.0, "y_mm": 20.0, "pins": {"1": "A", "2": "B"}},
                    ],
                },
            )
            out = scaffold_kicad.scaffold_from_contract(cpath, out_dir=Path(tmp) / "out", footprints_dirs=[FIXTURES_DIR / "custom_lib.pretty"])
            prob = optimize_placement.extract_placement_problem(out["pcb"], set())
            u1, r1 = prob["components"]
            sb_u1 = optimize_placement.comp_side_bboxes(u1, 25.0, 20.0, 0.0)
            self.assertIn("F.Cu", sb_u1)
            self.assertAlmostEqual(sb_u1["F.Cu"][0], 21.0, delta=0.05)
            self.assertAlmostEqual(sb_u1["F.Cu"][1], 17.0, delta=0.05)
            self.assertAlmostEqual(sb_u1["F.Cu"][2], 28.5, delta=0.05)
            self.assertAlmostEqual(sb_u1["F.Cu"][3], 24.0, delta=0.05)
            sb_r1 = optimize_placement.comp_side_bboxes(r1, 40.0, 20.0, 0.0)
            self.assertAlmostEqual(sb_r1["F.Cu"][0], 39.0, places=5)
            self.assertAlmostEqual(sb_r1["F.Cu"][2], 42.2, places=5)

    def test_t1_f8_03_polygonal_gr_poly_l_shape_outline_containment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "lshape.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "SIG")\n'
                '  (gr_poly (pts (xy 0 0) (xy 60 0) (xy 60 30) (xy 30 30) (xy 30 60) (xy 0 60)) (layer "Edge.Cuts"))\n'
                '  (footprint "T:U1" (layer "F.Cu") (at 45 45 0) (property "Reference" "U1") (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd")) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG")))\n'
                '  (footprint "T:U2" (layer "F.Cu") (at 15 15 0) (property "Reference" "U2") (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd")) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "SIG")))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "lshape.json"
            res = _run_script("optimize_placement.py", ["--pcb", str(pcb), "--mode", "compact", "--out-json", str(out_json)])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(bench["leaderboard"][0]["outline_violations"], 1)
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["outline_violations"], 0)

    def test_t1_f8_04_gr_arc_and_gr_line_rounded_corner_edge_cuts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "rounded.json"
            out_pcb = Path(tmp) / "rounded_opt.kicad_pcb"
            res = _run_script(
                "optimize_placement.py",
                [
                    "--pcb", str(FIXTURES_DIR / "golden_rounded_edge_cuts.kicad_pcb"),
                    "--mode", "compact",
                    "--out-json", str(out_json),
                    "--out-pcb", str(out_pcb),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["outline_violations"], 0)
            self.assertEqual(win["overlaps"], 0)

    def test_t1_f8_05_incremental_evaluator_parity_sa_and_ga(self) -> None:
        prob = optimize_placement.extract_placement_problem(FIXTURES_DIR / "golden_rounded_edge_cuts.kicad_pcb", set())
        base_state = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
        weights = optimize_placement.MODE_WEIGHTS["balanced"]
        sa_state = optimize_placement.run_simulated_annealing(prob, base_state, weights, random.Random(42), iters=80)
        ga_state = optimize_placement.run_genetic_algorithm(
            prob,
            [base_state, sa_state],
            weights,
            random.Random(42),
            pop_size=12,
            generations=10,
        )
        for state in (base_state, sa_state, ga_state):
            ev = optimize_placement.IncrementalEvaluator(prob, state, weights)
            full = optimize_placement.evaluate_state(prob, state, weights)
            self.assertEqual(ev.metrics(), full)


class TestTier1F9ScaffoldKicad(unittest.TestCase):
    def test_t1_f9_01_out_dir_scaffolds_sch_pcb_pro_utf8_no_bom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "proj"
            res = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "t4_01_diy_water_wash.json"), "--out-dir", str(out_dir), "--no-kicad-lib"],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            for ext in (".kicad_sch", ".kicad_pcb", ".kicad_pro"):
                p = out_dir / f"diy_sensor_led_controller{ext}"
                self.assertTrue(p.is_file(), msg=f"Missing {p}")
                self.assertFalse(p.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_t1_f9_02_out_sch_and_out_pcb_explicit_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sch_out = tdir / "nested" / "custom_a.kicad_sch"
            pcb_out = tdir / "nested" / "custom_b.kicad_pcb"
            res = _run_script(
                "scaffold_kicad.py",
                [
                    "--contract", str(FIXTURES_DIR / "t4_01_diy_water_wash.json"),
                    "--out-sch", str(sch_out),
                    "--out-pcb", str(pcb_out),
                    "--no-kicad-lib",
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue(sch_out.is_file())
            self.assertTrue(pcb_out.is_file())
            self.assertTrue(pcb_out.with_suffix(".kicad_pro").is_file())

    def test_t1_f9_03_no_kicad_lib_parametric_fallback_packages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = {
                "project": "fallback_pkgs",
                "board": {"width_mm": 90, "height_mm": 60, "layers": 2},
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0402_1005Metric", "x_mm": 10, "y_mm": 10, "pins": {"1": "A", "2": "B"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "x_mm": 20, "y_mm": 10, "pins": {"1": "A", "2": "B"}},
                    {"ref": "U1", "value": "QFP16", "footprint": "Package_QFP:TQFP-16", "x_mm": 40, "y_mm": 30, "pins": {str(i): f"N{i}" for i in range(1, 17)}},
                    {"ref": "U2", "value": "DIP8", "footprint": "Package_DIP:DIP-8_W7.62mm", "x_mm": 65, "y_mm": 30, "pins": {str(i): f"D{i}" for i in range(1, 9)}},
                    {"ref": "J1", "value": "HDR4", "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical", "x_mm": 80, "y_mm": 30, "pins": ["1", "2", "3", "4"]},
                ],
                "mounting_holes": [{"ref": "H1", "x_mm": 5, "y_mm": 5, "drill_mm": 3.2}],
            }
            cpath = _write_json(tdir / "fb.json", contract)
            res = _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "out"), "--no-kicad-lib"])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            pcb_ast = _sexp.parse_sexp((tdir / "out" / "fallback_pkgs.kicad_pcb").read_text(encoding="utf-8"))
            by_ref = _fp_by_ref(pcb_ast)
            self.assertEqual(len(_sexp.find_all_sub(by_ref["U1"], "pad")), 16)
            self.assertEqual(len(_sexp.find_all_sub(by_ref["U2"], "pad")), 8)
            self.assertEqual(str(_sexp.find_sub(by_ref["J1"], "pad")[2]), "thru_hole")
            self.assertEqual(str(_sexp.find_sub(by_ref["H1"], "pad")[2]), "np_thru_hole")

    def test_t1_f9_04_local_kicad_mod_lookup_via_cli_and_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = {
                "project": "lib_lookup_e2e",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 2},
                "components": [
                    {"ref": "R1", "value": "22R", "footprint": "custom_lib:CustomR_Asym", "x_mm": 20, "y_mm": 20, "pins": {"1": "A", "2": "B"}},
                ],
            }
            cpath = _write_json(tdir / "c.json", contract)
            res1 = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(cpath), "--out-dir", str(tdir / "o1"), "--footprints-dir", str(FIXTURES_DIR / "custom_lib.pretty")],
            )
            self.assertEqual(res1.returncode, 0, msg=res1.stdout + res1.stderr)
            fp1 = _fp_by_ref(_sexp.parse_sexp((tdir / "o1" / "lib_lookup_e2e.kicad_pcb").read_text(encoding="utf-8")))["R1"]
            props1 = {str(p[1]): p for p in _sexp.find_all_sub(fp1, "property")}
            self.assertIn("HiddenMeta", props1)

            res2 = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(cpath), "--out-dir", str(tdir / "o2")],
                env={"KICAD10_FOOTPRINT_DIR": str(FIXTURES_DIR)},
            )
            self.assertEqual(res2.returncode, 0, msg=res2.stdout + res2.stderr)
            fp2 = _fp_by_ref(_sexp.parse_sexp((tdir / "o2" / "lib_lookup_e2e.kicad_pcb").read_text(encoding="utf-8")))["R1"]
            props2 = {str(p[1]): p for p in _sexp.find_all_sub(fp2, "property")}
            self.assertIn("HiddenMeta", props2)

    def test_t1_f9_05_valid_uuidv4_nets_and_edge_cuts_geometry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "t4_01_diy_water_wash.json"), "--out-dir", str(out_dir), "--no-kicad-lib"],
            )
            sch_ast = _sexp.parse_sexp((out_dir / "diy_sensor_led_controller.kicad_sch").read_text(encoding="utf-8"))
            pcb_ast = _sexp.parse_sexp((out_dir / "diy_sensor_led_controller.kicad_pcb").read_text(encoding="utf-8"))
            uuids = _collect_uuids(sch_ast) + _collect_uuids(pcb_ast)
            self.assertGreater(len(uuids), 15)
            for u in uuids:
                self.assertRegex(u, UUID4_RE)
            nets = [(int(n[1]), str(n[2])) for n in _sexp.find_all_sub(pcb_ast, "net")]
            self.assertEqual(nets[0], (0, ""))
            self.assertEqual([n[0] for n in nets], list(range(len(nets))))
            rect = [g for g in _sexp.find_all_sub(pcb_ast, "gr_rect") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"][0]
            sx, sy = _sexp.parse_xy(_sexp.find_sub(rect, "start"))
            ex, ey = _sexp.parse_xy(_sexp.find_sub(rect, "end"))
            # Default center_on_sheet=True centers the 80x60 board onto A4 while preserving exact dimensions.
            self.assertGreater(sx, 0.0)
            self.assertGreaterEqual(sy, 35.0)
            self.assertAlmostEqual(ex - sx, 80.0, places=4)
            self.assertAlmostEqual(ey - sy, 60.0, places=4)

if __name__ == "__main__":
    unittest.main()
