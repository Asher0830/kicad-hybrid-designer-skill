"""Unit tests for v0.7.0 Phase 7B-1: native BGA dog-bone fanout, bounds checks, and 6L+ VIP."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from _pipeline.connectivity import check_pcb_connectivity  # noqa: E402
from _routing.astar import BoardRouter, route_pcb_astar  # noqa: E402
from _routing.bga_fanout import detect_bga_packages, fanout_bga_packages  # noqa: E402
from _routing.common import RoutingRules  # noqa: E402
from _scaffold import validate_and_normalize_contract  # noqa: E402
from _scaffold.generators import build_kicad_pcb  # noqa: E402
from _sexp import dump_sexp  # noqa: E402


def _make_bga_fp_mod(name: str, rows: int, cols: int, pitch: float, ball_d: float = 0.4) -> str:
    lines = [
        f'(footprint "{name}"',
        '  (layer "F.Cu")',
        '  (property "Reference" "U" (at 0 -10 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))',
        '  (property "Value" "BGA" (at 0 10 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
    ]
    half_x = 0.5 * (cols - 1) * pitch
    half_y = 0.5 * (rows - 1) * pitch
    for r in range(rows):
        row_lbl = chr(ord("A") + r) if r < 26 else f"R{r}"
        for c in range(cols):
            px = -half_x + c * pitch
            py = -half_y + r * pitch
            lines.append(
                f'  (pad "{row_lbl}{c+1}" smd circle (at {px:.4f} {py:.4f}) '
                f'(size {ball_d:.3f} {ball_d:.3f}) (layers "F.Cu" "F.Mask" "F.Paste"))'
            )
    cx = half_x + pitch
    cy = half_y + pitch
    lines.append(f'  (fp_rect (start {-cx:.3f} {-cy:.3f}) (end {cx:.3f} {cy:.3f}) (stroke (width 0.05)) (layer "F.CrtYd"))')
    lines.append(")")
    return "\n".join(lines) + "\n"


def _build_bga_router(
    tmp: Path,
    *,
    rows: int,
    cols: int,
    pitch: float,
    layers: int = 6,
    ball_d: float = 0.4,
    enable_vip: bool = False,
) -> tuple[list, BoardRouter, dict]:
    pretty = tmp / "TestBGA.pretty"
    pretty.mkdir(exist_ok=True)
    fp_name = f"BGA_{rows}x{cols}_P{int(round(pitch*100))}"
    (pretty / f"{fp_name}.kicad_mod").write_text(_make_bga_fp_mod(fp_name, rows, cols, pitch, ball_d), encoding="utf-8")

    pins: dict[str, str] = {}
    for r in range(rows):
        rl = chr(ord("A") + r) if r < 26 else f"R{r}"
        for c in range(cols):
            pnum = f"{rl}{c+1}"
            ring = min(r, rows - 1 - r, c, cols - 1 - c)
            if ring == 0 and c == 0:
                pins[pnum] = "GND"
            elif ring == 1 and c == 1:
                pins[pnum] = "+3V3"
            elif ring == 2 and c == 2:
                pins[pnum] = "GND"
            elif ring == 2 and c == 3:
                pins[pnum] = "SIG_INNER"
            elif ring == 0 and c == cols - 1:
                pins[pnum] = "SIG_OUTER"
    raw = {
        "schema_version": "2.0",
        "project": f"bga_{rows}x{cols}",
        "board": {"width_mm": 50.0, "height_mm": 50.0, "origin_mm": [0.0, 0.0], "layers": layers},
        "components": [
            {
                "ref": "U1",
                "value": "FPGA",
                "lib_id": "Custom:BGA",
                "footprint": f"TestBGA:{fp_name}",
                "x_mm": 25.0,
                "y_mm": 25.0,
                "locked": True,
                "pins": pins,
            },
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Device:R",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
                "x_mm": 40.0,
                "y_mm": 25.0,
                "locked": True,
                "pins": {"1": "SIG_INNER", "2": "SIG_OUTER"},
            },
        ],
        "pours": [
            {"net": "GND", "layer": "In1.Cu", "priority": 1},
            {"net": "+3V3", "layer": "In3.Cu" if layers >= 6 else "In2.Cu", "priority": 0},
        ],
        "routing": {
            "strategy": "astar",
            "via": {"size_mm": 0.45, "drill_mm": 0.2},
            "bga": {"enable": True, "enable_vip": enable_vip},
        },
        "netclasses": {
            "POWER": ["GND", "+3V3"],
            "LOGIC": ["SIG_INNER", "SIG_OUTER"],
        },
    }
    contract = validate_and_normalize_contract(raw)
    pcb_root = build_kicad_pcb(contract, footprint_dirs=[pretty], no_kicad_lib=False)
    pcb_path = tmp / f"bga_{rows}x{cols}_{layers}l.kicad_pcb"
    pcb_path.write_text(dump_sexp(pcb_root) + "\n", encoding="utf-8")
    dru_path = ROOT / "resources" / "high_speed_4layer.kicad_dru"
    rules = RoutingRules.from_sources(pcb_path, dru_path=dru_path, contract=contract)
    router = BoardRouter(pcb_root, rules, contract=contract)
    return pcb_root, router, contract


class TestBgaFanout(unittest.TestCase):
    def test_supported_pitches_dogbone_zero_shorts(self) -> None:
        for pitch in (0.8, 1.0, 1.27):
            with tempfile.TemporaryDirectory() as td:
                pcb_root, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=pitch, ball_d=0.35, layers=6)
                pkgs = detect_bga_packages(router)
                self.assertEqual(len(pkgs), 1)
                self.assertTrue(pkgs[0]["supported"], pkgs[0])
                rep = fanout_bga_packages(router, enable_vip=False)
                self.assertGreater(rep["power_vias"], 0, f"pitch={pitch}: {rep}")
                self.assertGreater(rep["signal_vias"], 0, f"pitch={pitch}: {rep}")
                self.assertEqual(rep["vip_vias"], 0)
                router.emit_to_pcb_ast()
                conn = check_pcb_connectivity(pcb_root)
                self.assertEqual(conn["same_layer_shorts"], [], f"pitch={pitch}: {conn['same_layer_shorts']}")

    def test_rejects_out_of_bounds_pitch_and_ball_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, r_fine, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.5, ball_d=0.25, layers=6)
            rep_fine = fanout_bga_packages(r_fine)
            self.assertEqual(len(rep_fine["unsupported"]), 1)
            self.assertIn("pitch", rep_fine["unsupported"][0]["reason"].lower())
            self.assertEqual(rep_fine["power_vias"], 0)

        with tempfile.TemporaryDirectory() as td:
            _, r_big, _ = _build_bga_router(Path(td), rows=17, cols=17, pitch=1.0, ball_d=0.4, layers=6)
            rep_big = fanout_bga_packages(r_big)
            self.assertEqual(len(rep_big["unsupported"]), 1)
            self.assertIn("256", rep_big["unsupported"][0]["reason"])
            self.assertEqual(rep_big["power_vias"], 0)

    def test_vip_only_enabled_on_6l_plus(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, r4, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=1.0, layers=4, enable_vip=True)
            rep4 = fanout_bga_packages(r4, enable_vip=True)
            self.assertEqual(rep4["vip_vias"], 0)
            self.assertTrue(any("6 layers" in w for w in rep4["warnings"]), rep4["warnings"])

        with tempfile.TemporaryDirectory() as td:
            pcb6, r6, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=1.0, layers=6, enable_vip=True)
            rep6 = fanout_bga_packages(r6, enable_vip=True)
            self.assertGreater(rep6["vip_vias"], 0, rep6)
            r6.emit_to_pcb_ast()
            conn = check_pcb_connectivity(pcb6)
            self.assertEqual(conn["same_layer_shorts"], [])

    def test_route_pcb_astar_reports_bga_fanout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pcb_root, router, contract = _build_bga_router(Path(td), rows=6, cols=6, pitch=1.0, layers=6)
            rep = route_pcb_astar(pcb_root, router.rules, contract=contract)
            self.assertIn("bga_fanout", rep)
            self.assertEqual(len(rep["bga_fanout"]["detected"]), 1)
            self.assertEqual(check_pcb_connectivity(pcb_root)["same_layer_shorts"], [])

    def test_bga_escape_anchor_neckdown_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            bx, by0 = router.origin_x + 10.0, router.origin_y + 10.0
            # Pinch only the short east stub exit from (bx, by0) on B.Cu:
            # gap center-to-edge = 0.28 - 0.06 = 0.22 mm.
            # 0.20 mm stub fails (0.10 + 0.15 = 0.25 > 0.22); 0.12 mm neck passes (0.06 + 0.15 = 0.21 <= 0.22).
            for dy in (-0.28, 0.28):
                seg = ("OTHER", bx - 0.5, by0 + dy, bx + 0.4, by0 + dy, 0.06)
                router.segs["B.Cu"].append(seg)
                router._index_seg("B.Cu", seg)
            west_wall = ("OTHER", bx - 0.35, by0 - 0.28, bx - 0.35, by0 + 0.28, 0.06)
            router.segs["B.Cu"].append(west_wall)
            router._index_seg("B.Cu", west_wall)
            esc_pad = {
                "ref": "BGA_ESC_0",
                "pnum": "1",
                "ptype": "virtual",
                "is_bga_escape": True,
                "layers": ["B.Cu"],
                "net": "SIG_INNER",
                "x_mm": bx,
                "y_mm": by0,
                "x": bx,
                "y": by0,
                "hw": 0.08,
                "hh": 0.08,
            }
            goal_pad = {
                "ref": "R1",
                "pnum": "1",
                "ptype": "smd",
                "layers": ["B.Cu"],
                "net": "SIG_INNER",
                "x_mm": bx + 4.0,
                "y_mm": by0,
                "x": bx + 4.0,
                "y": by0,
                "hw": 0.3,
                "hh": 0.3,
            }
            ok = router.astar_route(
                "SIG_INNER",
                (bx, by0),
                (bx + 4.0, by0),
                0.20,
                ["B.Cu"],
                allow_vias=False,
                start_layers=["B.Cu"],
                goal_layers=["B.Cu"],
                start_pad_dim=0.35,
                goal_pad_dim=0.35,
                start_pad=esc_pad,
                goal_pad=goal_pad,
            )
            self.assertTrue(ok)
            self.assertTrue(
                any(s["net"] == "SIG_INNER" and s["width_mm"] <= 0.125 for s in router.new_segments),
                router.new_segments,
            )

    def test_rectangular_bga_far_half_escapes_back_long_edge(self) -> None:
        from _routing.bga_fanout import _route_inner_escape_stub

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=10, cols=4, pitch=0.8, ball_d=0.35, layers=6)
            bbox = (146.0, 96.0, 150.8, 105.6)  # tall 4.8 x 9.6 mm (bh = 2 * bw)
            vx, vy = 147.2, 100.8  # left/west half of bbox (center x = 148.4)
            ok = _route_inner_escape_stub(
                router, "SIG_BACK", "In2.Cu", vx, vy,
                [(1, 0), (0, 1), (0, -1), (-1, 0)], bbox, 0.12, pitch=0.8,
            )
            self.assertTrue(ok)
            anchors = router.bga_escape_anchors.get("SIG_BACK") or []
            self.assertEqual(len(anchors), 1)
            _, ax, _ = anchors[0]
            self.assertLess(ax, bbox[0], f"Expected west back-edge escape (< {bbox[0]}), got x={ax}")

    def test_rectangular_bga_length_group_skips_far_long_back(self) -> None:
        from _routing.bga_fanout import _route_inner_escape_stub

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=10, cols=4, pitch=0.8, ball_d=0.35, layers=6)
            router.contract = {
                "length_groups": [
                    {"name": "BYTE0", "reference_net": "DQS0_P", "members": ["SIG_LG"]}
                ]
            }
            bbox = (146.0, 96.0, 150.8, 105.6)  # tall 4.8 x 9.6 mm (bh = 2 * bw)
            vx, vy = 147.2, 100.8  # left/west half of bbox
            ok = _route_inner_escape_stub(
                router, "SIG_LG", "In2.Cu", vx, vy,
                [(1, 0), (0, 1), (0, -1), (-1, 0)], bbox, 0.12, pitch=0.8,
            )
            self.assertTrue(ok)
            anchors = router.bga_escape_anchors.get("SIG_LG") or []
            self.assertEqual(len(anchors), 1)
            _, ax, _ = anchors[0]
            self.assertGreater(ax, bbox[2], f"Expected east forward escape (> {bbox[2]}) for length-group net, got x={ax}")

    def test_square_bga_corner_quadrant_prefers_closer_perpendicular_edge(self) -> None:
        from _routing.bga_fanout import _route_inner_escape_stub

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=15, cols=15, pitch=0.8, ball_d=0.35, layers=6)
            bbox = (140.0, 90.0, 152.0, 102.0)  # 12 x 12 mm (15 * 0.8)
            vx, vy = 142.4, 100.4  # d_w=2.4, d_s=1.6 <= 3.6 * 0.8 = 2.88
            ok = _route_inner_escape_stub(
                router, "SIG_CORNER", "In2.Cu", vx, vy,
                [(-1, 0), (0, 1), (0, -1), (1, 0)], bbox, 0.12, pitch=0.8,
            )
            self.assertTrue(ok)
            anchors = router.bga_escape_anchors.get("SIG_CORNER") or []
            self.assertEqual(len(anchors), 1)
            _, _, ay = anchors[0]
            self.assertGreater(ay, bbox[3], f"Expected south corner-quadrant escape (> {bbox[3]}), got y={ay}")

    def test_ring0_escape_local_diff_proximity(self) -> None:
        from _routing.bga_fanout import _escape_ring0_bga_signal

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            bbox = (140.0, 90.0, 146.0, 96.0)
            far_pad = {"ref": "U1", "pnum": "A1", "net": "SIG_FAR", "x": 140.6, "y": 91.0, "ptype": "smd", "layers": ["F.Cu"]}
            mid_pad = {"ref": "U1", "pnum": "D1", "net": "SIG_MID", "x": 140.6, "y": 93.8, "ptype": "smd", "layers": ["F.Cu"]}
            near_pad = {"ref": "U1", "pnum": "E1", "net": "SIG_NEAR", "x": 140.6, "y": 94.6, "ptype": "smd", "layers": ["F.Cu"]}
            far_peer = {"ref": "R1", "pnum": "1", "net": "SIG_FAR", "x": 135.0, "y": 91.0, "ptype": "smd", "layers": ["F.Cu"]}
            mid_peer = {"ref": "R2", "pnum": "1", "net": "SIG_MID", "x": 135.0, "y": 93.8, "ptype": "smd", "layers": ["F.Cu"]}
            near_peer = {"ref": "R3", "pnum": "1", "net": "SIG_NEAR", "x": 135.0, "y": 94.6, "ptype": "smd", "layers": ["F.Cu"]}
            router.net_pads["SIG_FAR"] = [far_pad, far_peer]
            router.net_pads["SIG_MID"] = [mid_pad, mid_peer]
            router.net_pads["SIG_NEAR"] = [near_pad, near_peer]
            diff_sigs = [(140.6, 95.4)]  # far=4.4mm, mid=1.6mm (>1.15*0.8=0.92mm), near=0.8mm (<=0.92mm)
            far_ball = {"pad": far_pad, "net": "SIG_FAR", "ix": 0, "iy": 0, "ring_idx": 0, "is_diff": False, "is_power": False}
            mid_ball = {"pad": mid_pad, "net": "SIG_MID", "ix": 0, "iy": 3, "ring_idx": 0, "is_diff": False, "is_power": False}
            near_ball = {"pad": near_pad, "net": "SIG_NEAR", "ix": 0, "iy": 4, "ring_idx": 0, "is_diff": False, "is_power": False}
            ok_far = _escape_ring0_bga_signal(
                router, far_ball, 6, 6, "F.Cu", 0.15, {"W"}, bbox=bbox, diff_sigs=diff_sigs, pitch=0.8,
            )
            ok_mid = _escape_ring0_bga_signal(
                router, mid_ball, 6, 6, "F.Cu", 0.15, {"W"}, bbox=bbox, diff_sigs=diff_sigs, pitch=0.8,
            )
            ok_near = _escape_ring0_bga_signal(
                router, near_ball, 6, 6, "F.Cu", 0.15, {"W"}, bbox=bbox, diff_sigs=diff_sigs, pitch=0.8,
            )
            self.assertTrue(ok_far, "Ring-0 ball far from diff_sigs should still escape on F.Cu")
            self.assertTrue(ok_mid, "Ring-0 ball 2 pitches (1.6 mm > 1.15 * pitch) from diff_sigs should escape on F.Cu")
            self.assertFalse(ok_near, "Ring-0 ball within 1.15 * pitch of a diff ball should be skipped")

    def test_length_group_bfs_prefers_primary_edge_over_closer_north_edge(self) -> None:
        from _routing.bga_fanout import _route_inner_escape_stub

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=16, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.contract = {
                "length_groups": [
                    {"name": "BYTE1", "reference_net": "DQS1_P", "members": ["SIG_LG_E"]}
                ]
            }
            bbox = (router.origin_x + 15.0, router.origin_y + 15.0, router.origin_x + 25.0, router.origin_y + 31.0)
            vx, vy = bbox[0] + 2.0, bbox[1] + 1.6  # d_north=1.6 < d_east=8.0
            # Block straight East walk with a single foreign via on In2.Cu so BFS runs.
            router.vias.append(("BLOCK", vx + 1.5, vy, 0.25))
            router._static_via_grid = None
            ok = _route_inner_escape_stub(
                router, "SIG_LG_E", "In2.Cu", vx, vy,
                [(1, 0), (0, -1), (0, 1), (-1, 0)], bbox, 0.12, pitch=0.8,
            )
            self.assertTrue(ok)
            anchors = router.bga_escape_anchors.get("SIG_LG_E") or []
            self.assertEqual(len(anchors), 1)
            _, ax, _ = anchors[0]
            self.assertGreater(ax, bbox[2], f"Expected east primary-edge BFS escape (> {bbox[2]}), got x={ax}")

    def test_corner_quadrant_respects_diff_avoid_edge_on_inner_layers(self) -> None:
        from _routing.bga_fanout import _route_inner_escape_stub

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=15, cols=15, pitch=0.8, ball_d=0.35, layers=6)
            bbox = (router.origin_x + 15.0, router.origin_y + 15.0, router.origin_x + 27.0, router.origin_y + 27.0)
            vx, vy = bbox[0] + 2.4, bbox[1] + 1.6  # d_w=2.4, d_n=1.6 <= 3.6 * 0.8
            ok = _route_inner_escape_stub(
                router, "SIG_TOP", "In2.Cu", vx, vy,
                [(-1, 0), (0, -1), (0, 1), (1, 0)], bbox, 0.12, pitch=0.8,
                avoid_exit_edges={"N"}, pad_layer="F.Cu",
            )
            self.assertTrue(ok)
            anchors = router.bga_escape_anchors.get("SIG_TOP") or []
            self.assertEqual(len(anchors), 1)
            _, ax, ay = anchors[0]
            self.assertLess(ax, bbox[0], f"Expected west escape (< {bbox[0]}) when N is diff-avoided, got ({ax}, {ay})")

    def test_completed_net_releases_fp_corridor_via_guard(self) -> None:
        from _routing.bga_fanout import _register_bga_escape_anchor

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            _register_bga_escape_anchor(router, "NET_A", "In2.Cu", 120.0, 100.0, dir_xy=(1.0, 0.0))
            self.assertTrue(router._via_hits_fp_corridor("NET_B", 120.8, 100.0))
            self.assertGreaterEqual(router._fp_corridor_step_penalty("NET_B", "In2.Cu", 120.8, 100.0, 1.0), 20.0)
            self.assertGreaterEqual(router._fp_corridor_step_penalty("NET_B", "In2.Cu", 120.8, 100.30, 1.0), 20.0)
            self.assertEqual(router._fp_corridor_step_penalty("NET_B", "In2.Cu", 120.8, 100.40, 1.0), 0.0)
            router.completed_nets.add("NET_A")
            self.assertFalse(router._via_hits_fp_corridor("NET_B", 120.8, 100.0))
            self.assertEqual(router._fp_corridor_step_penalty("NET_B", "In2.Cu", 120.8, 100.0, 1.0), 0.0)

    def test_target_quadrant_bfs_avoids_west_escape_for_south_east_ball(self) -> None:
        from _routing.bga_fanout import _route_inner_escape_stub

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=15, cols=15, pitch=0.8, ball_d=0.35, layers=6)
            bbox = (router.origin_x + 15.0, router.origin_y + 15.0, router.origin_x + 27.0, router.origin_y + 27.0)
            vx, vy = bbox[0] + 2.4, bbox[1] + 6.0  # closer to West edge (2.4 mm) than South (6.0 mm) or East (9.6 mm)
            # Block straight South and East walks so BFS runs.
            router.vias.append(("BLOCK", vx, vy + 1.5, 0.25))
            router.vias.append(("BLOCK", vx + 1.5, vy, 0.25))
            router._static_via_grid = None
            ok = _route_inner_escape_stub(
                router, "SIG_SE", "In2.Cu", vx, vy,
                [(0, 1), (1, 0), (-1, 0), (0, -1)], bbox, 0.12, pitch=0.8,
            )
            self.assertTrue(ok)
            anchors = router.bga_escape_anchors.get("SIG_SE") or []
            self.assertEqual(len(anchors), 1)
            _, ax, ay = anchors[0]
            self.assertTrue(
                ay > bbox[3] or ax > bbox[2],
                f"Expected South or East escape outside ({bbox[2]}, {bbox[3]}), got ({ax}, {ay})",
            )

    def test_length_group_priority_nets_includes_ref_and_complement(self) -> None:
        from _routing.bga_fanout import _length_group_priority_nets

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.contract = {
                "length_groups": [
                    {
                        "name": "DDR3L_BYTE0",
                        "reference_net": "DDR_DQS0_P",
                        "members": ["DDR_DQ0", "DDR_DQ1", "DDR_DM0", "DDR_DQS0_N"],
                    }
                ]
            }
            all_nets, prio_nets = _length_group_priority_nets(router)
            self.assertEqual(prio_nets, {"DDR_DQS0_P", "DDR_DQS0_N"})
            self.assertEqual(all_nets, {"DDR_DQS0_P", "DDR_DQS0_N", "DDR_DQ0", "DDR_DQ1", "DDR_DM0"})

    def test_bga_fanout_matches_partner_escape_layer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6, enable_vip=True)
            # Ensure SIG_INNER has a partner pad so BGA fanout treats it as multi-pin.
            router.net_pads["SIG_INNER"].append(
                {"ref": "R9", "pnum": "1", "net": "SIG_INNER", "x": router.origin_x + 40.0, "y": router.origin_y + 25.0, "ptype": "smd", "layers": ["F.Cu"]}
            )
            # For row=2, col=3 (ix=3, iy=2), (3+2)%2=1 picks B.Cu; pre-register In2.Cu so it must match In2.Cu instead!
            router.bga_escape_anchors["SIG_INNER"].append(("In2.Cu", router.origin_x + 40.0, router.origin_y + 25.0))
            fanout_bga_packages(router, enable_vip=True)
            anchors = router.bga_escape_anchors.get("SIG_INNER") or []
            self.assertGreaterEqual(len(anchors), 2, anchors)
            self.assertEqual(anchors[1][0], "In2.Cu", f"Expected partner layer In2.Cu, got {anchors}")

    def test_in2_corridor_enabled_when_bga_anchors_present(self) -> None:
        from _routing.bga_fanout import _register_bga_escape_anchor

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            _register_bga_escape_anchor(router, "NET_A", "In2.Cu", 120.0, 100.0, dir_xy=(1.0, 0.0))
            # Capture corridor check via _initialize_search with a minimal dummy start/goal candidate on In2.Cu.
            ix, iy = router.snap_x(120.8), router.snap_y(100.0)
            gx, gy = router.snap_x(124.0), router.snap_y(100.0)
            p_x, p_y = router.pt_mm(ix, iy)
            g_x, g_y = router.pt_mm(gx, gy)
            sc = [("In2.Cu", ix, iy, 0.0, False, [(p_x, p_y)], "In2.Cu", (1.0, 0.0), True)]
            gc = [("In2.Cu", gx, gy, 0.0, False, [(g_x, g_y)], "In2.Cu", (1.0, 0.0), True)]
            search, _, _ = router._initialize_search(
                sc, gc, ["F.Cu", "In2.Cu", "B.Cu"], None, "NET_B", "signal", 0.2, True, g_x, g_y, None, 1.0, 0.1,
            )
            in2_li = search.allowed_layers_t.index("In2.Cu")
            self.assertTrue(search.corr_on_by_li[in2_li], "In2.Cu corridor check should be enabled when bga_escape_anchors is non-empty")

    def test_pathfinder_protects_length_group_nets_from_non_lg_failures(self) -> None:
        from _routing.astar import _select_pathfinder_victims

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            for nm in ("DDR_DQS0_P", "DDR_DQ0", "DDR_A2"):
                router.new_segments.append({
                    "net": nm, "layer": "In2.Cu", "start": (10.0, 10.0), "end": (20.0, 10.0),
                    "width_mm": 0.15, "locked": False, "role": "signal",
                })
            net_cfg = {nm: {} for nm in ("DDR_DQS0_P", "DDR_DQ0", "DDR_A2")}
            aabbs = [(8.0, 8.0, 22.0, 12.0)]
            eps = [(10.0, 10.0)]
            lg_all = {"DDR_DQS0_P", "DDR_DQ0"}
            lg_prio = {"DDR_DQS0_P"}
            v_non_lg = _select_pathfinder_victims(
                router, aabbs, eps, False, {"DDR_A0"}, 8, False, {}, net_cfg,
                lg_nets=lg_all, lg_prio_nets=lg_prio, any_lg_failed=False, any_lg_prio_failed=False,
            )
            self.assertEqual(v_non_lg, [("net", "DDR_A2")])
            v_lg = _select_pathfinder_victims(
                router, aabbs, eps, False, {"DDR_DQ1"}, 8, False, {}, net_cfg,
                lg_nets=lg_all, lg_prio_nets=lg_prio, any_lg_failed=True, any_lg_prio_failed=False,
            )
            self.assertIn(("net", "DDR_DQ0"), v_lg)
            self.assertNotIn(("net", "DDR_DQS0_P"), v_lg)
            v_prio = _select_pathfinder_victims(
                router, aabbs, eps, False, {"DDR_DQS0_N"}, 8, False, {}, net_cfg,
                lg_nets=lg_all, lg_prio_nets=lg_prio, any_lg_failed=True, any_lg_prio_failed=True,
            )
            self.assertIn(("net", "DDR_DQS0_P"), v_prio)

    def test_lg_channel_spacing_penalty_spreads_open_channel_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.contract = {"length_groups": [{"name": "B0", "reference_net": "DDR_DQS0_P", "members": ["DDR_DQ0"]}]}
            router._lg_all_nets = {"DDR_DQS0_P", "DDR_DQ0"}
            router._lg_prio_nets = {"DDR_DQS0_P"}
            router.bga_bboxes.append((145.0, 90.0, 160.0, 105.0))
            seg = ("DDR_DQS0_P", 118.0, 96.0, 145.0, 96.0, 0.075)
            router.segs["In2.Cu"].append(seg)
            router._index_seg("In2.Cu", seg)
            self.assertEqual(router._lg_channel_spacing_penalty("DDR_DQ0", "In2.Cu", 144.0, 96.4), 0.0)
            self.assertGreater(router._lg_channel_spacing_penalty("DDR_DQ0", "In2.Cu", 132.0, 96.4), 0.15)
            self.assertEqual(router._lg_channel_spacing_penalty("DDR_DQ0", "In2.Cu", 132.0, 97.4), 0.0)
            self.assertEqual(router._lg_channel_spacing_penalty("OTHER_NET", "In2.Cu", 132.0, 96.4), 0.0)

    def test_tighten_octilinear_path_respects_bga_corridor_ray(self) -> None:
        from _routing.bga_fanout import _register_bga_escape_anchor

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            _register_bga_escape_anchor(router, "NET_A", "B.Cu", 118.6, 96.4, dir_xy=(1.0, 0.0))
            pts = [(124.0, 94.8), (121.4, 94.8), (121.4, 97.2), (118.6, 97.2)]
            tight = router._tighten_octilinear_path("NET_B", "B.Cu", pts, 0.075, set())
            self.assertLessEqual(router._polyline_soft_penalty("NET_B", "B.Cu", tight), 1e-3)

    def test_augment_mst_islands_preserves_bga_fanned_on_vip_pad(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            vip_pad = {
                "ref": "U1", "pnum": "L8", "ptype": "smd", "layers": ["F.Cu"], "net": "+1V8",
                "x_mm": 153.0, "y_mm": 100.4, "x": 153.0, "y": 100.4, "hw": 0.175, "hh": 0.175,
            }
            ext_pad = {
                "ref": "C28", "pnum": "1", "ptype": "smd", "layers": ["F.Cu"], "net": "+1V8",
                "x_mm": 158.5, "y_mm": 110.7, "x": 158.5, "y": 110.7, "hw": 0.4, "hh": 0.4,
            }
            router.bga_fanned_pad_ids.add(id(vip_pad))
            router._index_via("+1V8", 153.0, 100.4, 0.175, layers=list(router.layers))
            router.bga_escape_anchors["+1V8"].append(("In2.Cu", 161.4, 96.8))
            aug = router._augment_mst_islands("+1V8", [vip_pad, ext_pad], [[vip_pad], [ext_pad]])
            upgraded = [n for isl in aug for n in isl if n.get("ref") == "U1" and n.get("pnum") == "L8"]
            self.assertEqual(len(upgraded), 1)
            self.assertEqual(upgraded[0]["ptype"], "thru_hole")
            self.assertTrue(upgraded[0].get("_bga_fanned"))

    def test_lg_inner_ring_first_and_ring1_pad_layer_fallback(self) -> None:
        from unittest import mock
        from _routing import bga_fanout as bf

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.contract = {"length_groups": [{"name": "B0", "reference_net": "DDR_DQS0_P", "members": ["DDR_DQ0", "DDR_DQ1"]}]}
            r1_pad = {"ref": "U2", "pnum": "F8", "ptype": "smd", "layers": ["F.Cu"], "net": "DDR_DQ0", "x": 115.4, "y": 96.0, "hw": 0.175, "hh": 0.175}
            r2_pad = {"ref": "U2", "pnum": "H7", "ptype": "smd", "layers": ["F.Cu"], "net": "DDR_DQ1", "x": 114.6, "y": 97.6, "hw": 0.175, "hh": 0.175}
            router.net_pads["DDR_DQ0"] = [r1_pad, {"ref": "U1", "pnum": "A1", "x": 145.0, "y": 96.0}]
            router.net_pads["DDR_DQ1"] = [r2_pad, {"ref": "U1", "pnum": "A2", "x": 145.0, "y": 97.6}]
            pkg = {
                "ref": "U2", "pitch_mm": 0.8, "pad_layer": "F.Cu",
                "bbox": (108.28, 90.28, 117.72, 105.72), "grid_bounds": None,
                "cx": 113.0, "cy": 98.0, "nx": 6, "ny": 16,
                "balls": [
                    {"pad": r1_pad, "net": "DDR_DQ0", "ring_idx": 1, "ix": 4, "iy": 5, "is_power": False, "is_diff": False, "is_hs": True},
                    {"pad": r2_pad, "net": "DDR_DQ1", "ring_idx": 2, "ix": 3, "iy": 7, "is_power": False, "is_diff": False, "is_hs": True},
                ],
            }
            calls: list[tuple[str, str]] = []

            def _fake_escape(_r, net, ly, *_a, **_kw):
                calls.append((net, ly))
                return ly == "F.Cu" if net == "DDR_DQ0" else True

            stats = {"signal_vias": 0, "vip_vias": 0, "escaped_inner_signals": 0}
            with mock.patch.object(bf, "_try_place_ball_via", side_effect=lambda _r, b, *_a, **_kw: (b["pad"]["x"], b["pad"]["y"], True)), \
                 mock.patch.object(bf, "_route_inner_escape_stub", side_effect=_fake_escape):
                bf._fanout_single_bga_signals(router, pkg, True, stats, ["In2.Cu", "B.Cu"], set(), [])
            self.assertEqual(calls[0][0], "DDR_DQ1")
            self.assertEqual([ly for n, ly in calls if n == "DDR_DQ0"], ["B.Cu", "In2.Cu", "F.Cu"])
            self.assertEqual(stats["escaped_inner_signals"], 2)

    def test_route_net_mst_uses_strict_first_pass_for_logic_lg_net(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router._lg_all_nets = {"DDR_DQ0"}
            router.net_pads["DDR_DQ0"] = [
                {"ref": "U1", "pnum": "A1", "ptype": "smd", "layers": ["F.Cu"], "net": "DDR_DQ0", "x": 10.0, "y": 10.0, "hw": 0.15, "hh": 0.15},
                {"ref": "U2", "pnum": "A1", "ptype": "smd", "layers": ["F.Cu"], "net": "DDR_DQ0", "x": 30.0, "y": 10.0, "hw": 0.15, "hh": 0.15},
            ]
            seen: list[bool] = []

            def _fake_astar(*_a, **kw):
                seen.append(bool(kw.get("strict_angles")))
                return True

            with mock.patch.object(router, "astar_route", side_effect=_fake_astar):
                ok = router.route_net_mst("DDR_DQ0", 0.15, ["F.Cu", "In2.Cu", "B.Cu"])
            self.assertTrue(ok)
            self.assertEqual(seen, [True])

    def test_iter15_bga_via_corridor_and_lg_spacing_guards(self) -> None:
        from unittest import mock
        from _routing.bga_fanout import _register_bga_escape_anchor

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.via_size = 0.35
            router.via_radius = 0.175
            _register_bga_escape_anchor(router, "DDR_CS_N", "In2.Cu", 144.6, 97.6, dir_xy=(-1.0, 0.0))
            with (
                mock.patch.object(router, "req_clearance", return_value=0.15),
                mock.patch.object(router, "net_track_width", return_value=0.15),
            ):
                # Exact 0.40 mm boundary (0.175 + 0.15 + 0.075 = 0.400) must be blocked by the +0.015 margin.
                self.assertTrue(router._via_hits_fp_corridor("DDR_DQ6", 143.6, 97.2))
                self.assertFalse(router._via_hits_fp_corridor("DDR_DQ6", 143.6, 97.0))
                placed = router.place_gnd_stitch_near(143.6, 97.2)
                self.assertIsNotNone(placed)
                gx, gy = placed
                self.assertFalse(router._via_hits_fp_corridor(router.primary_gnd_net, gx, gy))

            router._lg_all_nets = {"DDR_DQ0", "DDR_DQ1"}
            router.bga_bboxes = [(144.0, 100.0, 154.0, 110.0)]
            seg_open = ("DDR_DQ0", 134.0, 90.0, 154.0, 90.0, 0.075)
            seg_near_bga = ("DDR_DQ0", 134.0, 104.0, 144.0, 104.0, 0.075)
            router.segs["In2.Cu"].extend((seg_open, seg_near_bga))
            router._index_seg("In2.Cu", seg_open)
            router._index_seg("In2.Cu", seg_near_bga)
            pen_open = router._lg_channel_spacing_penalty("DDR_DQ1", "In2.Cu", 144.0, 90.0)
            self.assertGreater(pen_open, 0.0)
            self.assertLessEqual(pen_open, 0.45)
            self.assertLess(pen_open * 22.0, 2.0 * (float(router.hparams.via_cost) + 4.5))
            self.assertEqual(router._lg_channel_spacing_penalty("DDR_DQ1", "In2.Cu", 140.5, 104.0), 0.0)

            s_in2 = [("In2.Cu", 10, 10, 0.0, False, [(126.0, 82.0)], "In2.Cu", (1.0, 0.0), True)]
            g_in2 = [("In2.Cu", 20, 10, 0.0, False, [(128.0, 82.0)], "In2.Cu", (1.0, 0.0), True)]
            g_bcu = [("B.Cu", 20, 10, 0.0, False, [(128.0, 82.0)], "B.Cu", (1.0, 0.0), True)]
            search_same, _, _ = router._initialize_search(
                s_in2, g_in2, ["F.Cu", "In2.Cu", "B.Cu"], None, "DDR_DQ1", "signal", 0.15, True,
                128.0, 82.0, "In2.Cu", 1.1, 0.075,
            )
            self.assertTrue(search_same.same_layer_lg)
            search_diff, _, _ = router._initialize_search(
                s_in2, g_bcu, ["F.Cu", "In2.Cu", "B.Cu"], None, "DDR_DQ1", "signal", 0.15, True,
                128.0, 82.0, "In2.Cu", 1.1, 0.075,
            )
            self.assertFalse(search_diff.same_layer_lg)

            goal_pad = {
                "ref": "U1", "pnum": "A1", "ptype": "smd", "layers": ["In2.Cu"], "net": "DDR_A7",
                "x": 144.5, "y": 97.2, "hw": 0.15, "hh": 0.15, "is_bga_escape": True,
            }
            ga = (144.5, 97.2)
            goal_cands: list[tuple] = []
            router._add_goal_candidates(
                [(ga, 0.0, True, [ga])], False, {}, "In2.Cu", "DDR_A7", 0.075,
                lambda _p, _x, _y: 0.0, goal_pad, "In2.Cu", 0.075, 0.15, 0.10,
                lambda *_a: (True, 0.0), 0.15, lambda *_a: 0.0, goal_cands, lambda *_a: True,
            )
            pts_mm = {router.pt_mm(t[1], t[2]) for t in goal_cands}
            self.assertIn((144.4, 97.2), pts_mm)
            self.assertIn((144.6, 97.2), pts_mm)
            self.assertTrue(all(t[3] <= 0.25 + 1e-6 for t in goal_cands))

    def test_bga_river_sort_innermost_and_dense_bga_y(self) -> None:
        from _routing.astar import _classify_routing_tiers

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.bga_bboxes = [(144.0, 90.0, 154.0, 100.0), (112.0, 90.0, 118.0, 100.0)]  # U1 larger, bga_cy = 95.0
            router.bga_escape_anchors["INNER_NET"] = [("In2.Cu", 144.0, 95.5), ("In2.Cu", 120.0, 95.5)]
            router.bga_escape_anchors["OUTER_BOT"] = [("In2.Cu", 144.0, 99.0), ("In2.Cu", 120.0, 99.0)]
            router.bga_escape_anchors["FCU_B2B"] = [("F.Cu", 145.0, 99.5), ("F.Cu", 118.0, 99.5)]
            router.bga_escape_anchors["BGA_LOCAL"] = [("In2.Cu", 118.0, 99.0)]
            router.net_pads["INNER_NET"] = [
                {"x": 144.0, "y": 95.5, "layers": ["In2.Cu"]},
                {"x": 120.0, "y": 95.5, "layers": ["In2.Cu"]},
            ]
            router.net_pads["OUTER_BOT"] = [
                {"x": 144.0, "y": 99.0, "layers": ["In2.Cu"]},
                {"x": 120.0, "y": 99.0, "layers": ["In2.Cu"]},
            ]
            router.net_pads["FCU_B2B"] = [
                {"x": 145.0, "y": 99.5, "layers": ["F.Cu"]},
                {"x": 118.0, "y": 99.5, "layers": ["F.Cu"]},
            ]
            router.net_pads["BGA_LOCAL"] = [
                {"x": 118.0, "y": 99.0, "layers": ["In2.Cu"]},
                {"x": 124.0, "y": 105.0, "layers": ["F.Cu"]},
            ]
            router.contract = {"length_groups": [{"name": "G", "reference_net": "DDR_DQ7", "members": ["DDR_DQ6"]}]}
            # DQ7 has higher U1 y (96.8 > 96.4) even though DQ6 has higher U2 y (98.8 > 98.0) -> DQ7 first!
            router.bga_escape_anchors["DDR_DQ7"] = [("In2.Cu", 144.6, 96.8), ("In2.Cu", 118.6, 98.0)]
            router.bga_escape_anchors["DDR_DQ6"] = [("In2.Cu", 144.2, 96.4), ("In2.Cu", 118.6, 98.8)]
            router.net_pads["DDR_DQ7"] = [{"x": 144.6, "y": 96.8}, {"x": 118.6, "y": 98.0}]
            router.net_pads["DDR_DQ6"] = [{"x": 144.2, "y": 96.4}, {"x": 118.6, "y": 98.8}]
            _, spi, low_speed, _, _, _, _ = _classify_routing_tiers(
                ["INNER_NET", "OUTER_BOT", "FCU_B2B", "BGA_LOCAL", "DDR_DQ6", "DDR_DQ7"], router, router.rules
            )
            self.assertEqual(low_speed, ["FCU_B2B", "BGA_LOCAL", "INNER_NET", "OUTER_BOT"])
            self.assertEqual(spi, ["DDR_DQ7", "DDR_DQ6"])

    def test_ring1_prefers_partner_pad_layer(self) -> None:
        from unittest import mock
        from _routing import bga_fanout

        with tempfile.TemporaryDirectory() as td:
            _, router, _ = _build_bga_router(Path(td), rows=6, cols=6, pitch=0.8, ball_d=0.35, layers=6)
            router.fp_info["U1"] = {"pad_count": 225}
            router.fp_info["R20"] = {"pad_count": 2}
            pad_match = {"ref": "U2", "pnum": "B2", "net": "SIG_MATCH", "x": 141.0, "y": 91.0, "ptype": "smd", "layers": ["F.Cu"]}
            pad_fb = {"ref": "U2", "pnum": "B3", "net": "SIG_FB", "x": 141.0, "y": 92.6, "ptype": "smd", "layers": ["F.Cu"]}
            pad_local = {"ref": "U2", "pnum": "B4", "net": "SIG_LOCAL", "x": 141.0, "y": 94.2, "ptype": "smd", "layers": ["F.Cu"]}
            router.net_pads["SIG_MATCH"] = [pad_match, {"ref": "U1", "pnum": "A1", "net": "SIG_MATCH", "x": 160.0, "y": 91.0, "ptype": "smd", "layers": ["F.Cu"]}]
            router.net_pads["SIG_FB"] = [pad_fb, {"ref": "U1", "pnum": "A2", "net": "SIG_FB", "x": 160.0, "y": 92.6, "ptype": "smd", "layers": ["F.Cu"]}]
            router.net_pads["SIG_LOCAL"] = [pad_local, {"ref": "R20", "pnum": "1", "net": "SIG_LOCAL", "x": 150.0, "y": 94.2, "ptype": "smd", "layers": ["F.Cu"]}]
            router.bga_escape_anchors["SIG_MATCH"] = [("F.Cu", 159.0, 91.0)]
            pkg = {
                "ref": "U2", "cx": 142.6, "cy": 92.6, "nx": 6, "ny": 6, "pitch_mm": 0.8, "pad_layer": "F.Cu",
                "bbox": (140.0, 90.0, 145.2, 95.2),
                "balls": [
                    {"pad": pad_match, "net": "SIG_MATCH", "ix": 1, "iy": 1, "ring_idx": 1, "is_diff": False, "is_power": False, "is_hs": False},
                    {"pad": pad_fb, "net": "SIG_FB", "ix": 1, "iy": 3, "ring_idx": 1, "is_diff": False, "is_power": False, "is_hs": False},
                    {"pad": pad_local, "net": "SIG_LOCAL", "ix": 1, "iy": 4, "ring_idx": 1, "is_diff": False, "is_power": False, "is_hs": False},
                ],
            }
            seen: dict[str, list[str]] = {}

            def _fake_stub(_r, net, try_ly, *_a, **_kw):
                seen.setdefault(net, []).append(try_ly)
                return False

            stats = {"escaped_inner_signals": 0, "signal_vias": 0, "vip_vias": 0}
            with (
                mock.patch.object(bga_fanout, "_try_place_ball_via", side_effect=[
                    (141.0, 91.0, True), (141.0, 92.6, True), (141.0, 94.2, True),
                ]),
                mock.patch.object(bga_fanout, "_route_inner_escape_stub", side_effect=_fake_stub),
            ):
                bga_fanout._fanout_single_bga_signals(router, pkg, True, stats, ["In2.Cu", "B.Cu"], set(), [])
            self.assertEqual(seen["SIG_MATCH"][0], "F.Cu")
            self.assertEqual(seen["SIG_LOCAL"][-1], "F.Cu")
            self.assertNotEqual(seen["SIG_LOCAL"][0], "F.Cu")
            self.assertEqual(seen["SIG_FB"][-1], "F.Cu")
            self.assertNotEqual(seen["SIG_FB"][0], "F.Cu")


if __name__ == "__main__":
    unittest.main()


