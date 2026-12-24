"""Unit tests for automatic inner-layer power split islands and multi-page schematics (v0.7.0 7C)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _routing.auto_island import generate_auto_islands
from _scaffold import (
    build_kicad_sch_multipage,
    new_uuid,
    validate_and_normalize_contract,
)
from _scaffold._validate_geometry import _point_in_poly_2d
from _sexp import QuotedStr, dump_sexp, find_all_sub, find_sub, parse_sexp


def _make_6l_pcb_with_vias(
    vias: list[tuple[str, float, float, float, float]],
    *,
    width: float = 80.0,
    height: float = 60.0,
    nets: list[str] | None = None,
) -> list:
    all_nets = nets or sorted({n for n, *_ in vias} | {"GND", "+3V3", "+1V0", "+1V8"})
    net_map = {n: i for i, n in enumerate(all_nets, start=1)}
    root: list = [
        "kicad_pcb",
        ["version", 20240108],
        ["layers",
         [0, "F.Cu", "signal"], [1, "In1.Cu", "power"], [2, "In2.Cu", "signal"],
         [3, "In3.Cu", "power"], [4, "In4.Cu", "signal"], [31, "B.Cu", "signal"]],
        ["net", 0, QuotedStr("")],
    ]
    for n, nid in net_map.items():
        root.append(["net", nid, QuotedStr(n)])
    root.append(["gr_rect", ["start", 100.0, 80.0], ["end", 100.0 + width, 80.0 + height], ["layer", QuotedStr("Edge.Cuts")]])
    for net, x, y, size, drill in vias:
        root.append([
            "via", ["at", x, y], ["size", size], ["drill", drill],
            ["layers", QuotedStr("F.Cu"), QuotedStr("B.Cu")],
            ["net", net_map[net]], ["uuid", new_uuid()],
        ])
    # Add background +3V3 zone on In3.Cu
    root.append([
        "zone", ["net", net_map["+3V3"]], ["net_name", QuotedStr("+3V3")], ["layer", QuotedStr("In3.Cu")],
        ["uuid", new_uuid()], ["hatch", "edge", 0.5], ["priority", 0],
        ["connect_pads", ["clearance", 0.18]], ["min_thickness", 0.15],
        ["polygon", ["pts", ["xy", 100.5, 80.5], ["xy", 100.0 + width - 0.5, 80.5], ["xy", 100.0 + width - 0.5, 80.0 + height - 0.5], ["xy", 100.5, 80.0 + height - 0.5]]],
    ])
    return root


class TestAutoIsland(unittest.TestCase):
    def test_6l_in3_islands_cover_own_vias_and_avoid_foreign_via(self) -> None:
        vias = [
            # +1V0 core cluster
            ("+1V0", 136.0, 108.0, 0.45, 0.2),
            ("+1V0", 138.0, 108.0, 0.45, 0.2),
            ("+1V0", 137.0, 110.0, 0.45, 0.2),
            # +1V8 auxiliary cluster
            ("+1V8", 145.0, 108.0, 0.45, 0.2),
            ("+1V8", 147.0, 108.0, 0.45, 0.2),
            # +3V3 foreign via tucked close to +1V0 (similar to U1.H15)
            ("+3V3", 139.8, 109.2, 0.45, 0.2),
            ("+3V3", 122.0, 100.0, 0.45, 0.2),
            ("+3V3", 158.0, 120.0, 0.45, 0.2),
        ]
        pcb = _make_6l_pcb_with_vias(vias)
        contract = validate_and_normalize_contract({
            "project": "ai_test_6l",
            "board": {"width_mm": 80, "height_mm": 60, "layers": 6, "origin_mm": [100, 80]},
            "netclasses": {"POWER": ["+3V3", "+1V0", "+1V8", "GND"]},
            "components": [],
            "pours": [
                {"net": "+3V3", "layer": "In3.Cu", "background": True, "priority": 0, "clearance_mm": 0.18},
                {"net": "+1V0", "layer": "In3.Cu", "auto_island": True, "priority": 2, "clearance_mm": 0.18},
                {"net": "+1V8", "layer": "In3.Cu", "auto_island": True, "priority": 2, "clearance_mm": 0.18},
            ],
        })
        res = generate_auto_islands(pcb, contract)
        self.assertEqual(res["val_pour_002_errors"], [])
        self.assertEqual(res["warnings"], [])
        self.assertIn("In3.Cu", res["layers"])
        self.assertEqual(res["layers"]["In3.Cu"]["nets"], ["+1V0", "+1V8"])
        by_net = {it["net"]: it for it in res["islands"]}
        for net_name in ("+1V0", "+1V8"):
            isl = by_net[net_name]
            self.assertLessEqual(isl["vertices"], 30)
            poly = [(p[0], p[1]) for p in isl["points_mm"]]
            for vn, vx, vy, *_ in vias:
                if vn == net_name:
                    self.assertTrue(_point_in_poly_2d(vx, vy, poly), f"{net_name} island misses own via ({vx}, {vy})")
                elif vn == "+3V3":
                    self.assertFalse(_point_in_poly_2d(vx, vy, poly), f"{net_name} island occludes foreign +3V3 via ({vx}, {vy})")

        # Verify AST zone nodes were injected alongside background +3V3 zone
        zones = find_all_sub(pcb, "zone")
        z_nets = {str(find_sub(z, "net_name")[1]) for z in zones if find_sub(z, "net_name")}
        self.assertEqual(z_nets, {"+3V3", "+1V0", "+1V8"})

    def test_split_island_bridging_vs_walled_warning(self) -> None:
        # Case 1: two +1V0 vias separated by 4mm open channel -> bridged into 1 polygon
        vias_open = [
            ("+1V0", 132.0, 110.0, 0.45, 0.2),
            ("+1V0", 140.0, 110.0, 0.45, 0.2),
            ("+3V3", 120.0, 95.0, 0.45, 0.2),
        ]
        pcb_open = _make_6l_pcb_with_vias(vias_open)
        c_open = validate_and_normalize_contract({
            "project": "ai_bridge",
            "board": {"width_mm": 80, "height_mm": 60, "layers": 6, "origin_mm": [100, 80]},
            "netclasses": {"POWER": ["+3V3", "+1V0", "GND"]},
            "components": [],
            "pours": [
                {"net": "+3V3", "layer": "In3.Cu", "background": True, "priority": 0},
                {"net": "+1V0", "layer": "In3.Cu", "auto_island": True, "priority": 2},
            ],
        })
        res_open = generate_auto_islands(pcb_open, c_open)
        p1v0_open = [it for it in res_open["islands"] if it["net"] == "+1V0"]
        self.assertEqual(len(p1v0_open), 1)
        self.assertEqual(res_open["warnings"], [])
        self.assertEqual(res_open["val_pour_002_errors"], [])

        # Case 2: two +1V0 vias completely walled off by a full-height keepout -> AUTO_ISLAND_SPLIT warning
        pcb_wall = _make_6l_pcb_with_vias([
            ("+1V0", 125.0, 110.0, 0.45, 0.2),
            ("+1V0", 155.0, 110.0, 0.45, 0.2),
            ("+3V3", 115.0, 95.0, 0.45, 0.2),
        ])
        c_wall = validate_and_normalize_contract({
            "project": "ai_wall",
            "board": {"width_mm": 80, "height_mm": 60, "layers": 6, "origin_mm": [100, 80]},
            "netclasses": {"POWER": ["+3V3", "+1V0", "GND"]},
            "components": [],
            "keepouts": [
                {"name": "wall", "layers": ["In3.Cu"], "x1_mm": 138.0, "y1_mm": 80.0, "x2_mm": 142.0, "y2_mm": 140.0, "copper": False}
            ],
            "pours": [
                {"net": "+3V3", "layer": "In3.Cu", "background": True, "priority": 0},
                {"net": "+1V0", "layer": "In3.Cu", "auto_island": True, "priority": 2},
            ],
        })
        res_wall = generate_auto_islands(pcb_wall, c_wall)
        warn_codes = [w["code"] for w in res_wall["warnings"]]
        self.assertIn("AUTO_ISLAND_SPLIT", warn_codes)
        self.assertGreaterEqual(len([it for it in res_wall["islands"] if it["net"] == "+1V0"]), 2)


def _write_multiunit_sym_lib(sym_dir: Path) -> None:
    """Create a synthetic 5-unit, 65-pin IC symbol library for multi-page schematic tests."""
    units_sexp: list[str] = []
    pnum = 1
    for u in range(1, 6):
        pin_lines = []
        for row in range(13):
            y = round((6 - row) * 2.54, 4)
            pin_lines.append(
                f'      (pin bidirectional line (at -7.62 {y} 0) (length 2.54)'
                f' (name "P{pnum}" (effects (font (size 1.27 1.27))))'
                f' (number "{pnum}" (effects (font (size 1.27 1.27)))))'
            )
            pnum += 1
        units_sexp.append(
            f'    (symbol "BigMCU_{u}_1"\n'
            f'      (rectangle (start -5.08 17.78) (end 5.08 -17.78) (stroke (width 0.254) (type default)) (fill (type background)))\n'
            + "\n".join(pin_lines)
            + "\n    )"
        )
    content = (
        '(kicad_symbol_lib (version 20231120) (generator "test")\n'
        '  (symbol "BigMCU" (pin_names (offset 1.016)) (exclude_from_sim no) (in_bom yes) (on_board yes)\n'
        '    (property "Reference" "U" (at 0 20.32 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "Value" "BigMCU" (at 0 -20.32 0) (effects (font (size 1.27 1.27))))\n'
        '    (property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        '    (property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
        + "\n".join(units_sexp)
        + "\n  )\n)\n"
    )
    sym_dir.mkdir(parents=True, exist_ok=True)
    (sym_dir / "TestFPGA.kicad_sym").write_text(content, encoding="utf-8")


class TestMultipageSchematic(unittest.TestCase):
    def test_contract_schematic_multipage_validation(self) -> None:
        c_auto = validate_and_normalize_contract({
            "project": "mp_auto", "board": {"width_mm": 40, "height_mm": 30},
            "components": [], "schematic": {"multipage": "auto"},
        })
        self.assertEqual(c_auto["schematic"]["multipage"], "auto")
        with self.assertRaises(ValueError):
            validate_and_normalize_contract({
                "project": "mp_bad", "board": {"width_mm": 40, "height_mm": 30},
                "components": [], "schematic": {"multipage": "maybe"},
            })

    def test_cli_sch_multipage_5unit_ic_power_and_peripherals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sym_dir = tdir / "syms"
            _write_multiunit_sym_lib(sym_dir)
            pins_u1 = {str(i): f"BANK_SIG_{i}" for i in range(1, 66)}
            pins_u1["1"] = "+3V3"
            pins_u1["2"] = "GND"
            pins_u1["3"] = "UART_TX"
            raw = {
                "project": "mp_demo",
                "board": {"width_mm": 60, "height_mm": 40, "layers": 4, "origin_mm": [100, 80]},
                "netclasses": {"POWER": ["+3V3", "GND"]},
                "schematic": {"multipage": "auto"},
                "components": [
                    {"ref": "U1", "value": "BigMCU", "lib_id": "TestFPGA:BigMCU", "footprint": "Package_QFP:TQFP-64", "x_mm": 130, "y_mm": 100, "pins": pins_u1},
                    {"ref": "U2", "value": "AMS1117-3.3", "lib_id": "Regulator_Linear:AMS1117-3.3", "footprint": "Package_TO_SOT_SMD:SOT-223-3_TabPin2", "x_mm": 110, "y_mm": 90, "pins": {"1": "GND", "2": "+3V3", "3": "+5V"}},
                    {"ref": "C1", "value": "100nF", "x_mm": 115, "y_mm": 90, "pins": {"1": "+3V3", "2": "GND"}},
                    {"ref": "R1", "value": "1k", "x_mm": 148, "y_mm": 100, "pins": {"1": "UART_TX", "2": "LOCAL_LED"}},
                    {"ref": "D1", "value": "LED", "x_mm": 152, "y_mm": 100, "pins": {"1": "LOCAL_LED", "2": "GND"}},
                ],
            }
            spec = tdir / "design.json"
            spec.write_text(json.dumps(raw), encoding="utf-8")
            out_dir = tdir / "out"
            cmd = [
                sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"),
                "--contract", str(spec), "--out-dir", str(out_dir),
                "--symbols-dir", str(sym_dir), "--sch-multipage", "--json",
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            info = json.loads(proc.stdout)
            root_path = Path(info["sch"])
            sub_paths = [Path(p) for p in info["sub_sheets"]]
            self.assertEqual(len(sub_paths), 3)
            self.assertEqual({p.name for p in sub_paths}, {"mp_demo_power.kicad_sch", "mp_demo_banks.kicad_sch", "mp_demo_peripherals.kicad_sch"})

            root_ast = parse_sexp(root_path.read_text(encoding="utf-8"))
            root_uuid = str(find_sub(root_ast, "uuid")[1])
            sheets = find_all_sub(root_ast, "sheet")
            self.assertEqual(len(sheets), 3)
            sheet_uuids = {str(find_sub(sh, "uuid")[1]) for sh in sheets}
            s_inst = find_sub(root_ast, "sheet_instances")
            self.assertIsNotNone(s_inst)
            si_paths = {str(ch[1]) for ch in s_inst[1:] if isinstance(ch, list) and ch[0] == "path"}
            self.assertEqual(si_paths, {"/"} | {f"/{su}" for su in sheet_uuids})

            for sp in sub_paths:
                s_ast = parse_sexp(sp.read_text(encoding="utf-8"))
                suuid = str(find_sub(s_ast, "uuid")[1])
                self.assertIn(suuid, sheet_uuids)
                for sym in find_all_sub(s_ast, "symbol"):
                    inst = find_sub(sym, "instances")
                    if inst is None:
                        continue
                    proj = find_sub(inst, "project")
                    path_node = find_sub(proj, "path")
                    self.assertEqual(str(path_node[1]), f"/{root_uuid}/{suuid}")

                g_labels = {str(gl[1]) for gl in find_all_sub(s_ast, "global_label")}
                l_labels = {str(ll[1]) for ll in find_all_sub(s_ast, "label")}
                if sp.name.endswith("_banks.kicad_sch"):
                    self.assertTrue({"+3V3", "GND", "UART_TX"}.issubset(g_labels))
                    self.assertIn("BANK_SIG_10", l_labels)
                elif sp.name.endswith("_peripherals.kicad_sch"):
                    self.assertIn("UART_TX", g_labels)
                    self.assertIn("LOCAL_LED", l_labels)


if __name__ == "__main__":
    unittest.main()
