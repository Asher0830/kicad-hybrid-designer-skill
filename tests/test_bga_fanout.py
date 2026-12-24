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


if __name__ == "__main__":
    unittest.main()
