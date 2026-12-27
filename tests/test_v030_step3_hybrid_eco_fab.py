#!/usr/bin/env python3
"""v0.3.0 Step 3 unit & integration tests: DRU neckdown, lean hybrid, Forward ECO locked sync, previews, and JLCPCB CPL rotation."""

from __future__ import annotations

import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RESOURCES_DIR = REPO_ROOT / "resources"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _kicad_env, _sexp, calc_impedance, kicad_gate, route_freerouting, run_pipeline  # noqa: E402
from scripts._eco.forward import run_forward_eco  # noqa: E402
from scripts._pipeline.fab_pack import build_fab_pack, generate_jlcpcb_cpl  # noqa: E402
from scripts._routing.common import extract_routing_context  # noqa: E402


class TestV030Step3HybridEcoFab(unittest.TestCase):
    def test_dru_power_neckdown_outer_layer_guard_and_tail_pinning(self) -> None:
        base_dru = (RESOURCES_DIR / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8")
        self.assertIn("Fine-Pitch Power Pad Neckdown", base_dru)
        self.assertIn("(A.Layer == 'F.Cu' || A.Layer == 'B.Cu')", base_dru)
        self.assertIn("A.intersectsCourtyard('*')", base_dru)

        contract = {
            "project": "dru_neckdown_check",
            "board": {"width_mm": 60.0, "height_mm": 40.0, "layers": 4, "center_on_sheet": False},
            "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313", "power_current_a": 2.0},
            "netclasses": {"POWER": ["+3V3", "GND"]},
            "components": [],
        }
        fab_rules = calc_impedance.compute_fab_rules(contract)
        merged = fab_rules["merged_dru"]
        forms = _sexp.parse_sexp_all(merged)
        rule_names = [str(f[1]) for f in forms if isinstance(f, list) and len(f) >= 2 and f[0] == "rule"]

        self.assertIn("Fine-Pitch Power Pad Neckdown", rule_names)
        self.assertIn("Fine-Pitch Pad Fanout Clearance", rule_names)
        pwr_idx = next(i for i, n in enumerate(rule_names) if n.startswith("Computed IPC-2221 Power"))
        neck_idx = rule_names.index("Fine-Pitch Power Pad Neckdown")
        self.assertGreater(neck_idx, pwr_idx, "Power neckdown rule MUST appear after IPC-2221 Power rule")
        self.assertEqual(rule_names[-1], "Fine-Pitch Power Pad Neckdown")

        # Live KiCad CLI verification if kicad-cli is installed
        cli = kicad_gate.find_kicad_cli()
        if not cli:
            return
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "neck.kicad_pcb"
            dru = tdir / "neck.kicad_dru"
            pro = tdir / "neck.kicad_pro"
            dru.write_text(merged, encoding="utf-8")
            pro.write_text(
                json.dumps(
                    {
                        "meta": {"filename": "neck.kicad_pro", "version": 1},
                        "net_settings": {
                            "classes": [
                                {"name": "Default", "track_width": 0.2, "clearance": 0.15},
                                {"name": "POWER", "track_width": 0.6, "clearance": 0.2},
                            ],
                            "netclass_assignments": {"+3V3": ["POWER"]},
                            "netclass_patterns": [{"netclass": "POWER", "pattern": "+3V3"}],
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            base_pcb = (
                '(kicad_pcb (version 20240108) (generator "pcbnew") (generator_version "8.0")\n'
                '  (general (thickness 1.6))\n'
                '  (paper "A4")\n'
                '  (layers (0 "F.Cu" signal) (1 "In1.Cu" power) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user) (39 "F.CrtYd" user))\n'
                '  (net 0 "") (net 1 "+3V3")\n'
                '  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))\n'
                '  (footprint "Test:IC" (layer "F.Cu") (at 20 15 0)\n'
                '    (property "Reference" "U1" (at 0 -5 0) (layer "F.SilkS"))\n'
                '    (property "Value" "IC" (at 0 5 0) (layer "F.Fab"))\n'
                '    (fp_rect (start -4 -4) (end 4 4) (stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))\n'
                '    (pad "1" smd rect (at -2 0) (size 0.5 0.3) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "+3V3"))\n'
                '    (pad "2" smd rect (at 2 0) (size 0.5 0.3) (layers "F.Cu" "F.Paste" "F.Mask") (net 1 "+3V3"))\n'
                '  )\n'
                '{SEG}\n'
                ')\n'
            )

            def _track_width_violations(seg_sexp: str) -> int:
                pcb.write_text(base_pcb.format(SEG=seg_sexp), encoding="utf-8")
                drc_json = tdir / "drc.json"
                drc_json.unlink(missing_ok=True)
                proc = subprocess.run([cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(pcb)], check=False, capture_output=True, text=True, encoding="utf-8", errors="replace")
                self.assertTrue(drc_json.is_file(), msg=f"kicad-cli pcb drc failed (exit {proc.returncode}): {proc.stderr or proc.stdout}")
                data = json.loads(drc_json.read_text(encoding="utf-8"))
                viols = data.get("violations") or []
                self.assertEqual([v for v in viols if "error" in str(v.get("type", "")).lower()], [])
                return sum(1 for v in viols if v.get("type") == "track_width")

            # F.Cu inside U1 courtyard -> allowed by neckdown (>= 0.25mm)
            self.assertEqual(
                _track_width_violations('  (segment (start 18 15) (end 22 15) (width 0.26) (layer "F.Cu") (net 1))'),
                0,
            )
            # F.Cu outside U1 courtyard -> violates IPC-2221 min width
            self.assertGreater(
                _track_width_violations('  (segment (start 5 5) (end 12 5) (width 0.26) (layer "F.Cu") (net 1))'),
                0,
            )
            # In2.Cu directly under U1 courtyard -> outer-layer guard rejects neckdown!
            self.assertGreater(
                _track_width_violations('  (segment (start 18 15) (end 22 15) (width 0.26) (layer "In2.Cu") (net 1))'),
                0,
            )

    def test_forward_eco_forces_locked_pose_sync_and_prunes_old_pad_copper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = {
                "project": "eco_locked_move",
                "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2, "center_on_sheet": False},
                "fab": {"mode": "jlcpcb-2l"},
                "components": [
                    {
                        "ref": "R1",
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 10.0,
                        "y_mm": 15.0,
                        "rot_deg": 0.0,
                        "locked": True,
                        "pins": {"1": "SIG_A", "2": "GND"},
                    },
                    {
                        "ref": "R2",
                        "value": "10k",
                        "footprint": "Resistor_SMD:R_0805_2012Metric",
                        "x_mm": 30.0,
                        "y_mm": 15.0,
                        "rot_deg": 0.0,
                        "locked": False,
                        "pins": {"1": "SIG_A", "2": "GND"},
                    },
                ],
            }
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
            build_dir = tdir / "build"
            run_pipeline.run_pipeline(
                spec_path,
                build_dir,
                routing_strategy="skip",
                skip_placement=True,
                skip_kicad_cli=True,
                require_routed=False,
                no_kicad_lib=True,
            )
            pcb_path = build_dir / "eco_locked_move.kicad_pcb"
            pcb_root = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
            ctx_init = extract_routing_context(pcb_root)
            r1_pad1 = next(p for p in ctx_init["pads"] if p["ref"] == "R1" and p["num"] == "1")
            r2_pad1 = next(p for p in ctx_init["pads"] if p["ref"] == "R2" and p["num"] == "1")
            sig_nid = ctx_init["nets"]["name_to_id"]["SIG_A"]
            # Add a trace touching R1's old pad 1 AND an unrelated surviving trace near R2
            pcb_root.append(
                [
                    "segment",
                    ["start", r1_pad1["x_mm"], r1_pad1["y_mm"]],
                    ["end", r1_pad1["x_mm"] + 6.0, r1_pad1["y_mm"]],
                    ["width", 0.25],
                    ["layer", _sexp.QuotedStr("F.Cu")],
                    ["net", sig_nid],
                ]
            )
            pcb_root.append(
                [
                    "segment",
                    ["start", r2_pad1["x_mm"], r2_pad1["y_mm"] + 5.0],
                    ["end", r2_pad1["x_mm"] + 5.0, r2_pad1["y_mm"] + 5.0],
                    ["width", 0.25],
                    ["layer", _sexp.QuotedStr("F.Cu")],
                    ["net", sig_nid],
                ]
            )
            pcb_path.write_text(_sexp.dump_sexp(pcb_root) + "\n", encoding="utf-8")

            # Move locked R1 to (18, 25) and unlocked R2 to (38, 25); run Forward ECO with sync_poses=False
            spec["components"][0]["x_mm"] = 18.0
            spec["components"][0]["y_mm"] = 25.0
            spec["components"][1]["x_mm"] = 38.0
            spec["components"][1]["y_mm"] = 25.0
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            eco_rep = run_forward_eco(spec_path, pcb_path, sync_poses=False, no_kicad_lib=True, no_backup=True)
            self.assertEqual(eco_rep["components"]["forced_locked_pose_updates"], ["R1"])
            self.assertEqual(eco_rep["copper"]["pruned"]["segment"], 1)
            self.assertEqual(eco_rep["copper"]["preserved"]["segment"], 1)

            pcb_after = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8-sig"))
            fps = {f["ref"]: f for f in extract_routing_context(pcb_after)["footprints"]}
            # Locked R1 was force-synced to (18, 25); unlocked R2 preserved PCB pose (30, 15)
            self.assertAlmostEqual(fps["R1"]["x_mm"], 18.0, places=3)
            self.assertAlmostEqual(fps["R1"]["y_mm"], 25.0, places=3)
            self.assertAlmostEqual(fps["R2"]["x_mm"], 30.0, places=3)
            self.assertAlmostEqual(fps["R2"]["y_mm"], 15.0, places=3)

    def test_freerouting_jar_resolved_from_contract_relative_to_spec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            tools_dir = tdir / "tools"
            tools_dir.mkdir()
            fake_jar = tools_dir / "freerouting-test.jar"
            fake_jar.write_bytes(b"PK\x03\x04")

            spec = {
                "project": "fr_cfg_resolve",
                "board": {"width_mm": 50.0, "height_mm": 40.0, "layers": 2, "center_on_sheet": False},
                "fab": {"mode": "jlcpcb-2l"},
                "routing": {
                    "strategy": "hybrid",
                    "freerouting": {"jar": "tools/freerouting-test.jar", "java": "custom-java-bin"},
                },
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "x_mm": 12.0, "y_mm": 20.0, "locked": True, "pins": {"1": "SIG1", "2": "GND"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "x_mm": 35.0, "y_mm": 20.0, "locked": True, "pins": {"1": "SIG1", "2": "GND"}},
                ],
            }
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            captured: dict[str, str | None] = {}

            def _spy_check_env(*, explicit_java=None, explicit_jar=None):
                captured["java"] = explicit_java
                captured["jar"] = explicit_jar
                return {"ready": False, "missing_reasons": ["mocked_not_ready"]}

            with mock.patch.object(route_freerouting, "check_freerouting_env", side_effect=_spy_check_env):
                run_pipeline.run_pipeline(
                    spec_path,
                    tdir / "build",
                    skip_placement=True,
                    skip_kicad_cli=True,
                    require_routed=False,
                    no_kicad_lib=True,
                )

            self.assertEqual(captured["java"], "custom-java-bin")
            self.assertEqual(Path(captured["jar"] or "").resolve(), fake_jar.resolve())

    def test_jlcpcb_cpl_rotation_compensation_and_lqfp_qfn_3d_review_guardrail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb_path = tdir / "rot_test.kicad_pcb"
            pcb_path.write_text(
                """(kicad_pcb (version 20240108)
  (footprint "Package_QFP:LQFP-48_7x7mm_P0.5mm" (layer "F.Cu") (at 20 20 90)
    (property "Reference" "U1") (property "Value" "STM32") (property "LCSC" "C10001")
    (pad "1" smd rect (at -3 0) (size 0.8 0.3) (layers "F.Cu"))
  )
  (footprint "Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm" (layer "F.Cu") (at 40 20 0)
    (property "Reference" "U2") (property "Value" "DRV_QFN") (property "LCSC" "C10002")
    (pad "1" smd rect (at -2 0) (size 0.8 0.3) (layers "F.Cu"))
  )
  (footprint "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm" (layer "F.Cu") (at 60 20 0)
    (property "Reference" "U3") (property "Value" "OPAMP") (property "LCSC" "C10003")
    (pad "1" smd rect (at -2 0) (size 1.2 0.6) (layers "F.Cu"))
  )
  (footprint "Package_TO_SOT_SMD:SOT-23-5" (layer "F.Cu") (at 70 20 90)
    (property "Reference" "U4") (property "Value" "LDO") (property "LCSC" "C10004")
    (pad "1" smd rect (at -1 0) (size 0.8 0.5) (layers "F.Cu"))
  )
  (footprint "Capacitor_SMD:C_0603_1608Metric" (layer "F.Cu") (at 10 10 90)
    (property "Reference" "C1") (property "Value" "100nF") (property "LCSC" "C10005")
    (pad "1" smd rect (at -0.8 0) (size 0.8 0.9) (layers "F.Cu"))
  )
  (footprint "CustomLib:MysteryChip_XYZ" (layer "F.Cu") (at 80 20 45)
    (property "Reference" "U5") (property "Value" "MYSTERY") (property "LCSC" "C10006")
    (pad "1" smd rect (at 0 0) (size 1.0 1.0) (layers "F.Cu"))
  )
)""",
                encoding="utf-8",
            )
            contract = {
                "components": [
                    {"ref": "U1", "value": "STM32", "footprint": "Package_QFP:LQFP-48_7x7mm_P0.5mm"},
                    {"ref": "U2", "value": "DRV_QFN", "footprint": "Package_DFN_QFN:QFN-24-1EP_4x4mm_P0.5mm"},
                    {"ref": "U3", "value": "OPAMP", "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"},
                    {"ref": "U4", "value": "LDO", "footprint": "Package_TO_SOT_SMD:SOT-23-5", "jlcpcb_rot_offset": 90.0},
                    {"ref": "C1", "value": "100nF", "footprint": "Capacitor_SMD:C_0603_1608Metric"},
                    {"ref": "U5", "value": "MYSTERY", "footprint": "CustomLib:MysteryChip_XYZ"},
                ]
            }

            cpl_csv = tdir / "jlcpcb_cpl.csv"
            cpl_meta = generate_jlcpcb_cpl(cpl_csv, pos_csv_path=None, pcb_path=pcb_path, contract=contract)
            with cpl_csv.open("r", encoding="utf-8", newline="") as fh:
                rot_by_ref = {r[0]: r[4] for r in list(csv.reader(fh))[1:]}

            # U1: 90 + 270 = 0; U2: 0 + 270 = 270; U3: 0 + 270 = 270; U4 (override +90): 90 + 90 = 180; C1: 90 + 0 = 90
            self.assertEqual(rot_by_ref["U1"], "0")
            self.assertEqual(rot_by_ref["U2"], "270")
            self.assertEqual(rot_by_ref["U3"], "270")
            self.assertEqual(rot_by_ref["U4"], "180")
            self.assertEqual(rot_by_ref["C1"], "90")
            self.assertEqual(rot_by_ref["U5"], "45")

            # Guardrail C: ALL built-in LQFP/QFN parts MUST remain flagged for JLCPCB 3D preview review
            comp_by_ref = {e["ref"]: e for e in cpl_meta["rotation_compensated"]}
            self.assertTrue(comp_by_ref["U1"]["needs_3d_review"])
            self.assertTrue(comp_by_ref["U2"]["needs_3d_review"])
            self.assertEqual(comp_by_ref["U4"]["rule"], "contract_override")
            self.assertFalse(comp_by_ref["U4"]["needs_3d_review"])
            self.assertIn("U1", cpl_meta["rotation_review_recommended_refs"])
            self.assertIn("U2", cpl_meta["rotation_review_recommended_refs"])
            self.assertNotIn("C1", cpl_meta["rotation_review_recommended_refs"])
            self.assertNotIn("U4", cpl_meta["rotation_review_recommended_refs"])
            self.assertEqual(cpl_meta["rotation_unverified_refs"], ["U5"])

            pack = build_fab_pack("jlcpcb-2l", tdir / "pack", pcb_path=pcb_path, contract=contract)
            self.assertIn("U1", pack["rotation_review_recommended_refs"])
            self.assertIn("U2", pack["rotation_review_recommended_refs"])
            self.assertEqual(pack["rotation_unverified_refs"], ["U5"])

    def test_auto_preview_export_and_skip_preview_flag(self) -> None:
        cli = kicad_gate.find_kicad_cli()
        if not cli:
            self.skipTest("kicad-cli not installed")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec = {
                "project": "preview_smoke",
                "board": {"width_mm": 40.0, "height_mm": 30.0, "layers": 2},
                "fab": {"mode": "jlcpcb-2l"},
                "components": [
                    {"ref": "R1", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "x_mm": 12.0, "y_mm": 15.0, "locked": True, "pins": {"1": "SIG1", "2": "GND"}},
                    {"ref": "R2", "value": "10k", "footprint": "Resistor_SMD:R_0805_2012Metric", "x_mm": 28.0, "y_mm": 15.0, "locked": True, "pins": {"1": "SIG1", "2": "GND"}},
                ],
            }
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

            # Default: previews enabled
            b_on = tdir / "build_on"
            _, rep_on = run_pipeline.run_pipeline(
                spec_path,
                b_on,
                routing_strategy="astar",
                skip_placement=True,
                no_kicad_lib=True,
            )
            prev_on = rep_on["stages"]["preview"]
            kicad_ver = _kicad_env.detect_kicad_version(cli)
            if kicad_ver is not None and kicad_ver[0] < 9:
                # KiCad 8.0 kicad-cli lacks `pcb render`; schematic SVG preview still succeeds.
                self.assertIn(prev_on["status"], ("passed", "partial"), msg=json.dumps(prev_on, indent=2))
                self.assertTrue(Path(prev_on["sch_svg"]).is_file())
                if prev_on["status"] == "passed":
                    self.assertTrue(Path(prev_on["pcb_top_png"]).is_file())
                    self.assertTrue(Path(prev_on["pcb_bottom_png"]).is_file())
            else:
                self.assertEqual(prev_on["status"], "passed", msg=json.dumps(prev_on, indent=2))
                self.assertTrue(Path(prev_on["pcb_top_png"]).is_file())
                self.assertTrue(Path(prev_on["pcb_bottom_png"]).is_file())
                self.assertTrue(Path(prev_on["sch_svg"]).is_file())
                self.assertEqual(rep_on["previews"]["pcb_top_png"], prev_on["pcb_top_png"])

            # With --skip-preview: skipped cleanly
            b_off = tdir / "build_off"
            _, rep_off = run_pipeline.run_pipeline(
                spec_path,
                b_off,
                routing_strategy="astar",
                skip_placement=True,
                skip_preview=True,
                no_kicad_lib=True,
            )
            self.assertEqual(rep_off["stages"]["preview"]["status"], "skipped")
            self.assertIsNone(rep_off["previews"]["pcb_top_png"])
            self.assertFalse((b_off / "reports" / "preview_pcb_top.png").exists())


if __name__ == "__main__":
    unittest.main()
