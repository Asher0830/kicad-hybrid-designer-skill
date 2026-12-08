#!/usr/bin/env python3
"""Phase 2 (v0.3.0-alpha) unit, integration, and live-KiCad tests for the generic 3-tuple A* router."""

from __future__ import annotations

import ast
import json
import math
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
    _routing,
    _sexp,
    audit_si_emc,
    kicad_gate,
    route_freerouting,
    run_pipeline,
)
from scripts._pipeline import check_pcb_connectivity  # noqa: E402
from scripts._routing.astar import (  # noqa: E402
    BoardRouter,
    deduplicate_close_pads,
    detect_exposed_pad,
    route_pcb_astar,
)
from scripts._routing.common import (  # noqa: E402
    RoutingRules,
    extract_routing_context,
    segment_hits_foreign_pad,
)
from scripts._routing.specctra import export_pcb_to_dsn  # noqa: E402
from scripts._scaffold.contract import validate_and_normalize_contract  # noqa: E402


def _make_qfn16_ep_pcb(*, include_ep: bool = True, include_distant_targets: bool = True) -> str:
    """Build a 4-layer PCB with a 0.5mm-pitch QFN-16 (with or without central EP)."""
    cx, cy = 30.0, 25.0
    lines = [
        '(kicad_pcb (version 20240108) (generator "qfn_ep_test")',
        '  (general (thickness 1.6))',
        '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))',
        '  (net 0 "") (net 1 "GND") (net 2 "+3V3")',
    ]
    net_id = 3
    pin_nets = {}
    for i in range(1, 17):
        nname = f"SIG_{i}"
        lines.append(f'  (net {net_id} "{nname}")')
        pin_nets[i] = (net_id, nname)
        net_id += 1

    lines.append('  (gr_rect (start 0 0) (end 60 50) (stroke (width 0.1)) (layer "Edge.Cuts"))')
    lines.append(f'  (footprint "Package_DFN_QFN:QFN-16-1EP_4x4mm_P0.5mm" (layer "F.Cu") (at {cx} {cy} 0)')
    lines.append('    (property "Reference" "U1")')
    # 4 pads per side at 0.5 mm pitch: offsets -0.75, -0.25, +0.25, +0.75
    offsets = (-0.75, -0.25, 0.25, 0.75)
    pidx = 1
    for off in offsets:  # Left
        nid, nn = pin_nets[pidx]
        lines.append(f'    (pad "{pidx}" smd rect (at -1.95 {off}) (size 0.80 0.28) (layers "F.Cu") (net {nid} "{nn}"))')
        pidx += 1
    for off in offsets:  # Bottom
        nid, nn = pin_nets[pidx]
        lines.append(f'    (pad "{pidx}" smd rect (at {off} 1.95) (size 0.28 0.80) (layers "F.Cu") (net {nid} "{nn}"))')
        pidx += 1
    for off in reversed(offsets):  # Right
        nid, nn = pin_nets[pidx]
        lines.append(f'    (pad "{pidx}" smd rect (at 1.95 {off}) (size 0.80 0.28) (layers "F.Cu") (net {nid} "{nn}"))')
        pidx += 1
    for off in reversed(offsets):  # Top
        nid, nn = pin_nets[pidx]
        lines.append(f'    (pad "{pidx}" smd rect (at {off} -1.95) (size 0.28 0.80) (layers "F.Cu") (net {nid} "{nn}"))')
        pidx += 1
    if include_ep:
        lines.append('    (pad "17" smd rect (at 0 0) (size 2.2 2.2) (layers "F.Cu") (net 1 "GND"))')
    lines.append('  )')

    if include_distant_targets:
        targets = [
            ("R1", 10.0, 25.0, 1),
            ("R2", 30.0, 42.0, 5),
            ("R3", 50.0, 25.0, 9),
            ("R4", 30.0, 8.0, 13),
        ]
        for ref, rx, ry, pnum in targets:
            nid, nn = pin_nets[pnum]
            lines.append(
                f'  (footprint "R:R0603" (layer "F.Cu") (at {rx} {ry} 0) (property "Reference" "{ref}") '
                f'(pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net {nid} "{nn}")) '
                f'(pad "2" smd rect (at 1.6 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND")))'
            )
    lines.append(')')
    return "\n".join(lines) + "\n"


class TestAstarCoreAndSafety(unittest.TestCase):
    def test_qfn_exposed_pad_forces_outward_only_fanout(self) -> None:
        pcb_ep = _sexp.parse_sexp(_make_qfn16_ep_pcb(include_ep=True))
        ctx_ep = extract_routing_context(pcb_ep)
        u1_ep = next(fp for fp in ctx_ep["footprints"] if fp["ref"] == "U1")
        ep_info = detect_exposed_pad(u1_ep)
        self.assertTrue(ep_info["has_ep"])
        self.assertAlmostEqual(ep_info["min_pitch_mm"], 0.5, places=2)
        ib = ep_info["interior_bbox"]
        self.assertIsNotNone(ib)

        # Contrast with no-EP LQFP
        pcb_no_ep = _sexp.parse_sexp(_make_qfn16_ep_pcb(include_ep=False))
        ctx_no_ep = extract_routing_context(pcb_no_ep)
        u1_no_ep = next(fp for fp in ctx_no_ep["footprints"] if fp["ref"] == "U1")
        self.assertFalse(detect_exposed_pad(u1_no_ep)["has_ep"])

        rules = RoutingRules(dru_data=_routing.parse_dru_rules(RESOURCES_DIR / "high_speed_4layer.kicad_dru"))
        rep = route_pcb_astar(pcb_ep, rules, lock_mode="critical")
        self.assertEqual(rep["ep_packages"], ["U1"])
        self.assertEqual(rep["failed_connections"], [])

        # Every non-GND via and every signal segment must stay strictly outside EP interior
        post_ctx = extract_routing_context(pcb_ep)
        ix0, iy0, ix1, iy1 = ib
        for v in post_ctx["vias"]:
            if v["net"] == "GND":
                continue
            vx, vy = v["at"]
            inside = (ix0 - 0.15) <= vx <= (ix1 + 0.15) and (iy0 - 0.15) <= vy <= (iy1 + 0.15)
            self.assertFalse(inside, msg=f"Signal via {v['net']} intruded EP interior at ({vx}, {vy})")

        for s in post_ctx["segments"]:
            if s["net"] == "GND":
                continue
            for pt in (s["start"], s["end"]):
                inside = (ix0 + 0.05) <= pt[0] <= (ix1 - 0.05) and (iy0 + 0.05) <= pt[1] <= (iy1 - 0.05)
                self.assertFalse(inside, msg=f"Signal segment {s['net']} crossed EP interior at {pt}")

        conn = check_pcb_connectivity(pcb_ep)
        self.assertTrue(conn["all_connected"], msg=conn["incomplete_nets"])
        self.assertEqual(conn["same_layer_shorts"], [])

    def test_close_same_net_pads_deduplicated_without_acute_v_fork(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "close_pads_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "VBUS") (net 2 "GND")\n'
            '  (gr_rect (start 0 0) (end 50 40) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "Conn:USBC" (layer "F.Cu") (at 10 20 0)\n'
            '    (property "Reference" "J_USBC")\n'
            '    (pad "A4" smd rect (at 0 -1.0) (size 0.6 0.5) (layers "F.Cu") (net 1 "VBUS"))\n'
            '    (pad "B9" smd rect (at 0 -0.4) (size 0.6 0.5) (layers "F.Cu") (net 1 "VBUS"))\n'
            '    (pad "EP1" smd rect (at 1.5 0.0) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '    (pad "EP2" smd rect (at 2.1 0.0) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '    (pad "EP3" smd rect (at 1.5 0.6) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '    (pad "EP4" smd rect (at 2.1 0.6) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "C:C0603" (layer "F.Cu") (at 30 20 0)\n'
            '    (property "Reference" "C1")\n'
            '    (pad "1" smd rect (at 0 -0.8) (size 0.8 0.8) (layers "F.Cu") (net 1 "VBUS"))\n'
            '    (pad "2" smd rect (at 0 0.8) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        ctx = extract_routing_context(pcb_root)
        primary, clusters = deduplicate_close_pads(ctx["pads"], threshold_mm=0.15)
        self.assertEqual(len(clusters), 2)
        self.assertEqual(sum(1 for p in primary if p["net"] == "VBUS"), 2)

        rep = route_pcb_astar(pcb_root, RoutingRules())
        self.assertEqual(rep["close_pad_clusters_merged"], 2)
        self.assertEqual(rep["failed_connections"], [])

        conn = check_pcb_connectivity(pcb_root)
        self.assertTrue(conn["all_connected"], msg=conn["incomplete_nets"])

        bdata = audit_si_emc.extract_board_data(pcb_root)
        bends = audit_si_emc.check_acute_bends(bdata["segments"], bdata["arcs"])
        self.assertEqual(bends, [], msg=f"Unexpected acute/90deg bends: {bends}")

    def test_merged_wide_trace_checks_true_half_width_zero_clearance_violation(self) -> None:
        # Place a 0.50mm-wide PWR trace starting at a 0.25mm-wide pad (stub_w=0.25 -> stub_hw=0.125),
        # with a foreign pad positioned at edge clearance 0.28 mm from the straight path:
        #   - If stub_hw=0.125 were wrongly merged into width=0.50 (hw=0.25), 0.125+0.20=0.325 or 0.25+0.20=0.45!
        #   - Put foreign pad at y=10.65 (pad hh=0.20 -> pad edge y=10.45 -> distance to y=10.0 is 0.45 mm).
        #   - With required clearance 0.25 mm, hw=0.25 + 0.25 = 0.50 > 0.45 (VIOLATION for trunk width 0.50),
        #     whereas narrow stub_hw=0.12 + 0.25 = 0.37 <= 0.45 (passes only at narrow stub width!).
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "true_hw_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "PWR_WIDE") (net 2 "OBS")\n'
            '  (gr_rect (start 0 0) (end 40 20) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "U:FINE" (layer "F.Cu") (at 10 10 0)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.24 0.24) (layers "F.Cu") (net 1 "PWR_WIDE"))\n'
            '    (pad "2" smd rect (at 1.2 0.65) (size 0.40 0.40) (layers "F.Cu") (net 2 "OBS"))\n'
            '  )\n'
            '  (footprint "R:R0805" (layer "F.Cu") (at 25 10 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.80 0.80) (layers "F.Cu") (net 1 "PWR_WIDE"))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        contract = {"netclasses": {"POWER": ["PWR_WIDE"]}}
        pro_data = {
            "classes": {
                "Default": {"track_width": 0.20, "clearance": 0.20},
                "POWER": {"track_width": 0.50, "clearance": 0.25},
            },
            "netclass_assignments": {"PWR_WIDE": ["POWER"]},
            "netclass_patterns": [],
        }
        rules = RoutingRules(pro_data=pro_data, contract=contract)
        router = BoardRouter(pcb_root, rules, contract=contract, allow_vias=False)
        ok = router.astar_route(
            "PWR_WIDE",
            (10.0, 10.0),
            (25.0, 10.0),
            0.50,
            ["F.Cu"],
            allow_vias=False,
            start_pad_dim=0.24,
            goal_pad_dim=0.80,
        )
        self.assertTrue(ok)
        router.emit_to_pcb_ast()

        post_ctx = extract_routing_context(pcb_root)
        for seg in post_ctx["segments"]:
            hit = segment_hits_foreign_pad(
                seg["start"],
                seg["end"],
                seg["width_mm"],
                seg["layer"],
                seg["net"],
                post_ctx["pads"],
                0.25,
            )
            self.assertIsNone(
                hit,
                msg=f"Merged/stub segment violated true clearance to {hit}: seg={seg}",
            )

    def test_specctra_hyphen_export_and_zero_imported_nets_error(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "USB_DP")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Conn:USBC" (layer "F.Cu") (at 10 15 0)\n'
            '    (property "Reference" "J_USBC")\n'
            '    (pad "A4" smd rect (at 0 0) (size 0.5 1.0) (layers "F.Cu") (net 1 "USB_DP"))\n'
            '  )\n'
            '  (footprint "R:R0603" (layer "F.Cu") (at 25 15 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "USB_DP"))\n'
            '  )\n'
            ')\n'
        )
        dsn_text, meta = export_pcb_to_dsn(_sexp.parse_sexp(pcb_text))
        self.assertEqual(meta["nets_exported"], 1)
        self.assertIn("(pins J_USBC-A4 R1-1)", dsn_text)
        self.assertNotIn('"J_USBC-A4"', dsn_text)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "b.kicad_pcb"
            pcb_path.write_text(pcb_text, encoding="utf-8")
            ses_path = tdir / "b.ses"
            out_json = tdir / "fr.json"
            fake_env = {
                "ready": True, "java_path": "java", "java_major": 25,
                "java_version_raw": 'openjdk version "25.0.0"',
                "freerouting_jar": "freerouting-2.6.0.jar",
                "detected_jar_version": "2.6.0", "recommended_version": "1.9.0",
                "min_java_major": 25, "releases_url": route_freerouting.UPSTREAM_RELEASES_URL,
                "missing_reasons": [],
            }

            def fake_cli(*args, **kwargs):
                ses_path.write_text('(session "b.ses" (routes (resolution um 10) (network_out)))', encoding="utf-8")
                return {"ok": True, "returncode": 0, "timed_out": False, "cmd": [], "error": None}

            with mock.patch.object(route_freerouting, "check_freerouting_env", return_value=fake_env), \
                 mock.patch.object(route_freerouting, "run_freerouting_cli", side_effect=fake_cli):
                rc = route_freerouting.main(["--pcb", str(pcb_path), "--ses", str(ses_path), "--out-json", str(out_json), "--no-backup"])
            self.assertEqual(rc, 1)
            self.assertEqual(json.loads(out_json.read_text(encoding="utf-8"))["status"], "failed")

    def test_nonzero_origin_poly_outline_and_keepout_avoidance(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "poly_ko_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "SIG_KO")\n'
            '  (gr_poly (pts (xy 15 20) (xy 53 20) (xy 55 22) (xy 55 48) (xy 53 50) (xy 15 50)) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (zone (net 0) (net_name "") (name "RF_ANT_KO") (layers "F.Cu" "B.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 30 28) (xy 40 28) (xy 40 42) (xy 30 42)))\n'
            '  )\n'
            '  (footprint "R:R0805" (layer "F.Cu") (at 22 35 0)\n'
            '    (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG_KO"))\n'
            '  )\n'
            '  (footprint "R:R0805" (layer "F.Cu") (at 48 35 0)\n'
            '    (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 1 "SIG_KO"))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        rep = route_pcb_astar(pcb_root, RoutingRules())
        self.assertEqual(rep["failed_connections"], [])
        bdata = audit_si_emc.extract_board_data(pcb_root)
        ko = audit_si_emc.check_keepout(
            bdata["segments"], bdata["arcs"], bdata["keepout_zones"], vias=bdata["vias"], footprints=bdata["footprints"]
        )
        self.assertEqual(ko, [], msg=f"Keepout intrusion detected: {ko}")
        self.assertTrue(check_pcb_connectivity(pcb_root)["all_connected"])

    def test_si003_stitch_before_low_speed_and_pth_gnd_reuse(self) -> None:
        # Case A: HS net forces via transition -> stitch via placed and connected to GND
        pcb_a = _sexp.parse_sexp(
            '(kicad_pcb (version 20240108) (generator "si003_a")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SPI_SCK")\n'
            '  (gr_rect (start 0 0) (end 50 40) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "U:A" (layer "F.Cu") (at 10 20 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "SPI_SCK"))\n'
            '    (pad "2" smd rect (at 0 4) (size 0.6 0.6) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "U:B" (layer "B.Cu") (at 38 20 0) (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu") (net 2 "SPI_SCK"))\n'
            '    (pad "2" smd rect (at 0 4) (size 0.6 0.6) (layers "B.Cu") (net 1 "GND"))\n'
            '  )\n'
            ')\n'
        )
        contract_a = {"netclasses": {"SPI": ["SPI_SCK"], "POWER": ["GND"]}}
        rep_a = route_pcb_astar(pcb_a, RoutingRules(contract=contract_a), contract=contract_a)
        self.assertEqual(rep_a["failed_connections"], [])
        self.assertGreaterEqual(rep_a["gnd_stitch_vias_placed"], 1)
        bdata_a = audit_si_emc.extract_board_data(pcb_a)
        ret_a = audit_si_emc.check_return_vias(
            bdata_a["vias"], 2.0, footprints=bdata_a["footprints"],
            pro_netclasses={"SPI_SCK": {"SPI"}, "GND": {"POWER"}},
        )
        self.assertEqual(ret_a, [], msg=f"Missing return via: {ret_a}")

        # Case B: Existing thru_hole GND pad within 1.5 mm -> reused, 0 redundant stitch vias
        pcb_b = _sexp.parse_sexp(
            '(kicad_pcb (version 20240108) (generator "si003_b")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SPI_SCK")\n'
            '  (gr_rect (start 0 0) (end 50 40) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "U:A" (layer "F.Cu") (at 10 20 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "SPI_SCK"))\n'
            '  )\n'
            '  (footprint "J:GND" (layer "F.Cu") (at 24 21.0 0) (property "Reference" "J1")\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.9) (layers "*.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "U:B" (layer "B.Cu") (at 38 20 0) (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "B.Cu") (net 2 "SPI_SCK"))\n'
            '  )\n'
            ')\n'
        )
        router_b = BoardRouter(pcb_b, RoutingRules(contract=contract_a), contract=contract_a)
        self.assertIsNone(router_b.place_gnd_stitch_near(24.0, 20.0))
        self.assertEqual(len(router_b.stitch_vias), 0)

    def test_si002_diff_pair_meander_before_low_speed_and_lock_mode(self) -> None:
        # Build asymmetric diff pair where USB_D_P is much shorter than USB_D_N (> 3 mm skew)
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "meander_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "USB_D_P") (net 2 "USB_D_N") (net 3 "LOW_SIG")\n'
            '  (gr_rect (start 0 0) (end 60 50) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "J:USB" (layer "F.Cu") (at 10 25 0) (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -1.0) (size 0.6 0.6) (layers "F.Cu") (net 1 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 4.0) (size 0.6 0.6) (layers "F.Cu") (net 2 "USB_D_N"))\n'
            '  )\n'
            '  (footprint "U:MCU" (layer "F.Cu") (at 34 25 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -1.0) (size 0.6 0.6) (layers "F.Cu") (net 1 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 11.0) (size 0.6 0.6) (layers "F.Cu") (net 2 "USB_D_N"))\n'
            '  )\n'
            '  (footprint "R:R1" (layer "F.Cu") (at 16 14 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 3 "LOW_SIG"))\n'
            '  )\n'
            '  (footprint "R:R2" (layer "F.Cu") (at 28 32 0) (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.6 0.6) (layers "F.Cu") (net 3 "LOW_SIG"))\n'
            '  )\n'
            ')\n'
        )
        pcb_root = _sexp.parse_sexp(pcb_text)
        contract = {"netclasses": {"USB_DIFF": ["USB_D_P", "USB_D_N"], "LOGIC": ["LOW_SIG"]}}
        rep = route_pcb_astar(pcb_root, RoutingRules(contract=contract), contract=contract, lock_mode="critical")
        self.assertEqual(rep["failed_connections"], [])
        self.assertEqual(len(rep["diff_pairs"]), 1)
        self.assertLessEqual(rep["diff_pairs"][0]["skew_mm"], 1.0)

        # Verify critical lock_mode locked USB_DIFF segments and left LOW_SIG unlocked
        ctx = extract_routing_context(pcb_root)
        usb_segs = [s for s in ctx["segments"] if s["net"] in ("USB_D_P", "USB_D_N")]
        low_segs = [s for s in ctx["segments"] if s["net"] == "LOW_SIG"]
        self.assertTrue(usb_segs and all(s["locked"] for s in usb_segs))
        self.assertTrue(low_segs and all(not s["locked"] for s in low_segs))

        bdata = audit_si_emc.extract_board_data(pcb_root)
        pro_nc = {"USB_D_P": {"USB_DIFF"}, "USB_D_N": {"USB_DIFF"}, "LOW_SIG": {"LOGIC"}}
        skew_w = audit_si_emc.check_diff_skew(
            bdata["segments"], arcs=bdata["arcs"], vias=bdata["vias"],
            pro_netclasses=pro_nc, footprints=bdata["footprints"],
        )
        self.assertEqual(skew_w, [], msg=f"Diff pair skew warning after meander: {skew_w}")
        bends = audit_si_emc.check_acute_bends(bdata["segments"], bdata["arcs"], pro_netclasses=pro_nc)
        self.assertEqual([b for b in bends if b["severity"] == "error"], [])

    def test_diy_water_wash_auto_forces_bcu_and_no_vias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "diy_auto.json"
            spec = {
                "project": "diy_auto_test",
                "board": {"width_mm": 60.0, "height_mm": 45.0, "layers": 1},
                "fab": {"mode": "diy-water-wash"},
                "netclasses": {"POWER": ["+5V", "GND"], "LOGIC": ["SIG1"]},
                "routing": {"strategy": "auto"},
                "components": [
                    {
                        "ref": "J1", "value": "HDR",
                        "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x03_P2.54mm_Vertical",
                        "x_mm": 12.0, "y_mm": 22.0, "locked": True,
                        "pins": {"1": "+5V", "2": "SIG1", "3": "GND"},
                    },
                    {
                        "ref": "J2", "value": "HDR",
                        "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x03_P2.54mm_Vertical",
                        "x_mm": 44.0, "y_mm": 22.0, "locked": True,
                        "pins": {"1": "+5V", "2": "SIG1", "3": "GND"},
                    },
                ],
            }
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            rc, rep = run_pipeline.run_pipeline(
                spec_path, tdir / "build", skip_kicad_cli=True, no_kicad_lib=True,
            )
            self.assertEqual(rc, 0, msg=json.dumps(rep, indent=2))
            astar_meta = rep["stages"]["routing"]["astar"]
            self.assertEqual(astar_meta["layers_used"], ["B.Cu"])
            self.assertFalse(astar_meta["allow_vias"])
            self.assertEqual(astar_meta["vias_added"], 0)
            pcb_ctx = extract_routing_context(_sexp.parse_sexp(Path(rep["files"]["pcb"]).read_text(encoding="utf-8")))
            self.assertTrue(all(s["layer"] == "B.Cu" for s in pcb_ctx["segments"]))
            self.assertEqual(pcb_ctx["vias"], [])

    def test_post_refill_plane_island_recovery_bridges_split_pour(self) -> None:
        # Simulate a 4-layer PCB where GND uses a split In1.Cu pour (two separate filled polygons)
        # so skip_plane_trunks=True initially leaves 2 GND islands; _stage_refill_and_recover must bridge them!
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "split_pour_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "SIG")\n'
            '  (gr_rect (start 0 0) (end 60 40) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "R:R0805" (layer "F.Cu") (at 12 20 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 0 4) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG"))\n'
            '  )\n'
            '  (footprint "R:R0805" (layer "F.Cu") (at 48 20 0) (property "Reference" "R2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 0 4) (size 0.8 0.8) (layers "F.Cu") (net 2 "SIG"))\n'
            '  )\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 2 2) (xy 58 2) (xy 58 38) (xy 2 38)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 2 2) (xy 24 2) (xy 24 38) (xy 2 38)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 36 2) (xy 58 2) (xy 58 38) (xy 36 38)))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "split.kicad_pcb"
            pro_path = tdir / "split.kicad_pro"
            dru_path = tdir / "split.kicad_dru"
            pro_path.write_text("{}", encoding="utf-8")
            dru_path.write_text("(version 1)\n", encoding="utf-8")

            pcb_root = _sexp.parse_sexp(pcb_text)
            rules = RoutingRules(contract={"netclasses": {"POWER": ["GND"]}})
            astar_rep = route_pcb_astar(pcb_root, rules, contract={"netclasses": {"POWER": ["GND"]}}, skip_plane_trunks=True)
            self.assertIn("GND", astar_rep["plane_nets_via_only"])
            pcb_path.write_text(_sexp.dump_sexp(pcb_root) + "\n", encoding="utf-8")

            # Before recovery: GND is disconnected across the two split filled polygons
            self.assertFalse(check_pcb_connectivity(_sexp.parse_sexp(pcb_path.read_text(encoding="utf-8")))["all_connected"])

            routing_stage = {"strategy": "auto", "astar": astar_rep}
            fake_refill = {"status": "refilled_pcbnew", "unfilled_before": 1, "unfilled_after": 0, "ast_unfilled_zones_skipped": False}
            with mock.patch.object(run_pipeline, "_stage_refill_zones", return_value=fake_refill):
                run_pipeline._stage_refill_and_recover(
                    pcb_path=pcb_path,
                    pro_path=pro_path,
                    dru_path=dru_path,
                    eff_contract={"netclasses": {"POWER": ["GND"]}},
                    fab_mode="jlcpcb-4l-highspeed",
                    routing_stage=routing_stage,
                    kicad_cli=None,
                    skip_kicad_cli=False,
                    forbid_diff_vias=False,
                )

            self.assertIn("plane_island_recovery", routing_stage)
            self.assertEqual(routing_stage["plane_island_recovery"]["recovered_nets"], ["GND"])
            self.assertTrue(check_pcb_connectivity(_sexp.parse_sexp(pcb_path.read_text(encoding="utf-8")))["all_connected"])

    def test_no_ep_lqfp_belly_inward_vias_and_adjacent_same_net_shared_via(self) -> None:
        # 4-layer no-EP 0.5mm LQFP-16 with empty belly room, 3 consecutive +3V3 pins (<=1.2*pitch), and non-plane AVDD_3V3
        offs = (-0.75, -0.25, 0.25, 0.75)
        u1_pads = []
        # Left side (pins 1..4): 1=SIG_A, 2=GND, 3=AVDD_3V3, 4=SIG_B
        left_nets = [(1, "SIG_A"), (2, "GND"), (3, "AVDD_3V3"), (2, "GND")]
        for i, (o, (nid, nm)) in enumerate(zip(offs, left_nets), start=1):
            u1_pads.append(f'    (pad "{i}" smd rect (at -4.0 {o}) (size 1.45 0.28) (layers "F.Cu") (net {nid} "{nm}"))')
        # Bottom side (pins 5..8): 5=AVDD_3V3, 6=SIG_B, 7=AVDD_3V3, 8=SIG_A
        bot_nets = [(3, "AVDD_3V3"), (5, "SIG_B"), (3, "AVDD_3V3"), (1, "SIG_A")]
        for i, (o, (nid, nm)) in enumerate(zip(offs, bot_nets), start=5):
            u1_pads.append(f'    (pad "{i}" smd rect (at {o} 4.0) (size 0.28 1.45) (layers "F.Cu") (net {nid} "{nm}"))')
        # Right side (pins 9..12): 9=SIG_B, 10=+3V3, 11=+3V3, 12=+3V3 (3 consecutive <= 1.2*pitch!)
        right_nets = [(5, "SIG_B"), (4, "+3V3"), (4, "+3V3"), (4, "+3V3")]
        for i, (o, (nid, nm)) in enumerate(zip(reversed(offs), right_nets), start=9):
            u1_pads.append(f'    (pad "{i}" smd rect (at 4.0 {o}) (size 1.45 0.28) (layers "F.Cu") (net {nid} "{nm}"))')
        # Top side (pins 13..16): 13=GND, 14=AVDD_3V3, 15=GND, 16=+3V3
        top_nets = [(2, "GND"), (3, "AVDD_3V3"), (2, "GND"), (4, "+3V3")]
        for i, (o, (nid, nm)) in enumerate(zip(reversed(offs), top_nets), start=13):
            u1_pads.append(f'    (pad "{i}" smd rect (at {o} -4.0) (size 0.28 1.45) (layers "F.Cu") (net {nid} "{nm}"))')

        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "SIG_A") (net 2 "GND") (net 3 "AVDD_3V3") (net 4 "+3V3") (net 5 "SIG_B")\n'
            '  (gr_rect (start 0 0) (end 60 50) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "QFP:LQFP16_NO_EP" (layer "F.Cu") (at 28 25 0) (property "Reference" "U1")\n'
            + "\n".join(u1_pads) + "\n"
            '  )\n'
            '  (footprint "C:C0603" (layer "F.Cu") (at 46 25 0) (property "Reference" "C1")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 3 "AVDD_3V3"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (footprint "R:R0603" (layer "F.Cu") (at 46 33 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 4 "+3V3"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "GND"))\n'
            '  )\n'
            '  (zone (net 2) (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 49) (xy 1 49)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 59 1) (xy 59 49) (xy 1 49)))\n'
            '  )\n'
            '  (zone (net 4) (net_name "+3V3") (layer "In2.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 49) (xy 1 49)))\n'
            '    (filled_polygon (layer "In2.Cu") (pts (xy 1 1) (xy 59 1) (xy 59 49) (xy 1 49)))\n'
            '  )\n'
            ')\n'
        )
        dru_text = (
            '(version 1)\n'
            '(rule "Std" (constraint clearance (min 0.15mm)))\n'
            '(rule "Power 2A" (condition "A.NetClass == \'POWER\'") (constraint track_width (min 0.513mm)))\n'
            '(rule "Fine-Pitch Pad Fanout Clearance" (condition "A.Type == \'Pad\' || B.Type == \'Pad\'") (constraint clearance (min 0.15mm)))\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_p = tdir / "belly.kicad_pcb"
            dru_p = tdir / "belly.kicad_dru"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            dru_p.write_text(dru_text, encoding="utf-8")

            contract = {"netclasses": {"POWER": ["GND", "+3V3", "AVDD_3V3"], "LOGIC": ["SIG_A", "SIG_B"]}}
            pcb_root = _sexp.parse_sexp(pcb_text)
            rules = RoutingRules.from_sources(pcb_p, dru_path=dru_p, contract=contract)
            rep = route_pcb_astar(pcb_root, rules, contract=contract)
            self.assertEqual(rep["failed_connections"], [], msg=rep)
            self.assertEqual(rep["ep_packages"], [])
            self.assertGreaterEqual(rep["adjacent_shared_bridges"], 1)
            self.assertGreaterEqual(rep["belly_vias_placed"], 3)

            ctx = extract_routing_context(pcb_root)
            u1_fp = next(fp for fp in ctx["footprints"] if fp["ref"] == "U1")
            ep_res = detect_exposed_pad({**u1_fp, "pads": [p for p in ctx["pads"] if p["ref"] == "U1"]})
            self.assertFalse(ep_res["has_ep"])
            self.assertTrue(ep_res["has_belly_room"])
            bx0, by0, bx1, by1 = ep_res["belly_bbox"]

            # Right-side consecutive +3V3 pins (10,11,12) should share ONE +3V3 via inside belly_bbox
            v3v3_under_u1 = [
                v for v in ctx["vias"]
                if v["net"] == "+3V3" and bx0 <= v["at"][0] <= bx1 and by0 <= v["at"][1] <= by1
            ]
            self.assertGreaterEqual(len(v3v3_under_u1), 1)
            self.assertLessEqual(len(v3v3_under_u1), 2)

            conn = check_pcb_connectivity(pcb_root)
            self.assertTrue(conn["all_connected"], msg=conn["incomplete_nets"])
            self.assertEqual(conn["same_layer_shorts"], [])

    def test_intra_component_preclustering_and_si001_si003_tight_fix(self) -> None:
        # Interleaved symmetric connector pins (<= 1.0mm) + post-A* HS 90-deg junction chamfer + tight 0.85..1.95mm stitch
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "USB_D_P") (net 3 "USB_D_N") (net 4 "CLK_X")\n'
            '  (gr_rect (start 0 0) (end 60 45) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "Conn:USBC_SYM" (layer "F.Cu") (at 10 22 0) (property "Reference" "J1")\n'
            '    (pad "B7" smd rect (at 0 -0.75) (size 1.4 0.28) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '    (pad "A6" smd rect (at 0 -0.25) (size 1.4 0.28) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "A7" smd rect (at 0 0.25) (size 1.4 0.28) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '    (pad "B6" smd rect (at 0 0.75) (size 1.4 0.28) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '  )\n'
            '  (footprint "IC:RX" (layer "F.Cu") (at 34 22 0) (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at -1.5 -0.25) (size 0.8 0.28) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "2" smd rect (at -1.5 0.25) (size 0.8 0.28) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '    (pad "3" smd rect (at 1.5 0) (size 0.8 0.28) (layers "F.Cu") (net 4 "CLK_X"))\n'
            '  )\n'
            '  (footprint "OSC:XTAL" (layer "F.Cu") (at 44 14 0) (property "Reference" "Y1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.9 0.9) (layers "B.Cu") (net 4 "CLK_X"))\n'
            '    (pad "2" smd rect (at 0 2.0) (size 0.9 0.9) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "C:CGND" (layer "F.Cu") (at 44 28 0) (property "Reference" "C1")\n'
            '    (pad "1" smd rect (at -1.0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 1.0 0) (size 0.8 0.8) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 44) (xy 1 44)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 59 1) (xy 59 44) (xy 1 44)))\n'
            '  )\n'
            ')\n'
        )
        dru_text = (
            '(version 1)\n'
            '(rule "Std" (constraint clearance (min 0.15mm)))\n'
            '(rule "Fine-Pitch Pad Fanout Clearance" (condition "A.Type == \'Pad\' || B.Type == \'Pad\'") (constraint clearance (min 0.15mm)))\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_p = tdir / "precluster.kicad_pcb"
            dru_p = tdir / "precluster.kicad_dru"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            dru_p.write_text(dru_text, encoding="utf-8")
            contract = {"netclasses": {"POWER": ["GND"], "USB_DIFF": ["USB_D_P", "USB_D_N"], "HS_CLK": ["CLK_X"]}}
            pcb_root = _sexp.parse_sexp(pcb_text)
            rules = RoutingRules.from_sources(pcb_p, dru_path=dru_p, contract=contract)

            # Inject an explicit 90-deg HS segment junction via BoardRouter to verify chamfer_hs_90deg_junctions + tight stitch
            router = BoardRouter(pcb_root, rules, contract=contract)
            router.commit_polyline("CLK_X", "F.Cu", [(38.0, 22.0), (41.0, 22.0)], 0.25, role="hs")
            router.commit_polyline("CLK_X", "F.Cu", [(41.0, 22.0), (41.0, 18.0)], 0.25, role="hs")
            self.assertGreaterEqual(router.chamfer_hs_90deg_junctions(), 1)
            # Tight stitch near (25.0, 22.0) even with close keepout/pads around
            stitch_pt = router.place_gnd_stitch_near(25.0, 22.0)
            self.assertIsNotNone(stitch_pt)
            self.assertLessEqual(math.hypot(stitch_pt[0] - 25.0, stitch_pt[1] - 22.0), 1.98)

            # Full pipeline run: interleaved USB_D_P / USB_D_N pre-clustered locally, skew <= 1.0mm
            pcb_root2 = _sexp.parse_sexp(pcb_text)
            rep = route_pcb_astar(pcb_root2, rules, contract=contract)
            self.assertEqual(rep["failed_connections"], [], msg=rep)
            self.assertEqual(len(rep["diff_pairs"]), 1)
            self.assertLessEqual(rep["diff_pairs"][0]["skew_mm"], 1.0)
            self.assertGreaterEqual(rep["gnd_stitch_vias_placed"], 1)

            bdata = audit_si_emc.extract_board_data(pcb_root2)
            pro_nc = {"GND": {"POWER"}, "USB_D_P": {"USB_DIFF"}, "USB_D_N": {"USB_DIFF"}, "CLK_X": {"HS_CLK"}}
            bends = audit_si_emc.check_acute_bends(bdata["segments"], bdata["arcs"], pro_netclasses=pro_nc)
            self.assertEqual(bends, [])
            ret_v = audit_si_emc.check_return_vias(
                bdata["vias"], 2.0, footprints=bdata["footprints"], pro_netclasses=pro_nc
            )
            self.assertEqual(ret_v, [])


class TestAstarLiveKiCadE2E(unittest.TestCase):
    def test_live_kicad_2layer_mcu_auto_astar_zero_java(self) -> None:
        if not kicad_gate.find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = {
                "project": "mcu_2l_auto",
                "board": {"width_mm": 70.0, "height_mm": 50.0, "layers": 2},
                "fab": {"mode": "jlcpcb-2l", "stackup": "jlc-2l-1.6", "power_current_a": 1.0},
                "netclasses": {
                    "POWER": ["+3V3", "GND"],
                    "LOGIC": ["I2C_SDA", "I2C_SCL", "UART_TX", "UART_RX", "LED_1", "LED_2"],
                },
                "routing": {"strategy": "auto"},
                "components": [
                    {
                        "ref": "U1", "value": "MCU_QFP32",
                        "footprint": "Package_QFP:TQFP-32_7x7mm_P0.8mm",
                        "x_mm": 35.0, "y_mm": 25.0, "locked": True,
                        "pins": {
                            "1": "+3V3", "2": "GND", "3": "I2C_SDA", "4": "I2C_SCL",
                            "5": "UART_TX", "6": "UART_RX", "7": "LED_1", "8": "LED_2",
                            "9": "+3V3", "10": "GND",
                        },
                    },
                    {
                        "ref": "U2", "value": "EEPROM_SOIC8",
                        "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                        "x_mm": 54.0, "y_mm": 18.0, "locked": True,
                        "pins": {"1": "+3V3", "2": "GND", "3": "I2C_SDA", "4": "I2C_SCL"},
                    },
                    {
                        "ref": "J1", "value": "UART_HDR",
                        "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                        "x_mm": 12.0, "y_mm": 25.0, "locked": True,
                        "pins": {"1": "+3V3", "2": "UART_TX", "3": "UART_RX", "4": "GND"},
                    },
                    {
                        "ref": "R1", "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 35.0, "y_mm": 40.0, "locked": True,
                        "pins": {"1": "LED_1", "2": "LED_2"},
                    },
                    {
                        "ref": "C1", "value": "100nF",
                        "footprint": "Capacitor_SMD:C_0603_1608Metric",
                        "x_mm": 27.0, "y_mm": 22.0, "locked": True,
                        "pins": {"1": "+3V3", "2": "GND"},
                    },
                ],
                "mounting_holes": [
                    {"ref": "H1", "x_mm": 4.0, "y_mm": 4.0, "drill_mm": 3.2},
                    {"ref": "H2", "x_mm": 66.0, "y_mm": 46.0, "drill_mm": 3.2},
                ],
            }
            spec_path = tdir / "mcu_2l.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build_2l",
                routing_strategy="auto",
                no_kicad_lib=True,
            )
            self.assertEqual(rc, 0, msg=json.dumps(rep["iron_laws"], indent=2) + "\n" + json.dumps(rep["repair_suggestions"], indent=2))
            self.assertIsNone(rep["stages"]["routing"]["freerouting"])
            self.assertIsNotNone(rep["stages"]["routing"]["astar"])
            self.assertTrue(rep["iron_laws"]["all_passed"], msg=json.dumps(rep["iron_laws"], indent=2))
            self.assertEqual(rep["iron_laws"]["erc_zero_errors"]["error_count"], 0)
            self.assertEqual(rep["iron_laws"]["routed_100_percent"]["drc_unconnected_count"], 0)
            self.assertEqual(rep["iron_laws"]["drc_zero_errors"]["error_count"], 0)
            self.assertEqual(rep["iron_laws"]["si_emc_zero_unwaived"]["unwaived_errors"], 0)

    def test_live_kicad_4layer_qfn_ep_pours_keepout_auto_astar_zero_java(self) -> None:
        if not kicad_gate.find_kicad_cli():
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            fp_dir = tdir / "TestQFN.pretty"
            fp_dir.mkdir()
            # Build a realistic 0.5mm-pitch QFN-16 + GND Exposed Pad footprint
            qfn_lines = [
                '(footprint "QFN-16-1EP_P0.5mm" (layer "F.Cu")',
                '  (fp_text reference "U1" (at 0 -3.2) (layer "F.SilkS"))',
                '  (fp_text value "MCU_QFN" (at 0 3.2) (layer "F.Fab"))',
                '  (fp_rect (start -2.6 -2.6) (end 2.6 2.6) (stroke (width 0.05)) (layer "F.CrtYd"))',
            ]
            offs = (-0.75, -0.25, 0.25, 0.75)
            pidx = 1
            for o in offs:
                qfn_lines.append(f'  (pad "{pidx}" smd rect (at -1.95 {o}) (size 0.80 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))')
                pidx += 1
            for o in offs:
                qfn_lines.append(f'  (pad "{pidx}" smd rect (at {o} 1.95) (size 0.28 0.80) (layers "F.Cu" "F.Paste" "F.Mask"))')
                pidx += 1
            for o in reversed(offs):
                qfn_lines.append(f'  (pad "{pidx}" smd rect (at 1.95 {o}) (size 0.80 0.28) (layers "F.Cu" "F.Paste" "F.Mask"))')
                pidx += 1
            for o in reversed(offs):
                qfn_lines.append(f'  (pad "{pidx}" smd rect (at {o} -1.95) (size 0.28 0.80) (layers "F.Cu" "F.Paste" "F.Mask"))')
                pidx += 1
            qfn_lines.append('  (pad "17" smd rect (at 0 0) (size 2.1 2.1) (layers "F.Cu" "F.Paste" "F.Mask"))')
            qfn_lines.append(')')
            (fp_dir / "QFN16_EP.kicad_mod").write_text("\n".join(qfn_lines) + "\n", encoding="utf-8")

            spec = {
                "project": "qfn_4l_hs_auto",
                "board": {"width_mm": 75.0, "height_mm": 55.0, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313", "power_current_a": 1.0},
                "netclasses": {
                    "POWER": ["+3V3", "GND"],
                    "USB_DIFF": ["USB_D_P", "USB_D_N"],
                    "SPI": ["SPI_SCK", "SPI_MOSI"],
                    "LOGIC": ["GPIO1", "GPIO2"],
                },
                "pours": [
                    {"net": "GND", "layer": "In1.Cu"},
                    {"net": "+3V3", "layer": "In2.Cu"},
                ],
                "keepouts": [
                    {"name": "RF_KEEPOUT", "x1_mm": 58.0, "y1_mm": 0.0, "x2_mm": 75.0, "y2_mm": 18.0, "layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"], "disallow": ["tracks", "vias", "copperpour"]},
                ],
                "routing": {"strategy": "auto", "astar": {"lock_mode": "critical"}},
                "components": [
                    {
                        "ref": "U1", "value": "MCU_QFN", "footprint": "TestQFN:QFN16_EP",
                        "x_mm": 35.0, "y_mm": 28.0, "locked": True,
                        "pins": {
                            "2": "USB_D_P", "3": "USB_D_N",
                            "5": "GPIO1", "6": "GPIO2", "7": "+3V3", "8": "GND",
                            "9": "SPI_SCK", "11": "SPI_MOSI",
                            "13": "+3V3", "14": "GND", "16": "+3V3", "17": "GND",
                        },
                        "nc": ["1", "4", "10", "12", "15"],
                    },
                    {
                        "ref": "J_USB", "value": "USB_HDR",
                        "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                        "x_mm": 12.0, "y_mm": 28.0, "locked": True,
                        "pins": {"1": "+3V3", "2": "USB_D_P", "3": "USB_D_N", "4": "GND"},
                    },
                    {
                        "ref": "J_SPI", "value": "SPI_HDR",
                        "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
                        "x_mm": 60.0, "y_mm": 35.0, "locked": True,
                        "pins": {"1": "SPI_SCK", "2": "SPI_MOSI", "3": "+3V3", "4": "GND"},
                    },
                    {
                        "ref": "R_G1", "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 35.0, "y_mm": 43.0, "locked": True,
                        "pins": {"1": "GPIO1", "2": "GPIO2"},
                    },
                    {
                        "ref": "C1", "value": "100nF",
                        "footprint": "Capacitor_SMD:C_0603_1608Metric",
                        "x_mm": 28.0, "y_mm": 24.0, "locked": True,
                        "pins": {"1": "+3V3", "2": "GND"},
                    },
                ],
                "mounting_holes": [
                    {"ref": "H1", "x_mm": 5.0, "y_mm": 5.0, "drill_mm": 3.2},
                    {"ref": "H2", "x_mm": 70.0, "y_mm": 50.0, "drill_mm": 3.2},
                ],
            }
            spec_path = tdir / "qfn_4l.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            rc, rep = run_pipeline.run_pipeline(
                spec_path,
                tdir / "build_4l",
                routing_strategy="auto",
                footprints_dirs=[fp_dir],
                symbols_dirs=[],
                no_kicad_lib=False,
            )
            self.assertEqual(rc, 0, msg=json.dumps(rep["iron_laws"], indent=2) + "\n" + json.dumps(rep["repair_suggestions"], indent=2))
            self.assertIsNone(rep["stages"]["routing"]["freerouting"])
            self.assertEqual(rep["stages"]["routing"]["astar"]["ep_packages"], ["U1"])
            self.assertTrue(rep["iron_laws"]["all_passed"], msg=json.dumps(rep["iron_laws"], indent=2))
            self.assertEqual(rep["iron_laws"]["erc_zero_errors"]["error_count"], 0)
            self.assertEqual(rep["iron_laws"]["routed_100_percent"]["drc_unconnected_count"], 0)
            self.assertEqual(rep["iron_laws"]["drc_zero_errors"]["error_count"], 0)
            self.assertEqual(rep["iron_laws"]["si_emc_zero_unwaived"]["unwaived_errors"], 0)
            if rep["stages"]["zone_refill"].get("status") == "refilled_pcbnew":
                self.assertEqual(rep["stages"]["zone_refill"]["unfilled_after"], 0)


class TestAstarStdlibDualImportAndCli(unittest.TestCase):
    def test_stdlib_only_imports_and_dual_import_and_cli_help(self) -> None:
        allowed_top = set(sys.stdlib_module_names) | {
            "__future__", "_eco", "_placement", "_routing", "_scaffold", "_sexp", "scripts",
        }
        for fpath in (SCRIPTS_DIR / "_routing" / "astar.py", SCRIPTS_DIR / "route_astar.py"):
            tree = ast.parse(fpath.read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and node.module:
                        imported.add(node.module.split(".")[0])
            self.assertFalse(imported - allowed_top, msg=f"Disallowed imports in {fpath.name}: {imported - allowed_top}")

        for code in (
            "import sys; sys.path.insert(0, 'scripts'); import _routing, route_astar; assert hasattr(_routing, 'route_pcb_astar') and route_astar.route_pcb_astar is _routing.route_pcb_astar",
            "from scripts import _routing, route_astar; assert hasattr(_routing, 'detect_exposed_pad') and route_astar.route_pcb_astar is _routing.route_pcb_astar",
        ):
            res = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)

        res_help = subprocess.run([sys.executable, str(SCRIPTS_DIR / "route_astar.py"), "--help"], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
        self.assertEqual(res_help.returncode, 0, msg=res_help.stderr)

        # Verify contract normalization accepts routing.strategy="astar" & routing.astar options
        norm = validate_and_normalize_contract(
            {
                "project": "astar_cfg_test",
                "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2},
                "routing": {
                    "strategy": "astar",
                    "astar": {"grid_mm": 0.25, "lock_mode": "critical", "skip_plane_trunks": False, "max_expansions": 15000},
                },
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "A", "2": "GND"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "A", "2": "GND"}},
                ],
            }
        )
        self.assertEqual(norm["routing"]["strategy"], "astar")
        self.assertEqual(norm["routing"]["astar"]["lock_mode"], "critical")
        self.assertFalse(norm["routing"]["astar"]["skip_plane_trunks"])


if __name__ == "__main__":
    unittest.main()
