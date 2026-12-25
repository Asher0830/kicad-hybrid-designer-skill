#!/usr/bin/env python3
"""Unit and integration tests for v0.7.1 7.1A (BOM-001/BOM-002) and 7.1B (CPL-001 & SVG)."""

from __future__ import annotations

import ast
import io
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

from scripts._pipeline.bom_audit import audit_bom, check_lcsc_online, validate_bom_offline  # noqa: E402
from scripts._pipeline.cpl_orientation import (  # noqa: E402
    apply_cpl_rotations,
    load_rotation_table,
    render_cpl_orientation_svg,
    resolve_rotation_offset,
)
from scripts._pipeline.diagnostics import build_repair_suggestions  # noqa: E402
from scripts._pipeline.fab_pack import build_fab_pack  # noqa: E402
from scripts._pipeline.review_bundle import build_review_bundle  # noqa: E402


class _FakeResp:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestBomAudit71A(unittest.TestCase):
    def test_bom001_format_missing_active_conflicts_and_exemptions(self) -> None:
        components = [
            {"ref": "U1", "value": "STM32", "footprint": "Package_QFP:LQFP-48_7x7mm", "lcsc": ""},
            {"ref": "Q1", "value": "2N7002", "footprint": "Package_TO_SOT_SMD:SOT-23", "lcsc": "BAD123"},
            {"ref": "H1", "value": "M3", "footprint": "MountingHole:MountingHole_3.2mm_M3_Pad", "lcsc": ""},
            {"ref": "TP1", "value": "TP", "footprint": "TestPoint:TestPoint_Pad", "lcsc": ""},
            {"ref": "JMP1", "value": "WIRE_BRIDGE", "footprint": "Connector:Wire", "lcsc": ""},
            {"ref": "D1", "value": "DNP_TVS", "footprint": "Diode_SMD:D_SOD-123", "dnp": True, "lcsc": ""},
            # Footprint conflict for same LCSC
            {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0603", "lcsc": "C100"},
            {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805", "lcsc": "C100"},
            # Electrical value conflict for same LCSC
            {"ref": "C1", "value": "100nF", "footprint": "Capacitor_SMD:C_0603", "lcsc": "C200"},
            {"ref": "C2", "value": "1uF", "footprint": "Capacitor_SMD:C_0603", "lcsc": "C200"},
            # Functional label exemption for switches/connectors sharing same LCSC & footprint
            {"ref": "SW1", "value": "RESET", "footprint": "Button_Switch_SMD:SW_SPST_PTS810", "lcsc": "C318884"},
            {"ref": "SW2", "value": "BOOT", "footprint": "Button_Switch_SMD:SW_SPST_PTS810", "lcsc": "C318884"},
            {"ref": "J_HOST", "value": "HOST", "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04", "lcsc": "C124377"},
            {"ref": "J_SENS", "value": "SENSOR", "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04", "lcsc": "C124377"},
            # Duplicate part with different LCSC -> info consolidation hint
            {"ref": "R3", "value": "4.7k", "footprint": "Resistor_SMD:R_0603", "lcsc": "C301"},
            {"ref": "R4", "value": "4.7k", "footprint": "Resistor_SMD:R_0603", "lcsc": "C302"},
        ]
        findings = validate_bom_offline(components)
        by_kind = {}
        for f in findings:
            by_kind.setdefault(f["kind"], []).append(f)

        self.assertEqual([f["refs"][0] for f in by_kind["missing_active_lcsc"]], ["U1"])
        self.assertEqual(by_kind["missing_active_lcsc"][0]["severity"], "warning")
        self.assertEqual([f["refs"][0] for f in by_kind["invalid_lcsc_format"]], ["Q1"])
        self.assertEqual(by_kind["invalid_lcsc_format"][0]["severity"], "error")
        self.assertEqual(len(by_kind["lcsc_footprint_conflict"]), 1)
        self.assertEqual(by_kind["lcsc_footprint_conflict"][0]["lcsc"], "C100")
        self.assertEqual(len(by_kind["lcsc_value_conflict"]), 1)
        self.assertEqual(by_kind["lcsc_value_conflict"][0]["lcsc"], "C200")
        self.assertEqual(len(by_kind["duplicate_part_different_lcsc"]), 1)
        self.assertEqual(by_kind["duplicate_part_different_lcsc"][0]["severity"], "info")

    def test_bom002_mocked_online_cache_and_timeout_degradation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "lcsc_cache.json"
            calls: list[str] = []

            def fake_opener(req, timeout=8.0):
                url = req.full_url
                calls.append(url)
                if "C1001" in url:
                    return _FakeResp({"code": 200, "result": {"stockNumber": 1200, "componentLibraryType": "Basic"}})
                if "C1002" in url:
                    return _FakeResp({"code": 200, "result": {"stockNumber": 0, "componentLibraryType": "Extended"}})
                if "C1003" in url:
                    return _FakeResp({"code": 200, "result": {"stockNumber": 50, "isDiscontinued": True, "componentLibraryType": "Extended"}})
                raise TimeoutError("simulated timeout")

            contract = {
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0603", "lcsc": "C1001"},
                    {"ref": "R2", "value": "20k", "footprint": "Resistor_SMD:R_0603", "lcsc": "C1002"},
                    {"ref": "U1", "value": "OLD_IC", "footprint": "Package_SO:SOIC-8", "lcsc": "C1003"},
                    {"ref": "R3", "value": "30k", "footprint": "Resistor_SMD:R_0603", "lcsc": "C1004"},
                ]
            }
            rep = audit_bom(contract, None, check_online=True, cache_path=cache_path, order_qty=5, opener=fake_opener)
            self.assertTrue(rep["online_checked"])
            self.assertTrue(rep["online_check_skipped"])
            self.assertEqual(rep["summary"]["basic_part_count"], 1)
            self.assertEqual(rep["summary"]["extended_part_count"], 2)
            kinds = {f["lcsc"]: (f["rule_id"], f["kind"], f["severity"]) for f in rep["findings"] if f["rule_id"] == "BOM-002"}
            self.assertEqual(kinds["C1002"], ("BOM-002", "out_of_stock", "warning"))
            self.assertEqual(kinds["C1003"], ("BOM-002", "discontinued", "error"))
            self.assertEqual(kinds["C1004"], ("BOM-002", "online_check_skipped", "info"))
            self.assertEqual(len(calls), 4)

            # Second call should hit 24h cache for C1001..C1003 and only retry skipped C1004
            calls.clear()
            res2 = check_lcsc_online(["C1001", "C1002", "C1003", "C1004"], cache_path, opener=fake_opener)
            self.assertTrue(res2["C1001"]["cached"])
            self.assertEqual(len(calls), 1)
            self.assertIn("C1004", calls[0])

    def test_existing_demo2_ref4l_zero_false_lcsc_conflicts(self) -> None:
        for rel in ("demo/demo2_stm32_data_logger/design.json", "tests/fixtures/reference_4l_highspeed_eth.json"):
            data = json.loads((REPO_ROOT / rel).read_text(encoding="utf-8-sig"))
            findings = validate_bom_offline(data["components"])
            conflicts = [f for f in findings if f["severity"] == "error"]
            self.assertEqual(conflicts, [], msg=f"Unexpected BOM-001 errors in {rel}: {conflicts}")


class TestCplOrientation71B(unittest.TestCase):
    def test_rotation_precedence_and_cpl001_strict(self) -> None:
        table = load_rotation_table()
        # Override beats rot_table
        self.assertEqual(resolve_rotation_offset({"jlcpcb_rot_offset": 90}, "Package_SO:SOIC-8", table), (90.0, "override", "high"))
        # rot_table exact match
        self.assertEqual(resolve_rotation_offset({}, "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", table), (270.0, "rot_table", "high"))
        self.assertEqual(resolve_rotation_offset({}, "Package_TO_SOT_SMD:SOT-23", table), (180.0, "rot_table", "high"))
        self.assertEqual(resolve_rotation_offset({}, "Package_TO_SOT_SMD:SOT-23-5", table), (0.0, "rot_table", "medium"))
        # Unknown falls back to default 0 deg low confidence
        self.assertEqual(resolve_rotation_offset({}, "CustomLib:Mystery_IC", table), (0.0, "default", "low"))

        rows = [
            {"ref": "U1", "footprint": "Package_DFN_QFN:QFN-24", "raw_rot_deg": 0.0, "side": "Top"},
            {"ref": "U2", "footprint": "Package_SO:SOIC-8", "raw_rot_deg": 0.0, "side": "Top"},
            {"ref": "R1", "footprint": "Resistor_SMD:R_0603", "raw_rot_deg": 90.0, "side": "Top"},
        ]
        rot_info, findings_info = apply_cpl_rotations(rows, {"components": []}, table, strict_cpl=False)
        self.assertEqual({r["ref"]: r["final_rot_deg"] for r in rot_info}, {"U1": 270.0, "U2": 270.0, "R1": 90.0})
        self.assertEqual([f["ref"] for f in findings_info], ["U1"])
        self.assertEqual(findings_info[0]["severity"], "info")

        _, findings_strict = apply_cpl_rotations(rows, {"components": []}, table, strict_cpl=True)
        self.assertEqual(findings_strict[0]["severity"], "warning")

    def test_svg_generation_and_fab_pack_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "board.kicad_pcb"
            pcb.write_text(
                """(kicad_pcb (version 20260206) (generator "test")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "GND")
  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))
  (footprint "Package_DFN_QFN:QFN-24" (layer "F.Cu") (at 15 15 0)
    (property "Reference" "U1") (property "Value" "MCU")
    (pad "1" smd rect (at -2 -2) (size 0.5 0.5) (layers "F.Cu") (net 1 "GND"))
  )
  (footprint "Package_SO:SOIC-8" (layer "B.Cu") (at 28 15 90)
    (property "Reference" "U2") (property "Value" "OPAMP")
    (pad "1" smd rect (at -2 -1.5) (size 0.6 0.6) (layers "B.Cu") (net 1 "GND"))
  )
)""",
                encoding="utf-8",
            )
            contract = {
                "project": "cpl_svg_test",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "components": [
                    {"ref": "U1", "value": "MCU", "footprint": "Package_DFN_QFN:QFN-24", "lcsc": "C111"},
                    {"ref": "U2", "value": "OPAMP", "footprint": "Package_SO:SOIC-8", "lcsc": "C222"},
                ],
            }
            pack = build_fab_pack("jlcpcb-2l", tdir / "fab", pcb_path=pcb, contract=contract, strict_cpl=True)
            svg_path = Path(pack["cpl_orientation_svg"])
            self.assertTrue(svg_path.is_file())
            svg_text = svg_path.read_text(encoding="utf-8")
            self.assertIn("<svg", svg_text)
            self.assertIn('fill="#dc2626"', svg_text)  # Pin 1 red dot
            self.assertIn("marker-end=\"url(#arr)\"", svg_text)  # 0-deg arrow
            self.assertIn('stroke="#ea580c"', svg_text)  # Orange review box for U1
            self.assertIn("U1 (+270", svg_text)
            self.assertEqual(pack["cpl_audit"]["manual_review_count"], 1)

            # Verify diagnostics & review_bundle integration
            sugs = build_repair_suggestions(
                deep_validation=None,
                erc_report={"present": False, "error_count": 0, "warning_count": 0, "violations": []},
                drc_report={"present": False, "error_count": 0, "warning_count": 0, "unconnected_count": 0, "violations": [], "unconnected_items": []},
                connectivity={"incomplete_nets": [], "same_layer_shorts": []},
                diy_errors=[],
                si_report=None,
                fab_mode="jlcpcb-2l",
                bom_audit={"findings": [{"rule_id": "BOM-001", "severity": "warning", "refs": ["U1"], "message": "missing"}]},
                cpl_audit=pack["cpl_audit"],
            )
            self.assertEqual({s["code"] for s in sugs}, {"BOM-001", "CPL-001"})
            rb = build_review_bundle(
                contract=contract,
                eff_contract=contract,
                fab_mode="jlcpcb-2l",
                files={},
                previews={},
                stages={},
                iron_laws={},
                connectivity=None,
                si_report=None,
                exports_manifest={"fab_pack": pack},
                repair_suggestions=sugs,
                stage_timings_s={},
                elapsed_sec=0.1,
            )
            self.assertEqual(rb["cpl_orientation"]["manual_review_count"], 1)

    def test_step1_modules_ast_max_120_lines(self) -> None:
        for rel in ("scripts/_pipeline/bom_audit.py", "scripts/_pipeline/cpl_orientation.py", "scripts/_pipeline/review_bundle.py"):
            path = REPO_ROOT / rel
            tree = ast.parse(path.read_text(encoding="utf-8"))
            bad = [
                f"{path.name}:{n.name}={(n.end_lineno or n.lineno) - n.lineno + 1}"
                for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (n.end_lineno or n.lineno) - n.lineno + 1 > 120
            ]
            self.assertEqual(bad, [], msg=bad)


if __name__ == "__main__":
    unittest.main()
