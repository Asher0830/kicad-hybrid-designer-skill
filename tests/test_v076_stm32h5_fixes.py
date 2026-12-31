#!/usr/bin/env python3
"""Regression tests for kicad-hybrid-designer v0.7.6 (STM32H5 6-layer real-board fixes)."""

from __future__ import annotations

import json
import os
import subprocess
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

from scripts import audit_si_emc, calc_impedance, run_pipeline  # noqa: E402
from scripts._kicad_env import find_kicad_cli  # noqa: E402
from scripts._pipeline.actionable_fixes import format_actionable_fixes  # noqa: E402
from scripts._pipeline.cache import (  # noqa: E402
    save_stage_snapshot,
    try_restore_stage_snapshot,
)
from scripts._pipeline.repair_only import (  # noqa: E402
    collect_repair_target_nets,
    run_targeted_repair_pass,
    strip_target_and_lock_clean_copper,
)
from scripts._routing.astar import BoardRouter, route_pcb_astar  # noqa: E402
from scripts._routing.common import RoutingRules  # noqa: E402
from scripts._routing.polish import polish_pcb_ast  # noqa: E402
from scripts._scaffold._validate_circuits import validate_circuits  # noqa: E402
from scripts._scaffold._validate_geometry import check_courtyard_collisions_and_bounds  # noqa: E402
from scripts._scaffold.contract import validate_and_normalize_contract  # noqa: E402
from scripts._scaffold.deep_validate import run_deep_validation  # noqa: E402
from scripts._scaffold.mcu_extract import extract_mcu_symbol_contract_stub  # noqa: E402
from scripts._scaffold.symbols import resolve_component_pins_with_symbol  # noqa: E402
from scripts._sexp import parse_sexp  # noqa: E402


class TestV076STM32H5Fixes(unittest.TestCase):
    def test_val_mech_002_mounting_hole_overlap_with_locked_header(self) -> None:
        contract = {
            "board": {"width_mm": 60.0, "height_mm": 40.0, "origin_mm": [0.0, 0.0], "outline": "rect"},
            "mounting_holes": [{"ref": "H1", "x_mm": 5.0, "y_mm": 5.0, "drill_mm": 2.2, "pad_mm": 4.0}],
        }
        world_cy = {
            "J1": {
                "ref": "J1",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_2x05_P2.54mm_Vertical",
                "layer": "F.Cu",
                "x_mm": 6.0,
                "y_mm": 5.0,
                "rot_deg": 0.0,
                "locked": True,
                "dnp": False,
                "exact": True,
                "sides": {
                    "F.Cu": {
                        "aabb": (4.0, 2.0, 8.0, 8.0),
                        "obb": [(4.0, 2.0), (8.0, 2.0), (8.0, 8.0), (4.0, 8.0)],
                        "polys": [[(4.0, 2.0), (8.0, 2.0), (8.0, 8.0), (4.0, 8.0)]],
                    }
                },
            }
        }
        errors: list[dict] = []
        warnings: list[dict] = []
        check_courtyard_collisions_and_bounds(contract, errors, warnings, world_courtyards_by_ref=world_cy)
        self.assertTrue(any(e["rule_id"] == "VAL-MECH-002" and "H1" in e["ref"] and "J1" in e["ref"] for e in errors))

    def test_val_ckt_008_duplicate_power_out_and_underscore_refs(self) -> None:
        contract = {
            "board": {"layers": 6},
            "net_to_class": {"+3V3": "POWER", "VCAP": "POWER"},
            "mounting_holes": [],
            "pours": [],
            "components": [
                {"ref": "U_MCU", "dnp": False, "footprint": "QFP", "value": "MCU", "pins": {"70": "VCAP", "142": "VCAP", "1": "+3V3", "2": "GND"}},
                {"ref": "U_FLASH", "dnp": False, "footprint": "SOIC-8", "value": "FLASH", "pins": {"1": "CS", "2": "SO", "3": "+3V3", "4": "GND"}},
                {"ref": "C_DEC1", "dnp": False, "footprint": "C_0402", "value": "100nF", "pins": {"1": "+3V3", "2": "GND"}},
                {"ref": "R_CC1", "dnp": False, "footprint": "R_0603", "value": "5.1k", "pins": {"1": "USB_CC1", "2": "GND"}},
                {"ref": "Y_HSE", "dnp": False, "footprint": "Crystal", "value": "25MHz", "pins": {"1": "HSE_IN", "2": "HSE_OUT"}},
                {"ref": "C_HSE1", "dnp": False, "footprint": "C_0402", "value": "12pF", "pins": {"1": "HSE_IN", "2": "GND"}},
                {"ref": "C_HSE2", "dnp": False, "footprint": "C_0402", "value": "12pF", "pins": {"1": "HSE_OUT", "2": "GND"}},
            ],
        }
        resolved_pins = {c["ref"]: dict(c["pins"]) for c in contract["components"]}
        resolved_nc = {c["ref"]: set() for c in contract["components"]}
        elec = {"U_MCU": {"70": "power_out", "142": "power_out", "1": "power_in", "2": "power_in"}}
        warns: list[dict] = []
        validate_circuits(
            contract,
            resolved_pins,
            resolved_nc,
            {},
            warns,
            sym_pin_elec_types_by_ref=elec,
        )
        rule_ids = [w["rule_id"] for w in warns]
        self.assertIn("VAL-CKT-008", rule_ids)
        self.assertNotIn("VAL-CKT-003", rule_ids)
        self.assertNotIn("VAL-CKT-005", rule_ids)
        self.assertNotIn("VAL-CKT-007", rule_ids)

    def test_si002_dual_skew_metrics_and_cli(self) -> None:
        segs = [
            {"start": (0.0, 0.0), "end": (10.0, 0.0), "layer": "F.Cu", "net": "USB_D_P", "width": 0.15},
            {"start": (2.0, 0.0), "end": (2.0, 1.8), "layer": "F.Cu", "net": "USB_D_P", "width": 0.15},
            {"start": (0.0, 0.6), "end": (10.0, 0.6), "layer": "F.Cu", "net": "USB_D_N", "width": 0.15},
        ]
        fps = [
            {"ref": "U1", "dnp": False, "pads": [{"at": (0.0, 0.0), "net": "USB_D_P", "type": "smd", "layers": ["F.Cu"]}, {"at": (0.0, 0.6), "net": "USB_D_N", "type": "smd", "layers": ["F.Cu"]}]},
            {"ref": "J1", "dnp": False, "pads": [{"at": (10.0, 0.0), "net": "USB_D_P", "type": "smd", "layers": ["F.Cu"]}, {"at": (10.0, 0.6), "net": "USB_D_N", "type": "smd", "layers": ["F.Cu"]}, {"at": (2.0, 1.8), "net": "USB_D_P", "type": "smd", "layers": ["F.Cu"]}]},
        ]
        pro_nc = {"USB_D_P": {"USB_DIFF"}, "USB_D_N": {"USB_DIFF"}}
        metrics_m, warns_m = audit_si_emc.analyze_diff_pair_skews(
            segs, None, pro_netclasses=pro_nc, footprints=fps, skew_metric="main"
        )
        self.assertEqual(warns_m, [])
        self.assertAlmostEqual(metrics_m[0]["skew_main_mm"], 0.0, places=2)
        self.assertAlmostEqual(metrics_m[0]["skew_total_kicad_mm"], 1.8, places=2)

        metrics_b, warns_b = audit_si_emc.analyze_diff_pair_skews(
            segs, None, pro_netclasses=pro_nc, footprints=fps, skew_metric="both"
        )
        self.assertEqual(len(warns_b), 1)
        self.assertFalse(metrics_b[0]["within_limit"])
        self.assertAlmostEqual(warns_b[0]["skew_mm"], 1.8, places=2)

    def test_incremental_resume_and_repair_only_preserve_clean_copper(self) -> None:
        pcb_routed = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "CLEAN") (net 2 "BROKEN")\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 5 5 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "CLEAN"))\n'
            '    (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "BROKEN"))\n'
            '  )\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 15 5 0)\n'
            '    (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "CLEAN"))\n'
            '    (pad "2" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "BROKEN"))\n'
            '  )\n'
            '  (segment (start 5 5) (end 15 5) (width 0.2) (layer "F.Cu") (net 1) (uuid "clean-1"))\n'
            '  (segment (start 7 5) (end 9 5) (width 0.2) (layer "F.Cu") (net 2) (uuid "broken-1"))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cache_dir = tdp / ".cache"
            pcb = tdp / "b.kicad_pcb"
            pro = tdp / "b.kicad_pro"
            dru = tdp / "b.kicad_dru"
            pro.write_text("{}", encoding="utf-8")
            dru.write_text("(version 1)\n", encoding="utf-8")
            # Empty placement snapshot + non-empty routing snapshot with matching placement hash
            pcb.write_text('(kicad_pcb (version 20240108) (net 0 ""))\n', encoding="utf-8")
            h_old = {"structure_sha256": "S1", "placement_sha256": "P1", "routing_sha256": "R_OLD", "pour_sha256": "Z1"}
            h_new = {"structure_sha256": "S1", "placement_sha256": "P1", "routing_sha256": "R_NEW", "pour_sha256": "Z1"}
            save_stage_snapshot(cache_dir, "placement", pcb, h_old)
            pcb.write_text(pcb_routed, encoding="utf-8")
            save_stage_snapshot(cache_dir, "routing", pcb, h_old)

            ok, _, info = try_restore_stage_snapshot(
                cache_dir, "routing", pcb_path=pcb, pro_path=pro, dru_path=dru,
                hashes=h_new, eff_contract={"routing": {"incremental_reroute": True}},
            )
            self.assertTrue(ok)
            self.assertTrue(info.get("preserved_routed_snapshot"))
            self.assertIn("(segment ", pcb.read_text(encoding="utf-8"))

            root = parse_sexp(pcb.read_text(encoding="utf-8"))
            targets, by_reason = collect_repair_target_nets(root)
            self.assertIn("BROKEN", targets)
            self.assertNotIn("CLEAN", targets)
            self.assertIn("BROKEN", by_reason["unconnected"])
            kept, temp_locks, stats = strip_target_and_lock_clean_copper(root, targets)
            self.assertEqual(stats["preserved_segments"], 1)
            self.assertEqual(stats["stripped_segments"], 1)
            self.assertIn("clean-1", temp_locks)
            self.assertTrue(any(isinstance(n, list) and n and n[0] == "segment" for n in kept))

    def test_astar_budget_floor_sh_antipad_and_full_layer_via_clearance(self) -> None:
        # 6L board with In1/In4 GND planes, USB_D_P, an SH oval thru_hole lug, and an In2.Cu blocking trace
        pads_extra = "\n".join(
            f'    (pad "{i}" smd rect (at {(i % 20) * 0.5:.2f} {(i // 20) * 0.5:.2f}) (size 0.25 0.25) (layers "F.Cu") (net 2 "SIG"))'
            for i in range(1, 210)
        )
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (3 "In3.Cu" power) (4 "In4.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SIG") (net 3 "USB_D_P") (net 4 "USB_D_N")\n'
            '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu") (polygon (pts (xy 0 0) (xy 40 0) (xy 40 30) (xy 0 30))))\n'
            '  (segment (start 25 10) (end 25 20) (width 0.2) (layer "In2.Cu") (net 2))\n'
            '  (footprint "J:USBC" (layer "F.Cu") (at 10 15 0)\n'
            '    (property "Reference" "J4")\n'
            '    (pad "SH" thru_hole oval (at 0 0) (size 1.0 2.1) (drill oval 0.6 1.7) (layers "*.Cu") (net 1 "GND"))\n'
            '  )\n'
            f'  (footprint "U:BIG" (layer "F.Cu") (at 20 5 0)\n    (property "Reference" "U1")\n{pads_extra}\n  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "b.kicad_pcb"
            dru = Path(td) / "b.kicad_dru"
            p.write_text(pcb_text, encoding="utf-8")
            dru.write_text(
                '(version 1)\n'
                '(rule "Power Rail Separation from High-Speed"\n'
                '  (condition "A.NetClass == \'POWER\' && B.NetClass == \'USB_DIFF\'")\n'
                '  (constraint clearance (min 0.6mm))\n)\n'
                '(rule "High-Speed 3W Crosstalk Clearance"\n'
                '  (condition "A.NetClass == \'USB_DIFF\'")\n'
                '  (constraint clearance (min 0.45mm))\n)\n',
                encoding="utf-8",
            )
            root = parse_sexp(pcb_text)
            contract = {"netclasses": {"POWER": ["GND"], "USB_DIFF": ["USB_D_P", "USB_D_N"]}}
            rules = RoutingRules.from_sources(p, dru_path=dru, contract=contract)
            router = BoardRouter(root, rules, contract=contract, max_expansions=3000)
            self.assertGreaterEqual(router.max_expansions_override, 20000)
            self.assertTrue(router.budget_warnings)
            # USB_D_P must avoid SH oval antipad void at (10, 15)
            self.assertTrue(router._hits_hs_antipad_void("USB_D_P", "F.Cu", 10.0, 15.0))
            self.assertFalse(router._hits_hs_antipad_void("USB_D_P", "F.Cu", 18.0, 15.0))
            # Via must reject collision with In2.Cu SIG trace at (25, 15)
            self.assertFalse(router.point_ok("USB_D_P", "F.Cu", 25.0, 15.0, 0.1, is_via=True))
            # Check top_slow_nets emitted by route_pcb_astar
            res = route_pcb_astar(root, rules, contract=contract, max_expansions=3000, target_nets=set())
            self.assertIn("top_slow_nets", res)
            self.assertIn("budget_warnings", res)

    def test_polish_cleans_short_power_via_stubs(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (via (at 10 10) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (segment (start 10.045 9.955) (end 10.0 10.0) (width 0.2) (layer "F.Cu") (net 1))\n'
            '  (segment (start 12.0 9.955) (end 10.045 9.955) (width 0.2) (layer "F.Cu") (net 1))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "p.kicad_pcb"
            pro = Path(td) / "p.kicad_pro"
            p.write_text(pcb_text, encoding="utf-8")
            pro.write_text(json.dumps({
                "net_settings": {
                    "classes": [
                        {"name": "Default", "track_width": 0.2, "clearance": 0.15},
                        {"name": "POWER", "track_width": 0.513, "clearance": 0.2},
                    ],
                    "netclass_assignments": {"GND": ["POWER"]},
                }
            }), encoding="utf-8")
            root = parse_sexp(pcb_text)
            rules = RoutingRules.from_sources(p, pro_path=pro)
            summary = polish_pcb_ast(root, chamfer_mm=0.0, split_junctions=False, rules=rules)
            self.assertEqual(summary["power_via_stubs_cleaned"], 1)
            self.assertEqual(summary["segments_after"], 1)

        # Locked via-interior redundant <0.15 mm power stub must also be cleaned while keeping neighbor locked
        pcb_locked = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (via (at 10 10) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net 1) (locked yes))\n'
            '  (segment (start 10.045 9.955) (end 10.0 10.0) (width 0.2) (layer "F.Cu") (net 1) (locked yes))\n'
            '  (segment (start 12.0 9.955) (end 10.045 9.955) (width 0.2) (layer "F.Cu") (net 1) (locked yes))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pl.kicad_pcb"
            pro = Path(td) / "pl.kicad_pro"
            p.write_text(pcb_locked, encoding="utf-8")
            pro.write_text(json.dumps({
                "net_settings": {
                    "classes": [
                        {"name": "Default", "track_width": 0.2, "clearance": 0.15},
                        {"name": "POWER", "track_width": 0.513, "clearance": 0.2},
                    ],
                    "netclass_assignments": {"GND": ["POWER"]},
                }
            }), encoding="utf-8")
            root_l = parse_sexp(pcb_locked)
            rules_l = RoutingRules.from_sources(p, pro_path=pro)
            sum_kept = polish_pcb_ast(root_l, chamfer_mm=0.0, split_junctions=False, respect_locked=True, rules=rules_l)
            self.assertEqual(sum_kept["power_via_stubs_cleaned"], 0)
            sum_l = polish_pcb_ast(
                root_l, chamfer_mm=0.0, split_junctions=False, respect_locked=True,
                clean_locked_power_stubs=True, rules=rules_l,
            )
            self.assertEqual(sum_l["power_via_stubs_cleaned"], 1)
            segs_l = [n for n in root_l if isinstance(n, list) and n and n[0] == "segment"]
            self.assertEqual(len(segs_l), 1)
            self.assertIn(["locked", "yes"], segs_l[0])

    def test_npth_dru_rule_and_windows_zone_refill_warning(self) -> None:
        res = calc_impedance.compute_impedance_summary()
        dru = calc_impedance._build_dru_snippet(res)
        self.assertIn("Same-Footprint NPTH Locating Hole Clearance", dru)
        self.assertIn("A.Parent == B.Parent", dru)

        with mock.patch.object(os, "name", "nt"):
            self.assertEqual(run_pipeline._resolve_zone_refill_timeout_sec({}), 30.0)
        text = format_actionable_fixes({
            "stages": {"zone_refill": {"unfilled_gerber_warning": True, "gerber_warning_message": "Unfilled zones!"}},
            "repair_suggestions": [{"code": "DRC_ERR", "severity": "error", "target": "x", "message": "m", "suggested_action": "a"}],
        })
        self.assertTrue(text.startswith("[ZONE_UNFILLED_WARNING]"))

        kicad_cli = find_kicad_cli()
        if kicad_cli:
            fp_path = Path(r"C:\Program Files\KiCad\10.0\share\kicad\footprints\Connector_USB.pretty\USB_C_Receptacle_GCT_USB4105-xx-A_16P_TopMnt_Horizontal.kicad_mod")
            if fp_path.is_file():
                fp_mod = fp_path.read_text(encoding="utf-8").replace('(layer "F.Cu")', '(layer "F.Cu") (at 50 50)', 1)
                pcb = (
                    '(kicad_pcb (version 20240108) (generator "test")\n'
                    '  (general (thickness 1.6))\n'
                    '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
                    '  (net 0 "") (net 1 "GND")\n'
                    '  (gr_rect (start 0 0) (end 100 100) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
                    f'  {fp_mod}\n)\n'
                )
                with tempfile.TemporaryDirectory() as td:
                    tdp = Path(td)
                    p = tdp / "u.kicad_pcb"
                    p.write_text(pcb, encoding="utf-8")
                    (tdp / "u.kicad_dru").write_text(dru, encoding="utf-8")
                    out_j = tdp / "drc.json"
                    env = dict(os.environ)
                    env["APPDATA"] = str(tdp / "cfg")
                    env["LOCALAPPDATA"] = str(tdp / "cfg")
                    env["KICAD_CONFIG_HOME"] = str(tdp / "cfg")
                    subprocess.run([kicad_cli, "pcb", "drc", "--format", "json", "-o", str(out_j), str(p)], capture_output=True, text=True, env=env, timeout=60)
                    data = json.loads(out_j.read_text(encoding="utf-8"))
                    hole_viols = [v for v in data.get("violations", []) if v.get("type") == "hole_clearance"]
                    self.assertEqual(hole_viols, [])

    def test_usbc_block_stm32h5_block_and_mcu_extractor(self) -> None:
        blocks = REPO_ROOT / "resources" / "blocks"
        usbc = json.loads((blocks / "usb_c_power_esd.json").read_text(encoding="utf-8"))
        j = next(c for c in usbc["components"] if c["ref"] == "J_USBC")
        u = next(c for c in usbc["components"] if c["ref"] == "U_ESD")
        self.assertEqual(j["nc"], ["A8", "B8"])
        self.assertIn("A1", j["pins"])
        self.assertIn("SH", j["pins"])
        self.assertNotIn("A1B12", j["pins"])
        self.assertEqual(u["pins"]["1"], "USB_D_N")
        self.assertEqual(u["pins"]["6"], "USB_D_N")
        self.assertEqual(u["pins"]["3"], "USB_D_P")
        self.assertEqual(u["pins"]["4"], "USB_D_P")

        # Alias mapping backwards-compatibility for KiCad 8/9 merged pin symbols
        old_sym = {"pins": [{"number": "A1B12", "name": "GND"}, {"number": "B1A12", "name": "GND"}, {"number": "S1", "name": "SHIELD"}]}
        mapped, _, unknown = resolve_component_pins_with_symbol({"A1": "GND", "B12": "GND", "SH": "GND"}, [], old_sym)
        self.assertEqual(unknown, [])
        self.assertIn("A1B12", mapped)
        self.assertIn("B1A12", mapped)
        self.assertIn("S1", mapped)

        # STM32H5 min-sys block parses cleanly
        c = validate_and_normalize_contract({
            "schema_version": 2,
            "project": "h5_smoke",
            "source_of_truth": "contract",
            "board": {"width_mm": 80.0, "height_mm": 60.0, "origin_mm": [0.0, 0.0], "thickness_mm": 1.6, "layers": 6, "outline": "rect"},
            "fab": {"mode": "jlcpcb-6l-highspeed"},
            "blocks": ["stm32h5_lqfp144_min_sys"],
            "components": [],
            "netclasses": {"POWER": ["GND"]},
        }, base_dir=REPO_ROOT)
        deep = run_deep_validation(c, no_kicad_lib=True)
        self.assertEqual(deep["errors"], [])

        if find_kicad_cli():
            stub = extract_mcu_symbol_contract_stub("MCU_ST_STM32H5:STM32H563ZITx", ref="U1")
            self.assertEqual(stub["pin_count"], 144)
            self.assertEqual(stub["vcap_nets"], ["VCAP1", "VCAP2"])
            self.assertEqual(stub["components"][0]["pins"]["105"], "SWDIO")
            self.assertEqual(stub["components"][0]["pins"]["109"], "SWCLK")

    def test_hs_adj_power_fanout_skips_bga_and_enforces_min_width_and_nudge_first_round(self) -> None:
        big_pads = "\n".join(
            f'    (pad "{i}" smd circle (at {(i % 5) * 0.8:.2f} {(i // 5) * 0.8:.2f}) (size 0.35 0.35) (layers "F.Cu") (net {1 if i % 2 == 0 else 2} "{"+1V35" if i % 2 == 0 else "USB_D_P"}"))'
            for i in range(1, 21)
        )
        small_fp = (
            '  (footprint "Package_TO_SOT_SMD:SOT-23-6" (layer "F.Cu") (at 25 15 0)\n'
            '    (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at -1.0 -0.95) (size 0.6 0.4) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "2" smd rect (at -1.0 0.0) (size 0.6 0.4) (layers "F.Cu") (net 3 "GND"))\n'
            '    (pad "5" smd rect (at 1.0 0.0) (size 0.6 0.4) (layers "F.Cu") (net 1 "+1V35"))\n'
            '    (pad "6" smd rect (at 1.0 -0.95) (size 0.6 0.4) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '  )\n'
        )
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "+1V35") (net 2 "USB_D_P") (net 3 "GND")\n'
            '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
            f'  (footprint "U:BGA20" (layer "F.Cu") (at 6 10 0)\n    (property "Reference" "U1")\n{big_pads}\n  )\n'
            f'{small_fp}'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            p = tdp / "t.kicad_pcb"
            pro = tdp / "t.kicad_pro"
            dru = tdp / "t.kicad_dru"
            p.write_text(pcb_text, encoding="utf-8")
            pro.write_text(json.dumps({
                "net_settings": {
                    "classes": [
                        {"name": "Default", "track_width": 0.2, "clearance": 0.15},
                        {"name": "POWER", "track_width": 0.5, "clearance": 0.2},
                        {"name": "USB_DIFF", "track_width": 0.2, "clearance": 0.15},
                    ],
                    "netclass_assignments": {"+1V35": ["POWER"], "GND": ["POWER"], "USB_D_P": ["USB_DIFF"]},
                }
            }), encoding="utf-8")
            dru.write_text(
                '(version 1)\n'
                '(rule "Fine-Pitch Power Pad Neckdown"\n'
                '  (condition "A.NetClass == \'POWER\'")\n'
                '  (constraint track_width (min 0.2mm))\n)\n',
                encoding="utf-8",
            )
            root = parse_sexp(pcb_text)
            contract = {"netclasses": {"POWER": ["+1V35", "GND"], "USB_DIFF": ["USB_D_P"]}}
            rules = RoutingRules.from_sources(p, dru_path=dru, pro_path=pro, contract=contract)
            router = BoardRouter(root, rules, contract=contract)
            placed = router.fanout_hs_adjacent_power_pads()
            self.assertGreaterEqual(placed, 1)
            # Only small U2 pad is escaped; 20-pad U1 is untouched and power stub width >= 0.20 mm
            for seg in router.new_segments:
                if seg.get("net") == "+1V35":
                    self.assertGreaterEqual(float(seg["width_mm"]), 0.20)
                    self.assertGreater(float(seg["start"][0]), 20.0)

        # Verify run_targeted_repair_pass accepts nudge_first_round=True and emits elapsed_sec
        pcb_rep = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "N1") (net 2 "BLK")\n'
            '  (gr_rect (start 0 0) (end 30 20) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 5 10 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "N1")))\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 15 10 0) (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "N1")))\n'
            '  (footprint "R:R_0402" (layer "F.Cu") (at 7 8 0) (property "Reference" "R3")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "BLK"))\n'
            '    (pad "2" smd rect (at 0 4) (size 0.5 0.5) (layers "F.Cu") (net 2 "BLK")))\n'
            '  (segment (start 7 8) (end 7 12) (width 0.2) (layer "F.Cu") (net 2) (uuid "blk-1"))\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            pcb_p = tdp / "r.kicad_pcb"
            pro_p = tdp / "r.kicad_pro"
            dru_p = tdp / "r.kicad_dru"
            pcb_p.write_text(pcb_rep, encoding="utf-8")
            pro_p.write_text("{}", encoding="utf-8")
            dru_p.write_text("(version 1)\n", encoding="utf-8")
            res = run_targeted_repair_pass(
                pcb_p, pro_p, dru_p, {"project": "r", "board": {"width_mm": 30, "height_mm": 20, "origin_mm": [0, 0]}},
                skip_kicad_cli=True, max_rounds=2, nudge_first_round=True, reports_dir=tdp / "rep",
            )
            self.assertIn("elapsed_sec", res)
            self.assertGreaterEqual(res["rounds_run"], 1)
            self.assertIn("BLK", res["rounds"][0]["target_nets"])
            self.assertIn("N1", res["rounds"][0]["target_nets"])


if __name__ == "__main__":
    unittest.main()
