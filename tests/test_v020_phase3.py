#!/usr/bin/env python3
"""Unit, integration, benchmark, and live-KiCad tests for v0.2.0 Phase 3 (Constraint Placement + Bidirectional ECO)."""

from __future__ import annotations

import ast
import json
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import _sexp, audit_si_emc, kicad_gate, optimize_placement as opt, scaffold_kicad as sk, sync_eco  # noqa: E402


class TestContractPlacementValidation(unittest.TestCase):
    def test_contract_placement_valid_and_invalid(self) -> None:
        base = {
            "project": "place_v2",
            "board": {"width_mm": 70.0, "height_mm": 50.0, "layers": 2},
            "components": [
                {"ref": "U1", "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "x_mm": 35.0, "y_mm": 25.0, "pins": {"1": "+3V3", "2": "GND"}},
                {"ref": "C1", "footprint": "Capacitor_SMD:C_0603_1608Metric", "x_mm": 10.0, "y_mm": 10.0, "pins": {"1": "+3V3", "2": "GND"}},
            ],
            "placement": {
                "mode": "balanced",
                "seed": 7,
                "grid_mm": 0.5,
                "groups": [
                    {"anchor": "U1", "members": ["C1", "C1"], "max_dist_mm": 4.0, "weight": 1.5}
                ],
            },
        }
        norm = sk.validate_and_normalize_contract(base)
        self.assertEqual(norm["placement"]["mode"], "balanced")
        self.assertEqual(norm["placement"]["seed"], 7)
        self.assertEqual(norm["placement"]["grid_mm"], 0.5)
        self.assertEqual(norm["placement"]["groups"][0]["members"], ["C1"])

        bad_cases = [
            {"mode": "turbo"},
            {"seed": True},
            {"grid_mm": -0.5},
            {"groups": [{"anchor": "U1", "members": ["U1"]}]},
            {"groups": [{"anchor": "U1", "members": ["C1"], "max_dist_mm": 0}]},
            {"groups": [{"anchor": "U1", "members": []}]},
        ]
        for bad_pl in bad_cases:
            c = dict(base, placement=bad_pl)
            with self.assertRaises(ValueError, msg=f"Should reject {bad_pl}"):
                sk.validate_and_normalize_contract(c)


class TestConstraintAwarePlacement(unittest.TestCase):
    def test_keepout_and_groups_bad_vs_clean_fixtures_and_solver_resolution(self) -> None:
        groups = [{"anchor": "U1", "members": ["C1", "C2"], "max_dist_mm": 4.0, "weight": 1.0}]
        w = opt.MODE_WEIGHTS["balanced"]

        prob_clean = opt.extract_placement_problem(
            FIXTURES_DIR / "keepout_and_groups_clean.kicad_pcb", set(), proximity_groups=groups
        )
        m_clean = opt.evaluate_state(prob_clean, [(c["x"], c["y"], c["rot"]) for c in prob_clean["components"]], w)
        self.assertEqual(m_clean["keepout_violations"], 0)
        self.assertEqual(m_clean["group_violations"], 0)
        self.assertEqual(m_clean["overlaps"], 0)

        prob_bad = opt.extract_placement_problem(
            FIXTURES_DIR / "keepout_and_groups_bad.kicad_pcb", {"U1"}, proximity_groups=groups
        )
        m_bad = opt.evaluate_state(prob_bad, [(c["x"], c["y"], c["rot"]) for c in prob_bad["components"]], w)
        self.assertEqual(m_bad["keepout_violations"], 1)
        self.assertEqual(m_bad["group_violations"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            out_pcb = Path(tmp) / "fixed.kicad_pcb"
            out_json = Path(tmp) / "fixed.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(FIXTURES_DIR / "keepout_and_groups_bad.kicad_pcb"),
                    "--mode",
                    "balanced",
                    "--lock",
                    "U1",
                    "--group",
                    "U1:C1,C2:4.0",
                    "--seed",
                    "42",
                    "--out-pcb",
                    str(out_pcb),
                    "--out-json",
                    str(out_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(bench["leaderboard"]), 4)
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["keepout_violations"], 0)
            self.assertEqual(win["group_violations"], 0)
            self.assertEqual(win["overlaps"], 0)

            # Verify audit_si_emc SI-004 also passes on optimized board
            audit_res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(out_pcb)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(audit_res.returncode, 0, msg=audit_res.stdout + audit_res.stderr)

    def test_keepout_layer_semantics_copperpour_allowed_and_locked_exemption(self) -> None:
        pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "SIG")\n'
            '  (gr_rect (start 0 0) (end 80 60) (layer "Edge.Cuts"))\n'
            '  (footprint "T:ModLocked" (layer "F.Cu") (at 70 10 0) (locked yes)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -5 -5) (end 5 5) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (footprint "T:BackSMD" (layer "B.Cu") (at 70 10 0)\n'
            '    (property "Reference" "R_BACK")\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "B.CrtYd"))\n'
            '  )\n'
            '  (footprint "T:PourArea" (layer "F.Cu") (at 20 20 0)\n'
            '    (property "Reference" "R_POUR")\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (footprint "T:FrontHit" (layer "F.Cu") (at 70 10 0)\n'
            '    (property "Reference" "R_HIT")\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (name "F_KO") (layers "F.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))\n'
            '    (polygon (pts (xy 60 0) (xy 80 0) (xy 80 20) (xy 60 20)))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (name "POUR_ONLY_KO") (layers "F.Cu" "B.Cu")\n'
            '    (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))\n'
            '    (polygon (pts (xy 15 15) (xy 25 15) (xy 25 25) (xy 15 25)))\n'
            '  )\n'
            ')\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "ko_sem.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set())
            st = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
            m = opt.evaluate_state(prob, st, opt.MODE_WEIGHTS["balanced"])
            # Only R_HIT should trigger keepout_violations (U1 locked, R_BACK on B.Cu, R_POUR in copperpour-only zone)
            self.assertEqual(m["keepout_violations"], 1)

    def test_large_ic_edge_to_edge_proximity_via_contract(self) -> None:
        contract = {
            "project": "esp32_prox",
            "board": {"width_mm": 80.0, "height_mm": 60.0, "layers": 2},
            "components": [
                {
                    "ref": "U1",
                    "value": "ESP32-S3-WROOM-1",
                    "footprint": "RF_Module:ESP32-S3-WROOM-1",
                    "x_mm": 40.0,
                    "y_mm": 20.0,
                    "locked": True,
                    "pins": {"1": "GND", "2": "+3V3", "3": "IO0", "4": "IO1", "5": "IO2", "6": "IO3"},
                },
                {"ref": "C1", "value": "100nF", "footprint": "Capacitor_SMD:C_0603_1608Metric", "x_mm": 10.0, "y_mm": 50.0, "pins": {"1": "+3V3", "2": "GND"}},
                {"ref": "C2", "value": "100nF", "footprint": "Capacitor_SMD:C_0603_1608Metric", "x_mm": 70.0, "y_mm": 50.0, "pins": {"1": "+3V3", "2": "GND"}},
            ],
            "placement": {
                "mode": "balanced",
                "seed": 42,
                "grid_mm": 0.5,
                "groups": [{"anchor": "U1", "members": ["C1", "C2"], "max_dist_mm": 4.0}],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cpath = tdir / "design.json"
            cpath.write_text(json.dumps(contract), encoding="utf-8")
            out = sk.scaffold_from_contract(cpath, out_dir=tdir / "proj", no_kicad_lib=True)
            out_pcb = tdir / "proj" / "placed.kicad_pcb"
            out_json = tdir / "proj" / "bench.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(out["pcb"]),
                    "--contract",
                    str(cpath),
                    "--out-pcb",
                    str(out_pcb),
                    "--out-json",
                    str(out_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0)
            self.assertEqual(win["group_violations"], 0)
            # Verify --grid-mm 0.5 from contract applied to C1/C2
            prob_after = opt.extract_placement_problem(out_pcb, set())
            for c in prob_after["components"]:
                if not c["locked"]:
                    self.assertAlmostEqual(c["x"] % 0.5, round(c["x"] % 0.5 / 0.5) * 0.5, delta=1e-4)

    def test_incremental_evaluator_150_steps_parity_with_keepouts_and_groups(self) -> None:
        pcb = (
            '(kicad_pcb (version 20240108)\n'
            '  (net 0 "") (net 1 "GND") (net 2 "+3V3") (net 3 "SDA") (net 4 "SCL")\n'
            '  (gr_poly (pts (xy 0 0) (xy 90 0) (xy 90 45) (xy 45 45) (xy 45 90) (xy 0 90)) (layer "Edge.Cuts"))\n'
            '  (footprint "T:U1" (layer "F.Cu") (at 25 25 0)\n'
            '    (property "Reference" "U1")\n'
            '    (fp_rect (start -4 -4) (end 4 4) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -2 0) (size 0.8 0.8) (layers "F.Cu") (net 2 "+3V3"))\n'
            '    (pad "2" smd rect (at 2 0) (size 0.8 0.8) (layers "F.Cu") (net 3 "SDA"))\n'
            '  )\n'
            '  (footprint "T:C1" (layer "F.Cu") (at 35 25 0)\n'
            '    (property "Reference" "C1")\n'
            '    (fp_rect (start -1 -1) (end 1 1) (layer "F.CrtYd"))\n'
            '    (pad "1" smd rect (at -0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 2 "+3V3"))\n'
            '    (pad "2" smd rect (at 0.5 0) (size 0.6 0.6) (layers "F.Cu") (net 1 "GND"))\n'
            '  )\n'
            '  (footprint "T:C2" (layer "B.Cu") (at 15 25 90)\n'
            '    (property "Reference" "C2")\n'
            '    (fp_rect (start -1.5 -0.8) (end 1.5 0.8) (layer "B.CrtYd"))\n'
            '    (pad "1" smd rect (at -0.8 0) (size 0.6 0.6) (layers "B.Cu") (net 3 "SDA"))\n'
            '    (pad "2" smd rect (at 0.8 0) (size 0.6 0.6) (layers "B.Cu") (net 4 "SCL"))\n'
            '  )\n'
            '  (footprint "T:J1" (layer "F.Cu") (at 10 10 0) (locked yes)\n'
            '    (property "Reference" "J1")\n'
            '    (fp_rect (start -2 -2) (end 2 2) (layer "F.CrtYd"))\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 1.5 1.5) (layers "*.Cu") (net 4 "SCL"))\n'
            '  )\n'
            '  (zone (net 0) (net_name "") (name "KO1") (layers "F.Cu" "B.Cu")\n'
            '    (keepout (tracks not_allowed) (vias not_allowed) (pads not_allowed) (copperpour not_allowed) (footprints not_allowed))\n'
            '    (polygon (pts (xy 70 0) (xy 90 0) (xy 90 20) (xy 70 20)))\n'
            '  )\n'
            ')\n'
        )
        groups = [{"anchor": "U1", "members": ["C1", "C2"], "max_dist_mm": 4.0, "weight": 1.2}]
        w = opt.MODE_WEIGHTS["balanced"]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "parity_p3.kicad_pcb"
            p.write_text(pcb, encoding="utf-8")
            prob = opt.extract_placement_problem(p, set(), proximity_groups=groups)
            movable = [i for i, c in enumerate(prob["components"]) if not c["locked"]]
            init = [(c["x"], c["y"], c["rot"]) for c in prob["components"]]
            ev = opt.IncrementalEvaluator(prob, init, w)
            self.assertEqual(ev.metrics(), opt.evaluate_state(prob, ev.state, w))

            rng = random.Random(2026)
            for step in range(150):
                changes: dict[int, tuple[float, float, float]] = {}
                r = rng.random()
                if r < 0.6:
                    idx = rng.choice(movable)
                    changes[idx] = (rng.uniform(0.0, 90.0), rng.uniform(0.0, 90.0), rng.choice([0.0, 90.0, 180.0, 270.0]))
                else:
                    i1, i2 = rng.sample(movable, 2)
                    changes[i1] = (ev.state[i2][0], ev.state[i2][1], rng.choice([0.0, 90.0]))
                    changes[i2] = (ev.state[i1][0], ev.state[i1][1], rng.choice([180.0, 270.0]))
                undo = ev.apply_moves(changes)
                full = opt.evaluate_state(prob, ev.state, w)
                self.assertEqual(ev.metrics(), full, msg=f"step {step} applied")
                fresh = opt.IncrementalEvaluator(prob, ev.state, w)
                for k in ("hpwl", "area", "overlap_pen", "outline_pen", "keepout_pen", "group_pen", "score"):
                    self.assertLessEqual(abs(ev.raw_metrics()[k] - fresh.raw_metrics()[k]), 1e-9)
                if step % 3 == 1:
                    ev.rollback(undo)
                    self.assertEqual(ev.metrics(), opt.evaluate_state(prob, ev.state, w), msg=f"step {step} rollback")

    def test_200_component_dense_benchmark_zero_overlaps_and_grid_snap(self) -> None:
        # Synthetic 200-component SMD board mirroring README benchmark, plus --grid-mm 0.5 check
        rng = random.Random(42)
        lines = [
            '(kicad_pcb (version 20240108) (generator "bench_200")',
            '  (net 0 "") (net 1 "GND")',
        ]
        for nid in range(2, 62):
            lines.append(f'  (net {nid} "NET_{nid}")')
        lines.append('  (gr_rect (start 0 0) (end 120 100) (stroke (width 0.1)) (layer "Edge.Cuts"))')
        for idx in range(200):
            x = round(rng.uniform(8.0, 112.0), 2)
            y = round(rng.uniform(8.0, 92.0), 2)
            n1 = 2 + (idx % 60)
            n2 = 2 + ((idx + 7) % 60)
            lines.append(
                f'  (footprint "Resistor_SMD:R_0805" (layer "F.Cu") (at {x} {y} 0)\n'
                f'    (property "Reference" "R{idx + 1}")\n'
                f'    (fp_rect (start -1.6 -0.95) (end 1.6 0.95) (layer "F.CrtYd"))\n'
                f'    (pad "1" smd rect (at -0.95 0) (size 1.0 1.3) (layers "F.Cu") (net {n1} "NET_{n1}"))\n'
                f'    (pad "2" smd rect (at 0.95 0) (size 1.0 1.3) (layers "F.Cu") (net {n2} "NET_{n2}"))\n'
                "  )"
            )
        lines.append(")")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pcb = tdir / "dense_200.kicad_pcb"
            pcb.write_text("\n".join(lines) + "\n", encoding="utf-8")
            out_pcb = tdir / "dense_200.placed.kicad_pcb"
            out_json = tdir / "dense_200.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(pcb),
                    "--mode",
                    "zero-jumper",
                    "--seed",
                    "42",
                    "--grid-mm",
                    "0.5",
                    "--out-pcb",
                    str(out_pcb),
                    "--out-json",
                    str(out_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            bench = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertGreater(bench["leaderboard"][0]["overlaps"], 0)
            win = next(r for r in bench["leaderboard"] if r["algorithm"] == bench["winner"])
            self.assertEqual(win["overlaps"], 0, msg=f"Residual overlaps in 200-comp winner: {win}")
            self.assertEqual(win["outline_violations"], 0)

            prob_after = opt.extract_placement_problem(out_pcb, set())
            for c in prob_after["components"]:
                self.assertAlmostEqual(c["x"], opt.snap_to_grid(c["x"], 0.5), places=4)
                self.assertAlmostEqual(c["y"], opt.snap_to_grid(c["y"], 0.5), places=4)
            re_eval = opt.evaluate_state(
                prob_after, [(c["x"], c["y"], c["rot"]) for c in prob_after["components"]], opt.MODE_WEIGHTS["zero-jumper"]
            )
            self.assertEqual(re_eval["overlaps"], 0)
            self.assertAlmostEqual(re_eval["score"], win["score"], delta=0.1)


class TestBidirectionalEcoSync(unittest.TestCase):
    def _base_contract(self) -> dict:
        return {
            "project": "eco_demo",
            "board": {"width_mm": 80.0, "height_mm": 60.0, "layers": 2, "thickness_mm": 1.6, "outline": "rect", "center_on_sheet": False},
            "fab": {"mode": "jlcpcb-2l", "stackup": "jlc-2l-1.6", "power_current_a": 2.0},
            "netclasses": {"POWER": ["+3V3", "GND"], "SPI": ["SCK", "MOSI"]},
            "pours": [{"net": "GND", "layer": "B.Cu", "clearance_mm": 0.3, "priority": 0}],
            "keepouts": [{"name": "ANT_KO", "x1_mm": 60.0, "y1_mm": 0.0, "x2_mm": 80.0, "y2_mm": 20.0}],
            "placement": {"mode": "balanced", "seed": 42, "groups": [{"anchor": "U1", "members": ["C1"], "max_dist_mm": 4.0}]},
            "verification": {
                "si_audit": True,
                "waivers": [{"rule_id": "SI-004", "target": "C1", "reason": "Verified near regulator"}],
            },
            "components": [
                {
                    "ref": "U1",
                    "value": "MCU",
                    "footprint": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
                    "lib_id": "Custom:MCU",
                    "x_mm": 30.0,
                    "y_mm": 30.0,
                    "pins": {"1": "+3V3", "2": "GND", "3": "SCK", "4": "MOSI"},
                },
                {
                    "ref": "C1",
                    "value": "100nF",
                    "footprint": "Capacitor_SMD:C_0603_1608Metric",
                    "lib_id": "Device:C",
                    "lcsc": "C14663",
                    "x_mm": 24.0,
                    "y_mm": 30.0,
                    "pins": {"1": "+3V3", "2": "GND"},
                },
                {
                    "ref": "R1",
                    "value": "10k",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "lib_id": "Device:R",
                    "lcsc": "C17414",
                    "x_mm": 45.0,
                    "y_mm": 30.0,
                    "pins": {"1": "SCK", "2": "OLD_NET"},
                },
                {
                    "ref": "R_DEL",
                    "value": "1k",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "lib_id": "Device:R",
                    "x_mm": 50.0,
                    "y_mm": 45.0,
                    "pins": {"1": "OLD_NET", "2": "GND"},
                },
            ],
            "mounting_holes": [[5.0, 5.0], {"ref": "MH_GND", "x_mm": 75.0, "y_mm": 55.0, "net": "GND"}],
        }

    def test_sync_eco_stdlib_only_dual_import_and_cli_errors(self) -> None:
        files = [SCRIPTS_DIR / "sync_eco.py", *sorted((SCRIPTS_DIR / "_eco").glob("*.py"))]
        allowed = set(sys.stdlib_module_names) | {
            "_sexp",
            "scripts._sexp",
            "_eco",
            "scripts._eco",
            "_scaffold",
            "scripts._scaffold",
            "_placement",
            "scripts._placement",
            "calc_impedance",
            "scripts",
            "__future__",
        }
        allowed_rel = {"_sexp", "_eco", "_scaffold", "_placement", "common", "forward", "reverse", "calc_impedance"}
        for fpath in files:
            tree = ast.parse(fpath.read_text(encoding="utf-8"))
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imported.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        if node.module:
                            mod_name = node.module.split(".")[0]
                            self.assertIn(mod_name, allowed_rel, msg=f"Unexpected relative import in {fpath.name}: {node.module}")
                        else:
                            for alias in node.names:
                                self.assertIn(alias.name.split(".")[0], allowed_rel, msg=f"Unexpected relative import in {fpath.name}: {alias.name}")
                    elif node.module:
                        imported.add(node.module.split(".")[0])
            self.assertFalse(imported - allowed, msg=f"Non-stdlib imports in {fpath.name}: {imported - allowed}")

        for code in (
            "import sys; sys.path.insert(0, 'scripts'); import sync_eco, _sexp; assert sync_eco.parse_sexp is _sexp.parse_sexp",
            "from scripts import sync_eco, _sexp; assert sync_eco.dump_sexp is _sexp.dump_sexp",
        ):
            res = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{bad", encoding="utf-8")
            pcb = Path(tmp) / "bad.kicad_pcb"
            pcb.write_text("(kicad_pcb (net 1", encoding="utf-8")
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "sync_eco.py"), "--direction", "forward", "--spec", str(bad), "--pcb", str(pcb)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 1)
            self.assertIn("[FAIL]", res.stdout)
            self.assertNotIn("Traceback", res.stderr)

    def test_forward_eco_preserves_poses_routing_filled_pours_and_prunes_orphan_copper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(self._base_contract(), indent=2), encoding="utf-8")
            out = sk.scaffold_from_contract(spec_path, out_dir=tdir / "proj", no_kicad_lib=True)
            pcb_path = out["pcb"]
            sch_path = out["sch"]

            # Simulate user GUI/MCP edits on PCB: move C1, lock it, add routing on SCK and OLD_NET, add filled_polygon on GND pour
            pcb_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            nets = sync_eco.extract_pcb_nets(pcb_ast)
            name_to_id = {v: k for k, v in nets.items() if v}
            sck_id = name_to_id["SCK"]
            old_id = name_to_id["OLD_NET"]

            for fp in _sexp.find_all_sub(pcb_ast, "footprint"):
                info = sync_eco.extract_footprint_info(fp, nets)
                if info["ref"] == "C1":
                    _sexp.find_sub(fp, "at")[1:4] = [27.25, 31.75, 90]
                    fp.insert(2, ["locked", "yes"])

            # Add surviving copper (SCK segment/arc/via) + orphan copper (OLD_NET segment/via)
            pcb_ast.append(["segment", ["start", 30, 30], ["end", 45, 30], ["width", 0.25], ["layer", _sexp.QuotedStr("F.Cu")], ["net", sck_id]])
            pcb_ast.append(["arc", ["start", 30, 30], ["mid", 35, 28], ["end", 40, 30], ["width", 0.25], ["layer", _sexp.QuotedStr("F.Cu")], ["net", sck_id]])
            pcb_ast.append(["via", ["at", 40, 30], ["size", 0.8], ["drill", 0.4], ["layers", _sexp.QuotedStr("F.Cu"), _sexp.QuotedStr("B.Cu")], ["net", sck_id]])
            pcb_ast.append(["segment", ["start", 45, 30], ["end", 50, 45], ["width", 0.25], ["layer", _sexp.QuotedStr("F.Cu")], ["net", old_id]])
            pcb_ast.append(["via", ["at", 50, 45], ["size", 0.8], ["drill", 0.4], ["layers", _sexp.QuotedStr("F.Cu"), _sexp.QuotedStr("B.Cu")], ["net", old_id]])

            # Add filled_polygon to GND pour zone
            for z in _sexp.find_all_sub(pcb_ast, "zone"):
                if _sexp.find_sub(z, "keepout") is None:
                    z.append(["filled_polygon", ["layer", _sexp.QuotedStr("B.Cu")], ["pts", ["xy", 0, 0], ["xy", 80, 0], ["xy", 80, 60], ["xy", 0, 60]]])

            pcb_path.write_text(_sexp.dump_sexp(pcb_ast) + "\n", encoding="utf-8")

            # Mutate design.json: remove R_DEL + OLD_NET, update R1 value/lcsc/pins/footprint, add R2 on NEW_NET
            new_spec = self._base_contract()
            new_spec["components"] = [c for c in new_spec["components"] if c["ref"] != "R_DEL"]
            for c in new_spec["components"]:
                if c["ref"] == "R1":
                    c["value"] = "4.7k"
                    c["lcsc"] = "C25900"
                    c["footprint"] = "Resistor_SMD:R_1206_3216Metric"
                    c["pins"] = {"1": "SCK", "2": "NEW_NET"}
            new_spec["components"].append(
                {
                    "ref": "R2",
                    "value": "2.2k",
                    "footprint": "Resistor_SMD:R_0603_1608Metric",
                    "lib_id": "Device:R",
                    "x_mm": 55.0,
                    "y_mm": 30.0,
                    "pins": {"1": "NEW_NET", "2": "GND"},
                }
            )
            spec_path.write_text(json.dumps(new_spec, indent=2), encoding="utf-8")

            diff_json = tdir / "eco_diff.json"
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "sync_eco.py"),
                    "--direction",
                    "forward",
                    "--spec",
                    str(spec_path),
                    "--pcb",
                    str(pcb_path),
                    "--no-kicad-lib",
                    "--diff-json",
                    str(diff_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stdout + res.stderr)
            self.assertTrue(pcb_path.with_name(pcb_path.name + ".bak").is_file())
            self.assertTrue(sch_path.with_name(sch_path.name + ".bak").is_file())

            diff = json.loads(diff_json.read_text(encoding="utf-8"))
            self.assertEqual(diff["components"]["added"], ["R2"])
            self.assertEqual(diff["components"]["removed"], ["R_DEL"])
            self.assertEqual(diff["copper"]["preserved"]["segment"], 1)
            self.assertEqual(diff["copper"]["preserved"]["arc"], 1)
            self.assertEqual(diff["copper"]["preserved"]["via"], 1)
            self.assertEqual(diff["copper"]["pruned"]["segment"], 1)
            self.assertEqual(diff["copper"]["pruned"]["via"], 1)

            after_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            after_nets = sync_eco.extract_pcb_nets(after_ast)
            after_name_to_id = {v: k for k, v in after_nets.items() if v}
            self.assertEqual(after_name_to_id["SCK"], sck_id)
            self.assertNotIn("OLD_NET", after_name_to_id)
            self.assertIn("NEW_NET", after_name_to_id)

            # Surviving SCK copper + filled_polygon on GND pour preserved intact
            self.assertEqual(len(_sexp.find_all_sub(after_ast, "segment")), 1)
            self.assertEqual(len(_sexp.find_all_sub(after_ast, "arc")), 1)
            self.assertEqual(len(_sexp.find_all_sub(after_ast, "via")), 1)
            pours = [z for z in _sexp.find_all_sub(after_ast, "zone") if _sexp.find_sub(z, "keepout") is None]
            self.assertEqual(len(pours), 1)
            self.assertIsNotNone(_sexp.find_sub(pours[0], "filled_polygon"))

            # C1 preserved GUI pose (27.25, 31.75, 90) & locked=True; R1 rebuilt at old (45, 30) with new footprint & value
            fps_by_ref = {}
            for fp in _sexp.find_all_sub(after_ast, "footprint"):
                inf = sync_eco.extract_footprint_info(fp, after_nets)
                fps_by_ref[inf["ref"]] = inf
            self.assertNotIn("R_DEL", fps_by_ref)
            self.assertIn("R2", fps_by_ref)
            self.assertAlmostEqual(fps_by_ref["C1"]["x_mm"], 27.25)
            self.assertAlmostEqual(fps_by_ref["C1"]["y_mm"], 31.75)
            self.assertAlmostEqual(fps_by_ref["C1"]["rot_deg"], 90.0)
            self.assertTrue(fps_by_ref["C1"]["locked"])
            self.assertEqual(fps_by_ref["R1"]["footprint"], "Resistor_SMD:R_1206_3216Metric")
            self.assertEqual(fps_by_ref["R1"]["value"], "4.7k")
            self.assertEqual(fps_by_ref["R1"]["lcsc"], "C25900")
            self.assertAlmostEqual(fps_by_ref["R1"]["x_mm"], 45.0)
            self.assertEqual(fps_by_ref["R1"]["pad_nets"]["2"], "NEW_NET")

            # Live KiCad CLI validation on synced SCH & PCB if installed
            kicad_cli = kicad_gate.find_kicad_cli()
            if kicad_cli:
                erc_json = tdir / "erc.json"
                p_erc = subprocess.run(
                    [kicad_cli, "sch", "erc", "--format", "json", "-o", str(erc_json), str(sch_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertIn(p_erc.returncode, (0, 5), msg=p_erc.stderr)
                erc_data = json.loads(erc_json.read_text(encoding="utf-8"))
                erc_errs = [v for sh in erc_data.get("sheets", []) for v in sh.get("violations", []) if v.get("severity") == "error"]
                self.assertEqual(erc_errs, [], msg=f"ERC errors after forward ECO: {erc_errs}")

                drc_json = tdir / "drc.json"
                p_drc = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(drc_json), str(pcb_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertIn(p_drc.returncode, (0, 5), msg=p_drc.stderr)

    def test_reverse_eco_and_bidirectional_roundtrip_plus_1layer_protection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(self._base_contract(), indent=2), encoding="utf-8")
            out = sk.scaffold_from_contract(spec_path, out_dir=tdir / "proj", no_kicad_lib=True)
            pcb_path = out["pcb"]

            # Modify PCB: move/rotate/flip C1, move shorthand mounting hole H1, change board to 95x65, add keepout
            pcb_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            nets = sync_eco.extract_pcb_nets(pcb_ast)
            for fp in _sexp.find_all_sub(pcb_ast, "footprint"):
                inf = sync_eco.extract_footprint_info(fp, nets)
                if inf["ref"] == "C1":
                    _sexp.find_sub(fp, "at")[1:4] = [33.5, 29.5, 270]
                    _sexp.find_sub(fp, "layer")[1] = _sexp.QuotedStr("B.Cu")
                    fp.insert(2, ["locked", "yes"])
                elif inf["ref"] == "H1":
                    _sexp.find_sub(fp, "at")[1:3] = [6.0, 6.0]

            for item in pcb_ast:
                if isinstance(item, list) and item and item[0] == "gr_rect":
                    _sexp.find_sub(item, "end")[1:3] = [95.0, 65.0]
            pcb_ast.append(
                [
                    "zone",
                    ["net", 0],
                    ["net_name", _sexp.QuotedStr("")],
                    ["name", _sexp.QuotedStr("NEW_KO")],
                    ["layers", _sexp.QuotedStr("F.Cu")],
                    ["keepout", ["tracks", "not_allowed"], ["footprints", "not_allowed"]],
                    ["polygon", ["pts", ["xy", 5, 40], ["xy", 20, 40], ["xy", 20, 55], ["xy", 5, 55]]],
                ]
            )
            pcb_path.write_text(_sexp.dump_sexp(pcb_ast) + "\n", encoding="utf-8")

            res_rev = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "sync_eco.py"),
                    "--direction",
                    "reverse",
                    "--spec",
                    str(spec_path),
                    "--pcb",
                    str(pcb_path),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_rev.returncode, 0, msg=res_rev.stdout + res_rev.stderr)
            self.assertTrue(spec_path.with_name("design.json.bak").is_file())

            rev_spec = json.loads(spec_path.read_text(encoding="utf-8"))
            # Engineering metadata preserved 100%
            self.assertEqual(rev_spec["fab"], self._base_contract()["fab"])
            self.assertEqual(rev_spec["placement"], self._base_contract()["placement"])
            self.assertEqual(rev_spec["verification"], self._base_contract()["verification"])
            self.assertEqual(rev_spec["pours"], self._base_contract()["pours"])
            # Board & keepouts updated
            self.assertAlmostEqual(rev_spec["board"]["width_mm"], 95.0)
            self.assertAlmostEqual(rev_spec["board"]["height_mm"], 65.0)
            self.assertEqual(len(rev_spec["keepouts"]), 2)
            self.assertEqual(rev_spec["keepouts"][1]["name"], "NEW_KO")
            # Component & shorthand mounting hole updated while preserving lcsc/pins/lib_id
            c1 = next(c for c in rev_spec["components"] if c["ref"] == "C1")
            self.assertAlmostEqual(c1["x_mm"], 33.5)
            self.assertAlmostEqual(c1["y_mm"], 29.5)
            self.assertAlmostEqual(c1["rot_deg"], 270.0)
            self.assertEqual(c1["layer"], "B.Cu")
            self.assertTrue(c1["locked"])
            self.assertEqual(c1["lcsc"], "C14663")
            self.assertEqual(rev_spec["mounting_holes"][0], [6.0, 6.0])

            # 1-layer DIY protection: layers=1 must stay 1 after reverse ECO
            diy_spec_path = tdir / "diy.json"
            diy_spec = json.loads((FIXTURES_DIR / "t4_01_diy_water_wash.json").read_text(encoding="utf-8"))
            diy_spec["board"]["layers"] = 1
            diy_spec_path.write_text(json.dumps(diy_spec), encoding="utf-8")
            diy_out = sk.scaffold_from_contract(diy_spec_path, out_dir=tdir / "diy_proj", no_kicad_lib=True)
            sync_eco.run_reverse_eco(diy_spec_path, diy_out["pcb"], no_backup=True)
            diy_after = json.loads(diy_spec_path.read_text(encoding="utf-8"))
            self.assertEqual(diy_after["board"]["layers"], 1)

    def test_full_bidirectional_roundtrip_with_optimize_and_eco_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            spec_path = tdir / "design.json"
            spec_path.write_text(json.dumps(self._base_contract(), indent=2), encoding="utf-8")
            out = sk.scaffold_from_contract(spec_path, out_dir=tdir / "proj", no_kicad_lib=True)
            pcb_path = out["pcb"]

            # Run optimize_placement with --contract
            res_opt = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(pcb_path),
                    "--contract",
                    str(spec_path),
                    "--lock",
                    "U1",
                    "--out-pcb",
                    str(pcb_path),
                    "--no-backup",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_opt.returncode, 0, msg=res_opt.stdout + res_opt.stderr)

            # Reverse ECO back to design.json
            sync_eco.run_reverse_eco(spec_path, pcb_path, no_backup=True)
            mid_spec = json.loads(spec_path.read_text(encoding="utf-8"))
            c1_mid = next(c for c in mid_spec["components"] if c["ref"] == "C1")

            # Add copper segment on SCK and add R_NEW in design.json, then Forward ECO
            pcb_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            nets = sync_eco.extract_pcb_nets(pcb_ast)
            sck_id = next(k for k, v in nets.items() if v == "SCK")
            pcb_ast.append(["segment", ["start", 25, 25], ["end", 35, 25], ["width", 0.25], ["layer", _sexp.QuotedStr("F.Cu")], ["net", sck_id]])
            pcb_path.write_text(_sexp.dump_sexp(pcb_ast) + "\n", encoding="utf-8")

            mid_spec["components"].append(
                {
                    "ref": "R_NEW",
                    "value": "4.7k",
                    "footprint": "Resistor_SMD:R_0805_2012Metric",
                    "lib_id": "Device:R",
                    "x_mm": 60.0,
                    "y_mm": 40.0,
                    "pins": {"1": "+3V3", "2": "GND"},
                }
            )
            spec_path.write_text(json.dumps(mid_spec, indent=2), encoding="utf-8")

            # --dry-run must not mutate PCB
            orig_bytes = pcb_path.read_bytes()
            dry_diff = sync_eco.run_forward_eco(spec_path, pcb_path, no_kicad_lib=True, dry_run=True)
            self.assertEqual(dry_diff["components"]["added"], ["R_NEW"])
            self.assertEqual(pcb_path.read_bytes(), orig_bytes)

            # Real forward ECO
            fwd_diff = sync_eco.run_forward_eco(spec_path, pcb_path, no_kicad_lib=True, no_backup=True)
            self.assertEqual(fwd_diff["components"]["added"], ["R_NEW"])
            self.assertEqual(fwd_diff["copper"]["preserved"]["segment"], 1)

            final_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            final_nets = sync_eco.extract_pcb_nets(final_ast)
            final_fps = {
                inf["ref"]: inf
                for inf in (sync_eco.extract_footprint_info(fp, final_nets) for fp in _sexp.find_all_sub(final_ast, "footprint"))
            }
            self.assertAlmostEqual(final_fps["C1"]["x_mm"], c1_mid["x_mm"], places=3)
            self.assertAlmostEqual(final_fps["C1"]["y_mm"], c1_mid["y_mm"], places=3)
            self.assertIn("R_NEW", final_fps)
            self.assertEqual(len(_sexp.find_all_sub(final_ast, "segment")), 1)

            # --keep-orphan-copper reassigns removed net segment to net 0 instead of deleting
            mid_spec["netclasses"]["SPI"] = ["MOSI"]
            mid_spec["components"] = [c for c in mid_spec["components"] if c["ref"] != "R_NEW"]
            for c in mid_spec["components"]:
                if c["ref"] == "R1":
                    c["pins"] = {"1": "MOSI", "2": "GND"}
                elif c["ref"] == "U1":
                    c["pins"] = {"1": "+3V3", "2": "GND", "3": "GND", "4": "MOSI"}
            spec_path.write_text(json.dumps(mid_spec, indent=2), encoding="utf-8")
            orphan_diff = sync_eco.run_forward_eco(
                spec_path, pcb_path, no_kicad_lib=True, keep_orphan_copper=True, no_backup=True
            )
            self.assertEqual(orphan_diff["copper"]["reassigned_net0"]["segment"], 1)
            re_ast = _sexp.parse_sexp(pcb_path.read_text(encoding="utf-8"))
            segs = _sexp.find_all_sub(re_ast, "segment")
            self.assertEqual(len(segs), 1)
            self.assertEqual(int(_sexp.find_sub(segs[0], "net")[1]), 0)


if __name__ == "__main__":
    unittest.main()
