#!/usr/bin/env python3
"""Targeted unit tests for v0.1.0 release features (schema/--validate, waivers, --dry-run/.bak, cross-platform)."""

from __future__ import annotations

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
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import audit_si_emc, kicad_gate, optimize_placement, scaffold_kicad  # noqa: E402


class TestV010Features(unittest.TestCase):
    def test_contract_schema_json_valid_and_matches_canonical_netclasses(self) -> None:
        schema_path = RESOURCES_DIR / "contract.schema.json"
        self.assertTrue(schema_path.is_file())
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertIn("properties", schema)
        nc_enum = schema["properties"]["netclasses"]["propertyNames"]["enum"]
        self.assertEqual(tuple(nc_enum), scaffold_kicad.CANONICAL_NETCLASSES)

    def test_scaffold_validate_flag_valid_and_invalid_without_writing_files(self) -> None:
        res_ok = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "scaffold_kicad.py"),
                "--contract",
                str(FIXTURES_DIR / "t4_01_diy_water_wash.json"),
                "--validate",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ok.returncode, 0, msg=res_ok.stdout + res_ok.stderr)
        data = json.loads(res_ok.stdout)
        self.assertTrue(data["valid"])
        self.assertGreater(data["components"], 0)

        res_bad = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "scaffold_kicad.py"),
                "--contract",
                str(FIXTURES_DIR / "negative_noncanonical_netclass.json"),
                "--validate",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_bad.returncode, 1)
        bad_data = json.loads(res_bad.stdout)
        self.assertFalse(bad_data["valid"])
        self.assertIn("Non-canonical NetClass", bad_data["error"])

    def test_audit_rule_provenance_and_waive_with_mandatory_reason(self) -> None:
        pcb = FIXTURES_DIR / "golden_bad_si_emc.kicad_pcb"
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            out_json = tdir / "audit.json"
            # Baseline strict fails
            res_fail = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb",
                    str(pcb),
                    "--keepout",
                    "40,40,60,60",
                    "--strict",
                    "--out-json",
                    str(out_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_fail.returncode, 1)
            report = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertIn("rule_catalog", report)
            self.assertIn("SI-001", report["rule_catalog"])
            for cat, items in report["findings"].items():
                for item in items:
                    self.assertIn("rule_id", item, msg=f"Missing rule_id in {cat}")
                    self.assertIn("severity", item, msg=f"Missing severity in {cat}")
                    self.assertIn("basis", item, msg=f"Missing basis in {cat}")

            # Empty waiver reason must fail
            res_empty_reason = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb",
                    str(pcb),
                    "--waive-rule",
                    "SI-001@SPI_CLK:   ",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_empty_reason.returncode, 1)
            self.assertIn("reason", res_empty_reason.stderr.lower())

            # SI-005 waiver must be rejected (non-waivable hard error)
            res_si005 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb",
                    str(pcb),
                    "--waive-rule",
                    "SI-005@40,40,60,60:Cannot waive keepout",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_si005.returncode, 1)

            # Named waivers for waivable rules record waived_findings and clear them
            waivers_file = tdir / "waivers.json"
            waivers = [
                {"rule_id": "SI-001", "target": "SPI_CLK", "reason": "Reviewed 90-deg corner"},
                {"rule_id": "SI-002", "target": "USB_D", "reason": "Reviewed USB skew"},
                {"rule_id": "SI-003", "target": "SPI_CLK", "reason": "Reviewed return via"},
                {"rule_id": "SI-004", "target": "C1", "reason": "Reviewed cap placement"},
            ]
            waivers_file.write_text(json.dumps(waivers), encoding="utf-8")
            waived_json = tdir / "waived_audit.json"
            res_waived = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "audit_si_emc.py"),
                    "--pcb",
                    str(pcb),
                    "--waive",
                    str(waivers_file),
                    "--strict-warnings",
                    "--out-json",
                    str(waived_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_waived.returncode, 0, msg=res_waived.stdout + res_waived.stderr)
            w_report = json.loads(waived_json.read_text(encoding="utf-8"))
            self.assertGreater(w_report["summary"]["waived_count"], 0)
            self.assertEqual(len(w_report["waived_findings"]), w_report["summary"]["waived_count"])
            self.assertTrue(all("waived_by" in item for item in w_report["waived_findings"]))

    def test_optimize_placement_dry_run_auto_backup_no_backup_and_seed_determinism(self) -> None:
        src_pcb = FIXTURES_DIR / "golden_legacy_placement.kicad_pcb"
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            work_pcb = tdir / "board.kicad_pcb"
            work_pcb.write_text(src_pcb.read_text(encoding="utf-8"), encoding="utf-8")
            orig_bytes = work_pcb.read_bytes()

            dry_out = tdir / "should_not_exist.kicad_pcb"
            dry_json = tdir / "dry.json"
            res_dry = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(work_pcb),
                    "--out-pcb",
                    str(dry_out),
                    "--dry-run",
                    "--seed",
                    "77",
                    "--out-json",
                    str(dry_json),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_dry.returncode, 0, msg=res_dry.stdout + res_dry.stderr)
            self.assertFalse(dry_out.exists())
            self.assertEqual(work_pcb.read_bytes(), orig_bytes)
            dry_payload = json.loads(dry_json.read_text(encoding="utf-8"))
            self.assertTrue(dry_payload["dry_run"])
            self.assertIsNone(dry_payload["wrote_pcb"])

            # In-place overwrite creates .bak automatically
            res_inplace = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(work_pcb),
                    "--out-pcb",
                    str(work_pcb),
                    "--seed",
                    "77",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_inplace.returncode, 0, msg=res_inplace.stdout + res_inplace.stderr)
            bak_path = tdir / "board.kicad_pcb.bak"
            self.assertTrue(bak_path.is_file())
            self.assertEqual(bak_path.read_bytes(), orig_bytes)

            # --no-backup suppresses .bak creation
            no_bak_pcb = tdir / "nobak.kicad_pcb"
            no_bak_pcb.write_bytes(orig_bytes)
            res_nobak = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(no_bak_pcb),
                    "--out-pcb",
                    str(no_bak_pcb),
                    "--no-backup",
                    "--seed",
                    "77",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_nobak.returncode, 0, msg=res_nobak.stdout + res_nobak.stderr)
            self.assertFalse((tdir / "nobak.kicad_pcb.bak").exists())

            # Determinism with same seed
            json_a = tdir / "run_a.json"
            json_b = tdir / "run_b.json"
            for jout in (json_a, json_b):
                subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "optimize_placement.py"),
                        "--pcb",
                        str(src_pcb),
                        "--seed",
                        "99",
                        "--dry-run",
                        "--out-json",
                        str(jout),
                    ],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                    text=True,
                    check=True,
                )
            pa = json.loads(json_a.read_text(encoding="utf-8"))
            pb = json.loads(json_b.read_text(encoding="utf-8"))
            self.assertEqual(pa["leaderboard"], pb["leaderboard"])
            self.assertEqual(pa["deltas"], pb["deltas"])

    def test_kicad_gate_macos_linux_cli_discovery_and_waive_forwarding(self) -> None:
        mac_cli = "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"
        with mock.patch.object(kicad_gate.shutil, "which", return_value=None):
            with mock.patch.object(kicad_gate.glob, "glob", side_effect=lambda p: [mac_cli] if "Applications" in p else []):
                with mock.patch.object(Path, "is_file", return_value=True):
                    self.assertEqual(kicad_gate.find_kicad_cli(), mac_cli)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sch = tdir / "b.kicad_sch"
            pcb = tdir / "b.kicad_pcb"
            waive = tdir / "waive.json"
            sch.write_text("(kicad_sch)", encoding="utf-8")
            pcb.write_text("(kicad_pcb)", encoding="utf-8")
            waive.write_text("[]", encoding="utf-8")

            captured_cmds: list[list[str]] = []

            def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
                captured_cmds.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(kicad_gate, "find_kicad_cli", return_value="kicad-cli"):
                with mock.patch.object(kicad_gate, "run_cmd", side_effect=fake_run):
                    with mock.patch.object(
                        sys,
                        "argv",
                        [
                            "kicad_gate.py",
                            "--sch",
                            str(sch),
                            "--pcb",
                            str(pcb),
                            "--mode",
                            "jlcpcb-2l",
                            "--si-audit",
                            "--si-strict",
                            "--waive",
                            str(waive),
                            "--report-dir",
                            str(tdir / "rep"),
                        ],
                    ):
                        rc = kicad_gate.main()
            self.assertEqual(rc, 0)
            audit_cmds = [c for c in captured_cmds if any("audit_si_emc.py" in part for part in c)]
            self.assertEqual(len(audit_cmds), 1)
            self.assertIn("--waive", audit_cmds[0])

    def test_readme_quickstart_smoke(self) -> None:
        contract = FIXTURES_DIR / "t4_02_usb_spi_mcu.json"
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "demo_out"
            r1 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"), "--contract", str(contract), "--validate"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, msg=r1.stdout + r1.stderr)

            r2 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "scaffold_kicad.py"), "--contract", str(contract), "--out-dir", str(out_dir)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, msg=r2.stdout + r2.stderr)
            pcb_in = out_dir / "usb_spi_mcu_2l.kicad_pcb"
            sch_in = out_dir / "usb_spi_mcu_2l.kicad_sch"
            self.assertTrue(pcb_in.is_file())
            self.assertTrue(sch_in.is_file())

            pcb_placed = out_dir / "usb_spi_mcu_2l.placed.kicad_pcb"
            r3 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "optimize_placement.py"),
                    "--pcb",
                    str(pcb_in),
                    "--mode",
                    "balanced",
                    "--seed",
                    "42",
                    "--out-pcb",
                    str(pcb_placed),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r3.returncode, 0, msg=r3.stdout + r3.stderr)
            self.assertTrue(pcb_placed.is_file())

            r4 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "audit_si_emc.py"), "--pcb", str(pcb_placed)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r4.returncode, 0, msg=r4.stdout + r4.stderr)


if __name__ == "__main__":
    unittest.main()
