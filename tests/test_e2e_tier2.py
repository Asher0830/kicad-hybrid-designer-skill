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
# TIER 2 — BOUNDARY & CORNER CASES (45 Boundary/Negative Tests: 5 per Feature)
# =============================================================================


class TestTier2F1SexpBoundaries(unittest.TestCase):
    def test_t2_f1_01_bom_and_comments_outside_vs_inside_quotes(self) -> None:
        src = '\ufeff; hdr\n(kicad_pcb # cmt\n  (gr_text "a;b#c"))\n'
        ast = _sexp.parse_sexp(src)
        gr_text = _sexp.find_sub(ast, "gr_text")
        self.assertEqual(gr_text[1], "a;b#c")
        self.assertIsInstance(gr_text[1], _sexp.QuotedStr)

    def test_t2_f1_02_escape_sequences_round_trip(self) -> None:
        src = r'(gr_text "line1\n\"q\"\\t\r\t")'
        ast1 = _sexp.parse_sexp(src)
        dumped = _sexp.dump_sexp(ast1)
        ast2 = _sexp.parse_sexp(dumped)
        self.assertEqual(ast2, ast1)
        self.assertEqual(ast2[1], 'line1\n"q"\\t\r\t')

    def test_t2_f1_03_empty_whitespace_and_comment_only_inputs(self) -> None:
        for text in ("", "   \n\t", "; comment\n# comment2\n"):
            self.assertEqual(_sexp.parse_sexp(text), [])
            self.assertEqual(_sexp.parse_sexp_all(text), [])

    def test_t2_f1_04_unbalanced_parens_and_unterminated_strings_raise(self) -> None:
        for bad in ("(a (b)", "(a ))", '(a "unterminated)', '(a "esc\\'):
            with self.assertRaises(ValueError, msg=f"Did not raise for {bad!r}"):
                _sexp.parse_sexp(bad)

    def test_t2_f1_05_nonfinite_floats_raise_and_empty_string_quoted(self) -> None:
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                _sexp.dump_sexp(["k", bad_val])
        self.assertEqual(_sexp.dump_sexp(["net", 0, ""]), '(net 0 "")')


class TestTier2F2GateDiyBoundaries(unittest.TestCase):
    def test_t2_f2_01_f_cu_segment_with_nested_children_before_layer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "seg_fcu.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108) (segment (start 1 1) (end 5 1) (width 0.8) (net 1) (layer "F.Cu")))',
                encoding="utf-8",
            )
            errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
            self.assertEqual(len(errs), 1)
            self.assertIn("segment", errs[0].lower())
            self.assertIn("F.Cu", errs[0])

    def test_t2_f2_02_f_cu_arc_and_copper_zone_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "arc_zone_fcu.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (arc (start 0 0) (mid 2 2) (end 4 0) (width 0.8) (layer "F.Cu") (net 1))\n'
                '  (zone (net 1) (layers "F.Cu" "B.Cu") (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))\n'
                ')\n',
                encoding="utf-8",
            )
            errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
            self.assertEqual(len(errs), 2)
            self.assertTrue(any("arc" in e.lower() and "F.Cu" in e for e in errs))
            self.assertTrue(any("zone" in e.lower() and "F.Cu" in e for e in errs))

            # T5-02: In1.Cu segment/arc/zone and via also rejected cleanly
            pcb_in1 = Path(tmp) / "in1_and_via.kicad_pcb"
            pcb_in1.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (segment (start 0 0) (end 10 0) (width 0.8) (layer "In1.Cu") (net 1))\n'
                '  (arc (start 0 0) (mid 2 2) (end 4 0) (width 0.8) (layer "In1.Cu") (net 1))\n'
                '  (zone (net 1) (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))\n'
                '  (via (at 10 0) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            errs_in1 = kicad_gate.check_diy_water_wash(pcb_in1, 0.8)
            self.assertEqual(len(errs_in1), 4)
            self.assertTrue(any("segment" in e.lower() and "In1.Cu" in e for e in errs_in1))
            self.assertTrue(any("arc" in e.lower() and "In1.Cu" in e for e in errs_in1))
            self.assertTrue(any("zone" in e.lower() and "In1.Cu" in e for e in errs_in1))
            self.assertTrue(any("via" in e.lower() for e in errs_in1))

    def test_t2_f2_03_trace_width_boundary_0_799_vs_0_800(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_fail = Path(tmp) / "thin.kicad_pcb"
            pcb_fail.write_text(
                '(kicad_pcb (version 20240108) (arc (start 0 0) (mid 1 1) (end 2 0) (width 0.799) (layer "B.Cu") (net 1)))',
                encoding="utf-8",
            )
            errs = kicad_gate.check_diy_water_wash(pcb_fail, 0.8)
            self.assertEqual(len(errs), 1)
            self.assertIn("below DIY water-wash minimum", errs[0])

            pcb_ok = Path(tmp) / "ok.kicad_pcb"
            pcb_ok.write_text(
                '(kicad_pcb (version 20240108) (arc (start 0 0) (mid 1 1) (end 2 0) (width 0.800) (layer "B.Cu") (net 1)))',
                encoding="utf-8",
            )
            self.assertEqual(kicad_gate.check_diy_water_wash(pcb_ok, 0.8), [])

    def test_t2_f2_04_malformed_pcb_and_missing_cli_files_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            errs = kicad_gate.check_diy_water_wash(FIXTURES_DIR / "negative_malformed.kicad_pcb", 0.8)
            self.assertEqual(len(errs), 1)
            res = _run_script(
                "kicad_gate.py",
                ["--sch", str(tdir / "missing.kicad_sch"), "--pcb", str(tdir / "missing.kicad_pcb"), "--report-dir", str(tdir / "rep")],
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)

    def test_t2_f2_05_cross_platform_paths_no_backslash_concat_and_spaces_in_path(self) -> None:
        src = (SCRIPTS_DIR / "kicad_gate.py").read_text(encoding="utf-8")
        self.assertNotIn('+ "\\\\"', src)
        self.assertNotIn("+ '\\\\'", src)
        self.assertNotIn("import re", src)

        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "dir with spaces"
            spaced.mkdir()
            cpath = _write_json(spaced / "c.json", _minimal_clean_contract(project="spaced_ok", layers=2))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(spaced / "proj"), "--no-kicad-lib"])
            _route_board_nets(spaced / "proj" / "spaced_ok.kicad_pcb", layers=["F.Cu", "B.Cu"])
            exp = spaced / "exports folder"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(spaced / "proj" / "spaced_ok.kicad_sch"),
                    "--pcb", str(spaced / "proj" / "spaced_ok.kicad_pcb"),
                    "--mode", "jlcpcb-2l",
                    "--report-dir", str(spaced / "reports folder"),
                    "--export-dir", str(exp),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue((exp / "spaced_ok_cpl.csv").is_file())


class TestTier2F3GateSmtBoundaries(unittest.TestCase):
    def test_t2_f3_01_non_water_wash_skips_single_sided_check_on_f_cu_0_2mm(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "c.json", _minimal_clean_contract(project="fcu_2l", layers=2))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            pcb = tdir / "proj" / "fcu_2l.kicad_pcb"
            _route_board_nets(pcb, layers=["F.Cu", "B.Cu"], default_w=0.20, power_w=0.20)
            res = _run_script(
                "kicad_gate.py",
                ["--sch", str(tdir / "proj" / "fcu_2l.kicad_sch"), "--pcb", str(pcb), "--mode", "jlcpcb-2l", "--report-dir", str(tdir / "rep")],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

    def test_t2_f3_02_si_strict_fails_gate_on_90deg_bend(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "c.json", _minimal_clean_contract(project="strict_fail", layers=2))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            pcb = tdir / "proj" / "strict_fail.kicad_pcb"
            _route_board_nets(pcb, layers=["F.Cu", "B.Cu"])
            # Inject an electrically connected 90-deg U-detour on net 1 so KiCad DRC passes (0 unconn) and --si-strict catches the 90-deg bends
            ast_b = _sexp.parse_sexp(pcb.read_text(encoding="utf-8"))
            segs = _sexp.find_all_sub(ast_b, "segment")
            target_seg = max([s for s in segs if int(_sexp.find_sub(s, "net")[1]) == 1], key=lambda s: math.hypot(float(_sexp.find_sub(s, "end")[1]) - float(_sexp.find_sub(s, "start")[1]), float(_sexp.find_sub(s, "end")[2]) - float(_sexp.find_sub(s, "start")[2])))
            ast_b.remove(target_seg)
            sx1, sy1 = float(_sexp.find_sub(target_seg, "start")[1]), float(_sexp.find_sub(target_seg, "start")[2])
            sx2, sy2 = float(_sexp.find_sub(target_seg, "end")[1]), float(_sexp.find_sub(target_seg, "end")[2])
            sw = float(_sexp.find_sub(target_seg, "width")[1])
            slay = str(_sexp.find_sub(target_seg, "layer")[1])
            snid = int(_sexp.find_sub(target_seg, "net")[1])
            sL = math.hypot(sx2 - sx1, sy2 - sy1)
            nx_, ny_ = -(sy2 - sy1) / sL * 2.0, (sx2 - sx1) / sL * 2.0
            pcb.write_text(_sexp.dump_sexp(ast_b) + "\n", encoding="utf-8")
            _inject_pcb_sexp(pcb, [
                f'(segment (start {sx1:.4f} {sy1:.4f}) (end {sx1 + nx_:.4f} {sy1 + ny_:.4f}) (width {sw}) (layer "{slay}") (net {snid}))',
                f'(segment (start {sx1 + nx_:.4f} {sy1 + ny_:.4f}) (end {sx2 + nx_:.4f} {sy2 + ny_:.4f}) (width {sw}) (layer "{slay}") (net {snid}))',
                f'(segment (start {sx2 + nx_:.4f} {sy2 + ny_:.4f}) (end {sx2:.4f} {sy2:.4f}) (width {sw}) (layer "{slay}") (net {snid}))',
            ])
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "strict_fail.kicad_sch"),
                    "--pcb", str(pcb),
                    "--mode", "jlcpcb-2l",
                    "--si-strict",
                    "--report-dir", str(tdir / "rep"),
                ],
            )
            self.assertEqual(res.returncode, 1, msg=res.stdout + res.stderr)
            self.assertIn("SI/EMC audit failed", res.stdout)

    def test_t2_f3_03_si_audit_without_strict_warns_but_passes(self) -> None:
        if not _find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "c.json", _minimal_clean_contract(project="warn_pass", layers=4))
            _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "proj"), "--no-kicad-lib"])
            pcb = tdir / "proj" / "warn_pass.kicad_pcb"
            _route_board_nets(pcb, layers=["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
            ast_b = _sexp.parse_sexp(pcb.read_text(encoding="utf-8"))
            segs = _sexp.find_all_sub(ast_b, "segment")
            target_seg = max([s for s in segs if int(_sexp.find_sub(s, "net")[1]) == 1], key=lambda s: math.hypot(float(_sexp.find_sub(s, "end")[1]) - float(_sexp.find_sub(s, "start")[1]), float(_sexp.find_sub(s, "end")[2]) - float(_sexp.find_sub(s, "start")[2])))
            ast_b.remove(target_seg)
            sx1, sy1 = float(_sexp.find_sub(target_seg, "start")[1]), float(_sexp.find_sub(target_seg, "start")[2])
            sx2, sy2 = float(_sexp.find_sub(target_seg, "end")[1]), float(_sexp.find_sub(target_seg, "end")[2])
            sw = float(_sexp.find_sub(target_seg, "width")[1])
            slay = str(_sexp.find_sub(target_seg, "layer")[1])
            snid = int(_sexp.find_sub(target_seg, "net")[1])
            sL = math.hypot(sx2 - sx1, sy2 - sy1)
            nx_, ny_ = -(sy2 - sy1) / sL * 2.0, (sx2 - sx1) / sL * 2.0
            pcb.write_text(_sexp.dump_sexp(ast_b) + "\n", encoding="utf-8")
            _inject_pcb_sexp(pcb, [
                f'(segment (start {sx1:.4f} {sy1:.4f}) (end {sx1 + nx_:.4f} {sy1 + ny_:.4f}) (width {sw}) (layer "{slay}") (net {snid}))',
                f'(segment (start {sx1 + nx_:.4f} {sy1 + ny_:.4f}) (end {sx2 + nx_:.4f} {sy2 + ny_:.4f}) (width {sw}) (layer "{slay}") (net {snid}))',
                f'(segment (start {sx2 + nx_:.4f} {sy2 + ny_:.4f}) (end {sx2:.4f} {sy2:.4f}) (width {sw}) (layer "{slay}") (net {snid}))',
            ])
            rep_dir = tdir / "rep"
            res = _run_script(
                "kicad_gate.py",
                [
                    "--sch", str(tdir / "proj" / "warn_pass.kicad_sch"),
                    "--pcb", str(pcb),
                    "--mode", "jlcpcb-4l-highspeed",
                    "--report-dir", str(rep_dir),
                ],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            audit = json.loads((rep_dir / "si_emc_audit.json").read_text(encoding="utf-8"))
            self.assertGreater(audit["summary"]["acute_or_90deg_bends"], 0)

    def test_t2_f3_04_failed_pos_or_bom_export_propagates_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sch = tdir / "x.kicad_sch"
            pcb = tdir / "x.kicad_pcb"
            sch.write_text("(kicad_sch (version 20231120))", encoding="utf-8")
            pcb.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")

            def fail_pos_bom(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1:4] in (["pcb", "export", "pos"], ["sch", "export", "bom"]):
                    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="export err")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(kicad_gate, "run_cmd", side_effect=fail_pos_bom):
                errs = kicad_gate.export_artifacts("kicad-cli", sch, pcb, "jlcpcb-2l", tdir / "exp")
            self.assertEqual(len(errs), 2)
            self.assertIn("CPL (pos) export failed", errs[0])
            self.assertIn("BOM export failed", errs[1])

    def test_t2_f3_05_missing_kicad_cli_or_missing_pcb_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            with mock.patch.object(kicad_gate, "find_kicad_cli", return_value=None):
                with mock.patch.object(sys, "argv", ["kicad_gate.py", "--sch", "a.kicad_sch", "--pcb", "b.kicad_pcb", "--report-dir", str(tdir)]):
                    self.assertEqual(kicad_gate.main(), 1)
            res = _run_script(
                "kicad_gate.py",
                ["--sch", str(tdir / "missing.kicad_sch"), "--pcb", str(tdir / "missing.kicad_pcb"), "--report-dir", str(tdir / "rep")],
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)


class TestTier2F4DruBoundaries(unittest.TestCase):
    def test_t2_f4_01_native_libeval_glob_wildcards_in_power_motor_dru(self) -> None:
        pwr_dru = (RESOURCES_DIR / "power_motor_emc.kicad_dru").read_text(encoding="utf-8")
        self.assertIn("== 'SW*'", pwr_dru)
        self.assertIn("== 'MOTOR*'", pwr_dru)
        self.assertNotIn(".matches(", pwr_dru)

    def test_t2_f4_02_power_motor_emc_dru_has_power_and_logic_clauses(self) -> None:
        pwr_dru = (RESOURCES_DIR / "power_motor_emc.kicad_dru").read_text(encoding="utf-8")
        self.assertNotIn("A.NetClass == 'POWER'", pwr_dru)
        self.assertIn("A.NetName == 'VM'", pwr_dru)
        self.assertIn("A.NetName == '+24V'", pwr_dru)
        self.assertIn("B.NetClass == 'LOGIC'", pwr_dru)

    def test_t2_f4_03_live_drc_triggers_violation_on_high_speed_4layer_dru(self) -> None:
        kicad_cli = _find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "b.kicad_pcb").write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SPI_CLK") (net 2 "SIG_B")\n'
                '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (segment (start 5 5) (end 20 5) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 5 5.3) (end 20 5.3) (width 0.2) (layer "F.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            (tdir / "b.kicad_pro").write_text(
                json.dumps(
                    {
                        "net_settings": {
                            "classes": [{"name": "Default"}, {"name": "SPI"}],
                            "netclass_assignments": {"SPI_CLK": ["SPI"]},
                            "netclass_patterns": [{"netclass": "SPI", "pattern": "SPI_CLK"}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            shutil.copy(RESOURCES_DIR / "high_speed_4layer.kicad_dru", tdir / "b.kicad_dru")
            drc_out = tdir / "drc.json"
            proc = subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "--exit-code-violations", "-o", str(drc_out), str(tdir / "b.kicad_pcb")], capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(proc.returncode, 5, msg=proc.stdout + proc.stderr)
            descs = " | ".join(v.get("description", "") for v in json.loads(drc_out.read_text(encoding="utf-8")).get("violations", []))
            self.assertIn("3W Crosstalk", descs)

    def test_t2_f4_04_live_drc_triggers_violation_on_diy_water_wash_dru(self) -> None:
        kicad_cli = _find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "d.kicad_pcb").write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                '  (net 0 "") (net 1 "SIG")\n'
                '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
                '  (segment (start 5 5) (end 20 5) (width 0.5) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            shutil.copy(RESOURCES_DIR / "diy_water_wash.kicad_dru", tdir / "d.kicad_dru")
            drc_out = tdir / "drc.json"
            proc = subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "--exit-code-violations", "-o", str(drc_out), str(tdir / "d.kicad_pcb")], capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(proc.returncode, 5, msg=proc.stdout + proc.stderr)
            descs = " | ".join(v.get("description", "") for v in json.loads(drc_out.read_text(encoding="utf-8")).get("violations", []))
            self.assertIn("DIY", descs)

    def test_t2_f4_05_emit_dru_fails_cleanly_on_nonexistent_parent_or_bad_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Missing parent directory is auto-created cleanly without Traceback
            nested_target = tdir / "no_such_dir" / "sub" / "x.kicad_dru"
            res_ok = _run_script("calc_impedance.py", ["--emit-dru", str(nested_target)])
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
            self.assertTrue(nested_target.is_file())
            self.assertNotIn("Traceback", res_ok.stderr)

            # Unwritable / file-as-parent path fails cleanly with [FAIL] and no Traceback
            blocker = tdir / "regular_file"
            blocker.write_text("blocker", encoding="utf-8")
            bad_target = blocker / "x.kicad_dru"
            res = _run_script("calc_impedance.py", ["--emit-dru", str(bad_target)])
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)
            self.assertFalse(bad_target.exists())


class TestTier2F5ImpedanceBoundaries(unittest.TestCase):
    def test_t2_f5_01_tsm_zero_matches_bare_hammerstad_jensen_exactly(self) -> None:
        st = calc_impedance.STACKUPS["jlc-4l-3313"]
        z0_coated_zero = calc_impedance.microstrip_z0(0.18, st["h_mm"], st["t_mm"], st["er"], t_sm_mm=0.0, er_sm=3.5)
        z0_bare, eeff_bare = calc_impedance._hammerstad_jensen(0.18, st["h_mm"], st["t_mm"], st["er"])
        self.assertLess(abs(z0_coated_zero - z0_bare), 1e-9)
        _, eeff_zero, _, _ = calc_impedance._microstrip_state(0.18, st["h_mm"], st["t_mm"], st["er"], t_sm_mm=0.0)
        z0_air = calc_impedance._hammerstad_jensen(0.18, st["h_mm"], st["t_mm"], 1.0)[0]
        self.assertAlmostEqual(eeff_zero, (z0_air / z0_bare) ** 2, places=12)
        _, eeff_zero_thin = calc_impedance._hammerstad_jensen(0.18, st["h_mm"], 0.0, st["er"])
        _, eeff_state_thin, _, _ = calc_impedance._microstrip_state(0.18, st["h_mm"], 0.0, st["er"], t_sm_mm=0.0)
        self.assertAlmostEqual(eeff_state_thin, eeff_zero_thin, places=12)

    def test_t2_f5_02_solder_mask_monotonicity_in_microstrip_and_cpwg(self) -> None:
        t_sm_vals = [0.0, 0.015, 0.025, 0.050]
        er_sm_vals = [2.5, 3.5, 4.5]
        for mode in ("microstrip", "cpwg"):
            widths_by_t = [
                json.loads(_run_script("calc_impedance.py", ["--mode", mode, "--solder-mask-thickness-mm", str(t), "--json"]).stdout)["single_ended"]["eeff"]
                for t in t_sm_vals
            ]
            for i in range(len(widths_by_t) - 1):
                self.assertLess(widths_by_t[i], widths_by_t[i + 1])

            eeffs_by_er = [
                json.loads(_run_script("calc_impedance.py", ["--mode", mode, "--solder-mask-er", str(e), "--json"]).stdout)["single_ended"]["eeff"]
                for e in er_sm_vals
            ]
            for i in range(len(eeffs_by_er) - 1):
                self.assertLess(eeffs_by_er[i], eeffs_by_er[i + 1])

    def test_t2_f5_03_cpwg_gap_monotonicity_and_microstrip_asymptote(self) -> None:
        st = calc_impedance.STACKUPS["jlc-4l-3313"]
        z_ms = calc_impedance.microstrip_z0(0.2, st["h_mm"], st["t_mm"], st["er"], 0.025, 3.5)
        gaps = [0.08, 0.15, 0.30, 1.0, 20.0]
        z_cpws = [calc_impedance.cpwg_z0(0.2, g, st["h_mm"], st["t_mm"], st["er"], 0.025, 3.5) for g in gaps]
        for i in range(len(z_cpws) - 1):
            self.assertLess(z_cpws[i], z_cpws[i + 1])
        self.assertAlmostEqual(z_cpws[-1], z_ms, delta=1e-3)

    def test_t2_f5_04_domain_validation_errors_exit_2(self) -> None:
        bad_invocations = [
            ["--h-mm", "0"],
            ["--er", "0.5"],
            ["--coplanar-gap-mm", "0"],
            ["--solder-mask-thickness-mm", "-0.01"],
            ["--z0", "nan"],
            ["--current-a", "0"],
        ]
        for argv in bad_invocations:
            res = _run_script("calc_impedance.py", argv)
            self.assertEqual(res.returncode, 2, msg=f"Expected exit 2 for {argv}, got {res.returncode}")

    def test_t2_f5_05_extreme_impedance_bisection_clamping(self) -> None:
        for z0 in ("5.0", "200.0"):
            res = _run_script("calc_impedance.py", ["--stackup", "jlc-4l-3313", "--z0", z0, "--json"])
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            w = json.loads(res.stdout)["single_ended"]["width_mm"]
            self.assertTrue(0.01 <= w <= 25.0)


class TestTier2F6AuditBoundaries(unittest.TestCase):
    def test_t2_f6_01_diff_skew_includes_arc_and_via_z_length(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "arc_via_skew.kicad_pcb"
            # 4-layer board thickness 1.6mm -> F.Cu to B.Cu via adds 1.6mm
            # P: 10mm segment; N: 10mm segment + quarter-circle R=2mm (pi ~ 3.1416mm) + via (1.6mm) -> skew ~ 4.74mm
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (general (thickness 1.6))\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal))\n'
                '  (net 1 "DP_P") (net 2 "DP_N")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 5) (end 10 5) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (arc (start 12 5) (mid 11.414214 6.414214) (end 10 7) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (via (at 10 7) (layers "F.Cu" "B.Cu") (net 2))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "rep.json"
            res = _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--out-json", str(out_json)])
            self.assertEqual(res.returncode, 0)
            hit = json.loads(out_json.read_text(encoding="utf-8"))["findings"]["diff_pair_skew_warnings"][0]
            self.assertAlmostEqual(hit["len_n_mm"], round(10.0 + math.pi + 1.6, 2), places=2)
            self.assertAlmostEqual(hit["skew_mm"], round(math.pi + 1.6, 2), places=2)

    def test_t2_f6_02_t_junction_vs_simple_bend_vs_acute_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "tjunc.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "CLEAN_T") (net 2 "CLEAN_X") (net 3 "ACUTE_T") (net 4 "CLK_90")\n'
                '  (segment (start 0 0) (end 10 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 0) (end 20 0) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 10 0) (end 10 10) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 0 20) (end 10 20) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 20) (end 20 20) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 20) (end 10 30) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 10 20) (end 10 10) (width 0.2) (layer "F.Cu") (net 2))\n'
                '  (segment (start 0 40) (end 10 40) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (segment (start 10 40) (end 20 40) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (segment (start 10 40) (end 13 45.196) (width 0.2) (layer "F.Cu") (net 3))\n'
                '  (segment (start 0 60) (end 10 60) (width 0.2) (layer "F.Cu") (net 4))\n'
                '  (segment (start 10 60) (end 10 70) (width 0.2) (layer "F.Cu") (net 4))\n'
                ')\n',
                encoding="utf-8",
            )
            out_json = Path(tmp) / "rep.json"
            _run_script("audit_si_emc.py", ["--pcb", str(pcb), "--out-json", str(out_json)])
            rep = json.loads(out_json.read_text(encoding="utf-8"))
            flagged_nets = sorted(f["net"] for f in rep["findings"]["acute_or_90deg_bends"])
            # Per updated SI-001 policy, deg >= 3 T-junctions (including ACUTE_T) are excluded.
            self.assertEqual(flagged_nets, ["CLK_90"])

    def test_t2_f6_03_segment_filter_threshold_0_049_vs_0_050_shifted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_ok = Path(tmp) / "s049.kicad_pcb"
            pcb_ok.write_text(
                '(kicad_pcb (version 20240108) (net 1 "CLK")\n'
                '  (segment (start 123.45 67.89) (end 123.499 67.89) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 123.499 67.89) (end 123.499 67.939) (width 0.2) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb_ok), "--strict-warnings"]).returncode, 0)

            pcb_hit = Path(tmp) / "s050.kicad_pcb"
            pcb_hit.write_text(
                '(kicad_pcb (version 20240108) (net 1 "CLK")\n'
                '  (segment (start 123.45 67.89) (end 123.50 67.89) (width 0.2) (layer "F.Cu") (net 1))\n'
                '  (segment (start 123.50 67.89) (end 123.50 67.94) (width 0.2) (layer "F.Cu") (net 1))\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb_hit), "--strict-warnings"]).returncode, 1)

    def test_t2_f6_04_liang_barsky_diagonal_keepout_and_grazing_arc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb_miss = Path(tmp) / "miss.kicad_pcb"
            pcb_miss.write_text(
                '(kicad_pcb (version 20240108) (net 1 "S") (segment (start 0 6) (end 6 0) (width 0.2) (layer "F.Cu") (net 1)))',
                encoding="utf-8",
            )
            # Box [0,0,4,4]: line x+y=6 misses x<=4, y<=4 since max x+y in box is 8... wait (0,12)->(12,0) misses [0,0,4,4]!
            pcb_miss.write_text(
                '(kicad_pcb (version 20240108) (net 1 "S") (segment (start 0 12) (end 12 0) (width 0.2) (layer "F.Cu") (net 1)))',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb_miss), "--keepout", "0,0,4,4", "--strict"]).returncode, 0)

            pcb_hit = Path(tmp) / "hit.kicad_pcb"
            pcb_hit.write_text(
                '(kicad_pcb (version 20240108) (net 1 "S") (segment (start 0 6) (end 6 0) (width 0.2) (layer "F.Cu") (net 1)))',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb_hit), "--keepout", "0,0,4,4", "--strict"]).returncode, 1)

            r = 50.0
            xm = r * math.cos(math.pi / 4)
            ym = r * math.sin(math.pi / 4)
            pcb_arc = Path(tmp) / "grazing_arc.kicad_pcb"
            pcb_arc.write_text(
                f'(kicad_pcb (version 20240108) (net 1 "RF") (arc (start {r} 0) (mid {xm} {ym}) (end 0 {r}) (width 0.2) (layer "F.Cu") (net 1)))',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb_arc), "--keepout", "49.91,2.0,52.0,3.0", "--strict"]).returncode, 1)

    def test_t2_f6_05_decoupling_rotated_pad_dist_bulk_dnp_and_cli_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "caps.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (net 1 "GND") (net 2 "+3V3")\n'
                '  (footprint "P:IC" (layer "F.Cu") (at 50 50 90)\n'
                '    (property "Reference" "U1") (property "Value" "MCU")\n'
                '    (pad "1" smd rect (at 20 0) (net 2 "+3V3")) (pad "2" smd rect (at -20 0) (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "P:C" (layer "F.Cu") (at 50 26 180)\n'
                '    (property "Reference" "C1") (property "Value" "100nF")\n'
                '    (pad "1" smd rect (at 0 -2) (net 2 "+3V3")) (pad "2" smd rect (at 0 2) (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "P:C" (layer "F.Cu") (at 10 10 0)\n'
                '    (property "Reference" "C2") (property "Value" "4u7")\n'
                '    (pad "1" smd rect (at -1 0) (net 2 "+3V3")) (pad "2" smd rect (at 1 0) (net 1 "GND"))\n'
                '  )\n'
                '  (footprint "P:C" (layer "F.Cu") (at 10 20 0) (attr smd dnp)\n'
                '    (property "Reference" "C3") (property "Value" "100nF")\n'
                '    (pad "1" smd rect (at -1 0) (net 2 "+3V3")) (pad "2" smd rect (at 1 0) (net 1 "GND"))\n'
                '  )\n'
                ')\n',
                encoding="utf-8",
            )
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb), "--max-cap-dist-mm", "15.0", "--strict"]).returncode, 0)
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(FIXTURES_DIR / "negative_malformed.kicad_pcb")]).returncode, 1)
            self.assertEqual(_run_script("audit_si_emc.py", ["--pcb", str(pcb), "--keepout", "1,2,3"]).returncode, 1)


class TestTier2F7OptimizeOutPcbBoundaries(unittest.TestCase):
    def test_t2_f7_01_preserves_at_variants_including_unlocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_pcb = Path(tmp) / "at_shapes.kicad_pcb"
            res = _run_script("optimize_placement.py", ["--pcb", str(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"), "--out-pcb", str(out_pcb)])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            by_ref = _fp_by_ref(_sexp.parse_sexp(out_pcb.read_text(encoding="utf-8")))
            r1_at = _sexp.find_sub(by_ref["R1"], "at")
            c1_at = _sexp.find_sub(by_ref["C1"], "at")
            self.assertEqual(len(r1_at), 5)
            self.assertEqual(str(r1_at[4]), "unlocked")
            self.assertEqual(len(c1_at), 5)
            self.assertEqual(str(c1_at[4]), "unlocked")

    def test_t2_f7_02_locked_variants_h1_locked_yes_bare_locked_and_cli_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_pcb = Path(tmp) / "locks.kicad_pcb"
            res = _run_script(
                "optimize_placement.py",
                ["--pcb", str(FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"), "--lock", "U1", "--out-pcb", str(out_pcb)],
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            by_ref = _fp_by_ref(_sexp.parse_sexp(out_pcb.read_text(encoding="utf-8")))
            self.assertEqual(_fp_at(by_ref["H1"]), (5.0, 5.0, 45.0))
            self.assertEqual(_fp_at(by_ref["J1"]), (90.0, 70.0, 33.5))
            self.assertEqual(_fp_at(by_ref["J2"]), (85.0, 15.0, 90.0))
            self.assertEqual(_fp_at(by_ref["U1"])[:2], (15.0, 15.0))

    def test_t2_f7_03_duplicate_ref_and_legacy_fp_text_mutated_distinctly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_pcb = FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"
            orig_ast = _sexp.parse_sexp(src_pcb.read_text(encoding="utf-8"))
            init_dups = [
                _fp_at(fp)[:2]
                for fp in _sexp.find_all_sub(orig_ast, "footprint")
                if str(fp[1]) in ("Test:Dup1", "Test:Dup2")
            ]
            self.assertEqual(len(init_dups), 2)

            out_pcb = Path(tmp) / "dup.kicad_pcb"
            res = _run_script("optimize_placement.py", ["--pcb", str(src_pcb), "--seed", "42", "--out-pcb", str(out_pcb)])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            ast = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))
            dups = [fp for fp in _sexp.find_all_sub(ast, "footprint") if str(fp[1]) in ("Test:Dup1", "Test:Dup2")]
            self.assertEqual(len(dups), 2)
            pos0 = _fp_at(dups[0])[:2]
            pos1 = _fp_at(dups[1])[:2]
            self.assertNotEqual(pos0, pos1)
            self.assertNotEqual(pos0, init_dups[0], msg="Test:Dup1 (REF**) did not move from initial position")
            self.assertNotEqual(pos1, init_dups[1], msg="Test:Dup2 (REF**) did not move from initial position")

    def test_t2_f7_04_degenerate_0_1_all_locked_pcbs_exit_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for idx, body in enumerate((
                '(kicad_pcb (version 20240108) (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts")))\n',
                '(kicad_pcb (version 20240108) (net 1 "GND") (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts")) (footprint "T:A" (layer "F.Cu") (at 20 20 0) (property "Reference" "U1") (pad "1" smd rect (at 0 0) (size 1 1) (net 1 "GND"))))\n',
                '(kicad_pcb (version 20240108) (gr_rect (start 0 0) (end 40 40) (layer "Edge.Cuts")) (footprint "T:H" (layer "F.Cu") (at 10 10 0) (property "Reference" "H1")))\n',
            )):
                inp = Path(tmp) / f"deg_{idx}.kicad_pcb"
                out = Path(tmp) / f"deg_{idx}_out.kicad_pcb"
                inp.write_text(body, encoding="utf-8")
                res = _run_script("optimize_placement.py", ["--pcb", str(inp), "--out-pcb", str(out)])
                self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
                self.assertTrue(out.is_file())

    def test_t2_f7_05_malformed_and_empty_pcb_exit_1_without_broken_out_pcb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_out = Path(tmp) / "should_not_exist.kicad_pcb"
            res = _run_script(
                "optimize_placement.py",
                ["--pcb", str(FIXTURES_DIR / "negative_malformed.kicad_pcb"), "--out-pcb", str(bad_out)],
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)
            self.assertFalse(bad_out.exists())


class TestTier2F8OptimizeModelBoundaries(unittest.TestCase):
    def test_t2_f8_01_opposite_layer_overlap_0_vs_same_layer_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            opp = Path(tmp) / "opp.kicad_pcb"
            opp.write_text(
                '(kicad_pcb (version 20240108) (gr_rect (start 0 0) (end 50 50) (layer "Edge.Cuts"))\n'
                '  (footprint "T:1" (layer "F.Cu") (at 25 25 0) (property "Reference" "U1") (fp_rect (start -4 -4) (end 4 4) (layer "F.CrtYd")))\n'
                '  (footprint "T:2" (layer "B.Cu") (at 25 25 0) (property "Reference" "U2") (fp_rect (start -4 -4) (end 4 4) (layer "B.CrtYd")))\n'
                ')\n',
                encoding="utf-8",
            )
            same = Path(tmp) / "same.kicad_pcb"
            same.write_text(
                '(kicad_pcb (version 20240108) (gr_rect (start 0 0) (end 50 50) (layer "Edge.Cuts"))\n'
                '  (footprint "T:1" (layer "F.Cu") (at 25 25 0) (property "Reference" "U1") (fp_rect (start -4 -4) (end 4 4) (layer "F.CrtYd")))\n'
                '  (footprint "T:2" (layer "F.Cu") (at 25 25 0) (property "Reference" "U2") (fp_rect (start -4 -4) (end 4 4) (layer "F.CrtYd")))\n'
                ')\n',
                encoding="utf-8",
            )
            w = optimize_placement.MODE_WEIGHTS["balanced"]
            p_opp = optimize_placement.extract_placement_problem(opp, set())
            self.assertEqual(optimize_placement.evaluate_state(p_opp, [(c["x"], c["y"], c["rot"]) for c in p_opp["components"]], w)["overlaps"], 0)
            p_same = optimize_placement.extract_placement_problem(same, set())
            self.assertEqual(optimize_placement.evaluate_state(p_same, [(c["x"], c["y"], c["rot"]) for c in p_same["components"]], w)["overlaps"], 1)

    def test_t2_f8_02_jmp_exemption_and_y_down_ccw_rotation(self) -> None:
        prob = optimize_placement.extract_placement_problem(FIXTURES_DIR / "golden_rounded_edge_cuts.kicad_pcb", set())
        by_ref = {c["ref"]: c for c in prob["components"]}
        # JMP1 overlaps U1 at (30, 22) -> JMP1 is exempt
        st = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
        # Move R1 away from U1 so only JMP1 overlaps U1
        for idx, c in enumerate(prob["components"]):
            if c["ref"] == "R1":
                st[idx] = (50.0, 22.0, 0.0)
        self.assertEqual(optimize_placement.evaluate_state(prob, st, optimize_placement.MODE_WEIGHTS["balanced"])["overlaps"], 0)

        # Asymmetric courtyard rotation: R1 has [-1.5, -1.0]..[1.5, 1.0]; check 90 deg CCW
        r1 = by_ref["R1"]
        b90 = optimize_placement.comp_bbox(r1, 20.0, 20.0, 90.0)
        self.assertAlmostEqual(b90[2] - b90[0], 2.0, places=5)
        self.assertAlmostEqual(b90[3] - b90[1], 3.0, places=5)

    def test_t2_f8_03_gr_poly_concave_notch_and_cutout_hole_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cutout = Path(tmp) / "cutout.kicad_pcb"
            cutout.write_text(
                '(kicad_pcb (version 20240108)\n'
                '  (gr_rect (start 0 0) (end 80 80) (layer "Edge.Cuts"))\n'
                '  (gr_poly (pts (xy 30 30) (xy 50 30) (xy 50 50) (xy 30 50)) (layer "Edge.Cuts"))\n'
                '  (footprint "T:U1" (layer "F.Cu") (at 40 40 0) (property "Reference" "U1") (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd")))\n'
                ')\n',
                encoding="utf-8",
            )
            prob = optimize_placement.extract_placement_problem(cutout, set())
            w = optimize_placement.MODE_WEIGHTS["balanced"]
            self.assertEqual(optimize_placement.evaluate_state(prob, [(40.0, 40.0, 0.0)], w)["outline_violations"], 1)
            self.assertEqual(optimize_placement.evaluate_state(prob, [(15.0, 15.0, 0.0)], w)["outline_violations"], 0)

    def test_t2_f8_04_gr_arc_circle_outline_and_0402_pad_fallback_bbox(self) -> None:
        prob = optimize_placement.extract_placement_problem(FIXTURES_DIR / "golden_rounded_edge_cuts.kicad_pcb", set())
        by_ref = {c["ref"]: c for c in prob["components"]}
        c1_sb = optimize_placement.comp_side_bboxes(by_ref["C1"], 30.0, 22.0, 0.0)
        self.assertIn("B.Cu", c1_sb)
        # C1 has no B.CrtYd -> pad bbox [-0.75..0.75] x [-0.3..0.3] + 0.25mm margin -> 2.0 x 1.1 mm
        self.assertAlmostEqual(c1_sb["B.Cu"][2] - c1_sb["B.Cu"][0], 2.0, places=5)
        self.assertAlmostEqual(c1_sb["B.Cu"][3] - c1_sb["B.Cu"][1], 1.1, places=5)
        # Corner (0.5, 0.5) is outside rounded corner arc of radius 5 at (5,5)
        w = optimize_placement.MODE_WEIGHTS["balanced"]
        c1_idx = [i for i, c in enumerate(prob["components"]) if c["ref"] == "C1"][0]
        st = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
        st[c1_idx] = (0.5, 0.5, 0.0)
        self.assertGreaterEqual(optimize_placement.evaluate_state(prob, st, w)["outline_violations"], 1)

    def test_t2_f8_05_incremental_evaluator_100_random_steps_parity(self) -> None:
        prob = optimize_placement.extract_placement_problem(FIXTURES_DIR / "golden_rounded_edge_cuts.kicad_pcb", set())
        comps = prob["components"]
        movable = [i for i, c in enumerate(comps) if not c["locked"]]
        weights = optimize_placement.MODE_WEIGHTS["zero-jumper"]
        ev = optimize_placement.IncrementalEvaluator(prob, [(c["x"], c["y"], c["rot"]) for c in comps], weights)
        rng = random.Random(2026)
        for step in range(100):
            changes: dict[int, tuple[float, float, float]] = {}
            if step % 3 == 0 and len(movable) >= 2:
                i1, i2 = rng.sample(movable, 2)
                changes[i1] = (ev.state[i2][0], ev.state[i2][1], rng.choice([0.0, 90.0, 180.0, 270.0]))
                changes[i2] = (ev.state[i1][0], ev.state[i1][1], ev.state[i2][2])
            else:
                idx = rng.choice(movable)
                changes[idx] = (rng.uniform(5.0, 55.0), rng.uniform(5.0, 40.0), rng.choice([0.0, 90.0, 180.0, 270.0]))
            undo = ev.apply_moves(changes)
            full = optimize_placement.evaluate_state(prob, ev.state, weights)
            inc = ev.metrics()
            for k in ("crossings", "overlaps", "outline_violations"):
                self.assertEqual(inc[k], full[k])
            for k in ("hpwl_mm", "bbox_area_mm2", "score"):
                self.assertLess(abs(inc[k] - full[k]), 1e-6)
            if step % 4 == 1:
                cloned = ev.clone()
                self.assertEqual(cloned.metrics(), full)
                ev.rollback(undo)
                self.assertEqual(ev.metrics(), optimize_placement.evaluate_state(prob, ev.state, weights))


class TestTier2F9ScaffoldBoundaries(unittest.TestCase):
    def test_t2_f9_01_non_canonical_netclass_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run_script(
                "scaffold_kicad.py",
                ["--contract", str(FIXTURES_DIR / "negative_noncanonical_netclass.json"), "--out-dir", str(Path(tmp) / "out")],
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertIn("Non-canonical NetClass", res.stdout)

    def test_t2_f9_02_malformed_json_dup_ref_invalid_layer_nan_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            bad_json = tdir / "bad.json"
            bad_json.write_text("{bad", encoding="utf-8")
            dup_ref = _write_json(tdir / "dup.json", {
                "project": "dup",
                "components": [
                    {"ref": "R1", "footprint": "R_0805", "pins": {"1": "A", "2": "B"}},
                    {"ref": "R1", "footprint": "R_0805", "pins": {"1": "A", "2": "B"}},
                ],
            })
            bad_comp_layer = _write_json(tdir / "bad_clayer.json", {
                "project": "bcl",
                "components": [{"ref": "R1", "layer": "In1.Cu", "footprint": "R_0805"}],
            })
            bad_layers = _write_json(tdir / "bad_layers.json", {
                "project": "bl",
                "board": {"layers": 3},
            })
            bad_coord = tdir / "bad_coord.json"
            bad_coord.write_text('{"project": "bc", "components": [{"ref": "R1", "x_mm": true}]}', encoding="utf-8")

            for p in (bad_json, dup_ref, bad_comp_layer, bad_layers, bad_coord):
                res = _run_script("scaffold_kicad.py", ["--contract", str(p), "--out-dir", str(tdir / p.stem)])
                self.assertEqual(res.returncode, 1, msg=f"{p.name}: {res.stdout} {res.stderr}")
                self.assertIn("[FAIL]", res.stdout)
                self.assertNotIn("Traceback", res.stderr)

    def test_t2_f9_03_conflicting_or_incomplete_cli_flags_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "ok.json", _minimal_clean_contract())
            for argv in (
                ["--contract", str(cpath), "--out-dir", str(tdir / "a"), "--out-sch", str(tdir / "a.kicad_sch")],
                ["--contract", str(cpath), "--out-sch", str(tdir / "a.kicad_sch")],
                ["--out-dir", str(tdir / "a")],
            ):
                res = _run_script("scaffold_kicad.py", argv)
                self.assertEqual(res.returncode, 1, msg=f"{argv}: {res.stdout}")
                self.assertIn("[FAIL]", res.stdout)

    def test_t2_f9_04_b_cu_mirroring_dnp_locked_and_lib_id_pin_unification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = {
                "project": "mirror_dnp",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 2},
                "components": [
                    {"ref": "U1", "value": "PA", "lib_id": "Custom:Shared", "footprint": "Package_SO:SOIC-8", "x_mm": 20, "y_mm": 20, "pins": {"1": "VCC", "2": "GND"}},
                    {"ref": "U2", "value": "PB", "lib_id": "Custom:Shared", "footprint": "Package_SO:SOIC-8", "x_mm": 40, "y_mm": 20, "pins": {"1": "VCC", "3": "SIG"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805", "x_mm": 30, "y_mm": 30, "layer": "B.Cu", "locked": True, "pins": {"1": "VCC", "2": "GND"}},
                    {"ref": "C_OPT", "value": "100nF", "footprint": "Capacitor_SMD:C_0603", "x_mm": 35, "y_mm": 30, "dnp": True, "pins": {"1": "VCC", "2": "GND"}},
                ],
            }
            cpath = _write_json(tdir / "c.json", contract)
            res = _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "out"), "--no-kicad-lib"])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            pcb_ast = _sexp.parse_sexp((tdir / "out" / "mirror_dnp.kicad_pcb").read_text(encoding="utf-8"))
            sch_ast = _sexp.parse_sexp((tdir / "out" / "mirror_dnp.kicad_sch").read_text(encoding="utf-8"))
            by_ref = _fp_by_ref(pcb_ast)

            r2 = by_ref["R2"]
            self.assertEqual(_sexp.find_sub(r2, "layer"), ["layer", "B.Cu"])
            self.assertEqual(_sexp.find_sub(r2, "locked"), ["locked", "yes"])
            for prop in _sexp.find_all_sub(r2, "property"):
                self.assertTrue(str(_sexp.find_sub(prop, "layer")[1]).startswith("B."))
                self.assertIn("mirror", _sexp.find_sub(_sexp.find_sub(prop, "effects"), "justify")[1:])

            c_opt_attr = _sexp.find_sub(by_ref["C_OPT"], "attr")
            self.assertEqual(c_opt_attr, ["attr", "smd", "dnp"])

            lib_sym = _sexp.find_sub(_sexp.find_sub(sch_ast, "lib_symbols"), "symbol")
            unit_sub = [s for s in _sexp.find_all_sub(lib_sym, "symbol") if str(s[1]).endswith("_1_1")][0]
            self.assertEqual(len(_sexp.find_all_sub(unit_sub, "pin")), 3)

    def test_t2_f9_05_poly_outline_pth_npth_holes_and_both_keepout_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = {
                "project": "poly_ko_holes",
                "board": {
                    "layers": 2,
                    "outline": "poly",
                    "outline_points_mm": [[0, 0], [60, 0], [60, 20], [40, 20], [40, 40], [0, 40]],
                },
                "components": [],
                "mounting_holes": [
                    {"ref": "H1", "x_mm": 5, "y_mm": 5, "drill_mm": 3.2, "net": "GND"},
                    {"ref": "H2", "x_mm": 5, "y_mm": 35, "drill_mm": 3.2},
                ],
                "keepouts": [
                    [10, 10, 20, 20],
                    {"name": "KO_POLY", "points_mm": [[25, 5], [35, 5], [35, 15]], "disallow": ["tracks", "vias"]},
                ],
            }
            cpath = _write_json(tdir / "c.json", contract)
            res = _run_script("scaffold_kicad.py", ["--contract", str(cpath), "--out-dir", str(tdir / "out"), "--no-kicad-lib"])
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            pcb_ast = _sexp.parse_sexp((tdir / "out" / "poly_ko_holes.kicad_pcb").read_text(encoding="utf-8"))
            self.assertEqual(len([g for g in _sexp.find_all_sub(pcb_ast, "gr_poly") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"]), 1)
            by_ref = _fp_by_ref(pcb_ast)
            self.assertEqual(str(_sexp.find_sub(by_ref["H1"], "pad")[2]), "thru_hole")
            self.assertEqual(str(_sexp.find_sub(by_ref["H2"], "pad")[2]), "np_thru_hole")
            self.assertEqual(len(_sexp.find_all_sub(pcb_ast, "zone")), 2)
            # Without netclasses key, .kicad_pro is NOT emitted
            self.assertFalse((tdir / "out" / "poly_ko_holes.kicad_pro").exists())

if __name__ == "__main__":
    unittest.main()
