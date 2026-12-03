#!/usr/bin/env python3
"""v0.2.4 release regression & feature test suite (C1-C3, H1-H3, M1-M3, Scenario A/B, parallel Stage 4)."""

from __future__ import annotations

import ast
import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import (  # noqa: E402
    audit_si_emc,
    import_schematic,
    kicad_gate,
    optimize_placement,
    run_pipeline,
    scaffold_kicad,
    setup_kicad_mcp,
)
from scripts._pipeline import (  # noqa: E402
    check_pcb_connectivity,
    evaluate_iron_laws,
    generate_jlcpcb_cpl,
)
from scripts._scaffold import (  # noqa: E402
    resolve_footprint_file,
    validate_and_normalize_contract,
)
from scripts._sexp import find_sub, parse_sexp  # noqa: E402


SAMPLE_NETLIST = """(export (version "E")
  (components
    (comp (ref "U1")
      (value "AMS1117-3.3")
      (footprint "Package_TO_SOT_SMD:SOT-223-3_TabPin2")
      (property (name "LCSC") (value "C6186"))
      (libsource (lib "Regulator_Linear") (part "AMS1117-3.3")))
    (comp (ref "R1")
      (value "10k")
      (footprint "Resistor_SMD:R_0805_2012Metric")
      (property (name "LCSC") (value "C17414"))
      (libsource (lib "Device") (part "R")))
    (comp (ref "#PWR01")
      (value "GND")
      (libsource (lib "power") (part "GND")))
  )
  (nets
    (net (code "1") (name "GND")
      (node (ref "U1") (pin "1"))
      (node (ref "R1") (pin "2"))
      (node (ref "#PWR01") (pin "1")))
    (net (code "2") (name "+3V3")
      (node (ref "U1") (pin "2"))
      (node (ref "R1") (pin "1")))
    (net (code "3") (name "VBUS")
      (node (ref "U1") (pin "3")))
  )
)
"""


class TestV024BugFixes(unittest.TestCase):
    def test_c1_si_report_none_fails_iron_law_4(self) -> None:
        res = evaluate_iron_laws(
            erc_report={"present": True, "error_count": 0, "warning_count": 0, "violations": []},
            drc_report={"present": True, "error_count": 0, "warning_count": 0, "unconnected_count": 0, "violations": [], "unconnected_items": []},
            connectivity={"incomplete_nets": [], "same_layer_shorts": []},
            diy_errors=[],
            si_report=None,
            require_routed=True,
            si_strict=False,
            kicad_cli_used=True,
            pcb_only=False,
            symbol_fallbacks=[],
        )
        self.assertFalse(res["si_emc_zero_unwaived"]["passed"])
        self.assertTrue(res["si_emc_zero_unwaived"]["audit_failed"])
        self.assertFalse(res["all_passed"])
        self.assertEqual(res["status"], "failed")

    def test_c2_and_h2_mcp_install_plans_pip_and_update_rolls_back_on_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp_dir"
            steps = setup_kicad_mcp._plan_steps(
                mode="install",
                target=target,
                repo=setup_kicad_mcp.DEFAULT_MCP_REPO,
                branch=setup_kicad_mcp.DEFAULT_MCP_REF,
                skip_pip=False,
                dry_run=False,
            )
            self.assertTrue(any("-r" in cmd and "requirements.txt" in cmd for cmd, _ in steps))

            # H2 rollback on update SHA-1 mismatch
            (target / ".git").mkdir(parents=True)
            prev_sha = "a" * 40
            bad_sha = "b" * 40
            expected_sha = "c" * 40
            run_calls: list[list[str]] = []

            def fake_subproc(cmd, **kwargs):
                run_calls.append(list(cmd))
                if "rev-parse" in cmd:
                    # First call is prev_head, second is _verify_pinned_commit
                    out = prev_sha if sum(1 for c in run_calls if "rev-parse" in c) == 1 else bad_sha
                    return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(setup_kicad_mcp, "check_environment", return_value={"missing_prerequisites": []}), \
                 mock.patch.object(setup_kicad_mcp.subprocess, "run", side_effect=fake_subproc):
                rc, payload = setup_kicad_mcp.install_or_update_mcp(
                    mode="update",
                    install_dir=target,
                    repo=setup_kicad_mcp.DEFAULT_MCP_REPO,
                    branch=setup_kicad_mcp.DEFAULT_MCP_REF,
                    skip_pip=True,
                    yes=True,
                    dry_run=False,
                    expected_commit=expected_sha,
                )
            self.assertEqual(rc, 1)
            self.assertEqual(payload.get("rolled_back_to"), prev_sha)
            self.assertTrue(any("checkout" in c and prev_sha in c for c in run_calls))

    def test_c3_resolve_footprint_accepts_direct_kicad_mod_path(self) -> None:
        mod_file = FIXTURES_DIR / "custom_lib.pretty" / "CustomR_Asym.kicad_mod"
        resolved = resolve_footprint_file(str(mod_file), [])
        self.assertEqual(resolved, mod_file.resolve())

    def test_h1_diff_pair_no_false_positives_on_default_nets(self) -> None:
        pro_nc = {"VCC": {"POWER"}, "GND": {"POWER"}, "USB_D_P": {"USB_DIFF"}, "USB_D_N": {"USB_DIFF"}}
        pairs = audit_si_emc.extract_diff_pairs(
            ["EN", "EP", "VIN", "VIP", "VCC", "GND", "USB_D_P", "USB_D_N"],
            pro_netclasses=pro_nc,
        )
        self.assertEqual(set(pairs.keys()), {"USB_D"})

        # Without .kicad_pro, common single-ended abbreviations without separator are excluded
        pairs_no_pro = audit_si_emc.extract_diff_pairs(["EN", "EP", "VIN", "VIP", "USB_P", "USB_N"])
        self.assertEqual(set(pairs_no_pro.keys()), {"USB"})

    def test_h3_offline_cpl_fallback_inverts_y_axis(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "cpl.kicad_pcb"
            pcb.write_text(
                """(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "")
  (footprint "Resistor_SMD:R_0805_2012Metric" (layer "F.Cu") (at 12.5 24.0 90)
    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
    (property "Value" "10k" (at 0 0 0) (layer "F.Fab"))
    (pad "1" smd rect (at -1 0) (size 1 1) (layers "F.Cu"))
    (pad "2" smd rect (at 1 0) (size 1 1) (layers "F.Cu"))
  )
)""",
                encoding="utf-8",
            )
            out_csv = tdir / "jlcpcb_cpl.csv"
            meta = generate_jlcpcb_cpl(out_csv, pos_csv_path=None, pcb_path=pcb)
            self.assertEqual(meta["source"], "pcb_ast")
            with out_csv.open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.reader(fh))
            self.assertEqual(rows[1], ["R1", "12.5000mm", "-24.0000mm", "Top", "90"])

    def test_m3_connectivity_detects_x_crossing_same_net_and_width_short(self) -> None:
        pcb_ast = parse_sexp(
            """(kicad_pcb (version 20240108) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (net 0 "") (net 1 "N1") (net 2 "N2")
  (footprint "R" (layer "F.Cu") (at 0 0)
    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "N1"))
    (pad "2" smd rect (at 10 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "N1"))
  )
  (segment (start 0 0) (end 10 10) (width 0.5) (layer "F.Cu") (net 1))
  (segment (start 0 10) (end 10 0) (width 0.5) (layer "F.Cu") (net 1))
  (segment (start 0 0.2) (end 10 0.2) (width 0.5) (layer "F.Cu") (net 2))
)"""
        )
        res = check_pcb_connectivity(pcb_ast)
        # N1 pads are connected via X-crossing segments, while N2 touches N1 by copper width
        self.assertEqual(res["incomplete_nets"], [])
        self.assertEqual(len(res["same_layer_shorts"]), 1)


class TestV024DualEntryWorkflows(unittest.TestCase):
    def test_scenario_b_import_schematic_incremental_and_preserve_sch_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sch_path = tdir / "user_handdrawn.kicad_sch"
            sch_content = '(kicad_sch (version 20231120) (generator "eeschema") (paper "A4"))\n'
            sch_path.write_text(sch_content, encoding="utf-8")
            sha_before = hashlib.sha256(sch_path.read_bytes()).hexdigest()

            net_path = tdir / "user_handdrawn.net"
            net_path.write_text(SAMPLE_NETLIST, encoding="utf-8")
            spec_path = tdir / "design.json"

            # Fresh import
            s1 = import_schematic.import_schematic_to_contract(
                sch_path, spec_path, net_path=net_path, width_mm=70.0, height_mm=50.0, layers=2
            )
            self.assertFalse(s1["incremental"])
            self.assertEqual(s1["components_count"], 2)

            # Add user layout constraint & locked component, then re-import incrementally
            spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
            self.assertEqual(spec_data["source_of_truth"], "schematic")
            spec_data["components"][0]["locked"] = True
            spec_data["placement"] = {"groups": [{"anchor": "U1", "members": ["R1"], "max_dist_mm": 5.0}]}
            spec_path.write_text(json.dumps(spec_data, indent=2), encoding="utf-8")

            s2 = import_schematic.import_schematic_to_contract(sch_path, spec_path, net_path=net_path)
            self.assertTrue(s2["incremental"])
            reloaded = json.loads(spec_path.read_text(encoding="utf-8"))
            self.assertEqual(reloaded["placement"]["groups"][0]["anchor"], "U1")
            self.assertTrue(reloaded["components"][0].get("locked"))

            # Run full pipeline with --preserve-sch (auto-enabled by source_of_truth='schematic')
            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build",
                preserve_sch=True,
                skip_kicad_cli=True,
                no_kicad_lib=True,
                require_routed=False,
                routing_strategy="skip",
            )
            self.assertEqual(rc, 0, msg=json.dumps(rep, indent=2))
            self.assertEqual(hashlib.sha256(sch_path.read_bytes()).hexdigest(), sha_before)

    def test_scenario_a_search_lib_includes_and_5_blocks(self) -> None:
        # 1. --search-lib on fixture library
        hits = scaffold_kicad.search_local_libraries(
            "CustomR",
            kind="footprint",
            footprints_dirs=[FIXTURES_DIR / "custom_lib.pretty"],
        )
        self.assertEqual(len(hits["footprints"]), 1)
        self.assertEqual(hits["footprints"][0]["id"], "custom_lib:CustomR_Asym")

        sym_hits = scaffold_kicad.search_local_libraries(
            "TestLib",
            kind="symbol",
            symbols_dirs=[FIXTURES_DIR / "custom_symbols"],
        )
        self.assertTrue(len(sym_hits["symbols"]) >= 1)

        # 2. Validate all 5 shipped blocks + multi-file includes merge
        blocks_dir = RESOURCES_DIR / "blocks"
        expected_blocks = [
            "usb_c_5v_cc.json",
            "ldo_3v3_ams1117.json",
            "esp32_min_sys.json",
            "i2c_pullups.json",
            "diy_5v_check_header.json",
        ]
        for bname in expected_blocks:
            self.assertTrue((blocks_dir / bname).is_file(), f"Missing block: {bname}")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            master = {
                "project": "block_combo_demo",
                "board": {"width_mm": 70.0, "height_mm": 50.0, "layers": 2},
                "fab": {"mode": "jlcpcb-2l"},
                "includes": [
                    str(blocks_dir / "ldo_3v3_ams1117.json"),
                    str(blocks_dir / "i2c_pullups.json"),
                ],
                "components": [],
            }
            norm = validate_and_normalize_contract(master, base_dir=tdir)
            refs = {c["ref"] for c in norm["components"]}
            self.assertTrue({"U_LDO", "C_LDO_IN", "R_I2C_SDA", "R_I2C_SCL"}.issubset(refs))
            self.assertEqual(len(norm["placement"]["groups"]), 1)

    def test_sch_path_extracted_and_propagated_to_pcb_footprint(self) -> None:
        net_with_path = """(export (version "E")
  (components
    (comp (ref "R1")
      (value "10k")
      (footprint "Resistor_SMD:R_0805_2012Metric")
      (sheetpath (names "/sub/") (tstamps "/sheet1/"))
      (tstamp "abc-123"))
  )
  (nets
    (net (code "1") (name "GND")
      (node (ref "R1") (pin "1")))
    (net (code "2") (name "+3V3")
      (node (ref "R1") (pin "2")))
  )
)
"""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sch_path = tdir / "hier.kicad_sch"
            sch_path.write_text('(kicad_sch (version 20231120) (generator "eeschema"))\n', encoding="utf-8")
            net_path = tdir / "hier.net"
            net_path.write_text(net_with_path, encoding="utf-8")
            spec_path = tdir / "design.json"
            import_schematic.import_schematic_to_contract(sch_path, spec_path, net_path=net_path)
            spec_data = json.loads(spec_path.read_text(encoding="utf-8"))
            self.assertEqual(spec_data["components"][0]["sch_path"], "/sheet1/abc-123")

            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build",
                preserve_sch=True,
                skip_kicad_cli=True,
                no_kicad_lib=True,
                require_routed=False,
                routing_strategy="skip",
            )
            self.assertEqual(rc, 0)
            pcb_ast = parse_sexp(Path(rep["files"]["pcb"]).read_text(encoding="utf-8"))
            fps = [node for node in pcb_ast if isinstance(node, list) and node and node[0] == "footprint"]
            self.assertEqual(len(fps), 1)
            path_node = find_sub(fps[0], "path")
            self.assertIsNotNone(path_node)
            self.assertEqual(str(path_node[1]), "/sheet1/abc-123")

    def test_c1_kicad_cli_crash_fails_erc_drc_iron_laws(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "b.kicad_pcb"
            sch = tdir / "b.kicad_sch"
            pro = tdir / "b.kicad_pro"
            rep_dir = tdir / "reports"
            rep_dir.mkdir(parents=True)
            pcb.write_text('(kicad_pcb (version 20240108) (generator "test") (layers (0 "F.Cu" signal) (31 "B.Cu" signal)) (net 0 ""))', encoding="utf-8")
            sch.write_text('(kicad_sch (version 20231120) (generator "eeschema"))', encoding="utf-8")
            pro.write_text("{}", encoding="utf-8")
            # Even if stale/partial JSON exists, non-(0,5) returncode must mark present=False & cli_failed=True
            def fake_sub(cmd, **kwargs):
                return subprocess.CompletedProcess(cmd, returncode=124, stdout="", stderr="timed out")

            with mock.patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"), \
                 mock.patch.object(run_pipeline, "_run_subprocess", side_effect=fake_sub):
                v_res = run_pipeline._stage_verify_parallel(
                    pcb_path=pcb,
                    sch_path=sch,
                    pro_path=pro,
                    reports_dir=rep_dir,
                    eff_contract={"verification": {}},
                    fab_mode="jlcpcb-2l",
                    si_strict=False,
                    forbid_diff_vias=False,
                    skip_kicad_cli=False,
                )
            self.assertTrue(v_res["erc_report"].get("cli_failed"))
            self.assertTrue(v_res["drc_report"].get("cli_failed"))
            laws = evaluate_iron_laws(
                erc_report=v_res["erc_report"],
                drc_report=v_res["drc_report"],
                connectivity=v_res["connectivity"],
                diy_errors=v_res["diy_errors"],
                si_report=v_res["si_report"],
                require_routed=True,
                si_strict=False,
                kicad_cli_used=True,
                pcb_only=False,
                symbol_fallbacks=[],
            )
            self.assertFalse(laws["erc_zero_errors"]["passed"])
            self.assertFalse(laws["drc_zero_errors"]["passed"])
            self.assertFalse(laws["all_passed"])

    def test_h3_cpl_metadata_and_m4_shared_find_kicad_cli(self) -> None:
        self.assertIs(kicad_gate.find_kicad_cli, setup_kicad_mcp.find_kicad_cli)
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "cpl.kicad_pcb"
            pcb.write_text(
                '(kicad_pcb (version 20240108) (generator "test") (layers (0 "F.Cu" signal)) (net 0 "") '
                '(footprint "R" (layer "F.Cu") (at 5 10 0) (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))))',
                encoding="utf-8",
            )
            meta = generate_jlcpcb_cpl(tdir / "cpl.csv", pos_csv_path=None, pcb_path=pcb)
            self.assertTrue(meta.get("y_axis_inverted"))
            self.assertIn("3D", meta.get("orientation_note", ""))

    def test_w4_pipeline_runs_placement_in_process_without_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "place_inproc.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "project": "inproc_place",
                        "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2},
                        "fab": {"mode": "jlcpcb-2l"},
                        "components": [
                            {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "N1", "2": "GND"}},
                            {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "N1", "2": "GND"}},
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            sub_cmds: list[list[str]] = []
            orig_run_sub = run_pipeline._run_subprocess

            def spy_sub(cmd, **kwargs):
                sub_cmds.append(list(cmd))
                return orig_run_sub(cmd, **kwargs)

            with mock.patch.object(optimize_placement, "main", wraps=optimize_placement.main) as spy_place, \
                 mock.patch.object(run_pipeline, "_run_subprocess", side_effect=spy_sub):
                rc, rep = run_pipeline.run_pipeline(
                    spec_path,
                    tdir / "build",
                    skip_kicad_cli=True,
                    no_kicad_lib=True,
                    require_routed=False,
                    routing_strategy="skip",
                )
            self.assertEqual(rc, 0)
            self.assertEqual(rep["stages"]["placement"]["status"], "passed")
            self.assertEqual(spy_place.call_count, 1)
            self.assertFalse(any("optimize_placement.py" in " ".join(c) for c in sub_cmds))

    def test_g1_g2_g3_functions_max_120_lines(self) -> None:
        targets = (
            REPO_ROOT / "scripts" / "run_pipeline.py",
            REPO_ROOT / "scripts" / "_scaffold" / "contract.py",
            REPO_ROOT / "scripts" / "_eco" / "forward.py",
        )
        violations: list[str] = []
        for path in targets:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    lines = (node.end_lineno or node.lineno) - node.lineno + 1
                    if lines > 120:
                        violations.append(f"{path.name}:{node.name}={lines}")
        self.assertEqual(violations, [], f"Functions exceeding 120 lines: {violations}")


if __name__ == "__main__":
    unittest.main()
