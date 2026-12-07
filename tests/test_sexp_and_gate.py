#!/usr/bin/env python3
"""Unit tests for scripts/_sexp.py (F1) and scripts/kicad_gate.py (F2, F3)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import scripts._sexp as sexp_pkg  # noqa: E402
import _sexp as sexp_direct  # noqa: E402
from scripts import kicad_gate  # noqa: E402
from scripts._sexp import (  # noqa: E402
    QuotedStr,
    dump_sexp,
    dump_sexp_all,
    find_all_sub,
    find_sub,
    format_sexp,
    is_gnd_name,
    parse_sexp,
    parse_sexp_all,
    parse_xy,
    resolve_net_name,
)


class TestSexpParserAndSerializer(unittest.TestCase):
    def test_dual_import_identity_both_orders(self) -> None:
        self.assertIs(sexp_pkg, sexp_direct)
        self.assertIs(sexp_pkg.QuotedStr, sexp_direct.QuotedStr)

        for script in (
            "import sys; sys.path.insert(0, 'scripts'); import scripts._sexp as a, _sexp as b; assert a is b and a.QuotedStr is b.QuotedStr",
            "import sys; sys.path.insert(0, 'scripts'); import _sexp as b, scripts._sexp as a; assert a is b and a.QuotedStr is b.QuotedStr",
            "import sys; sys.path.insert(0, 'scripts'); import _sexp; import scripts._sexp; assert _sexp is scripts._sexp and _sexp.QuotedStr is scripts._sexp.QuotedStr",
        ):
            res = subprocess.run(
                [sys.executable, "-c", script],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"Failed dual import ({script}): {res.stderr}")

    def test_quoted_str_semantics(self) -> None:
        q = QuotedStr("F.Cu")
        self.assertIsInstance(q, str)
        self.assertIsInstance(q, QuotedStr)
        self.assertEqual(q, "F.Cu")
        self.assertEqual({QuotedStr("k"): 1}["k"], 1)
        self.assertEqual(json.dumps(QuotedStr("v")), '"v"')
        self.assertEqual(repr(QuotedStr("a")), "QuotedStr('a')")

    def test_bom_comments_and_quotes_preserved(self) -> None:
        src = (
            '\ufeff; Leading semicolon comment\r\n'
            '# Leading hash comment\r\n'
            '(kicad_pcb ; trailing inline comment\r\n'
            '  (net 1 "#PWR01") # inline hash\r\n'
            '  (property "URL" "http://a.com?x=1;y=2#frag")\r\n'
            '  (property "Parens" "a(b)c")\r\n'
            ')\r\n'
        )
        ast = parse_sexp(src)
        self.assertEqual(ast[0], "kicad_pcb")
        net_node = find_sub(ast, "net")
        self.assertIsNotNone(net_node)
        self.assertEqual(net_node[2], "#PWR01")
        self.assertIsInstance(net_node[2], QuotedStr)

        props = find_all_sub(ast, "property")
        self.assertEqual(props[0][2], "http://a.com?x=1;y=2#frag")
        self.assertEqual(props[1][2], "a(b)c")

    def test_escapes_round_trip(self) -> None:
        src = r'(property "Esc" "line1\nline2\r\n\t\"q\"\\bs")'
        ast = parse_sexp(src)
        val = ast[2]
        self.assertIsInstance(val, QuotedStr)
        self.assertEqual(val, 'line1\nline2\r\n\t"q"\\bs')
        dumped = dump_sexp(ast)
        reparsed = parse_sexp(dumped)
        self.assertEqual(reparsed, ast)
        self.assertIsInstance(reparsed[2], QuotedStr)

    def test_empty_and_comment_only_inputs(self) -> None:
        for text in ("", "   \r\n\t  ", "; only semicolon\n# only hash\r\n", "\ufeff\n# bom + comment"):
            self.assertEqual(parse_sexp(text), [])
            self.assertEqual(parse_sexp_all(text), [])
        self.assertEqual(parse_sexp("()"), [])
        self.assertEqual(parse_sexp_all("()"), [[]])

    def test_unbalanced_and_unterminated_errors(self) -> None:
        for bad in (
            "(kicad_pcb (net 1",
            "(kicad_pcb))",
            ")",
            '(net 1 "unterminated)',
            '(net 1 "trailing\\',
            r'(net 1 "escaped\"',
            "(valid) (broken",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_sexp(bad)
                with self.assertRaises(ValueError):
                    parse_sexp_all(bad)

    def test_multi_form_and_real_dru_round_trip(self) -> None:
        multi = '(version 1)\n# comment\n(rule "R1" (layer F.Cu))'
        forms = parse_sexp_all(multi)
        self.assertEqual(len(forms), 2)
        self.assertEqual(parse_sexp(multi), ["version", "1"])
        dumped = dump_sexp_all(forms)
        self.assertEqual(parse_sexp_all(dumped), forms)

        dru_path = REPO_ROOT / "resources" / "high_speed_4layer.kicad_dru"
        dru_forms = parse_sexp_all(dru_path.read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(dru_forms), 5)
        self.assertEqual(dru_forms[0], ["version", "1"])
        self.assertEqual(parse_sexp_all(dump_sexp_all(dru_forms)), dru_forms)

    def test_kicad_pcb_round_trip_and_in_place_mutation(self) -> None:
        pcb_src = """(kicad_pcb (version 20240108)
  (net 0 "")
  (net 1 "GND")
  (footprint "Resistor_SMD:R_0805_2012Metric"
    (layer "F.Cu")
    (at 10 20 90 unlocked)
    (property "Reference" "R1")
    (pad "1" smd rect (at -1 0) (size 1.2 1.4) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "GND"))
  )
  (segment (start 10 20) (end 15 20) (width 0.25) (layer "B.Cu") (net 1))
  (arc (start 15 20) (mid 16 21) (end 17 20) (width 0.25) (layer "B.Cu") (net 1))
  (zone (net 1) (net_name "GND") (layers "F.Cu" "B.Cu") (polygon (pts (xy 0 0) (xy 10 0) (xy 10 10))))
)"""
        ast = parse_sexp(pcb_src)
        dumped = dump_sexp(ast)
        reparsed = parse_sexp(dumped)
        self.assertEqual(reparsed, ast)

        # Verify QuotedStr preserved on empty net & layer names
        nets = find_all_sub(reparsed, "net")
        self.assertIsInstance(nets[0][2], QuotedStr)
        self.assertEqual(nets[0][2], "")

        # In-place mutation of footprint (at x y rot) with floats/edge numbers
        fp = find_sub(reparsed, "footprint")
        at_node = find_sub(fp, "at")
        at_node[1] = -0.0
        at_node[2] = 1e-7
        at_node[3] = 180.0
        mutated_text = dump_sexp(reparsed)
        self.assertNotIn("-0.0", mutated_text)
        self.assertNotIn("1e-07", mutated_text.lower())
        self.assertIn("(at 0 0.0000001 180 unlocked)", mutated_text)

        reparsed2 = parse_sexp(mutated_text)
        fp2 = find_sub(reparsed2, "footprint")
        self.assertEqual(find_sub(fp2, "at"), ["at", "0", "0.0000001", "180", "unlocked"])

    def test_dump_sexp_quoting_and_formatting_edges(self) -> None:
        self.assertIs(format_sexp, dump_sexp)
        self.assertEqual(dump_sexp("atom"), "atom")
        self.assertEqual(dump_sexp([]), "()")
        node = ["node", "", "a b", "a(b)", "a#b", "a;b", "a\\b", 'a"b', 42, True]
        dumped = dump_sexp(node)
        self.assertEqual(
            dumped,
            '(node "" "a b" "a(b)" "a#b" "a;b" "a\\\\b" "a\\"b" 42 true)',
        )
        self.assertEqual(parse_sexp(dumped), [
            "node",
            QuotedStr(""),
            QuotedStr("a b"),
            QuotedStr("a(b)"),
            QuotedStr("a#b"),
            QuotedStr("a;b"),
            QuotedStr("a\\b"),
            QuotedStr('a"b'),
            "42",
            "true",
        ])
        with self.assertRaises(ValueError):
            dump_sexp(float("nan"))
        with self.assertRaises(ValueError):
            dump_sexp(float("inf"))

    def test_tree_and_kicad_helpers(self) -> None:
        fp = parse_sexp(
            '(footprint "R" (at 10 20 90) (pad "1" smd rect (at -1 0)) (pad "2" smd rect (at 1 0)))'
        )
        self.assertEqual(find_sub(fp, "at"), ["at", "10", "20", "90"])
        self.assertEqual(find_all_sub(fp, "at"), [["at", "10", "20", "90"]])
        self.assertEqual(len(find_all_sub(fp, "pad")), 2)
        self.assertIsNone(find_sub(None, "at"))  # type: ignore[arg-type]
        self.assertEqual(find_all_sub("not_a_list", "at"), [])  # type: ignore[arg-type]

        self.assertEqual(parse_xy(["start", "1.5", "-2.25"]), (1.5, -2.25))
        self.assertEqual(parse_xy(["at", 10, 20, 90]), (10.0, 20.0))
        self.assertIsNone(parse_xy(None))
        self.assertIsNone(parse_xy(["at", "10"]))
        self.assertIsNone(parse_xy(["at", ["10"], "20"]))
        self.assertIsNone(parse_xy(["at", True, "20"]))

        for gnd in ("GND", "AGND", "DGND", "PGND", "SGND", "VSS", "AVSS", "DVSS", "PVSS", "GND_ISO", "/GND_PWR", "/Power/AGND"):
            self.assertTrue(is_gnd_name(gnd), msg=f"Expected GND match for {gnd}")
        for non_gnd in ("SIG_A", "+3V3", "", None):
            self.assertFalse(is_gnd_name(non_gnd))  # type: ignore[arg-type]

        nets = {0: QuotedStr(""), 1: QuotedStr("GND")}
        self.assertEqual(resolve_net_name("1", nets), "GND")
        self.assertEqual(type(resolve_net_name("1", nets)), str)
        self.assertEqual(resolve_net_name("0", nets), "")
        self.assertEqual(resolve_net_name("99", nets), "99")
        self.assertEqual(resolve_net_name("SIG", nets), "SIG")
        self.assertEqual(resolve_net_name(None, nets), "")  # type: ignore[arg-type]


class TestKicadGate(unittest.TestCase):
    def test_static_no_regex_and_no_backslash_concat(self) -> None:
        src = (SCRIPTS_DIR / "kicad_gate.py").read_text(encoding="utf-8")
        self.assertNotIn("import re", src)
        self.assertNotIn("re.search", src)
        self.assertNotIn("re.findall", src)
        self.assertNotIn('+ "\\\\"', src)
        self.assertNotIn("+ '\\\\'", src)

    def test_check_diy_water_wash_ast_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "board.kicad_pcb"

            # 1. Clean single-sided B.Cu board (segment, arc, zone on B.Cu + keepout zone spanning F.Cu/B.Cu)
            pcb.write_text(
                """(kicad_pcb (version 20240108)
  (segment (start 0 0) (end 10 0) (width 0.8) (layer "B.Cu") (net 1))
  (arc (start 10 0) (mid 12 2) (end 14 0) (width 0.85) (layer "B.Cu") (net 1))
  (zone (net 1) (net_name "GND") (layer "B.Cu") (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20))))
  (zone (net 0) (layers "F.Cu" "B.Cu") (keepout (tracks not_allowed) (vias not_allowed)) (polygon (pts (xy 1 1) (xy 2 1) (xy 2 2))))
)""",
                encoding="utf-8",
            )
            self.assertEqual(kicad_gate.check_diy_water_wash(pcb, 0.8), [])

            # 2. F.Cu segment (with nested (start ...) before (layer "F.Cu"))
            pcb.write_text(
                '(kicad_pcb (version 20240108) (segment (start 0 0) (end 10 0) (width 0.8) (layer "F.Cu") (net 1)))',
                encoding="utf-8",
            )
            errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
            self.assertEqual(len(errs), 1)
            self.assertIn("segment", errs[0].lower())
            self.assertIn("F.Cu", errs[0])

            # 3. F.Cu arc
            pcb.write_text(
                '(kicad_pcb (version 20240108) (arc (start 0 0) (mid 2 2) (end 4 0) (width 0.8) (layer "F.Cu") (net 1)))',
                encoding="utf-8",
            )
            errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
            self.assertEqual(len(errs), 1)
            self.assertIn("arc", errs[0].lower())
            self.assertIn("F.Cu", errs[0])

            # 4. F.Cu zone via (layer "F.Cu"), (layers "F.Cu" "B.Cu"), and (layers "*.Cu")
            for zone_layer_expr in ('(layer "F.Cu")', '(layers "F.Cu" "B.Cu")', '(layers "*.Cu")'):
                pcb.write_text(
                    f'(kicad_pcb (version 20240108) (zone (net 1) {zone_layer_expr} (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5)))))',
                    encoding="utf-8",
                )
                errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
                self.assertEqual(len(errs), 1, msg=f"Expected F.Cu zone error for {zone_layer_expr}")
                self.assertIn("zone", errs[0].lower())
                self.assertIn("F.Cu", errs[0])

            # 5. Thin segment, thin arc, and (stroke (width ...)) fallback on B.Cu
            for trace_expr in (
                '(segment (start 0 0) (end 5 0) (width 0.5) (layer "B.Cu"))',
                '(arc (start 0 0) (mid 1 1) (end 2 0) (width 0.4) (layer "B.Cu"))',
                '(segment (start 0 0) (end 5 0) (stroke (width 0.3)) (layer "B.Cu"))',
            ):
                pcb.write_text(f"(kicad_pcb (version 20240108) {trace_expr})", encoding="utf-8")
                errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
                self.assertEqual(len(errs), 1)
                self.assertIn("below DIY water-wash minimum", errs[0])

            # 6. Invalid S-expression yields clean error
            pcb.write_text("(kicad_pcb (segment (start 0 0)", encoding="utf-8")
            errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
            self.assertEqual(len(errs), 1)
            self.assertIn("parse", errs[0].lower())

            # 7. T5-02: In1.Cu segment/arc/zone and via must all be flagged on single-sided DIY boards
            for label, body, needle in (
                ("in1_seg", '(segment (start 0 0) (end 10 0) (width 0.8) (layer "In1.Cu") (net 1))', "In1.Cu"),
                ("in1_arc", '(arc (start 0 0) (mid 2 2) (end 4 0) (width 0.8) (layer "In1.Cu") (net 1))', "In1.Cu"),
                ("in1_zone1", '(zone (net 1) (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))', "In1.Cu"),
                ("in1_zone2", '(zone (net 1) (layers "B.Cu" "In1.Cu") (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))', "In1.Cu"),
                ("via", '(via (at 10 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))', "via"),
            ):
                pcb.write_text(f"(kicad_pcb (version 20240108) {body})", encoding="utf-8")
                errs = kicad_gate.check_diy_water_wash(pcb, 0.8)
                self.assertEqual(len(errs), 1, msg=f"Expected violation for {label}, got {errs}")
                self.assertIn(needle, errs[0], msg=f"Expected '{needle}' in {errs[0]}")

    def test_export_artifacts_paths_and_smt_deliverables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sch_path = root / "demo.kicad_sch"
            pcb_path = root / "demo.kicad_pcb"
            sch_path.write_text('(kicad_sch (version 20231120) (generator "eeschema"))', encoding="utf-8")
            pcb_path.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")

            # A. diy-water-wash mode
            recorded_ww: list[list[str]] = []

            def fake_run_ok(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                recorded_ww.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            exp_ww = root / "exp_ww"
            with patch.object(kicad_gate, "run_cmd", side_effect=fake_run_ok):
                errs = kicad_gate.export_artifacts("kicad-cli", sch_path, pcb_path, "diy-water-wash", exp_ww)
            self.assertEqual(errs, [])
            for cmd in recorded_ww:
                for arg in cmd:
                    self.assertFalse(arg.endswith("\\"), msg=f"Trailing backslash in arg: {arg}")
            drill_cmds = [c for c in recorded_ww if c[1:4] == ["pcb", "export", "drill"]]
            self.assertEqual(len(drill_cmds), 1)
            self.assertEqual(drill_cmds[0][drill_cmds[0].index("-o") + 1], str(exp_ww))

            # A2. KiCad 8.0 fallback when --mode-single is rejected
            recorded_ww8: list[list[str]] = []

            def fake_run_kicad8_pdf(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                recorded_ww8.append(cmd)
                if cmd[1:4] == ["pcb", "export", "pdf"] and "--mode-single" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="Unknown argument: --mode-single\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "run_cmd", side_effect=fake_run_kicad8_pdf):
                errs8 = kicad_gate.export_artifacts("kicad-cli", sch_path, pcb_path, "diy-water-wash", root / "exp_ww8")
            self.assertEqual(errs8, [])
            pdf_cmds8 = [c for c in recorded_ww8 if c[1:4] == ["pcb", "export", "pdf"]]
            self.assertEqual(len(pdf_cmds8), 2)
            self.assertIn("--mode-single", pdf_cmds8[0])
            self.assertNotIn("--mode-single", pdf_cmds8[1])

            # B. Non-water-wash mode (jlcpcb-2l): STEP, Gerbers, Drill, POS (CPL), BOM, Sch PDF
            recorded_smt: list[list[str]] = []

            def fake_run_smt(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                recorded_smt.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            exp_smt = root / "exp_smt"
            with patch.object(kicad_gate, "run_cmd", side_effect=fake_run_smt):
                errs = kicad_gate.export_artifacts("kicad-cli", sch_path, pcb_path, "jlcpcb-2l", exp_smt)
            self.assertEqual(errs, [])

            for cmd in recorded_smt:
                for arg in cmd:
                    self.assertFalse(arg.endswith("\\"), msg=f"Trailing backslash in arg: {arg}")

            gerber_dir = exp_smt / "gerbers"
            self.assertTrue(gerber_dir.is_dir())

            subcommands = [tuple(c[1:4]) for c in recorded_smt]
            self.assertIn(("pcb", "export", "step"), subcommands)
            self.assertIn(("pcb", "export", "gerbers"), subcommands)
            self.assertIn(("pcb", "export", "drill"), subcommands)
            self.assertIn(("pcb", "export", "pos"), subcommands)
            self.assertIn(("sch", "export", "bom"), subcommands)
            self.assertIn(("sch", "export", "pdf"), subcommands)

            grb_cmd = next(c for c in recorded_smt if c[1:4] == ["pcb", "export", "gerbers"])
            self.assertEqual(grb_cmd[grb_cmd.index("-o") + 1], str(gerber_dir))
            drl_cmd = next(c for c in recorded_smt if c[1:4] == ["pcb", "export", "drill"])
            self.assertEqual(drl_cmd[drl_cmd.index("-o") + 1], str(gerber_dir))

            pos_cmd = next(c for c in recorded_smt if c[1:4] == ["pcb", "export", "pos"])
            self.assertEqual(pos_cmd[pos_cmd.index("--format") + 1], "csv")
            self.assertEqual(pos_cmd[pos_cmd.index("--units") + 1], "mm")
            self.assertEqual(pos_cmd[pos_cmd.index("--side") + 1], "both")
            self.assertEqual(pos_cmd[pos_cmd.index("-o") + 1], str(exp_smt / "demo_cpl.csv"))
            self.assertEqual(pos_cmd[-1], str(pcb_path))

            bom_cmd = next(c for c in recorded_smt if c[1:4] == ["sch", "export", "bom"])
            self.assertEqual(bom_cmd[bom_cmd.index("-o") + 1], str(exp_smt / "demo_bom.csv"))
            self.assertEqual(bom_cmd[-1], str(sch_path))

            # C. Failure propagation for pos and bom
            def fake_run_fail_pos_bom(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1:4] in (["pcb", "export", "pos"], ["sch", "export", "bom"]):
                    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="mock export error")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "run_cmd", side_effect=fake_run_fail_pos_bom):
                errs = kicad_gate.export_artifacts("kicad-cli", sch_path, pcb_path, "jlcpcb-4l-highspeed", exp_smt)
            self.assertEqual(len(errs), 2)
            self.assertIn("CPL (pos) export failed", errs[0])
            self.assertIn("BOM export failed", errs[1])

    def test_main_and_export_failure_branches_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sch_path = root / "demo.kicad_sch"
            pcb_path = root / "demo.kicad_pcb"
            sch_path.write_text('(kicad_sch (version 20231120) (generator "eeschema"))', encoding="utf-8")
            pcb_path.write_text('(kicad_pcb (version 20240108) (segment (start 0 0) (end 10 0) (width 0.9) (layer "B.Cu") (net 1)))', encoding="utf-8")
            rep_dir = root / "rep"

            # 1. Missing kicad-cli
            with patch.object(kicad_gate, "find_kicad_cli", return_value=None):
                with patch.object(sys, "argv", ["kicad_gate.py", "--sch", str(sch_path), "--pcb", str(pcb_path), "--report-dir", str(rep_dir)]):
                    self.assertEqual(kicad_gate.main(), 1)

            # 2. Missing sch/pcb file
            with patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"):
                with patch.object(sys, "argv", ["kicad_gate.py", "--sch", str(root / "missing.kicad_sch"), "--pcb", str(pcb_path), "--report-dir", str(rep_dir)]):
                    self.assertEqual(kicad_gate.main(), 1)

            # 3. ERC failure
            def fake_erc_fail(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1:3] == ["sch", "erc"]:
                    return subprocess.CompletedProcess(cmd, 5, stdout="", stderr="erc error")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"), patch.object(kicad_gate, "run_cmd", side_effect=fake_erc_fail):
                with patch.object(sys, "argv", ["kicad_gate.py", "--sch", str(sch_path), "--pcb", str(pcb_path), "--report-dir", str(rep_dir)]):
                    self.assertEqual(kicad_gate.main(), 1)

            # 4. DRC failure
            def fake_drc_fail(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1:3] == ["pcb", "drc"]:
                    return subprocess.CompletedProcess(cmd, 5, stdout="", stderr="drc error")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"), patch.object(kicad_gate, "run_cmd", side_effect=fake_drc_fail):
                with patch.object(sys, "argv", ["kicad_gate.py", "--sch", str(sch_path), "--pcb", str(pcb_path), "--report-dir", str(rep_dir)]):
                    self.assertEqual(kicad_gate.main(), 1)

            # 5. SI/EMC audit failure via --si-strict in main()
            def fake_audit_fail(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if len(cmd) >= 2 and "audit_si_emc.py" in cmd[1]:
                    return subprocess.CompletedProcess(cmd, 1, stdout="[SI/EMC AUDIT] fail", stderr="strict fail")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"), patch.object(kicad_gate, "run_cmd", side_effect=fake_audit_fail):
                with patch.object(sys, "argv", ["kicad_gate.py", "--sch", str(sch_path), "--pcb", str(pcb_path), "--mode", "jlcpcb-2l", "--si-strict", "--report-dir", str(rep_dir)]):
                    self.assertEqual(kicad_gate.main(), 1)

            # 6. export_artifacts failure branches (diy: step, pdf, drill, sch pdf; smt: gerbers, drill)
            def fake_fail_all_diy(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="boom")

            with patch.object(kicad_gate, "run_cmd", side_effect=fake_fail_all_diy):
                diy_errs = kicad_gate.export_artifacts("kicad-cli", sch_path, pcb_path, "diy-water-wash", root / "exp_diy_fail")
            joined_diy = " | ".join(diy_errs)
            for msg_part in ("STEP export failed", "Mirrored B.Cu PDF export failed", "Drill export failed", "Schematic PDF export failed"):
                self.assertIn(msg_part, joined_diy)

            def fake_fail_smt_grb_drl(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1:4] in (["pcb", "export", "gerbers"], ["pcb", "export", "drill"]):
                    return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="boom")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "run_cmd", side_effect=fake_fail_smt_grb_drl):
                smt_errs = kicad_gate.export_artifacts("kicad-cli", sch_path, pcb_path, "jlcpcb-2l", root / "exp_smt_fail")
            self.assertEqual(len(smt_errs), 2)
            self.assertIn("Gerber export failed", smt_errs[0])
            self.assertIn("Drill export failed", smt_errs[1])

    def test_pcb_only_mode_require_routed_6l_and_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pcb_path = root / "only.kicad_pcb"
            pcb_path.write_text("(kicad_pcb (version 20240108))", encoding="utf-8")
            rep_dir = root / "rep"
            exp_dir = root / "exp"

            # 1. Pure --pcb mode (no --sch), --mode jlcpcb-6l-highspeed auto-triggers --forbid-diff-vias, forwards --keepout & --waive-rule
            cmds_6l: list[list[str]] = []

            def fake_run_6l(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                cmds_6l.append(cmd)
                if cmd[1:3] == ["pcb", "drc"]:
                    drc_path = Path(cmd[cmd.index("-o") + 1])
                    drc_path.write_text(json.dumps({"violations": [], "unconnected_items": []}), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"):
                with patch.object(kicad_gate, "run_cmd", side_effect=fake_run_6l):
                    with patch.object(
                        sys,
                        "argv",
                        [
                            "kicad_gate.py",
                            "--pcb", str(pcb_path),
                            "--mode", "jlcpcb-6l-highspeed",
                            "--require-routed",
                            "--keepout", "10,10,20,20",
                            "--waive-rule", "SI-004@C1:Bulk entry",
                            "--report-dir", str(rep_dir),
                            "--export-dir", str(exp_dir),
                        ],
                    ):
                        rc = kicad_gate.main()
            self.assertEqual(rc, 0)
            self.assertFalse(any(c[1:3] == ["sch", "erc"] for c in cmds_6l))
            self.assertFalse(any(c[1:4] == ["sch", "export", "bom"] for c in cmds_6l))
            self.assertFalse(any(c[1:4] == ["sch", "export", "pdf"] for c in cmds_6l))
            audit_cmd = next(c for c in cmds_6l if any("audit_si_emc.py" in part for part in c))
            self.assertIn("--forbid-diff-vias", audit_cmd)
            self.assertIn("--keepout", audit_cmd)
            self.assertIn("10,10,20,20", audit_cmd)
            self.assertIn("--waive-rule", audit_cmd)
            self.assertIn("SI-004@C1:Bulk entry", audit_cmd)

            # 2. --require-routed fails when DRC JSON reports unconnected_items > 0
            def fake_run_unrouted(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                if cmd[1:3] == ["pcb", "drc"]:
                    drc_path = Path(cmd[cmd.index("-o") + 1])
                    drc_path.write_text(
                        json.dumps(
                            {
                                "violations": [],
                                "unconnected_items": [{"description": "Pad 1 of R1 unconnected"}],
                            }
                        ),
                        encoding="utf-8",
                    )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"):
                with patch.object(kicad_gate, "run_cmd", side_effect=fake_run_unrouted):
                    with patch.object(
                        sys,
                        "argv",
                        [
                            "kicad_gate.py",
                            "--pcb", str(pcb_path),
                            "--mode", "jlcpcb-2l",
                            "--require-routed",
                            "--report-dir", str(root / "rep_unconn"),
                        ],
                    ):
                        rc_unconn = kicad_gate.main()
            self.assertEqual(rc_unconn, 1)


class TestPhase1SymbolAndPipelineGate(unittest.TestCase):
    def test_embed_symbol_strips_private_properties_and_preserves_extends(self) -> None:
        from scripts import _scaffold as sk

        sym_lib = (
            '(kicad_symbol_lib (version 20241209) (generator "kicad_symbol_editor")\n'
            '  (symbol "BaseXtal"\n'
            '    (property "Reference" "Y" (at 0 2 0))\n'
            '    (property "Value" "BaseXtal" (at 0 -2 0))\n'
            '    (property private "KLC_S3.3" "Rule 3.3" (at 0 0 0) (effects (hide yes)))\n'
            '    (property private "KLC_S4.1" "Rule 4.1" (at 0 0 0) (effects (hide yes)))\n'
            '    (symbol "BaseXtal_0_1"\n'
            '      (rectangle (start -2 -1) (end 2 1))\n'
            '    )\n'
            '    (symbol "BaseXtal_1_1"\n'
            '      (pin passive line (at -5 0 0) (length 2.54) (name "1" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
            '      (pin passive line (at 5 0 180) (length 2.54) (name "2" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))\n'
            '    )\n'
            '  )\n'
            '  (symbol "Crystal_GND24"\n'
            '    (extends "BaseXtal")\n'
            '    (property "Value" "Crystal_GND24" (at 0 -2 0))\n'
            '    (property private "KLC_S3.3" "Child Override" (at 0 0 0) (effects (hide yes)))\n'
            '    (property private "KLC_S5.2" "Child Extra" (at 0 0 0) (effects (hide yes)))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sym_dir = tdir / "syms"
            sym_dir.mkdir()
            (sym_dir / "Device.kicad_sym").write_text(sym_lib, encoding="utf-8")

            spec = {
                "project": "xtal_private_test",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "components": [
                    {
                        "ref": "Y1",
                        "value": "16MHz",
                        "lib_id": "Device:Crystal_GND24",
                        "footprint": "Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm",
                        "x_mm": 20.0,
                        "y_mm": 15.0,
                        "pins": {"1": "XTAL1", "2": "XTAL2"},
                    },
                    {
                        "ref": "R1",
                        "value": "1M",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 10.0,
                        "y_mm": 15.0,
                        "pins": {"1": "XTAL1", "2": "XTAL2"},
                    },
                ],
            }
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            out_dir = tdir / "out"
            out = sk.scaffold_from_contract(spec_path, out_dir=out_dir, symbols_dirs=[sym_dir], no_kicad_lib=False)
            sch_text = out["sch"].read_text(encoding="utf-8")
            self.assertNotIn('"private"', sch_text)
            self.assertNotIn("(property private", sch_text)

            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                erc_out = tdir / "erc.json"
                proc = subprocess.run(
                    [kicad_cli, "sch", "erc", "--format", "json", "--severity-error", "-o", str(erc_out), str(out["sch"])],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertIn(proc.returncode, (0, 5), msg=proc.stderr)

    def test_run_pipeline_hard_fails_on_erc_drc_crash_or_zero_byte_report(self) -> None:
        from scripts import run_pipeline

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = {
                "project": "cli_crash_test",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "components": [
                    {
                        "ref": "R1",
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 15.0,
                        "y_mm": 15.0,
                        "pins": {"1": "VCC", "2": "GND"},
                    },
                    {
                        "ref": "R2",
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 25.0,
                        "y_mm": 15.0,
                        "pins": {"1": "VCC", "2": "GND"},
                    },
                ],
            }
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")

            def fake_subproc(cmd: list[str], *, timeout: float | None = 180.0, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                if cmd[1:3] == ["sch", "erc"]:
                    return subprocess.CompletedProcess(cmd, 3, stdout="", stderr="Syntax error in schematic near private")
                if cmd[1:3] == ["pcb", "drc"]:
                    out_file = Path(cmd[cmd.index("-o") + 1])
                    out_file.write_bytes(b"")  # 0-byte report even on exit 0
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(kicad_gate, "find_kicad_cli", return_value="fake-kicad-cli"), patch.object(
                run_pipeline, "_run_subprocess", side_effect=fake_subproc
            ):
                rc, rep = run_pipeline.run_pipeline(
                    spec_path,
                    tdir / "build",
                    skip_placement=True,
                    routing_strategy="skip",
                    require_routed=False,
                    no_kicad_lib=True,
                )
            self.assertEqual(rc, 1)
            self.assertFalse(rep["iron_laws"]["all_passed"])
            self.assertFalse(rep["iron_laws"]["erc_zero_errors"]["passed"])
            self.assertTrue(rep["iron_laws"]["erc_zero_errors"]["cli_failed"])
            self.assertIn("Syntax error", rep["iron_laws"]["erc_zero_errors"]["stderr"])
            self.assertFalse(rep["iron_laws"]["drc_zero_errors"]["passed"])
            self.assertTrue(rep["iron_laws"]["drc_zero_errors"]["cli_failed"])
            codes = {s["code"] for s in rep["repair_suggestions"]}
            self.assertIn("ERC_CLI_CRASH", codes)
            self.assertIn("DRC_CLI_CRASH", codes)

    def test_stage_refill_zones_pcbnew_and_drc_flag_fallback(self) -> None:
        from scripts import run_pipeline

        pcb_unfilled = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20))))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "board.kicad_pcb"
            pcb_path.write_text(pcb_unfilled, encoding="utf-8")

            # 1. Tier 1 pcbnew refill
            def fake_pcbnew_sub(cmd: list[str], *, timeout: float | None = 60.0, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                filled = pcb_unfilled.replace(
                    '(polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))',
                    '(polygon (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))\n'
                    '    (filled_polygon (layer "In1.Cu") (pts (xy 0 0) (xy 20 0) (xy 20 20) (xy 0 20)))',
                )
                pcb_path.write_text(filled, encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(run_pipeline, "find_kicad_python", return_value="kicad-python"), patch.object(
                run_pipeline, "_run_subprocess", side_effect=fake_pcbnew_sub
            ):
                res1 = run_pipeline._stage_refill_zones(pcb_path=pcb_path, kicad_cli="kicad-cli", skip_kicad_cli=False)
            self.assertEqual(res1["status"], "refilled_pcbnew")
            self.assertFalse(res1["ast_unfilled_zones_skipped"])

            # 2. Tier 2 fallback when pcbnew is missing
            pcb_path.write_text(pcb_unfilled, encoding="utf-8")
            with patch.object(run_pipeline, "find_kicad_python", return_value=None), patch.object(
                run_pipeline, "detect_drc_refill_flag", return_value="--refill-zones"
            ):
                res2 = run_pipeline._stage_refill_zones(pcb_path=pcb_path, kicad_cli="kicad-cli", skip_kicad_cli=False)
            self.assertEqual(res2["status"], "fallback_drc_flag")
            self.assertEqual(res2["drc_refill_flag"], "--refill-zones")
            self.assertTrue(res2["ast_unfilled_zones_skipped"])


if __name__ == "__main__":
    unittest.main()
