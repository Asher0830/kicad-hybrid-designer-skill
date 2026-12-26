"""Unit & integration tests for RS-274X Gerber/Excellon 6-point verifier & review bundle (v0.7.0 7D)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from run_pipeline import run_pipeline
from validate_gerbers import parse_excellon_text, parse_gerber_text, validate_gerbers


def _fmt_mm(val_mm: float) -> str:
    return str(int(round(val_mm * 1_000_000)))


def _make_edge_cuts(w: float = 50.0, h: float = 30.0, *, open_outline: bool = False) -> str:
    # Use KiCad negative-Y convention: y in [-h, 0]
    lines = [
        "%TF.FileFunction,Profile,NP*%",
        "%FSLAX46Y46*%",
        "%MOMM*%",
        "%ADD10C,0.100000*%",
        "D10*",
        f"X{_fmt_mm(0.0)}Y{_fmt_mm(0.0)}D02*",
        f"X{_fmt_mm(w)}Y{_fmt_mm(0.0)}D01*",
        f"X{_fmt_mm(w)}Y{_fmt_mm(-h)}D01*",
        f"X{_fmt_mm(0.0)}Y{_fmt_mm(-h)}D01*",
    ]
    if not open_outline:
        lines.append(f"X{_fmt_mm(0.0)}Y{_fmt_mm(0.0)}D01*")
    lines.append("M02*")
    return "\n".join(lines) + "\n"


def _make_copper(layer_ff: str, *, empty: bool = False, with_macro_and_region: bool = False) -> str:
    lines = [
        f"%TF.FileFunction,{layer_ff}*%",
        "%FSLAX46Y46*%",
        "%MOMM*%",
    ]
    if with_macro_and_region:
        lines.extend([
            "%AMROUNDRECT*%",
            "21,1,$1,$2,0,0,0*%",
            "%ADD11ROUNDRECT,1.0X1.0*%",
        ])
    else:
        lines.append("%ADD11C,0.250000*%")
    if not empty:
        lines.extend([
            "D11*",
            f"X{_fmt_mm(10.0)}Y{_fmt_mm(-10.0)}D02*",
            f"X{_fmt_mm(20.0)}Y{_fmt_mm(-10.0)}D01*",
            f"X{_fmt_mm(25.0)}Y{_fmt_mm(-15.0)}D03*",
        ])
        if with_macro_and_region:
            lines.extend([
                "G36*",
                f"X{_fmt_mm(5.0)}Y{_fmt_mm(-5.0)}D02*",
                f"X{_fmt_mm(12.0)}Y{_fmt_mm(-5.0)}D01*",
                f"X{_fmt_mm(12.0)}Y{_fmt_mm(-8.0)}D01*",
                f"X{_fmt_mm(5.0)}Y{_fmt_mm(-8.0)}D01*",
                f"X{_fmt_mm(5.0)}Y{_fmt_mm(-5.0)}D01*",
                "G37*",
            ])
    lines.append("M02*")
    return "\n".join(lines) + "\n"


def _make_mask(side: str, *, empty: bool = False) -> str:
    lines = [
        f"%TF.FileFunction,Soldermask,{side}*%",
        "%FSLAX46Y46*%",
        "%MOMM*%",
        "%ADD12C,1.000000*%",
    ]
    if not empty:
        lines.extend([
            "D12*",
            f"X{_fmt_mm(25.0)}Y{_fmt_mm(-15.0)}D03*",
        ])
    lines.append("M02*")
    return "\n".join(lines) + "\n"


def _make_drill(
    *,
    extra_hits: list[tuple[float, float]] | None = None,
    min_diam: float = 0.25,
    with_slot: bool = True,
) -> str:
    lines = [
        "M48",
        "METRIC,TZ",
        f"T1C{min_diam:.3f}",
        "T2C1.000",
        "%",
        "G90",
        "G05",
        "T1",
        "X10.000Y-10.000",
        "X20.000Y-15.000",
    ]
    for hx, hy in extra_hits or ():
        lines.append(f"X{hx:.3f}Y{hy:.3f}")
    if with_slot:
        lines.extend(["T2", "X35.000Y-20.000G85X38.000Y-20.000"])
    lines.extend(["T0", "M30"])
    return "\n".join(lines) + "\n"


def _write_gerber_set(
    out_dir: Path,
    layers: int,
    *,
    w: float = 50.0,
    h: float = 30.0,
    omit_layers: set[str] | None = None,
    empty_layers: set[str] | None = None,
    open_outline: bool = False,
    extra_hits: list[tuple[float, float]] | None = None,
    min_diam: float = 0.25,
) -> None:
    omit = omit_layers or set()
    empty = empty_layers or set()
    out_dir.mkdir(parents=True, exist_ok=True)
    cu_specs = [("F_Cu", f"Copper,L1,Top")]
    for i in range(1, max(0, layers - 2) + 1):
        cu_specs.append((f"In{i}_Cu", f"Copper,L{i + 1},Inr"))
    cu_specs.append(("B_Cu", f"Copper,L{layers},Bot"))
    for name, ff in cu_specs:
        if name in omit:
            continue
        (out_dir / f"demo-{name}.gbr").write_text(
            _make_copper(ff, empty=(name in empty), with_macro_and_region=(name == "F_Cu")),
            encoding="utf-8",
        )
    if "F_Mask" not in omit:
        (out_dir / "demo-F_Mask.gbr").write_text(_make_mask("Top", empty=("F_Mask" in empty)), encoding="utf-8")
    if "B_Mask" not in omit:
        (out_dir / "demo-B_Mask.gbr").write_text(_make_mask("Bot", empty=("B_Mask" in empty)), encoding="utf-8")
    if "Edge_Cuts" not in omit:
        (out_dir / "demo-Edge_Cuts.gbr").write_text(_make_edge_cuts(w, h, open_outline=open_outline), encoding="utf-8")
    (out_dir / "demo-PTH.drl").write_text(_make_drill(extra_hits=extra_hits, min_diam=min_diam), encoding="utf-8")


class TestValidateGerbers(unittest.TestCase):
    def test_parsers_handle_macro_region_and_g85_slot(self) -> None:
        g = parse_gerber_text("demo-F_Cu.gbr", _make_copper("Copper,L1,Top", with_macro_and_region=True))
        self.assertEqual(g["layer"], "F.Cu")
        self.assertEqual(g["region_count"], 1)
        self.assertEqual(g["draw_count"], 5)
        self.assertEqual(g["flash_count"], 1)
        self.assertTrue(g["non_empty"])

        d = parse_excellon_text("demo-PTH.drl", _make_drill(with_slot=True))
        self.assertEqual(len(d["hits"]), 3)
        slot_hits = [h for h in d["hits"] if h.get("slot")]
        self.assertEqual(len(slot_hits), 1)
        self.assertAlmostEqual(slot_hits[0]["x_mm"], 36.5, places=3)
        self.assertAlmostEqual(slot_hits[0]["y_mm"], -20.0, places=3)
        self.assertAlmostEqual(slot_hits[0]["diam_mm"], 1.0, places=3)

    def test_valid_2l_4l_6l_dir_fab_pack_and_zip(self) -> None:
        for layers in (2, 4, 6):
            with tempfile.TemporaryDirectory() as tmp:
                tdir = Path(tmp)
                gdir = tdir / "gerbers"
                _write_gerber_set(gdir, layers, w=50.0, h=30.0)
                # Direct gerber dir
                res_dir = validate_gerbers(gdir, expected_layers=layers, expected_width_mm=50.0, expected_height_mm=30.0)
                self.assertTrue(res_dir["passed"], msg=res_dir["errors"])
                self.assertEqual(len(res_dir["checks"]), 6)

                # fab_pack directory auto-detecting gerbers/
                res_pack = validate_gerbers(tdir, expected_layers=layers, expected_width_mm=50.0, expected_height_mm=30.0)
                self.assertTrue(res_pack["passed"], msg=res_pack["errors"])

                # gerbers_and_drill.zip archive + CLI --json exit 0
                zip_path = tdir / "gerbers_and_drill.zip"
                with zipfile.ZipFile(zip_path, "w") as zf:
                    for fp in sorted(gdir.iterdir()):
                        zf.write(fp, arcname=fp.name)
                proc = subprocess.run(
                    [
                        sys.executable, str(SCRIPTS_DIR / "validate_gerbers.py"),
                        str(zip_path), "--layers", str(layers),
                        "--width-mm", "50", "--height-mm", "30", "--json",
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                parsed = json.loads(proc.stdout)
                self.assertTrue(parsed["passed"])

    def test_fault_injections_fail_with_exit_1(self) -> None:
        cases = [
            ("missing_inner_4l", 4, {"omit_layers": {"In1_Cu"}}, 50.0, 30.0, "copper_layer_count"),
            ("missing_inner_6l", 6, {"omit_layers": {"In3_Cu"}}, 50.0, 30.0, "copper_layer_count"),
            ("empty_copper", 4, {"empty_layers": {"In2_Cu"}}, 50.0, 30.0, "copper_non_empty"),
            ("open_edge_cuts", 2, {"open_outline": True}, 50.0, 30.0, "edge_cuts_closed"),
            ("wrong_width", 2, {"w": 51.0}, 50.0, 30.0, "edge_cuts_dimensions"),
            ("oob_drill", 2, {"extra_hits": [(60.0, -15.0)]}, 50.0, 30.0, "excellon_drills"),
            ("duplicate_drill", 2, {"extra_hits": [(10.02, -10.0)]}, 50.0, 30.0, "excellon_drills"),
            ("undersized_drill", 2, {"min_diam": 0.10}, 50.0, 30.0, "excellon_drills"),
            ("missing_b_mask", 2, {"omit_layers": {"B_Mask"}}, 50.0, 30.0, "solder_mask"),
            ("empty_f_mask", 2, {"empty_layers": {"F_Mask"}}, 50.0, 30.0, "solder_mask"),
        ]
        for label, layers, kw, exp_w, exp_h, check_id in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    gdir = Path(tmp) / "gerbers"
                    _write_gerber_set(gdir, layers, **kw)
                    proc = subprocess.run(
                        [
                            sys.executable, str(SCRIPTS_DIR / "validate_gerbers.py"),
                            str(gdir), "--layers", str(layers),
                            "--width-mm", str(exp_w), "--height-mm", str(exp_h), "--json",
                        ],
                        capture_output=True, text=True, check=False,
                    )
                    self.assertEqual(proc.returncode, 1, msg=f"{label}: expected exit 1, got {proc.returncode}: {proc.stdout}")
                    res = json.loads(proc.stdout)
                    self.assertFalse(res["passed"])
                    self.assertFalse(res["checks"][check_id]["passed"], msg=f"{label}: check {check_id} unexpectedly passed")


class TestReviewBundleIntegration(unittest.TestCase):
    def test_pipeline_export_review_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = tdir / "design.json"
            spec.write_text(
                json.dumps({
                    "project": "rb_smoke",
                    "board": {"width_mm": 30, "height_mm": 20, "layers": 2, "origin_mm": [100, 80]},
                    "netclasses": {"POWER": ["+3V3", "GND"]},
                    "components": [
                        {"ref": "R1", "value": "10k", "x_mm": 110, "y_mm": 90, "pins": {"1": "+3V3", "2": "SIG1"}},
                        {"ref": "R2", "value": "10k", "x_mm": 120, "y_mm": 90, "pins": {"1": "SIG1", "2": "GND"}},
                    ],
                }),
                encoding="utf-8",
            )
            out_dir = tdir / "out"
            rc, payload = run_pipeline(
                spec,
                out_dir,
                skip_kicad_cli=True,
                skip_preview=True,
                no_kicad_lib=True,
                use_cache=False,
                export_review_bundle=True,
            )
            self.assertEqual(rc, 0, msg=json.dumps(payload.get("iron_laws"), indent=2))
            rb_path = out_dir / "reports" / "review_bundle.json"
            self.assertTrue(rb_path.is_file())
            self.assertEqual(payload["review_bundle_path"], str(rb_path.resolve()))
            self.assertEqual(payload["files"]["review_bundle"], str(rb_path.resolve()))
            bundle = json.loads(rb_path.read_text(encoding="utf-8"))
            self.assertEqual(bundle["schema_version"], "1.0")
            for key in ("project", "board_summary", "files", "iron_laws", "routing_summary", "si_emc_summary", "repair_suggestions"):
                self.assertIn(key, bundle)


if __name__ == "__main__":
    unittest.main()
