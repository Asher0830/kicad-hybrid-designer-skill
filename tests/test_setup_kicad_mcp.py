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
                for bad_repo in (
                    "file:///etc/passwd",
                    "http://github.com/mixelpixx/KiCAD-MCP-Server.git",
                    "ssh://git@github.com/mixelpixx/KiCAD-MCP-Server.git",
                    "git@github.com:mixelpixx/KiCAD-MCP-Server.git",
                    "https://github.com/bad repo",
                ):
                    with self.subTest(repo=bad_repo):
                        with self.assertRaises(ValueError):
                            setup_kicad_mcp.install_or_update_mcp(
                                mode="install",
                                install_dir=Path(tmp) / "mcp_dir",
                                repo=bad_repo,
                                branch="stable",
                                skip_pip=True,
                                yes=True,
                                dry_run=True,
                            )

    def test_update_plans_detached_head_safe_fetch_and_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp_dir"
            planned = setup_kicad_mcp._plan_steps(
                mode="update",
                target=target,
                repo=setup_kicad_mcp.DEFAULT_MCP_REPO,
                branch="v2.9.0",
                skip_pip=True,
                dry_run=True,
            )
            cmds = [" ".join(cmd) for cmd, _ in planned]
            self.assertTrue(any("git fetch --depth 1 origin v2.9.0" in c for c in cmds))
            self.assertTrue(any("git checkout FETCH_HEAD" in c for c in cmds))
            self.assertFalse(any("git pull" in c for c in cmds))

    def test_pinned_commit_verification_success_and_mismatch_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "mcp_dir"
            pinned_sha = setup_kicad_mcp.PINNED_REF_COMMITS["v2.9.0"]

            def fake_run_ok(cmd: list[str], cwd: Path | None, dry_run: bool, executed: list[dict]) -> int:
                if cmd[:2] == ["git", "clone"]:
                    target.mkdir(parents=True, exist_ok=True)
                executed.append({"cmd": cmd, "returncode": 0})
                return 0

            with mock.patch.object(setup_kicad_mcp, "check_environment", return_value={"missing_prerequisites": []}):
                with mock.patch.object(setup_kicad_mcp, "_run_step", side_effect=fake_run_ok):
                    with mock.patch.object(setup_kicad_mcp, "_verify_pinned_commit", return_value=(True, pinned_sha)):
                        rc, payload = setup_kicad_mcp.install_or_update_mcp(
                            mode="install",
                            install_dir=target,
                            repo=setup_kicad_mcp.DEFAULT_MCP_REPO,
                            branch="v2.9.0",
                            skip_pip=True,
                            yes=True,
                            dry_run=False,
                        )
            self.assertEqual(rc, 0)
            self.assertTrue(payload["commit_verified"])
            self.assertEqual(payload["verified_commit"], pinned_sha)

            target_bad = Path(tmp) / "mcp_bad"

            def fake_run_bad(cmd: list[str], cwd: Path | None, dry_run: bool, executed: list[dict]) -> int:
                if cmd[:2] == ["git", "clone"]:
                    (target_bad / ".git").mkdir(parents=True, exist_ok=True)
                executed.append({"cmd": cmd, "returncode": 0})
                return 0

            with mock.patch.object(setup_kicad_mcp, "check_environment", return_value={"missing_prerequisites": []}):
                with mock.patch.object(setup_kicad_mcp, "_run_step", side_effect=fake_run_bad):
                    with mock.patch.object(
                        setup_kicad_mcp,
                        "_verify_pinned_commit",
                        return_value=(False, "Pinned commit mismatch"),
                    ):
                        rc_bad, payload_bad = setup_kicad_mcp.install_or_update_mcp(
                            mode="install",
                            install_dir=target_bad,
                            repo=setup_kicad_mcp.DEFAULT_MCP_REPO,
                            branch="v2.9.0",
                            skip_pip=True,
                            yes=True,
                            dry_run=False,
                        )
            self.assertEqual(rc_bad, 1)
            self.assertIn("Pinned commit mismatch", payload_bad["reason"])
            self.assertFalse(target_bad.exists())

    def test_cross_platform_find_kicad_cli_and_write_config_uninstall(self) -> None:
        mac_cli = "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"
        with mock.patch.object(setup_kicad_mcp.shutil, "which", return_value=None):
            with mock.patch.object(
                setup_kicad_mcp.glob,
                "glob",
                side_effect=lambda p: [mac_cli] if "Applications" in p else [],
            ):
                with mock.patch.object(Path, "is_file", return_value=True):
                    self.assertEqual(setup_kicad_mcp.find_kicad_cli(), mac_cli)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            install_dir = tdir / "KiCAD-MCP-Server"
            (install_dir / ".git").mkdir(parents=True, exist_ok=True)
            (install_dir / "dist").mkdir(parents=True, exist_ok=True)
            (install_dir / "dist" / "index.js").write_text("// stub", encoding="utf-8")

            cfg_path = tdir / "client_mcp.json"
            cfg_path.write_text(
                json.dumps({"mcpServers": {"other_tool": {"command": "python", "args": ["-m", "other"]}}, "theme": "dark"}),
                encoding="utf-8",
            )

            wres = setup_kicad_mcp.write_mcp_config(cfg_path, install_dir)
            self.assertEqual(wres["status"], "ok")
            self.assertTrue((tdir / "client_mcp.json.bak").is_file())
            merged = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(merged["theme"], "dark")
            self.assertIn("other_tool", merged["mcpServers"])
            self.assertIn("kicad", merged["mcpServers"])

            # Uninstall requires consent in non-interactive mode without --yes
            rc_abort, payload_abort = setup_kicad_mcp.uninstall_mcp(install_dir, config_path=cfg_path, yes=False, dry_run=False)
            self.assertEqual(rc_abort, 2)
            self.assertEqual(payload_abort["status"], "aborted")
            self.assertTrue(install_dir.exists())

            # Uninstall with yes=True removes install_dir and mcpServers.kicad while keeping other_tool
            rc_ok, payload_ok = setup_kicad_mcp.uninstall_mcp(install_dir, config_path=cfg_path, yes=True, dry_run=False)
            self.assertEqual(rc_ok, 0)
            self.assertTrue(payload_ok["removed"])
            self.assertFalse(install_dir.exists())
            after_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("other_tool", after_cfg["mcpServers"])
            self.assertNotIn("kicad", after_cfg["mcpServers"])

            # Refuse unsafe directory missing KiCAD-MCP-Server markers
            unsafe_dir = tdir / "random_user_dir"
            unsafe_dir.mkdir()
            rc_unsafe, _ = setup_kicad_mcp.uninstall_mcp(unsafe_dir, yes=True, dry_run=False)
            self.assertEqual(rc_unsafe, 1)
            self.assertTrue(unsafe_dir.exists())


if __name__ == "__main__":
    unittest.main()
