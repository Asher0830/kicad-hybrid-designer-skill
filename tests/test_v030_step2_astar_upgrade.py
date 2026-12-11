#!/usr/bin/env python3
"""Unit & integration tests for v0.3.0 Step 2: Module 2 (A* Router Industrial-Grade Upgrade)."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp  # noqa: E402
from scripts._routing.astar import BoardRouter, route_pcb_astar  # noqa: E402
from scripts._routing.common import RoutingRules  # noqa: E402


class TestStep2Module2AStarUpgrade(unittest.TestCase):
    def _make_simple_pcb(self, extra_nodes: str = "", layers: int = 2) -> list:
        layer_block = (
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            if layers == 2
            else '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" power) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        )
        txt = (
            '(kicad_pcb (version 20260206) (generator "test")\n'
            + layer_block
            + '  (gr_rect (start 0 0) (end 80 60) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            + extra_nodes
            + "\n)\n"
        )
        return _sexp.parse_sexp(txt)

    def test_octilinear_path_tightening_collapses_zigzag_and_preserves_vias(self) -> None:
        pcb = self._make_simple_pcb(
            '  (net 0 "") (net 1 "SIG_A") (net 2 "OBS")\n'
            '  (footprint "T:OBS" (layer "F.Cu") (at 30 30 0)\n'
            '    (property "Reference" "R_OBS")\n'
            '    (pad "1" smd rect (at 0 0) (size 2.0 2.0) (layers "F.Cu") (net 2 "OBS"))\n'
            '  )\n'
        )
        rules = RoutingRules()
        router = BoardRouter(pcb, rules, grid_mm=0.20)

        # Jagged 12-vertex staircase from (10, 10) to (22, 16) in open space
        jagged = [
            (10.0, 10.0), (12.0, 10.0), (12.0, 11.0), (14.0, 11.0), (14.0, 12.0),
            (16.0, 12.0), (16.0, 13.0), (18.0, 13.0), (18.0, 14.0), (20.0, 14.0),
            (20.0, 15.0), (22.0, 15.0), (22.0, 16.0),
        ]
        tight = router._tighten_octilinear_path("SIG_A", "F.Cu", jagged, 0.10, set())
        # Must collapse to <= 3 vertices (1 straight + 1 45-deg elbow)
        self.assertLessEqual(len(tight), 3, msg=f"Expected <= 3 vertices, got {tight}")
        self.assertEqual(tight[0], (10.0, 10.0))
        self.assertEqual(tight[-1], (22.0, 16.0))

        # Interior angle must be >= 94 deg (canonical octilinear elbow is 135 deg)
        if len(tight) == 3:
            a, b, c = tight
            v1 = (a[0] - b[0], a[1] - b[1])
            v2 = (c[0] - b[0], c[1] - b[1])
            ang = math.degrees(math.acos(max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (math.hypot(*v1) * math.hypot(*v2))))))
            self.assertGreaterEqual(ang, 130.0)

        # Via vertex must stay pinned and untouched
        via_pt = (16.0, 13.0)
        tight_via = router._tighten_octilinear_path("SIG_A", "F.Cu", jagged, 0.10, {(round(via_pt[0], 3), round(via_pt[1], 3))})
        self.assertIn(via_pt, tight_via)

    def test_fine_pitch_0_5mm_qfp_deterministic_straight_neckdown_escape(self) -> None:
        # 0.5mm-pitch 16-pin IC on left side of board routing 8 consecutive pins to a 2.0mm-pitch connector on right
        nets = ['  (net 0 "")']
        for i in range(1, 9):
            nets.append(f'  (net {i} "SIG_{i}")')

        ic_pads = []
        for i in range(8):
            py = round(-1.75 + i * 0.5, 4)
            ic_pads.append(
                f'    (pad "{i + 1}" smd rect (at 3.0 {py}) (size 0.8 0.28) (layers "F.Cu") (net {i + 1} "SIG_{i + 1}"))'
            )
            ic_pads.append(
                f'    (pad "{i + 9}" smd rect (at -3.0 {py}) (size 0.8 0.28) (layers "F.Cu") (net 0 ""))'
            )

        conn_pads = []
        for i in range(8):
            py = round(-7.0 + i * 2.0, 4)
            conn_pads.append(
                f'    (pad "{i + 1}" thru_hole circle (at 0 {py}) (size 1.4 1.4) (drill 0.8) (layers "*.Cu") (net {i + 1} "SIG_{i + 1}"))'
            )

        extra = (
            "\n".join(nets)
            + "\n"
            + '  (footprint "Package_QFP:LQFP-16_P0.5mm" (layer "F.Cu") (at 20 30 0)\n'
            + '    (property "Reference" "U1")\n'
            + "\n".join(ic_pads)
            + "\n  )\n"
            + '  (footprint "Connector:J1" (layer "F.Cu") (at 55 30 0)\n'
            + '    (property "Reference" "J1")\n'
            + "\n".join(conn_pads)
            + "\n  )\n"
        )
        pcb = self._make_simple_pcb(extra, layers=2)
        rules = RoutingRules()
        router = BoardRouter(pcb, rules, grid_mm=0.20)
        self.assertIn("U1", router.fine_pitch_refs)

        # Verify odd/even stagger (0.60 vs 1.20 mm) initialized deterministically on right side
        u1_right = [p for p in router.pads if p["ref"] == "U1" and p["x"] > 20.0]
        u1_right.sort(key=lambda p: p["y"])
        staggers = [router.fine_pitch_pad_escape_meta[id(p)][3] for p in u1_right]
        self.assertEqual(staggers, [0.60, 1.20, 0.60, 1.20, 0.60, 1.20, 0.60, 1.20])

        res = route_pcb_astar(pcb, rules, grid_mm=0.20)
        self.assertEqual(res["failed_connections"], [], msg=f"Fine-pitch 0.5mm routing failed: {res['failed_connections']}")
        self.assertGreater(res["segments_added"], 0)

    def test_guided_companion_diff_pair_stays_coupled_around_obstacle(self) -> None:
        # Place a tall obstacle between U1 and J1 slightly off-center so P routes around top,
        # and companion field pulls N around the SAME side (top) instead of splitting around bottom!
        extra = (
            '  (net 0 "") (net 1 "USB_D+") (net 2 "USB_D-") (net 3 "GND") (net 4 "OBS")\n'
            '  (footprint "T:U1" (layer "F.Cu") (at 15 30 0)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 2.0 -0.4) (size 0.8 0.35) (layers "F.Cu") (net 1 "USB_D+"))\n'
            '    (pad "2" smd rect (at 2.0 0.4) (size 0.8 0.35) (layers "F.Cu") (net 2 "USB_D-"))\n'
            '  )\n'
            '  (footprint "T:J1" (layer "F.Cu") (at 60 30 0)\n'
            '    (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at -2.0 -0.4) (size 0.8 0.35) (layers "F.Cu") (net 1 "USB_D+"))\n'
            '    (pad "2" smd rect (at -2.0 0.4) (size 0.8 0.35) (layers "F.Cu") (net 2 "USB_D-"))\n'
            '  )\n'
            '  (footprint "T:OBS" (layer "F.Cu") (at 37.5 31.0 0)\n'
            '    (property "Reference" "U_OBS")\n'
            '    (pad "1" thru_hole rect (at 0 0) (size 6.0 10.0) (drill 1.0) (layers "*.Cu") (net 4 "OBS"))\n'
            '  )\n'
        )
        pcb = self._make_simple_pcb(extra, layers=4)
        rules = RoutingRules()
        router = BoardRouter(pcb, rules, grid_mm=0.20)
        self.assertIn("USB_D", router.diff_pairs)

        # Route diff pair with coupled companion guidance BEFORE equalization to inspect natural skew
        ok_p, ok_n = router.route_diff_pair_coupled("USB_D+", "USB_D-", 0.20, ["F.Cu"], allow_vias=False)
        self.assertTrue(ok_p and ok_n)

        _, _, lp_nat = router.net_elec_length("USB_D+")
        _, _, ln_nat = router.net_elec_length("USB_D-")
        self.assertLessEqual(abs(lp_nat - ln_nat), 3.0, msg=f"Natural skew too large: P={lp_nat:.2f}, N={ln_nat:.2f}")

        # Verify both P and N routed on the SAME side (top, y < 30) of the obstacle
        p_ys = [s[2] for s in router.segs["F.Cu"] if s[0] == "USB_D+"]
        n_ys = [s[2] for s in router.segs["F.Cu"] if s[0] == "USB_D-"]
        self.assertLess(min(p_ys), 27.0)
        self.assertLess(min(n_ys), 27.0)
        self.assertLess(max(n_ys), 32.0, msg="Companion N-net split to the opposite side of obstacle!")

        eq = router.equalize_diff_pair("USB_D+", "USB_D-", max_skew_mm=0.5)
        self.assertLessEqual(eq["skew_mm"], 0.5)

    def test_ripup_reroute_and_locked_preloaded_copper_protection(self) -> None:
        # Single-sided board with a preloaded locked trace and two crossing/competing nets where
        # rip-up/snapshot mechanics must cleanly rip unlocked copper while NEVER touching preloaded or locked copper.
        extra = (
            '  (net 0 "") (net 1 "LOCKED_NET") (net 2 "VICTIM_NET") (net 3 "BLOCKED_NET")\n'
            '  (segment (start 10 10) (end 70 10) (width 0.25) (layer "F.Cu") (net 1) (locked yes))\n'
            '  (footprint "T:A" (layer "F.Cu") (at 20 25 0)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 2 "VICTIM_NET"))\n'
            '    (pad "2" smd rect (at 0 4) (size 1.0 1.0) (layers "F.Cu") (net 3 "BLOCKED_NET"))\n'
            '  )\n'
            '  (footprint "T:B" (layer "F.Cu") (at 50 25 0)\n'
            '    (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at 0 4) (size 1.0 1.0) (layers "F.Cu") (net 2 "VICTIM_NET"))\n'
            '    (pad "2" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 3 "BLOCKED_NET"))\n'
            '  )\n'
        )
        pcb = self._make_simple_pcb(extra, layers=2)
        rules = RoutingRules()
        router = BoardRouter(pcb, rules, grid_mm=0.20, lock_mode="none")

        # Preloaded segment must NOT be rippable
        self.assertFalse(router._is_net_rippable("LOCKED_NET"))
        self.assertEqual(router._rip_up_net("LOCKED_NET"), 0)
        self.assertEqual(len([s for s in router.segs["F.Cu"] if s[0] == "LOCKED_NET"]), 1)

        # Route VICTIM_NET, snapshot, rip up, verify clean removal & restore
        self.assertTrue(router.route_net_mst("VICTIM_NET", 0.20, ["F.Cu"], allow_vias=False, role="signal"))
        self.assertTrue(router._is_net_rippable("VICTIM_NET"))
        snap = router._snapshot_router_state()
        n_before = len([s for s in router.segs["F.Cu"] if s[0] == "VICTIM_NET"])
        self.assertGreater(n_before, 0)

        removed = router._rip_up_net("VICTIM_NET")
        self.assertEqual(removed, n_before)
        self.assertEqual(len([s for s in router.segs["F.Cu"] if s[0] == "VICTIM_NET"]), 0)
        # Preloaded segment still intact!
        self.assertEqual(len([s for s in router.segs["F.Cu"] if s[0] == "LOCKED_NET"]), 1)

        router._restore_router_state(snap)
        self.assertEqual(len([s for s in router.segs["F.Cu"] if s[0] == "VICTIM_NET"]), n_before)

        # Locked newly-routed HS net under lock_mode="critical" must also NOT be rippable
        router_lock = BoardRouter(pcb, rules, grid_mm=0.20, lock_mode="critical")
        self.assertTrue(router_lock.route_net_mst("VICTIM_NET", 0.20, ["F.Cu"], allow_vias=False, role="hs"))
        self.assertFalse(router_lock._is_net_rippable("VICTIM_NET"))
        self.assertEqual(router_lock._rip_up_net("VICTIM_NET"), 0)

    def test_kicad10_stackup_order_and_via_z_length_parity(self) -> None:
        from scripts import audit_si_emc as si
        from scripts._sexp import parse_sexp

        pcb_text = (
            '(kicad_pcb (version 20250114) (generator "kicad10_stackup")\n'
            '  (general (thickness 1.6))\n'
            '  (layers\n'
            '    (0 "F.Cu" signal)\n'
            '    (4 "In1.Cu" power)\n'
            '    (6 "In2.Cu" power)\n'
            '    (2 "B.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
            '  )\n'
            '  (net 0 "") (net 1 "ETH_TX_P") (net 2 "ETH_TX_N")\n'
            '  (gr_rect (start 0 0) (end 60 40) (layer "Edge.Cuts"))\n'
            '  (footprint "T:A" (layer "F.Cu") (at 10 20 0)\n'
            '    (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "ETH_TX_P"))\n'
            '    (pad "2" smd rect (at 0 2) (size 0.5 0.5) (layers "F.Cu") (net 2 "ETH_TX_N"))\n'
            '  )\n'
            '  (footprint "T:B" (layer "F.Cu") (at 30 20 0)\n'
            '    (property "Reference" "U2")\n'
            '    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "ETH_TX_P"))\n'
            '    (pad "2" smd rect (at 0 2) (size 0.5 0.5) (layers "F.Cu") (net 2 "ETH_TX_N"))\n'
            '  )\n'
            '  (segment (start 10 20) (end 20 20) (width 0.15) (layer "F.Cu") (net 1))\n'
            '  (via (at 20 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n'
            '  (segment (start 20 20) (end 30 20) (width 0.15) (layer "B.Cu") (net 1))\n'
            '  (segment (start 10 22) (end 20 22) (width 0.15) (layer "F.Cu") (net 2))\n'
            '  (via (at 20 22) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 2))\n'
            '  (segment (start 20 22) (end 30 22) (width 0.15) (layer "In1.Cu") (net 2))\n'
            ')\n'
        )
        pcb = parse_sexp(pcb_text)
        router = BoardRouter(pcb, RoutingRules(), grid_mm=0.20)
        bdata = si.extract_board_data(pcb)
        expected_layers = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
        self.assertEqual(router.board_copper_layers, expected_layers)
        self.assertEqual(bdata["copper_layers"], expected_layers)

        _, _, len_p_router = router.net_elec_length("ETH_TX_P")
        _, _, len_n_router = router.net_elec_length("ETH_TX_N")
        l_idx = {ly: i for i, ly in enumerate(expected_layers)}
        len_p_si, _, _ = si._compute_diff_net_length_mm(
            "ETH_TX_P",
            [s for s in bdata["segments"] if s["net"] == "ETH_TX_P"],
            [],
            [v for v in bdata["vias"] if v["net"] == "ETH_TX_P"],
            bdata["footprints"],
            bdata["board_thickness_mm"],
            l_idx,
        )
        len_n_si, _, _ = si._compute_diff_net_length_mm(
            "ETH_TX_N",
            [s for s in bdata["segments"] if s["net"] == "ETH_TX_N"],
            [],
            [v for v in bdata["vias"] if v["net"] == "ETH_TX_N"],
            bdata["footprints"],
            bdata["board_thickness_mm"],
            l_idx,
        )
        self.assertAlmostEqual(len_p_router, 21.6, places=4)
        self.assertAlmostEqual(len_p_router, len_p_si, places=4)
        self.assertAlmostEqual(len_n_router, 20.0 + 1.6 / 3.0, places=4)
        self.assertAlmostEqual(len_n_router, len_n_si, places=4)


if __name__ == "__main__":
    unittest.main()
