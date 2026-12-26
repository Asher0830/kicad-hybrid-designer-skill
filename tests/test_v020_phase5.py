#!/usr/bin/env python3
"""Unit, integration, and live-KiCad tests for v0.2.3 Phase 5 (Closed-Loop Pipeline, Fab Packs & ESP32 Demo)."""

from __future__ import annotations

import ast
import csv
import json
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DEMO_DIR = REPO_ROOT / "demo"
DOCS_DIR = REPO_ROOT / "docs"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _pipeline, _sexp, kicad_gate, run_pipeline  # noqa: E402
from scripts._pipeline import (  # noqa: E402
    build_fab_pack,
    check_pcb_connectivity,
    generate_diy_jumper_checklist,
    generate_jlcpcb_bom,
    generate_jlcpcb_cpl,
    package_gerbers_and_drill_zip,
)


def _minimal_two_part_contract(*, project: str = "pipe_demo", value: str = "10k") -> dict:
    return {
        "project": project,
        "board": {"width_mm": 60.0, "height_mm": 50.0, "layers": 2},
        "netclasses": {"POWER": ["+5V", "GND"]},
        "components": [
            {
                "ref": "R1",
                "value": value,
                "footprint": "Resistor_SMD:R_1206_3216Metric",
                "x_mm": 20.0,
                "y_mm": 25.0,
                "pins": {"1": "+5V", "2": "GND"},
                "lcsc": "C17902",
            },
            {
                "ref": "C1",
                "value": "100nF",
                "footprint": "Capacitor_SMD:C_1206_3216Metric",
                "x_mm": 35.0,
                "y_mm": 25.0,
                "pins": {"1": "+5V", "2": "GND"},
                "lcsc": "C24497",
            },
        ],
    }


class TestPhysicalConnectivityChecker(unittest.TestCase):
    def test_connected_single_and_multilayer_with_via_and_filled_zone(self) -> None:
        pcb_src = """(kicad_pcb (version 20240108)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "GND")
  (net 2 "SIG")
  (footprint "R"
    (layer "F.Cu")
    (at 10 10 0)
    (property "Reference" "R1")
    (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu" "F.Mask") (net 2 "SIG"))
    (pad "2" thru_hole circle (at 5 0) (size 1.7 1.7) (drill 0.9) (layers "*.Cu" "*.Mask") (net 1 "GND"))
  )
  (footprint "R"
    (layer "B.Cu")
    (at 30 10 0)
    (property "Reference" "R2")
    (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "B.Cu" "B.Mask") (net 2 "SIG"))
    (pad "2" thru_hole circle (at 5 0) (size 1.7 1.7) (drill 0.9) (layers "*.Cu" "*.Mask") (net 1 "GND"))
  )
  (segment (start 10 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 2))
  (via (at 20 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2))
  (segment (start 20 10) (end 30 10) (width 0.25) (layer "B.Cu") (net 2))
  (zone (net 1) (net_name "GND") (layer "B.Cu")
    (polygon (pts (xy 0 0) (xy 50 0) (xy 50 30) (xy 0 30)))
    (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 50 0) (xy 50 30) (xy 0 30)))
  )
)"""
        ast_node = _sexp.parse_sexp(pcb_src)
        res = check_pcb_connectivity(ast_node)
        self.assertTrue(res["all_connected"])
        self.assertEqual(res["checked_nets"], 2)
        self.assertEqual(res["fully_connected_nets"], 2)
        self.assertEqual(res["incomplete_nets"], [])
        self.assertEqual(res["unfilled_pour_zones"], [])
        self.assertEqual(res["same_layer_shorts"], [])

    def test_disconnected_net_same_layer_short_and_unfilled_pour(self) -> None:
        pcb_src = """(kicad_pcb (version 20240108)
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "")
  (net 1 "GND")
  (net 2 "NET_A")
  (net 3 "NET_B")
  (footprint "R"
    (layer "F.Cu")
    (at 10 10 0)
    (property "Reference" "R1")
    (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 2 "NET_A"))
    (pad "2" thru_hole circle (at 5 0) (size 1.7 1.7) (drill 0.9) (layers "*.Cu") (net 1 "GND"))
  )
  (footprint "R"
    (layer "F.Cu")
    (at 30 10 0)
    (property "Reference" "R2")
    (pad "1" smd rect (at 0 0) (size 1.2 1.2) (layers "F.Cu") (net 2 "NET_A"))
    (pad "2" thru_hole circle (at 5 0) (size 1.7 1.7) (drill 0.9) (layers "*.Cu") (net 1 "GND"))
  )
  (segment (start 10 10) (end 20 20) (width 0.25) (layer "F.Cu") (net 2))
  (segment (start 10 20) (end 20 10) (width 0.25) (layer "F.Cu") (net 3))
  (zone (net 1) (net_name "GND") (layer "B.Cu")
    (polygon (pts (xy 0 0) (xy 50 0) (xy 50 30) (xy 0 30)))
  )
)"""
        ast_node = _sexp.parse_sexp(pcb_src)
        res = check_pcb_connectivity(ast_node)
        self.assertFalse(res["all_connected"])
        inc_nets = {item["net"]: item for item in res["incomplete_nets"]}
        self.assertIn("NET_A", inc_nets)
        self.assertEqual(inc_nets["NET_A"]["islands_count"], 2)
        self.assertIn("GND", inc_nets)
        self.assertEqual(len(res["same_layer_shorts"]), 1)
        self.assertEqual(res["same_layer_shorts"][0]["layer"], "F.Cu")
        self.assertEqual(len(res["unfilled_pour_zones"]), 1)
        self.assertIn("zone refill", res["unfilled_pour_zones"][0]["hint"])
        self.assertNotIn("refill_zones", res["unfilled_pour_zones"][0]["hint"])


class TestLightweightFabPack(unittest.TestCase):
    def test_jlcpcb_bom_cpl_and_gerber_zip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            exp = tdir / "exp"
            grb = exp / "gerbers"
            grb.mkdir(parents=True)
            (grb / "demo-F_Cu.gtl").write_text("G04 top*\nM02*\n", encoding="utf-8")
            (grb / "demo-B_Cu.gbl").write_text("G04 bot*\nM02*\n", encoding="utf-8")
            (grb / "demo-PTH.drl").write_text("M48\nM30\n", encoding="utf-8")

            pcb_path = tdir / "demo.kicad_pcb"
            pcb_path.write_text(
                """(kicad_pcb (version 20240108)
  (footprint "Capacitor_SMD:C_0805_2012Metric" (layer "F.Cu") (at 10 20 90)
    (property "Reference" "C1") (property "Value" "100nF") (property "LCSC" "C49678")
    (pad "1" smd rect (at -0.9 0) (size 1 1) (layers "F.Cu"))
  )
  (footprint "Capacitor_SMD:C_0805_2012Metric" (layer "F.Cu") (at 15 20 0)
    (property "Reference" "C2") (property "Value" "100nF") (property "LCSC" "C49678")
    (pad "1" smd rect (at -0.9 0) (size 1 1) (layers "F.Cu"))
  )
  (footprint "Resistor_SMD:R_0805_2012Metric" (layer "B.Cu") (at 30 40 180) (attr smd dnp)
    (property "Reference" "R_DNP") (property "Value" "10k")
    (pad "1" smd rect (at -0.9 0) (size 1 1) (layers "B.Cu"))
  )
  (footprint "MountingHole:MountingHole_3.2mm_M3" (layer "F.Cu") (at 5 5 0)
    (property "Reference" "H1") (property "Value" "M3")
    (pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))
  )
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical" (layer "F.Cu") (at 40 40 0)
    (property "Reference" "JMP1") (property "Value" "0R_Wire_Bridge")
    (pad "1" thru_hole rect (at 0 0) (size 1.7 1.7) (drill 1) (layers "*.Cu"))
  )
)""",
                encoding="utf-8",
            )
            pos_csv = exp / "demo_cpl.csv"
            pos_csv.write_text(
                "Ref,Val,Package,PosX,PosY,Rot,Side\n"
                "C1,100nF,C_0805_2012Metric,10.0000,20.0000,90.0000,top\n"
                "C2,100nF,C_0805_2012Metric,15.0000,20.0000,0.0000,bottom\n"
                "R_DNP,10k,R_0805_2012Metric,30.0000,40.0000,180.0000,bottom\n"
                "H1,M3,MountingHole_3.2mm_M3,5.0000,5.0000,0.0000,top\n",
                encoding="utf-8",
            )

            pack = build_fab_pack("jlcpcb-2l", exp, pcb_path=pcb_path)
            zpath = Path(pack["gerbers_and_drill_zip"])
            self.assertTrue(zpath.is_file())
            with zipfile.ZipFile(zpath, "r") as zf:
                self.assertEqual(sorted(zf.namelist()), ["demo-B_Cu.gbl", "demo-F_Cu.gtl", "demo-PTH.drl"])

            with (exp / "jlcpcb_bom.csv").open("r", encoding="utf-8", newline="") as fh:
                bom_rows = list(csv.reader(fh))
            self.assertEqual(bom_rows[0], ["Comment", "Designator", "Footprint", "LCSC Part #"])
            self.assertEqual(len(bom_rows), 2)
            self.assertEqual(bom_rows[1], ["100nF", "C1,C2", "C_0805_2012Metric", "C49678"])

            with (exp / "jlcpcb_cpl.csv").open("r", encoding="utf-8", newline="") as fh:
                cpl_rows = list(csv.reader(fh))
            self.assertEqual(cpl_rows[0], ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
            self.assertEqual(
                cpl_rows[1:],
                [
                    ["C1", "10.0000mm", "20.0000mm", "Top", "90"],
                    ["C2", "15.0000mm", "20.0000mm", "Bottom", "0"],
                ],
            )

            # Fallback CPL from PCB AST when pos CSV absent & empty gerber dir returns None
            empty_grb = tdir / "empty_grb"
            empty_grb.mkdir()
            self.assertIsNone(package_gerbers_and_drill_zip(empty_grb, tdir / "none.zip"))
            ast_cpl = generate_jlcpcb_cpl(tdir / "ast_cpl.csv", pos_csv_path=None, pcb_path=pcb_path)
            self.assertEqual(ast_cpl["source"], "pcb_ast")
            self.assertEqual(ast_cpl["rows"], 2)

    def test_diy_jumper_checklist_and_live_gate_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "diy.kicad_pcb"
            pcb_path.write_text(
                """(kicad_pcb (version 20240108)
  (net 0 "") (net 1 "+5V") (net 2 "V5_REG") (net 3 "SIG")
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical" (layer "F.Cu") (at 10 10 0)
    (property "Reference" "JP_5V_CHECK") (property "Value" "Jumper_5V_Check")
    (pad "1" thru_hole rect (at 0 0) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 2 "V5_REG"))
    (pad "2" thru_hole circle (at 0 2.54) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 1 "+5V"))
  )
  (footprint "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal" (layer "F.Cu") (at 30 10 270)
    (property "Reference" "R_BRIDGE") (property "Value" "330")
    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 3 "SIG"))
    (pad "2" thru_hole circle (at 10.16 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu") (net 1 "+5V"))
  )
  (footprint "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical" (layer "F.Cu") (at 50 10 0)
    (property "Reference" "JMP1") (property "Value" "0R_Wire_Bridge")
    (pad "1" thru_hole rect (at 0 0) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 1 "+5V"))
    (pad "2" thru_hole circle (at 0 2.54) (size 1.7 1.7) (drill 1) (layers "*.Cu") (net 1 "+5V"))
  )
  (gr_line (start 20 40) (end 30 40) (stroke (width 0.15) (type dash)) (layer "F.SilkS"))
)""",
                encoding="utf-8",
            )
            contract = {"buses": [{"name": "BUS1", "free_bridge_refs": ["R_BRIDGE"]}]}
            res = generate_diy_jumper_checklist(
                tdir / "diy_jumper_list.md",
                tdir / "diy_jumper_list.csv",
                pcb_path=pcb_path,
                contract=contract,
            )
            self.assertEqual(res["count"], 4)
            kinds = {e["ref"]: e["kind"] for e in res["entries"]}
            self.assertEqual(kinds["JP_5V_CHECK"], "Test/Isolation Jumper")
            self.assertEqual(kinds["R_BRIDGE"], "Free-Bridge")
            self.assertEqual(kinds["JMP1"], "Wire Jumper")
            self.assertEqual(kinds["SILK_JMP_1"], "Silkscreen Jumper")

            # Live kicad_gate.py JLCPCB fab pack check if kicad-cli available
            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                spec_path = tdir / "jlc_spec.json"
                spec_path.write_text(json.dumps(_minimal_two_part_contract(project="jlc_pack"), indent=2), encoding="utf-8")
                proj = tdir / "jlc_proj"
                rc, rep = run_pipeline.run_pipeline(
                    spec_path,
                    proj,
                    skip_placement=True,
                    routing_strategy="skip",
                    require_routed=False,
                    export_dir=tdir / "jlc_fab",
                    no_kicad_lib=True,
                )
                self.assertEqual(rc, 0, msg=json.dumps(rep, indent=2))
                fab_dir = tdir / "jlc_fab"
                self.assertTrue((fab_dir / "gerbers_and_drill.zip").is_file())
                self.assertTrue((fab_dir / "jlcpcb_bom.csv").is_file())
                self.assertTrue((fab_dir / "jlcpcb_cpl.csv").is_file())
                bom_txt = (fab_dir / "jlcpcb_bom.csv").read_text(encoding="utf-8")
                self.assertIn("C17902", bom_txt)
                self.assertIn("C24497", bom_txt)


class TestRunPipelineClosedLoop(unittest.TestCase):
    def test_deep_validation_preflight_halts_with_repair_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            bad = _minimal_two_part_contract(project="bad_p2p")
            bad["components"][0]["pins"] = {"99": "+5V", "2": "GND"}
            bad["components"][0]["footprint"] = "custom_lib:CustomR_Asym"
            bad_path = tdir / "bad.json"
            bad_path.write_text(json.dumps(bad, indent=2), encoding="utf-8")

            rc, rep = run_pipeline.run_pipeline(
                bad_path,
                tdir / "out",
                footprints_dirs=[FIXTURES_DIR / "custom_lib.pretty"],
                skip_kicad_cli=True,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(rep["iron_laws"]["status"], "failed_preflight")
            self.assertTrue(rep["repair_suggestions"])
            self.assertEqual(rep["repair_suggestions"][0]["code"], "VAL-P2P-001")

    def test_fresh_scaffold_and_auto_forward_eco_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(_minimal_two_part_contract(project="eco_pipe", value="10k"), indent=2), encoding="utf-8")
            out_dir = tdir / "proj"

            rc1, rep1 = run_pipeline.run_pipeline(
                spec_path,
                out_dir,
                skip_kicad_cli=True,
                no_kicad_lib=True,
                require_routed=False,
                routing_strategy="skip",
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(rep1["stages"]["project_sync"]["action"], "scaffold")
            self.assertEqual(rep1["iron_laws"]["status"], "partial_no_kicad")
            self.assertFalse(rep1["iron_laws"]["all_passed"])

            # Modify spec value and re-run against the same out_dir -> auto Forward ECO
            spec_mod = _minimal_two_part_contract(project="eco_pipe", value="4.7k")
            spec_path.write_text(json.dumps(spec_mod, indent=2), encoding="utf-8")
            rc2, rep2 = run_pipeline.run_pipeline(
                spec_path,
                out_dir,
                skip_kicad_cli=True,
                no_kicad_lib=True,
                require_routed=False,
                routing_strategy="skip",
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(rep2["stages"]["project_sync"]["action"], "eco_forward")
            self.assertEqual(rep2["stages"]["placement"]["status"], "skipped")
            self.assertEqual(rep2["stages"]["placement"]["reason"], "eco_preserved_existing_layout")
            self.assertTrue((out_dir / "reports" / "eco_diff.json").is_file())

    def test_verification_forbid_diff_vias_in_spec_triggers_si006_error_and_waiver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = {
                "project": "diff_via_spec",
                "board": {"width_mm": 60.0, "height_mm": 50.0, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313"},
                "netclasses": {"USB_DIFF": ["USB_D_P", "USB_D_N"]},
                "components": [
                    {
                        "ref": "R1",
                        "value": "22",
                        "footprint": "Resistor_SMD:R_1206_3216Metric",
                        "x_mm": 15.0,
                        "y_mm": 20.0,
                        "locked": True,
                        "pins": {"1": "USB_D_P", "2": "USB_D_N"},
                    },
                    {
                        "ref": "R2",
                        "value": "22",
                        "footprint": "Resistor_SMD:R_1206_3216Metric",
                        "x_mm": 40.0,
                        "y_mm": 20.0,
                        "locked": True,
                        "pins": {"1": "USB_D_P", "2": "USB_D_N"},
                    },
                ],
                "routing": {"strategy": "corridor", "polish_45deg": False},
                "routes": [
                    {
                        "net": "USB_D_P",
                        "layer": "F.Cu",
                        "width_mm": 0.2,
                        "points_mm": [[13.5, 20.0], [38.5, 20.0]],
                        "vias": [[25.0, 20.0]],
                    },
                    {
                        "net": "USB_D_N",
                        "layer": "F.Cu",
                        "width_mm": 0.2,
                        "points_mm": [[16.5, 22.0], [41.5, 22.0]],
                        "vias": [[25.0, 22.0]],
                    },
                ],
                "verification": {
                    "si_audit": True,
                    "si_strict": False,
                    "forbid_diff_vias": True,
                },
            }
            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            rc_bad, rep_bad = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build_bad",
                skip_kicad_cli=True,
                no_kicad_lib=True,
                require_routed=False,
            )
            self.assertEqual(rc_bad, 1)
            si_law_bad = rep_bad["iron_laws"]["si_emc_zero_unwaived"]
            self.assertFalse(si_law_bad["passed"])
            self.assertEqual(si_law_bad["unwaived_errors"], 2)
            si006_sugs = [s for s in rep_bad["repair_suggestions"] if s["code"] == "SI-006"]
            self.assertEqual(len(si006_sugs), 2)
            self.assertTrue(all(s["priority"] == "high" for s in si006_sugs))

            # Waiving SI-006 clears Iron Law #4 cleanly
            spec["verification"]["waivers"] = [
                {"rule_id": "SI-006", "target": "USB_D", "reason": "Test via transition accepted"}
            ]
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            rc_ok, rep_ok = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build_ok",
                skip_kicad_cli=True,
                no_kicad_lib=True,
                require_routed=False,
            )
            self.assertEqual(rc_ok, 0, msg=json.dumps(rep_ok, indent=2))
            self.assertTrue(rep_ok["iron_laws"]["si_emc_zero_unwaived"]["passed"])
            self.assertEqual(rep_ok["iron_laws"]["si_emc_zero_unwaived"]["waived_count"], 2)

    def test_live_kicad_closed_loop_4_iron_laws_and_diy_fab_pack(self) -> None:
        if not kicad_gate.find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        spec_path = FIXTURES_DIR / "reference_esp32_closed_loop.json"
        self.assertTrue(spec_path.is_file())

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            build_dir = tdir / "build"
            fab_dir = tdir / "fab"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "run_pipeline.py"),
                    "--spec", str(spec_path),
                    "--out-dir", str(build_dir),
                    "--export-dir", str(fab_dir),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            report = json.loads((build_dir / "reports" / "pipeline_report.json").read_text(encoding="utf-8"))
            laws = report["iron_laws"]
            self.assertTrue(laws["all_passed"], msg=json.dumps(laws, indent=2))
            self.assertEqual(laws["status"], "passed")
            self.assertTrue(laws["erc_zero_errors"]["passed"])
            self.assertTrue(laws["routed_100_percent"]["passed"])
            self.assertEqual(laws["routed_100_percent"]["drc_unconnected_count"], 0)
            self.assertEqual(laws["routed_100_percent"]["ast_incomplete_nets"], 0)
            self.assertTrue(laws["drc_zero_errors"]["passed"])
            self.assertTrue(laws["si_emc_zero_unwaived"]["passed"])
            self.assertEqual(report["repair_suggestions"], [])

            self.assertTrue((fab_dir / "etch_mirror_B_Cu.pdf").is_file())
            self.assertTrue((fab_dir / "diy_jumper_list.md").is_file())
            self.assertTrue((fab_dir / "diy_jumper_list.csv").is_file())
            self.assertTrue(list(fab_dir.glob("*.drl")))
            self.assertTrue(list(fab_dir.glob("*-drl_map.pdf")))
            self.assertTrue((fab_dir / "esp32_diy_closed_loop.step").is_file())

    def test_live_kicad_failure_diagnostics_blocks_export_without_flag(self) -> None:
        if not kicad_gate.find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "unrouted.json"
            spec_path.write_text(json.dumps(_minimal_two_part_contract(project="unrouted"), indent=2), encoding="utf-8")
            fab_dir = tdir / "fab"
            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build",
                routing_strategy="skip",
                export_dir=fab_dir,
                no_kicad_lib=True,
            )
            self.assertEqual(rc, 1)
            self.assertFalse(rep["iron_laws"]["all_passed"])
            self.assertFalse(rep["iron_laws"]["routed_100_percent"]["passed"])
            self.assertGreater(rep["iron_laws"]["routed_100_percent"]["drc_unconnected_count"], 0)
            self.assertTrue(any(s["code"] in ("INCOMPLETE_NET", "UNCONNECTED_ITEM") for s in rep["repair_suggestions"]))
            self.assertEqual(rep["stages"]["export"]["status"], "skipped_gate_failed")
            self.assertFalse(fab_dir.exists())


class TestReferenceBoardComparisonDemo(unittest.TestCase):
    def test_run_comparison_demo_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "cmp.json"
            cmd = [
                sys.executable,
                str(DEMO_DIR / "run_comparison.py"),
                "--seeds", "2",
                "--out-json", str(out_json),
            ]
            if not kicad_gate.find_kicad_cli():
                cmd.append("--skip-kicad-cli")
            proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertTrue(out_json.is_file())
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(data["results"]), 3)
            for row in data["results"]:
                self.assertEqual(row["overlaps"], 0)
                self.assertGreater(row["hpwl_mm"], 0.0)


class TestPhase5DocsStdlibAndHygiene(unittest.TestCase):
    def test_stdlib_only_imports_in_phase5_modules(self) -> None:
        targets = [
            SCRIPTS_DIR / "run_pipeline.py",
            DEMO_DIR / "run_comparison.py",
            *sorted((SCRIPTS_DIR / "_pipeline").glob("*.py")),
        ]
        allowed = set(sys.stdlib_module_names) | {
            "__future__",
            "scripts",
            "audit_si_emc", "calc_impedance",
            "kicad_gate",
            "run_pipeline",
            "optimize_placement",
            "route_freerouting",
            "validate_gerbers",
            "_eco",
            "_kicad_env",
            "_pipeline",
            "_placement",
            "_routing",
            "_scaffold",
            "_sexp",
        }
        for fpath in targets:
            tree = ast.parse(fpath.read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        imported.add(node.module.split(".")[0])
            disallowed = imported - allowed
            self.assertFalse(disallowed, msg=f"Non-stdlib import in {fpath.name}: {disallowed}")

    def test_dual_import_styles_for_pipeline_and_runner(self) -> None:
        cmds = [
            "import sys; sys.path.insert(0, 'scripts'); import run_pipeline, _pipeline; assert hasattr(_pipeline, 'check_pcb_connectivity')",
            "from scripts import run_pipeline, _pipeline; assert callable(run_pipeline.run_pipeline) and callable(_pipeline.build_fab_pack)",
        ]
        for code in cmds:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)

    def test_acceptance_and_skill_docs_and_repo_hygiene(self) -> None:
        acc_path = DOCS_DIR / "acceptance.md"
        self.assertTrue(acc_path.is_file())
        acc_text = acc_path.read_text(encoding="utf-8")
        for needle in ("ERC", "DRC", "unconnected_items", "SI/EMC", "fallback", "--lock"):
            self.assertIn(needle, acc_text)

        skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("## Pre-flight — Optional KiCad MCP Detection", skill_text)
        self.assertNotIn("Silent Dispatch Matrix", skill_text)
        self.assertNotIn("setup_kicad_mcp", skill_text)
        self.assertIn("Pure Python", skill_text)
        self.assertIn("run_pipeline.py", skill_text)
        self.assertIn("docs/acceptance.md", skill_text)

        # Hygiene scan: no personal absolute paths leaked in Phase 5 files
        personal_re = re.compile(r"(?:[A-Za-z]:\\\\Users\\\\|[A-Za-z]:/Users/|/Users/[a-zA-Z0-9._-]+/|/home/[a-zA-Z0-9._-]+/)")
        check_paths = [
            SCRIPTS_DIR / "run_pipeline.py",
            *sorted((SCRIPTS_DIR / "_pipeline").glob("*.py")),
            *sorted(DEMO_DIR.glob("*")),
            acc_path,
            REPO_ROOT / "SKILL.md",
            REPO_ROOT / "README.md",
            REPO_ROOT / "README.zh-TW.md",
            REPO_ROOT / "CHANGELOG.md",
            Path(__file__),
        ]
        for p in check_paths:
            if p.is_file():
                txt = p.read_text(encoding="utf-8")
                self.assertIsNone(personal_re.search(txt), msg=f"Personal path pattern found in {p}")


if __name__ == "__main__":
    unittest.main()
