"""Unit tests for v0.7.0 Phase 7B-2: courtyard stub_mode fix and ordered diff-pair bundle routing."""

from __future__ import annotations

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
from _routing.common import RoutingRules  # noqa: E402
from _routing.fine_pitch import detect_diff_pair_bundles  # noqa: E402
from _scaffold import validate_and_normalize_contract  # noqa: E402
from _scaffold.generators import build_kicad_pcb  # noqa: E402
from _sexp import dump_sexp  # noqa: E402

DRU_PATH = ROOT / "resources" / "high_speed_4layer.kicad_dru"


def _make_fp_mod(name: str, pads: list[tuple[str, float, float, float, float]], cy: tuple[float, float, float, float]) -> str:
    lines = [
        f'(footprint "{name}"',
        '  (layer "F.Cu")',
        '  (property "Reference" "J" (at 0 -8 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))',
        '  (property "Value" "FP" (at 0 8 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
    ]
    for num, x, y, w, h in pads:
        lines.append(f'  (pad "{num}" smd rect (at {x:.4f} {y:.4f}) (size {w:.3f} {h:.3f}) (layers "F.Cu" "F.Mask" "F.Paste"))')
    x0, y0, x1, y1 = cy
    lines.append(f'  (fp_rect (start {x0:.3f} {y0:.3f}) (end {x1:.3f} {y1:.3f}) (stroke (width 0.05)) (layer "F.CrtYd"))')
    lines.append(")")
    return "\n".join(lines) + "\n"


class TestFinePitchCourtyardAndBundles(unittest.TestCase):
    def test_courtyard_allows_tight_clearance_without_stub_mode_and_restores_3w_outside(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pretty = tmp / "FPTest.pretty"
            pretty.mkdir()
            # 0.5 mm pitch linear connector pads inside courtyard [-2, -4, 2, 4]
            pads = [(str(i + 1), 0.0, -1.5 + i * 0.5, 1.2, 0.25) for i in range(6)]
            (pretty / "Conn05.kicad_mod").write_text(_make_fp_mod("Conn05", pads, (-2.0, -4.0, 2.0, 4.0)), encoding="utf-8")

            raw = {
                "schema_version": "2.0",
                "project": "cy_test",
                "board": {"width_mm": 50.0, "height_mm": 40.0, "origin_mm": [0.0, 0.0], "layers": 4},
                "components": [
                    {
                        "ref": "J1",
                        "value": "CON",
                        "lib_id": "Connector:CON",
                        "footprint": "FPTest:Conn05",
                        "x_mm": 10.0,
                        "y_mm": 20.0,
                        "locked": True,
                        "pins": {"1": "CLK_A", "2": "CLK_B", "3": "GND", "4": "SIG_C", "5": "SIG_D", "6": "GND"},
                    }
                ],
                "netclasses": {"HS_CLK": ["CLK_A", "CLK_B"]},
                "routes": [],
            }
            contract = validate_and_normalize_contract(raw)
            pcb_root = build_kicad_pcb(contract, footprint_dirs=[pretty], no_kicad_lib=False)
            pcb_path = tmp / "cy_test.kicad_pcb"
            pcb_path.write_text(dump_sexp(pcb_root) + "\n", encoding="utf-8")
            rules = RoutingRules.from_sources(pcb_path, dru_path=DRU_PATH, contract=contract)
            router = BoardRouter(pcb_root, rules, contract=contract)

            # Commit CLK_A inside courtyard (y=18.5) AND extending outside courtyard (x=10..30)
            ox, oy = router.origin_x, router.origin_y
            router.commit_polyline("CLK_A", "F.Cu", [(ox + 10.0, oy + 18.5), (ox + 30.0, oy + 18.5)], 0.15, role="hs")
            # Parallel CLK_B spaced 0.40 mm center-to-center (edge gap = 0.25 mm: >= 0.15 mm fanout, < 0.45 mm 3W!)
            self.assertTrue(
                router.seg_ok("CLK_B", "F.Cu", ox + 9.0, oy + 18.9, ox + 11.0, oy + 18.9, 0.075, stub_mode=False),
                "Inside courtyard, stub_mode=False must permit Fine-Pitch Pad Fanout Clearance (0.15 mm)",
            )
            self.assertFalse(
                router.seg_ok("CLK_B", "F.Cu", ox + 20.0, oy + 18.9, ox + 25.0, oy + 18.9, 0.075, stub_mode=False),
                "Outside courtyard, full 3W clearance (0.45 mm) must be enforced!",
            )
            self.assertTrue(
                router.point_ok("CLK_B", "F.Cu", ox + 10.0, oy + 18.9, 0.075, is_via=False, stub_mode=False),
                "point_ok inside courtyard must allow tight clearance without stub_mode",
            )
            self.assertFalse(
                router.point_ok("CLK_B", "F.Cu", ox + 22.0, oy + 18.9, 0.075, is_via=False, stub_mode=False),
                "point_ok outside courtyard must enforce full 3W clearance",
            )

    def test_ordered_tmds_bundle_routes_without_crossings_and_tight_skew(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pretty = tmp / "Bundle.pretty"
            pretty.mkdir()
            # 4 TMDS pairs ordered top-to-bottom on J2 (pitch 0.5 mm) and matching order on U1 (pitch 1.0 mm)
            j_pads = []
            u_pads = []
            pair_names = ("TMDS_CLK", "TMDS_D0", "TMDS_D1", "TMDS_D2")
            j_pins = {}
            u_pins = {}
            for i, base in enumerate(pair_names):
                yj = -3.0 + i * 2.0
                yu = -3.5 + i * 2.3
                j_pads.append((f"{2*i+1}", 0.0, yj, 1.0, 0.3))
                j_pads.append((f"{2*i+2}", 0.0, yj + 0.5, 1.0, 0.3))
                u_pads.append((f"A{i+1}", 0.0, yu, 0.4, 0.4))
                u_pads.append((f"B{i+1}", 0.0, yu + 0.9, 0.4, 0.4))
                j_pins[f"{2*i+1}"] = f"{base}_P"
                j_pins[f"{2*i+2}"] = f"{base}_N"
                u_pins[f"A{i+1}"] = f"{base}_P"
                u_pins[f"B{i+1}"] = f"{base}_N"
            (pretty / "HDMI_Test.kicad_mod").write_text(_make_fp_mod("HDMI_Test", j_pads, (-1.5, -4.5, 1.5, 4.5)), encoding="utf-8")
            (pretty / "U_Test.kicad_mod").write_text(_make_fp_mod("U_Test", u_pads, (-1.5, -5.0, 1.5, 5.0)), encoding="utf-8")

            all_tmds = [f"{b}_{s}" for b in pair_names for s in ("P", "N")]
            raw = {
                "schema_version": "2.0",
                "project": "tmds_bundle",
                "board": {"width_mm": 60.0, "height_mm": 40.0, "origin_mm": [0.0, 0.0], "layers": 6},
                "components": [
                    {
                        "ref": "J2", "value": "HDMI", "lib_id": "Connector:HDMI",
                        "footprint": "Bundle:HDMI_Test", "x_mm": 12.0, "y_mm": 20.0, "locked": True, "pins": j_pins,
                    },
                    {
                        "ref": "U1", "value": "FPGA", "lib_id": "Custom:FPGA",
                        "footprint": "Bundle:U_Test", "x_mm": 42.0, "y_mm": 20.0, "locked": True, "pins": u_pins,
                    },
                ],
                "netclasses": {"TMDS_DIFF": all_tmds},
                "routing": {"strategy": "astar", "via": {"size_mm": 0.45, "drill_mm": 0.2}},
            }
            contract = validate_and_normalize_contract(raw)
            pcb_root = build_kicad_pcb(contract, footprint_dirs=[pretty], no_kicad_lib=False)
            pcb_path = tmp / "tmds_bundle.kicad_pcb"
            pcb_path.write_text(dump_sexp(pcb_root) + "\n", encoding="utf-8")
            rules = RoutingRules.from_sources(pcb_path, dru_path=DRU_PATH, contract=contract)
            router = BoardRouter(pcb_root, rules, contract=contract)
            bundles = detect_diff_pair_bundles(router)
            self.assertEqual(len(bundles), 1)
            self.assertEqual([p["base"] for p in bundles[0]["pairs"]], list(pair_names))

            rep = route_pcb_astar(pcb_root, rules, contract=contract, forbid_diff_vias=True)
            self.assertEqual(rep["failed_connections"], [], rep["failed_connections"])
            self.assertEqual(check_pcb_connectivity(pcb_root)["same_layer_shorts"], [])
            for dr in rep["diff_pairs"]:
                self.assertLessEqual(abs(dr["skew_mm"]), 0.15 + 1e-4, dr)

    def test_stepped_courtyard_corner_notch_enforces_full_3w_clearance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pretty = tmp / "Stepped.pretty"
            pretty.mkdir()
            # 12-segment cross-shaped F.CrtYd loop: body [-3,-3]..[3,3], horizontal wings [-5,-2]..[5,2]
            verts = [
                (-3.0, -3.0), (3.0, -3.0), (3.0, -2.0), (5.0, -2.0),
                (5.0, 2.0), (3.0, 2.0), (3.0, 3.0), (-3.0, 3.0),
                (-3.0, 2.0), (-5.0, 2.0), (-5.0, -2.0), (-3.0, -2.0),
            ]
            lines = [
                '(footprint "CrossCy"',
                '  (layer "F.Cu")',
                '  (property "Reference" "U" (at 0 -5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))',
                '  (property "Value" "IC" (at 0 5 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))',
                '  (pad "1" smd rect (at -4.0 0.0) (size 1.0 0.4) (layers "F.Cu" "F.Mask" "F.Paste"))',
                '  (pad "2" smd rect (at 4.0 0.0) (size 1.0 0.4) (layers "F.Cu" "F.Mask" "F.Paste"))',
            ]
            for i in range(len(verts)):
                x0, y0 = verts[i]
                x1, y1 = verts[(i + 1) % len(verts)]
                lines.append(
                    f'  (fp_line (start {x0:.3f} {y0:.3f}) (end {x1:.3f} {y1:.3f}) (stroke (width 0.05) (type solid)) (layer "F.CrtYd"))'
                )
            lines.append(")")
            (pretty / "CrossCy.kicad_mod").write_text("\n".join(lines) + "\n", encoding="utf-8")

            raw = {
                "schema_version": "2.0",
                "project": "stepped_cy",
                "board": {"width_mm": 40.0, "height_mm": 40.0, "origin_mm": [0.0, 0.0], "layers": 4},
                "components": [
                    {
                        "ref": "U1", "value": "IC", "lib_id": "Custom:IC",
                        "footprint": "Stepped:CrossCy", "x_mm": 20.0, "y_mm": 20.0, "locked": True,
                        "pins": {"1": "CLK_A", "2": "CLK_B"},
                    }
                ],
                "netclasses": {"HS_CLK": ["CLK_A", "CLK_B"]},
                "routes": [],
            }
            contract = validate_and_normalize_contract(raw)
            pcb_root = build_kicad_pcb(contract, footprint_dirs=[pretty], no_kicad_lib=False)
            pcb_path = tmp / "stepped_cy.kicad_pcb"
            pcb_path.write_text(dump_sexp(pcb_root) + "\n", encoding="utf-8")
            rules = RoutingRules.from_sources(pcb_path, dru_path=DRU_PATH, contract=contract)
            router = BoardRouter(pcb_root, rules, contract=contract)
            ox, oy = router.origin_x, router.origin_y

            # Reference trace CLK_A inside wing (y=0.0) and in corner cutout (y=2.5, inside AABB [-5,-3]..[5,3] but outside polygon!)
            router.commit_polyline("CLK_A", "F.Cu", [(ox + 23.2, oy + 20.0), (ox + 24.8, oy + 20.0)], 0.15, role="hs")
            router.commit_polyline("CLK_A", "F.Cu", [(ox + 23.2, oy + 22.5), (ox + 24.8, oy + 22.5)], 0.15, role="hs")
            # Inside horizontal wing (center-to-center 0.40 mm -> edge gap 0.25 mm >= 0.15 mm fanout)
            self.assertTrue(
                router.seg_ok("CLK_B", "F.Cu", ox + 23.3, oy + 20.4, ox + 24.7, oy + 20.4, 0.075, stub_mode=False),
                "Inside stepped courtyard wing, fanout clearance (0.15 mm) must be permitted",
            )
            self.assertTrue(
                router.point_ok("CLK_B", "F.Cu", ox + 24.0, oy + 20.4, 0.075, is_via=False, stub_mode=False),
                "point_ok inside stepped courtyard wing must relax clearance",
            )
            # In empty corner cutout (x=23.3..24.7, y=22.9 -> edge gap 0.25 mm < 0.45 mm 3W!)
            self.assertFalse(
                router.seg_ok("CLK_B", "F.Cu", ox + 23.3, oy + 22.9, ox + 24.7, oy + 22.9, 0.075, stub_mode=False),
                "In stepped courtyard corner cutout, full 3W clearance (0.45 mm) must be enforced!",
            )
            self.assertFalse(
                router.point_ok("CLK_B", "F.Cu", ox + 24.0, oy + 22.9, 0.075, is_via=False, stub_mode=False),
                "point_ok in stepped courtyard corner cutout must enforce full 3W clearance",
            )


if __name__ == "__main__":
    unittest.main()
