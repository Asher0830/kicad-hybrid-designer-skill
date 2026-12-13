"""v0.4.3 bugfix regression tests (no-net ghost guard, locked fanout skip, active osc VAL-CKT-005)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp  # noqa: E402
from scripts._routing.astar import (  # noqa: E402
    BoardRouter,
    _is_routable_net,
    _is_routable_pad,
    deduplicate_close_pads,
)
from scripts._routing.common import RoutingRules  # noqa: E402
from scripts._scaffold import (  # noqa: E402
    resolve_component_pins_with_symbol,
    run_deep_validation,
    validate_and_normalize_contract,
)
from scripts._scaffold._validate_circuits import validate_circuits  # noqa: E402


def _make_routing_pcb_ast(extra_nodes: str = "", *, layers: int = 4, extra_nets: str | None = None) -> list:
    if layers == 4:
        layer_block = """
  (layers
    (0 "F.Cu" signal)
    (1 "In1.Cu" signal)
    (2 "In2.Cu" signal)
    (31 "B.Cu" signal)
  )"""
    else:
        layer_block = """
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
  )"""
    nets_block = extra_nets if extra_nets is not None else """
  (net 0 "")
  (net 1 "+3V3")
  (net 2 "+5V")
  (net 3 "GND")"""
    pcb_text = f"""(kicad_pcb (version 20240108) (generator "test")
  (general (thickness 1.6))
  {layer_block}
  {nets_block}
  (gr_rect (start 0 0) (end 40 40) (stroke (width 0.1)) (fill none) (layer "Edge.Cuts"))
  {extra_nodes}
)"""
    return _sexp.parse_sexp(pcb_text)


class TestV043NoNetGuard(unittest.TestCase):
    def test_no_net_helpers_and_deduplicate_close_pads(self) -> None:
        self.assertFalse(_is_routable_net(""))
        self.assertFalse(_is_routable_net("<no net>"))
        self.assertFalse(_is_routable_net("NO NET"))
        self.assertFalse(_is_routable_net("unconnected"))
        self.assertTrue(_is_routable_net("+3V3"))

        pads = [
            {
                "ref": "J1", "num": "1", "type": "smd", "net": "<no net>",
                "layers": ["F.Cu"], "x_mm": 10.0, "y_mm": 10.0, "size_w_mm": 0.6, "size_h_mm": 0.6,
            },
            {
                "ref": "J1", "num": "2", "type": "smd", "net": "<no net>",
                "layers": ["F.Cu"], "x_mm": 10.1, "y_mm": 10.0, "size_w_mm": 0.6, "size_h_mm": 0.6,
            },
            {
                "ref": "H1", "num": "", "type": "np_thru_hole", "net": "+3V3",
                "layers": ["*.Cu"], "x_mm": 5.0, "y_mm": 5.0, "size_w_mm": 3.2, "size_h_mm": 3.2,
            },
        ]
        self.assertFalse(_is_routable_pad(pads[0]))
        self.assertFalse(_is_routable_pad(pads[2]))
        primary, clusters = deduplicate_close_pads(pads, threshold_mm=0.25)
        self.assertEqual(len(primary), 3)
        self.assertEqual(clusters, [])

    def test_router_never_emits_no_net_segments_or_vias(self) -> None:
        pcb_ast = _make_routing_pcb_ast(
            """
  (footprint "Test:Conn" (layer "F.Cu") (at 20 20)
    (property "Reference" "J1" (at 0 -2))
    (pad "1" smd rect (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 0 "<no net>"))
    (pad "2" smd rect (at 0.1 0) (size 0.5 0.5) (layers "F.Cu") (net 0 "<no net>"))
    (pad "" np_thru_hole circle (at 5 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))
  )
  (zone (net 0) (net_name "<no net>") (layer "In2.Cu")
    (polygon (pts (xy 2 2) (xy 38 2) (xy 38 38) (xy 2 38)))
  )
""",
            layers=4,
            extra_nets='(net 0 "")',
        )
        router = BoardRouter(pcb_ast, RoutingRules())
        self.assertEqual(router.all_nets, [])
        self.assertEqual(dict(router.net_pads), {})
        self.assertEqual(dict(router.pours_by_net), {})

        router.run_close_pad_deduplication()
        self.assertEqual(router.new_segments, [])
        self.assertEqual(router._bridge_adjacent_same_side_pads("<no net>", router.pads, 0.2, 0.1), [])
        router.drop_plane_vias()
        router.fanout_belly_power_pads()
        router.commit_polyline("<no net>", "F.Cu", [(10.0, 10.0), (15.0, 10.0)], 0.25, vias=[(15.0, 10.0)])
        router.commit_polyline("", "F.Cu", [(11.0, 11.0), (14.0, 11.0)], 0.25)
        self.assertEqual(router.new_segments, [])
        self.assertEqual(router.new_vias, [])

        # Direct emit guard even if stale records were injected
        router.new_segments.append(
            {"net": "<no net>", "layer": "F.Cu", "start": (10.0, 10.0), "end": (12.0, 10.0), "width_mm": 0.2}
        )
        router.new_vias.append(
            {"net": "", "at": (12.0, 10.0), "size_mm": 0.6, "drill_mm": 0.3, "layers": ["F.Cu", "B.Cu"]}
        )
        seg_count, via_count = router.emit_to_pcb_ast()
        self.assertEqual(seg_count, 0)
        self.assertEqual(via_count, 0)


class TestV043LockedViaFanoutSkip(unittest.TestCase):
    def test_drop_plane_vias_skips_locked_route_and_fans_out_unlocked_sibling(self) -> None:
        # U1 sits at (20, 20); H15 has locked F.Cu stub + locked thru via at (23.0, 18.0) -> In2.Cu.
        # L16 has no locked copper and must still be fanned out.
        pcb_ast = _make_routing_pcb_ast(
            """
  (footprint "Test:BGA" (layer "F.Cu") (at 20 20)
    (property "Reference" "U1" (at 0 -5))
    (pad "H15" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "+3V3"))
    (pad "L16" smd rect (at -2 6) (size 0.5 0.5) (layers "F.Cu") (net 1 "+3V3"))
  )
  (zone (net 1) (net_name "+3V3") (layer "In2.Cu")
    (polygon (pts (xy 4 4) (xy 36 4) (xy 36 36) (xy 4 36)))
  )
  (segment (start 22 20) (end 23.0 20) (width 0.25) (layer "F.Cu") (net 1) (locked yes))
  (via (at 23.0 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (locked yes))
""",
            layers=4,
        )
        router = BoardRouter(pcb_ast, RoutingRules())
        res = router.drop_plane_vias()

        self.assertIn(("U1", "H15"), router.locked_pad_nets)
        self.assertNotIn(("U1", "L16"), router.locked_pad_nets)
        self.assertIn("+3V3", res)
        self.assertIn("+3V3", router.plane_nets_via_only)

        # No new segments or vias emitted around H15 (22, 20) / (23, 20)
        for v in router.new_vias:
            vx, vy = v["at"]
            self.assertGreater(abs(vy - 20.0), 1.0, f"Duplicate via dropped near locked U1.H15: {v}")
        # Unlocked sibling L16 (-2, +6 rel -> 18, 26) must receive a new plane via
        self.assertTrue(
            any(abs(v["at"][0] - 18.0) < 3.0 and abs(v["at"][1] - 26.0) < 3.0 for v in router.new_vias),
            f"Expected plane via for unlocked U1.L16, got {router.new_vias}",
        )

    def test_drop_plane_vias_does_not_skip_locked_via_missing_target_plane_layer(self) -> None:
        # Locked blind via (F.Cu -> In1.Cu) does NOT reach In2.Cu target pour.
        pcb_ast = _make_routing_pcb_ast(
            """
  (footprint "Test:BGA" (layer "F.Cu") (at 20 20)
    (property "Reference" "U1" (at 0 -5))
    (pad "H15" smd rect (at 2 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "+3V3"))
  )
  (zone (net 1) (net_name "+3V3") (layer "In2.Cu")
    (polygon (pts (xy 4 4) (xy 36 4) (xy 36 36) (xy 4 36)))
  )
  (via (at 22 20) (size 0.5) (drill 0.25) (layers "F.Cu" "In1.Cu") (net 1) (locked yes))
""",
            layers=4,
        )
        router = BoardRouter(pcb_ast, RoutingRules())
        router.drop_plane_vias()
        self.assertNotIn(("U1", "H15"), router.locked_pad_nets)

    def test_fanout_belly_power_pads_skips_locked_via_in_pad(self) -> None:
        # Build a 12-pin QFP with large empty belly (>= 2mm interior) on 2L board.
        # Pad 5 (+5V) has a locked thru via-in-pad; Pad 6 (+5V) has no locked copper.
        pads_sexp: list[str] = []
        # Left column pins 1..4 at x=-4
        for idx in range(4):
            y = -1.5 + idx * 1.0
            pads_sexp.append(
                f'(pad "{idx + 1}" smd rect (at -4 {y:.2f}) (size 0.8 0.45) (layers "F.Cu") (net 0 ""))'
            )
        # Right column pins 5..8 at x=+4 (pins 5 and 6 on +5V)
        for idx in range(4):
            y = -1.5 + idx * 1.0
            pnum = idx + 5
            net_attr = '(net 2 "+5V")' if pnum in (5, 7) else '(net 0 "")'
            pads_sexp.append(
                f'(pad "{pnum}" smd rect (at 4 {y:.2f}) (size 0.8 0.45) (layers "F.Cu") {net_attr})'
            )
        # Top/Bottom columns pins 9..12
        for idx, x in enumerate((-1.0, 1.0)):
            pads_sexp.append(
                f'(pad "{9 + idx}" smd rect (at {x:.2f} -4) (size 0.45 0.8) (layers "F.Cu") (net 0 ""))'
            )
            pads_sexp.append(
                f'(pad "{11 + idx}" smd rect (at {x:.2f} 4) (size 0.45 0.8) (layers "F.Cu") (net 0 ""))'
            )

        pcb_ast = _make_routing_pcb_ast(
            f"""
  (footprint "Test:QFP12" (layer "F.Cu") (at 20 20)
    (property "Reference" "U4" (at 0 -6))
    {" ".join(pads_sexp)}
  )
  (footprint "Test:Conn" (layer "F.Cu") (at 32 20)
    (property "Reference" "J1" (at 0 -2))
    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu") (net 2 "+5V"))
  )
  (via (at 24.0 18.5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (locked yes))
""",
            layers=2,
        )
        rules = RoutingRules(contract={"netclasses": {"POWER": ["+5V"]}})
        router = BoardRouter(pcb_ast, rules)
        placed = router.fanout_belly_power_pads()

        self.assertIn(("U4", "5"), router.locked_pad_nets)
        self.assertNotIn(("U4", "7"), router.locked_pad_nets)
        self.assertEqual(placed, 1)
        self.assertEqual(len(router.belly_vias), 1)
        self.assertEqual(router.belly_vias[0]["pnum"], "7")


class TestV043ActiveOscillatorValidation(unittest.TestCase):
    def _base_contract(self, osc_comp: dict, *, with_decoupling: bool) -> dict:
        comps = [
            osc_comp,
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "MCU_Generic:FakeMCU",
                "footprint": "Package_QFP:LQFP-48_7x7mm_P0.5mm",
                "x_mm": 35.0,
                "y_mm": 25.0,
                "pins": {"1": "+3V3", "2": "GND", "3": "CLK_100M_RAW", "4": "GPIO0"},
            },
            {
                "ref": "J1",
                "value": "Conn",
                "lib_id": "Connector:Conn_01x02",
                "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical",
                "x_mm": 10.0,
                "y_mm": 10.0,
                "pins": {"1": "+3V3", "2": "GPIO0"},
            },
        ]
        if with_decoupling:
            comps.append(
                {
                    "ref": "C1",
                    "value": "100nF",
                    "lib_id": "Device:C",
                    "footprint": "Capacitor_SMD:C_0603_1608Metric",
                    "x_mm": 22.0,
                    "y_mm": 25.0,
                    "pins": {"1": "+3V3", "2": "GND"},
                }
            )
        return {
            "project": "osc_val_test",
            "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 4},
            "components": comps,
        }

    def test_case_a_oscillator_lib_id_with_decoupling_cap_clean(self) -> None:
        raw = self._base_contract(
            {
                "ref": "Y1",
                "value": "100MHz",
                "lib_id": "Oscillator:ASE-xxxMHz",
                "footprint": "Oscillator:Oscillator_SMD_Abracon_ASE-4Pin_3.2x2.5mm",
                "x_mm": 20.0,
                "y_mm": 25.0,
                "pins": {"1": "+3V3", "2": "GND", "3": "CLK_100M_RAW", "4": "+3V3"},
            },
            with_decoupling=True,
        )
        norm = validate_and_normalize_contract(raw)
        res = run_deep_validation(norm, no_kicad_lib=True)
        self.assertEqual(res["error_count"], 0)
        self.assertEqual(res["warning_count"], 0)
        self.assertEqual(res["info_count"], 0)

    def test_case_b_pin_name_heuristic_without_decoupling_emits_info_only(self) -> None:
        raw = self._base_contract(
            {
                "ref": "Y1",
                "value": "100MHz",
                "lib_id": "CustomClock:MyGen",
                "footprint": "Package_SO:SOIC-8",
                "x_mm": 20.0,
                "y_mm": 25.0,
                "pins": {"VDD": "+3V3", "GND": "GND", "OUT": "CLK_100M_RAW", "EN": "+3V3"},
            },
            with_decoupling=False,
        )
        norm = validate_and_normalize_contract(raw)
        warnings: list[dict] = []
        infos: list[dict] = []
        resolved_pins = {c["ref"]: dict(c["pins"]) for c in norm["components"]}
        resolved_nc = {c["ref"]: set(c.get("nc") or ()) for c in norm["components"]}
        validate_circuits(norm, resolved_pins, resolved_nc, {}, warnings, raw_infos=infos)

        self.assertFalse(any(w["rule_id"] == "VAL-CKT-005" for w in warnings), warnings)
        info_rules = [i for i in infos if i["rule_id"] == "VAL-CKT-005-INFO"]
        self.assertEqual(len(info_rules), 1)
        self.assertEqual(info_rules[0]["severity"], "info")

    def test_case_c_symbol_pin_names_suppress_val_ckt_005_end_to_end(self) -> None:
        sym_lib = """(kicad_symbol_lib (version 20231120) (generator "test")
  (symbol "Custom_XO"
    (property "Reference" "Y" (at 0 3 0) (effects (font (size 1.27 1.27))))
    (property "Value" "Custom_XO" (at 0 -3 0) (effects (font (size 1.27 1.27))))
    (symbol "Custom_XO_0_1"
      (rectangle (start -2 2) (end 2 -2))
    )
    (symbol "Custom_XO_1_1"
      (pin input line (at -4 1 0) (length 2) (name "EN") (number "1"))
      (pin power_in line (at -4 -1 0) (length 2) (name "GND") (number "2"))
      (pin output line (at 4 -1 0) (length 2) (name "OUT") (number "3"))
      (pin power_in line (at 4 1 0) (length 2) (name "VDD") (number "4"))
    )
  )
)
"""
        with tempfile.TemporaryDirectory() as tmp:
            sym_dir = Path(tmp) / "syms"
            sym_dir.mkdir(parents=True, exist_ok=True)
            (sym_dir / "CustomXO.kicad_sym").write_text(sym_lib, encoding="utf-8")

            raw = self._base_contract(
                {
                    "ref": "Y1",
                    "value": "100MHz",
                    "lib_id": "CustomXO:Custom_XO",
                    "footprint": "Package_LCC:Generic_4Pin",
                    "x_mm": 20.0,
                    "y_mm": 25.0,
                    "pins": {"1": "+3V3", "2": "GND", "3": "CLK_100M_RAW", "4": "+3V3"},
                },
                with_decoupling=True,
            )
            norm = validate_and_normalize_contract(raw)
            res = run_deep_validation(norm, footprints_dirs=[], symbols_dirs=[sym_dir], no_kicad_lib=False)
            self.assertEqual(res["error_count"], 0, res["errors"])
            self.assertFalse(any(w["rule_id"] == "VAL-CKT-005" for w in res["warnings"]), res["warnings"])

    def test_case_d_passive_crystal_without_load_caps_still_warns(self) -> None:
        raw = self._base_contract(
            {
                "ref": "Y2",
                "value": "8MHz",
                "lib_id": "Device:Crystal",
                "footprint": "Crystal:Crystal_SMD_3215-2Pin_3.2x1.5mm",
                "x_mm": 20.0,
                "y_mm": 15.0,
                "pins": {"1": "XTAL_IN", "2": "XTAL_OUT"},
            },
            with_decoupling=True,
        )
        norm = validate_and_normalize_contract(raw)
        res = run_deep_validation(norm, no_kicad_lib=True)
        ckt005 = [w for w in res["warnings"] if w["rule_id"] == "VAL-CKT-005"]
        self.assertEqual(len(ckt005), 1)
        self.assertEqual(ckt005[0]["ref"], "Y2")


class TestV043CrossVersionShieldAlias(unittest.TestCase):
    def test_shield_pin_aliases_resolve_across_kicad_8_9_10_symbols(self) -> None:
        microsd_k89 = {
            "pins": [
                {"number": str(i), "name": f"P{i}", "elec_type": "passive"}
                for i in range(1, 11)
            ] + [{"number": "11", "name": "SHIELD", "elec_type": "passive"}]
        }
        mapped, mapped_nc, unknown = resolve_component_pins_with_symbol(
            {"2": "SD_CS", "SH": "SD_SHIELD"}, ["1", "8"], microsd_k89
        )
        self.assertEqual(mapped, {"2": "SD_CS", "11": "SD_SHIELD"})
        self.assertEqual(mapped_nc, ["1", "8"])
        self.assertEqual(unknown, [])

        usbc_k89 = {
            "pins": [
                {"number": "A1", "name": "GND", "elec_type": "passive"},
                {"number": "A4", "name": "VBUS", "elec_type": "passive"},
                {"number": "S1", "name": "SHIELD", "elec_type": "passive"},
            ]
        }
        mapped, _, unknown = resolve_component_pins_with_symbol(
            {"A1": "GND", "SH": "GND"}, [], usbc_k89
        )
        self.assertEqual(mapped, {"A1": "GND", "S1": "GND"})
        self.assertEqual(unknown, [])

        usbc_k10 = {
            "pins": [
                {"number": "A1", "name": "GND", "elec_type": "passive"},
                {"number": "A4", "name": "VBUS", "elec_type": "passive"},
                {"number": "SH", "name": "SHIELD", "elec_type": "passive"},
            ]
        }
        mapped, _, unknown = resolve_component_pins_with_symbol(
            {"A1": "GND", "S1": "GND"}, [], usbc_k10
        )
        self.assertEqual(mapped, {"A1": "GND", "SH": "GND"})
        self.assertEqual(unknown, [])

        plain_ic = {
            "pins": [
                {"number": "1", "name": "VCC", "elec_type": "power_in"},
                {"number": "2", "name": "GND", "elec_type": "power_in"},
            ]
        }
        _, _, unknown = resolve_component_pins_with_symbol(
            {"1": "+3V3", "SH": "GND"}, [], plain_ic
        )
        self.assertEqual(unknown, ["SH"])

    def test_deep_validation_accepts_sh_against_kicad89_usbc_and_microsd_libs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sym_dir = tdir / "symbols"
            fp_dir = tdir / "footprints"
            card_pretty = fp_dir / "Connector_Card.pretty"
            usb_pretty = fp_dir / "Connector_USB.pretty"
            sym_dir.mkdir(parents=True)
            card_pretty.mkdir(parents=True)
            usb_pretty.mkdir(parents=True)

            (sym_dir / "Connector.kicad_sym").write_text(
                """(kicad_symbol_lib (version 20231120) (generator "kicad_symbol_editor")
  (symbol "Micro_SD_Card_Det_Hirose_DM3AT" (in_bom yes) (on_board yes)
    (property "Reference" "J" (at 0 2 0))
    (property "Value" "Micro_SD_Card_Det_Hirose_DM3AT" (at 0 -2 0))
    (symbol "Micro_SD_Card_Det_Hirose_DM3AT_1_1"
      (pin bidirectional line (at -5.08 2.54 0) (length 2.54) (name "DAT3/CD") (number "2"))
      (pin power_in line (at -5.08 0 0) (length 2.54) (name "VDD") (number "4"))
      (pin passive line (at -5.08 -2.54 0) (length 2.54) (name "SHIELD") (number "11"))
    )
  )
  (symbol "USB_C_Receptacle_USB2.0_16P" (in_bom yes) (on_board yes)
    (property "Reference" "J" (at 0 2 0))
    (property "Value" "USB_C_Receptacle_USB2.0_16P" (at 0 -2 0))
    (symbol "USB_C_Receptacle_USB2.0_16P_1_1"
      (pin passive line (at -5.08 2.54 0) (length 2.54) (name "GND") (number "A1"))
      (pin passive line (at -5.08 0 0) (length 2.54) (name "VBUS") (number "A4"))
      (pin passive line (at -5.08 -2.54 0) (length 2.54) (name "SHIELD") (number "S1"))
    )
  )
)""",
                encoding="utf-8",
            )
            (card_pretty / "microSD_HC_Hirose_DM3AT-SF-PEJM5.kicad_mod").write_text(
                """(footprint "microSD_HC_Hirose_DM3AT-SF-PEJM5" (layer "F.Cu")
  (pad "2" smd rect (at 0 0) (size 0.7 1.1) (layers "F.Cu"))
  (pad "4" smd rect (at 1.1 0) (size 0.7 1.1) (layers "F.Cu"))
  (pad "11" smd rect (at 2.5 0) (size 1.4 1.4) (layers "F.Cu"))
)""",
                encoding="utf-8",
            )
            (usb_pretty / "USB_C_Receptacle_HRO_TYPE-C-31-M-12.kicad_mod").write_text(
                """(footprint "USB_C_Receptacle_HRO_TYPE-C-31-M-12" (layer "F.Cu")
  (pad "A1" smd rect (at 0 0) (size 0.6 1.1) (layers "F.Cu"))
  (pad "A4" smd rect (at 1.0 0) (size 0.6 1.1) (layers "F.Cu"))
  (pad "S1" thru_hole oval (at 3.0 0) (size 1.6 1.6) (drill 1.0) (layers "*.Cu"))
)""",
                encoding="utf-8",
            )

            raw = {
                "project": "shield_alias_k89",
                "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 2},
                "fab": {"mode": "jlcpcb-2l"},
                "components": [
                    {
                        "ref": "J1",
                        "value": "microSD",
                        "lib_id": "Connector:Micro_SD_Card_Det_Hirose_DM3AT",
                        "footprint": "Connector_Card:microSD_HC_Hirose_DM3AT-SF-PEJM5",
                        "x_mm": 20.0,
                        "y_mm": 20.0,
                        "pins": {"2": "SD_CS", "4": "+3V3", "SH": "GND"},
                    },
                    {
                        "ref": "J2",
                        "value": "USB_C",
                        "lib_id": "Connector:USB_C_Receptacle_USB2.0_16P",
                        "footprint": "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12",
                        "x_mm": 40.0,
                        "y_mm": 20.0,
                        "pins": {"A1": "GND", "A4": "+3V3", "SH": "GND"},
                    },
                ],
            }
            norm = validate_and_normalize_contract(raw)
            res = run_deep_validation(
                norm,
                footprints_dirs=[fp_dir],
                symbols_dirs=[sym_dir],
                no_kicad_lib=False,
            )
            self.assertEqual(res["error_count"], 0, res["errors"])


if __name__ == "__main__":
    unittest.main()
