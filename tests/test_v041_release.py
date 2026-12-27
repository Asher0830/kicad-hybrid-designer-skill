"""v0.4.1 release acceptance tests covering Track A (FPGA), B (G4 refactor), C (geometry), and D (docs)."""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
REFS_DIR = REPO_ROOT / "references"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import _sexp  # noqa: E402
from _kicad_env import find_kicad_cli  # noqa: E402
from _routing.astar import _is_octilinear_seg, route_pcb_astar  # noqa: E402
from _routing.common import RoutingRules  # noqa: E402
from _scaffold import (  # noqa: E402
    load_library_symbol,
    run_deep_validation,
    scaffold_from_contract,
    validate_and_normalize_contract,
)
from _scaffold.symbols import (  # noqa: E402
    build_pwr_flag_symbol_ast,
    find_symbol_dirs,
    make_pwr_flag_instance,
)
from _scaffold._validate_circuits import validate_circuits  # noqa: E402
from _scaffold._validate_geometry import validate_geometry  # noqa: E402
from _scaffold._validate_schema import check_ref_identifiers  # noqa: E402
from _scaffold.generators import build_kicad_pro  # noqa: E402
from _pipeline.diagnostics import build_repair_suggestions  # noqa: E402
import calc_impedance  # noqa: E402
import import_pkg_pinout  # noqa: E402


def _make_sample_xc7k160t_pkg_txt() -> str:
    rows = [
        "Device/Package xc7k160tffg676",
        "",
        "Pin   Pin Name                 Memory Byte Group  Bank  VCCAUX Group  Super Logic Region  I/O Type               No-Connect",
        "A1    GND                      NA                 NA    NA            NA                  NA                     NA",
        "A2    MGTHTXP0_115             NA                 115   NA            NA                  GTX                    NA",
        "A3    MGTHTXN0_115             NA                 115   NA            NA                  GTX                    NA",
        "B2    MGTHRXP0_115             NA                 115   NA            NA                  GTX                    NA",
        "B3    MGTHRXN0_115             NA                 115   NA            NA                  GTX                    NA",
        "C1    MGTREFCLK0P_115          NA                 115   NA            NA                  GTX                    NA",
        "C2    MGTAVCC                  NA                 NA    NA            NA                  NA                     NA",
        "C3    MGTAVTT                  NA                 NA    NA            NA                  NA                     NA",
        "D4    IO_L1P_T0_33             0                  33    NA            NA                  HR                     NA",
        "D5    IO_L1N_T0_33             0                  33    NA            NA                  HR                     NA",
        "D6    IO_L2P_T0_33             0                  33    NA            NA                  HR                     NA",
        "D7    IO_L2N_T0_33             0                  33    NA            NA                  HR                     NA",
        "E4    VCCO_33                  NA                 33    NA            NA                  NA                     NA",
        "F4    IO_L1P_T0_D00_MOSI_14    0                  14    NA            NA                  HR                     NA",
        "F5    IO_L1N_T0_D01_DIN_14     0                  14    NA            NA                  HR                     NA",
        "G4    VCCO_14                  NA                 14    NA            NA                  NA                     NA",
        "H4    DONE_0                   NA                 0     NA            NA                  CONFIG                 NA",
        "H5    CCLK_0                   NA                 0     NA            NA                  CONFIG                 NA",
        "H6    INIT_B_0                 NA                 0     NA            NA                  CONFIG                 NA",
        "H7    PROGRAM_B_0              NA                 0     NA            NA                  CONFIG                 NA",
        "H8    TCK_0                    NA                 0     NA            NA                  CONFIG                 NA",
        "H9    TMS_0                    NA                 0     NA            NA                  CONFIG                 NA",
        "H10   TDI_0                    NA                 0     NA            NA                  CONFIG                 NA",
        "H11   TDO_0                    NA                 0     NA                  CONFIG                 NA",
        "J1    VCCINT                   NA                 NA    NA            NA                  NA                     NA",
        "J2    VCCINT                   NA                 NA    NA            NA                  NA                     NA",
        "J3    VCCAUX                   NA                 NA    NA            NA                  NA                     NA",
        "J4    VCCBRAM                  NA                 NA    NA            NA                  NA                     NA",
        "K1    NC                       NA                 NA    NA            NA                  NA                     NC",
        "K2    NC                       NA                 NA    NA            NA                  NA                     NC",
    ]
    # Add 55 GND pins to test automatic max_gnd_per_unit chunking
    for idx in range(1, 56):
        rows.append(
            f"G{idx:<4} GND                      NA                 NA    NA            NA                  NA                     NA"
        )
    rows.append("")
    rows.append(f"Total Number of Pins Generated, {len(rows) - 5}")
    return "\n".join(rows) + "\n"


def _make_matched_pkg_footprint(fp_dir: Path, lib_name: str, fp_name: str, pin_nums: list[str]) -> None:
    lib_dir = fp_dir / f"{lib_name}.pretty"
    lib_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f'(footprint "{fp_name}" (layer "F.Cu")',
        '  (attr smd)',
    ]
    cols = 10
    for idx, pnum in enumerate(pin_nums):
        r, c = divmod(idx, cols)
        px = (c - (cols - 1) / 2.0) * 1.0
        py = (r - 4.0) * 1.0
        lines.append(f'  (pad "{pnum}" smd circle (at {px:.2f} {py:.2f}) (size 0.5 0.5) (layers "F.Cu" "F.Paste" "F.Mask"))')
    lines.append(")")
    (lib_dir / f"{fp_name}.kicad_mod").write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestTrackAFpgaMultiUnit(unittest.TestCase):
    def test_import_pkg_pinout_xc7k160tffg676_grouping_and_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pkg_path = tdir / "xc7k160tffg676pkg.txt"
            pkg_path.write_text(_make_sample_xc7k160t_pkg_txt(), encoding="utf-8")
            sym_path = tdir / "FPGA_Xilinx.kicad_sym"

            res = import_pkg_pinout.import_pkg_to_kicad_sym(
                pkg_path,
                sym_path,
                symbol_name="XC7K160T-FFG676",
                footprint="Package_BGA:Xilinx_FFG676",
                max_gnd_per_unit=25,
            )
            self.assertGreaterEqual(res["unit_count"], 8)
            self.assertEqual(res["pin_count"], 85)
            unit_titles = [u["title"] for u in res["units"]]
            self.assertIn("Bank 33 (HR)", unit_titles)
            self.assertIn("Bank 14 (HR)", unit_titles)
            self.assertIn("MGT Bank 115", unit_titles)
            self.assertIn("Config / JTAG / Dedicated", unit_titles)
            self.assertIn("GND (1/3)", unit_titles)
            self.assertIn("GND (3/3)", unit_titles)
            self.assertNotIn("passive", res["electrical_type_counts"])
            self.assertEqual(res["electrical_type_counts"].get("power_in"), 64)
            self.assertEqual(res["electrical_type_counts"].get("no_connect"), 2)

            sym_info, fb = load_library_symbol("FPGA_Xilinx:XC7K160T-FFG676", [tdir])
            self.assertIsNone(fb)
            self.assertIsNotNone(sym_info)
            self.assertEqual(sym_info["unit_count"], res["unit_count"])
            self.assertEqual(len(sym_info["pins"]), 85)

    def test_multi_unit_sch_generation_and_live_kicad_erc(self) -> None:
        kicad_cli = find_kicad_cli()
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pkg_path = tdir / "xc7k160tffg676pkg.txt"
            pkg_path.write_text(_make_sample_xc7k160t_pkg_txt(), encoding="utf-8")
            sym_dir = tdir / "syms"
            fp_dir = tdir / "fps"
            sym_dir.mkdir()
            fp_dir.mkdir()
            sym_path = sym_dir / "FPGA_Xilinx.kicad_sym"
            res = import_pkg_pinout.import_pkg_to_kicad_sym(
                pkg_path,
                sym_path,
                symbol_name="XC7K160T-FFG676",
                footprint="TestFPGA:BGA_85",
                max_gnd_per_unit=30,
            )
            parsed_pkg = import_pkg_pinout.parse_xilinx_pkg_txt(pkg_path)
            rows = parsed_pkg["pins"]
            all_pins = [r["pin"] for r in rows]
            _make_matched_pkg_footprint(fp_dir, "TestFPGA", "BGA_85", all_pins)
            _make_matched_pkg_footprint(fp_dir, "TestFPGA", "Conn_01x06", ["1", "2", "3", "4", "5", "6"])

            pins_map: dict[str, str] = {}
            nc_list: list[str] = []
            for r in rows:
                pnum, pname = r["pin"], r["pin_name"]
                if pname == "NC":
                    nc_list.append(pnum)
                elif pname == "GND":
                    pins_map[pnum] = "GND"
                elif pname in ("VCCINT", "VCCAUX", "VCCBRAM", "VCCO_33", "VCCO_14", "MGTAVCC", "MGTAVTT"):
                    pins_map[pnum] = f"+{pname}" if not pname.startswith("VCC") else pname
                elif pname in ("DONE_0", "CCLK_0", "INIT_B_0", "PROGRAM_B_0", "TCK_0", "TMS_0", "TDI_0", "TDO_0"):
                    pins_map[pnum] = f"CFG_{pname}"
                elif pnum in ("D4", "D5"):
                    pins_map[pnum] = f"SIG_{pnum}"
                else:
                    nc_list.append(pnum)

            spec = {
                "project": "fpga_multi_unit_erc",
                "board": {"width_mm": 60.0, "height_mm": 60.0, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed"},
                "netclasses": {
                    "POWER": ["GND", "VCCINT", "VCCAUX", "VCCBRAM", "+VCCO_33", "+VCCO_14", "+MGTAVCC", "+MGTAVTT"]
                },
                "components": [
                    {
                        "ref": "U1",
                        "value": "XC7K160T-FFG676",
                        "lib_id": "FPGA_Xilinx:XC7K160T-FFG676",
                        "footprint": "TestFPGA:BGA_85",
                        "x_mm": 30.0,
                        "y_mm": 30.0,
                        "locked": True,
                        "pins": pins_map,
                        "nc": nc_list,
                    },
                    {
                        "ref": "J1",
                        "value": "IO_JTAG_CONN",
                        "lib_id": "Connector_Generic:Conn_01x06",
                        "footprint": "TestFPGA:Conn_01x06",
                        "x_mm": 10.0,
                        "y_mm": 10.0,
                        "locked": True,
                        "pins": {
                            "1": "SIG_D4",
                            "2": "SIG_D5",
                            "3": "CFG_PROGRAM_B_0",
                            "4": "CFG_TCK_0",
                            "5": "CFG_TMS_0",
                            "6": "CFG_TDI_0",
                        },
                    },
                ],
            }
            all_sym_dirs = [sym_dir, *find_symbol_dirs()]
            norm = validate_and_normalize_contract(spec)
            dv = run_deep_validation(norm, footprints_dirs=[fp_dir], symbols_dirs=all_sym_dirs)
            self.assertEqual(dv["error_count"], 0, msg=dv)
            self.assertEqual(dv["symbol_resolution"]["U1"], "official_multi_unit")

            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            out_dir = tdir / "out"
            scaffold_res = scaffold_from_contract(
                spec_path, out_dir=out_dir, footprints_dirs=[fp_dir], symbols_dirs=all_sym_dirs
            )
            sch_path = Path(scaffold_res["sch"])
            sch_ast = _sexp.parse_sexp(sch_path.read_text(encoding="utf-8"))
            sym_ast = _sexp.parse_sexp(sym_path.read_text(encoding="utf-8"))
            own_asts = [
                sym_ast,
                build_pwr_flag_symbol_ast([]),
                make_pwr_flag_instance("#FLG01", 0.0, 0.0, "test", "00000000-0000-0000-0000-000000000000"),
            ]

            def _count_prop_level_hide(node: object) -> int:
                if not isinstance(node, list) or not node:
                    return 0
                count = 0
                if node[0] == "property":
                    count += sum(1 for c in node[1:] if isinstance(c, list) and c and c[0] == "hide")
                for child in node[1:]:
                    count += _count_prop_level_hide(child)
                return count

            for own_ast in own_asts:
                self.assertEqual(
                    _count_prop_level_hide(own_ast),
                    0,
                    "KiCad 8.0 compatibility requires (hide yes) inside (effects ...) rather than directly under (property ...)",
                )

            def _find_pin_list_hide(node: object) -> list[list]:
                if not isinstance(node, list) or not node:
                    return []
                bad = (
                    [node]
                    if node[0] in ("pin_numbers", "pin_names")
                    and any(isinstance(c, list) and c and c[0] == "hide" for c in node[1:])
                    else []
                )
                for child in node[1:]:
                    bad.extend(_find_pin_list_hide(child))
                return bad

            for own_ast in own_asts:
                self.assertEqual(
                    _find_pin_list_hide(own_ast),
                    [],
                    "KiCad 8.0 compatibility requires bare `hide` rather than `(hide yes)` inside `pin_numbers`/`pin_names`",
                )
            u1_units: list[int] = []
            u1_uuids: set[str] = set()
            for sym in _sexp.find_all_sub(sch_ast, "symbol"):
                lib_n = _sexp.find_sub(sym, "lib_id")
                if not lib_n or len(lib_n) < 2 or lib_n[1] != "FPGA_Xilinx:XC7K160T-FFG676":
                    continue
                unit_n = _sexp.find_sub(sym, "unit")
                uuid_n = _sexp.find_sub(sym, "uuid")
                if unit_n and len(unit_n) >= 2:
                    u1_units.append(int(unit_n[1]))
                if uuid_n and len(uuid_n) >= 2:
                    u1_uuids.add(str(uuid_n[1]))
            self.assertEqual(sorted(u1_units), list(range(1, res["unit_count"] + 1)))
            self.assertEqual(len(u1_uuids), res["unit_count"])

            if kicad_cli is not None:
                lib_entries = [
                    f'  (lib (name "FPGA_Xilinx")(type "KiCad")(uri "{sym_path.as_posix()}")(options "")(descr ""))'
                ]
                for lib_base in ("power", "Connector_Generic"):
                    for sdir in find_symbol_dirs():
                        cand_lib = sdir / f"{lib_base}.kicad_sym"
                        if cand_lib.is_file():
                            lib_entries.append(
                                f'  (lib (name "{lib_base}")(type "KiCad")(uri "{cand_lib.as_posix()}")(options "")(descr ""))'
                            )
                            break
                (out_dir / "sym-lib-table").write_text(
                    "(sym_lib_table\n  (version 7)\n" + "\n".join(lib_entries) + "\n)\n",
                    encoding="utf-8",
                )
                erc_json = out_dir / "erc.json"
                proc = subprocess.run(
                    [
                        kicad_cli,
                        "sch",
                        "erc",
                        "--format",
                        "json",
                        "--severity-error",
                        "--severity-warning",
                        "-o",
                        str(erc_json),
                        str(sch_path),
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.assertTrue(
                    erc_json.is_file(),
                    msg=f"kicad-cli sch erc failed (exit {proc.returncode}): {proc.stderr or proc.stdout}",
                )
                erc_data = json.loads(erc_json.read_text(encoding="utf-8"))
                violations = [
                    v
                    for sheet in erc_data.get("sheets", [])
                    for v in sheet.get("violations", [])
                ]
                err_v = [v for v in violations if v.get("severity") == "error"]
                self.assertEqual(err_v, [], msg=err_v)
                bad_types = {"pin_not_connected", "wire_dangling", "label_dangling", "off_grid", "endpoint_off_grid", "lib_symbol_issues"}
                matched_bad = [v for v in violations if v.get("type") in bad_types]
                self.assertEqual(matched_bad, [], msg=matched_bad)


class TestTrackBG4ModularDeepValidate(unittest.TestCase):
    def test_g4_submodules_exist_and_120_line_lint(self) -> None:
        targets = (
            SCRIPTS_DIR / "_scaffold" / "deep_validate.py",
            SCRIPTS_DIR / "_scaffold" / "_validate_schema.py",
            SCRIPTS_DIR / "_scaffold" / "_validate_geometry.py",
            SCRIPTS_DIR / "_scaffold" / "_validate_circuits.py",
            SCRIPTS_DIR / "import_pkg_pinout.py",
        )
        violations: list[str] = []
        for path in targets:
            self.assertTrue(path.exists(), msg=f"Missing modular file: {path}")
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    lines = (node.end_lineno or node.lineno) - node.lineno + 1
                    if lines > 120:
                        violations.append(f"{path.name}:{node.name}={lines}")
        self.assertEqual(violations, [], msg=f"Functions exceeding 120 lines: {violations}")

    def test_g4_schema_geometry_and_usbc_cc_checks(self) -> None:
        bad_spec = validate_and_normalize_contract(
            {
                "project": "g4_rules_test",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 4},
                "fab": {"mode": "jlcpcb-4l-highspeed"},
                "keepouts": [{"name": "ANT_KO", "x1_mm": 10.0, "y1_mm": 10.0, "x2_mm": 20.0, "y2_mm": 20.0, "layers": ["F.Cu"]}],
                "mounting_holes": [{"ref": "H1", "x_mm": 0.5, "y_mm": 15.0, "drill_mm": 2.2, "pad_mm": 4.0}],
                "routes": [{"net": "SIG1", "layer": "F.Cu", "points_mm": [[5.0, 5.0], [50.0, 5.0]]}],
                "pours": [{"net": "GND", "layer": "F.Cu"}],
                "components": [
                    {
                        "ref": "J1",
                        "value": "USB_C",
                        "footprint": "Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12",
                        "x_mm": 15.0,
                        "y_mm": 15.0,
                        "locked": True,
                        "pins": {"A1": "GND", "A5": "USB_CC1", "B5": "USB_CC2", "A4": "VBUS"},
                    },
                    {
                        "ref": "U1",
                        "value": "MCU_QFN",
                        "footprint": "Package_DFN_QFN:QFN-48_P0.4mm",
                        "x_mm": 30.0,
                        "y_mm": 15.0,
                        "locked": True,
                        "pins": {"1": "VBUS", "2": "GND", "3": "USB_CC1", "4": "USB_CC2"},
                    },
                ],
            }
        )
        errors: list[dict] = []
        warnings: list[dict] = []
        check_ref_identifiers(bad_spec, errors)
        validate_geometry(bad_spec, errors, warnings)
        resolved_pins = {c["ref"]: dict(c["pins"]) for c in bad_spec["components"]}
        resolved_nc = {c["ref"]: set(c.get("nc", [])) for c in bad_spec["components"]}
        validate_circuits(bad_spec, resolved_pins, resolved_nc, {}, warnings)

        err_ids = {e["rule_id"] for e in errors}
        warn_ids = {w["rule_id"] for w in warnings}
        self.assertIn("VAL-COORD-001", err_ids)
        self.assertIn("VAL-MECH-001", err_ids)
        self.assertIn("VAL-KO-001", warn_ids)
        self.assertIn("VAL-CKT-007", warn_ids)
        self.assertIn("VAL-POUR-001", warn_ids)

        # Adding 5.1k CC pull-down resistors to GND resolves VAL-CKT-007
        ok_spec = validate_and_normalize_contract(
            {
                "project": "g4_cc_ok",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "components": [
                    {
                        "ref": "J1",
                        "value": "USB_C",
                        "footprint": "Connector:USB_C",
                        "pins": {"A1": "GND", "A5": "USB_CC1", "B5": "USB_CC2"},
                    },
                    {"ref": "R1", "value": "5.1k", "footprint": "R_0603", "pins": {"1": "USB_CC1", "2": "GND"}},
                    {"ref": "R2", "value": "5.1k", "footprint": "R_0603", "pins": {"1": "USB_CC2", "2": "GND"}},
                ],
            }
        )
        dv_ok = run_deep_validation(ok_spec, no_kicad_lib=True)
        self.assertNotIn("VAL-CKT-007", {w["rule_id"] for w in dv_ok["warnings"]})


class TestTrackCTraceGeometry(unittest.TestCase):
    def test_octilinear_belly_fanout_and_offgrid_pads(self) -> None:
        # Build 4L board with no-EP LQFP-16 belly footprint at off-grid coordinates + inner pours
        qfp_pads = []
        # Left, right, bottom, top peripheral pads (no center EP)
        nets = [
            "GND", "+3V3", "SIG_A", "SIG_B",
            "SIG_C", "GND", "+3V3", "SIG_D",
            "SIG_A", "SIG_B", "SIG_C", "SIG_D",
        ]
        for i in range(4):
            y_off = -0.75 + i * 0.50
            qfp_pads.append(f'    (pad "{i+1}" smd rect (at -4.1 {y_off:.2f}) (size 1.2 0.28) (layers "F.Cu") (net {i+1} "{nets[i]}"))')
        for i in range(4):
            x_off = -0.75 + i * 0.50
            qfp_pads.append(f'    (pad "{i+5}" smd rect (at {x_off:.2f} 4.1) (size 0.28 1.2) (layers "F.Cu") (net {i+5} "{nets[4+i]}"))')
        for i in range(4):
            y_off = 0.75 - i * 0.50
            qfp_pads.append(f'    (pad "{i+9}" smd rect (at 4.1 {y_off:.2f}) (size 1.2 0.28) (layers "F.Cu") (net {i+9} "{nets[8+i]}"))')

        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "octi_test")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "+3V3") (net 3 "SIG_A") (net 4 "SIG_B")\n'
            '  (net 5 "SIG_C") (net 6 "SIG_D")\n'
            '  (gr_rect (start 0 0) (end 45 35) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "Package_QFP:LQFP-12_Test" (layer "F.Cu") (at 18.07 17.07 0) (property "Reference" "U3")\n'
            + "\n".join(
                [
                    '    (pad "1" smd rect (at -4.1 -0.75) (size 1.2 0.28) (layers "F.Cu") (net 1 "GND"))',
                    '    (pad "2" smd rect (at -4.1 -0.25) (size 1.2 0.28) (layers "F.Cu") (net 2 "+3V3"))',
                    '    (pad "3" smd rect (at -4.1 0.25) (size 1.2 0.28) (layers "F.Cu") (net 3 "SIG_A"))',
                    '    (pad "4" smd rect (at -4.1 0.75) (size 1.2 0.28) (layers "F.Cu") (net 4 "SIG_B"))',
                    '    (pad "5" smd rect (at -0.75 4.1) (size 0.28 1.2) (layers "F.Cu") (net 5 "SIG_C"))',
                    '    (pad "6" smd rect (at -0.25 4.1) (size 0.28 1.2) (layers "F.Cu") (net 1 "GND"))',
                    '    (pad "7" smd rect (at 0.25 4.1) (size 0.28 1.2) (layers "F.Cu") (net 2 "+3V3"))',
                    '    (pad "8" smd rect (at 0.75 4.1) (size 0.28 1.2) (layers "F.Cu") (net 6 "SIG_D"))',
                    '    (pad "9" smd rect (at 4.1 0.75) (size 1.2 0.28) (layers "F.Cu") (net 3 "SIG_A"))',
                    '    (pad "10" smd rect (at 4.1 0.25) (size 1.2 0.28) (layers "F.Cu") (net 4 "SIG_B"))',
                    '    (pad "11" smd rect (at 4.1 -0.25) (size 1.2 0.28) (layers "F.Cu") (net 5 "SIG_C"))',
                    '    (pad "12" smd rect (at 4.1 -0.75) (size 1.2 0.28) (layers "F.Cu") (net 6 "SIG_D"))',
                ]
            )
            + '\n  )\n'
            '  (footprint "R:R_0603" (layer "F.Cu") (at 34.13 12.13 0) (property "Reference" "R1")\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 1 "GND"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.9 0.9) (layers "F.Cu") (net 2 "+3V3"))\n'
            '  )\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 44 1) (xy 44 34) (xy 1 34)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 44 1) (xy 44 34) (xy 1 34)))\n'
            '  )\n'
            '  (zone (net 2) (net_name "+3V3") (layer "In2.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 44 1) (xy 44 34) (xy 1 34)))\n'
            '    (filled_polygon (layer "In2.Cu") (pts (xy 1 1) (xy 44 1) (xy 44 34) (xy 1 34)))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_p = tdir / "octi.kicad_pcb"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            contract = {"netclasses": {"POWER": ["GND", "+3V3"], "LOGIC": ["SIG_A", "SIG_B", "SIG_C", "SIG_D"]}}
            rules = RoutingRules.from_sources(pcb_p, contract=contract)
            root = _sexp.parse_sexp(pcb_text)
            rep = route_pcb_astar(root, rules, contract=contract)
            self.assertEqual(rep["failed_connections"], [], msg=rep)
            self.assertGreaterEqual(rep.get("belly_vias_placed", 0), 1)

            non_oct: list[tuple[str, tuple[float, float], tuple[float, float], float]] = []
            for seg in _sexp.find_all_sub(root, "segment"):
                st = _sexp.parse_xy(_sexp.find_sub(seg, "start"))
                en = _sexp.parse_xy(_sexp.find_sub(seg, "end"))
                if st and en and not _is_octilinear_seg(st, en, tol_deg=0.75):
                    ang = math.degrees(math.atan2(en[1] - st[1], en[0] - st[0])) % 45.0
                    non_oct.append(("seg", st, en, round(min(ang, 45.0 - ang), 3)))
            self.assertEqual(non_oct, [], msg=f"Found non-octilinear segments: {non_oct}")

    def test_equalize_diff_pair_uniform_meanders_min_amp_040mm(self) -> None:
        pcb_text = (
            '(kicad_pcb (version 20240108) (generator "meander_041")\n'
            '  (general (thickness 1.6))\n'
            '  (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "USB_D_P") (net 3 "USB_D_N")\n'
            '  (gr_rect (start 0 0) (end 60 35) (stroke (width 0.1)) (layer "Edge.Cuts"))\n'
            '  (footprint "J:USB" (layer "F.Cu") (at 8 15 0) (property "Reference" "J1")\n'
            '    (pad "1" smd rect (at 0 -1.5) (size 0.8 0.5) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 1.5) (size 0.8 0.5) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '  )\n'
            '  (footprint "U:MCU" (layer "F.Cu") (at 38 15 0) (property "Reference" "U1")\n'
            '    (pad "1" smd rect (at 0 -1.5) (size 0.8 0.5) (layers "F.Cu") (net 2 "USB_D_P"))\n'
            '    (pad "2" smd rect (at 0 4.5) (size 0.8 0.5) (layers "F.Cu") (net 3 "USB_D_N"))\n'
            '  )\n'
            '  (zone (net 1) (net_name "GND") (layer "In1.Cu")\n'
            '    (polygon (pts (xy 1 1) (xy 59 1) (xy 59 34) (xy 1 34)))\n'
            '    (filled_polygon (layer "In1.Cu") (pts (xy 1 1) (xy 59 1) (xy 59 34) (xy 1 34)))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_p = tdir / "diff.kicad_pcb"
            pcb_p.write_text(pcb_text, encoding="utf-8")
            contract = {"netclasses": {"POWER": ["GND"], "USB_DIFF": ["USB_D_P", "USB_D_N"]}}
            rules = RoutingRules.from_sources(pcb_p, contract=contract)
            root = _sexp.parse_sexp(pcb_text)
            rep = route_pcb_astar(root, rules, contract=contract)
            self.assertEqual(rep["failed_connections"], [])
            self.assertEqual(len(rep["diff_pairs"]), 1)
            self.assertLessEqual(rep["diff_pairs"][0]["skew_mm"], rep["diff_pairs"][0]["limit_mm"])

            # Verify every meander excursion step (flat-to-baseline perpendicular distance) >= 0.40 mm
            net_id_to_name: dict[int, str] = {}
            for net_node in _sexp.find_all_sub(root, "net"):
                if len(net_node) >= 3:
                    try:
                        net_id_to_name[int(net_node[1])] = str(net_node[2])
                    except (TypeError, ValueError):
                        pass

            # Reconstruct connected polyline chains for USB_D_P segments grouped by layer
            by_layer_segs: dict[str, list[tuple[tuple[float, float], tuple[float, float]]]] = {}
            for seg in _sexp.find_all_sub(root, "segment"):
                net_sub = _sexp.find_sub(seg, "net")
                ly_sub = _sexp.find_sub(seg, "layer")
                st = _sexp.parse_xy(_sexp.find_sub(seg, "start"))
                en = _sexp.parse_xy(_sexp.find_sub(seg, "end"))
                if not net_sub or not ly_sub or not st or not en:
                    continue
                net_name = net_id_to_name.get(int(net_sub[1]), "")
                if net_name != "USB_D_P":
                    continue
                by_layer_segs.setdefault(str(ly_sub[1]), []).append(((round(st[0], 4), round(st[1], 4)), (round(en[0], 4), round(en[1], 4))))

            def _extract_chains(edges: list[tuple[tuple[float, float], tuple[float, float]]]) -> list[list[tuple[float, float]]]:
                adj: dict[tuple[float, float], list[tuple[int, tuple[float, float]]]] = {}
                for ei, (u, v) in enumerate(edges):
                    adj.setdefault(u, []).append((ei, v))
                    adj.setdefault(v, []).append((ei, u))
                used: set[int] = set()
                chains: list[list[tuple[float, float]]] = []
                starts = [pt for pt, nbrs in adj.items() if len(nbrs) != 2] + list(adj.keys())
                for s_pt in starts:
                    for ei, nxt in adj.get(s_pt, []):
                        if ei in used:
                            continue
                        used.add(ei)
                        chain = [s_pt, nxt]
                        cur = nxt
                        while len(adj.get(cur, [])) == 2:
                            progressed = False
                            for nei, nnxt in adj[cur]:
                                if nei not in used:
                                    used.add(nei)
                                    chain.append(nnxt)
                                    cur = nnxt
                                    progressed = True
                                    break
                            if not progressed:
                                break
                        chains.append(chain)
                return chains

            amps: list[float] = []
            all_chains: list[list[tuple[float, float]]] = []
            for edges in by_layer_segs.values():
                for pts in _extract_chains(edges):
                    all_chains.append(pts)
                    for i in range(len(pts) - 3):
                        a, b, c, d = pts[i], pts[i + 1], pts[i + 2], pts[i + 3]
                        abx, aby = b[0] - a[0], b[1] - a[1]
                        bcx, bcy = c[0] - b[0], c[1] - b[1]
                        cdx, cdy = d[0] - c[0], d[1] - c[1]
                        lab, lbc, lcd = math.hypot(abx, aby), math.hypot(bcx, bcy), math.hypot(cdx, cdy)
                        if lab > 0.2 and lbc > 0.1 and lcd > 0.2:
                            # Trapezoid trombone lobe: a->b rises 45 deg, b->c is flat, c->d drops 45 deg
                            ang_ab = round(math.degrees(math.atan2(aby, abx)) % 45.0, 2)
                            ang_cd = round(math.degrees(math.atan2(cdy, cdx)) % 45.0, 2)
                            if (abs(ang_ab) <= 1.0 or abs(ang_ab - 45.0) <= 1.0) and (abs(ang_cd) <= 1.0 or abs(ang_cd - 45.0) <= 1.0):
                                ad_l = math.hypot(d[0] - a[0], d[1] - a[1])
                                if ad_l > 1e-4:
                                    ux, uy = (d[0] - a[0]) / ad_l, (d[1] - a[1]) / ad_l
                                    amp = abs((b[0] - a[0]) * (-uy) + (b[1] - a[1]) * ux)
                                    if 0.05 < amp < 3.0 and (abx * cdx + aby * cdy) < lab * lcd * 0.5:
                                        amps.append(round(amp, 4))
            self.assertGreaterEqual(len(amps), 1, msg=f"Expected uniform meanders on USB_D_P, chains={all_chains}")
            for amp in amps:
                self.assertGreaterEqual(amp, 0.40 - 1e-3, msg=f"Meander amplitude {amp} < 0.40 mm")


class TestTrackDDocsCalibration(unittest.TestCase):
    def test_references_and_skill_md_industry_standards(self) -> None:
        jlc_md = (REFS_DIR / "jlcpcb_smt_rules.md").read_text(encoding="utf-8")
        hs_md = (REFS_DIR / "high_speed_rf_emc_rules.md").read_text(encoding="utf-8")
        skill_md = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")

        for tok in ("0.127 mm", "0.30 / 0.60 mm", "0.09 mm", "0.30 / 0.45 mm", "POFV", "Via Tenting", "0.30 mm", "1.0–1.5 mm"):
            self.assertIn(tok, jlc_md, msg=f"Missing '{tok}' in jlcpcb_smt_rules.md")

        for tok in ("3–6 mm", "4.2–4.4", "60", "1.5–2.0 mm", "1500 Vrms", "Guard Ring", "partitioning", "1.0 mm", "1.5 mm"):
            self.assertIn(tok, hs_md, msg=f"Missing '{tok}' in high_speed_rf_emc_rules.md")

        self.assertIn("scripts/import_pkg_pinout.py", skill_md)
        self.assertIn("multi-unit `.kicad_sym`", skill_md)
        self.assertIn("1.0 mm", skill_md)
        self.assertIn("1.5 mm", skill_md)


class TestCiCompatAndReplacementAdvisory(unittest.TestCase):
    def test_kicad_pro_default_netclass_inherits_fab_clearance(self) -> None:
        for mode, expected_clr, expected_w in (("jlcpcb-2l", 0.15, 0.2), ("diy-water-wash", 0.6, 0.8)):
            spec = {
                "project": f"def_clr_{mode}",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 1 if mode == "diy-water-wash" else 2},
                "fab": {"mode": mode},
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "SIG1", "2": "GND"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "pins": {"1": "SIG1", "2": "GND"}},
                ],
            }
            norm = validate_and_normalize_contract(spec)
            fab_rules = calc_impedance.compute_fab_rules(norm)

            pro_built = build_kicad_pro(norm, fab_rules=fab_rules)
            by_name_built = {c["name"]: c for c in pro_built["net_settings"]["classes"]}
            self.assertAlmostEqual(float(by_name_built["Default"]["clearance"]), expected_clr, places=4)
            self.assertAlmostEqual(float(by_name_built["Default"]["track_width"]), expected_w, places=4)
            self.assertAlmostEqual(float(by_name_built["DEFAULT"]["clearance"]), expected_clr, places=4)

            pro_updated = calc_impedance.update_kicad_pro_netclasses(
                {"net_settings": {"classes": [{"name": "Default"}]}},
                fab_rules["netclass_settings"],
            )
            by_name_upd = {c["name"]: c for c in pro_updated["net_settings"]["classes"]}
            self.assertAlmostEqual(float(by_name_upd["Default"]["clearance"]), expected_clr, places=4)
            self.assertAlmostEqual(float(by_name_upd["Default"]["track_width"]), expected_w, places=4)

    @staticmethod
    def _empty_reports() -> tuple[dict, dict]:
        return (
            {"present": True, "cli_failed": False, "error_count": 0, "warning_count": 0, "violations": []},
            {"present": True, "cli_failed": False, "error_count": 0, "warning_count": 0, "unconnected_count": 0, "violations": [], "unconnected_items": []},
        )

    def test_replacement_advisory_mass_stall_with_unlocked_refs(self) -> None:
        erc, drc = self._empty_reports()
        contract = {
            "net_to_class": {f"SIG_{i}": "LOGIC" for i in range(1, 6)},
            "components": [
                {"ref": "U1", "locked": False, "pins": {str(i): f"SIG_{i}" for i in range(1, 6)}},
                {"ref": "R1", "locked": False, "pins": {"1": "SIG_1", "2": "SIG_2"}},
                {"ref": "J1", "locked": True, "pins": {"1": "SIG_3"}},
            ],
        }
        conn = {
            "incomplete_nets": [
                {"net": f"SIG_{i}", "islands_count": 2, "min_gap_mm": 3.0, "islands": [{"anchor_mm": [10.0, 10.0]}]}
                for i in range(1, 6)
            ],
            "unfilled_pour_zones": [],
            "same_layer_shorts": [],
        }
        sugs = build_repair_suggestions(
            deep_validation=None, erc_report=erc, drc_report=drc, connectivity=conn,
            diy_errors=[], si_report=None, fab_mode="jlcpcb-4l-highspeed",
            routing_stage={"astar": {"failed_connections": [], "diff_pairs": []}}, contract=contract,
        )
        rep_sugs = [s for s in sugs if s.get("code") == "REOPTIMIZE_PLACEMENT"]
        self.assertEqual(len(rep_sugs), 1, msg=sugs)
        self.assertIn("U1", rep_sugs[0]["target"])
        self.assertIn("--reoptimize-placement", rep_sugs[0]["suggested_action"])

    def test_replacement_advisory_diff_pair_failure(self) -> None:
        erc, drc = self._empty_reports()
        contract = {
            "net_to_class": {"ETH_RX_P": "ETH_DIFF", "ETH_RX_N": "ETH_DIFF"},
            "components": [
                {"ref": "U_PHY", "locked": False, "pins": {"1": "ETH_RX_P", "2": "ETH_RX_N"}},
                {"ref": "J_RJ45", "locked": True, "pins": {"1": "ETH_RX_P", "2": "ETH_RX_N"}},
            ],
        }
        conn = {
            "incomplete_nets": [
                {"net": "ETH_RX_P", "islands_count": 2, "min_gap_mm": 5.0, "islands": [{"anchor_mm": [20.0, 20.0]}]},
            ],
            "unfilled_pour_zones": [],
            "same_layer_shorts": [],
        }
        sugs = build_repair_suggestions(
            deep_validation=None, erc_report=erc, drc_report=drc, connectivity=conn,
            diy_errors=[], si_report=None, fab_mode="jlcpcb-4l-highspeed",
            routing_stage={"astar": {"failed_connections": [{"net": "ETH_RX_P"}], "diff_pairs": [{"pair": "ETH_RX", "p_net": "ETH_RX_P", "n_net": "ETH_RX_N", "routed": False}]}},
            contract=contract,
        )
        rep_sugs = [s for s in sugs if s.get("code") == "REOPTIMIZE_PLACEMENT"]
        self.assertEqual(len(rep_sugs), 1, msg=sugs)
        self.assertIn("U_PHY", rep_sugs[0]["target"])

    def test_replacement_advisory_all_locked_emits_locked_congestion(self) -> None:
        erc, drc = self._empty_reports()
        contract = {
            "net_to_class": {f"N_{i}": "LOGIC" for i in range(1, 6)},
            "components": [
                {"ref": "U1", "locked": True, "pins": {str(i): f"N_{i}" for i in range(1, 6)}},
                {"ref": "J1", "locked": True, "pins": {"1": "N_1"}},
            ],
        }
        conn = {
            "incomplete_nets": [
                {"net": f"N_{i}", "islands_count": 2, "min_gap_mm": 4.0, "islands": [{"anchor_mm": [15.0, 15.0]}]}
                for i in range(1, 6)
            ],
            "unfilled_pour_zones": [],
            "same_layer_shorts": [],
        }
        sugs = build_repair_suggestions(
            deep_validation=None, erc_report=erc, drc_report=drc, connectivity=conn,
            diy_errors=[], si_report=None, fab_mode="jlcpcb-4l-highspeed",
            routing_stage={"astar": {"failed_connections": [], "diff_pairs": []}}, contract=contract,
        )
        locked_sugs = [s for s in sugs if s.get("code") == "PLACEMENT_LOCKED_CONGESTION"]
        self.assertEqual(len(locked_sugs), 1, msg=sugs)
        self.assertEqual([s for s in sugs if s.get("code") == "REOPTIMIZE_PLACEMENT"], [])
        self.assertIn("U1", locked_sugs[0]["target"])

    def test_replacement_advisory_not_triggered_on_small_stall_or_unfilled_pour(self) -> None:
        erc, drc = self._empty_reports()
        contract = {
            "net_to_class": {f"N_{i}": "LOGIC" for i in range(1, 6)},
            "components": [
                {"ref": "U1", "locked": False, "pins": {str(i): f"N_{i}" for i in range(1, 6)}},
            ],
        }
        small_conn = {
            "incomplete_nets": [
                {"net": f"N_{i}", "islands_count": 2, "min_gap_mm": 2.0, "islands": [{"anchor_mm": [10.0, 10.0]}]}
                for i in range(1, 5)
            ],
            "unfilled_pour_zones": [],
            "same_layer_shorts": [],
        }
        sugs_small = build_repair_suggestions(
            deep_validation=None, erc_report=erc, drc_report=drc, connectivity=small_conn,
            diy_errors=[], si_report=None, fab_mode="jlcpcb-2l",
            routing_stage={"astar": {"failed_connections": [], "diff_pairs": []}}, contract=contract,
        )
        self.assertEqual(
            [s for s in sugs_small if s.get("code") in ("REOPTIMIZE_PLACEMENT", "PLACEMENT_LOCKED_CONGESTION")],
            [],
        )

        pour_conn = {
            "incomplete_nets": [
                {"net": f"N_{i}", "islands_count": 2, "min_gap_mm": 2.0, "islands": [{"anchor_mm": [10.0, 10.0]}]}
                for i in range(1, 6)
            ],
            "unfilled_pour_zones": [{"net": f"N_{i}", "layer": "In1.Cu"} for i in range(1, 6)],
            "same_layer_shorts": [],
        }
        sugs_pour = build_repair_suggestions(
            deep_validation=None, erc_report=erc, drc_report=drc, connectivity=pour_conn,
            diy_errors=[], si_report=None, fab_mode="jlcpcb-4l-highspeed",
            routing_stage={"astar": {"failed_connections": [{"net": f"N_{i}"} for i in range(1, 6)], "diff_pairs": []}},
            contract=contract,
        )
        self.assertEqual(
            [s for s in sugs_pour if s.get("code") in ("REOPTIMIZE_PLACEMENT", "PLACEMENT_LOCKED_CONGESTION")],
            [],
        )


if __name__ == "__main__":
    unittest.main()
