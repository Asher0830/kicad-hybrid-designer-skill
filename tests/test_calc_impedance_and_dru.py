#!/usr/bin/env python3
"""Unit and integration tests for F4 (NetClass / .kicad_dru) and F5 (calc_impedance.py CPWG & solder mask)."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import calc_impedance as ci  # noqa: E402
from scripts._sexp import dump_sexp_all, parse_sexp_all  # noqa: E402

from scripts._scaffold.netclasses import CANONICAL_NETCLASS_SET as CANONICAL_NETCLASSES  # noqa: E402

KICAD_CLI_CANDIDATES = (
    shutil.which("kicad-cli"),
    r"C:\Program Files\KiCad\10.0\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\9.0\bin\kicad-cli.exe",
    r"C:\Program Files\KiCad\8.0\bin\kicad-cli.exe",
)


def _find_kicad_cli() -> str | None:
    for cand in KICAD_CLI_CANDIDATES:
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def _extract_netclasses_from_dru(text: str) -> set[str]:
    return set(re.findall(r"NetClass\s*[!=]=\s*'([^']+)'", text))


def _uncoated_hammerstad_jensen(w_mm: float, h_mm: float, t_mm: float, er: float) -> float:
    u = max(w_mm / h_mm, 1e-4)
    if t_mm > 0:
        th = t_mm / h_mm
        coth_arg = math.sqrt(6.517 * u)
        coth_val = math.cosh(coth_arg) / max(math.sinh(coth_arg), 1e-12)
        u1 = u + (th / math.pi) * math.log(1.0 + (4.0 * math.e) / (th * coth_val * coth_val))
        ur = u + ((u1 - u) / 2.0) * (1.0 + 1.0 / math.cosh(math.sqrt(max(er - 1.0, 0.0))))
    else:
        ur = u
    a = (
        1.0
        + (1.0 / 49.0) * math.log((ur**4 + (ur / 52.0) ** 2) / (ur**4 + 0.432))
        + (1.0 / 18.7) * math.log(1.0 + (ur / 18.1) ** 3)
    )
    b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    eeff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (1.0 + 10.0 / ur) ** (-a * b)
    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / ur) ** 0.7528))
    return (376.730313668 / (2.0 * math.pi * math.sqrt(eeff))) * math.log(
        f_u / ur + math.sqrt(1.0 + (2.0 / ur) ** 2)
    )


class TestNetClassContractAndDru(unittest.TestCase):
    def test_canonical_netclasses_in_docs_and_dru(self) -> None:
        skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("## Canonical NetClass Contract", skill_text)
        for nc in CANONICAL_NETCLASSES:
            self.assertIn(f"`{nc}`", skill_text, msg=f"{nc} missing in SKILL.md")
        for flag in (
            "--mode",
            "--coplanar-gap-mm",
            "--solder-mask-thickness-mm",
            "--solder-mask-er",
            "--emit-dru",
        ):
            self.assertIn(flag, skill_text, msg=f"{flag} missing in SKILL.md")

        freerouting_text = (REPO_ROOT / "references" / "freerouting_workflow.md").read_text(encoding="utf-8")
        for nc in CANONICAL_NETCLASSES:
            self.assertIn(nc, freerouting_text, msg=f"{nc} missing in freerouting_workflow.md")

        compact_text = (REPO_ROOT / "references" / "compact_planar_routing.md").read_text(encoding="utf-8")
        for nc in CANONICAL_NETCLASSES:
            self.assertIn(nc, compact_text, msg=f"{nc} missing in compact_planar_routing.md")

        hs_text = (REPO_ROOT / "references" / "high_speed_rf_emc_rules.md").read_text(encoding="utf-8")
        for nc in ("POWER", "RF_50", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "HS_CLK", "SPI", "LOGIC", "DEFAULT"):
            self.assertIn(nc, hs_text, msg=f"{nc} missing in high_speed_rf_emc_rules.md")
        for kw in ("--mode cpwg", "--coplanar-gap-mm", "--solder-mask-thickness-mm", "--solder-mask-er", "LIBEVAL", ".matches("):
            self.assertIn(kw, hs_text, msg=f"{kw} missing in high_speed_rf_emc_rules.md")

        diy_text = (REPO_ROOT / "references" / "diy_water_wash_rules.md").read_text(encoding="utf-8")
        for nc in ("DEFAULT", "POWER", "LOGIC"):
            self.assertIn(nc, diy_text, msg=f"{nc} missing in diy_water_wash_rules.md")

        jlc_text = (REPO_ROOT / "references" / "jlcpcb_smt_rules.md").read_text(encoding="utf-8")
        for nc in ("DEFAULT", "POWER", "RF_50", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "HS_CLK", "SPI", "LOGIC"):
            self.assertIn(nc, jlc_text, msg=f"{nc} missing in jlcpcb_smt_rules.md")

    def test_all_resources_dru_parse_and_use_only_canonical_netclasses(self) -> None:
        dru_dir = REPO_ROOT / "resources"
        dru_files = sorted(dru_dir.glob("*.kicad_dru"))
        self.assertEqual(
            [p.name for p in dru_files],
            [
                "diy_water_wash.kicad_dru",
                "high_speed_4layer.kicad_dru",
                "high_voltage_creepage.kicad_dru",
                "power_motor_emc.kicad_dru",
                "rf_50ohm.kicad_dru",
            ],
        )

        for dru_path in dru_files:
            raw = dru_path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), msg=f"UTF-8 BOM in {dru_path.name}")
            text = raw.decode("utf-8")
            self.assertTrue(text.endswith("\n"), msg=f"Missing trailing newline in {dru_path.name}")
            forms = parse_sexp_all(text)
            self.assertGreaterEqual(len(forms), 5)
            self.assertEqual(forms[0], ["version", "1"])
            self.assertEqual(parse_sexp_all(dump_sexp_all(forms)), forms)

            found_classes = _extract_netclasses_from_dru(text)
            self.assertTrue(found_classes, msg=f"No NetClass conditions found in {dru_path.name}")
            self.assertTrue(
                found_classes.issubset(CANONICAL_NETCLASSES),
                msg=f"Non-canonical NetClasses in {dru_path.name}: {found_classes - CANONICAL_NETCLASSES}",
            )

        # Specific rule coverage checks
        diy_dru = (dru_dir / "diy_water_wash.kicad_dru").read_text(encoding="utf-8")
        self.assertIn("A.NetClass == 'POWER'", diy_dru)

        hs_dru = (dru_dir / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8")
        for nc in ("HS_CLK", "SPI", "RF_50", "DIFF_PAIR", "USB_DIFF", "ETH_DIFF", "POWER"):
            self.assertIn(f"'{nc}'", hs_dru)
        self.assertIn("A.NetClass == 'DIFF_PAIR'", hs_dru)

        pwr_dru = (dru_dir / "power_motor_emc.kicad_dru").read_text(encoding="utf-8")
        self.assertIn("A.NetName == 'SW*'", pwr_dru)
        self.assertIn("A.NetName == 'MOTOR*'", pwr_dru)
        self.assertNotIn("A.NetClass == 'POWER'", pwr_dru)
        self.assertIn("B.NetClass == 'LOGIC'", pwr_dru)
        self.assertNotIn(".matches(", pwr_dru)

    def test_kicad_cli_drc_validation_on_compatible_dru_files(self) -> None:
        kicad_cli = _find_kicad_cli()
        if not kicad_cli:
            self.skipTest("kicad-cli not installed")

        board_sexp = """(kicad_pcb (version 20240108) (generator "unittest")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "+12V")
  (net 2 "SIG_RF")
  (net 3 "SIG_CLK")
  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))
  (segment (start 5 5) (end 20 5) (width 0.25) (layer "F.Cu") (net 1))
  (segment (start 5 5.5) (end 20 5.5) (width 0.2) (layer "F.Cu") (net 2))
  (segment (start 5 10) (end 20 10) (width 0.2) (layer "B.Cu") (net 3))
  (segment (start 5 10.4) (end 20 10.4) (width 0.2) (layer "B.Cu") (net 2))
)
"""
        pro_json = json.dumps(
            {
                "net_settings": {
                    "classes": [
                        {"name": "Default"},
                        {"name": "POWER"},
                        {"name": "RF_50"},
                        {"name": "HS_CLK"},
                    ],
                    "netclass_assignments": {
                        "+12V": ["POWER"],
                        "SIG_RF": ["RF_50"],
                        "SIG_CLK": ["HS_CLK"],
                    },
                    "netclass_patterns": [
                        {"netclass": "POWER", "pattern": "+12V"},
                        {"netclass": "RF_50", "pattern": "SIG_RF"},
                        {"netclass": "HS_CLK", "pattern": "SIG_CLK"},
                    ],
                },
            }
        )

        def run_drc_with_dru(dru_text: str) -> dict:
            with tempfile.TemporaryDirectory() as tmp:
                tdir = Path(tmp)
                (tdir / "test_board.kicad_pcb").write_text(board_sexp, encoding="utf-8")
                (tdir / "test_board.kicad_pro").write_text(pro_json, encoding="utf-8")
                (tdir / "test_board.kicad_dru").write_text(dru_text, encoding="utf-8")
                out_json = tdir / "drc.json"
                proc = subprocess.run(
                    [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(out_json), str(tdir / "test_board.kicad_pcb")],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertIn(proc.returncode, (0, 5), msg=f"kicad-cli failed: {proc.stderr}")
                return json.loads(out_json.read_text(encoding="utf-8"))

        # 1. diy_water_wash.kicad_dru must flag DIY Water-Wash custom rules
        diy_report = run_drc_with_dru((REPO_ROOT / "resources" / "diy_water_wash.kicad_dru").read_text(encoding="utf-8"))
        diy_descs = " | ".join(v.get("description", "") for v in diy_report.get("violations", []))
        self.assertIn("DIY Water-Wash", diy_descs)

        # 2. high_speed_4layer.kicad_dru must flag Power Rail Separation & 3W Crosstalk
        hs_report = run_drc_with_dru((REPO_ROOT / "resources" / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8"))
        hs_descs = " | ".join(v.get("description", "") for v in hs_report.get("violations", []))
        self.assertIn("Power Rail Separation", hs_descs)
        self.assertIn("3W Crosstalk", hs_descs)

        # 3. power_motor_emc.kicad_dru must compile cleanly & flag SW*/MOTOR* rules natively
        pwr_board_sexp = """(kicad_pcb (version 20240108) (generator "unittest")
  (general (thickness 1.6))
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (44 "Edge.Cuts" user)
  )
  (net 0 "")
  (net 1 "SW_BUCK")
  (net 2 "MOTOR_A")
  (net 3 "+3V3")
  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type default)) (layer "Edge.Cuts"))
  (segment (start 5 5) (end 20 5) (width 0.25) (layer "F.Cu") (net 2))
  (segment (start 5 10) (end 20 10) (width 0.25) (layer "F.Cu") (net 1))
  (segment (start 5 10.35) (end 20 10.35) (width 0.25) (layer "F.Cu") (net 3))
)
"""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            (tdir / "pwr_board.kicad_pcb").write_text(pwr_board_sexp, encoding="utf-8")
            (tdir / "pwr_board.kicad_pro").write_text(pro_json, encoding="utf-8")
            (tdir / "pwr_board.kicad_dru").write_text(
                (REPO_ROOT / "resources" / "power_motor_emc.kicad_dru").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            pwr_drc = tdir / "pwr_drc.json"
            pwr_proc = subprocess.run(
                [kicad_cli, "pcb", "drc", "--format", "json", "-o", str(pwr_drc), str(tdir / "pwr_board.kicad_pcb")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertIn(pwr_proc.returncode, (0, 5), msg=f"kicad-cli failed: {pwr_proc.stderr}")
            pwr_report = json.loads(pwr_drc.read_text(encoding="utf-8"))
            pwr_descs = " | ".join(v.get("description", "") for v in pwr_report.get("violations", []))
            self.assertTrue(
                "Motor & VM High-Current" in pwr_descs or "min width 1.5000 mm" in pwr_descs,
                msg=f"Expected 1.5 mm MOTOR* track_width violation, got: {pwr_descs}",
            )
            self.assertIn("Motor/SMPS to 3V3 Logic Clearance", pwr_descs)

        # 4. calc_impedance.py --emit-dru must compile & flag Computed rules
        with tempfile.TemporaryDirectory() as tmp:
            emit_path = Path(tmp) / "emitted.kicad_dru"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "calc_impedance.py"), "--mode", "cpwg", "--emit-dru", str(emit_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            emit_report = run_drc_with_dru(emit_path.read_text(encoding="utf-8"))
            emit_descs = " | ".join(v.get("description", "") for v in emit_report.get("violations", []))
            self.assertIn("Computed", emit_descs)


class TestCalcImpedanceCpwgAndSolderMask(unittest.TestCase):
    def test_uncoated_microstrip_matches_hammerstad_jensen_exactly(self) -> None:
        for st in ci.STACKUPS.values():
            for w in (0.1, 0.25, 0.8, 2.5):
                for t in (0.0, st["t_mm"]):
                    got = ci.microstrip_z0(w, st["h_mm"], t, st["er"], t_sm_mm=0.0, er_sm=3.5)
                    expected = _uncoated_hammerstad_jensen(w, st["h_mm"], t, st["er"])
                    self.assertAlmostEqual(got, expected, places=12)

        # Default microstrip_z0(w, h, t, er) without extra args defaults to t_sm_mm=0.0
        self.assertEqual(
            ci.microstrip_z0(0.18, 0.1, 0.035, 4.1),
            ci.microstrip_z0(0.18, 0.1, 0.035, 4.1, t_sm_mm=0.0),
        )

    def test_solder_mask_monotonicity_both_modes(self) -> None:
        st = ci.STACKUPS["jlc-4l-3313"]
        t_sm_values = [0.0, 0.01, 0.025, 0.05, 0.1]
        er_sm_values = [1.0, 2.2, 3.5, 4.5]

        ms_by_tsm = [ci.microstrip_z0(0.18, st["h_mm"], st["t_mm"], st["er"], t_sm, 3.5) for t_sm in t_sm_values]
        cpw_by_tsm = [ci.cpwg_z0(0.18, 0.2, st["h_mm"], st["t_mm"], st["er"], t_sm, 3.5) for t_sm in t_sm_values]
        diff_ms_by_tsm = [
            ci.edge_coupled_zdiff(0.14, 0.15, st["h_mm"], st["t_mm"], st["er"], mode="microstrip", t_sm_mm=t_sm, er_sm=3.5)
            for t_sm in t_sm_values
        ]
        diff_cpw_by_tsm = [
            ci.edge_coupled_zdiff(0.14, 0.15, st["h_mm"], st["t_mm"], st["er"], mode="cpwg", coplanar_gap_mm=0.2, t_sm_mm=t_sm, er_sm=3.5)
            for t_sm in t_sm_values
        ]
        for series in (ms_by_tsm, cpw_by_tsm, diff_ms_by_tsm, diff_cpw_by_tsm):
            for i in range(len(series) - 1):
                self.assertGreater(series[i], series[i + 1])

        ms_by_ersm = [ci.microstrip_z0(0.18, st["h_mm"], st["t_mm"], st["er"], 0.025, er_sm) for er_sm in er_sm_values]
        cpw_by_ersm = [ci.cpwg_z0(0.18, 0.2, st["h_mm"], st["t_mm"], st["er"], 0.025, er_sm) for er_sm in er_sm_values]
        for series in (ms_by_ersm, cpw_by_ersm):
            for i in range(len(series) - 1):
                self.assertGreater(series[i], series[i + 1])

    def test_cpwg_gap_monotonicity_and_microstrip_limit(self) -> None:
        gaps = [0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0]
        for name, st in ci.STACKUPS.items():
            h, t, er = st["h_mm"], st["t_mm"], st["er"]
            z_ms = ci.microstrip_z0(0.25, h, t, er, t_sm_mm=0.025, er_sm=3.5)
            z_cpws = [ci.cpwg_z0(0.25, g, h, t, er, t_sm_mm=0.025, er_sm=3.5) for g in gaps]
            for i in range(len(z_cpws) - 1):
                self.assertLessEqual(z_cpws[i], z_cpws[i + 1], msg=f"{name}: {z_cpws}")
                self.assertLessEqual(z_cpws[i], z_ms)
            # Strict increase in active coplanar region (G <= 2h)
            self.assertLess(z_cpws[0], z_cpws[1])
            self.assertLess(z_cpws[1], z_cpws[2])

            z_far = ci.cpwg_z0(0.25, 100.0 * h, h, t, er, t_sm_mm=0.025, er_sm=3.5)
            self.assertLessEqual(z_far, z_ms)
            self.assertAlmostEqual(z_far, z_ms, delta=1e-4)

    def test_edge_cases_and_domain_validation(self) -> None:
        # Valid edge cases: t=0, t_sm=0, er=1.0, er_sm=1.0, very small G on thick 2-layer board
        z_air = ci.cpwg_z0(0.5, 0.02, 1.53, 0.0, 1.0, t_sm_mm=0.0, er_sm=1.0)
        self.assertTrue(math.isfinite(z_air) and z_air > 0.0)
        z_small_g_2l = ci.cpwg_z0(2.8, 0.05, 1.53, 0.035, 4.5, t_sm_mm=0.025, er_sm=3.5)
        self.assertTrue(math.isfinite(z_small_g_2l) and 15.0 < z_small_g_2l < 60.0)

        # Invalid math inputs raise ValueError
        bad_calls = [
            lambda: ci.microstrip_z0(0.0, 0.1, 0.035, 4.1),
            lambda: ci.microstrip_z0(0.2, 0.0, 0.035, 4.1),
            lambda: ci.microstrip_z0(0.2, 0.1, -0.01, 4.1),
            lambda: ci.microstrip_z0(0.2, 0.1, 0.035, 0.9),
            lambda: ci.microstrip_z0(0.2, 0.1, 0.035, 4.1, t_sm_mm=-0.01),
            lambda: ci.microstrip_z0(0.2, 0.1, 0.035, 4.1, t_sm_mm=0.025, er_sm=0.5),
            lambda: ci.microstrip_z0(float("nan"), 0.1, 0.035, 4.1),
            lambda: ci.cpwg_z0(0.2, 0.0, 0.1, 0.035, 4.1),
            lambda: ci.cpwg_z0(0.2, -0.1, 0.1, 0.035, 4.1),
            lambda: ci.edge_coupled_zdiff(0.2, 0.0, 0.1, 0.035, 4.1),
            lambda: ci.edge_coupled_zdiff(0.2, 0.15, 0.1, 0.035, 4.1, mode="stripline"),
            lambda: ci.edge_coupled_zdiff(0.2, 0.15, 0.1, 0.035, 4.1, mode="cpwg", coplanar_gap_mm=0.0),
            lambda: ci.solve_width_for_impedance(0.0, lambda w: 50.0 / w),
            lambda: ci.ipc2221_width_mm(0.0, 20.0, 1.0),
            lambda: ci.ipc2221_width_mm(1.0, 0.0, 1.0),
            lambda: ci.ipc2221_width_mm(1.0, 20.0, 0.0),
        ]
        for fn in bad_calls:
            with self.assertRaises(ValueError):
                fn()

    def test_cli_json_cpwg_solder_mask_emit_dru_and_error_exit(self) -> None:
        script = str(SCRIPTS_DIR / "calc_impedance.py")

        # Uncoated microstrip vs coated microstrip vs coated CPWG
        res_uncoated = subprocess.run(
            [sys.executable, script, "--stackup", "jlc-4l-3313", "--mode", "microstrip", "--solder-mask-thickness-mm", "0.0", "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        data_uncoated = json.loads(res_uncoated.stdout)
        self.assertEqual(data_uncoated["mode"], "microstrip")
        self.assertEqual(data_uncoated["params"]["solder_mask_thickness_mm"], 0.0)
        self.assertAlmostEqual(data_uncoated["single_ended"]["actual_ohm"], 50.0, delta=1e-2)
        self.assertAlmostEqual(data_uncoated["differential_pair"]["actual_ohm"], 90.0, delta=1e-2)

        with tempfile.TemporaryDirectory() as tmp:
            dru_out = Path(tmp) / "rules.kicad_dru"
            res_cpwg = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--stackup",
                    "jlc-4l-3313",
                    "--mode",
                    "cpwg",
                    "--coplanar-gap-mm",
                    "0.15",
                    "--solder-mask-thickness-mm",
                    "0.025",
                    "--solder-mask-er",
                    "3.5",
                    "--emit-dru",
                    str(dru_out),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            data_cpwg = json.loads(res_cpwg.stdout)
            self.assertEqual(data_cpwg["mode"], "cpwg")
            self.assertEqual(data_cpwg["params"]["coplanar_gap_mm"], 0.15)
            self.assertIn("eeff", data_cpwg["single_ended"])
            self.assertIn("actual_ohm", data_cpwg["single_ended"])
            # Solder mask + coplanar ground lowers Z0, so solved 50-ohm width is narrower than uncoated microstrip
            self.assertLess(data_cpwg["single_ended"]["width_mm"], data_uncoated["single_ended"]["width_mm"])
            self.assertAlmostEqual(data_cpwg["single_ended"]["actual_ohm"], 50.0, delta=1e-2)
            self.assertAlmostEqual(data_cpwg["differential_pair"]["actual_ohm"], 90.0, delta=1e-2)

            dru_bytes = dru_out.read_bytes()
            self.assertFalse(dru_bytes.startswith(b"\xef\xbb\xbf"))
            dru_text = dru_bytes.decode("utf-8")
            forms = parse_sexp_all(dru_text)
            self.assertEqual(len(forms), 6)
            self.assertEqual(forms[0], ["version", "1"])
            self.assertEqual(str(forms[-2][1]), "Same-Footprint NPTH Locating Hole Clearance")
            self.assertEqual(str(forms[-1][1]), "Fine-Pitch Power Pad Neckdown")
            emitted_classes = _extract_netclasses_from_dru(dru_text)
            self.assertEqual(emitted_classes, {"RF_50", "DIFF_PAIR", "POWER"})
            self.assertTrue(emitted_classes.issubset(CANONICAL_NETCLASSES))

        # Invalid CLI arguments must exit non-zero
        for bad_args in (
            ["--h-mm", "0"],
            ["--er", "0.5"],
            ["--coplanar-gap-mm", "-0.1"],
            ["--solder-mask-thickness-mm", "-0.01"],
            ["--solder-mask-er", "0.8"],
            ["--mode", "invalid"],
        ):
            bad_proc = subprocess.run([sys.executable, script, *bad_args], capture_output=True, text=True, check=False)
            self.assertNotEqual(bad_proc.returncode, 0, msg=f"Expected non-zero exit for {bad_args}")

    def test_emit_dru_creates_missing_parent_fails_cleanly_on_oserror_and_3w_floor(self) -> None:
        script = str(SCRIPTS_DIR / "calc_impedance.py")
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1. Missing parent directory is auto-created cleanly
            nested_dru = tdir / "missing_dir" / "sub" / "rules.kicad_dru"
            res_ok = subprocess.run(
                [sys.executable, script, "--h-mm", "0.05", "--z0", "80", "--emit-dru", str(nested_dru), "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)
            self.assertTrue(nested_dru.is_file())
            self.assertNotIn("Traceback", res_ok.stderr)

            # 2. JSON single_ended clearance_3w_mm floor matches DRU 0.200 mm floor
            jdata = json.loads(res_ok.stdout)
            self.assertGreaterEqual(jdata["single_ended"]["clearance_3w_mm"], 0.2)
            self.assertIn("(constraint clearance (min 0.200mm))", nested_dru.read_text(encoding="utf-8"))

            # 3. File-as-parent unwritable path fails cleanly with [FAIL] and no Traceback
            blocker = tdir / "blocker_file"
            blocker.write_text("not a dir", encoding="utf-8")
            bad_dru = blocker / "x.kicad_dru"
            res_bad = subprocess.run(
                [sys.executable, script, "--emit-dru", str(bad_dru)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_bad.returncode, 1)
            self.assertIn("[FAIL]", res_bad.stdout)
            self.assertNotIn("Traceback", res_bad.stderr)

    def test_jlc_6l_3313_and_contract_merge_dru_emit_pro(self) -> None:
        script = str(SCRIPTS_DIR / "calc_impedance.py")
        res_6l = subprocess.run(
            [sys.executable, script, "--stackup", "jlc-6l-3313", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_6l.returncode, 0, msg=res_6l.stderr)
        data_6l = json.loads(res_6l.stdout)
        self.assertEqual(data_6l["stackup"], "jlc-6l-3313")
        self.assertAlmostEqual(data_6l["params"]["er"], 4.10)
        self.assertAlmostEqual(data_6l["params"]["h_mm"], 0.0994)
        self.assertAlmostEqual(data_6l["single_ended"]["actual_ohm"], 50.0, delta=0.1)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            contract_path = tdir / "design.json"
            contract_path.write_text(
                json.dumps(
                    {
                        "project": "hs6_board",
                        "board": {"layers": 6, "width_mm": 80, "height_mm": 60},
                        "fab": {
                            "mode": "jlcpcb-6l-highspeed",
                            "stackup": "jlc-6l-3313",
                            "impedance": {"z0_ohm": 50, "zdiff_ohm": 90, "mode": "cpwg", "gap_mm": 0.15},
                            "power_current_a": 4.0,
                        },
                        "netclasses": {
                            "POWER": ["GND", "+3V3"],
                            "USB_DIFF": ["USB_D_P", "USB_D_N"],
                            "ETH_DIFF": ["ETH_TX_P", "ETH_TX_N"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            out_dru = tdir / "hs6_board.kicad_dru"
            out_pro = tdir / "hs6_board.kicad_pro"
            res = subprocess.run(
                [
                    sys.executable,
                    script,
                    "--contract", str(contract_path),
                    "--emit-dru", str(out_dru),
                    "--emit-pro", str(out_pro),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            dru_text = out_dru.read_text(encoding="utf-8")
            forms = parse_sexp_all(dru_text)
            self.assertEqual(forms[0], ["version", "1"])
            self.assertEqual(sum(1 for f in forms if f[0] == "version"), 1)
            self.assertIn("High-Speed 3W Crosstalk Clearance", dru_text)
            self.assertIn("Computed 50-Ohm Single-Ended", dru_text)

            pro_data = json.loads(out_pro.read_text(encoding="utf-8"))
            by_name = {c["name"]: c for c in pro_data["net_settings"]["classes"]}
            self.assertIn("Default", by_name)
            self.assertIn("track_width", by_name["POWER"])
            self.assertIn("diff_pair_gap", by_name["USB_DIFF"])
            self.assertIn("diff_pair_width", by_name["ETH_DIFF"])

    def test_phase1_dru_and_pro_calibration(self) -> None:
        hs_dru = (REPO_ROOT / "resources" / "high_speed_4layer.kicad_dru").read_text(encoding="utf-8")
        self.assertIn("Fine-Pitch Pad Fanout Clearance", hs_dru)
        self.assertIn("A.Type == 'Pad' || B.Type == 'Pad'", hs_dru)
        self.assertNotIn("Ethernet 100-Ohm Differential Skew Limit", hs_dru)

        contract = {
            "project": "eth_per_pair_test",
            "board": {"layers": 4, "width_mm": 80, "height_mm": 60},
            "fab": {"mode": "jlcpcb-4l-highspeed", "stackup": "jlc-4l-3313"},
            "netclasses": {
                "POWER": ["GND", "+3V3"],
                "USB_DIFF": ["USB_DP", "USB_DN"],
                "ETH_DIFF": ["ETH_TXP", "ETH_TXN", "ETH_RXP", "ETH_RXN"],
            },
        }
        fab_rules = ci.compute_fab_rules(contract)
        for nc_name, cfg in fab_rules["netclass_settings"].items():
            self.assertAlmostEqual(cfg["clearance"], 0.15, msg=f"{nc_name} clearance must equal 0.15mm fab floor")
        self.assertEqual(fab_rules["board_design_rules"]["min_through_hole_diameter"], 0.2)
        self.assertEqual(fab_rules["board_design_rules"]["min_track_width"], 0.12)
        merged = fab_rules["merged_dru"]
        self.assertIn("Computed Ethernet Pair ETH_TX Skew", merged)
        self.assertIn("Computed Ethernet Pair ETH_RX Skew", merged)
        self.assertIn("A.NetName == 'ETH_TXP' || A.NetName == 'ETH_TXN'", merged)
        self.assertGreater(merged.index("Fine-Pitch Pad Fanout Clearance"), merged.index("Computed 50-Ohm Single-Ended"))
        self.assertAlmostEqual(fab_rules["netclass_settings"]["LOGIC"]["track_width"], 0.2)
        contract_6l = {
            "project": "hs6_logic_width_test",
            "board": {"layers": 6, "width_mm": 80, "height_mm": 60},
            "fab": {"mode": "jlcpcb-6l-highspeed", "stackup": "jlc-6l-3313"},
            "netclasses": {"POWER": ["GND", "+3V3"], "LOGIC": ["DDR_DQ0"]},
        }
        fab_rules_6l = ci.compute_fab_rules(contract_6l)
        self.assertAlmostEqual(fab_rules_6l["netclass_settings"]["LOGIC"]["track_width"], 0.15)


if __name__ == "__main__":
    unittest.main()
