#!/usr/bin/env python3
"""Comprehensive unit and integration tests for scripts/scaffold_kicad.py (M5)."""

from __future__ import annotations

import ast
import json
import os
import random
import re
import shutil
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

from scripts import _sexp  # noqa: E402
from scripts import audit_si_emc  # noqa: E402
from scripts import kicad_gate  # noqa: E402
from scripts import optimize_placement as opt  # noqa: E402
from scripts import scaffold_kicad as sk  # noqa: E402

KICAD_CLI_CANDIDATES = (
    shutil.which("kicad-cli"),
    r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\8.0\bin\kicad-cli.exe",
)

LOCAL_KICAD_FP_DIRS = (
    r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
    r"C:\Program Files\KiCad\9.0\share\kicad\footprints",
    r"C:\Program Files\KiCad\8.0\share\kicad\footprints",
    "/usr/share/kicad/footprints",
)


def _find_kicad_cli() -> str | None:
    for cand in KICAD_CLI_CANDIDATES:
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def _find_local_kicad_fp_dir() -> Path | None:
    for cand in LOCAL_KICAD_FP_DIRS:
        p = Path(cand)
        if p.is_dir():
            return p
    return None


def _collect_uuids(node: object) -> list[str]:
    found: list[str] = []
    if isinstance(node, list):
        if len(node) >= 2 and node[0] == "uuid" and isinstance(node[1], str):
            found.append(str(node[1]))
        else:
            for item in node:
                found.extend(_collect_uuids(item))
    return found


def _write_json(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _sample_contract() -> dict:
    return {
        "project": "sensor_node",
        "board": {
            "width_mm": 80.0,
            "height_mm": 60.0,
            "origin_mm": [0.0, 0.0],
            "thickness_mm": 1.6,
            "layers": 4,
            "outline": "rect",
        },
        "netclasses": {
            "POWER": ["GND", "+3V3"],
            "RF_50": ["RF_ANT"],
            "SPI": ["SPI_CLK", "SPI_MOSI"],
        },
        "components": [
            {
                "ref": "R1",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "lib_id": "Device:R",
                "x_mm": 20.0,
                "y_mm": 15.0,
                "rot_deg": 90.0,
                "layer": "F.Cu",
                "pins": {"1": "+3V3", "2": "SIG_A"},
                "dnp": False,
            },
            {
                "ref": "R2",
                "value": "4.7k",
                "footprint": "Resistor_SMD:R_0805_2012Metric",
                "lib_id": "Device:R",
                "x_mm": 35.0,
                "y_mm": 20.0,
                "rot_deg": 45.0,
                "layer": "B.Cu",
                "pins": {"1": "SIG_A", "2": "GND"},
                "dnp": True,
            },
            {
                "ref": "U1",
                "value": "MCU_SOIC8",
                "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                "lib_id": "Custom:SOIC8",
                "x_mm": 50.0,
                "y_mm": 30.0,
                "rot_deg": 0.0,
                "layer": "F.Cu",
                "pins": ["GND", "+3V3", "SIG_A", "RF_ANT", "", "SPI_CLK", "SPI_MOSI", "GND"],
                "dnp": False,
            },
        ],
        "mounting_holes": [
            {"ref": "H1", "x_mm": 5.0, "y_mm": 5.0, "drill_mm": 3.2},
            [75.0, 55.0],
        ],
        "keepouts": [
            {
                "name": "RF_KEEPOUT",
                "x1_mm": 60.0,
                "y1_mm": 0.0,
                "x2_mm": 80.0,
                "y2_mm": 20.0,
                "layers": ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"],
            }
        ],
    }


class TestStdlibOnlyAndDualImport(unittest.TestCase):
    def test_stdlib_only_imports_in_scaffold_kicad(self) -> None:
        files = [SCRIPTS_DIR / "scaffold_kicad.py", *sorted((SCRIPTS_DIR / "_scaffold").glob("*.py"))]
        allowed = set(sys.stdlib_module_names) | {
            "_sexp",
            "scripts._sexp",
            "_kicad_env",
            "scripts._kicad_env",
            "_scaffold",
            "scripts._scaffold",
            "calc_impedance",
            "scripts",
            "__future__",
        }
        allowed_rel = {
            "_sexp",
            "_kicad_env",
            "_scaffold",
            "_scaffold.mcu_extract",
            "mcu_extract",
            "contract",
            "footprints",
            "generators",
            "symbols",
            "deep_validate",
            "_validate_schema",
            "_validate_geometry",
            "_validate_circuits",
            "calc_impedance",
            "netclasses",
        }
        for fpath in files:
            src = fpath.read_text(encoding="utf-8")
            tree = ast.parse(src)
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        mod_name = node.module or ""
                        self.assertIn(mod_name, allowed_rel, msg=f"Unexpected relative import in {fpath.name}: {mod_name}")
                    elif node.module:
                        imported.add(node.module.split(".")[0])
            disallowed = imported - allowed
            self.assertFalse(disallowed, msg=f"Non-stdlib imports in {fpath.name}: {disallowed}")

    def test_dual_import_styles_in_subprocess(self) -> None:
        cmds = [
            "import sys; sys.path.insert(0, 'scripts'); import scaffold_kicad, _sexp; assert scaffold_kicad.parse_sexp is _sexp.parse_sexp",
            "from scripts import scaffold_kicad, _sexp; assert scaffold_kicad.dump_sexp is _sexp.dump_sexp",
        ]
        for code in cmds:
            res = subprocess.run(
                [sys.executable, "-c", code],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=f"Import check failed ({code}): {res.stderr}")


class TestContractValidationAndCliErrors(unittest.TestCase):
    def _run_cli(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_all_canonical_netclasses_accepted_and_noncanonical_rejected(self) -> None:
        base = _sample_contract()
        base["netclasses"] = {nc: [f"NET_{idx}"] for idx, nc in enumerate(sk.CANONICAL_NETCLASSES)}
        normalized = sk.validate_and_normalize_contract(base)
        self.assertEqual(set(normalized["netclasses"].keys()), set(sk.CANONICAL_NETCLASSES))

        bad = _sample_contract()
        bad["netclasses"] = {"CUSTOM_BOGUS_CLASS": ["SIG_A"]}
        with self.assertRaises(ValueError):
            sk.validate_and_normalize_contract(bad)

        with tempfile.TemporaryDirectory() as tmp:
            bad_path = _write_json(Path(tmp) / "bad.json", bad)
            res = self._run_cli(["--contract", str(bad_path), "--out-dir", str(Path(tmp) / "out")])
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)

    def test_invalid_cli_args_and_malformed_contracts_exit_1_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            valid_json = _write_json(tdir / "ok.json", _sample_contract())
            bad_json = tdir / "malformed.json"
            bad_json.write_text("{not valid json", encoding="utf-8")

            invalid_board = _sample_contract()
            invalid_board["board"]["width_mm"] = -10.0
            bad_board_json = _write_json(tdir / "bad_board.json", invalid_board)

            invalid_poly = _sample_contract()
            invalid_poly["board"]["outline"] = "poly"
            invalid_poly["board"]["outline_points_mm"] = [[0, 0], [10, 0]]
            bad_poly_json = _write_json(tdir / "bad_poly.json", invalid_poly)

            cases = [
                [],
                ["--contract", str(valid_json)],
                ["--contract", str(valid_json), "--out-sch", str(tdir / "a.kicad_sch")],
                ["--contract", str(valid_json), "--out-dir", str(tdir / "out"), "--out-sch", str(tdir / "a.kicad_sch"), "--out-pcb", str(tdir / "a.kicad_pcb")],
                ["--contract", str(tdir / "missing.json"), "--out-dir", str(tdir / "out")],
                ["--contract", str(bad_json), "--out-dir", str(tdir / "out")],
                ["--contract", str(bad_board_json), "--out-dir", str(tdir / "out")],
                ["--contract", str(bad_poly_json), "--out-dir", str(tdir / "out")],
            ]
            for argv in cases:
                res = self._run_cli(argv)
                self.assertEqual(res.returncode, 1, msg=f"Expected exit 1 for {argv}, got {res.returncode}\n{res.stdout}\n{res.stderr}")
                self.assertIn("[FAIL]", res.stdout)
                self.assertNotIn("Traceback", res.stderr)

    def test_tolerant_contract_variations(self) -> None:
        contract = {
            "project": "tolerant",
            "board": {
                "outline": "polygon",
                "outline_points_mm": [{"x": 0, "y": 0}, [50, 0], [50, 40], [0, 40]],
                "layers": 2,
            },
            "components": [
                {
                    "ref": "J1",
                    "value": "CONN_3",
                    "footprint": "Connector_PinHeader_2.54mm:PinHeader_1x03_P2.54mm_Vertical",
                    "pins": [{"pin": "1", "net": "VCC"}, {"pin": "2", "net": "SIG"}, {"pin": "3", "net": None}],
                },
                {
                    "ref": "R1",
                    "value": "1k",
                    "footprint": "R_0603",
                    "pins": ["VCC", "GND"],
                },
            ],
            "mounting_holes": [[4.0, 4.0]],
            "keepouts": [[10.0, 10.0, 20.0, 20.0], {"x_mm": 25.0, "y_mm": 10.0, "width_mm": 5.0, "height_mm": 5.0}],
        }
        norm = sk.validate_and_normalize_contract(contract)
        self.assertEqual(norm["board"]["outline"], "poly")
        self.assertAlmostEqual(norm["board"]["width_mm"], 50.0)
        self.assertAlmostEqual(norm["board"]["height_mm"], 40.0)
        self.assertEqual(norm["components"][0]["pins"], {"1": "VCC", "2": "SIG", "3": ""})
        self.assertEqual(norm["components"][1]["pins"], {"1": "VCC", "2": "GND"})
        self.assertEqual(norm["mounting_holes"][0]["ref"], "H1")
        self.assertEqual(len(norm["keepouts"]), 2)


class TestSexpStructureUuidsAndOutlines(unittest.TestCase):
    def test_utf8_no_bom_roundtrip_uuids_nets_layers_keepouts_and_out_sch_pcb(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract = _sample_contract()
            cpath = _write_json(tdir / "contract.json", contract)
            out_sch = tdir / "custom" / "board.kicad_sch"
            out_pcb = tdir / "custom" / "board.kicad_pcb"

            outputs = sk.scaffold_from_contract(
                cpath,
                out_sch=out_sch,
                out_pcb=out_pcb,
                no_kicad_lib=True,
            )
            self.assertEqual(outputs["sch"], out_sch)
            self.assertEqual(outputs["pcb"], out_pcb)
            self.assertTrue(out_sch.is_file())
            self.assertTrue(out_pcb.is_file())
            self.assertTrue(out_pcb.with_suffix(".kicad_pro").is_file())

            for path in (out_sch, out_pcb, out_pcb.with_suffix(".kicad_pro")):
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), msg=f"Unexpected UTF-8 BOM in {path}")

            sch_ast = _sexp.parse_sexp(out_sch.read_text(encoding="utf-8"))
            pcb_ast = _sexp.parse_sexp(out_pcb.read_text(encoding="utf-8"))

            import _kicad_env

            fmt = _kicad_env.kicad_format_profile()
            self.assertEqual(sch_ast[0], "kicad_sch")
            self.assertEqual(_sexp.find_sub(sch_ast, "version"), ["version", str(fmt["sch_version"])])
            self.assertEqual(pcb_ast[0], "kicad_pcb")
            self.assertEqual(_sexp.find_sub(pcb_ast, "version"), ["version", str(fmt["pcb_version"])])

            # UUIDv4 format & global uniqueness across sch + pcb
            sch_uuids = _collect_uuids(sch_ast)
            pcb_uuids = _collect_uuids(pcb_ast)
            all_uuids = sch_uuids + pcb_uuids
            self.assertGreater(len(sch_uuids), 10)
            self.assertGreater(len(pcb_uuids), 10)
            for u in all_uuids:
                self.assertRegex(u, sk.UUID4_RE)
            self.assertEqual(len(all_uuids), len(set(all_uuids)), msg="Duplicate UUIDv4 detected")

            # 4-layer ordinal ordering: 0, 1, 2, 31
            layers_node = _sexp.find_sub(pcb_ast, "layers")
            copper_ordinals = [
                (int(entry[0]), str(entry[1]), str(entry[2]))
                for entry in layers_node[1:]
                if isinstance(entry, list) and str(entry[1]).endswith(".Cu")
            ]
            self.assertEqual(
                copper_ordinals,
                [
                    (0, "F.Cu", "signal"),
                    (1, "In1.Cu", "power"),
                    (2, "In2.Cu", "power"),
                    (31, "B.Cu", "signal"),
                ],
            )

            # Sequential nets
            nets = [(int(n[1]), str(n[2])) for n in _sexp.find_all_sub(pcb_ast, "net")]
            self.assertEqual(nets[0], (0, ""))
            net_names = [name for _, name in nets]
            for expected in ("GND", "+3V3", "RF_ANT", "SPI_CLK", "SPI_MOSI", "SIG_A"):
                self.assertIn(expected, net_names)
            self.assertEqual([idx for idx, _ in nets], list(range(len(nets))))

            # Edge.Cuts gr_rect
            gr_rects = [g for g in _sexp.find_all_sub(pcb_ast, "gr_rect") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"]
            self.assertEqual(len(gr_rects), 1)

            # Keepout zone
            zones = _sexp.find_all_sub(pcb_ast, "zone")
            self.assertEqual(len(zones), 1)
            self.assertIsNotNone(_sexp.find_sub(zones[0], "keepout"))

            # Mounting holes locked + NPTH H1 has no non-zero net
            fps = _sexp.find_all_sub(pcb_ast, "footprint")
            by_ref = {}
            for fp in fps:
                for p in _sexp.find_all_sub(fp, "property"):
                    if p[1] == "Reference":
                        by_ref[str(p[2])] = fp
                        break
            self.assertEqual(set(by_ref.keys()), {"R1", "R2", "U1", "H1", "H2"})
            self.assertEqual(_sexp.find_sub(by_ref["H1"], "locked"), ["locked", "yes"])
            self.assertEqual(_sexp.find_sub(by_ref["H2"], "locked"), ["locked", "yes"])
            h1_pad = _sexp.find_sub(by_ref["H1"], "pad")
            self.assertEqual(str(h1_pad[2]), "np_thru_hole")
            self.assertIsNone(_sexp.find_sub(h1_pad, "net"))

            # R2 DNP + B.Cu mirroring + rotation composition
            r2 = by_ref["R2"]
            self.assertEqual(_sexp.find_sub(r2, "layer"), ["layer", "B.Cu"])
            r2_attr = _sexp.find_sub(r2, "attr")
            self.assertIn("dnp", [str(t) for t in r2_attr[1:]])
            for prop in _sexp.find_all_sub(r2, "property"):
                effects = _sexp.find_sub(prop, "effects")
                justify = _sexp.find_sub(effects, "justify")
                self.assertIn("mirror", justify[1:])
                self.assertTrue(str(_sexp.find_sub(prop, "layer")[1]).startswith("B."))
            r2_pads = _sexp.find_all_sub(r2, "pad")
            for p in r2_pads:
                at_node = _sexp.find_sub(p, "at")
                self.assertAlmostEqual(float(at_node[3]), 45.0)
                layers_sub = _sexp.find_sub(p, "layers")
                self.assertTrue(all(str(x).startswith("B.") for x in layers_sub[1:]))

            # R1 rotation composition on F.Cu (pad_rot = 90)
            r1_pads = _sexp.find_all_sub(by_ref["R1"], "pad")
            self.assertAlmostEqual(float(_sexp.find_sub(r1_pads[0], "at")[3]), 90.0)
            self.assertEqual(str(_sexp.find_sub(r1_pads[0], "net")[2]), "+3V3")

            # Schematic checks: deduplicated lib_symbols with unified pin sets, global_label, no_connect, 2.54mm grid
            lib_syms = _sexp.find_sub(sch_ast, "lib_symbols")
            lib_ids = [str(s[1]) for s in _sexp.find_all_sub(lib_syms, "symbol")]
            self.assertEqual(lib_ids, ["Device:R", "Custom:SOIC8"])
            self.assertEqual(len(_sexp.find_all_sub(sch_ast, "no_connect")), 1)
            glabels = _sexp.find_all_sub(sch_ast, "global_label")
            self.assertEqual(len(glabels), 11)
            for wire in _sexp.find_all_sub(sch_ast, "wire"):
                pts = _sexp.find_sub(wire, "pts")
                xy0 = _sexp.parse_xy(pts[1])
                xy1 = _sexp.parse_xy(pts[2])
                self.assertAlmostEqual(abs(xy1[0] - xy0[0]), 2.54, places=3)
                self.assertAlmostEqual(abs(xy1[1] - xy0[1]), 0.0, places=3)

            # Companion .kicad_pro preserves Default + canonical NetClasses
            pro_data = json.loads(out_pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
            class_names = [c["name"] for c in pro_data["net_settings"]["classes"]]
            self.assertEqual(class_names[0], "Default")
            for nc in sk.CANONICAL_NETCLASSES:
                self.assertIn(nc, class_names)
            self.assertEqual(pro_data["net_settings"]["netclass_assignments"]["GND"], ["POWER"])
            self.assertEqual(pro_data["net_settings"]["netclass_assignments"]["RF_ANT"], ["RF_50"])

    def test_polygonal_edge_cuts_and_shared_lib_id_unified_pins(self) -> None:
        contract = {
            "project": "poly_board",
            "board": {
                "layers": 2,
                "outline": "poly",
                "outline_points_mm": [[0.0, 0.0], [60.0, 0.0], [60.0, 40.0], [20.0, 40.0], [0.0, 20.0]],
            },
            "components": [
                {
                    "ref": "U1",
                    "value": "PART_A",
                    "footprint": "Package_DIP:DIP-4_W7.62mm",
                    "lib_id": "Custom:SharedIC",
                    "x_mm": 30.0,
                    "y_mm": 20.0,
                    "pins": {"1": "VCC", "2": "GND"},
                },
                {
                    "ref": "U2",
                    "value": "PART_B",
                    "footprint": "Package_DIP:DIP-4_W7.62mm",
                    "lib_id": "Custom:SharedIC",
                    "x_mm": 45.0,
                    "y_mm": 20.0,
                    "pins": {"1": "VCC", "3": "SIG_X"},
                },
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            cpath = _write_json(Path(tmp) / "poly.json", contract)
            outputs = sk.scaffold_from_contract(cpath, out_dir=Path(tmp) / "out", no_kicad_lib=True)
            pcb_ast = _sexp.parse_sexp(outputs["pcb"].read_text(encoding="utf-8"))
            sch_ast = _sexp.parse_sexp(outputs["sch"].read_text(encoding="utf-8"))

            gr_polys = [g for g in _sexp.find_all_sub(pcb_ast, "gr_poly") if _sexp.find_sub(g, "layer")[1] == "Edge.Cuts"]
            self.assertEqual(len(gr_polys), 1)
            layers_node = _sexp.find_sub(pcb_ast, "layers")
            copper = [str(e[1]) for e in layers_node[1:] if isinstance(e, list) and str(e[1]).endswith(".Cu")]
            self.assertEqual(copper, ["F.Cu", "B.Cu"])

            # Unified pins across SharedIC: 1, 2, 3
            lib_sym = _sexp.find_sub(_sexp.find_sub(sch_ast, "lib_symbols"), "symbol")
            unit_sub = [s for s in _sexp.find_all_sub(lib_sym, "symbol") if str(s[1]).endswith("_1_1")][0]
            self.assertEqual(len(_sexp.find_all_sub(unit_sub, "pin")), 3)
            # U1 misses pin 3, U2 misses pin 2 -> 2 no_connects
            self.assertEqual(len(_sexp.find_all_sub(sch_ast, "no_connect")), 2)


class TestFootprintLibraryLookupAndFallback(unittest.TestCase):
    MOCK_MOD = """(footprint "MockR"
\t(version 20260206)
\t(generator "kicad-footprint-generator")
\t(layer "F.Cu")
\t(property "Reference" "REF**"
\t\t(at 0 -1.5 0)
\t\t(layer "F.SilkS")
\t\t(effects (font (size 1 1) (thickness 0.15)))
\t)
\t(property "Value" "MockR"
\t\t(at 0 1.5 0)
\t\t(layer "F.Fab")
\t\t(effects (font (size 1 1) (thickness 0.15)))
\t)
\t(property "HiddenMeta" "KeepMeHidden"
\t\t(at 0 0 0)
\t\t(layer "F.SilkS")
\t\t(hide yes)
\t\t(effects (font (size 1 1) (thickness 0.15)))
\t)
\t(attr smd)
\t(fp_rect (start -1.5 -0.9) (end 1.5 0.9) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))
\t(pad "1" smd roundrect (at -0.9 0 15) (size 1.0 1.4) (layers "F.Cu" "F.Mask" "F.Paste"))
\t(pad "2" smd roundrect (at 0.9 0) (size 1.0 1.4) (layers "F.Cu" "F.Mask" "F.Paste"))
)
"""

    def test_mock_pretty_dir_lookup_rotation_mirror_and_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pretty_dir = tdir / "fp_root" / "MockLib.pretty"
            pretty_dir.mkdir(parents=True)
            (pretty_dir / "MockR.kicad_mod").write_text(self.MOCK_MOD, encoding="utf-8")

            contract = {
                "project": "lib_lookup",
                "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 2},
                "components": [
                    {
                        "ref": "R1",
                        "value": "22R",
                        "footprint": "MockLib:MockR",
                        "x_mm": 15.0,
                        "y_mm": 20.0,
                        "rot_deg": 90.0,
                        "layer": "B.Cu",
                        "pins": {"1": "NET_A", "2": "NET_B"},
                    },
                    {
                        "ref": "U1",
                        "value": "MissingQFP",
                        "footprint": "NoSuchLib:QFP-16",
                        "x_mm": 40.0,
                        "y_mm": 20.0,
                        "pins": {str(i): f"P{i}" for i in range(1, 17)},
                    },
                ],
            }
            cpath = _write_json(tdir / "c.json", contract)

            # 1. Explicit --footprints-dir (direct .pretty path)
            out1 = sk.scaffold_from_contract(
                cpath,
                out_dir=tdir / "out1",
                footprints_dirs=[pretty_dir],
            )
            pcb1 = _sexp.parse_sexp(out1["pcb"].read_text(encoding="utf-8"))
            fps = _sexp.find_all_sub(pcb1, "footprint")
            r1 = fps[0]
            u1 = fps[1]

            # Stripped version/generator, preserved (hide yes), added Footprint property & path
            self.assertIsNone(_sexp.find_sub(r1, "version"))
            self.assertIsNone(_sexp.find_sub(r1, "generator"))
            self.assertIsNotNone(_sexp.find_sub(r1, "path"))
            props = {str(p[1]): p for p in _sexp.find_all_sub(r1, "property")}
            self.assertEqual(str(props["Reference"][2]), "R1")
            self.assertEqual(str(props["Value"][2]), "22R")
            self.assertEqual(str(props["Footprint"][2]), "MockLib:MockR")
            self.assertEqual(_sexp.find_sub(props["HiddenMeta"], "hide"), ["hide", "yes"])
            self.assertTrue(str(_sexp.find_sub(props["HiddenMeta"], "layer")[1]).startswith("B."))

            # B.Cu mirrored fp_rect courtyard
            fp_rect = _sexp.find_sub(r1, "fp_rect")
            self.assertEqual(str(_sexp.find_sub(fp_rect, "layer")[1]), "B.CrtYd")
            self.assertAlmostEqual(float(_sexp.find_sub(fp_rect, "start")[2]), 0.9)
            self.assertAlmostEqual(float(_sexp.find_sub(fp_rect, "end")[2]), -0.9)

            # B.Cu angle composition: local (-15) + fp_rot (90) = 75 for pad 1; (0) + 90 = 90 for pad 2
            pads = _sexp.find_all_sub(r1, "pad")
            self.assertAlmostEqual(float(_sexp.find_sub(pads[0], "at")[3]), 75.0)
            self.assertAlmostEqual(float(_sexp.find_sub(pads[1], "at")[3]), 90.0)

            # U1 gracefully fell back to parametric QFP-16
            self.assertEqual(len(_sexp.find_all_sub(u1, "pad")), 16)

            # 2. KICAD10_FOOTPRINT_DIR env var discovery
            with mock.patch.dict(os.environ, {"KICAD10_FOOTPRINT_DIR": str(tdir / "fp_root")}):
                out2 = sk.scaffold_from_contract(cpath, out_dir=tdir / "out2")
            pcb2 = _sexp.parse_sexp(out2["pcb"].read_text(encoding="utf-8"))
            r1_env = _sexp.find_all_sub(pcb2, "footprint")[0]
            props_env = {str(p[1]): p for p in _sexp.find_all_sub(r1_env, "property")}
            self.assertIn("HiddenMeta", props_env)

    def test_parametric_fallback_variants(self) -> None:
        pinheader = sk.build_parametric_footprint_ast(
            "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
            {"1": "VCC", "2": "GND", "3": "TX", "4": "RX"},
        )
        pads = _sexp.find_all_sub(pinheader, "pad")
        self.assertEqual(len(pads), 4)
        self.assertEqual(str(pads[0][2]), "thru_hole")

        r0402 = sk.build_parametric_footprint_ast("Resistor_SMD:R_0402_1005Metric", {"1": "A", "2": "B"})
        r0402_pads = _sexp.find_all_sub(r0402, "pad")
        self.assertAlmostEqual(abs(float(_sexp.find_sub(r0402_pads[0], "at")[1])), 0.51)

    def test_real_local_kicad_library_lookup(self) -> None:
        fp_dir = _find_local_kicad_fp_dir()
        if not fp_dir:
            self.skipTest("Local KiCad standard footprint library not installed")

        with tempfile.TemporaryDirectory() as tmp:
            cpath = _write_json(Path(tmp) / "real.json", _sample_contract())
            outputs = sk.scaffold_from_contract(cpath, out_dir=Path(tmp) / "out", footprints_dirs=[fp_dir])
            pcb_ast = _sexp.parse_sexp(outputs["pcb"].read_text(encoding="utf-8"))
            fps = _sexp.find_all_sub(pcb_ast, "footprint")
            # Real KiCad library R_0805_2012Metric includes descr, tags, and 3D model nodes across KiCad 8/9/10
            # (whereas build_parametric_footprint_ast omits all three)
            descr_node = _sexp.find_sub(fps[0], "descr")
            tags_node = _sexp.find_sub(fps[0], "tags")
            model_node = _sexp.find_sub(fps[0], "model")
            self.assertIsNotNone(descr_node)
            self.assertIn("0805", str(descr_node[1]))
            self.assertIsNotNone(tags_node)
            self.assertIn("resistor", str(tags_node[1]).lower())
            self.assertIsNotNone(model_node)


class TestDownstreamInteroperabilityAndKicadCli(unittest.TestCase):
    def test_interoperability_with_audit_optimize_and_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1. 4-layer board -> audit_si_emc + optimize_placement
            cpath = _write_json(tdir / "board.json", _sample_contract())
            outputs = sk.scaffold_from_contract(cpath, out_dir=tdir / "out", no_kicad_lib=True)
            pcb_path = outputs["pcb"]

            pcb_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            board_data = audit_si_emc.extract_board_data(pcb_ast)
            self.assertAlmostEqual(board_data["board_thickness_mm"], 1.6)
            self.assertEqual(board_data["copper_layers"], ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
            self.assertEqual(len(board_data["footprints"]), 5)
            dnp_map = {fp["ref"]: fp["dnp"] for fp in board_data["footprints"]}
            self.assertFalse(dnp_map["R1"])
            self.assertTrue(dnp_map["R2"])

            problem = opt.extract_placement_problem(pcb_path, set())
            self.assertEqual(len(problem["components"]), 5)
            locked_refs = {c["ref"] for c in problem["components"] if c["locked"]}
            self.assertEqual(locked_refs, {"H1", "H2"})
            base_state = [(c["x"], c["y"], c["rot"]) for c in problem["components"]]
            win_state = opt.run_simulated_annealing(
                problem,
                base_state,
                opt.MODE_WEIGHTS["zero-jumper"],
                random.Random(42),
                iters=120,
            )
            mutated = opt.apply_placement_to_ast(pcb_ast, problem, win_state)
            opt_pcb = tdir / "out" / "opt.kicad_pcb"
            opt_pcb.write_text(_sexp.dump_sexp(mutated) + "\n", encoding="utf-8")
            self.assertGreater(len(opt.extract_placement_problem(opt_pcb, set())["components"]), 0)

            # 1b. Polygonal Edge.Cuts interoperability with optimize_placement
            poly_contract = _sample_contract()
            poly_contract["board"]["outline"] = "poly"
            poly_contract["board"]["outline_points_mm"] = [[0.0, 0.0], [80.0, 0.0], [80.0, 60.0], [20.0, 60.0], [0.0, 40.0]]
            poly_cpath = _write_json(tdir / "poly_board.json", poly_contract)
            poly_out = sk.scaffold_from_contract(poly_cpath, out_dir=tdir / "poly_out", no_kicad_lib=True)
            poly_prob = opt.extract_placement_problem(poly_out["pcb"], set())
            self.assertEqual(len(poly_prob["outline_polygons"]), 1)
            self.assertEqual(len(poly_prob["outline_polygons"][0]), 5)

            # 2. DIY single-sided board with B.Cu component + keepout zone spanning F.Cu/B.Cu
            diy_contract = {
                "project": "diy_board",
                "board": {"width_mm": 60.0, "height_mm": 50.0, "layers": 1, "outline": "rect"},
                "components": [
                    {
                        "ref": "R1",
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 20.0,
                        "y_mm": 20.0,
                        "layer": "B.Cu",
                        "pins": {"1": "GND", "2": "SIG"},
                    }
                ],
                "keepouts": [{"name": "NO_CU", "x1_mm": 40.0, "y1_mm": 0.0, "x2_mm": 60.0, "y2_mm": 20.0, "layers": ["F.Cu", "B.Cu"]}],
            }
            diy_cpath = _write_json(tdir / "diy.json", diy_contract)
            diy_out = sk.scaffold_from_contract(diy_cpath, out_dir=tdir / "diy", no_kicad_lib=True)
            gate_errors = kicad_gate.check_diy_water_wash(diy_out["pcb"], 0.8)
            self.assertEqual(gate_errors, [], msg=f"Keepout zone falsely flagged: {gate_errors}")

    def test_kicad_cli_erc_drc_bom_pos_on_scaffolded_project(self) -> None:
        kicad_cli = _find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = _write_json(tdir / "cli_contract.json", _sample_contract())
            fp_dir = _find_local_kicad_fp_dir()
            outputs = sk.scaffold_from_contract(
                cpath,
                out_dir=tdir / "out",
                footprints_dirs=[fp_dir] if fp_dir else None,
                no_kicad_lib=(fp_dir is None),
            )
            sch_path = outputs["sch"]
            pcb_path = outputs["pcb"]

            erc_json = tdir / "erc.json"
            erc_proc = subprocess.run(
                [kicad_cli, "sch", "erc", "--format", "json", "--severity-error", "--exit-code-violations", "-o", str(erc_json), str(sch_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(erc_proc.returncode, 0, msg=f"ERC failed: {erc_proc.stderr}\n{erc_proc.stdout}")

            bom_csv = tdir / "bom.csv"
            bom_proc = subprocess.run(
                [kicad_cli, "sch", "export", "bom", "-o", str(bom_csv), str(sch_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(bom_proc.returncode, 0, msg=f"BOM export failed: {bom_proc.stderr}")
            self.assertIn("R1", bom_csv.read_text(encoding="utf-8"))

            drc_json = tdir / "drc.json"
            drc_proc = subprocess.run(
                [kicad_cli, "pcb", "drc", "--format", "json", "--severity-error", "-o", str(drc_json), str(pcb_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertIn(drc_proc.returncode, (0, 5), msg=f"DRC failed: {drc_proc.stderr}")
            drc_data = json.loads(drc_json.read_text(encoding="utf-8"))
            self.assertEqual(drc_data.get("violations", []), [])
            self.assertEqual(drc_data.get("schematic_parity", []), [])

            pos_csv = tdir / "pos.csv"
            pos_proc = subprocess.run(
                [kicad_cli, "pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both", "-o", str(pos_csv), str(pcb_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            self.assertEqual(pos_proc.returncode, 0, msg=f"POS export failed: {pos_proc.stderr}")
            pos_text = pos_csv.read_text(encoding="utf-8")
            self.assertIn('"R1"', pos_text)
            self.assertIn('"R2"', pos_text)
            self.assertIn("bottom", pos_text)


class TestTier5AdversarialScaffold(unittest.TestCase):
    LEGACY_K7_MOD = """(footprint "LegacyR" (layer "F.Cu")
\t(fp_text reference "REF**" (at 0 -1.5 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))
\t(fp_text value "LegacyR" (at 0 1.5 0) (layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))))
\t(attr smd)
\t(fp_rect (start -1.4 -0.8) (end 1.4 0.8) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd"))
\t(pad "1" smd rect (at -0.9 0) (size 0.8 1.0) (layers "F.Cu" "F.Mask" "F.Paste"))
\t(pad "2" smd rect (at 0.9 0) (size 0.8 1.0) (layers "F.Cu" "F.Mask" "F.Paste"))
)
"""

    def test_legacy_fptext_no_dup_props_mounting_hole_validation_fiducial_2pin_ic_and_bom_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pretty_dir = tdir / "LegacyLib.pretty"
            pretty_dir.mkdir(parents=True)
            (pretty_dir / "LegacyR.kicad_mod").write_text(self.LEGACY_K7_MOD, encoding="utf-8")

            # 1. Mounting hole pad_mm < drill_mm rejected cleanly
            bad_hole_contract = _sample_contract()
            bad_hole_contract["mounting_holes"] = [
                {"ref": "H1", "x_mm": 5.0, "y_mm": 5.0, "drill_mm": 3.2, "pad_mm": 2.0, "net": "GND"}
            ]
            with self.assertRaises(ValueError):
                sk.validate_and_normalize_contract(bad_hole_contract)

            bad_cpath = _write_json(tdir / "bad_hole.json", bad_hole_contract)
            res_bad = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"), "--contract", str(bad_cpath), "--out-dir", str(tdir / "bad_out")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bad.returncode, 1)
            self.assertIn("[FAIL]", res_bad.stdout)
            self.assertNotIn("Traceback", res_bad.stderr)

            # 2. Valid contract with UTF-8 BOM, legacy .kicad_mod, mounting hole value=None
            contract = {
                "project": "t5_bom_legacy",
                "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 2},
                "components": [
                    {
                        "ref": "R1",
                        "value": "10k",
                        "footprint": "LegacyLib:LegacyR",
                        "lib_id": "Device:R",
                        "x_mm": 15.0,
                        "y_mm": 15.0,
                        "pins": {"1": "GND", "2": "+3V3"},
                    },
                ],
                "mounting_holes": [
                    {"ref": "H1", "x_mm": 50.0, "y_mm": 35.0, "drill_mm": 3.2, "pad_mm": 5.6, "net": "GND", "value": None},
                ],
            }
            bom_json_path = tdir / "bom_contract.json"
            bom_json_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(contract, indent=2).encode("utf-8"))

            outputs = sk.scaffold_from_contract(bom_json_path, out_dir=tdir / "out", footprints_dirs=[pretty_dir])
            for p in outputs.values():
                self.assertFalse(p.read_bytes().startswith(b"\xef\xbb\xbf"))

            pcb_ast = _sexp.parse_sexp(outputs["pcb"].read_text(encoding="utf-8"))
            r1_fp, h1_fp = _sexp.find_all_sub(pcb_ast, "footprint")

            # Legacy fp_text footprint must NOT emit duplicate Reference/Value property nodes
            r1_prop_names = [str(p[1]) for p in _sexp.find_all_sub(r1_fp, "property")]
            self.assertNotIn("Reference", r1_prop_names)
            self.assertNotIn("Value", r1_prop_names)
            self.assertIn("Footprint", r1_prop_names)
            r1_fpt = {str(f[1]): str(f[2]) for f in _sexp.find_all_sub(r1_fp, "fp_text")}
            self.assertEqual(r1_fpt["reference"], "R1")
            self.assertEqual(r1_fpt["value"], "10k")

            # Mounting hole value=None normalized to M3.2 (not "None")
            h1_props = {str(p[1]): str(p[2]) for p in _sexp.find_all_sub(h1_fp, "property")}
            self.assertEqual(h1_props["Value"], "M3.2")

            # 3. Parametric fallback (--no-kicad-lib): 0-pin Fiducial + 2-pin SOIC-8 IC
            fb_contract = {
                "project": "t5_fallback",
                "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 2},
                "components": [
                    {
                        "ref": "FID1",
                        "value": "FID",
                        "footprint": "Fiducial:Fiducial_1mm_Mask2mm",
                        "lib_id": "Mechanical:Fiducial",
                        "x_mm": 10.0,
                        "y_mm": 10.0,
                        "pins": {},
                    },
                    {
                        "ref": "U1",
                        "value": "SOIC2",
                        "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                        "lib_id": "Custom:SOIC2",
                        "x_mm": 35.0,
                        "y_mm": 20.0,
                        "pins": {"1": "GND", "2": "+3V3"},
                    },
                ],
            }
            fb_cpath = _write_json(tdir / "fb.json", fb_contract)
            fb_outputs = sk.scaffold_from_contract(fb_cpath, out_dir=tdir / "fb_out", no_kicad_lib=True)
            fb_ast = _sexp.parse_sexp(fb_outputs["pcb"].read_text(encoding="utf-8"))
            fid_fp, u1_fp = _sexp.find_all_sub(fb_ast, "footprint")

            # Fiducial: single circular F.Cu/F.Mask pad (no F.Paste), excluded from POS/BOM
            fid_pads = _sexp.find_all_sub(fid_fp, "pad")
            self.assertEqual(len(fid_pads), 1)
            self.assertEqual(str(fid_pads[0][3]), "circle")
            fid_layers = [str(x) for x in _sexp.find_sub(fid_pads[0], "layers")[1:]]
            self.assertEqual(fid_layers, ["F.Cu", "F.Mask"])
            fid_attr = _sexp.find_sub(fid_fp, "attr")
            self.assertIn("exclude_from_pos_files", [str(x) for x in fid_attr[1:]])
            self.assertIn("exclude_from_bom", [str(x) for x in fid_attr[1:]])

            # 2-pin SOIC-8 uses IC 2-row geometry (row_x = +-2.5), not 0805 (+-0.95)
            u1_pads = _sexp.find_all_sub(u1_fp, "pad")
            self.assertAlmostEqual(abs(float(_sexp.find_sub(u1_pads[0], "at")[1])), 2.5, places=4)

            # Live KiCad DRC check on both legacy fp_text + mounting hole AND parametric fiducial/SOIC-8
            kicad_cli = _find_kicad_cli()
            if kicad_cli:
                for idx, pcb_chk in enumerate((outputs["pcb"], fb_outputs["pcb"])):
                    drc_json = tdir / f"drc_{idx}.json"
                    drc_proc = subprocess.run(
                        [kicad_cli, "pcb", "drc", "--format", "json", "--severity-error", "-o", str(drc_json), str(pcb_chk)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                    )
                    self.assertIn(drc_proc.returncode, (0, 5), msg=drc_proc.stderr)
                    drc_data = json.loads(drc_json.read_text(encoding="utf-8"))
                    self.assertEqual(drc_data.get("violations", []), [], msg=f"DRC violations for {pcb_chk}: {drc_data}")

    def test_t5_12_mounting_hole_pad_eq_drill_validation_plated_vs_unplated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # Plated mounting hole (net="GND") with pad_mm == drill_mm must raise ValueError
            plated_eq = _sample_contract()
            plated_eq["mounting_holes"] = [
                {"ref": "H1", "x_mm": 8.0, "y_mm": 8.0, "drill_mm": 3.2, "pad_mm": 3.2, "net": "GND"}
            ]
            with self.assertRaises(ValueError):
                sk.validate_and_normalize_contract(plated_eq)

            plated_cpath = _write_json(tdir / "plated_eq.json", plated_eq)
            res_cli = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"), "--contract", str(plated_cpath), "--out-dir", str(tdir / "bad_out")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_cli.returncode, 1)
            self.assertIn("[FAIL]", res_cli.stdout)
            self.assertNotIn("Traceback", res_cli.stderr)

            # Unplated mounting hole (net="") with pad_mm == drill_mm is valid (np_thru_hole)
            unplated_eq = {
                "project": "t5_12_unplated",
                "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2},
                "components": [
                    {
                        "ref": "R1",
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "lib_id": "Device:R",
                        "x_mm": 25.0,
                        "y_mm": 20.0,
                        "pins": {"1": "GND", "2": "+3V3"},
                    }
                ],
                "mounting_holes": [
                    {"ref": "H1", "x_mm": 8.0, "y_mm": 8.0, "drill_mm": 3.2, "pad_mm": 3.2, "net": ""}
                ],
            }
            unplated_cpath = _write_json(tdir / "unplated_eq.json", unplated_eq)
            outputs = sk.scaffold_from_contract(unplated_cpath, out_dir=tdir / "ok_out", no_kicad_lib=True)
            pcb_ast = _sexp.parse_sexp(outputs["pcb"].read_text(encoding="utf-8"))
            h1_fp = _sexp.find_all_sub(pcb_ast, "footprint")[1]
            h1_pad = _sexp.find_sub(h1_fp, "pad")
            self.assertEqual(str(h1_pad[2]), "np_thru_hole")

            kicad_cli = _find_kicad_cli()
            if kicad_cli:
                drc_json = tdir / "drc_unplated.json"
                drc_proc = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(outputs["pcb"])],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                self.assertIn(drc_proc.returncode, (0, 5), msg=drc_proc.stderr)
                drc_data = json.loads(drc_json.read_text(encoding="utf-8"))
                non_lib_violations = [
                    v
                    for v in drc_data.get("violations", [])
                    if v.get("type") not in ("lib_footprint_mismatch", "lib_footprint_issues")
                ]
                self.assertEqual(non_lib_violations, [], msg=f"DRC violations: {drc_data}")


class TestKiCad10Regressions(unittest.TestCase):
    def test_version_sort_key_orders_kicad10_before_9_and_7(self) -> None:
        from _kicad_env import _version_sort_key

        paths = [
            r"C:\Program Files\KiCad\7.0\share\kicad\footprints",
            r"C:\Program Files\KiCad\9.0\share\kicad\footprints",
            r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
            r"C:\Program Files\KiCad\10.1\share\kicad\footprints",
        ]
        ordered = sorted(paths, key=_version_sort_key, reverse=True)
        self.assertEqual(
            ordered,
            [
                r"C:\Program Files\KiCad\10.1\share\kicad\footprints",
                r"C:\Program Files\KiCad\10.0\share\kicad\footprints",
                r"C:\Program Files\KiCad\9.0\share\kicad\footprints",
                r"C:\Program Files\KiCad\7.0\share\kicad\footprints",
            ],
        )

    def test_board_router_filters_non_copper_paste_only_subpads(self) -> None:
        from _routing.astar import BoardRouter
        from _routing.common import RoutingRules

        pcb_text = (
            '(kicad_pcb (version 20240108)\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "GND")\n'
            '  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts"))\n'
            '  (footprint "Package_DFN_QFN:QFN-4" (layer "F.Cu") (at 20 15 0)\n'
            '    (property "Reference" "U1") (property "Value" "IC")\n'
            '    (pad "5" smd rect (at 0 0) (size 3.0 3.0) (layers "F.Cu" "F.Mask") (net 1 "GND"))\n'
            '    (pad "5" smd roundrect (at -0.7 -0.7) (size 1.0 1.0) (layers "F.Paste") (roundrect_rratio 0.25))\n'
            '  )\n'
            ')\n'
        )
        root = _sexp.parse_sexp(pcb_text)
        router = BoardRouter(root, RoutingRules(), grid_mm=0.25, allow_vias=True)
        u1_pads = [p for p in router.pads if p.get("ref") == "U1"]
        self.assertEqual(len(u1_pads), 1)
        self.assertIn("F.Cu", u1_pads[0]["layers"])

    def test_symbols_dir_prepends_ahead_of_system_library_dirs(self) -> None:
        from _scaffold.deep_validate import run_deep_validation
        from _scaffold.symbols import find_symbol_dirs, resolve_symbol_dirs
        from _scaffold.contract import validate_and_normalize_contract

        custom_sym = (
            '(kicad_symbol_lib (version 20231120) (generator "test")\n'
            '  (symbol "MyChip" (in_bom yes) (on_board yes)\n'
            '    (property "Reference" "U" (at 0 2.54 0) (effects (font (size 1.27 1.27))))\n'
            '    (property "Value" "MyChip" (at 0 -2.54 0) (effects (font (size 1.27 1.27))))\n'
            '    (symbol "MyChip_1_1"\n'
            '      (pin passive line (at -5.08 0 0) (length 2.54) (name "A" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))\n'
            '      (pin passive line (at 5.08 0 180) (length 2.54) (name "B" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))\n'
            '    )\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sym_dir = tdir / "custom_syms"
            sym_dir.mkdir(parents=True, exist_ok=True)
            (sym_dir / "CustomReg.kicad_sym").write_text(custom_sym, encoding="utf-8")

            self.assertEqual(resolve_symbol_dirs([sym_dir], no_kicad_lib=True), [])
            self.assertEqual(resolve_symbol_dirs([], no_kicad_lib=False), [])
            resolved = resolve_symbol_dirs([sym_dir], no_kicad_lib=False)
            self.assertEqual(resolved[0], sym_dir.resolve())
            sys_dirs = find_symbol_dirs()
            for sd in sys_dirs:
                self.assertIn(sd, resolved)

            spec = {
                "project": "sym_prepend_test",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "components": [
                    {"ref": "U1", "value": "MyChip", "lib_id": "CustomReg:MyChip", "footprint": "Resistor_SMD:R_0603_1608Metric", "x_mm": 12.0, "y_mm": 15.0, "pins": {"1": "+3V3", "2": "GND"}},
                    {"ref": "R1", "value": "10k", "lib_id": "Device:R", "footprint": "Resistor_SMD:R_0603_1608Metric", "x_mm": 25.0, "y_mm": 15.0, "pins": {"1": "+3V3", "2": "GND"}},
                ],
            }
            norm = validate_and_normalize_contract(spec)
            dv = run_deep_validation(norm, symbols_dirs=[sym_dir], no_kicad_lib=False)
            self.assertEqual(dv["symbol_resolution"]["U1"], "official_single_unit")
            if sys_dirs:
                self.assertEqual(dv["symbol_resolution"]["R1"], "official_single_unit")

            spec_path = tdir / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            meta: dict[str, Any] = {}
            sk.scaffold_from_contract(spec_path, out_dir=tdir / "out", symbols_dirs=[sym_dir], no_kicad_lib=False, meta_out=meta)
            if sys_dirs:
                self.assertEqual(meta["symbol_fallbacks"], [])
            else:
                self.assertFalse(any("CustomReg:MyChip" in s for s in meta["symbol_fallbacks"]))

            proc_sk = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"), "--contract", str(spec_path), "--validate", "--deep", "--json", "--symbols-dir", str(sym_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_sk.returncode, 0, msg=proc_sk.stdout + proc_sk.stderr)
            sk_json = json.loads(proc_sk.stdout)
            self.assertEqual(sk_json["deep"]["symbol_resolution"]["U1"], "official_single_unit")
            if sys_dirs:
                self.assertEqual(sk_json["deep"]["symbol_resolution"]["R1"], "official_single_unit")

            proc_rp = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "run_pipeline.py"), "--spec", str(spec_path), "--validate-only", "--json", "--symbols-dir", str(sym_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_rp.returncode, 0, msg=proc_rp.stdout + proc_rp.stderr)
            rp_json = json.loads(proc_rp.stdout)
            self.assertEqual(rp_json["deep_validation"]["symbol_resolution"]["U1"], "official_single_unit")
            if sys_dirs:
                self.assertEqual(rp_json["deep_validation"]["symbol_resolution"]["R1"], "official_single_unit")


if __name__ == "__main__":
    unittest.main()
