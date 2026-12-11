#!/usr/bin/env python3
"""v0.3.0 Step 1 tests: Module 4 (KiCad 10 native headers/centering/schematic/silkscreen) + Module 1 (Placement)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _kicad_env  # noqa: E402
import _sexp  # noqa: E402
import optimize_placement as op  # noqa: E402
import scaffold_kicad as sk  # noqa: E402


class TestStep1Module4ScaffoldAndKiCad10(unittest.TestCase):
    def test_kicad_format_profile_versions_and_tenting(self) -> None:
        p10 = _kicad_env.kicad_format_profile(10)
        self.assertEqual(p10["pcb_version"], 20260206)
        self.assertEqual(p10["sch_version"], 20260306)
        self.assertEqual(p10["generator_version"], "10.0")
        self.assertEqual(p10["tenting_style"], "k10")

        p9 = _kicad_env.kicad_format_profile(9)
        self.assertEqual(p9["pcb_version"], 20241229)
        self.assertEqual(p9["sch_version"], 20250114)
        self.assertEqual(p9["tenting_style"], "k9")

        p8 = _kicad_env.kicad_format_profile(8)
        self.assertEqual(p8["pcb_version"], 20240108)
        self.assertEqual(p8["sch_version"], 20231120)
        self.assertEqual(p8["tenting_style"], "none")

    def test_center_on_sheet_idempotent_and_auto_a3_upgrade(self) -> None:
        raw = {
            "project": "centered_board",
            "board": {"width_mm": 80.0, "height_mm": 60.0, "layers": 4},
            "components": [
                {"ref": "U1", "value": "MCU", "footprint": "Package_QFP:LQFP-32_7x7mm_P0.8mm", "x_mm": 40.0, "y_mm": 30.0, "pins": {"1": "+3V3", "2": "GND"}},
            ],
            "mounting_holes": [{"ref": "H1", "x_mm": 4.0, "y_mm": 4.0}],
            "keepouts": [{"name": "RF_KO", "x1_mm": 60.0, "y1_mm": 0.0, "x2_mm": 80.0, "y2_mm": 15.0}],
            "pours": [{"net": "GND", "layer": "In1.Cu"}],
            "routes": [{"net": "+3V3", "layer": "F.Cu", "points_mm": [[10.0, 10.0], [20.0, 10.0]], "vias": [[20.0, 10.0]]}],
        }
        norm1 = sk.validate_and_normalize_contract(raw)
        ox, oy = norm1["board"]["origin_mm"]
        self.assertEqual(norm1["board"]["paper"], "A4")
        self.assertAlmostEqual(ox, 108.0)
        self.assertAlmostEqual(oy, 75.0)
        self.assertAlmostEqual(norm1["components"][0]["x_mm"], ox + 40.0)
        self.assertAlmostEqual(norm1["components"][0]["y_mm"], oy + 30.0)
        self.assertAlmostEqual(norm1["mounting_holes"][0]["x_mm"], ox + 4.0)
        self.assertAlmostEqual(norm1["keepouts"][0]["points_mm"][0][0], ox + 60.0)
        self.assertAlmostEqual(norm1["pours"][0]["points_mm"][0][0], ox)
        self.assertAlmostEqual(norm1["routes"][0]["points_mm"][0][0], ox + 10.0)
        self.assertAlmostEqual(norm1["routes"][0]["vias"][0]["x_mm"], ox + 20.0)

        # Strictly idempotent: normalizing an already-normalized contract must NOT double-shift!
        norm2 = sk.validate_and_normalize_contract(norm1)
        self.assertEqual(norm2["board"]["origin_mm"], norm1["board"]["origin_mm"])
        self.assertEqual(norm2["components"][0]["x_mm"], norm1["components"][0]["x_mm"])
        self.assertEqual(norm2["pours"][0]["points_mm"], norm1["pours"][0]["points_mm"])
        self.assertEqual(norm2["routes"][0]["points_mm"], norm1["routes"][0]["points_mm"])

        # Large board automatically upgrades sheet to A3
        big = {
            "project": "big_board",
            "board": {"width_mm": 270.0, "height_mm": 180.0, "layers": 2},
            "components": [],
        }
        norm_big = sk.validate_and_normalize_contract(big)
        self.assertEqual(norm_big["board"]["paper"], "A3")
        self.assertGreaterEqual(norm_big["board"]["origin_mm"][1], 35.0)

        # Opting out via center_on_sheet=False preserves [0, 0]
        raw_no_center = {**raw, "board": {**raw["board"], "center_on_sheet": False}}
        norm_nc = sk.validate_and_normalize_contract(raw_no_center)
        self.assertEqual(norm_nc["board"]["origin_mm"], [0.0, 0.0])
        self.assertEqual(norm_nc["components"][0]["x_mm"], 40.0)

    def test_pcb_silkscreen_hides_value_scales_ref_and_adds_tenting(self) -> None:
        raw = {
            "project": "silk_test",
            "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 4},
            "components": [
                {"ref": "R1", "value": "10k_0603_LongName", "footprint": "Resistor_SMD:R_0603_1608Metric", "x_mm": 20.0, "y_mm": 20.0, "pins": {"1": "+3V3", "2": "GND"}},
            ],
        }
        norm = sk.validate_and_normalize_contract(raw)
        pcb_ast = sk.build_kicad_pcb(norm, no_kicad_lib=True)
        setup = _sexp.find_sub(pcb_ast, "setup")
        self.assertIsNotNone(setup)
        self.assertEqual(_sexp.find_sub(setup, "allow_soldermask_bridges_in_footprints"), ["allow_soldermask_bridges_in_footprints", "no"])
        fmt = _kicad_env.kicad_format_profile()
        if fmt["tenting_style"] == "k10":
            self.assertEqual(_sexp.find_sub(setup, "tenting"), ["tenting", ["front", "yes"], ["back", "yes"]])

        fps = _sexp.find_all_sub(pcb_ast, "footprint")
        self.assertEqual(len(fps), 1)
        props = {str(p[1]): p for p in _sexp.find_all_sub(fps[0], "property")}
        self.assertEqual(_sexp.find_sub(props["Value"], "hide"), ["hide", "yes"])
        ref_font = _sexp.find_sub(_sexp.find_sub(props["Reference"], "effects"), "font")
        ref_size = _sexp.find_sub(ref_font, "size")
        self.assertIsNotNone(ref_size)
        self.assertAlmostEqual(float(ref_size[1]), 0.8)
        self.assertAlmostEqual(float(ref_size[2]), 0.8)

    def test_center_on_sheet_no_double_shift_on_eco_roundtrip(self) -> None:
        from scripts import sync_eco

        raw = {
            "project": "center_eco_rt",
            "board": {"width_mm": 80.0, "height_mm": 60.0, "layers": 2},
            "components": [
                {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric", "x_mm": 25.0, "y_mm": 20.0, "pins": {"1": "+3V3", "2": "GND"}},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
            out = sk.scaffold_from_contract(spec_path, out_dir=tdir / "proj", no_kicad_lib=True)
            pcb_path = out["pcb"]

            pcb_ast_0 = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            nets_0 = sync_eco.extract_pcb_nets(pcb_ast_0)
            r1_0 = sync_eco.extract_footprint_info(_sexp.find_all_sub(pcb_ast_0, "footprint")[0], nets_0)
            # Centered on A4: ox=108.5, oy=75.0 -> R1 at (133.5, 95.0)
            self.assertAlmostEqual(r1_0["x_mm"], 133.5, delta=0.5)
            self.assertAlmostEqual(r1_0["y_mm"], 95.0, delta=0.5)

            # Reverse ECO -> Forward ECO round-trip must NOT double-shift!
            sync_eco.run_reverse_eco(spec_path, pcb_path, no_backup=True)
            sync_eco.run_forward_eco(spec_path, pcb_path, no_kicad_lib=True, no_backup=True)

            pcb_ast_1 = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            nets_1 = sync_eco.extract_pcb_nets(pcb_ast_1)
            r1_1 = sync_eco.extract_footprint_info(_sexp.find_all_sub(pcb_ast_1, "footprint")[0], nets_1)
            self.assertAlmostEqual(r1_1["x_mm"], r1_0["x_mm"], delta=0.05)
            self.assertAlmostEqual(r1_1["y_mm"], r1_0["y_mm"], delta=0.05)

    def test_schematic_auto_paper_upgrade_and_vertical_2pin_no_overlap(self) -> None:
        # 45 passives + 4 multi-pin ICs should automatically upgrade from A4 to A3 (or larger) so nothing overflows.
        comps = [
            {"ref": f"U{i}", "value": f"IC_{i}", "footprint": "Package_QFP:LQFP-32_7x7mm_P0.8mm", "pins": {str(p): f"N_{i}_{p}" for p in range(1, 17)}}
            for i in range(1, 5)
        ]
        for i in range(1, 46):
            comps.append({"ref": f"R{i}", "value": "10k", "footprint": "Resistor_SMD:R_0603_1608Metric", "pins": {"1": "+3V3", "2": "GND"}})
        raw = {"project": "big_sch", "board": {"width_mm": 80.0, "height_mm": 60.0, "layers": 2}, "components": comps}
        norm = sk.validate_and_normalize_contract(raw)
        sch_ast, _ = sk.build_kicad_sch(norm, no_kicad_lib=True)
        paper = str(_sexp.find_sub(sch_ast, "paper")[1])
        self.assertIn(paper, ("A3", "A2", "A1"))

        # Verify all placed symbols fit inside the chosen sheet dimensions.
        sheet_dims = {"A4": (297.0, 210.0), "A3": (420.0, 297.0), "A2": (594.0, 420.0), "A1": (841.0, 594.0)}
        pw, ph = sheet_dims[paper]
        for sym in _sexp.find_all_sub(sch_ast, "symbol"):
            at = _sexp.find_sub(sym, "at")
            if at is not None:
                sx, sy = _sexp.parse_xy(at)
                self.assertLess(sx, pw - 10.0)
                self.assertLess(sy, ph - 10.0)


class TestStep1Module1PlacementSignalFlow(unittest.TestCase):
    def _build_eth_spi_test_pcb(self, out_dir: Path) -> Path:
        """Create a synthetic 4-layer board with ESP32-like MCU, reversed 24-pin PHY IC, RJ45, termination R, and decaps."""
        # Build a 24-pin QFP PHY where ETH_TX/RX pins are on the LEFT side at rot=0 (so facing RIGHT toward RJ45 requires rot=180!).
        # In build_parametric_footprint_ast for 24-pin QFP:
        #   side 0 (pins 1..6):  left (-x)
        #   side 1 (pins 7..12): bottom (+y)
        #   side 2 (pins 13..18): right (+x)
        #   side 3 (pins 19..24): top (-y)
        # Place U_MCU on LEFT (x=20, locked), J_RJ45 on RIGHT (x=88, locked).
        # Connect U_PHY side 0 (pins 1..4) to ETH (toward RJ45) and side 2 (pins 13..16) to SPI (toward MCU).
        # At rot=0, U_PHY is BACKWARDS (ETH facing left/MCU, SPI facing right/RJ45)!
        # Optimal rotation is rot=180 (ETH facing right/RJ45, SPI facing left/MCU)!
        phy_pins = {
            "1": "ETH_TXP_PHY", "2": "ETH_TXN_PHY", "3": "ETH_RXP_PHY", "4": "ETH_RXN_PHY",
            "5": "+3V3", "6": "GND",
            "7": "GND", "8": "+3V3", "9": "GND", "10": "+3V3", "11": "GND", "12": "+3V3",
            "13": "SPI_SCK", "14": "SPI_MOSI", "15": "SPI_MISO", "16": "SPI_CS",
            "17": "+3V3", "18": "GND",
            "19": "GND", "20": "+3V3", "21": "GND", "22": "+3V3", "23": "GND", "24": "+3V3",
        }
        mcu_pins = {str(i): ("GND" if i % 2 == 0 else "+3V3") for i in range(1, 25)}
        mcu_pins.update({"13": "SPI_SCK", "14": "SPI_MOSI", "15": "SPI_MISO", "16": "SPI_CS"})
        contract = {
            "project": "eth_flow",
            "board": {"width_mm": 100.0, "height_mm": 60.0, "layers": 4, "center_on_sheet": False},
            "netclasses": {
                "ETH_DIFF": ["ETH_TXP_PHY", "ETH_TXN_PHY", "ETH_RXP_PHY", "ETH_RXN_PHY", "ETH_TXP_RJ", "ETH_TXN_RJ"],
                "SPI": ["SPI_SCK", "SPI_MOSI", "SPI_MISO", "SPI_CS"],
                "POWER": ["+3V3", "GND"],
            },
            "components": [
                {"ref": "U_MCU", "value": "ESP32", "footprint": "Package_QFP:LQFP-24_7x7mm_P0.5mm", "x_mm": 20.0, "y_mm": 30.0, "rot_deg": 0.0, "locked": True, "pins": mcu_pins},
                {"ref": "U_PHY", "value": "W5500", "footprint": "Package_QFP:LQFP-24_7x7mm_P0.5mm", "x_mm": 55.0, "y_mm": 30.0, "rot_deg": 0.0, "locked": False, "pins": phy_pins},
                {"ref": "J_RJ45", "value": "RJ45", "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical", "x_mm": 90.0, "y_mm": 30.0, "rot_deg": 0.0, "locked": True, "pins": {"1": "ETH_TXP_RJ", "2": "ETH_TXN_RJ", "3": "ETH_RXP_PHY", "4": "ETH_RXN_PHY"}},
                # Termination resistor deliberately flung behind J_RJ45 (x=96 > 90)!
                {"ref": "R_ETH1", "value": "49.9", "footprint": "Resistor_SMD:R_0603_1608Metric", "x_mm": 96.0, "y_mm": 12.0, "rot_deg": 0.0, "pins": {"1": "ETH_TXP_PHY", "2": "ETH_TXP_RJ"}},
                {"ref": "R_ETH2", "value": "49.9", "footprint": "Resistor_SMD:R_0603_1608Metric", "x_mm": 96.0, "y_mm": 48.0, "rot_deg": 0.0, "pins": {"1": "ETH_TXN_PHY", "2": "ETH_TXN_RJ"}},
                # Decoupling cap deliberately blocking the SPI corridor between U_MCU (20,30) and U_PHY (55,30)
                {"ref": "C_DEC1", "value": "100nF", "footprint": "Capacitor_SMD:C_0603_1608Metric", "x_mm": 37.5, "y_mm": 30.0, "rot_deg": 0.0, "pins": {"1": "+3V3", "2": "GND"}},
            ],
        }
        cpath = out_dir / "eth_flow.json"
        cpath.write_text(json.dumps(contract), encoding="utf-8")
        out = sk.scaffold_from_contract(cpath, out_dir=out_dir, no_kicad_lib=True)
        return out["pcb"]

    def test_incremental_evaluator_exact_parity_with_new_penalties(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = self._build_eth_spi_test_pcb(Path(tmp))
            prob = op.extract_placement_problem(pcb, set())
            self.assertGreaterEqual(len(prob["interposer_constraints"]), 2)
            self.assertGreaterEqual(len(prob["bus_corridors"]), 1)
            self.assertEqual(prob["net_weights"]["ETH_TXP_PHY"], 3.0)
            self.assertEqual(prob["net_weights"]["SPI_SCK"], 2.5)

            state = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
            for mode, weights in op.MODE_WEIGHTS.items():
                ev = op.IncrementalEvaluator(prob, state, weights)
                full = op.evaluate_state(prob, state, weights)
                inc = ev.metrics()
                self.assertAlmostEqual(inc["score"], full["score"], places=6, msg=f"mode={mode} initial mismatch")

                # Mutate U_PHY rotation + R_ETH1 position + C_DEC1 position, check parity, then rollback
                idx_phy = prob["ref_to_idx"]["U_PHY"]
                idx_r1 = prob["ref_to_idx"]["R_ETH1"]
                idx_c1 = prob["ref_to_idx"]["C_DEC1"]
                undo = ev.apply_moves(
                    {
                        idx_phy: (55.0, 30.0, 180.0),
                        idx_r1: (72.0, 30.0, 0.0),
                        idx_c1: (55.0, 15.0, 0.0),
                    }
                )
                mut_full = op.evaluate_state(prob, ev.state, weights)
                mut_inc = ev.metrics()
                self.assertAlmostEqual(mut_inc["score"], mut_full["score"], places=6, msg=f"mode={mode} mutated mismatch")
                self.assertLess(mut_inc["score"], full["score"])

                ev.rollback(undo)
                rb_inc = ev.metrics()
                self.assertAlmostEqual(rb_inc["score"], full["score"], places=6, msg=f"mode={mode} rollback mismatch")

    def test_4way_ic_rotation_and_interposer_placement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = self._build_eth_spi_test_pcb(tdir)
            out_pcb = tdir / "eth_flow_opt.kicad_pcb"
            rc = op.main(["--pcb", str(pcb), "--mode", "balanced", "--seed", "42", "--out-pcb", str(out_pcb)])
            self.assertEqual(rc, 0)

            prob_opt = op.extract_placement_problem(out_pcb, set())
            by_ref = {c["ref"]: c for c in prob_opt["components"]}
            # U_PHY must rotate to 180 deg so ETH faces RJ45 (right) and SPI faces MCU (left)
            self.assertAlmostEqual(by_ref["U_PHY"]["rot"] % 360.0, 180.0, delta=0.1)
            # Termination resistors must move IN FRONT of J_RJ45 (between U_PHY and J_RJ45, not behind x=90)
            self.assertLess(by_ref["R_ETH1"]["x"], by_ref["J_RJ45"]["x"])
            self.assertLess(by_ref["R_ETH2"]["x"], by_ref["J_RJ45"]["x"])
            # Decoupling cap should move out of the direct SPI corridor center (y=30 between x=20..55)
            c_dec = by_ref["C_DEC1"]
            in_corridor = (24.0 < c_dec["x"] < 51.0) and (abs(c_dec["y"] - 30.0) < 3.5)
            self.assertFalse(in_corridor, msg=f"C_DEC1 still stuck in SPI corridor: ({c_dec['x']}, {c_dec['y']})")

    def test_fixed_outline_breathing_spread_and_sparse_06mm_legalization(self) -> None:
        pcb_lines = [
            '(kicad_pcb (version 20240108) (generator "spread_test")',
            '  (net 0 "") (net 1 "+3V3") (net 2 "GND")',
            '  (gr_rect (start 0 0) (end 80 60) (stroke (width 0.1)) (layer "Edge.Cuts"))',
        ]
        # Pack 12 decouplers tight together inside the bottom-right corner at 0.05 mm gap
        for i in range(12):
            row, col = divmod(i, 4)
            cx = 64.0 + col * 3.05
            cy = 44.0 + row * 2.05
            pcb_lines.append(
                f'  (footprint "Capacitor_SMD:C_0603" (layer "F.Cu") (at {cx} {cy} 0)\n'
                f'    (property "Reference" "C{i + 1}")\n'
                f'    (fp_rect (start -1.5 -1.0) (end 1.5 1.0) (layer "F.CrtYd"))\n'
                f'    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu") (net 1 "+3V3"))\n'
                f'    (pad "2" smd rect (at 0.8 0) (size 0.8 0.9) (layers "F.Cu") (net 2 "GND"))\n'
                "  )"
            )
        pcb_lines.append(")")
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "spread.kicad_pcb"
            pcb.write_text("\n".join(pcb_lines) + "\n", encoding="utf-8")
            prob = op.extract_placement_problem(pcb, set())
            st_crammed = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
            st_spread = [
                (10.0 + (i % 4) * 20.0, 10.0 + (i // 4) * 20.0, 0.0)
                for i in range(len(prob["components"]))
            ]
            w = op.MODE_WEIGHTS["balanced"]
            ev_c = op.IncrementalEvaluator(prob, st_crammed, w)
            ev_s = op.IncrementalEvaluator(prob, st_spread, w)
            self.assertEqual(ev_c.metrics(), op.evaluate_state(prob, st_crammed, w))
            self.assertEqual(ev_s.metrics(), op.evaluate_state(prob, st_spread, w))
            self.assertGreater(ev_c.raw_metrics()["breathing_pen"], 0.0)
            self.assertGreater(ev_c.raw_metrics()["spread_pen"], ev_s.raw_metrics()["spread_pen"])

            # Sparse board (< 45% occupancy) must legalize tight 0.05 mm touching passives out to >= 0.6 mm gap
            leg = op.legalize_placement(prob, st_crammed, w)
            boxes = [op.comp_bbox(c, *pose) for c, pose in zip(prob["components"], leg)]
            for i in range(len(boxes)):
                for j in range(i + 1, len(boxes)):
                    ox = min(boxes[i][2], boxes[j][2]) - max(boxes[i][0], boxes[j][0])
                    oy = min(boxes[i][3], boxes[j][3]) - max(boxes[i][1], boxes[j][1])
                    self.assertFalse(ox > -0.59 and oy > -0.59, msg=f"Pair {(i, j)} closer than 0.6 mm: ox={ox}, oy={oy}")


if __name__ == "__main__":
    unittest.main()
