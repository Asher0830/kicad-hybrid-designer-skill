"""Unit tests for v0.6.0 Pillar 1: pinout contract stub emitter & deep preflight checks."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import import_pkg_pinout  # noqa: E402
from _pipeline.diagnostics import build_repair_suggestions  # noqa: E402
from _scaffold import validate_and_normalize_contract  # noqa: E402
from _scaffold.deep_validate import run_deep_validation  # noqa: E402

CUSTOM_LIB = ROOT / "tests" / "fixtures" / "custom_lib.pretty"
DEMO1 = ROOT / "demo" / "demo1_diy_pwm_driver" / "design.json"
DEMO2 = ROOT / "demo" / "demo2_stm32_data_logger" / "design.json"
DEMO3 = ROOT / "demo" / "demo3_artix7_fpga_carrier" / "design.json"
DEMO3_PKG = ROOT / "demo" / "demo3_artix7_fpga_carrier" / "xc7a35tftg256pkg.txt"


def _minimal_contract(**overrides) -> dict:
    base = {
        "schema_version": "2.0",
        "project": "v060_preflight_test",
        "board": {"width_mm": 60.0, "height_mm": 40.0, "origin_mm": [0.0, 0.0], "layers": 4},
        "components": [],
        "routes": [],
        "pours": [],
        "keepouts": [],
        "mounting_holes": [],
    }
    base.update(overrides)
    return base


class TestImportPkgContractStub(unittest.TestCase):
    def test_emit_stub_standalone_and_with_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            stub_path = tmp / "u1_stub.json"
            sym_path = tmp / "u1.kicad_sym"
            io_csv = tmp / "io_map.csv"
            pwr_json = tmp / "power_map.json"
            io_csv.write_text("ball,net_name\nN11,CLK_IN\nA3,NC\n", encoding="utf-8")
            pwr_json.write_text(json.dumps({"VCCO_34": "+3V3_BANK34", "VCCINT": "+1V0"}), encoding="utf-8")

            # Standalone CLI invocation without --out
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "import_pkg_pinout.py"),
                    "--pkg", str(DEMO3_PKG),
                    "--emit-contract-stub", str(stub_path),
                    "--ref", "U1",
                    "--footprint", "Package_BGA:BGA-256_17.0x17.0mm_Layout16x16_P1.0mm",
                    "--io-map", str(io_csv),
                    "--power-map", str(pwr_json),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            summary = json.loads(proc.stdout)
            self.assertIn("stub_path", summary)
            self.assertGreater(summary["diff_pair_hint_count"], 0)
            stub = json.loads(stub_path.read_text(encoding="utf-8"))
            self.assertEqual(stub["ref"], "U1")
            self.assertEqual(stub["pins"].get("N11"), "CLK_IN")
            self.assertIn("A3", stub["nc"])
            self.assertNotIn("A3", stub["pins"])

            # Verify power groups, nc disjointness, and diff_pair_hints
            pg = stub["power_groups"]
            self.assertIn("+1V0", pg)
            self.assertIn("+3V3_BANK34", pg)
            self.assertIn("GND", pg)
            self.assertTrue(any(k.startswith("VCCO_") or k == "+3V3_BANK34" for k in pg))
            self.assertTrue(set(stub["pins"].keys()).isdisjoint(set(stub["nc"])))
            self.assertGreater(len(stub["diff_pair_hints"]), 0)

            # Combined invocation with --out
            sym_res = import_pkg_pinout.main(
                [
                    "--pkg", str(DEMO3_PKG),
                    "--out", str(sym_path),
                    "--emit-contract-stub", str(stub_path),
                    "--ref", "U2",
                ]
            )
            self.assertEqual(sym_res, 0)
            self.assertTrue(sym_path.is_file())
            self.assertGreater(sym_path.stat().st_size, 1000)

            # Reload U2 stub written by combined invocation and validate inside a Contract v2 document
            stub = json.loads(stub_path.read_text(encoding="utf-8"))
            wrapper = _minimal_contract(
                components=[
                    {
                        "ref": stub["ref"],
                        "value": stub["value"],
                        "lib_id": stub["lib_id"],
                        "footprint": stub["footprint"],
                        "x_mm": 30.0,
                        "y_mm": 20.0,
                        "pins": stub["pins"],
                        "nc": stub["nc"],
                    }
                ]
            )
            norm = validate_and_normalize_contract(wrapper, default_project="stub_check")
            self.assertEqual(norm["components"][0]["ref"], "U2")


class TestValRoute001(unittest.TestCase):
    def test_route_geometry_crossing_angles_pads_and_diff_3w(self) -> None:
        raw = _minimal_contract(
            netclasses={
                "HS_CLK": ["CLK_FAST"],
                "ETH_DIFF": ["ETH_P", "ETH_N"],
                "POWER": ["+5V"],
            },
            components=[
                {
                    "ref": "U1",
                    "value": "QFN",
                    "lib_id": "Custom:QFN",
                    "footprint": "custom_lib:CustomQFN_EP",
                    "x_mm": 30.0,
                    "y_mm": 20.0,
                    "rot_deg": 0.0,
                    "layer": "F.Cu",
                    "locked": True,
                    "pins": {"1": "NET_A", "2": "NET_B", "EP": "GND"},
                    "nc": ["A1", "B1"],
                }
            ],
            routes=[
                # Crossing same-layer segments
                {"net": "SIG_X1", "layer": "F.Cu", "width_mm": 0.2, "points_mm": [[5.0, 5.0], [15.0, 5.0]]},
                {"net": "SIG_X2", "layer": "F.Cu", "width_mm": 0.2, "points_mm": [[10.0, 2.0], [10.0, 8.0]]},
                # Acute bend (< 88 deg)
                {"net": "SIG_ACUTE", "layer": "B.Cu", "width_mm": 0.2, "points_mm": [[5.0, 30.0], [10.0, 30.0], [6.0, 32.0]]},
                # Non-45 bend (~116 deg)
                {"net": "SIG_NON45", "layer": "B.Cu", "width_mm": 0.2, "points_mm": [[20.0, 30.0], [25.0, 30.0], [26.0, 32.0]]},
                # HS_CLK 90 deg bend (< 133 deg)
                {"net": "CLK_FAST", "layer": "B.Cu", "width_mm": 0.2, "points_mm": [[35.0, 30.0], [40.0, 30.0], [40.0, 35.0]]},
                # Passes directly over foreign pad '1' (28.5, 19.25) and NPTH (30.0, 18.0) and NC pad A1 (31.5, 19.25)
                {"net": "SIG_PAD", "layer": "F.Cu", "width_mm": 0.2, "points_mm": [[26.0, 19.25], [34.0, 19.25]]},
                {"net": "SIG_NPTH", "layer": "F.Cu", "width_mm": 0.2, "points_mm": [[27.0, 18.0], [33.0, 18.0]]},
                # Diff pair too close to POWER (violates 3W rule)
                {"net": "ETH_P", "layer": "F.Cu", "width_mm": 0.2, "points_mm": [[42.0, 10.0], [55.0, 10.0]]},
                {"net": "+5V", "layer": "F.Cu", "width_mm": 0.4, "points_mm": [[42.0, 10.55], [55.0, 10.55]]},
            ],
        )
        contract = validate_and_normalize_contract(raw)
        res = run_deep_validation(contract, footprints_dirs=[CUSTOM_LIB], symbols_dirs=[], no_kicad_lib=False)
        err_msgs = [e["message"] for e in res["errors"] if e["rule_id"] == "VAL-ROUTE-001"]
        warn_msgs = [w["message"] for w in res["warnings"] if w["rule_id"] == "VAL-ROUTE-001"]
        joined_err = "\n".join(err_msgs)
        joined_warn = "\n".join(warn_msgs)

        self.assertIn("cross", joined_err.lower())
        self.assertIn("SIG_ACUTE", joined_err)
        self.assertIn("SIG_PAD", joined_err)
        self.assertIn("SIG_NPTH", joined_err)
        self.assertIn("SIG_NON45", joined_warn)
        self.assertIn("CLK_FAST", joined_warn)
        self.assertIn("3w", joined_warn.lower(), joined_warn)

        # Verify build_repair_suggestions forwards at_mm, target, suggested_action
        suggestions = build_repair_suggestions(
            deep_validation=res,
            erc_report={"present": False, "errors": []},
            drc_report={"present": False, "errors": []},
            connectivity={"incomplete_nets": [], "same_layer_shorts": []},
            diy_errors=[],
            si_report={"errors": []},
            fab_mode="jlcpcb-4layer",
            freerouting_skipped=False,
        )
        val_route_sugs = [s for s in suggestions if "VAL-ROUTE-001" in str(s.get("code") or s.get("rule_id") or s.get("message"))]
        self.assertTrue(any(s.get("at_mm") is not None and s.get("suggested_action") for s in val_route_sugs), val_route_sugs)


class TestValPour002(unittest.TestCase):
    def test_missing_tie_via_and_high_priority_occlusion_and_smd_info(self) -> None:
        raw = _minimal_contract(
            board={"width_mm": 60.0, "height_mm": 40.0, "origin_mm": [0.0, 0.0], "layers": 6},
            components=[
                {
                    "ref": "U1",
                    "value": "IC",
                    "lib_id": "Custom:QFN",
                    "footprint": "custom_lib:CustomQFN_EP",
                    "x_mm": 20.0,
                    "y_mm": 20.0,
                    "layer": "F.Cu",
                    "locked": True,
                    "pins": {"1": "+1V2", "2": "+3V3", "EP": "GND"},
                    "nc": ["A1", "B1"],
                },
                {
                    "ref": "J1",
                    "value": "HDR",
                    "lib_id": "Connector:HDR",
                    "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
                    "x_mm": 45.0,
                    "y_mm": 20.0,
                    "layer": "F.Cu",
                    "locked": True,
                    "pins": {"1": "+5V", "2": "GND"},
                },
            ],
            pours=[
                # +3V3 base plane on In3.Cu (priority 0)
                {
                    "net": "+3V3",
                    "layer": "In3.Cu",
                    "priority": 0,
                    "points_mm": [[1.0, 1.0], [59.0, 1.0], [59.0, 39.0], [1.0, 39.0]],
                },
                # +1V8 higher-priority island on In3.Cu occluding +3V3 tie via at (30, 20)
                {
                    "net": "+1V8",
                    "layer": "In3.Cu",
                    "priority": 2,
                    "points_mm": [[25.0, 15.0], [35.0, 15.0], [35.0, 25.0], [25.0, 25.0]],
                },
                # +1V2 island covering SMD pad U1.1 (18.5, 19.25) with zero declared tie vias (info, not error)
                {
                    "net": "+1V2",
                    "layer": "In2.Cu",
                    "priority": 1,
                    "points_mm": [[15.0, 15.0], [22.0, 15.0], [22.0, 22.0], [15.0, 22.0]],
                },
                # +5V higher-priority island covering U1.1 (18.5, 19.25) on In2.Cu -> emits info for +1V2 SMD pad
                {
                    "net": "+5V",
                    "layer": "In2.Cu",
                    "priority": 2,
                    "points_mm": [[16.0, 17.0], [21.0, 17.0], [21.0, 21.0], [16.0, 21.0]],
                },
            ],
            routes=[
                # Tie via for +3V3 trapped under +1V8 island
                {"net": "+3V3", "layer": "F.Cu", "width_mm": 0.25, "points_mm": [[30.0, 20.0], [30.5, 20.0]], "vias": [[30.0, 20.0]]},
                # +1V8 tie via placed outside its island (so +1V8 also triggers missing coverage)
                {"net": "+1V8", "layer": "F.Cu", "width_mm": 0.25, "points_mm": [[10.0, 30.0], [10.5, 30.0]], "vias": [[10.0, 30.0]]},
            ],
        )
        contract = validate_and_normalize_contract(raw)
        res = run_deep_validation(contract, footprints_dirs=[CUSTOM_LIB], symbols_dirs=[], no_kicad_lib=False)
        pour_errs = [e for e in res["errors"] if e["rule_id"] == "VAL-POUR-002"]
        pour_infos = [i for i in res.get("infos", []) if i["rule_id"] == "VAL-POUR-002"]

        err_text = "\n".join(e["message"] for e in pour_errs)
        self.assertIn("+3V3", err_text)
        self.assertIn("+1V8", err_text)
        # Occlusion error should suggest trimming direction
        occl_err = [e for e in pour_errs if "+3V3" in e["message"] and "+1V8" in e["message"]]
        self.assertTrue(occl_err, pour_errs)
        self.assertTrue(any(d in occl_err[0].get("suggested_action", "").lower() for d in ("north", "south", "east", "west", "trim", "shrink")), occl_err[0])
        # SMD-only power pad without declared via emits info, not error
        self.assertFalse(any("+1V2" in e["message"] for e in pour_errs), pour_errs)
        self.assertTrue(any("+1V2" in i["message"] for i in pour_infos), pour_infos)


class TestValMech002AndDemoTiming(unittest.TestCase):
    def test_locked_rotated_overlap_error_and_unlocked_warning(self) -> None:
        raw_locked = _minimal_contract(
            components=[
                {
                    "ref": "R1",
                    "value": "10k",
                    "lib_id": "Device:R",
                    "footprint": "custom_lib:CustomR_Asym",
                    "x_mm": 20.0,
                    "y_mm": 20.0,
                    "rot_deg": 45.0,
                    "layer": "F.Cu",
                    "locked": True,
                    "pins": {"1": "A", "2": "B"},
                },
                {
                    "ref": "R2",
                    "value": "10k",
                    "lib_id": "Device:R",
                    "footprint": "custom_lib:CustomR_Asym",
                    "x_mm": 21.5,
                    "y_mm": 20.5,
                    "rot_deg": 0.0,
                    "layer": "F.Cu",
                    "locked": True,
                    "pins": {"1": "B", "2": "C"},
                },
            ]
        )
        res_err = run_deep_validation(validate_and_normalize_contract(raw_locked), footprints_dirs=[CUSTOM_LIB], symbols_dirs=[], no_kicad_lib=False)
        mech_errs = [e for e in res_err["errors"] if e["rule_id"] == "VAL-MECH-002"]
        self.assertTrue(mech_errs, res_err["errors"])
        self.assertIn("overlap", mech_errs[0]["message"].lower())
        self.assertIn("mm", mech_errs[0]["message"])

        raw_unlocked = json.loads(json.dumps(raw_locked))
        raw_unlocked["components"][1]["locked"] = False
        res_warn = run_deep_validation(validate_and_normalize_contract(raw_unlocked), footprints_dirs=[CUSTOM_LIB], symbols_dirs=[], no_kicad_lib=False)
        self.assertFalse(any(e["rule_id"] == "VAL-MECH-002" for e in res_warn["errors"]), res_warn["errors"])
        self.assertTrue(any(w["rule_id"] == "VAL-MECH-002" for w in res_warn["warnings"]), res_warn["warnings"])

    def test_demos_zero_mech_errors_and_demo3_under_1s(self) -> None:
        for demo_path in (DEMO1, DEMO2, DEMO3):
            contract = validate_and_normalize_contract(
                json.loads(demo_path.read_text(encoding="utf-8-sig")),
                default_project=demo_path.parent.name,
                base_dir=demo_path.parent,
            )
            t0 = time.monotonic()
            res = run_deep_validation(contract, footprints_dirs=[], symbols_dirs=[], no_kicad_lib=True)
            dt = time.monotonic() - t0
            mech_errs = [e for e in res["errors"] if e["rule_id"] == "VAL-MECH-002"]
            self.assertEqual(mech_errs, [], f"{demo_path.name}: {mech_errs}")
            if demo_path == DEMO3:
                self.assertLess(dt, 1.0, f"Demo 3 deep_validate took {dt:.3f}s")


if __name__ == "__main__":
    unittest.main()
