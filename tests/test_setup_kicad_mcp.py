#!/usr/bin/env python3
"""Unit tests for scripts/setup_kicad_mcp.py (on-demand external KiCAD-MCP-Server helper)."""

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
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import setup_kicad_mcp  # noqa: E402


class TestSetupKicadMcp(unittest.TestCase):
    def test_check_json_detects_missing_and_present_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "KiCAD-MCP-Server"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "setup_kicad_mcp.py"), "--check", "--install-dir", str(target), "--json"],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            data = json.loads(res.stdout)
            self.assertFalse(data["installed"])
            self.assertEqual(data["upstream_license"], "MIT")
            self.assertEqual(data["upstream_ref"], "v2.9.0")
            self.assertIn("mixelpixx/KiCAD-MCP-Server", data["upstream_repo"])

            entry = target / "dist" / "index.js"
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.write_text("// stub", encoding="utf-8")

            env_after = setup_kicad_mcp.check_environment(target)
            self.assertTrue(env_after["installed"])

    def test_print_config_returns_valid_mcp_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp_dir"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "setup_kicad_mcp.py"), "--print-config", "--install-dir", str(target)],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            cfg = json.loads(res.stdout)
            kicad_cfg = cfg["mcpServers"]["kicad"]
            self.assertEqual(kicad_cfg["command"], "node")
            self.assertTrue(kicad_cfg["args"][0].endswith(str(Path("dist") / "index.js")))

    def test_install_requires_consent_in_noninteractive_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp_dir"
            res = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "setup_kicad_mcp.py"), "--install", "--install-dir", str(target), "--json"],
                cwd=str(REPO_ROOT),
                input="",
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("CONSENT_REQUIRED", res.stderr)
            self.assertIn("git clone", res.stderr)
            self.assertIn("v2.9.0", res.stderr)
            self.assertFalse(target.exists())

    def test_dry_run_install_plans_clone_and_build_without_touching_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp_dir"
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "setup_kicad_mcp.py"),
                    "--install",
                    "--dry-run",
                    "--install-dir",
                    str(target),
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            payload = json.loads(res.stdout)
            self.assertEqual(payload["status"], "dry_run")
            self.assertFalse(target.exists())
            cmds = [" ".join(step["cmd"]) for step in payload["steps"]]
            self.assertTrue(any("git" in c and "clone" in c for c in cmds))
            self.assertTrue(any("npm" in c and "install" in c for c in cmds))
            self.assertTrue(any("npm" in c and "build" in c for c in cmds))

    def test_rejects_invalid_repo_scheme(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(setup_kicad_mcp, "check_environment", return_value={"missing_prerequisites": []}):
                with self.assertRaises(ValueError):
                    setup_kicad_mcp.install_or_update_mcp(
                        mode="install",
                        install_dir=Path(tmp) / "mcp_dir",
                        repo="file:///etc/passwd",
                        branch="stable",
                        skip_pip=True,
                        yes=True,
                        dry_run=True,
                    )


if __name__ == "__main__":
    unittest.main()
